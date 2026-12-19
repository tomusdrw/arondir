"""Private, revisioned task drafts shared by Chat and the MCP tools."""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import uuid
from itertools import islice
from pathlib import Path

from .cache import cache_lock
from .config import MCP_SCOPES
from .inbox import InboxClient, _atomic_write_json, _atomic_write_text, _fsync_dir, _now, _read_json
from .task_specs import BODY_KEYS, MAX_SPEC_BYTES, checked_job_type, checked_repo, draft_text, normalize_options, prepare_task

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
    return chat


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
        if len(_files(wakeup.parent, ".request", MAX_PENDING_TURNS)) >= MAX_PENDING_TURNS:
            raise ValueError("The agent queue is full. Try again later or save the draft without a message.")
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
        checked_repo(chat["target_repo"], self.repos, caps)
        if chat["status"] == "submitting":
            # The web process may have stopped on either side of the inbox write.
            # Only expose an editable draft if the worker has no record of the job.
            if self.inbox.get_job(chat["job_id"], include_events=False):
                chat["status"] = "submitted"
            else:
                chat.update(status="draft", job_id=None)
        return chat

    def get(self, cid: str) -> dict:
        caps = self.inbox.capabilities()
        check_access(caps, write=False)
        return self._load(cid, caps)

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
            recent.append({key: chat[key] for key in (
                "conversation_id", "job_type", "target_repo", "pr_url", "updated_at", "status", "job_id",
            )} | {"summary": summary[:100]})
            if len(recent) == RECENT_LIMIT:
                break
        return recent

    def start(
        self, job_type: str | None = None, target: str = "", *, spec: str = "", message: str = "",
    ) -> dict:
        caps = self.inbox.capabilities()
        check_access(caps, write=True)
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
        kind = chat["job_type"]
        payload = {
            "job_type": kind, "target_repo": chat["target_repo"],
            BODY_KEYS.get(kind, "spec"): chat["draft"], **chat["options"],
        }
        if chat["pr_url"]:
            payload["pr_url"] = chat["pr_url"]
        job_id = f"chat-{uuid.uuid4().hex}"
        chat.update(status="submitting", job_id=job_id)
        save_chat(self.root, chat)
        receipt = self.inbox.enqueue_command(
            "submit", job_id=job_id, session_id=self.session_id, granted_scopes=["jobs:submit"],
            session_repos=self.repos, payload=payload, idempotency_key=job_id,
        )
        chat.update(job_id=receipt["job_id"], status="submitted")

    def _change(self, cid, revision, action, *, message="", draft=None, options=None):
        with cache_lock(self.root.parent, fcntl.LOCK_EX):
            caps = self.inbox.capabilities()
            check_access(caps, write=True)
            chat = self._load(cid, caps)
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
            elif action == "reply" and message.strip():
                append_message(chat, "user", message)
                chat["status"] = "waiting"
            save_chat(self.root, chat)
            return chat
