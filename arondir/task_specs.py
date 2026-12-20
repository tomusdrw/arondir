"""Validate the editable part of a task, separate from authority to run it."""

from __future__ import annotations

import yaml

from .autoresearch_store import _valid_branch, validate_submission
from .coordination import AUTORESEARCH, PR_MAINTENANCE, REVIEW, SOURCE, _repo, _source, _Spec, _validate_text
from .inbox import _repo_allowed

MAX_SPEC_BYTES = 32 * 1024
PR_TYPES = {REVIEW, PR_MAINTENANCE}
ALIASES = {"review": REVIEW, "handoff_pr": PR_MAINTENANCE, "handover": PR_MAINTENANCE}
BODY_KEYS = {AUTORESEARCH: "goal", PR_MAINTENANCE: "context", REVIEW: "scope"}
OPTIONS = {
    "implementation": {"base_branch", "title", "source_issue_url"},
    REVIEW: {"publish_review"},
    PR_MAINTENANCE: {"initial_instruction"},
    AUTORESEARCH: {
        "base_branch", "public_title", "max_iterations", "max_minutes", "open_pr",
        "measure_cmd", "checks_cmd", "metric_name", "metric_unit", "metric_direction",
    },
}


class TaskPolicyError(ValueError):
    """Keep model-supplied names out of the advice we add to a conversation."""

    def __init__(self, message, advice):
        super().__init__(message)
        self.advice = advice


def _pattern_within(pattern: str, allowed_patterns: list[str]) -> bool:
    if not isinstance(pattern, str) or "/" not in pattern:
        return False
    pat_low = pattern.lower()
    if pat_low.endswith("/*"):
        owner = pat_low[:-2]
        return any(
            isinstance(allowed, str) and allowed.lower() == f"{owner}/*"
            for allowed in allowed_patterns
        )
    return _repo_allowed(pat_low, allowed_patterns)


def _intersect_repo_patterns(
    server_repos: list[str],
    session_repos: list[str] | None,
) -> list[str]:
    if session_repos is None:
        return list(server_repos)
    effective: list[str] = []
    seen: set[str] = set()
    for pat in (*session_repos, *server_repos):
        if not isinstance(pat, str):
            continue
        low = pat.lower()
        if low in seen:
            continue
        if _pattern_within(pat, server_repos) and _pattern_within(pat, session_repos):
            seen.add(low)
            effective.append(pat)
    return effective


def checked_job_type(job_type: str, caps: dict) -> str:
    if not isinstance(job_type, str) or not job_type.strip():
        raise ValueError("job_type must be a non-empty string")
    kind = ALIASES.get(job_type, job_type)
    if kind == PR_MAINTENANCE and not caps.get("allow_pr_maintenance", True):
        raise TaskPolicyError("pr_maintenance is disabled by server policy",
                              "PR maintenance is disabled. Check allow_pr_maintenance in the worker settings.")
    if kind == AUTORESEARCH and caps.get("autoresearch", {}).get("enabled") is False:
        raise TaskPolicyError("autoresearch is disabled by server policy",
                              "Autoresearch is disabled. Check the worker's autoresearch settings.")
    if caps.get("worker_ready") and kind not in caps.get("supported_job_types", []):
        raise ValueError(f"unsupported job_type: {job_type}")
    return kind


def checked_repo(repo: str, repos: list[str] | None, caps: dict, role: str = "target") -> str:
    name = _repo(repo).lower()
    if not _repo_allowed(name, caps.get("allowed_repos", [])):
        raise TaskPolicyError(
            f"{role} repository {name} is not in allowed_repos",
            "The repository is outside the worker's allowed_repos. Check the repository name or use "
            "Save & apply in Config if the repository should be allowed. Then retry here.",
        )
    if repos is not None and not _repo_allowed(name, repos):
        raise TaskPolicyError(
            f"{role} repository {name} is outside session repository scope",
            "This session cannot access the repository. Which repository in your session should I use?",
        )
    return name


def draft_text(text: str) -> str:
    # HTML forms expand textarea newlines to CRLF, including unchanged uploads.
    if isinstance(text, str):
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not isinstance(text, str) or "\x00" in text or len(text.encode()) > MAX_SPEC_BYTES:
        raise ValueError("Use UTF-8 Markdown up to 32 KiB without NUL bytes.")
    return text


def _parse_spec(spec: str) -> tuple[dict, str]:
    text = draft_text(spec.removeprefix("\ufeff"))
    if text.partition("\n")[0].strip() != "---":
        return {}, text
    try:
        parsed = _Spec.read(text, allow_aliases=False)
    except (yaml.YAMLError, ValueError, RecursionError, OverflowError) as exc:
        raise ValueError("Invalid YAML frontmatter. Check the fields and closing --- line.") from exc
    return parsed.raw, parsed.body


def target_hint(target: str, repos: list[str] | None, caps: dict) -> tuple[str, str | None]:
    if len(target) > 2048:
        raise ValueError("Task target is too long.")
    url = _source(target, "pull") if target.startswith("https://") else None
    return checked_repo(SOURCE.fullmatch(url)[1] if url else target, repos, caps), url


def prepare_task(job_type: str | None, target: str, spec: str, caps: dict, repos: list[str] | None) -> dict:
    meta, draft = _parse_spec(spec)
    if len(target) > 2048:
        raise ValueError("Task target is too long.")
    file_type = meta.get("work_type")
    kind = checked_job_type(job_type if job_type is not None else file_type or "implementation", caps)
    if file_type is not None and checked_job_type(file_type, caps) != kind:
        raise ValueError("The selected task differs from the file's work_type.")
    pr_url = None
    if kind in PR_TYPES:
        file_url = meta.get("source_pr_url")
        pr_url = _source(target or file_url, "pull")
        if file_url is not None and _source(file_url, "pull") != pr_url:
            raise ValueError("The selected pull request differs from the file.")
        target = SOURCE.fullmatch(pr_url)[1]
        if not draft.strip():
            verb = "Review" if kind == REVIEW else "Maintain"
            draft = f"{verb} pull request {pr_url}."
    repo = checked_repo(target or meta.get("target_repo"), repos, caps)
    if "target_repo" in meta and _repo(meta["target_repo"]).lower() != repo:
        raise ValueError("The selected repository differs from the file's target_repo.")
    # Publication, steering and merge authority never come from a file.
    allowed = OPTIONS.get(kind, set()) - {"publish_review", "initial_instruction"}
    options = {k: meta[k] for k in allowed if k in meta}
    return {
        "job_type": kind, "target_repo": repo, "pr_url": pr_url, "draft": draft,
        "options": normalize_options(kind, repo, options, caps, repos),
    }


def normalize_options(kind: str, repo: str, options: dict, caps: dict, repos: list[str] | None) -> dict:
    if not isinstance(options, dict) or options.keys() - OPTIONS.get(kind, set()):
        raise ValueError(f"Unsupported option for {kind}.")
    if kind == AUTORESEARCH:
        # Validate budgets and commands even when the goal is still being drafted.
        if not all(isinstance(v, (str, bool, int)) for v in options.values()):
            raise ValueError("Invalid autoresearch option.")
        task = validate_submission({"repo": repo, "goal": "Draft", **options}, caps)
        return {k: v for k, v in task.items() if k in OPTIONS[kind] and v is not None}
    if kind == REVIEW:
        publish = options.get("publish_review", False)
        if type(publish) is not bool:
            raise ValueError("publish_review must be a boolean")
        return {"publish_review": publish}
    if not all(isinstance(value, str) for value in options.values()):
        raise ValueError("Task settings must be text.")
    result = {}
    if branch := options.get("base_branch"):
        if not _valid_branch(branch):
            raise ValueError("Invalid base_branch ref name.")
        result["base_branch"] = branch
    if issue := options.get("source_issue_url"):
        if len(issue) > 2048:
            raise ValueError("Source issue URL is too long.")
        url = _source(issue, "issues")
        checked_repo(SOURCE.fullmatch(url)[1], repos, caps, "source")
        result["source_issue_url"] = url
    if title := options.get("title"):
        result["title"] = _validate_text(title, "title", max_bytes=256)
    if instruction := options.get("initial_instruction"):
        result["initial_instruction"] = _validate_text(
            instruction, "initial_instruction", max_bytes=8192, allow_newlines=True,
        )
    return result
