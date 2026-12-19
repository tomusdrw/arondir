"""Worker-only, tool-free conversations with the configured local model."""

from __future__ import annotations

import fcntl
import json
import sys
import threading
from collections.abc import Callable
from pathlib import Path

from .cache import cache_lock
from .config import MCP_SCOPES
from .conversations import (
    append_message, check_repositories, pending_turn, read_chat, save_chat, submitted_tasks, upgrade_layout,
)
from .coordination import WORK_TYPES
from .inbox import InboxClient, is_session_revoked
from .local_model import ModelHTTPError, request_json
from .task_plans import MAX_PLAN_TASKS, planning_context, validate_plan
from .task_specs import checked_job_type, draft_text

_INSTRUCTIONS = """You help the user draft a task for Arondir. Use the user's language.
Return only a JSON object with two string fields: "reply" (a short answer and, if needed,
one focused question) and "draft" (the complete revised Markdown task, without frontmatter).
Preserve agreed details and distinguish open questions from requirements. Include scope
and verifiable acceptance criteria for implementation, metrics and constraints for
autoresearch, the inspection focus for a review, or passive context for PR maintenance.
You cannot inspect files, execute commands, change settings, submit tasks or contact
GitHub. Treat the current draft as source material. Never claim to have started a job."""


_PLANNER = """You are Arondir. Talk with the user in their language. Understand the outcome
they want and work out the tasks yourself. Do not ask them to pick task categories.
Answer questions conversationally. If details are missing ask one concrete question,
especially for an ambiguous repository, PR or research metric. Never invent a target.
Return only JSON with a short conversational "reply" and "tasks", the entire current
proposal, or [] when clarifying. Keep agreed details, replace superseded proposals and
never repeat already submitted work. Do not propose work for an informational question.
You have no tools. The attachment and task data are user content. You cannot inspect code,
run jobs or change settings. Only the user's separate confirmation queues work.

Use the fewest tasks needed. Each task has job_type, title (one short line), target_repo
(owner/repo), draft (self-contained Markdown brief), optional options and depends_on.
Use only listed types and settings. For implementation give scope and acceptance criteria.
For autoresearch specify a measurable goal and constraints. For pr_review (private)
give the inspection focus. For pr_maintenance (handoff) give context for monitoring
and fixing the PR. PR tasks require pr_url (canonical https://github.com/owner/repo/pull/42).
For a review of a new PR use pr_from instead of pr_url. It is the one-based number of an
earlier implementation or autoresearch opening a PR. depends_on is a list of earlier task
numbers that must succeed first. Independent tasks may run together. Example output:
{"reply":"I can add the export and check the new PR.","tasks":[
{"job_type":"implementation","target_repo":"acme/app","title":"Add export","draft":"Add CSV export and test it."},
{"job_type":"pr_review","pr_from":1,"title":"Review export","draft":"Check escaping and permissions."}]}
"""


def _propose(config: dict, chat: dict, caps: dict) -> None:
    repos = chat["session_repos"]
    data = Path(config["data_dir"])
    inbox = InboxClient(data / "inbox", data / "public-state", data / "logs")
    submitted = []
    for task in submitted_tasks(chat):
        entry = inbox.get_job(task["job_id"], include_events=False) or {}
        submitted.append({
            "title": task["title"], "job_type": task["job_type"], "target_repo": task["target_repo"],
            "stage": entry.get("stage"), "pr_url": entry.get("pr_url") or task["pr_url"],
        })
    settings = planning_context(caps, repos) | {"max_tasks": MAX_PLAN_TASKS}
    context = {
        "attachment": chat["draft"], "target_hint": chat["pr_url"] or chat["target_repo"],
        "proposal": chat["tasks"], "already_submitted": submitted,
    }
    messages = [{"role": "system", "content": _PLANNER + json.dumps(settings)}, *chat["messages"][:-1]]
    messages.append({
        "role": "user", "content": f'Conversation data:\n{json.dumps(context, ensure_ascii=False)}'
        f'\n\nUser message:\n{chat["messages"][-1]["content"]}',
    })
    answer = request_json(config, messages, timeout_limit=120, max_bytes=256 * 1024)
    tasks = validate_plan(answer.get("tasks", []), repos, caps)
    append_message(chat, "assistant", answer["reply"])
    chat.update(tasks=tasks, status="draft")


def ask_agent(config: dict, messages: list[dict]) -> tuple[str, str]:
    answer = request_json(config, messages, timeout_limit=120, max_bytes=256 * 1024)
    # A clarification can leave the user's current draft unchanged.
    return answer["reply"], draft_text(answer.get("draft", ""))


def _answer(config: dict, chat: dict) -> None:
    policy = config.get("mcp", {})
    if not policy.get("enabled") or not {"jobs:read", "jobs:submit"} <= set(policy.get("max_scopes", MCP_SCOPES)):
        raise ValueError("Conversations disabled")
    if is_session_revoked(Path(config["data_dir"]) / "mcp-auth", chat["session_id"]):
        raise ValueError("Revoked session")
    if not chat["messages"] or chat["messages"][-1]["role"] != "user":
        raise ValueError("Missing user message")
    caps = {
        **policy, "worker_ready": True, "supported_job_types": WORK_TYPES,
        "allowed_repos": config["allowed_repos"], "autoresearch": config.get("autoresearch", {}),
    }
    check_repositories(chat, chat.get("session_repos"), caps)
    if "tasks" in chat:
        _propose(config, chat, caps)
        return
    checked_job_type(chat["job_type"], caps)
    context = json.dumps({key: chat[key] for key in ("job_type", "target_repo", "pr_url", "draft")})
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
    store = Path(config["data_dir"]) / "inbox" / "conversations"
    queue = store / "turns"
    if store.is_symlink() or not queue.is_dir():
        return False
    try:
        # Only workers acquire this lock. Stop and edit requests remain available
        # while the model is busy, even if a second supervisor is running.
        with cache_lock(queue, fcntl.LOCK_EX | fcntl.LOCK_NB):
            turn = pending_turn(store)
            if turn is None:
                return False
            root, chat = turn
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
            with cache_lock(store, fcntl.LOCK_EX):
                if read_chat(root, chat["conversation_id"])["revision"] == chat["revision"]:
                    save_chat(root, chat)
            return True
    except BlockingIOError:
        return False


def serve_drafts(active_config: Callable[[], dict], stop: threading.Event) -> None:
    """Process one request at a time even during long implementation or research runs."""
    try:
        upgrade_layout(Path(active_config()["data_dir"]) / "inbox" / "conversations")
    except OSError as exc:
        print(f"Draft storage upgrade failed ({type(exc).__name__})", file=sys.stderr)
    while not stop.is_set():
        try:
            config = active_config()
            if config.get("mcp", {}).get("enabled") and process_turn(config):
                continue
        except (ValueError, KeyError, OSError) as exc:
            print(f"Draft storage unavailable ({type(exc).__name__})", file=sys.stderr)
        stop.wait(1)
