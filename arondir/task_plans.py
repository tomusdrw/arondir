"""Validate the agent's complete proposal before showing or dispatching it."""

from __future__ import annotations

import json

from .coordination import AUTORESEARCH, REVIEW, SOURCE, _source, _validate_text
from .task_specs import (
    BODY_KEYS, OPTIONS, PR_TYPES, TaskPolicyError, _intersect_repo_patterns, checked_job_type, checked_repo, draft_text,
    normalize_options,
)

MAX_PLAN_TASKS = 8
MAX_PLAN_BYTES = 64 * 1024
MAX_SUBMITTED_TASKS = 32
_FIELDS = {"title", "job_type", "target_repo", "pr_url", "pr_from", "depends_on", "draft", "options"}


class PlanError(ValueError):
    """A fixed validation hint safe to share with the planner and the user."""


def validate_plan(tasks: list, repos: list[str] | None, caps: dict) -> list[dict]:
    if not isinstance(tasks, list) or len(tasks) > MAX_PLAN_TASKS:
        raise PlanError(f"A proposal can contain up to {MAX_PLAN_TASKS} tasks.")
    plan = []
    for item in tasks:
        if not isinstance(item, dict) or item.keys() - _FIELDS:
            raise PlanError("The proposal contains invalid task fields.")
        kind = checked_job_type(item.get("job_type"), caps)
        draft = draft_text(item.get("draft"))
        if not draft.strip():
            raise PlanError("Each task needs a brief.")
        title = _validate_text(item.get("title"), "title", max_bytes=256)
        deps = item.get("depends_on", [])
        source = item.get("pr_from")
        # Only backward, one-based references can be translated to job IDs.
        if not isinstance(deps, list) or len(deps) > len(plan):
            raise PlanError("Task dependencies must refer to earlier tasks in the proposal.")
        refs = deps + ([source] if source is not None else [])
        if any(type(n) is not int or not 1 <= n <= len(plan) for n in refs):
            raise PlanError("Reference an earlier task in this proposal.")
        url = item.get("pr_url")
        repo = item.get("target_repo")
        if source is not None:
            parent = plan[source - 1]
            if (kind != REVIEW or url is not None or parent["job_type"] not in ("implementation", AUTORESEARCH)
                    or not parent["options"].get("open_pr", True)):
                raise PlanError("A review needs a task that can open a pull request.")
            expected = parent["target_repo"]
        elif kind in PR_TYPES:
            url = _source(url, "pull")
            expected = SOURCE.fullmatch(url)[1]
        elif url is not None:
            raise PlanError("Only PR reviews and maintenance tasks can specify a pull request.")
        else:
            expected = repo
        repo = checked_repo(repo or expected, repos, caps)
        if expected and repo != expected.lower():
            raise PlanError("The pull request belongs to a different repository.")
        options = normalize_options(kind, repo, item.get("options", {}), caps, repos)
        if options.pop("title", title) != title:
            raise PlanError("Use a single title for each task.")
        if options.get("publish_review") or options.get("initial_instruction"):
            raise TaskPolicyError("The planner cannot publish feedback or steer an existing PR.",
                                  "I can propose a private review or PR maintenance. Publishing a review or "
                                  "sending an immediate instruction requires a separate action.")
        plan.append({
            "job_type": kind, "title": title, "draft": draft, "target_repo": repo,
            "pr_url": url, "pr_from": source, "depends_on": sorted(set(refs)), "options": options,
        })
    if len(json.dumps(plan, ensure_ascii=False).encode()) > MAX_PLAN_BYTES:
        raise PlanError("The combined task descriptions and settings exceed 64 KiB.")
    return plan


def task_payload(task: dict) -> dict:
    kind = task["job_type"]
    payload = {
        "job_type": kind, "target_repo": task["target_repo"],
        BODY_KEYS.get(kind, "spec"): task["draft"], **task["options"],
    }
    if task.get("title"):
        payload.setdefault("title", task["title"])
    if task["pr_url"]:
        payload["pr_url"] = task["pr_url"]
    return payload


def planning_context(caps: dict, repos: list[str] | None) -> dict:
    allowed = {}
    for kind in sorted(caps["supported_job_types"]):
        try:
            checked_job_type(kind, caps)
        except ValueError:
            continue
        allowed[kind] = sorted(OPTIONS.get(kind, set()) - {"publish_review", "initial_instruction", "title"})
    research = caps.get("autoresearch", {})
    return {
        "repositories": _intersect_repo_patterns(caps["allowed_repos"], repos),
        "task_types_and_optional_settings": allowed,
        "research_limits": {k: research[k] for k in ("max_minutes_limit", "max_iterations_limit") if k in research},
    }
