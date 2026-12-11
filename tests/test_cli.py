import base64
import http.client
import json
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from arondir import cli


def configuration(tmp_path):
    p = tmp_path / "worker.toml"
    p.write_text(f'data_dir = "{tmp_path / "state"}"\nowner = "example-bot"\n'
                 'allowed_repos = ["example/*"]\nmodel = "test"\nendpoint = "http://localhost:8000/v1"\n')
    return p


@pytest.mark.parametrize(("status", "provider_reason"), [(422, "Invalid recipient"), (429, "Too many requests")])
def test_resend_alert_retries_then_suppresses_accepted_fault(tmp_path, monkeypatch, capsys, status, provider_reason):
    config = configuration(tmp_path)
    with config.open("a") as file:
        file.write('[email]\nenabled = true\nbackend = "resend"\nfrom = "Worker <worker@example.org>"\n'
                   'to = ["ops@example.org", "dev@example.org"]\nresend_api_key_env = "MAIL_CREDENTIAL"\n')
    secret = "fixture-mail-credential"
    monkeypatch.delenv("MAIL_CREDENTIAL", raising=False)
    https = Mock()
    monkeypatch.setattr(http.client, "HTTPSConnection", https)
    connection = https.return_value
    rejected = Mock(status=status)
    rejected.read.return_value = json.dumps({"message": f"{provider_reason}: {secret}"}).encode()
    connection.getresponse.side_effect = [rejected, Mock(status=200)]

    def fail(*args):
        raise RuntimeError("test incident: " + os.environ.get("MAIL_CREDENTIAL", "[redacted]"))

    monkeypatch.setattr(cli, "supervise", fail)
    args = ["--config", str(config), "run"]

    # An absent key is a delivery error. The same fault can be retried after configuration.
    assert cli.main(args) == 1
    https.assert_not_called()
    monkeypatch.setenv("MAIL_CREDENTIAL", secret)
    for _ in range(3):
        assert cli.main(args) == 1
    assert connection.request.call_count == 2
    for call in https.call_args_list:
        assert call.args == ("api.resend.com",)
    method, path = connection.request.call_args.args
    assert (method, path) == ("POST", "/emails")
    request = connection.request.call_args.kwargs
    assert request["headers"]["Authorization"] == f"Bearer {secret}"
    assert request["headers"]["Content-Type"] == "application/json"
    message = json.loads(request["body"])
    assert message["from"] == "Worker <worker@example.org>"
    assert message["to"] == ["ops@example.org", "dev@example.org"]
    assert message["subject"] == "Arondir failed"
    assert "test incident: [redacted]" in message["text"]
    logs = "".join(log.read_text() for log in (tmp_path / "state/logs").glob("*.jsonl"))
    assert secret not in logs + message["text"] + capsys.readouterr().err
    assert f"Resend returned HTTP {status}: {provider_reason}: [redacted]" in logs
    first_request = json.loads(connection.request.call_args_list[0].kwargs["body"])
    assert first_request["to"] == message["to"]
    assert secret not in message["html"]
    assert "test incident: [redacted]" in message["html"]
    logo, = message["attachments"]
    assert f'cid:{logo["content_id"]}' in message["html"]
    assert base64.b64decode(logo["content"], validate=True).startswith(b"\x89PNG")
    assert logo["content_type"] == "image/png"
    events = [json.loads(line)["event"] for line in logs.splitlines()]
    assert events.count("alert.failed") == 2
    assert events.count("alert.delivered") == 1
    assert events.count("alert.suppressed") == 1


def test_failure_correlates_stderr_job_and_run_log(tmp_path, monkeypatch, capsys):
    job = SimpleNamespace(key="assignment-3", meta={"target_repo": "example/demo"})
    class Store:
        def next_job(self, manual, eligible):
            return job
    class Worker:
        def eligible(self, job):
            return True
        def run(self, job):
            raise RuntimeError("test command exited 7")
    monkeypatch.setattr(cli, "components", lambda config, emit: (Store(), Worker()))
    assert cli.main(["--config", str(configuration(tmp_path)), "run"]) == 1
    log, = (tmp_path / "state/logs").glob("*.jsonl")
    records = [json.loads(line) for line in log.read_text().splitlines()]
    failure, = [r for r in records if r["event"] == "job.failed"]
    assert failure["error"] == "test command exited 7"
    assert failure["job"] == "assignment-3"
    assert failure["run_id"] in capsys.readouterr().err


def test_monitor_advances_cursor_past_failing_assignment(tmp_path, monkeypatch):
    jobs = [SimpleNamespace(key=k, meta={}) for k in ["A", "B"]]
    seen = []
    class Worker:
        def monitor(self, job):
            seen.append(job.key)
            if job.key == "A":
                raise ValueError("broken")
    store = SimpleNamespace(monitor_jobs=lambda: iter(jobs))
    monkeypatch.setattr(cli, "components", lambda config, emit: (store, Worker()))
    p = configuration(tmp_path)
    with p.open("a") as f:
        f.write("monitor_limit = 1\n")
    args = ["--config", str(p), "monitor"]
    assert cli.main(args) == 1
    assert cli.main(args) == 0
    assert seen == ["A", "B"]


def test_empty_queue_lists_missing_intake_and_skips_already_known(tmp_path, monkeypatch, capsys):
    import subprocess

    from arondir.telemetry import Trace

    def search(argv, **kwargs):
        assert argv[:3] == ["gh", "search", "issues"]
        assert ["--owner", "example"] == argv[3:5]
        return subprocess.CompletedProcess(argv, 0, json.dumps([
            {"url": "https://github.com/example/widget/issues/1"},
            {"url": "https://github.com/example/widget/issues/2"},
        ]), "")
    monkeypatch.setattr(subprocess, "run", search)
    trace = Trace(tmp_path, "run")
    cli.missing_intake({"owner": "worker", "allowed_repos": ["example/*"]}, SimpleNamespace(
        known_issue_urls={"https://github.com/example/widget/issues/1"}), trace)
    assert "issues/2" in capsys.readouterr().out
    assert "issues/1" not in trace.path.read_text()


def test_finished_job_reports_count_without_commands(tmp_path, capsys):
    from arondir.telemetry import Alerts, Trace

    commands = ["private-first-command", "private-second-command"]
    job = SimpleNamespace(key="job", meta={}, local={})
    def verify(job):
        job.local["verification"] = [{"command": command} for command in commands]

    trace = Trace(tmp_path, "run")
    assert cli.process_job(job, verify, trace, Alerts(tmp_path, {}, trace))
    log = trace.path.read_text()
    finished, = [row for line in log.splitlines() if (row := json.loads(line))["event"] == "job.finished"]
    assert finished["verified_checks"] == 2
    output = capsys.readouterr().out
    assert "verified_checks: 2" in output
    assert all(command not in log + output for command in commands)


def test_verification_alert_distinguishes_failures_with_same_exit_code(tmp_path, monkeypatch, capsys):
    from arondir.telemetry import Alerts, Trace
    from arondir.workflow import VerificationFailure

    job = SimpleNamespace(key="job", meta={}, local={})
    trace = Trace(tmp_path, "run")
    alerts = Alerts(tmp_path, {"enabled": True, "from": "worker@example.org", "to": ["ops@example.org"]}, trace)
    sent = []
    monkeypatch.setattr(alerts, "_send", lambda message: sent.append(message.get_body(("plain",)).get_content()))
    for run, pytest_run, duration, code, expected in [
        ("a123", 5, "0.35", 17, 1),
        ("a123", 6, "0.35", 17, 1),
        ("b234", 6, "1.23", 17, 1),
        ("c345", 7, "1.23", 18, 2),
    ]:
        evidence = (f"private-failure code {code} in /tmp/arondir-{run}/src/widget.py:9\n"
                    f"/tmp/pytest-of-worker/pytest-{pytest_run}/test_read0/widget.txt\n"
                    f"{duration}s call tests/test_widget.py::test_read\n1 failed in {duration}s")
        def fail(job):
            raise VerificationFailure("Verification check 1 failed with status 1", evidence)
        assert not cli.process_job(job, fail, trace, alerts)
        assert len(sent) == expected
    assert "private-failure" not in trace.path.read_text() + capsys.readouterr().err + "".join(sent)


@pytest.mark.parametrize("bad_address", ["not-an-address", "user@", "Group:;", "a@example.org, b@example.org"])
def test_email_rejects_malformed_recipient_at_startup(tmp_path, bad_address):
    path = configuration(tmp_path)
    with path.open("a") as config:
        config.write('[email]\nenabled = true\nbackend = "resend"\nfrom = "Worker <w@example.org>"\n'
                     f'to = ["Ops <ops@example.org>", "{bad_address}"]\n')
    with pytest.raises(ValueError, match="email.to"):
        cli.load(path)


def test_idle_run_enforces_configured_cache_limit(tmp_path, monkeypatch):
    cfg = configuration(tmp_path)
    cfg.write_text(cfg.read_text() + "project_cache_limit_mib = 1\n")
    entry = tmp_path / "state/project-cache/org/repo/runtimes-v1/linux-x64-node-24-pnpm-10.9.0"
    entry.mkdir(parents=True)
    (tmp_path / "state").chmod(0o700)
    (entry / "node").write_bytes(b"x" * (2 * 1024**2))
    monkeypatch.setattr(cli, "supervise", lambda *args: True)
    assert cli.main(["--config", str(cfg), "run"]) == 0
    assert not entry.exists()
    cfg.write_text(cfg.read_text().replace("limit_mib = 1", "limit_mib = 0"))
    assert cli.main(["--config", str(cfg), "run"]) == 2


@pytest.mark.parametrize("command_fails", [False, True])
def test_prune_error_preserves_command_outcome(tmp_path, monkeypatch, capsys, command_fails):
    config = configuration(tmp_path)
    supervise = Mock(return_value=True)
    if command_fails:
        supervise.side_effect = RuntimeError("coordination fetch failed")
    monkeypatch.setattr(cli, "supervise", supervise)
    monkeypatch.setattr(cli, "prune", Mock(side_effect=OSError("cache write failed")))
    alerts = Mock()
    monkeypatch.setattr(cli, "Alerts", lambda *args: alerts)

    assert cli.main(["--config", str(config), "monitor"]) == int(command_fails)
    log, = (tmp_path / "state/logs").glob("run-*.jsonl")
    records = [json.loads(line) for line in log.read_text().splitlines()]
    cleanup, = [r for r in records if r["event"] == "preparation_cache_prune_failed"]
    assert cleanup["error"] == "cache write failed"
    assert "cache write failed" in capsys.readouterr().err
    assert records[-1]["success"] is (not command_fails)
    if command_fails:
        alerts.issue.assert_called_once_with("command:monitor", "failed", "coordination fetch failed")
    else:
        alerts.finish_scan.assert_called_once_with(set())
        alerts.clear.assert_called_once_with("command:monitor")
        alerts.issue.assert_not_called()


def test_cli_mcp_token_create_list_revoke(tmp_path, capsys):
    import fcntl
    from arondir.inbox import is_session_revoked

    cfg = configuration(tmp_path)
    state = tmp_path / "state"
    state.mkdir(mode=0o700, exist_ok=True)

    # Hold worker.lock to prove mcp-token never blocks on or acquires worker.lock.
    with (state / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

        assert cli.main([
            "--config", str(cfg), "mcp-token", "create",
            "--label", "ci", "--scopes", "jobs:read,jobs:submit",
        ]) == 0
        out = capsys.readouterr().out
        token_line = next(line for line in out.splitlines() if "arondir_" in line)
        session_line = next(line for line in out.splitlines() if "sess-" in line)
        session_id = next(tok for tok in session_line.replace(":", " ").split() if tok.startswith("sess-"))
        assert "arondir_" in token_line

        # Requesting jobs:merge when allow_auto_merge=false must fail instead of silently stripping.
        assert cli.main([
            "--config", str(cfg), "mcp-token", "create",
            "--label", "bad", "--scopes", "jobs:read,jobs:merge",
        ]) != 0
        err = capsys.readouterr().err
        assert "allow_auto_merge" in err or "jobs:merge" in err

        assert cli.main(["--config", str(cfg), "mcp-token", "list"]) == 0
        listed = capsys.readouterr().out
        assert session_id in listed
        assert "ci" in listed
        assert "active" in listed
        assert "bad" not in listed

        assert cli.main(["--config", str(cfg), "mcp-token", "revoke", session_id]) == 0
        assert is_session_revoked(state / "mcp-auth", session_id) is True

        assert cli.main(["--config", str(cfg), "mcp-token", "list"]) == 0
        listed_after = capsys.readouterr().out
        assert "revoked" in listed_after

        # Unknown session revoke fails cleanly.
        assert cli.main(["--config", str(cfg), "mcp-token", "revoke", "sess-nonexistent"]) != 0


def test_cli_mcp_stdio_defaults_exclude_merge(tmp_path, monkeypatch):
    import fcntl

    cfg = configuration(tmp_path)
    cfg.write_text(cfg.read_text() + "\n[mcp]\nallow_auto_merge = true\n")
    state = tmp_path / "state"
    state.mkdir(mode=0o700, exist_ok=True)
    captured = {}

    def fake_run_stdio(config, *, scopes, repos=None):
        captured["config"] = config
        captured["scopes"] = scopes
        captured["repos"] = repos

    monkeypatch.setattr(cli, "run_stdio", fake_run_stdio)

    with (state / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert cli.main(["--config", str(cfg), "mcp"]) == 0

    assert captured["scopes"] == ["jobs:read", "jobs:submit", "jobs:steer"]
    assert "jobs:merge" not in captured["scopes"]
    assert captured["repos"] is None


def test_cli_serve_writes_capabilities_and_wakes_on_inbox(tmp_path, monkeypatch):
    import signal
    import time
    from arondir.inbox import InboxClient

    cfg = configuration(tmp_path)
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    state.chmod(0o700)
    inbox = InboxClient(state / "inbox", state / "public-state", state / "logs")
    inbox.enqueue_command(
        "submit",
        job_id="mcp-1234567890abcdef",
        session_id="sess-test",
        granted_scopes=["jobs:read", "jobs:submit"],
        session_repos=None,
        payload={"job_type": "implementation", "target_repo": "example/app", "spec": "# Spec\nDo it."},
    )

    calls = []
    busy_during_pass = []

    def fake_supervise(args, config, trace, alerts, events):
        calls.append((
            args.command,
            bool(getattr(args, "inbox_only", False)),
            bool(getattr(args, "mcp_only", False)),
        ))
        status = json.loads((state / "public-state/worker-status.json").read_text())
        busy_during_pass.append(status["worker_busy"])
        if args.command == "run":
            for pending in (state / "inbox/pending").glob("*.json"):
                pending.unlink()
        if args.command == "monitor":
            os.kill(os.getpid(), signal.SIGINT)
        return True

    monkeypatch.setattr(cli, "supervise", fake_supervise)

    started = time.monotonic()
    rc = cli.main(["--config", str(cfg), "serve", "--poll-seconds", "600", "--inbox-interval", "0.01"])
    elapsed = time.monotonic() - started

    assert rc == 0
    assert elapsed < 5.0
    assert calls == [("run", True, False), ("monitor", False, True)]
    assert busy_during_pass == [True, True]

    caps = json.loads((state / "public-state/capabilities.json").read_text())
    assert caps["allowed_repos"] == ["example/*"]
    assert set(caps["supported_job_types"]) == {"implementation", "pr_maintenance", "pr_review"}

    final_status = json.loads((state / "public-state/worker-status.json").read_text())
    assert final_status["worker_busy"] is False


def test_cli_serve_wakes_from_sleep_on_inbox_and_monitors_active_mcp(tmp_path, monkeypatch):
    import threading
    import time
    from arondir.inbox import InboxClient, InboxWorker

    cfg = configuration(tmp_path)
    cfg.write_text(cfg.read_text() + "\n[mcp]\nmonitor_interval_seconds = 1\n")
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    state.chmod(0o700)

    calls = []
    stop_event = threading.Event()
    inbox_client = InboxClient(state / "inbox", state / "public-state", state / "logs")
    inbox_worker = InboxWorker(state)

    def fake_supervise(args, config, trace, alerts, events):
        entry = (
            args.command,
            bool(getattr(args, "inbox_only", False)),
            bool(getattr(args, "mcp_only", False)),
        )
        calls.append(entry)
        if len(calls) == 2:
            # Initial full poll completed; project an active MCP job and enqueue an inbox command
            # while serve sleeps with poll_seconds=600.
            inbox_worker.write_job_projection({
                "job_id": "mcp-active12345678",
                "job_type": "implementation",
                "status": "pr_open",
                "stage": "pr_open",
                "target_repo": "example/app",
            })
            inbox_client.enqueue_command(
                "steer",
                job_id="mcp-active12345678",
                session_id="sess-test",
                granted_scopes=["jobs:read", "jobs:steer"],
                session_repos=None,
                payload={"instruction": "Update tests"},
            )
        elif entry == ("run", True, False):
            for pending in (state / "inbox/pending").glob("*.json"):
                pending.unlink()
        elif entry == ("monitor", False, True):
            stop_event.set()
        return True

    monkeypatch.setattr(cli, "supervise", fake_supervise)

    started = time.monotonic()
    rc = cli.serve(cli.load(cfg), state, poll_seconds=600, inbox_interval=0.01, stop_event=stop_event)
    elapsed = time.monotonic() - started

    assert rc == 0
    assert elapsed < 5.0
    assert calls == [
        ("run", False, False),
        ("monitor", False, False),
        ("run", True, False),
        ("monitor", False, True),
    ]

