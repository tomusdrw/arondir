import json
import os

from arondir.telemetry import Alerts, Trace


def test_trace_scopes_events_and_redacts(tmp_path, monkeypatch):
    monkeypatch.setenv("EXAMPLE_SERVICE_TOKEN", "secret-number-8765")
    trace = Trace(tmp_path, "run")
    with trace.scope(job="job-A"):
        trace.emit("check.failed", error="command returned secret-number-8765", prompt="private")
    trace.emit("finished")
    records = [json.loads(line) for line in trace.path.read_text().splitlines()]
    assert records[0]["job"] == "job-A"
    assert records[0]["run_id"] == trace.run_id
    assert "job" not in records[1]
    assert "secret-number" not in trace.path.read_text()
    assert "private" not in trace.path.read_text()
    assert os.stat(trace.path).st_mode & 0o077 == 0


def test_email_failures_retry_then_deduplicate_until_cleared(tmp_path, monkeypatch):
    trace = Trace(tmp_path, "monitor")
    config = {"enabled": True, "host": "localhost", "from": "worker@example.org",
              "to": ["ops@example.org"], "security": "starttls"}
    notified = []

    def send(message):
        if not notified:
            notified.append("fail")
            raise OSError("mail unavailable")
        notified.append(message)

    for i in range(3):
        alerts = Alerts(tmp_path, config, trace)
        monkeypatch.setattr(alerts, "_send", send)
        alerts.issue("job1", "blocked", "decision needed")
    assert len(notified) == 2
    assert trace.run_id in notified[-1].get_content()
    alerts.clear("job1")
    alerts.issue("job1", "blocked", "decision needed")
    assert len(notified) == 3


def test_email_transport_uses_tls_environment_password_and_deliverable_message(tmp_path, monkeypatch):
    events = []
    class Relay:
        def __init__(self, host, port, timeout):
            events.append(("connect", host, port))
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def starttls(self, context):
            assert context.check_hostname
            events.append("tls")
        def login(self, username, password):
            assert (username, password) == ("worker", "supersecretvalue")
            events.append("login")
        def send_message(self, msg):
            assert msg["From"] == "worker@example.org"
            assert msg["To"] == "ops@example.org"
            assert "supersecretvalue" not in msg.as_string()
            assert "integration failure" in msg.get_content()
            events.append("sent")
            return {}

    monkeypatch.setenv("MAIL_CREDENTIAL", "supersecretvalue")
    monkeypatch.setattr("arondir.telemetry.smtplib.SMTP", Relay)
    trace = Trace(tmp_path, "run", secret_names=["MAIL_CREDENTIAL"])
    config = {"enabled": True, "host": "smtp.example.org", "from": "worker@example.org",
              "to": ["ops@example.org"], "username": "worker", "password_env": "MAIL_CREDENTIAL"}
    alerts = Alerts(tmp_path, config, trace)
    alerts.issue("test-job", "failed", "integration failure: supersecretvalue")
    assert events == [("connect", "smtp.example.org", 587), "tls", "login", "sent"]
    assert "alert.delivered" in trace.path.read_text()


def test_smtp_partial_acceptance_retries_only_remaining_recipients(tmp_path, monkeypatch):
    calls = []
    config = {"enabled": True, "from": "worker@example.org",
              "to": ["First <one@example.org>", "Second <two@example.org>"]}
    def relay(message):
        calls.append([address.addr_spec for address in message["To"].addresses])
        return {"two@example.org": (450, b"busy")} if len(calls) == 1 else {}

    for _ in range(3):
        alerts = Alerts(tmp_path, config, Trace(tmp_path, "run"))
        monkeypatch.setattr(alerts, "_send", relay)
        alerts.issue("job", "failed", "Verification timed out")
    assert calls == [["one@example.org", "two@example.org"], ["two@example.org"]]


def test_upgrade_preserves_previously_delivered_alert(tmp_path, monkeypatch):
    import hashlib
    import sqlite3

    fingerprint = hashlib.sha256(b"failed\0verification error").hexdigest()
    with sqlite3.connect(tmp_path / "alerts.sqlite3") as conn:
        conn.execute("CREATE TABLE alerts (source TEXT PRIMARY KEY, fingerprint TEXT)")
        conn.execute("INSERT INTO alerts VALUES (?, ?)", ("job", fingerprint))

    alerts = Alerts(tmp_path, {"enabled": True, "from": "worker@example.org", "to": ["ops@example.org"]},
                    Trace(tmp_path, "monitor"))
    sent = []
    monkeypatch.setattr(alerts, "_send", lambda message: sent.append(message))
    alerts.issue("job", "failed", "verification error")
    assert not sent
    alerts.issue("job", "failed", "different error")
    assert len(sent) == 1


def test_delivery_intent_is_committed_before_smtp(tmp_path, monkeypatch):
    import sqlite3

    alerts = Alerts(tmp_path, {"enabled": True, "from": "worker@example.org", "to": ["ops@example.org"]},
                    Trace(tmp_path, "monitor"))
    def relay(_message):
        with sqlite3.connect(alerts.path, timeout=0) as reader:
            reader.execute("BEGIN IMMEDIATE")
            assert reader.execute("SELECT accepted FROM alerts WHERE source = 'job'").fetchone() == ("[]",)
        return {}

    monkeypatch.setattr(alerts, "_send", relay)
    alerts.issue("job", "failed", "check failed")
