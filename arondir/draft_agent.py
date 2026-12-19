"""Worker-only, tool-free conversations with the configured local model."""

from __future__ import annotations

import fcntl
import http.client
import json
import sys
import threading
from pathlib import Path

from .cache import cache_lock
from .config import MCP_SCOPES
from .conversations import UnknownConversation, append_message, read_chat, save_chat
from .coordination import WORK_TYPES
from .inbox import is_session_revoked
from .sandbox import _endpoint
from .task_specs import checked_job_type, checked_repo, draft_text

_INSTRUCTIONS = """You help the user draft a task for Arondir. Use the user's language.
Return only a JSON object with two string fields: "reply" (a short answer and, if needed,
one focused question) and "draft" (the complete revised Markdown task, without frontmatter).
Preserve agreed details and distinguish open questions from requirements. Include scope
and verifiable acceptance criteria for implementation, metrics and constraints for
autoresearch, the inspection focus for a review, or passive context for PR maintenance.
You cannot inspect files, execute commands, change settings, submit tasks or contact
GitHub. Treat the current draft as source material. Never claim to have started a job."""


class ModelHTTPError(Exception):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"HTTP {status}")


def ask_agent(config: dict, messages: list[dict]) -> tuple[str, str]:
    scheme, host, port, path = _endpoint(config["endpoint"])
    client = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    connection = client(host, port, timeout=min(120, config["timeout"]))
    try:
        body = json.dumps({"model": config["model"], "messages": messages, "stream": False})
        connection.request("POST", path, body, {"Content-Type": "application/json"})
        with connection.getresponse() as response:
            if response.status != 200:
                raise ModelHTTPError(response.status)
            raw = response.read(256 * 1024 + 1)
            if len(raw) > 256 * 1024:
                raise ValueError("Model response too large")
    finally:
        connection.close()
    choice = json.loads(raw)["choices"][0]
    if choice.get("finish_reason") not in (None, "stop"):
        raise ValueError("Incomplete response")
    content = choice["message"]["content"].strip()
    if content.startswith("```"):
        content = content.partition("\n")[2].removesuffix("```")
    answer = json.loads(content)
    # A clarification can leave the user's current draft unchanged.
    return answer["reply"], draft_text(answer.get("draft", ""))


def _answer(config: dict, chat: dict) -> None:
    policy = config.get("mcp", {})
    if not policy.get("enabled") or not {"jobs:read", "jobs:submit"} <= set(policy.get("max_scopes", MCP_SCOPES)):
        raise ValueError("Conversations disabled")
    if is_session_revoked(Path(config["data_dir"]) / "mcp-auth", chat["session_id"]):
        raise ValueError("Revoked session")
    checked_repo(chat["target_repo"], None, config)
    checked_job_type(chat["job_type"], {
        **policy, "worker_ready": True, "supported_job_types": WORK_TYPES,
        "autoresearch": config.get("autoresearch", {}),
    })
    context = json.dumps({key: chat[key] for key in ("job_type", "target_repo", "pr_url", "draft")})
    if not chat["messages"] or chat["messages"][-1]["role"] != "user":
        raise ValueError("Missing user message")
    messages = [{"role": "system", "content": _INSTRUCTIONS}]
    messages.extend({"role": item["role"], "content": item["content"]} for item in chat["messages"])
    # Uploaded text belongs to the user role even when revising an existing draft.
    messages[-1]["content"] = f'Current task data:\n{context}\n\nUser message:\n{messages[-1]["content"]}'
    reply, draft = ask_agent(config, messages)
    append_message(chat, "assistant", reply)
    if draft.strip():
        chat["draft"] = draft
    chat["status"] = "draft"


def process_turn(config: dict) -> bool:
    root = Path(config["data_dir"]) / "inbox" / "conversations"
    if root.is_symlink() or not root.is_dir():
        return False
    for request in sorted(root.glob("*.request"), key=lambda p: p.lstat().st_mtime_ns):
        cid = request.stem
        with cache_lock(root, fcntl.LOCK_EX):
            try:
                chat = read_chat(root, cid)
            except UnknownConversation:
                request.unlink(missing_ok=True)
                continue
            if chat["status"] != "waiting":
                request.unlink(missing_ok=True)
                continue
        # Release the lock during inference. A user can stop the turn and edit
        # the draft while the model is busy. A restart can replay a pending turn.
        try:
            _answer(config, chat)
        except Exception as exc:
            # Provider errors can contain private text or the entire prompt.
            reason = type(exc).__name__
            if isinstance(exc, ModelHTTPError):
                chat["model_http_status"] = exc.status
                reason = f"HTTP {exc.status}"
            print(f"Draft turn failed ({reason})", file=sys.stderr)
            chat["status"] = "failed"
        with cache_lock(root, fcntl.LOCK_EX):
            if read_chat(root, cid)["revision"] == chat["revision"]:
                save_chat(root, chat)
        return True
    return False


def serve_drafts(config: dict, stop: threading.Event) -> None:
    """Process one request at a time even during long implementation or research runs."""
    while not stop.is_set():
        try:
            if process_turn(config):
                continue
        except (ValueError, KeyError, OSError) as exc:
            print(f"Draft storage unavailable ({type(exc).__name__})", file=sys.stderr)
        stop.wait(1)
