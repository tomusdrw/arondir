"""Read the latest worker runs, keeping background checks out of task history."""

import hashlib
import json
import math
import os
import re
import stat
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import NamedTuple

from .autoresearch_store import JOB_ID_RE, read_state, sanitize_diagnostic_text
from .github import REPO, SOURCE
from .inbox import _is_valid_id
from .session_log import latest_session_time

RUN = re.compile(r"run-([0-9a-f]{32})\.jsonl")
_TERMINAL_EVENTS = ("run.finished", "run.failed", "job.failed")
_PASS_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_ERROR_TYPE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,79}")
_FRAME_RE = re.compile(r"[A-Za-z0-9_.-]+\.py:[1-9][0-9]{0,7} [A-Za-z_<>][A-Za-z0-9_<>.]{0,79}")
_QUEUE_FAULT_EVENTS = frozenset({
    "coordination_unavailable", "invalid_spec", "identity_conflict",
    "assignment_deferred", "assignment_blocked", "repo_unavailable",
})
_JOB_EVENTS = frozenset({
    "job.started", "job.finished", "job.failed", "workflow",
    "sandbox_started", "sandbox_finished", "pi_event", "harness_event",
})
SANDBOX_STATUSES = frozenset({"timeout", "cancelled", "output_limit", "error"})
_MCP_CONTROL_EVENTS = frozenset({
    "mcp_job_submitted", "mcp_job_clarified", "mcp_job_steered", "mcp_job_cancelled",
})
_STAGE_TITLES = {
    "discovering_checks": "Finding project checks",
    "correcting_response": "Correcting the agent’s reply",
    "planning": "Planning",
    "implementing": "Implementation",
    "project_setup": "Project setup",
    "verification": "Verification",
    "repairing": "Agent repair",
    "reviewing": "Code review",
    "maintaining": "PR maintenance",
    "autoresearch": "Experiments",
}
_REVIEW_PHASES = {
    "preparing": "Preparing review",
    "verifying_findings": "Verifying blocking findings",
    "publishing": "Publishing review",
}
HISTORY_SIZE = 30


@dataclass(frozen=True)
class FailureSummary:
    headline: str = ""
    detail: str = ""
    full_error: str = ""
    error_type: str = ""
    location: str = ""
    frames: tuple[str, ...] = ()


@dataclass(frozen=True)
class AttemptEntry:
    id: str
    status: str
    color: str
    updated: str | None
    summary: str
    newer: bool = False


def valid_error_type(value: object) -> str:
    if isinstance(value, str) and _ERROR_TYPE_RE.fullmatch(value):
        return value
    return ""


def valid_frames(event: dict) -> tuple[str, ...]:
    frames = event.get("frames") if isinstance(event, dict) else None
    if not isinstance(frames, list) or not frames:
        return ()
    return tuple(item for item in frames if isinstance(item, str) and _FRAME_RE.fullmatch(item))


def last_frame(event: dict) -> str:
    frames = valid_frames(event)
    return frames[-1] if frames else ""


def clean_text(value: object, max_chars: int = 240) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    return " ".join(sanitize_diagnostic_text(value, max_chars=max_chars).split())


def safe_event_fields(event: dict, *, volatile: bool = True) -> list[tuple[str, object]]:
    """Return validated allowlisted (key, value) pairs for one trace event."""
    name = event.get("event")
    if not isinstance(name, str) or not name:
        return []
    pairs: list[tuple[str, object]] = []

    def add_str(key: str, *, clean: bool = False, max_chars: int = 240) -> None:
        val = event.get(key)
        if not isinstance(val, str) or not val.strip():
            return
        text = clean_text(val, max_chars=max_chars) if (clean or not volatile) else val
        if text:
            pairs.append((key, text))

    def add_int(key: str, *, lo: int | None = None, hi: int | None = None) -> None:
        val = event.get(key)
        if type(val) is int and (lo is None or val >= lo) and (hi is None or val <= hi):
            pairs.append((key, val))

    def add_num(key: str) -> None:
        val = event.get(key)
        if not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(val):
            pairs.append((key, val))

    if name == "run.started":
        add_str("command", max_chars=64)
    elif name in ("run.failed", "job.failed"):
        if err_type := valid_error_type(event.get("error_type")):
            pairs.append(("error_type", err_type))
        add_str("error", clean=True, max_chars=500 if volatile else 400)
        if volatile and (loc := last_frame(event)):
            pairs.append(("location", loc))
    elif name == "github":
        add_str("operation", max_chars=64)
        add_str("endpoint", max_chars=64)
        add_int("exit_status")
        add_int("http_status", lo=100, hi=599)
        add_str("reason", clean=True, max_chars=160 if volatile else 200)
        if volatile:
            add_num("elapsed")
    elif name == "target_git":
        add_str("operation", max_chars=64)
        add_int("exit_status")
        if volatile:
            add_num("elapsed")
        add_str("reason", clean=True, max_chars=300 if volatile else 200)
    elif name == "sandbox_finished":
        status = event.get("status")
        if type(status) is int or (isinstance(status, str) and status in SANDBOX_STATUSES):
            pairs.append(("status", status))
        if volatile:
            add_int("duration_ms")
    elif name == "sandbox_started":
        add_str("model_label", max_chars=120)
        add_str("endpoint", max_chars=120)
    elif name == "repair.finished":
        add_int("repair_round")
        if volatile:
            add_int("duration_ms")
    elif name == "workflow":
        add_int("check_number")
        add_int("exit_status")
        phase = event.get("review_phase")
        if isinstance(phase, str) and phase in _REVIEW_PHASES:
            pairs.append(("review_phase", phase))
        pass_name = event.get("pass_name")
        if isinstance(pass_name, str) and _PASS_NAME_RE.fullmatch(pass_name):
            pairs.append(("pass_name", pass_name))
        add_int("pass_index")
        add_int("pass_total")
    elif name == "model_endpoint_error":
        add_str("detail", clean=True, max_chars=240)
    elif name == "alert.suppressed" and volatile:
        add_str("reason", clean=True)
    elif name == "alert.delivered" and volatile:
        add_str("backend")
        add_str("kind")
    elif name == "alert.failed" and volatile:
        add_str("backend")
        if err_type := valid_error_type(event.get("error_type")):
            pairs.append(("error_type", err_type))
        add_str("error", clean=True, max_chars=300)
        add_int("refused_count")
    elif name in (
        "preparation_cache_prune_failed", "autoresearch_state_prune_failed",
        "autoresearch.state_read_failed", "job.failure_state_error",
    ):
        if err_type := valid_error_type(event.get("error_type")):
            pairs.append(("error_type", err_type))
        add_str("error", clean=True, max_chars=300)
    elif name == "review_discovery_failed":
        add_str("reason", clean=True)
        add_int("count")
    elif name == "review_scan_failed":
        add_str("pull", clean=True, max_chars=120)
        add_str("reason", clean=True)
    elif name in (
        "review_check_failed", "review_check_progress_failed",
        "review_reaction_failed", "review_pr_reaction_failed",
    ):
        add_int("number")
    elif name == "repo_unavailable":
        if volatile:
            add_str("assignment", clean=True, max_chars=120)
        add_str("kind", max_chars=32)
        add_str("renamed_to", clean=True, max_chars=120)
        add_int("backoff_seconds", lo=0)
        add_str("reason", clean=True)
    elif name == "repo_backoff_skipped":
        if volatile:
            add_str("assignment", clean=True, max_chars=120)
        add_str("kind", max_chars=32)
        add_int("retry_in_seconds", lo=0)
    elif name in _QUEUE_FAULT_EVENTS:
        add_str("path", clean=True, max_chars=120)
        if volatile:
            add_str("assignment", clean=True, max_chars=120)
        add_str("reason", clean=True)
    elif name == "monitor.selected":
        add_int("selected")
        add_int("eligible")
    elif name == "job.dispatched" and volatile:
        add_str("assignment", clean=True, max_chars=120)
        add_str("job_run_id")
    elif name == "rules_file_warning":
        add_str("reason", clean=True, max_chars=160)
    return pairs


def _sentence(text: str) -> str:
    if not text:
        return ""
    return text if text.endswith((".", "!", "?")) else f"{text}."


def describe_failure(events: list[dict], *, check: str = "", stage: str = "", last_step=None) -> FailureSummary:
    """Build a secret-redacted failure explanation from trace error and event fields."""
    report_idx = len(events)
    report = {}
    for i in range(len(events) - 1, -1, -1):
        if events[i].get("event") in ("job.failed", "run.failed"):
            report_idx = i
            report = events[i]
            break
    error_type = valid_error_type(report.get("error_type"))
    frames = valid_frames(report)
    location = frames[-1] if frames else ""
    raw_error = (
        sanitize_diagnostic_text(report.get("error"), max_chars=4000)
        if isinstance(report.get("error"), str)
        else ""
    )
    if raw_error.strip() == error_type:
        raw_error = ""

    if last_step and last_step.failed:
        headline = f"{last_step.title} timed out" if last_step.status == "timeout" else f"{last_step.title} failed"
    elif check:
        headline = f"{check} failed"
    elif stage in _STAGE_TITLES:
        headline = f"{_STAGE_TITLES[stage]} failed"
    else:
        headline = "Run failed"

    detail = ""
    full_error = ""
    if raw_error:
        lines = [ln.strip() for ln in raw_error.splitlines() if ln.strip()]
        if len(lines) == 1:
            detail = _sentence(lines[0][:240])
            if len(lines[0]) > 240:
                full_error = raw_error
        elif len(lines) == 2 and len(lines[0]) + len(lines[1]) + 3 <= 240:
            detail = _sentence(f"{lines[0]} — {lines[1]}")
        elif lines:
            detail = _sentence(lines[0][:240])
            full_error = raw_error
    if not detail:
        sandbox_stage = None
        for event in reversed(events[:report_idx]):
            name = event.get("event")
            if name == "model_endpoint_error":
                if text := clean_text(event.get("detail"), 240):
                    detail = _sentence(text)
                    break
                continue
            if sandbox_stage is not None:
                # Only look past a failed sandbox for an immediately preceding model error in the same stage.
                if name == "sandbox_started" or (event.get("stage") and event.get("stage") != sandbox_stage):
                    break
                continue
            if name == "github":
                exit_status = event.get("exit_status")
                reason = clean_text(event.get("reason"), 160)
                if (type(exit_status) is int and exit_status != 0) or reason:
                    op = clean_text(event.get("operation"), 32)
                    ep = clean_text(event.get("endpoint"), 48)
                    target = f"GitHub {op} {ep}" if op and ep else (f"GitHub {op}" if op else "GitHub request")
                    http_status = event.get("http_status")
                    if reason == "timeout":
                        detail = f"{target} timed out."
                    elif reason:
                        detail = f"{target} failed ({reason})."
                    elif type(http_status) is int and 100 <= http_status <= 599:
                        detail = f"{target} failed (HTTP {http_status})."
                    else:
                        detail = f"{target} failed (exit code {exit_status})."
                    break
            elif name == "target_git":
                exit_status = event.get("exit_status")
                reason = (
                    sanitize_diagnostic_text(event.get("reason"), max_chars=4000)
                    if isinstance(event.get("reason"), str)
                    else ""
                )
                if (type(exit_status) is int and exit_status != 0) or reason == "timeout":
                    op = clean_text(event.get("operation"), 32) or "command"
                    if reason == "timeout":
                        detail = f"Git {op} timed out."
                    elif reason:
                        first_line = reason.splitlines()[0].strip()
                        headline_msg = f"Git {op} failed (exit code {exit_status}): {first_line}"
                        detail = _sentence(headline_msg[:240])
                        if "\n" in reason or len(headline_msg) > 240:
                            full_error = reason
                    else:
                        detail = f"Git {op} failed (exit code {exit_status})."
                    break
            elif name == "review_scan_failed":
                reason = clean_text(event.get("reason"), 200)
                pull = clean_text(event.get("pull"), 120)
                if pull and reason:
                    detail = _sentence(f"Failed to inspect {pull}: {reason}")
                elif reason:
                    detail = _sentence(reason)
                elif pull:
                    detail = f"Failed to inspect {pull}."
                if detail:
                    break
            elif name == "review_discovery_failed":
                if reason := clean_text(event.get("reason"), 200):
                    count = event.get("count")
                    suffix = f" ({count} repositories)" if type(count) is int and count > 0 else ""
                    detail = _sentence(f"{reason}{suffix}")
                    break
            elif name == "repo_unavailable":
                if reason := clean_text(event.get("reason"), 200):
                    detail = _sentence(reason)
                    break
            elif name in _QUEUE_FAULT_EVENTS:
                if reason := clean_text(event.get("reason"), 200):
                    label = name.replace("_", " ").capitalize()
                    path = clean_text(event.get("path"), 120)
                    prefix = f"{label} ({path})" if path else label
                    detail = _sentence(f"{prefix}: {reason}")
                    break
            elif name == "sandbox_finished":
                status = event.get("status")
                if (type(status) is int and status != 0) or status in ("error", "output_limit", "timeout"):
                    sandbox_stage = event.get("stage") if isinstance(event.get("stage"), str) else ""

    if not detail and last_step and last_step.failed:
        if last_step.status == "timeout":
            if type(last_step.duration) is int and last_step.duration >= 0:
                from .ui import format_duration_ms
                detail = f"Timed out after {format_duration_ms(last_step.duration)}."
            else:
                detail = "Timed out."
        elif last_step.status == "output_limit":
            detail = "Exceeded the sandbox output limit."
        elif type(last_step.status) is int:
            detail = f"Sandbox exited with code {last_step.status}."

    return FailureSummary(
        headline=headline,
        detail=detail,
        full_error=full_error,
        error_type=error_type,
        location=location,
        frames=frames,
    )


def _failure_summary_text(events: list[dict], *, check: str = "", stage: str = "") -> str:
    info = describe_failure(events, check=check, stage=stage)
    if info.detail:
        return info.detail
    if info.error_type and info.location:
        return f"{info.error_type} ({info.location})"
    if info.error_type:
        return info.error_type
    return ""


def _check_failure_key(check: str, summary: str) -> str:
    if not check or not summary:
        return ""
    return hashlib.sha256(f"{check}\0{summary}".encode()).hexdigest()[:16]


def review_step_label(event: dict) -> str:
    """Format a validated human-readable label for a reviewing workflow event."""
    if not isinstance(event, dict) or event.get("stage") != "reviewing":
        return ""
    phase = event.get("review_phase")
    if isinstance(phase, str) and phase in _REVIEW_PHASES:
        return _REVIEW_PHASES[phase]
    raw_name = event.get("pass_name")
    pass_name = raw_name if isinstance(raw_name, str) and _PASS_NAME_RE.fullmatch(raw_name) else ""
    idx = event.get("pass_index")
    total = event.get("pass_total")
    if type(idx) is int and type(total) is int and 1 <= idx <= total <= 16:
        if total > 1:
            return f"Review pass {idx}/{total} · {pass_name}" if pass_name else f"Review pass {idx}/{total}"
        return f"Code review · {pass_name}" if pass_name and pass_name != "default" else "Code review"
    if pass_name:
        return f"Code review · {pass_name}" if pass_name != "default" else "Code review"
    return ""


def recent_events(path):
    # Long-running jobs can have large traces. Drop partial records at both ends.
    with path.open("rb") as stream:
        end = stream.seek(0, 2)
        start = max(0, end - 131072)
        stream.seek(start)
        if start:
            stream.readline(end - start)
        lines = stream.read(131072).splitlines(keepends=True)
    records = []
    for line in lines[-120:]:
        if not line.endswith(b"\n"):
            continue
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(event, dict):
            records.append(event)
    return records


def _event_time(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _recent(dt: datetime | None, *, max_age_seconds: int = 1800) -> bool:
    return dt is not None and abs((datetime.now(UTC) - dt).total_seconds()) <= max_age_seconds


def _failed(events):
    return any(
        e.get("event") in ("job.failed", "run.failed") or e.get("blocker") or e.get("success") is False
        for e in events
    )


def _run_status(events: list[dict], *, active: bool) -> tuple[str, str, str]:
    latest = events[-1] if events else {}
    if _failed(events):
        return "Attention", "attention", "ui-mark ui-mark-danger"
    if latest.get("event") == "run.finished":
        return "Finished", "", "ui-mark"
    if active:
        return "In progress", "open", "ui-mark ui-mark-info"
    return "Incomplete", "warn", "ui-mark ui-mark-warn"


def source_for_url(repo: str, value: object) -> tuple[str, str, str]:
    """Return canonical (url, label, number) for a validated GitHub PR or issue in repo."""
    if not isinstance(value, str) or not REPO.fullmatch(repo) or repo.split("/")[1] in (".", ".."):
        return "", "", ""
    target = SOURCE.fullmatch(value.strip().rstrip("/"))
    if not target or target["repo"].casefold() != repo.casefold():
        return "", "", ""
    label = "PR" if target["kind"] == "pull" else "Issue"
    return f'https://github.com/{target["repo"]}/{target["kind"]}/{target["number"]}', label, target["number"]


def issue_for_url(allowed, value: object) -> tuple[str, str, str]:
    """Return canonical (url, 'Issue', number) for a GitHub issue in any allowed repository."""
    from .inbox import _repo_allowed

    if not isinstance(value, str):
        return "", "", ""
    target = SOURCE.fullmatch(value.strip().rstrip("/"))
    if not target or target["kind"] != "issues" or not _repo_allowed(target["repo"], allowed):
        return "", "", ""
    return f'https://github.com/{target["repo"].lower()}/issues/{target["number"]}', "Issue", target["number"]


def _run_source(repo: str, events: list[dict]) -> tuple[str, str, str]:
    for key in ("pr", "issue"):
        for event in reversed(events):
            found = source_for_url(repo, event.get(key))
            if found[0]:
                return found
    return "", "", ""


def _run_ref(events: list[dict], repo: str = "") -> str:
    for event in reversed(events):
        for key in ("pr", "issue"):
            val = event.get(key)
            if val not in (None, ""):
                text = str(val).strip()
                if text.startswith("https://"):
                    target = SOURCE.fullmatch(text.rstrip("/"))
                    if target and (not repo or target["repo"].casefold() == repo.casefold()):
                        return f'#{target["number"]}'
                    continue
                match = re.fullmatch(r"#?([1-9][0-9]*)", text)
                if match:
                    return f"#{match[1]}"
    return ""


def _run_blocker(events: list[dict]):
    return next((e["blocker"] for e in reversed(events) if e.get("blocker")), None)


def _last(events, key):
    return next((e[key] for e in reversed(events) if isinstance(e.get(key), str) and e[key]), "")


def _latest_job(events):
    """A supervisor trace can contain several assignments, even for one repository."""
    seen_report = False
    for i in range(len(events) - 1, -1, -1):
        name = events[i].get("event")
        if name == "job.started":
            return events[i:]
        if name in ("job.finished", "job.failed"):
            if seen_report:
                return events[i + 1:]
            seen_report = True
    return events


def experiment_state(state_dir, run):
    """Only use a snapshot published for this run, even across a restart."""
    if not state_dir or run.check or not JOB_ID_RE.fullmatch(run.research):
        return None
    try:
        state = read_state(state_dir, run.research)
    except (OSError, ValueError):
        return None
    if (not state or state.get("job_id") != run.research or state.get("run_id") != run.id
            or (run.repo and state.get("repo") != run.repo)):
        return None
    return state


def _task_ref(job_id: str, research: str, job: str) -> str:
    if _is_valid_id(job_id):
        return f"mcp:{job_id}"
    if JOB_ID_RE.fullmatch(research):
        return f"research:{research}"
    if isinstance(job, str) and 0 < len(job) <= 128 and not any(ord(c) < 32 for c in job):
        return f"job:{job}"
    return ""


def _extract_research_id(events: list[dict]) -> tuple[str, str]:
    research = _last(events, "research_id")
    job_id = next((
        e["job_id"] for e in reversed(events)
        if e.get("event") not in _MCP_CONTROL_EVENTS and isinstance(e.get("job_id"), str) and e["job_id"]
    ), "")
    # Older Autoresearch workers put the experiment ID on workflow events only.
    if not research:
        research = next((
            e["job_id"] for e in reversed(events)
            if e.get("event") == "workflow" and e.get("stage") in ("researching", "verifying")
            and isinstance(e.get("job_id"), str) and JOB_ID_RE.fullmatch(e["job_id"])
        ), "")
        if research and job_id == research:
            job_id = ""
    return research, job_id


def _events_task_ref(job_events: list[dict]) -> str:
    research, job_id = _extract_research_id(job_events)
    return _task_ref(job_id, research, _last(job_events, "job"))


def _check_kind(events, command, *, occupied=False):
    # A maintenance assignment and a periodic follow-up can have the same
    # work type. It is the command that distinguishes them.
    if command == "monitor" or any(e.get("event") == "monitor.selected" for e in events):
        return "PR monitor"
    if occupied or any(
        e.get("executed_job") is True
        or e.get("job")
        or e.get("event") in _JOB_EVENTS
        or (e.get("event") not in _MCP_CONTROL_EVENTS and (e.get("job_id") or e.get("research_id")))
        for e in events
    ):
        return ""
    if command in ("reviews", "review-events"):
        return "Review scan"
    if any(e.get("event") == "job.dispatched" for e in events):
        return "Task dispatch"
    if any(e.get("event") in ("queue.idle", "intake.missing") for e in events):
        return "Queue scan"
    if (
        command == "run"
        and not any(
            e.get("event") not in _MCP_CONTROL_EVENTS and (e.get("repo") or e.get("work_type"))
            for e in events
        )
        and any(e.get("event") in _QUEUE_FAULT_EVENTS or e.get("event") in ("run.failed", "github") for e in events)
    ):
        return "Queue scan"
    return ""


class Run:
    """One trace, optionally backed by a currently occupied worker slot."""

    def __init__(self, logs, run_id, events, *, slot=None, command=""):
        self.id = run_id
        latest = events[-1] if events else {}
        self.terminal = latest.get("event") in _TERMINAL_EVENTS
        if self.terminal:
            slot, command = None, ""
        self.slot = slot
        self.command = _last(events, "command") or command
        self.check = _check_kind(events, self.command, occupied=slot is not None)
        self.updated = latest.get("time")
        self.session = None if self.terminal else latest_session_time(logs, run_id)
        recent = _recent(_event_time(self.updated))
        if not recent and _recent(_event_time(self.session)):
            self.updated = self.session
            recent = True
        self.active = not self.terminal and (slot is not None or recent)
        self.job_events = events = _latest_job(events)
        self.status, self.color, self.mark = _run_status(events, active=self.active)
        self.blocker = _run_blocker(events)
        self.repo = slot.repo if slot else _last(events, "repo")
        self.source_url, self.source_label, self.source_number = _run_source(self.repo, events)
        self.ref = f"#{self.source_number}" if self.source_number else _run_ref(events, self.repo)
        if not self.source_url and slot and getattr(slot, "source_url", ""):
            self.set_source(slot.source_url)
        self.stage = _last(events, "stage")
        self.progress = ""
        if self.active and self.stage == "reviewing":
            for event in reversed(events):
                if event.get("event") == "workflow" and event.get("stage") == "reviewing":
                    self.progress = review_step_label(event)
                    break
        self.research, self.job_id = _extract_research_id(events)
        self.job = _last(events, "job")
        self.failed_attempts = 0
        if slot and slot.ref.startswith("research:"):
            self.research = slot.ref[9:]
        if slot and slot.ref.startswith("mcp:"):
            self.job_id = slot.ref[4:]
        self.kind = slot.kind if slot else next((
            e["work_type"] for e in reversed(events)
            if e.get("event") not in _MCP_CONTROL_EVENTS and isinstance(e.get("work_type"), str) and e["work_type"]
        ), "")
        if not self.kind:
            if self.research or self.command == "autoresearch":
                self.kind = "autoresearch"
            elif self.command in ("reviews", "review-events"):
                self.kind = "pr_review"
        self.title = slot.title if slot else ""
        if self.check == "PR monitor" and not self.repo:
            selection = next((e for e in reversed(events) if e.get("event") == "monitor.selected"), {})
            selected, eligible = selection.get("selected"), selection.get("eligible")
            if type(selected) is int and selected >= 0:
                total = f" of {eligible}" if type(eligible) is int and eligible > selected else ""
                self.stage = f"{selected}{total} PR{'s' if total or selected != 1 else ''} selected"
        elif self.check == "Queue scan":
            if self.status == "Attention":
                self.stage = "Scan failed"
            else:
                self.stage = "Missing intake" if any(e.get("event") == "intake.missing" for e in events) else "No tasks ready"
        elif self.check == "Review scan" and self.status == "Attention":
            self.stage = "Scan failed"
        self.failure_summary = (
            _failure_summary_text(events, check=self.check, stage=self.stage)
            if self.status == "Attention" and not self.blocker
            else ""
        )

    def set_source(self, value: object) -> None:
        if self.source_url:
            return
        url, label, number = source_for_url(self.repo, value)
        if url:
            self.source_url, self.source_label, self.source_number = url, label, number
            if not self.ref:
                self.ref = f"#{number}"

    @property
    def attention(self):
        return self.status in ("Attention", "Incomplete")

    @property
    def task_ref(self):
        return _task_ref(self.job_id, self.research, self.job)

    @property
    def failure_key(self) -> str:
        if not self.check or self.status != "Attention":
            return ""
        return _check_failure_key(self.check, self.blocker or self.failure_summary)


def read_run(logs, run_id):
    path = logs / f"run-{run_id}.jsonl"
    if path.is_symlink() or not path.is_file():
        return None
    try:
        return recent_events(path)
    except FileNotFoundError:
        return None


def _trace_files(logs, slots):
    with os.scandir(logs) as entries:
        for entry in entries:
            match = RUN.fullmatch(entry.name)
            if not match or match[1] in slots:
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                yield info.st_mtime_ns, match[1], info.st_size, info.st_ino, info.st_ctime_ns


class _Classification(NamedTuple):
    check: str
    failed: bool | None = None
    updated: datetime | None = None
    task_ref: str = ""
    failure_key: str = ""

    @classmethod
    def from_events(cls, events):
        if not events:
            return cls("")
        check = _check_kind(events, _last(events, "command"))
        if check:
            if events[-1].get("event") in _TERMINAL_EVENTS:
                failed = _failed(events)
                failure_key = ""
                if failed:
                    stage = "Scan failed" if check in ("Queue scan", "Review scan") else ""
                    summary = _run_blocker(events) or _failure_summary_text(events, check=check, stage=stage)
                    failure_key = _check_failure_key(check, summary)
                return cls(check, failed, failure_key=failure_key)
            return cls(check, updated=_event_time(events[-1].get("time")))
        job_events = _latest_job(events)
        failed = _failed(job_events)
        terminal = events[-1].get("event") in _TERMINAL_EVENTS
        return cls(
            "",
            failed=True if failed else (False if terminal else None),
            updated=_event_time(events[-1].get("time")),
            task_ref=_events_task_ref(job_events),
        )

    def in_check_history(self, logs, run_id):
        # A scan can age into Incomplete without another write to its trace.
        return self.failed is not None or not (
            _recent(self.updated) or _recent(_event_time(latest_session_time(logs, run_id)))
        )


class RunIndex:
    """Cache classification and check outcomes, never private trace contents."""

    def __init__(self):
        self._classification = {}
        # Trace identity -> (status, color, updated, summary); `newer` depends
        # on the run being viewed, so it is applied when building entries.
        self._attempts = {}

    def latest(self, logs, *, monitoring, queue=None, review_success=0):
        running, history = [], []
        slots = {}
        # A slot can be reserved just before its first event, or have a much
        # older mtime than the 30 newest traces while a tool is running.
        if queue:
            for slot in queue.running:
                events = read_run(logs, slot.run) or []
                run = Run(logs, slot.run, events, slot=slot, command=queue.command)
                if not run.terminal:
                    slots[slot.run] = run
        running.extend(run for run in slots.values() if bool(run.check) == monitoring)
        seen_runs: dict[str, Run | None] = {}
        streak_open: set[str] = set()
        check_streak: dict[str, str] = {}
        check_runs: dict[str, tuple[Run, str]] = {}
        if not monitoring:
            for run in running:
                if ref := run.task_ref:
                    seen_runs[ref] = run
            if queue:
                for item in queue.waiting:
                    seen_runs.setdefault(item.ref, None)

        # Infrequent tasks can sit behind days of minute-by-minute polls.
        # Invalidate on append/replacement and drop expired files on refresh.
        files = sorted(_trace_files(logs, slots), reverse=True)
        cache = self._classification
        current = {key: cache[key] for key in files if key in cache}
        outcomes = {}
        checks = 0
        for key in files:
            run_id = key[1]
            events = None
            if key not in current:
                events = read_run(logs, run_id)
                if events is None:
                    continue
                current[key] = _Classification.from_events(events)

            info = current[key]
            if info.check and not monitoring:
                if checks < HISTORY_SIZE and info.in_check_history(logs, run_id):
                    if info.failed is True and info.failure_key and check_streak.get(info.check) == info.failure_key:
                        continue
                    check_streak[info.check] = info.failure_key if info.failed is True else ""
                    checks += 1
                    if info.failed is not None:
                        recovered = info.check == "Review scan" and review_success > key[0] / 1e9
                        outcomes.setdefault(info.check, info.failed and not recovered)
                continue
            if bool(info.check) != monitoring:
                continue
            # Streak collapse runs before the history cap: repeats of an
            # already-visible streak still count once the window is full.
            if not monitoring and info.task_ref and info.task_ref in seen_runs:
                if info.task_ref in streak_open:
                    if info.failed is True:
                        seen_runs[info.task_ref].failed_attempts += 1
                    else:
                        streak_open.discard(info.task_ref)
                continue
            if monitoring and info.failed is True and info.failure_key:
                prev = check_runs.get(info.check)
                if prev and prev[1] == info.failure_key:
                    prev[0].failed_attempts += 1
                    continue
            # The cap only gates new entries. Overview needs both windows, so
            # keep scanning for check history until both windows are full.
            if len(history) == HISTORY_SIZE:
                if monitoring or checks == HISTORY_SIZE:
                    break
                continue
            if events is None:
                events = read_run(logs, run_id)
            if events is None:
                continue
            run = Run(logs, run_id, events)
            # A retry/resume can leave several traces for one assignment.
            # Never merge independent manual jobs by repository or PR number.
            if not monitoring and (ref := run.task_ref):
                if ref in seen_runs:
                    if ref in streak_open:
                        if run.status == "Attention":
                            seen_runs[ref].failed_attempts += 1
                        else:
                            streak_open.discard(ref)
                    continue
                seen_runs[ref] = run
                if not run.active and run.status == "Attention":
                    run.failed_attempts = 1
                    streak_open.add(ref)
            if monitoring and not run.active:
                fkey = run.failure_key
                prev = check_runs.get(run.check)
                if fkey and prev and prev[1] == fkey:
                    prev[0].failed_attempts += 1
                    continue
                if fkey:
                    run.failed_attempts = 1
                    check_runs[run.check] = (run, fkey)
                else:
                    check_runs[run.check] = (run, "")
            if run.active:
                running.append(run)
            else:
                history.append(run)
        self._classification = current
        return running, history, {kind for kind, failed in outcomes.items() if failed}

    def related_attempts(self, logs, run, *, limit: int = 20) -> tuple[list[AttemptEntry], int]:
        """Return related attempts for a task or contiguous identical failed Monitoring check."""
        is_task = not run.check and bool(run.task_ref)
        is_check = bool(run.check) and run.status == "Attention" and bool(run.failure_key)
        if not is_task and not is_check:
            return [], 1 if run.status == "Attention" else 0

        files = sorted(_trace_files(logs, {}), reverse=True)
        cache = self._classification
        current = {key: cache[key] for key in files if key in cache}
        matched: list[tuple[str, bool]] = []
        streak = 1 if run.status == "Attention" else 0

        if is_task:
            ref = run.task_ref
            seen_current = False
            streak_open = run.status == "Attention"
            for key in files:
                if len(matched) >= limit and not streak_open:
                    break
                run_id = key[1]
                if key not in current:
                    events = read_run(logs, run_id)
                    if events is None:
                        continue
                    current[key] = _Classification.from_events(events)
                info = current[key]
                if info.check or info.task_ref != ref:
                    continue
                if run_id == run.id:
                    seen_current = True
                    continue
                if len(matched) < limit:
                    matched.append((run_id, not seen_current))
                if seen_current and streak_open:
                    if info.failed is True:
                        streak += 1
                    else:
                        streak_open = False
        else:
            check = run.check
            fkey = run.failure_key
            seen_current = False
            streak_ids: list[str] = []
            for key in files:
                run_id = key[1]
                if key not in current:
                    events = read_run(logs, run_id)
                    if events is None:
                        continue
                    current[key] = _Classification.from_events(events)
                info = current[key]
                if info.check != check:
                    continue
                if info.failed is True and info.failure_key == fkey:
                    streak_ids.append(run_id)
                    if run_id == run.id:
                        seen_current = True
                elif seen_current:
                    break
                else:
                    streak_ids = []
            if run.id in streak_ids and len(streak_ids) > 1:
                cur_idx = streak_ids.index(run.id)
                streak = len(streak_ids) - cur_idx
                matched = [(rid, idx < cur_idx) for idx, rid in enumerate(streak_ids) if rid != run.id][:limit]

        self._classification = current
        # Reuse cached attempt metadata for traces whose identity is unchanged
        # instead of re-reading every matched trace on each detail refresh.
        by_id = {key[1]: key for key in current}
        attempts = self._attempts
        entries: list[AttemptEntry] = []
        for rid, is_newer in matched:
            key = by_id.get(rid)
            if key is None:
                continue
            if key not in attempts:
                events = read_run(logs, rid)
                if events is None:
                    continue
                attempt = Run(logs, rid, events)
                attempts[key] = (
                    attempt.status,
                    attempt.color,
                    attempt.updated,
                    attempt.blocker or attempt.failure_summary
                    or _STAGE_TITLES.get(attempt.stage, "") or attempt.stage,
                )
            status, color, updated, summary = attempts[key]
            entries.append(AttemptEntry(
                id=rid, status=status, color=color, updated=updated,
                summary=summary, newer=is_newer,
            ))
        self._attempts = {key: value for key, value in attempts.items() if key in current}
        return entries, streak
