"""Read the latest worker runs, keeping background checks out of task history."""

import json
import os
import re
import stat
from datetime import UTC, datetime

from .session_log import latest_session_time

RUN = re.compile(r"run-([0-9a-f]{32})\.jsonl")
_TERMINAL_EVENTS = ("run.finished", "run.failed", "job.failed")
HISTORY_SIZE = 30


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


def _is_recent_iso(raw: object, *, max_age_seconds: int = 1800) -> bool:
    if not isinstance(raw, str) or not raw.strip():
        return False
    text = raw.strip()
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return abs((datetime.now(UTC) - dt.astimezone(UTC)).total_seconds()) <= max_age_seconds


def _run_status(events: list[dict], *, active: bool) -> tuple[str, str, str]:
    latest = events[-1] if events else {}
    if any(
        e.get("event") in ("job.failed", "run.failed") or e.get("blocker") or e.get("success") is False
        for e in events
    ):
        return "Attention", "attention", "ui-mark ui-mark-danger"
    if latest.get("event") == "run.finished":
        return "Finished", "", "ui-mark"
    if active:
        return "In progress", "open", "ui-mark ui-mark-info"
    return "Incomplete", "warn", "ui-mark ui-mark-warn"


def _run_ref(events: list[dict]) -> str:
    for event in reversed(events):
        for key in ("pr", "issue"):
            val = event.get(key)
            if val not in (None, ""):
                text = str(val).strip()
                match = re.fullmatch(r"(?:https://github[.]com/[^/]+/[^/]+/(?:pull|issues)/|#)?([1-9][0-9]*)/?", text)
                if match:
                    return f"#{match[1]}"
    return ""


def _run_blocker(events: list[dict]):
    return next((e["blocker"] for e in reversed(events) if e.get("blocker")), None)


def _last(events, key):
    return next((e[key] for e in reversed(events) if isinstance(e.get(key), str) and e[key]), "")


def _check_kind(events, command, *, occupied=False):
    # A maintenance assignment and a periodic follow-up can have the same
    # work type. It is the command that distinguishes them.
    if command == "monitor" or any(e.get("event") == "monitor.selected" for e in events):
        return "PR monitor"
    if occupied or any(
        e.get("job") or e.get("event") in ("job.started", "job.finished", "job.failed", "workflow")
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
        self.slot = slot
        self.command = _last(events, "command") or command
        self.check = _check_kind(events, self.command, occupied=slot is not None)
        latest = events[-1] if events else {}
        self.terminal = latest.get("event") in _TERMINAL_EVENTS
        self.updated = latest.get("time")
        self.session = None if self.terminal else latest_session_time(logs, run_id)
        if not _is_recent_iso(self.updated) and _is_recent_iso(self.session):
            self.updated = self.session
        self.active = not self.terminal and (slot is not None or _is_recent_iso(self.updated))
        self.status, self.color, self.mark = _run_status(events, active=self.active)
        self.blocker = _run_blocker(events)
        self.repo = slot.repo if slot else _last(events, "repo")
        self.ref = _run_ref(events)
        self.stage = _last(events, "stage")
        self.research = _last(events, "research_id")
        self.job_id = _last(events, "job_id")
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

    @property
    def attention(self):
        return self.status in ("Attention", "Incomplete")


def read_run(logs, run_id):
    path = logs / f"run-{run_id}.jsonl"
    if path.is_symlink() or not path.is_file():
        return None
    try:
        return recent_events(path)
    except FileNotFoundError:
        return None


class RunIndex:
    """Cache only the tab for unchanged files, never private trace contents."""

    def __init__(self):
        self._tabs = {}

    def latest(self, logs, *, monitoring, queue=None):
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

        files = []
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
                    files.append((info.st_mtime_ns, match[1], info.st_size, info.st_ino, info.st_ctime_ns))

        # Infrequent tasks can sit behind days of minute-by-minute polls.
        # Invalidate on append/replacement and drop expired files on refresh.
        tabs = self._tabs
        current = {key: tabs[key] for key in files if key in tabs}
        for key in sorted(files, reverse=True):
            if key in current and current[key] != monitoring:
                continue
            run_id = key[1]
            events = read_run(logs, run_id)
            if not events:
                continue
            current[key] = bool(_check_kind(events, _last(events, "command")))
            if current[key] != monitoring:
                continue
            run = Run(logs, run_id, events)
            if run.active:
                running.append(run)
            else:
                history.append(run)
                if len(history) == HISTORY_SIZE:
                    break
        self._tabs = current
        return running, history
