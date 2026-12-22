"""Private, bounded agent activity shared by the worker and read-only dashboard."""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime

from .autoresearch_store import COMMAND_CREDENTIAL_RE, JOB_ID_RE, sanitize_diagnostic_text

MAX_ENTRIES = 4000
MAX_BODY = 4000
MAX_SOURCE = 128 * 1024
_TOKEN = re.compile(r"[\w./+-]+={0,2}")
_COMMAND_TOOLS = {"bash", "shell", "experiment", "experiment_set"}


def _text(value):
    return value if isinstance(value, str) else ""


def visible_text(value):
    if isinstance(value, dict):
        value = value.get("content", value.get("output"))
    if isinstance(value, list):
        return "\n".join(_text(part.get("text")) for part in value
                         if isinstance(part, dict) and part.get("type") == "text")
    return _text(value)


class SessionLog:
    """One optional database per run. Never send message bodies through Trace.emit."""

    def __init__(self, trace):
        self.trace = trace
        self.path = trace.path.with_name(f"session-{trace.run_id}.sqlite3")
        self.started = False

    def _clean(self, value, limit, *, redact_partial=False):
        text = _text(value)
        if len(text) > MAX_SOURCE:
            return "[large output omitted]"
        if "PRIVATE KEY" in text:
            return "[key material omitted]"
        text = sanitize_diagnostic_text(text, max_chars=len(text) * 2 + 100)
        # Remove whole credentials before matching fragments across punctuation.
        text = self.trace.clean(COMMAND_CREDENTIAL_RE.sub("[redacted]", text))
        if redact_partial and self.trace.secrets:
            def scrub_prefix(match):
                token = match[0]
                prefix = token.rstrip(".") or token
                if any(secret.startswith(prefix) for secret in self.trace.secrets):
                    return "[redacted]" + token[len(prefix):]
                return token

            text = _TOKEN.sub(scrub_prefix, text)
        return "…" + text[1 - limit:] if len(text) > limit else text

    def record(self, stage, kind, title, body="", *, status="", duration_ms=None, replace=None, finished=False):
        """Update an active entry in place. A logging failure must not stop a job."""
        try:
            if not self.started:
                self.path.touch(mode=0o600, exist_ok=False)
                self.started = True
            elif self.path.is_symlink() or not self.path.is_file():
                return replace
            context = self.trace.context
            values = (
                datetime.now(UTC).isoformat(timespec="milliseconds"),
                self._clean(context.get("repo"), 200), context.get("research_id"),
                stage, kind, self._clean(title, 500, redact_partial=True),
                self._clean(body, MAX_BODY, redact_partial=True),
                self._clean(status, 64), duration_ms,
            )
            with closing(sqlite3.connect(self.path, timeout=0.1)) as db, db:
                db.execute("""
                    CREATE TABLE IF NOT EXISTS entries (
                        id INTEGER PRIMARY KEY, time TEXT, repo TEXT, research_id TEXT,
                        stage TEXT, kind TEXT, title TEXT, body TEXT, status TEXT, duration_ms INTEGER
                    )
                """)
                db.execute("CREATE INDEX IF NOT EXISTS session_time ON entries(time)")
                if finished:
                    db.execute("UPDATE entries SET status = 'interrupted' WHERE status = 'running'")
                row = db.execute("INSERT OR REPLACE INTO entries VALUES (?,?,?,?,?,?,?,?,?,?)",
                                 (replace, *values)).lastrowid
                if replace is None and row > MAX_ENTRIES:
                    db.execute("DELETE FROM entries WHERE id <= ?", (row - MAX_ENTRIES,))
                return row
        except (OSError, sqlite3.Error, UnicodeError, OverflowError):
            return replace

    def tool(self, stage, name, args, output="", **fields):
        # Never serialize raw arguments, file bodies, attachments or edit diffs.
        args = args if isinstance(args, dict) else {}
        if name in _COMMAND_TOOLS:
            summary = _text(args.get("command")) or _text(args.get("description"))
            if not summary or "/model/" in summary or "<<" in summary:
                summary = ""
                output = ""
        else:
            summary = _text(args.get("filePath")) or _text(args.get("path"))
            output = ""
        title = f"{name} · {summary}" if summary else name
        return self.record(stage, "tool", title, visible_text(output), **fields)


def _read_rows(logs, run_id, sql, params=()):
    if not isinstance(run_id, str) or not JOB_ID_RE.fullmatch(run_id):
        return []
    path = logs / f"session-{run_id}.sqlite3"
    try:
        if path.is_symlink() or not path.is_file():
            return []
        uri = path.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(sql, params)]
    except (OSError, sqlite3.Error, OverflowError):
        return []


def latest_session_time(logs, run_id):
    """Streaming Pi updates can refresh an older row without changing its ID."""
    rows = _read_rows(logs, run_id, "SELECT time FROM entries ORDER BY time DESC LIMIT 1")
    return rows[0]["time"] if rows else None


def verification_output(logs, run_id, repo, number, entry):
    """Read only the private check entry referenced by this attempt."""
    if type(entry) is not int or not 0 < entry < 2**63:
        return ""
    rows = _read_rows(
        logs, run_id,
        """SELECT body FROM entries WHERE id = ? AND repo = ? AND stage = 'verification'
           AND kind = 'check' AND status = 'error' AND title = ?""",
        (entry, repo, f"Verification check {number}"),
    )
    return rows[0]["body"] if rows else ""


def read_session(logs, run_id, *, before=None, limit=40, research_id=None):
    """Keyset pagination stays stable while the worker appends new events."""
    if type(limit) is not int or not 1 <= limit <= MAX_ENTRIES:
        return []
    if before is not None and (type(before) is not int or not 0 <= before <= 2**63 - 1):
        return []
    return _read_rows(
        logs, run_id,
        """SELECT id, time, repo, research_id, stage, kind, title, body, status, duration_ms
           FROM entries WHERE id < ? AND (? IS NULL OR research_id = ?)
           ORDER BY id DESC LIMIT ?""",
        (before if before is not None else 2**63 - 1, research_id, research_id, limit),
    )
