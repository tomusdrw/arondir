"""Private per-run JSONL traces and persistent, deduplicated fault notifications."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import smtplib
import sqlite3
import ssl
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from email.message import EmailMessage
from importlib.resources import files
from pathlib import Path

from .email_template import LOGO_CID, AlertLinks, render_alert, render_plain
from .inbox import dashboard_url
from .session_log import SessionLog

_SENSITIVE = re.compile(r"password|passwd|secret|token|api[_-]?key|authorization|cookie", re.IGNORECASE)
_RAW = {"prompt", "body", "spec", "messages", "diff", "environment", "env"}
_TOKEN = re.compile(r"(?:github_pat_|gh[pousr]_|sk-)[a-zA-Z0-9_.-]{8,}")
_AUTH = re.compile(r"(?i)(bearer\s+|(?:https?|ssh)://)[^\s/@]+(?=@)|(?i:bearer)\s+[^\s,;]+")
_ASSIGNMENT = re.compile(r"(?i)((?:api[_-]?key|access[_-]?token|password|secret)\s*[:=]\s*)[^\s,;]+")


def timestamp():
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class Trace:
    def __init__(self, data_dir: Path, command: str, retention_days: int = 30, secret_names=()):
        logs = data_dir / "logs"
        logs.mkdir(mode=0o700, parents=True, exist_ok=True)
        cutoff = time.time() - retention_days * 86400
        for old in logs.glob("run-*.jsonl"):
            if old.stat().st_mtime < cutoff:
                session = logs / f"session-{old.stem[4:]}.sqlite3"
                session.unlink(missing_ok=True)
                session.with_suffix(".sqlite3-journal").unlink(missing_ok=True)
                (logs / f"diagnosis-{old.stem[4:]}.json").unlink(missing_ok=True)
                old.unlink(missing_ok=True)
        self.run_id = uuid.uuid4().hex
        self.path = logs / f"run-{self.run_id}.jsonl"
        self.path.touch(mode=0o600, exist_ok=False)
        self.command = command
        self.context = {}
        self.last_stage = {}
        self.executed_job = False
        self.started = time.monotonic()
        self.session = SessionLog(self)
        self.secrets = sorted(
            {value for key, value in os.environ.items()
             if value and (_SENSITIVE.search(key) or key in secret_names)}, key=len, reverse=True,
        )

    def clean(self, text):
        text = str(text)
        for secret in self.secrets:
            text = text.replace(secret, "[redacted]")
        text = _TOKEN.sub("[redacted]", text)
        text = _AUTH.sub("[redacted]", text)
        return _ASSIGNMENT.sub(r"\1[redacted]", text)

    def _field(self, key, value):
        if _SENSITIVE.search(key) or key.lower() in _RAW:
            return "[redacted]"
        if value is None or isinstance(value, (bool, int, float)):
            return value
        if isinstance(value, dict):
            return {self.clean(k): self._field(str(k), v) for k, v in list(value.items())[:64]}
        if isinstance(value, (tuple, list)):
            return [self._field(key, item) for item in value[:64]]
        return self.clean(value)[:4096]

    @contextmanager
    def scope(self, **fields):
        previous = self.context
        self.context = {**previous, **fields}
        try:
            yield
        finally:
            self.context = previous

    def emit(self, event, **fields):
        record = {k: self._field(k, v) for k, v in (self.context | fields).items()}
        record.update(time=timestamp(), run_id=self.run_id, command=self.command,
                      event=event, elapsed_ms=int(1000 * (time.monotonic() - self.started)))
        # A review pass can inspect many more PRs after executing a job.
        # Its bounded log tail must continue to identify it as real work.
        if self.command in ("reviews", "review-events"):
            if event == "job.started":
                self.executed_job = True
            if self.executed_job:
                record["executed_job"] = True
        if event == "workflow" and "stage" in record:
            self.last_stage = record
        with self.path.open("a", encoding="utf-8") as out:
            out.write(json.dumps(record, ensure_ascii=False) + "\n")
        if event == "sandbox_started":
            self.session.record(record["stage"], "stage", "Started")
        elif event == "sandbox_finished":
            status = record.get("status")
            label = "Finished" if status == 0 else f"Stopped ({status})"
            outcome = {0: "ok", "cancelled": "cancelled", "timeout": "timeout"}.get(status, "error")
            self.session.record(record["stage"], "stage", label, status=outcome,
                                duration_ms=record.get("duration_ms"), finished=True)


class Alerts:
    def __init__(self, data_dir, config, trace):
        self.path = Path(data_dir) / "alerts.sqlite3"
        self.config = config
        self.trace = trace

    @contextmanager
    def _ledger(self):
        conn = sqlite3.connect(self.path)
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS alerts (source TEXT PRIMARY KEY, fingerprint TEXT, accepted TEXT)")
            # Existing installations recorded a row only after delivery to all recipients.
            if "accepted" not in {row[1] for row in conn.execute("PRAGMA table_info(alerts)")}:
                conn.execute("ALTER TABLE alerts ADD COLUMN accepted TEXT")
            with conn:
                yield conn
        finally:
            conn.close()

    def clear(self, source):
        if self.path.exists():
            with self._ledger() as db:
                db.execute("DELETE FROM alerts WHERE source = ?", (source,))

    def finish_scan(self, observed):
        """A completed queue scan can close incidents absent from the current snapshot."""
        if self.path.exists():
            with self._ledger() as db:
                for (source,) in db.execute("SELECT source FROM alerts WHERE source LIKE 'queue:%'").fetchall():
                    if source not in observed:
                        db.execute("DELETE FROM alerts WHERE source = ?", (source,))

    def issue(self, source, kind, detail, *, repo="", url="", cause=None, research_id=""):
        if not self.config.get("enabled", False):
            return
        detail = self.trace.clean(detail)[:2000]
        source = self.trace.clean(source)
        fingerprint = hashlib.sha256((kind + "\0" + (cause or detail)).encode()).hexdigest()
        with self._ledger() as db:
            row = db.execute("SELECT fingerprint, accepted FROM alerts WHERE source = ?", (source,)).fetchone()
            if row == (fingerprint, None):
                self.trace.emit("alert.suppressed", reason="already delivered")
                return
            accepted = set(json.loads(row[1])) if row and row[0] == fingerprint else set()
            if not row or row[0] != fingerprint:
                db.execute("INSERT OR REPLACE INTO alerts (source, fingerprint, accepted) VALUES (?, ?, '[]')",
                           (source, fingerprint))

        repo = self.trace.clean(repo) if repo else ""
        url = self.trace.clean(url) if url else ""
        links = AlertLinks(
            repo=repo, url=url, origin=dashboard_url(self.path.parent / "inbox"),
            run_id=self.trace.run_id, research_id=self.trace.clean(research_id),
        )
        msg = EmailMessage()
        msg["Subject"] = f"Arondir {kind}" + (f" in {repo}" if repo else "")
        msg["From"] = self.config["from"]
        msg["To"] = ", ".join(self.config["to"])
        report = (detail, source, repo, links, self.trace.run_id, self.trace.path.name)
        msg.set_content(render_plain(*report))
        msg.add_alternative(render_alert(kind, *report), subtype="html")
        recipients = [addr for addr in msg["To"].addresses if addr.addr_spec not in accepted]
        refused = {}
        backend = self.config.get("backend", "smtp")
        try:
            if recipients:
                msg.replace_header("To", tuple(recipients))
                refused = self._send(msg) or {}
        except (OSError, RuntimeError, ValueError, http.client.HTTPException) as exc:
            self.trace.emit("alert.failed", backend=backend, error=str(exc), error_type=type(exc).__name__)
            print("Arondir could not deliver the email alert. See the run log.", file=sys.stderr)
            return

        accepted.update(addr.addr_spec for addr in recipients if addr.addr_spec not in refused)
        with self._ledger() as db:
            db.execute("UPDATE alerts SET accepted = ? WHERE source = ? AND fingerprint = ?",
                       (json.dumps(sorted(accepted)) if refused else None, source, fingerprint))
        if refused:
            self.trace.emit("alert.failed", backend=backend, error="SMTP recipient refusal", refused_count=len(refused))
            print("Arondir could not deliver the email alert to every recipient. See the run log.", file=sys.stderr)
            return
        self.trace.emit("alert.delivered", backend=backend, kind=kind)

    def notify_autoresearch_complete(self, job_id, repo, detail, *, url="", state_job_id=""):
        # Keep the original notification key even when the experiment store uses a different ID.
        self.issue(f"autoresearch:{job_id}:complete", "completed", detail, repo=repo, url=url,
                   research_id=state_job_id or job_id)

    def _send(self, msg):
        c = self.config
        logo = files("arondir").joinpath("logo.png").read_bytes()
        if c.get("backend") == "resend":
            self._send_resend(msg, logo)
            return {}
        msg.get_body(("html",)).add_related(logo, maintype="image", subtype="png", cid=f"<{LOGO_CID}>",
                                            filename="arondir.png", disposition="inline")
        secure = c.get("security", "starttls")
        port = c.get("port", 465 if secure == "tls" else 587)
        tls = ssl.create_default_context()
        smtp = (smtplib.SMTP_SSL(c["host"], port, timeout=20, context=tls) if secure == "tls"
                else smtplib.SMTP(c["host"], port, timeout=20))
        with smtp as client:
            if secure == "starttls":
                client.starttls(context=tls)
            if c.get("username"):
                password = os.environ.get(c["password_env"])
                if not password:
                    raise RuntimeError("SMTP password environment variable is unset")
                client.login(c["username"], password)
            return client.send_message(msg)

    def _send_resend(self, msg, logo):
        key_env = self.config["resend_api_key_env"]
        key = os.environ.get(key_env)
        if not key:
            raise RuntimeError(f"Resend API key environment variable {key_env} is unset")
        payload = {"from": str(msg["From"]), "to": [addr.addr_spec for addr in msg["To"].addresses],
                   "subject": str(msg["Subject"]), "text": msg.get_body(("plain",)).get_content(),
                   "html": msg.get_body(("html",)).get_content(),
                   "attachments": [{"filename": "arondir.png", "content_type": "image/png",
                                    "content_id": LOGO_CID, "content": base64.b64encode(logo).decode("ascii")}]}
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "arondir"}
        connection = http.client.HTTPSConnection("api.resend.com", timeout=30)
        try:
            connection.request("POST", "/emails", body=json.dumps(payload).encode(), headers=headers)
            response = connection.getresponse()
            if not 200 <= response.status < 300:
                # The single-email endpoint rejects the whole message on validation errors.
                # Keep only the provider's diagnostic, never the full response or request.
                reason = ""
                try:
                    error = json.loads(response.read(4096))
                    if isinstance(error, dict) and isinstance(error.get("message"), str):
                        reason = self.trace.clean(error["message"])[:500]
                except (ValueError, RecursionError):
                    pass
                raise RuntimeError(f"Resend returned HTTP {response.status}" + (f": {reason}" if reason else ""))
        finally:
            connection.close()
