import json
import os
from html import escape

import pytest
from starlette.testclient import TestClient

from arondir.autoresearch_store import write_state
from arondir.telemetry import Alerts, Trace
from arondir.web import create_app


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


def test_cli_trace_scrubs_configured_endpoint_api_key_envs(tmp_path, monkeypatch):
    from arondir.cli import _trace

    # Use an env var name that does not match the generic _SENSITIVE regex.
    monkeypatch.setenv("MY_CUSTOM_OR_CRED", "or-live-value-9911")
    cfg = {
        "retention_days": 7,
        "email": {},
        "endpoints": {"openrouter": {"url": "https://openrouter.ai/api/v1", "api_key_env": "MY_CUSTOM_OR_CRED"}},
    }
    trace = _trace(tmp_path, "run", cfg)
    trace.emit("model_request", detail="unexpected echo or-live-value-9911")
    raw = trace.path.read_text(encoding="utf-8")
    assert "or-live-value-9911" not in raw
    assert "[redacted]" in raw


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
    assert trace.run_id in notified[-1].get_body(("plain",)).get_content()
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
            plain = msg.get_body(("plain",)).get_content()
            html = msg.get_body(("html",)).get_content()
            logo, = [part for part in msg.walk() if part.get_content_type() == "image/png"]
            assert logo.get_content_disposition() == "inline"
            assert f'cid:{logo["Content-ID"].strip("<>")}' in html
            assert logo.get_payload(decode=True).startswith(b"\x89PNG")
            assert "<test> [redacted]" in plain
            assert "&lt;test&gt; [redacted]" in html
            assert "supersecretvalue" not in html
            assert trace.run_id in html and trace.path.name in html
            events.append("sent")
            return {}

    monkeypatch.setenv("MAIL_CREDENTIAL", "supersecretvalue")
    monkeypatch.setattr("arondir.telemetry.smtplib.SMTP", Relay)
    trace = Trace(tmp_path, "run", secret_names=["MAIL_CREDENTIAL"])
    config = {"enabled": True, "host": "smtp.example.org", "from": "worker@example.org",
              "to": ["ops@example.org"], "username": "worker", "password_env": "MAIL_CREDENTIAL"}
    alerts = Alerts(tmp_path, config, trace)
    alerts.issue("test-job", "failed", "integration failure: <test> supersecretvalue")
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


def test_blocked_report_rejects_unsafe_work_item_links(tmp_path, monkeypatch):
    monkeypatch.delenv("ARONDIR_MCP_PUBLIC_URL", raising=False)
    trace = Trace(tmp_path, "monitor")
    alerts = Alerts(tmp_path, {"enabled": True, "from": "worker@example.org", "to": ["ops@example.org"]}, trace)
    messages = []
    monkeypatch.setattr(alerts, "_send", messages.append)
    url = "https://github.com/example/widget/pull/42"
    for assignment, target in (("first", url), ("second", "javascript:alert(1)")):
        alerts.issue(assignment, "blocked", "Choose <A> or B", repo="example/widget", url=target)
    report, unsafe = [msg.get_body(("html",)).get_content() for msg in messages]
    assert 'Decision needed' in report
    assert "Choose &lt;A&gt; or B" in report
    assert f'href="{url}"' in report and "Open pull request #42" in report
    assert 'javascript:' not in unsafe + messages[1].get_body(("plain",)).get_content()
    assert 'href="https://github.com/example/widget"' in unsafe


def test_completed_autoresearch_email_renders_and_deduplicates(tmp_path, monkeypatch):
    monkeypatch.delenv("ARONDIR_MCP_PUBLIC_URL", raising=False)
    trace = Trace(tmp_path, "run")
    config = {"enabled": True, "from": "worker@example.org", "to": ["ops@example.org"]}
    sent = []
    alerts = Alerts(tmp_path, config, trace)
    monkeypatch.setattr(alerts, "_send", lambda message: sent.append(message) or {})

    job_id = "0123456789abcdef0123456789abcdef"
    pr_url = "https://github.com/example/widget/pull/99"
    summary = "Status: pr_open (max_iterations)\nMetric (latency): 120ms → 84ms (-30.0%)\nExperiments: 10 run (3 kept)"

    alerts.notify_autoresearch_complete(job_id, "example/widget", summary, url=pr_url)
    alerts.notify_autoresearch_complete(job_id, "example/widget", summary, url=pr_url)

    assert len(sent) == 1
    msg = sent[0]
    assert msg["Subject"] == "Arondir completed in example/widget"
    plain = msg.get_body(("plain",)).get_content()
    html = msg.get_body(("html",)).get_content()
    assert "120ms → 84ms (-30.0%)" in plain
    assert pr_url in plain
    assert "Autoresearch complete" in html
    assert "#196249" in html
    assert "120ms → 84ms (-30.0%)" in html
    assert f'href="{pr_url}"' in html
    assert "Open pull request #99 on GitHub" in html

    # Disabled email config never sends, and no-PR / non-GitHub URL omits PR link.
    disabled = Alerts(tmp_path, {"enabled": False, "from": "worker@example.org", "to": ["ops@example.org"]}, trace)
    monkeypatch.setattr(disabled, "_send", lambda message: sent.append(message) or {})
    disabled.notify_autoresearch_complete("fedcba9876543210fedcba9876543210", "example/widget", "Status: completed")
    assert len(sent) == 1

    alerts.notify_autoresearch_complete(
        "fedcba9876543210fedcba9876543210", "example/widget", "Status: completed (no_improvement)", url=""
    )
    assert len(sent) == 2
    no_pr_html = sent[1].get_body(("html",)).get_content()
    assert "Autoresearch complete" in no_pr_html
    assert "/pull/" not in no_pr_html and "/autoresearch/" not in no_pr_html
    assert "/runs/" not in no_pr_html and trace.path.name in no_pr_html


def test_email_opens_exact_experiment_run_and_log_from_separate_web_container(tmp_path, monkeypatch):
    monkeypatch.delenv("ARONDIR_MCP_PUBLIC_URL", raising=False)
    origin = "https://arondir.example.org:8765"
    job_id = "1" * 32
    state = tmp_path / "autoresearch-state"
    write_state(state, job_id, {"repo": "example/widget", "goal_summary": "Reduce latency", "status": "completed"})
    trace = Trace(tmp_path, "run")
    trace.emit("sandbox_started", stage="autoresearch")
    alerts = Alerts(tmp_path, {"enabled": True, "from": "a@example.org", "to": ["b@example.org"]}, trace)
    sent = []
    monkeypatch.setattr(alerts, "_send", sent.append)

    app = create_app(logs_dir=tmp_path / "logs", state_dir=state, inbox_dir=tmp_path / "inbox",
                     public_url=origin + "/", admin_password="password")
    with TestClient(app, base_url=origin) as client:
        client.get("/", headers={"host": "untrusted.example.org"})
        alerts.notify_autoresearch_complete(job_id, "example/widget", "Status: completed (no_improvement)")
        message, = sent
        plain = message.get_body(("plain",)).get_content()
        html = message.get_body(("html",)).get_content()
        job_url = f"{origin}/autoresearch/{job_id}"
        run_url = f"{origin}/runs/{trace.run_id}"
        log_url = run_url + "?paused=1&open=event-log#event-log"
        for link in (job_url, run_url, log_url, "https://github.com/example/widget"):
            assert f'href="{escape(link)}"' in html
            assert link in plain
        assert "untrusted.example.org" not in plain + html
        assert "Open autoresearch job" in html

        login = client.get(job_url)
        assert login.url.path == "/login"
        job = client.post("/login", data={"password": "password", "next": login.url.params["next"]})
        assert job.status_code == 200 and "Reduce latency" in job.text
        assert trace.run_id in client.get(run_url).text
        log = client.get(log_url)
        assert '<details class="diag-box" open>' in log.text and "sandbox_started" in log.text


@pytest.mark.parametrize("bad_url", [
    "javascript:alert(1)", "//bad.test", "https://a:b@bad.test", "https://bad.test/?token=secret",
    "https://bad.test/#frag", "https://bad.test:65536", "https://[bad", 'https://bad.test" onclick="x',
])
def test_invalid_dashboard_address_does_not_break_alerts(tmp_path, monkeypatch, bad_url):
    monkeypatch.setenv("ARONDIR_MCP_PUBLIC_URL", bad_url)
    trace = Trace(tmp_path, "monitor")
    alerts = Alerts(tmp_path, {"enabled": True, "from": "a@example.org", "to": ["b@example.org"]}, trace)
    sent = []
    monkeypatch.setattr(alerts, "_send", sent.append)
    alerts.issue("command:monitor", "failed", "Timeout")
    for kind in ("plain", "html"):
        body = sent[0].get_body((kind,)).get_content()
        assert bad_url not in body and "/runs/" not in body
        assert trace.path.name in body


def test_email_metadata_table_includes_pull_request_row_and_execute_job_passes_url(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from arondir import cli

    trace = Trace(tmp_path, "reviews")
    alerts = Alerts(tmp_path, {"enabled": True, "from": "a@example.org", "to": ["b@example.org"]}, trace)
    sent = []
    monkeypatch.setattr(alerts, "_send", sent.append)
    pr_url = "https://github.com/example/widget/pull/51"
    alerts.issue("job-51", "failed", "ResponseError", repo="example/widget", url=pr_url)
    html = sent[0].get_body(("html",)).get_content()
    assert "Pull request" in html and f'href="{pr_url}"' in html and "example/widget #51" in html

    monkeypatch.setattr(cli, "_workflow", lambda *a: SimpleNamespace(
        monitor=lambda _j: (_ for _ in ()).throw(RuntimeError("boom")),
        run=lambda _j: (_ for _ in ()).throw(RuntimeError("boom")),
    ))
    monkeypatch.setattr(cli, "process_job", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("crash")))
    job = SimpleNamespace(
        key="job-exec", meta={"target_repo": "example/widget", "source_pr_url": pr_url},
    )
    issued = []
    monkeypatch.setattr(cli, "Alerts", lambda *a: SimpleNamespace(issue=lambda *args, **kw: issued.append((args, kw))))
    assert not cli._execute_job(job, {"data_dir": str(tmp_path), "email": {}}, Trace(tmp_path, "run"))
    assert issued[0][1]["url"] == pr_url

    # Cross-repo URLs are rejected when repo is set; valid URLs are canonicalized.
    alerts.issue("job-cross", "failed", "ResponseError", repo="example/widget",
                 url="https://github.com/other/repo/pull/99")
    cross_html = sent[1].get_body(("html",)).get_content()
    cross_plain = sent[1].get_body(("plain",)).get_content()
    assert "other/repo/pull/99" not in cross_html and "other/repo/pull/99" not in cross_plain
    assert "Pull request" not in cross_html

    alerts.issue("job-canon", "failed", "ResponseError", repo="example/widget",
                 url="https://github.com/example/widget/pull/51#issuecomment-12")
    canon_html = sent[2].get_body(("html",)).get_content()
    assert 'href="https://github.com/example/widget/pull/51"' in canon_html
    assert "#issuecomment-12" not in canon_html

    # Malformed or cross-repo PR URLs fall back to valid source_issue_url in _job_status and _execute_job.
    issue_url = "https://github.com/example/widget/issues/14"
    bad_job = SimpleNamespace(
        key="job-fallback",
        meta={
            "target_repo": "example/widget",
            "work_type": "implementation",
            "implementation_pr": "https://github.com/other/repo/pull/99",
            "source_pr_url": "javascript:alert(1)",
            "source_issue_url": issue_url,
        },
    )
    assert cli._job_status(bad_job, {"allowed_repos": ["example/widget"]})["url"] == issue_url
    issued.clear()
    assert not cli._execute_job(bad_job, {"data_dir": str(tmp_path), "email": {}}, Trace(tmp_path, "run"))
    assert issued[0][1]["url"] == issue_url

