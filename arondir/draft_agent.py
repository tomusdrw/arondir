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
    MAX_MESSAGE_BYTES, append_message, check_repositories, pending_turn, read_chat, save_chat, submitted_tasks,
    upgrade_layout,
)
from .coordination import WORK_TYPES, _source
from .inbox import InboxClient, _repo_from_pr_url, is_session_revoked
from .local_model import ModelHTTPError, request_json
from .models import resolve_model
from .run_diagnostics import process_diagnosis
from .sandbox import HarnessError
from .task_plans import MAX_PLAN_TASKS, PlanError, planning_context, validate_plan
from .task_specs import ALIASES, PR_TYPES, TaskPolicyError, checked_job_type, draft_text

_MAX_ATTEMPTS = 4
_ATTEMPT_TIMEOUT = 120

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
    targets = []
    for index, task in enumerate(tasks):
        if not isinstance(task, dict) or task.get("pr_from") is not None:
            continue
        kind = task.get("job_type")
        if ALIASES.get(kind, kind) in PR_TYPES:
            targets.append(index)

    missing = [i for i in targets if tasks[i].get("pr_url") in (None, "")]
    recovered = None
    if missing:
        if len(missing) != 1 or len(links) != 1:
            raise _Clarification(
                "I couldn't match the task to one pull request. Please send the exact GitHub pull request "
                "link for each task here, for example https://github.com/owner/repo/pull/42."
            )
        recovered = next(iter(links))
        tasks = tasks.copy()
        tasks[missing[0]] = tasks[missing[0]] | {"pr_url": recovered}

    for index in targets:
        task = tasks[index]
        url = _source(task["pr_url"], "pull")
        if links and url not in links:
            raise _Clarification("My proposal targeted a different pull request. Which PR link should I use?")
        brief = task.get("title", "") + "\n" + task.get("draft", "")
        numbers = set(re.findall(r"(?:#|\b(?:PR|pull request)\s+)([0-9]+)\b", brief, re.I))
        if _pr_links(brief) - {url} or numbers - {url.rsplit("/", 1)[1]}:
            raise _Clarification("The draft and your link refer to different pull requests. Which PR should I use?")
    return tasks, recovered


def _chat_completion(config: dict, messages: list[dict]) -> dict:
    profile = resolve_model(config, "chat")
    limit = min(config.get("_attempt_timeout", _ATTEMPT_TIMEOUT), _ATTEMPT_TIMEOUT)
    return request_json(profile, messages, timeout_limit=limit, max_bytes=256 * 1024)


def _proposal(config, messages, links, repos, caps):
    answer = _chat_completion(config, messages)
    reply = answer["reply"]
    try:
        tasks, recovered = _complete_pr_link(answer.get("tasks", []), links)
        plan = validate_plan(tasks, repos, caps)
    except (TaskPolicyError, PlanError):
        raise
    except (ValueError, TypeError, AttributeError, RecursionError):
        raise PlanError("Each task needs a supported type, repository, title, brief and valid settings.") from None
    if recovered:
        reply = (f"I filled in the missing PR link from your latest message. The proposal targets "
                 f"{_repo_from_pr_url(recovered)} #{recovered.rsplit('/', 1)[1]}. Nothing has started yet.")
    return reply, plan


def _plan_messages(config: dict, chat: dict, caps: dict, links: set[str]) -> list[dict]:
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
        "attachment": chat["draft"],
        "target_hint": next(iter(links)) if len(links) == 1 else chat["pr_url"] or chat["target_repo"],
        "proposal": chat["tasks"], "already_submitted": submitted,
    }
    messages = [{"role": "system", "content": _PLANNER + json.dumps(settings)}, *chat["messages"][:-1]]
    messages.append({
        "role": "user", "content": f'Conversation data:\n{json.dumps(context, ensure_ascii=False)}'
        f'\n\nUser message:\n{chat["messages"][-1]["content"]}',
    })
    return messages


def ask_agent(config: dict, messages: list[dict]) -> tuple[str, str]:
    answer = _chat_completion(config, messages)
    # A clarification can leave the user's current draft unchanged.
    try:
        draft = draft_text(answer.get("draft", ""))
    except ValueError:
        raise PlanError("Return the draft as a Markdown string of at most 32 KiB without NUL bytes.") from None
    return answer["reply"], draft


def _draft_messages(chat: dict) -> list[dict]:
    context = json.dumps({key: chat[key] for key in ("job_type", "target_repo", "pr_url", "draft")})
    messages = [{"role": "system", "content": _INSTRUCTIONS}]
    messages.extend({"role": item["role"], "content": item["content"]} for item in chat["messages"])
    # Uploaded text belongs to the user role even when revising an existing draft.
    messages[-1]["content"] = f'Current task data:\n{context}\n\nUser message:\n{messages[-1]["content"]}'
    return messages


def _attempt(config, messages, chat, caps, links):
    try:
        if "tasks" in chat:
            reply, result = _proposal(config, messages, links, chat["session_repos"], caps)
        else:
            reply, result = ask_agent(config, messages)
        if not isinstance(reply, str) or not reply.strip() or "\x00" in reply or len(reply.encode()) > MAX_MESSAGE_BYTES:
            raise PlanError("Return a short, non-empty reply of at most 8 KiB without NUL bytes.")
        return reply, result
    except (TaskPolicyError, PlanError):
        raise
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError):
        raise PlanError("The model didn't return a complete JSON reply.") from None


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
        links = _pr_links(chat["messages"][-1]["content"])
        messages = _plan_messages(config, chat, caps, links)
    else:
        checked_job_type(chat["job_type"], caps)
        links = set()
        messages = _draft_messages(chat)

    max_wait = _MAX_ATTEMPTS * _ATTEMPT_TIMEOUT
    has_models = all(key in config for key in ("endpoints", "models", "routing"))
    configured_timeout = resolve_model(config, "chat").timeout if has_models else config.get("task_timeout", max_wait)
    remaining = min(configured_timeout, max_wait)
    deadline = time.monotonic() + remaining
    instructions = messages[0]["content"]
    errors = []
    while True:
        try:
            attempt = config | {"_attempt_timeout": min(remaining, _ATTEMPT_TIMEOUT)}
            reply, result = _attempt(attempt, messages, chat, caps, links)
            break
        except (PlanError, TimeoutError) as exc:
            errors.append("The model timed out. Keep the reply concise." if isinstance(exc, TimeoutError) else str(exc))
            if len(errors) >= _MAX_ATTEMPTS:
                raise
            if read_chat(root, chat["conversation_id"])["revision"] != chat["revision"]:
                return
            if is_session_revoked(Path(config["data_dir"]) / "mcp-auth", chat["session_id"]):
                raise _Clarification("This session was revoked. Check your session access before retrying.") from None
            remaining = int(deadline - time.monotonic())
            if remaining < 1:
                raise
            # Carry all validation feedback forward, never unvalidated provider output.
            feedback = "\n".join(f"Attempt {i}: {error}" for i, error in enumerate(errors, 1))
            prompt = (f"{instructions}\nEarlier attempts failed.\n{feedback}\n"
                      f"Attempt {len(errors) + 1} of {_MAX_ATTEMPTS}. Correct all of these errors. "
                      "Keep the user's scope and targets. If you need clarification, explain the problem "
                      "and ask one question without proposing new work.")
            messages = [{"role": "system", "content": prompt}, *messages[1:]]

    append_message(chat, "assistant", reply)
    if "tasks" in chat:
        chat["tasks"] = result
    elif result.strip():
        chat["draft"] = result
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
    if isinstance(exc, HarnessError):
        return "The model configuration or API key environment variable is unavailable. Check Config and the worker environment."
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
            if config.get("mcp", {}).get("enabled") and (process_turn(config) or process_diagnosis(config)):
                continue
        except (ValueError, KeyError, OSError) as exc:
            print(f"Draft storage unavailable ({type(exc).__name__})", file=sys.stderr)
        stop.wait(1)
