"""Worker-only, tool-free conversations with the configured local model."""

from __future__ import annotations

import fcntl
import http.client
import json
import re
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

from .cache import cache_lock
from .config import MCP_SCOPES
from .conversations import (
    append_message, check_repositories, pending_turn, read_chat, save_chat, submitted_tasks, upgrade_layout,
)
from .coordination import WORK_TYPES, _source
from .inbox import InboxClient, _repo_from_pr_url, is_session_revoked
from .local_model import ModelHTTPError, request_json
from .task_plans import MAX_PLAN_TASKS, PlanError, planning_context, validate_plan
from .task_specs import ALIASES, PR_TYPES, TaskPolicyError, checked_job_type, draft_text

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
If a request cannot run, explain the blocker and how to fix it here. Never claim
that a job has started. Chat cannot enable auto-merge. Offer to fix checks and
leave merging to the user. Do not promise or instruct a worker to merge.

Use the fewest tasks needed. Each task has job_type, title (one short line), target_repo
(owner/repo), draft (self-contained Markdown brief), optional options and depends_on.
Use only listed types and settings. For implementation give scope and acceptance criteria.
For autoresearch specify a measurable goal and constraints. For pr_review (private)
give the inspection focus. For pr_maintenance (handoff) give context for monitoring
and fixing the PR. Copy the user's exact PR link into the pr_url field of the task.
A link in the draft alone is insufficient. Use the latest request for the target.
Example for an existing PR:
{"reply":"I can monitor checks after you approve. Merging is manual.","tasks":[
{"job_type":"pr_maintenance","target_repo":"acme/app","pr_url":"https://github.com/acme/app/pull/42",
"title":"Monitor PR #42","draft":"Monitor CI and fix failures."}]}
For a review of a new PR use pr_from instead of pr_url. It is the one-based number of an
earlier implementation or autoresearch opening a PR. depends_on is a list of earlier task
numbers that must succeed first. Independent tasks may run together. Example output:
{"reply":"I can add the export and check the new PR.","tasks":[
{"job_type":"implementation","target_repo":"acme/app","title":"Add export","draft":"Add CSV export and test it."},
{"job_type":"pr_review","pr_from":1,"title":"Review export","draft":"Check escaping and permissions."}]}
"""


class _Clarification(Exception):
    """A fixed question or explanation, never provider text."""


def _pr_links(text: str) -> set[str]:
    # Match whole URLs, including Markdown destinations, never a prefix of a longer URL.
    links = set()
    for token in re.split(r"""[\s<>()\[\]`"']+""", text):
        url = token.rstrip(".,;:!?")
        if _repo_from_pr_url(url):
            links.add(_source(url, "pull"))
    return links


def _complete_pr_link(tasks, links: set[str]):
    """Recover a missing field only for one unambiguous user-supplied target."""
    if not isinstance(tasks, list) or len(tasks) > MAX_PLAN_TASKS:
        return tasks, None
    for task in tasks:
        if not isinstance(task, dict) or task.get("pr_from") is not None:
            continue
        kind = task.get("job_type")
        if ALIASES.get(kind, kind) not in PR_TYPES:
            continue
        missing = task.get("pr_url") in (None, "")
        if len(tasks) != 1 or len(links) != 1:
            if missing:
                raise _Clarification(
                    "I couldn't match the task to one pull request. Please send the exact GitHub pull request "
                    "link for each task here, for example https://github.com/owner/repo/pull/42."
                )
            continue
        url = next(iter(links))
        if not missing:
            if _source(task["pr_url"], "pull") != url:
                raise _Clarification("My proposal targeted a different pull request. Which PR link should I use?")
            continue
        brief = task.get("title", "") + "\n" + task.get("draft", "")
        numbers = set(re.findall(r"\b(?:PR|pull request)\s*#([0-9]+)\b", brief, re.I))
        if _pr_links(brief) - links or numbers - {url.rsplit("/", 1)[1]}:
            raise _Clarification("The draft and your link refer to different pull requests. Which PR should I use?")
        return [task | {"pr_url": url}], url
    return tasks, None


def _proposal(config, messages, timeout, links, repos, caps):
    try:
        answer = request_json(config, messages, timeout_limit=timeout, max_bytes=256 * 1024)
        reply = answer["reply"]
        if not isinstance(reply, str) or not reply.strip() or "\x00" in reply:
            raise ValueError
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError):
        raise PlanError("The model didn't return a complete JSON reply.") from None
    try:
        tasks, recovered = _complete_pr_link(answer.get("tasks", []), links)
        plan = validate_plan(tasks, repos, caps)
    except (TaskPolicyError, PlanError):
        raise
    except (ValueError, TypeError, AttributeError, RecursionError):
        raise PlanError("Each task needs a supported type, repository, title, brief and valid settings.") from None
    if recovered:
        reply = (f"I filled in the missing PR link from your latest message. The proposal targets "
                 f"{plan[0]['target_repo']} #{recovered.rsplit('/', 1)[1]}. Nothing has started yet.")
    return reply, plan


def _propose(config: dict, chat: dict, caps: dict, root: Path) -> None:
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
    links = _pr_links(chat["messages"][-1]["content"])
    context = {
        "attachment": chat["draft"],
        "target_hint": next(iter(links)) if len(links) == 1 else chat["pr_url"] or chat["target_repo"],
        "proposal": chat["tasks"], "already_submitted": submitted,
    }
    messages = [{"role": "system", "content": _PLANNER + json.dumps(settings)}, *chat["messages"][:-1]]
    messages.append({
        "role": "user", "content": f'Conversation data:\n{json.dumps(context, ensure_ascii=False)}'
        f'\n\nUser message:\n{chat["messages"][-1]["content"]}',
    })
    deadline = time.monotonic() + min(config.get("timeout", 120), 120)
    try:
        reply, tasks = _proposal(config, messages, 120, links, repos, caps)
    except PlanError as exc:
        # One correction within the original time budget. Never replay unvalidated model output.
        if read_chat(root, chat["conversation_id"])["revision"] != chat["revision"]:
            return
        if is_session_revoked(data / "mcp-auth", chat["session_id"]):
            raise _Clarification("This session was revoked. Check your session access before retrying.") from None
        remaining = int(deadline - time.monotonic())
        if remaining < 1:
            raise
        instruction = (f"\nYour previous proposal failed validation. {exc} "
                       "Rebuild it from the user's request. Keep the same scope and targets. "
                       "If you need clarification, explain the problem and ask one question with tasks set to [].")
        correction = [dict(role="system", content=messages[0]["content"] + instruction), *messages[1:]]
        reply, tasks = _proposal(config, correction, remaining, links, repos, caps)
    append_message(chat, "assistant", reply)
    chat.update(tasks=tasks, status="draft")


def ask_agent(config: dict, messages: list[dict]) -> tuple[str, str]:
    answer = request_json(config, messages, timeout_limit=120, max_bytes=256 * 1024)
    # A clarification can leave the user's current draft unchanged.
    return answer["reply"], draft_text(answer.get("draft", ""))


def _answer(config: dict, chat: dict, root: Path) -> None:
    policy = config.get("mcp", {})
    if not policy.get("enabled") or not {"jobs:read", "jobs:submit"} <= set(policy.get("max_scopes", MCP_SCOPES)):
        raise _Clarification("Conversations are disabled. The worker needs jobs:read and jobs:submit.")
    if is_session_revoked(Path(config["data_dir"]) / "mcp-auth", chat["session_id"]):
        raise _Clarification("This session was revoked. Check your session access before retrying.")
    if not chat["messages"] or chat["messages"][-1]["role"] != "user":
        raise ValueError("Missing user message")
    caps = {
        **policy, "worker_ready": True, "supported_job_types": WORK_TYPES,
        "allowed_repos": config["allowed_repos"], "autoresearch": config.get("autoresearch", {}),
    }
    check_repositories(chat, chat.get("session_repos"), caps)
    if "tasks" in chat:
        _propose(config, chat, caps, root)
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


def _explanation(exc: Exception) -> str:
    if isinstance(exc, TaskPolicyError):
        return exc.advice
    if isinstance(exc, _Clarification):
        return str(exc)
    if isinstance(exc, PlanError):
        return f"I couldn't prepare a valid proposal. {exc} Try a shorter request or retry here."
    if isinstance(exc, ModelHTTPError):
        hint = {
            404: "Check the model name and endpoint in Config.",
            429: "Wait before retrying.",
        }.get(exc.status, "Check the model service and retry here.")
        return f"The local model returned HTTP {exc.status}. {hint}"
    if isinstance(exc, TimeoutError):
        return "The local model timed out. Retry here when it is less busy or shorten the request."
    if isinstance(exc, (OSError, http.client.HTTPException)):
        return "I couldn't reach the local model. Check that it is running and verify its endpoint in Config."
    return "I couldn't finish the reply. Your draft is saved. Retry here or tell me what to change."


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
                _answer(config, chat, root)
            except Exception as exc:
                # Provider errors can contain private text or the entire prompt.
                reason = type(exc).__name__
                if isinstance(exc, ModelHTTPError):
                    chat["model_http_status"] = exc.status
                    reason = f"HTTP {exc.status}"
                print(f"Draft turn failed ({reason})", file=sys.stderr)
                chat["status"] = "failed"
                try:
                    append_message(chat, "assistant", _explanation(exc))
                except ValueError:
                    # The transcript may already be at its size or message limit.
                    pass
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
