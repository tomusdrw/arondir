"""Private, revisioned task drafts shared by Chat and the MCP tools."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import uuid
from itertools import islice
from pathlib import Path

from .cache import cache_lock
from .config import MCP_SCOPES
from .inbox import MAX_COMMAND_BYTES, InboxClient, _atomic_write_json, _atomic_write_text, _fsync_dir, _now, _read_json
from .task_plans import MAX_PLAN_BYTES, MAX_PLAN_TASKS, MAX_SUBMITTED_TASKS, task_payload, validate_plan
from .task_specs import (
    MAX_SPEC_BYTES, _parse_spec, checked_job_type, checked_repo, draft_text, normalize_options, prepare_task, target_hint,
)

_ID = re.compile(r"[0-9a-f]{32}")
_REQUEST = re.compile(r"([0-9a-f]{64})\.([0-9a-f]{32})\.request")
MAX_MESSAGE_BYTES = 8192
MAX_HISTORY_BYTES = 64 * 1024
MAX_MESSAGES = 100
MAX_CONVERSATIONS_PER_SESSION = 200
MAX_PENDING_TURNS = 256
RECENT_LIMIT = 30


def conversation_limits() -> dict[str, int]:
    return {
        "max_spec_bytes": MAX_SPEC_BYTES,
        "max_plan_tasks": MAX_PLAN_TASKS,
        "max_plan_bytes": MAX_PLAN_BYTES,
        "max_submitted_tasks": MAX_SUBMITTED_TASKS,
        "max_message_bytes": MAX_MESSAGE_BYTES,
        "max_history_bytes": MAX_HISTORY_BYTES,
        "max_messages": MAX_MESSAGES,
        "max_conversations_per_session": MAX_CONVERSATIONS_PER_SESSION,
        "max_pending_turns": MAX_PENDING_TURNS,
        "recent_limit": RECENT_LIMIT,
    }


class UnknownConversation(ValueError):
    def __init__(self):
        super().__init__("Conversation not found.")


class Conflict(ValueError):
    pass


def _session_key(session_id: str) -> str:
    # Session identifiers belong to the transport and are never filesystem paths.
    return hashlib.sha256(session_id.encode()).hexdigest()


def _files(directory: Path, suffix: str, limit: int) -> list[Path]:
    if directory.is_symlink() or directory.parent.is_symlink():
        raise OSError("Invalid conversation storage")
    try:
        with os.scandir(directory) as entries:
            files = (Path(e.path) for e in entries if e.name.endswith(suffix) and e.is_file(follow_symlinks=False))
            return list(islice(files, limit))
    except FileNotFoundError:
        return []


def check_access(caps: dict, *, write: bool) -> None:
    if not caps.get("worker_ready"):
        raise ValueError("Worker settings unavailable. Start arondir serve.")
    if caps.get("enabled") is False:
        raise ValueError("Task submissions are disabled. Enable [mcp] on the worker.")
    for scope in (("jobs:read", "jobs:submit") if write else ("jobs:read",)):
        if scope not in caps.get("max_scopes", MCP_SCOPES):
            raise ValueError(f"Missing required scope: {scope}")


def append_message(chat: dict, role: str, message: str) -> None:
    if not isinstance(message, str) or not message.strip() or "\x00" in message:
        raise ValueError("Enter a non-empty message without NUL bytes.")
    size = len(message.encode())
    if size > MAX_MESSAGE_BYTES:
        raise ValueError("Messages can be up to 8 KiB. Use a file for a longer draft.")
    messages = chat["messages"]
    if len(messages) >= MAX_MESSAGES or size + sum(len(m["content"].encode()) for m in messages) > MAX_HISTORY_BYTES:
        raise ValueError("Conversation full. Submit the draft or use it to start another conversation.")
    messages.append({"role": role, "content": message.strip()})


def read_chat(root: Path, cid: str) -> dict:
    if not _ID.fullmatch(cid) or root.is_symlink() or root.parent.is_symlink():
        raise UnknownConversation()
    chat = _read_json(root / f"{cid}.json")
    # An incomplete record must not stall the queue or break the recent list.
    if (
        not isinstance(chat, dict) or chat.get("conversation_id") != cid
        or not all(isinstance(chat.get(key), str) for key in (
            "session_id", "job_type", "target_repo", "draft", "updated_at",
        ))
        or chat.get("status") not in ("waiting", "draft", "failed", "submitting", "submitted")
        or type(chat.get("revision")) is not int or not isinstance(chat.get("options"), dict)
        or "pr_url" not in chat or "job_id" not in chat
        or not isinstance(chat.get("messages"), list)
        or not all(isinstance(m, dict) and m.get("role") in ("user", "assistant")
                   and isinstance(m.get("content"), str) for m in chat["messages"])
    ):
        raise UnknownConversation()
    if "tasks" in chat:
        if (not chat["messages"] or not isinstance(chat.get("job_ids"), list) or "session_repos" not in chat
                or not isinstance(chat["tasks"], list) or not isinstance(chat.get("batches"), list)
                or not all(isinstance(b, dict) and isinstance(b.get("tasks"), list) for b in chat["batches"])
                or not all(isinstance(t, dict) and isinstance(t.get("target_repo"), str)
                           for t in [*chat["tasks"], *submitted_tasks(chat)])):
            raise UnknownConversation()
    return chat


def submitted_tasks(chat: dict):
    for batch in chat.get("batches", []):
        yield from batch["tasks"]


def check_repositories(chat: dict, repos: list[str] | None, caps: dict) -> None:
    if chat["target_repo"]:
        checked_repo(chat["target_repo"], repos, caps)
    for task in [*chat.get("tasks", []), *submitted_tasks(chat)]:
        checked_repo(task["target_repo"], repos, caps)


def _record_batch(chat: dict) -> None:
    batch = chat.pop("pending_batch")
    for task, job_id in zip(chat["tasks"], batch.pop("job_ids"), strict=True):
        task["job_id"] = job_id
        chat["job_ids"].append(job_id)
    chat["batches"].append(dict(batch, tasks=chat["tasks"]))
    chat.update(status="submitted", tasks=[])


def _wakeup(root: Path, cid: str) -> Path:
    queue = root.parent / "turns"
    if root.is_symlink() or queue.is_symlink():
        raise OSError("Invalid conversation storage")
    return queue / f"{root.name}.{cid}.request"


def upgrade_layout(store: Path) -> None:
    """Move pre-release flat records into session directories once at worker startup."""
    if store.is_symlink() or not store.is_dir():
        return
    with cache_lock(store, fcntl.LOCK_EX), os.scandir(store) as entries:
        for entry in entries:
            if not entry.name.endswith(".json") or not entry.is_file(follow_symlinks=False):
                continue
            cid = entry.name.removesuffix(".json")
            try:
                chat = read_chat(store, cid)
            except UnknownConversation:
                continue
            root = store / _session_key(chat["session_id"])
            wakeup = _wakeup(root, cid)
            destination = root / entry.name
            if destination.exists() or destination.is_symlink():
                continue
            root.mkdir(mode=0o700, exist_ok=True)
            if chat["status"] == "waiting":
                _atomic_write_text(wakeup, "")
            os.rename(entry.path, destination)
            _fsync_dir(root)
            (store / f"{cid}.request").unlink(missing_ok=True)
            _fsync_dir(store)


def save_chat(root: Path, chat: dict) -> None:
    """Hold cache_lock(root.parent) for updates. A crash can leave a stale wakeup, never a lost turn."""
    cid = chat["conversation_id"]
    wakeup = _wakeup(root, cid)
    chat["updated_at"] = _now()
    chat["revision"] += 1
    if chat["status"] == "waiting":
        # Reserve enough space for a full reply, escaped control characters and a receipt.
        remaining = MAX_COMMAND_BYTES - len(json.dumps(chat, ensure_ascii=False).encode())
        if remaining < MAX_PLAN_BYTES + 6 * MAX_MESSAGE_BYTES + 8192:
            raise ValueError("Conversation full. Start another conversation.")
        if len(_files(wakeup.parent, ".request", MAX_PENDING_TURNS)) >= MAX_PENDING_TURNS:
            raise ValueError("The agent queue is full. Try again later.")
        _atomic_write_text(wakeup, "")
    _atomic_write_json(root / f"{cid}.json", chat)
    if chat["status"] != "waiting":
        wakeup.unlink(missing_ok=True)


def pending_turn(store: Path) -> tuple[Path, dict] | None:
    """Select the oldest live request without walking any session history."""
    with cache_lock(store, fcntl.LOCK_EX):
        requests = _files(store / "turns", ".request", MAX_PENDING_TURNS)
        for request in sorted(requests, key=lambda p: p.lstat().st_mtime_ns):
            match = _REQUEST.fullmatch(request.name)
            if match:
                root = store / match[1]
                try:
                    chat = read_chat(root, match[2])
                except UnknownConversation:
                    pass
                else:
                    if chat["status"] == "waiting" and _session_key(chat["session_id"]) == root.name:
                        return root, chat
            request.unlink(missing_ok=True)
    return None


class Conversations:
    def __init__(self, inbox: InboxClient, session_id: str, repos: list[str] | None = None):
        self.inbox = inbox
        self.root = inbox.inbox_dir / "conversations" / _session_key(session_id)
        self.session_id = session_id
        self.repos = repos

    def _load(self, cid: str, caps: dict) -> dict:
        chat = read_chat(self.root, cid)
        if chat.get("session_id") != self.session_id:
            raise UnknownConversation()
        check_repositories(chat, self.repos, caps)
        if chat["status"] == "submitting":
            # The web process may have stopped on either side of the inbox write.
            # Only expose an editable draft if the worker has no record of the job.
            if self.inbox.get_job(chat["job_id"], include_events=False):
                if "pending_batch" in chat:
                    _record_batch(chat)
                else:
                    chat["status"] = "submitted"
            else:
                chat.pop("pending_batch", None)
                chat.update(status="draft", job_id=None)
        return chat

    def get(self, cid: str, *, include_jobs: bool = False) -> dict:
        caps = self.inbox.capabilities()
        check_access(caps, write=False)
        chat = self._load(cid, caps)
        for task in submitted_tasks(chat):
            job = self.inbox.get_job(task["job_id"], include_events=False) or {}
            if include_jobs:
                task["job"] = job
            task["stage"] = job.get("stage") or job.get("status") or "unavailable"
            if job.get("pr_url"):
                task["pr_url"] = job["pr_url"]
        return chat

    def recent(self) -> list[dict]:
        caps = self.inbox.capabilities()
        check_access(caps, write=False)
        recent = []
        paths = _files(self.root, ".json", MAX_CONVERSATIONS_PER_SESSION)
        for path in sorted(paths, key=lambda p: p.lstat().st_mtime_ns, reverse=True):
            try:
                chat = self._load(path.stem, caps)
            except ValueError:
                continue
            summary = chat["draft"].strip() or (chat["messages"][0]["content"] if chat["messages"] else "")
            if "tasks" in chat and chat["messages"] and chat["messages"][0]["content"] != "Attached specification":
                summary = chat["messages"][0]["content"]
            recent.append({key: chat[key] for key in (
                "conversation_id", "job_type", "target_repo", "pr_url", "updated_at", "status", "job_id",
            )} | {"summary": summary[:100], "task_count": len(chat.get("job_ids", []))})
            if len(recent) == RECENT_LIMIT:
                break
        return recent

    def start(
        self, job_type: str | None = None, target: str = "", *, spec: str = "", message: str = "",
    ) -> dict:
        caps = self.inbox.capabilities()
        check_access(caps, write=True)
        if job_type is None:
            # An upload is context for the conversation. Only the worker proposes tasks.
            meta, _ = _parse_spec(spec)
            if "target_repo" in meta:
                checked_repo(meta["target_repo"], self.repos, caps)
            chat = {
                "job_type": "", "target_repo": "", "pr_url": None, "draft": draft_text(spec), "options": {},
                "session_repos": self.repos, "tasks": [], "batches": [], "job_ids": [],
            }
            if target:
                chat["target_repo"], chat["pr_url"] = target_hint(target, self.repos, caps)
            if not message.strip() and spec.strip():
                message = "Attached specification"
        else:
            chat = prepare_task(job_type, target, spec, caps, self.repos)
        chat.update(
            conversation_id=uuid.uuid4().hex, session_id=self.session_id, messages=[],
            status="draft", job_id=None, revision=0,
        )
        if message.strip():
            append_message(chat, "user", message)
            chat["status"] = "waiting"
        elif not chat["draft"].strip():
            raise ValueError("Describe the task or upload a specification.")
        with cache_lock(self.root.parent, fcntl.LOCK_EX):
            if len(_files(self.root, ".json", MAX_CONVERSATIONS_PER_SESSION)) >= MAX_CONVERSATIONS_PER_SESSION:
                raise ValueError("Conversation limit reached. Ask the operator to archive older conversations.")
            save_chat(self.root, chat)
        return chat

    def reply(self, cid: str, revision: int, message: str = "", *, draft=None, options=None) -> dict:
        """Save manual edits and optionally ask the agent for the next turn."""
        return self._change(cid, revision, "reply", message=message, draft=draft, options=options)

    def stop(self, cid: str, revision: int) -> dict:
        return self._change(cid, revision, "stop")

    def retry(self, cid: str, revision: int, *, draft=None, options=None) -> dict:
        """Repeat the last failed request without duplicating its user message."""
        return self._change(cid, revision, "retry", draft=draft, options=options)

    def submit(self, cid: str, revision: int, *, draft=None, options=None) -> dict:
        return self._change(cid, revision, "submit", draft=draft, options=options)

    def _edited_options(self, chat: dict, options: dict | None, caps: dict) -> dict:
        if options is not None and not isinstance(options, dict):
            raise ValueError("Options must be an object.")
        return normalize_options(
            chat["job_type"], chat["target_repo"], chat["options"] | (options or {}), caps, self.repos,
        )

    def _enqueue(self, chat: dict) -> None:
        """Save the user's confirmation before enqueue, then let the caller persist the receipt."""
        payload = task_payload(chat)
        job_id = f"chat-{uuid.uuid4().hex}"
        chat.update(status="submitting", job_id=job_id)
        save_chat(self.root, chat)
        receipt = self.inbox.enqueue_command(
            "submit", job_id=job_id, session_id=self.session_id, granted_scopes=["jobs:submit"],
            session_repos=self.repos, payload=payload, idempotency_key=job_id,
        )
        chat.update(job_id=receipt["job_id"], status="submitted")

    def _enqueue_plan(self, chat: dict, caps: dict) -> None:
        tasks = validate_plan(chat["tasks"], self.repos, caps)
        if not tasks or chat["status"] != "draft":
            raise ValueError("Ask Arondir for a proposal before starting work.")
        if len(chat["job_ids"]) + len(tasks) > MAX_SUBMITTED_TASKS:
            raise ValueError("Task limit reached. Start another conversation.")
        plan_id = uuid.uuid4().hex
        ids = [f"chat-{uuid.uuid4().hex}" for _ in tasks]
        jobs = []
        for job_id, task in zip(ids, tasks, strict=True):
            jobs.append({
                "job_id": job_id, "payload": task_payload(task),
                "dependencies": {
                    "depends_on": [ids[i - 1] for i in task["depends_on"]],
                    "pr_from": ids[task["pr_from"] - 1] if task["pr_from"] else None,
                },
            })
        chat["pending_batch"] = {"plan_id": plan_id, "job_ids": ids, "revision": chat["revision"]}
        chat.update(status="submitting", job_id=ids[0])
        save_chat(self.root, chat)
        self.inbox.enqueue_plan(plan_id, jobs, self.session_id, self.repos)
        _record_batch(chat)

    def _change_plan(self, chat, revision, action, message, draft, options, caps):
        if draft is not None or options:
            raise ValueError("Describe changes to the proposed tasks in a message.")
        if action == "submit" and chat["status"] == "submitted" and revision == chat["batches"][-1]["revision"]:
            return chat
        if chat["revision"] != revision:
            raise Conflict("The conversation changed. Reload it before continuing.")
        if action == "stop":
            if chat["status"] != "waiting":
                raise Conflict("The agent is no longer waiting to reply.")
            chat["status"] = "draft"
        elif chat["status"] == "waiting":
            raise Conflict("Still waiting for the agent.")
        elif action in {"reply", "retry"}:
            if action == "reply":
                append_message(chat, "user", message)
            chat.update(status="waiting", session_repos=self.repos, job_id=None)
            chat.pop("model_http_status", None)
        elif action == "submit":
            self._enqueue_plan(chat, caps)
        save_chat(self.root, chat)
        return chat

    def _change(self, cid, revision, action, *, message="", draft=None, options=None):
        with cache_lock(self.root.parent, fcntl.LOCK_EX):
            caps = self.inbox.capabilities()
            check_access(caps, write=True)
            chat = self._load(cid, caps)
            if action == "retry":
                if chat["status"] != "failed" or chat["revision"] != revision:
                    raise Conflict("Only the latest failed reply can be retried.")
                # Legacy failures end at the user message. New ones also have an explanation.
                turns = chat["messages"]
                if turns and turns[-1]["role"] == "assistant":
                    turns.pop()
                if not turns or turns[-1]["role"] != "user":
                    raise Conflict("There is no message to retry.")
            if "tasks" in chat:
                return self._change_plan(chat, revision, action, message, draft, options, caps)
            if chat["status"] == "submitted":
                # A retry may repeat the confirmed input. Another tab may submit a different edit.
                if (action == "submit"
                        and (draft is None or draft_text(draft) == chat["draft"])
                        and (not options or self._edited_options(chat, options, caps) == chat["options"])):
                    return chat
                raise Conflict("Task already submitted. The queued task is unchanged.")
            if chat["revision"] != revision:
                raise Conflict("The conversation changed. Reload the latest draft before continuing.")
            if chat["status"] == "waiting" and action != "stop":
                raise Conflict("Still waiting for the agent.")
            if action == "stop" and chat["status"] != "waiting":
                raise Conflict("The agent is no longer waiting to reply.")
            if action != "stop":
                checked_job_type(chat["job_type"], caps)
                if draft is not None:
                    chat["draft"] = draft_text(draft)
                chat["options"] = self._edited_options(chat, options, caps)
            chat["status"] = "draft"
            chat.pop("model_http_status", None)
            if action == "submit":
                if not chat["draft"].strip():
                    raise ValueError("Enter a draft before submitting the task.")
                self._enqueue(chat)
            elif action == "retry":
                chat["status"] = "waiting"
            elif action == "reply" and message.strip():
                append_message(chat, "user", message)
                chat["status"] = "waiting"
            save_chat(self.root, chat)
            return chat
