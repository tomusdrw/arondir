"""Private, revisioned task drafts shared by Chat and the MCP tools."""

from __future__ import annotations

import fcntl
import re
import uuid
from pathlib import Path

from .cache import cache_lock
from .config import MCP_SCOPES
from .inbox import InboxClient, _atomic_write_json, _atomic_write_text, _now, _read_json
from .task_specs import BODY_KEYS, checked_job_type, checked_repo, draft_text, normalize_options, prepare_task

_ID = re.compile(r"[0-9a-f]{32}")
MAX_MESSAGE_BYTES = 8192
MAX_HISTORY_BYTES = 64 * 1024


class UnknownConversation(ValueError):
    def __init__(self):
        super().__init__("Conversation not found.")


class Conflict(ValueError):
    pass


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
    if len(messages) >= 100 or size + sum(len(m["content"].encode()) for m in messages) > MAX_HISTORY_BYTES:
        raise ValueError("Conversation full. Submit the draft or use it to start another conversation.")
    messages.append({"role": role, "content": message.strip()})


def read_chat(root: Path, cid: str) -> dict:
    if not _ID.fullmatch(cid) or root.is_symlink():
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


def save_chat(root: Path, chat: dict) -> None:
    """Hold cache_lock(root) for updates. A crash can leave a stale wakeup, never a lost turn."""
    cid = chat["conversation_id"]
    wakeup = root / f"{cid}.request"
    chat["updated_at"] = _now()
    chat["revision"] += 1
    if chat["status"] == "waiting":
        _atomic_write_text(wakeup, "")
    _atomic_write_json(root / f"{cid}.json", chat)
    if chat["status"] != "waiting":
        wakeup.unlink(missing_ok=True)


class Conversations:
    def __init__(self, inbox: InboxClient, session_id: str, repos: list[str] | None = None):
        self.inbox = inbox
        self.root = inbox.inbox_dir / "conversations"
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
        if self.root.is_symlink():
            raise UnknownConversation()
        recent = []
        paths = sorted(self.root.glob("*.json"), key=lambda p: p.lstat().st_mtime_ns, reverse=True)
        for path in paths:
            try:
                chat = self._load(path.stem, caps)
            except ValueError:
                continue
            summary = chat["draft"].strip() or (chat["messages"][0]["content"] if chat["messages"] else "")
            recent.append({key: chat[key] for key in (
                "conversation_id", "job_type", "target_repo", "pr_url", "updated_at", "status", "job_id",
            )} | {"summary": summary[:100]})
            if len(recent) == 30:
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
        with cache_lock(self.root, fcntl.LOCK_EX):
            save_chat(self.root, chat)
        return chat

    def reply(self, cid: str, revision: int, message: str = "", *, draft=None, options=None) -> dict:
        """Save manual edits and optionally ask the agent for the next turn."""
        return self._change(cid, revision, "reply", message=message, draft=draft, options=options)

    def stop(self, cid: str, revision: int) -> dict:
        return self._change(cid, revision, "stop")

    def submit(self, cid: str, revision: int, *, draft=None, options=None) -> dict:
        return self._change(cid, revision, "submit", draft=draft, options=options)

    def _change(self, cid, revision, action, *, message="", draft=None, options=None):
        with cache_lock(self.root, fcntl.LOCK_EX):
            caps = self.inbox.capabilities()
            check_access(caps, write=True)
            chat = self._load(cid, caps)
            if chat["status"] == "submitted":
                if action == "submit":
                    return chat
                raise Conflict("Task already submitted.")
            if chat["revision"] != revision:
                raise Conflict("The conversation changed. Reload the latest draft before continuing.")
            if chat["status"] == "waiting" and action != "stop":
                raise Conflict("Still waiting for the agent.")
            if action == "stop" and chat["status"] != "waiting":
                raise Conflict("The agent is no longer waiting to reply.")
            kind = checked_job_type(chat["job_type"], caps)
            if draft is not None:
                chat["draft"] = draft_text(draft)
            if options is not None and not isinstance(options, dict):
                raise ValueError("Options must be an object.")
            chat["options"] = normalize_options(
                kind, chat["target_repo"], chat["options"] | (options or {}), caps, self.repos,
            )
            chat["status"] = "draft"
            chat.pop("model_http_status", None)
            if action == "submit":
                if not chat["draft"].strip():
                    raise ValueError("Enter a draft before submitting the task.")
                payload = {
                    "job_type": kind, "target_repo": chat["target_repo"],
                    BODY_KEYS.get(kind, "spec"): chat["draft"], **chat["options"],
                }
                if chat["pr_url"]:
                    payload["pr_url"] = chat["pr_url"]
                # Preserve the exact confirmed text before handing it to the worker.
                job_id = f"chat-{uuid.uuid4().hex}"
                chat.update(status="submitting", job_id=job_id)
                save_chat(self.root, chat)
                receipt = self.inbox.enqueue_command(
                    "submit", job_id=job_id, session_id=self.session_id, granted_scopes=["jobs:submit"],
                    session_repos=self.repos, payload=payload, idempotency_key=job_id,
                )
                chat.update(job_id=receipt["job_id"], status="submitted")
            elif action == "reply" and message.strip():
                append_message(chat, "user", message)
                chat["status"] = "waiting"
            save_chat(self.root, chat)
            return chat
