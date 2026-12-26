"""Read the latest worker runs, keeping background checks out of task history."""

import json
import os
import re
import stat
from datetime import UTC, datetime
from typing import NamedTuple

from .autoresearch_store import JOB_ID_RE, read_state
from .github import REPO, SOURCE
from .inbox import _is_valid_id
from .session_log import latest_session_time

RUN = re.compile(r"run-([0-9a-f]{32})\.jsonl")
_TERMINAL_EVENTS = ("run.finished", "run.failed", "job.failed")
_PASS_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_REVIEW_PHASES = {
    "preparing": "Preparing review",
    "verifying_findings": "Verifying blocking findings",
    "publishing": "Publishing review",
}
HISTORY_SIZE = 30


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


def _check_kind(events, command, *, occupied=False):
    # A maintenance assignment and a periodic follow-up can have the same
    # work type. It is the command that distinguishes them.
    if command == "monitor" or any(e.get("event") == "monitor.selected" for e in events):
        return "PR monitor"
    if occupied or any(
        e.get("executed_job") is True or e.get("job")
        or e.get("event") in ("job.started", "job.finished", "job.failed", "workflow")
        for e in events
    ):
        return ""
    if command in ("reviews", "review-events"):
        return "Review scan"
    if any(e.get("event") == "job.dispatched" for e in events):
        return "Task dispatch"
    if any(e.get("event") in ("queue.idle", "intake.missing") for e in events):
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
        self.research = _last(events, "research_id")
        self.job_id = _last(events, "job_id")
        # Older Autoresearch workers put the experiment ID on workflow events only.
        if not self.research:
            self.research = next((
                e["job_id"] for e in reversed(events)
                if e.get("event") == "workflow" and e.get("stage") in ("researching", "verifying")
                and isinstance(e.get("job_id"), str) and JOB_ID_RE.fullmatch(e["job_id"])
            ), "")
            if self.research and self.job_id == self.research:
                self.job_id = ""
        if slot and slot.ref.startswith("research:"):
            self.research = slot.ref[9:]
        if slot and slot.ref.startswith("mcp:"):
            self.job_id = slot.ref[4:]
        self.kind = slot.kind if slot else _last(events, "work_type")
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
            self.stage = "Missing intake" if any(e.get("event") == "intake.missing" for e in events) else "No tasks ready"
        elif self.check == "Review scan" and self.status == "Attention":
            self.stage = "Scan failed"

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
        if _is_valid_id(self.job_id):
            return f"mcp:{self.job_id}"
        if JOB_ID_RE.fullmatch(self.research):
            return f"research:{self.research}"
        return ""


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

    @classmethod
    def from_events(cls, events):
        check = _check_kind(events, _last(events, "command"))
        if not check:
            return cls("")
        if events[-1].get("event") in _TERMINAL_EVENTS:
            return cls(check, _failed(events))
        return cls(check, updated=_event_time(events[-1].get("time")))

    def in_check_history(self, logs, run_id):
        # A scan can age into Incomplete without another write to its trace.
        return self.failed is not None or not (
            _recent(self.updated) or _recent(_event_time(latest_session_time(logs, run_id)))
        )


class RunIndex:
    """Cache classification and check outcomes, never private trace contents."""

    def __init__(self):
        self._classification = {}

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
        seen = {run.task_ref for run in running}
        if queue:
            seen.update(item.ref for item in queue.waiting)

        # Infrequent tasks can sit behind days of minute-by-minute polls.
        # Invalidate on append/replacement and drop expired files on refresh.
        files = sorted(_trace_files(logs, slots), reverse=True)
        cache = self._classification
        current = {key: cache[key] for key in files if key in cache}
        outcomes = {}
        checks = 0
        for key in files:
            # Overview needs both windows. Filling task history must never hide
            # a failure that is still in the Monitoring tab's own history.
            if len(history) == HISTORY_SIZE and (monitoring or checks == HISTORY_SIZE):
                break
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
                    checks += 1
                    if info.failed is not None:
                        recovered = info.check == "Review scan" and review_success > key[0] / 1e9
                        outcomes.setdefault(info.check, info.failed and not recovered)
                continue
            if bool(info.check) != monitoring or len(history) == HISTORY_SIZE:
                continue
            if events is None:
                events = read_run(logs, run_id)
            if events is None:
                continue
            run = Run(logs, run_id, events)
            # A retry/resume can leave several traces for one assignment.
            # Never merge independent manual jobs by repository or PR number.
            if not monitoring and (ref := run.task_ref):
                if ref in seen:
                    continue
                seen.add(ref)
            if run.active:
                running.append(run)
            else:
                history.append(run)
        self._classification = current
        return running, history, {kind for kind, failed in outcomes.items() if failed}
