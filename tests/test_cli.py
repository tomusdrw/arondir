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
    p.write_text(
        f'data_dir = "{tmp_path / "state"}"\nowner = "example-bot"\n'
        'allowed_repos = ["example/*"]\n'
        'endpoints = { default = { url = "http://localhost:8000/v1" } }\n'
        'models = { default = { endpoint = "default", model = "test" } }\n'
        'routing = { default = "default" }\n'
    )
    return p


@pytest.mark.parametrize(("status", "provider_reason"), [(422, "Invalid recipient"), (429, "Too many requests")])
def test_resend_alert_retries_then_suppresses_accepted_fault(tmp_path, monkeypatch, capsys, status, provider_reason):
    monkeypatch.setenv("ARONDIR_MCP_PUBLIC_URL", "https://arondir.example.org")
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
    run_id = next(line for line in message["text"].splitlines() if line.startswith("Run: ")).split()[1]
    run_url = f"https://arondir.example.org/runs/{run_id}"
    assert run_url in message["text"] and f'href="{run_url}"' in message["html"]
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


@pytest.mark.parametrize("stage", ["blocked", "failed", "exception"])
def test_job_alert_links_source_issue_or_pull_request(tmp_path, monkeypatch, stage):
    issue = "https://github.com/example/widget/issues/11"
    pr = "https://github.com/example/widget/pull/12"
    job = SimpleNamespace(key="job", meta={"target_repo": "example/widget", "source_issue_url": issue})
    trace = cli.Trace(tmp_path, "run")
    alerts = cli.Alerts(tmp_path, {"enabled": True, "from": "a@example.org", "to": ["b@example.org"]}, trace)
    sent = []
    monkeypatch.setattr(alerts, "_send", sent.append)

    def fail(job):
        if stage == "exception":
            job.meta["implementation_pr"] = pr
            raise RuntimeError("Timed out")
        job.meta["implementation_status"] = stage

    assert not cli.process_job(job, fail, trace, alerts)
    expected = pr if stage == "exception" else issue
    assert expected in sent[0].get_body(("plain",)).get_content()
    assert f'href="{expected}"' in sent[0].get_body(("html",)).get_content()


def test_research_email_uses_state_id_without_changing_assignment_identity(tmp_path, monkeypatch):
    monkeypatch.setenv("ARONDIR_MCP_PUBLIC_URL", "https://arondir.example.org")
    job = SimpleNamespace(key="a" * 64, meta={
        "job_id": "chat-assignment", "work_type": "autoresearch", "implementation_status": "completed",
    })
    trace = cli.Trace(tmp_path, "run")
    alerts = cli.Alerts(tmp_path, {"enabled": True, "from": "a@example.org", "to": ["b@example.org"]}, trace)
    sent = []
    monkeypatch.setattr(alerts, "_send", sent.append)

    assert cli.process_job(job, lambda job: None, trace, alerts)
    plain = sent[0].get_body(("plain",)).get_content()
    assert "Assignment: autoresearch:chat-assignment:complete" in plain
    assert "https://arondir.example.org/autoresearch/" + job.key[:32] in plain
    alerts.issue("command:monitor", "failed", "Timeout")
    assert "/autoresearch/" not in sent[1].get_body(("html",)).get_content()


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


def test_autoresearch_cli_submit_status_cancel_and_now(tmp_path, monkeypatch, capsys):
    import fcntl
    import time

    from arondir import autoresearch_store
    from arondir.coordination import Store

    cfg = configuration(tmp_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)

    # Submitting without --now does not require worker.lock and writes to inbox/.
    with (state_dir / "worker.lock").open("a") as held_lock:
        fcntl.flock(held_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rc = cli.main([
            "--config", str(cfg),
            "autoresearch",
            "--repo", "example/widget",
            "--goal", "Reduce p95 latency",
            "--base", "develop",
            "--public-title", "Optimize widget latency",
            "--max-iterations", "15",
            "--max-minutes", "30",
            "--no-pr",
            "--measure-cmd", "pytest --bench",
            "--checks-cmd", "pytest -q",
            "--metric-name", "p95",
            "--metric-unit", "ms",
            "--metric-direction", "lower",
        ])
        assert rc == 0
        job_id = capsys.readouterr().out.strip()
        assert len(job_id) == 32
        inbox_file = state_dir / "inbox" / f"job-{job_id}.json"
        assert inbox_file.is_file()
        assert (inbox_file.stat().st_mode & 0o777) == 0o600
        queued = json.loads(inbox_file.read_text())
        assert queued["repo"] == "example/widget"
        assert queued["goal"] == "Reduce p95 latency"
        assert queued["base_branch"] == "develop"
        assert queued["public_title"] == "Optimize widget latency"
        assert queued["max_iterations"] == 15
        assert queued["max_minutes"] == 30
        assert queued["open_pr"] is False
        assert queued["measure_cmd"] == "pytest --bench"
        assert queued["checks_cmd"] == "pytest -q"
        assert queued["metric_name"] == "p95"
        assert queued["metric_unit"] == "ms"
        assert queued["metric_direction"] == "lower"

        # Status works while lock is held and shows queued job + state snapshot.
        assert cli.main(["--config", str(cfg), "autoresearch", "status"]) == 0
        out = capsys.readouterr().out
        assert job_id in out
        assert "queued" in out
        assert "example/widget" in out

        assert cli.main(["--config", str(cfg), "autoresearch", "status", job_id]) == 0
        detail_out = capsys.readouterr().out
        assert job_id in detail_out
        assert "example/widget" in detail_out
        assert "Reduce p95 latency" in detail_out

        # Cancel writes cancel marker without requiring worker.lock.
        assert cli.main(["--config", str(cfg), "autoresearch", "cancel", job_id]) == 0
        capsys.readouterr()
        cancel_file = state_dir / "inbox" / f"cancel-{job_id}.json"
        assert cancel_file.is_file()
        assert (cancel_file.stat().st_mode & 0o777) == 0o600

    # Validation failures return exit code 2 without writing inbox jobs.
    assert cli.main([
        "--config", str(cfg), "autoresearch", "--repo", "other/repo", "--goal", "Nope"
    ]) == 2
    capsys.readouterr()

    # Unknown job_id on status returns non-zero; invalid job_id returns 2.
    assert cli.main(["--config", str(cfg), "autoresearch", "status", "f" * 32]) == 1
    assert cli.main(["--config", str(cfg), "autoresearch", "status", "not-a-job-id"]) == 2
    capsys.readouterr()

    # Pre-seed an old terminal snapshot to verify post-run prune_states runs on --now/run/monitor.
    old_id = "a" * 32
    old_state = autoresearch_store.write_state(
        state_dir / "autoresearch-state", old_id,
        {"repo": "example/widget", "status": "completed", "kept_count": 0},
    )
    stale_time = time.time() - 40 * 86400
    os.utime(old_state, (stale_time, stale_time))
    cache = state_dir / "autoresearch-benchmarks"
    cache.mkdir()
    stale_script = cache / ("a" * 64 + ".json")
    current_script = cache / ("b" * 64 + ".json")
    other_file = cache / "other.json"
    for path in (stale_script, other_file):
        path.write_text("{}")
        os.utime(path, (stale_time, stale_time))
    current_script.write_text("{}")

    # --now claims and executes immediately under worker.lock, refreshes meta, and prunes stale states.
    lock_verified = []
    ran_jobs = []

    class FakeWorker:
        def eligible(self, job):
            return True

        def run(self, job):
            with (state_dir / "worker.lock").open("a") as probe:
                try:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    lock_verified.append(False)
                except BlockingIOError:
                    lock_verified.append(True)
            ran_jobs.append(job.meta["job_id"])
            autoresearch_store.write_state(
                state_dir / "autoresearch-state",
                job.meta["job_id"],
                {
                    "repo": job.meta["target_repo"],
                    "status": "completed",
                    "stop_reason": "completed_no_pr",
                    "iterations_completed": 3,
                    "setup_count": 1,
                    "max_iterations": 10,
                    "kept_count": 1,
                    "discarded_count": 1,
                    "crashed_count": 0,
                    "metric": {"name": "speed", "unit": "ms", "baseline": 100.0, "best": 80.0, "delta_pct": -20.0},
                },
            )
            job.update(status="completed", implementation_status="completed", blocker=None)

    monkeypatch.setattr(cli, "components", lambda config, emit: (Store(config, emit), FakeWorker()))
    assert cli.main([
        "--config", str(cfg),
        "autoresearch",
        "--repo", "example/widget",
        "--goal", "Run right now",
        "--max-iterations", "10",
        "--no-pr",
        "--now",
    ]) == 0
    now_out = capsys.readouterr().out
    assert lock_verified == [True]
    assert len(ran_jobs) == 1
    assert ran_jobs[0] in now_out
    assert (state_dir / "meta" / "allowed-repos.json").is_file()
    assert not old_state.exists()
    assert not stale_script.exists()
    assert current_script.is_file() and other_file.is_file()
    # Clean status reflects state snapshot from --now run.
    assert cli.main(["--config", str(cfg), "autoresearch", "status", ran_jobs[0]]) == 0
    output = capsys.readouterr().out
    assert "completed_no_pr" in output and "setup_failed=1" in output

    # Both `run` and `monitor` refresh meta/allowed-repos.json and prune stale autoresearch-state snapshots.
    for cmd in ("run", "monitor"):
        (state_dir / "meta" / "allowed-repos.json").unlink()
        stale = autoresearch_store.write_state(
            state_dir / "autoresearch-state", "b" * 32,
            {"repo": "example/widget", "status": "completed", "kept_count": 0},
        )
        os.utime(stale, (stale_time, stale_time))
        monkeypatch.setattr(cli, "supervise", lambda *a, **k: True)
        assert cli.main(["--config", str(cfg), cmd]) == 0
        assert (state_dir / "meta" / "allowed-repos.json").is_file()
        assert not stale.exists()
        capsys.readouterr()


def test_process_job_autoresearch_completion_notification_and_terminal_failure(tmp_path, monkeypatch):
    from arondir import autoresearch_store
    from arondir.coordination import Store
    from arondir.telemetry import Alerts, Trace

    monkeypatch.setenv("ARONDIR_MCP_PUBLIC_URL", "https://arondir.example.org/")
    cfg_path = configuration(tmp_path)
    cfg = cli.load(cfg_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    (state_dir / "meta").mkdir(mode=0o700)
    meta = autoresearch_store.write_meta(state_dir, cfg)
    assert meta.is_file()

    def make_claimed_job(repo="example/widget"):
        store = Store(cfg, lambda *a, **k: None)
        rec = autoresearch_store.enqueue_job(
            state_dir / "inbox",
            {"repo": repo, "goal": "Improve throughput", "max_iterations": 5},
            autoresearch_store.read_meta(state_dir / "meta"),
        )
        return store.claim_inbox_job(rec["job_id"]), rec["job_id"]

    # 1. Completed / pr_open sends completion email when notify_on_complete=True.
    job1, jid1 = make_claimed_job()
    pr_url = "https://github.com/example/widget/pull/12"
    trace1 = Trace(state_dir, "run")
    alerts1 = Alerts(state_dir, {"enabled": True, "from": "w@example.org", "to": ["ops@example.org"]}, trace1)
    sent1 = []
    monkeypatch.setattr(alerts1, "_send", lambda msg: sent1.append(msg) or {})

    def finish_pr_open(job):
        autoresearch_store.write_state(
            state_dir / "autoresearch-state",
            jid1,
            {
                "repo": "example/widget",
                "status": "pr_open",
                "stop_reason": "max_iterations",
                "iterations_completed": 5,
                "max_iterations": 5,
                "kept_count": 2,
                "discarded_count": 3,
                "crashed_count": 0,
                "metric": {"name": "latency", "unit": "ms", "baseline": 50.0, "best": 35.0, "delta_pct": -30.0},
                "pr_url": pr_url,
            },
        )
        job.update(status="in_progress", implementation_status="pr_open", implementation_pr=pr_url, blocker=None)

    assert cli.process_job(job1, finish_pr_open, trace1, alerts1, config=cfg) is True
    assert len(sent1) == 1
    html1 = sent1[0].get_body(("html",)).get_content()
    assert "Autoresearch complete" in html1
    assert "50ms → 35ms (-30.0%)" in html1
    assert f'href="{pr_url}"' in html1
    assert f'href="https://arondir.example.org/autoresearch/{jid1}"' in html1

    # Deduplicates if called again for same job_id; skipped when notify=False (monitor).
    assert cli.process_job(job1, lambda j: None, trace1, alerts1, config=cfg) is True
    assert len(sent1) == 1

    # 2. Skips completion email when notify_on_complete=False.
    job2, jid2 = make_claimed_job()
    cfg_no_notify = {**cfg, "autoresearch": {**cfg["autoresearch"], "notify_on_complete": False}}
    assert cli.process_job(
        job2,
        lambda j: j.update(status="completed", implementation_status="completed", blocker=None),
        trace1,
        alerts1,
        config=cfg_no_notify,
    ) is True
    assert len(sent1) == 1

    # 3. Clean post-launch failure (implementation_status == "failed") issues fault alert, returns False, no completion email.
    job3, jid3 = make_claimed_job()
    sent_alerts = []
    alerts3 = Alerts(state_dir, {"enabled": True, "from": "w@example.org", "to": ["ops@example.org"]}, trace1)
    monkeypatch.setattr(alerts3, "_send", lambda msg: sent_alerts.append(msg) or {})

    def fail_cleanly(job):
        job.local["pi_started"] = True
        job.save_local()
        job.update(status="failed", implementation_status="failed", blocker="Verification check 1 failed")

    assert cli.process_job(job3, fail_cleanly, trace1, alerts3, config=cfg) is False
    assert len(sent_alerts) == 1
    assert sent_alerts[0]["Subject"] == "Arondir failed in example/widget"
    assert "Autoresearch complete" not in sent_alerts[0].get_body(("html",)).get_content()

    # 4. Raised exception after pi_started marks terminal failed without retryable technical_failure.
    job4, jid4 = make_claimed_job()

    def fail_with_exception(job):
        job.local["pi_started"] = True
        job.save_local()
        raise RuntimeError("pi harness crashed")

    assert cli.process_job(job4, fail_with_exception, trace1, alerts3, config=cfg) is False
    assert job4.meta["status"] == "failed"
    assert job4.meta["implementation_status"] == "failed"
    assert not job4.local.get("technical_failure")
    assert len(sent_alerts) == 2
    assert sent_alerts[1]["Subject"] == "Arondir failed in example/widget"
    for msg, job_id in zip(sent_alerts, (jid3, jid4), strict=True):
        assert f'https://arondir.example.org/autoresearch/{job_id}' in msg.get_body(("html",)).get_content()

    # 5. Cancelled job and monitor notifications (notify=False) do not send completion emails.
    job5, jid5 = make_claimed_job()
    assert cli.process_job(
        job5,
        lambda j: j.update(status="cancelled", implementation_status="cancelled", blocker=None),
        trace1,
        alerts1,
        config=cfg,
    ) is True
    job6, jid6 = make_claimed_job()
    assert cli.process_job(
        job6,
        lambda j: j.update(status="in_progress", implementation_status="pr_open", implementation_pr=pr_url, blocker=None),
        trace1,
        alerts1,
        config=cfg,
        notify=False,
    ) is True
    assert len(sent1) == 1


def test_autoresearch_status_list_shows_cancelling_for_active_state(tmp_path, capsys):
    from arondir.autoresearch_store import request_cancel, write_state

    data_dir = tmp_path / "state"
    data_dir.mkdir(mode=0o700)
    jid = "a" * 32
    write_state(
        data_dir / "autoresearch-state",
        jid,
        {"repo": "example/widget", "status": "researching", "iterations_completed": 2, "max_iterations": 10},
    )
    request_cancel(data_dir / "inbox", jid)
    assert cli.show_autoresearch_status(data_dir, None) == 0
    out = capsys.readouterr().out
    assert f"{jid} researching [cancelling] example/widget" in out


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
    assert set(caps["supported_job_types"]) == {"autoresearch", "implementation", "pr_maintenance", "pr_review"}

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


def test_cli_serve_periodic_mcp_monitor_and_batch_drain_and_backoff(tmp_path, monkeypatch):
    import threading
    from arondir.inbox import InboxClient, InboxWorker

    cfg = configuration(tmp_path)
    cfg.write_text(cfg.read_text() + "\n[mcp]\nmonitor_interval_seconds = 1\n")
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    state.chmod(0o700)
    inbox_worker = InboxWorker(state)
    inbox_worker.ensure_dirs()

    # 1. _has_active_mcp_jobs ignores terminal projections and triggers on active ones.
    inbox_worker.write_job_projection({
        "job_id": "mcp-done1234567890",
        "job_type": "implementation",
        "status": "completed",
        "stage": "merged",
        "target_repo": "example/app",
    })
    assert cli._has_active_mcp_jobs(inbox_worker) is False
    inbox_worker.write_job_projection({
        "job_id": "mcp-open1234567890",
        "job_type": "pr_maintenance",
        "status": "in_progress",
        "stage": "pr_open",
        "target_repo": "example/app",
    })
    assert cli._has_active_mcp_jobs(inbox_worker) is True

    # 2. Periodic next_mcp branch fires monitor(mcp_only=True) with NO pending inbox commands.
    fake_now = [100.0]
    calls = []
    waits = []
    stop_event = threading.Event()

    class _FakeStop:
        def is_set(self):
            return stop_event.is_set()
        def wait(self, timeout=None):
            waits.append(timeout)
            fake_now[0] += max(timeout or 0.0, 1.0)
            return stop_event.is_set()

    def fake_supervise_periodic(args, config, trace, alerts, events):
        entry = (args.command, bool(getattr(args, "inbox_only", False)), bool(getattr(args, "mcp_only", False)))
        calls.append(entry)
        if entry == ("monitor", False, True):
            stop_event.set()
        return True

    monkeypatch.setattr(cli.time, "monotonic", lambda: fake_now[0])
    monkeypatch.setattr(cli, "supervise", fake_supervise_periodic)
    rc = cli.serve(cli.load(cfg), state, poll_seconds=600, inbox_interval=0.5, stop_event=_FakeStop())
    assert rc == 0
    assert ("monitor", False, True) in calls

    # 3. Batch-submitted MCP jobs drain consecutively without waiting for poll_seconds=600,
    #    and undrained pending files under overdue next_full back off by inbox_interval (no 0s spin).
    inbox_client = InboxClient(state / "inbox", state / "public-state", state / "logs")
    inbox_client.enqueue_command(
        "submit",
        job_id="mcp-batch111122223333",
        session_id="sess-b",
        granted_scopes=["jobs:submit"],
        session_repos=None,
        payload={"job_type": "implementation", "target_repo": "example/app", "spec": "One"},
    )
    batch_calls = []
    batch_waits = []
    stop_batch = threading.Event()

    class _BatchStop:
        def is_set(self):
            return stop_batch.is_set()
        def wait(self, timeout=None):
            batch_waits.append(timeout)
            stop_batch.set()
            return True

    def fake_supervise_batch(args, config, trace, alerts, events):
        entry = (args.command, bool(getattr(args, "inbox_only", False)), bool(getattr(args, "mcp_only", False)))
        batch_calls.append(entry)
        if len(batch_calls) == 1:
            # Drain pending file and leave a second runnable MCP job projected on disk.
            for p in (state / "inbox/pending").glob("*.json"):
                p.unlink()
            inbox_worker.write_job_projection({
                "job_id": "mcp-batch222233334444",
                "job_type": "implementation",
                "status": "in_progress",
                "stage": "planning",
                "target_repo": "example/app",
            })
        elif len(batch_calls) == 3:
            # Second runnable job transitions to pr_open.
            inbox_worker.write_job_projection({
                "job_id": "mcp-batch222233334444",
                "job_type": "implementation",
                "status": "in_progress",
                "stage": "pr_open",
                "target_repo": "example/app",
            })
        return True

    monkeypatch.setattr(cli, "supervise", fake_supervise_batch)
    assert cli.serve(cli.load(cfg), state, poll_seconds=600, inbox_interval=0.25, stop_event=_BatchStop()) == 0
    assert batch_calls.count(("run", True, False)) == 2

    # 4. Lock contention with pending inbox file and overdue next_full backs off by inbox_interval (>0).
    import fcntl
    inbox_client.enqueue_command(
        "submit",
        job_id="mcp-locked111122223333",
        session_id="sess-l",
        granted_scopes=["jobs:submit"],
        session_repos=None,
        payload={"job_type": "implementation", "target_repo": "example/app", "spec": "Locked"},
    )
    backoff_waits = []
    stop_backoff = threading.Event()

    class _BackoffStop:
        def is_set(self):
            return stop_backoff.is_set()
        def wait(self, timeout=None):
            backoff_waits.append(timeout)
            stop_backoff.set()
            return True

    with (state / "worker.lock").open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            assert cli.serve(cli.load(cfg), state, poll_seconds=600, inbox_interval=0.75, stop_event=_BackoffStop()) == 0
        finally:
            fcntl.flock(held, fcntl.LOCK_UN)
    assert backoff_waits == [0.75]


def test_process_job_emits_mcp_job_id_readable_via_get_job_logs(tmp_path):
    from arondir.coordination import Store
    from arondir.inbox import InboxClient, InboxWorker
    from arondir.telemetry import Alerts, Trace

    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    config = {
        "data_dir": str(state),
        "owner": "worker",
        "specs_url": "",
        "specs_branch": "main",
        "allowed_repos": ["example/*"],
        "mcp": {"enabled": True},
    }
    InboxWorker(state).ensure_dirs()
    client = InboxClient(state / "inbox", state / "public-state", state / "logs")
    trace = Trace(state, "run", 30)
    alerts = Alerts(state, {"enabled": False}, trace)
    store = Store(config, lambda event, **fields: trace.emit(event, **fields))

    job_id = "mcp-logs11223344556677"
    other_id = "mcp-other1223344556677"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-logs",
        granted_scopes=["jobs:submit"],
        session_repos=["example/*"],
        payload={"job_type": "implementation", "target_repo": "example/app", "spec": "Build feature"},
    )
    client.enqueue_command(
        "submit",
        job_id=other_id,
        session_id="sess-logs",
        granted_scopes=["jobs:submit"],
        session_repos=["example/*"],
        payload={"job_type": "implementation", "target_repo": "example/app", "spec": "Other feature"},
    )
    assert store.ingest_inbox() == 2
    job = store._find_mcp_job(job_id)
    assert job is not None

    def fake_action(active_job):
        trace.emit("workflow", assignment=active_job.key, stage="implementing", next_condition="PR open")

    assert cli.process_job(job, fake_action, trace, alerts) is True

    proj = client.get_job(job_id)
    assert proj is not None
    assert trace.run_id in proj.get("run_ids", [])

    # Even after >50 newer unrelated run logs accumulate, job logs remain accessible via recorded run_ids.
    from arondir.inbox import MAX_LOG_FILES_SCAN
    logs_dir = tmp_path / "state" / "logs"
    for idx in range(MAX_LOG_FILES_SCAN + 5):
        pad = logs_dir / f"run-{idx + 1000:032x}.jsonl"
        pad.write_text(json.dumps({"event": "unrelated"}) + "\n", encoding="utf-8")
        ts = 2_000_000_000 + idx
        os.utime(pad, (ts, ts))

    entries = client.get_job_logs(job_id)
    events = [entry["event"] for entry in entries]
    assert "job.started" in events
    assert "workflow" in events
    assert "job.finished" in events
    assert all(entry.get("job_id") == job_id for entry in entries)
    # Other job's logs do not contain this job's run events
    other_events = [entry["event"] for entry in client.get_job_logs(other_id)]
    assert "job.started" not in other_events


def test_cli_serve_survives_transient_pass_error_and_backs_off(tmp_path, monkeypatch, capsys):
    from pathlib import Path
    cfg_path = configuration(tmp_path)
    with cfg_path.open("a") as fh:
        fh.write("\n[mcp]\nenabled = true\nmonitor_interval_seconds = 60\n")

    from arondir.config import load as load_config
    from arondir.inbox import InboxWorker

    config = load_config(cfg_path)
    root = Path(config["data_dir"])
    InboxWorker(root).ensure_dirs()

    attempts = []

    def flaky_run_pass(command, cfg, data_root, *, inbox_only=False, mcp_only=False, inbox=None):
        attempts.append((command, inbox_only, mcp_only))
        if len(attempts) == 1:
            raise OSError("transient storage hiccup")
        return 0

    waits = []

    class FakeStop:
        def __init__(self):
            self.stopped = False

        def is_set(self):
            return self.stopped

        def set(self):
            self.stopped = True

        def wait(self, timeout=None):
            waits.append(timeout)
            if len(waits) >= 2:
                self.stopped = True
            return self.stopped

    monkeypatch.setattr(cli, "_run_pass", flaky_run_pass)

    rc = cli.serve(config, root, poll_seconds=300, inbox_interval=2.0, stop_event=FakeStop())
    assert rc == 0
    assert len(attempts) >= 2
    assert waits[0] == pytest.approx(2.0, abs=0.01)
    assert "transient storage hiccup" in capsys.readouterr().err


def test_cli_narrowed_pass_does_not_clear_full_command_alert(tmp_path, monkeypatch):
    from pathlib import Path
    cfg_path = configuration(tmp_path)
    with cfg_path.open("a") as fh:
        fh.write("\n[mcp]\nenabled = true\n")

    from arondir.config import load as load_config
    from arondir.telemetry import Alerts, Trace

    config = load_config(cfg_path)
    root = Path(config["data_dir"])
    trace = Trace(root, "run", 7, [])
    alerts = Alerts(root, config["email"], trace)
    with alerts._ledger() as db:
        db.execute(
            "INSERT OR REPLACE INTO alerts (source, fingerprint, accepted) VALUES (?, ?, NULL)",
            ("command:run", "git-specs-outage"),
        )
        db.execute(
            "INSERT OR REPLACE INTO alerts (source, fingerprint, accepted) VALUES (?, ?, NULL)",
            ("command:monitor", "git-specs-outage"),
        )

    # Narrowed inbox_only pass succeeds without touching Git specs; alert must stay recorded.
    monkeypatch.setattr(cli, "supervise", lambda *a, **k: True)
    assert cli._run_pass("run", config, root, inbox_only=True) == 0
    with alerts._ledger() as db:
        row = db.execute("SELECT fingerprint FROM alerts WHERE source = ?", ("command:run",)).fetchone()
    assert row is not None and row[0] == "git-specs-outage"

    # Narrowed mcp_only monitor pass must also leave command:monitor alert intact.
    assert cli._run_pass("monitor", config, root, mcp_only=True) == 0
    with alerts._ledger() as db:
        mon_row = db.execute("SELECT fingerprint FROM alerts WHERE source = ?", ("command:monitor",)).fetchone()
    assert mon_row is not None and mon_row[0] == "git-specs-outage"

    # Full-scope pass clears the command alert.
    assert cli._run_pass("run", config, root) == 0
    with alerts._ledger() as db:
        cleared = db.execute("SELECT fingerprint FROM alerts WHERE source = ?", ("command:run",)).fetchone()
    assert cleared is None


def test_cli_serve_deferred_pending_does_not_starve_full_pass_or_spin(tmp_path, monkeypatch):
    from pathlib import Path
    import arondir.inbox as inbox_mod
    from arondir.config import load as load_config
    from arondir.inbox import InboxClient, InboxWorker

    cfg_path = configuration(tmp_path)
    with cfg_path.open("a") as fh:
        fh.write("\n[mcp]\nenabled = true\nmonitor_interval_seconds = 60\n")

    config = load_config(cfg_path)
    root = Path(config["data_dir"])
    worker = InboxWorker(root)
    worker.ensure_dirs()
    client = InboxClient(root / "inbox", root / "public-state", root / "logs")

    client.enqueue_command(
        "submit",
        job_id="mcp-deferred1122334455",
        session_id="sess-def",
        granted_scopes=["jobs:submit"],
        session_repos=["example/*"],
        payload={"job_type": "implementation", "target_repo": "example/app", "spec": "Deferred"},
    )
    # Mark the pending command as backed off into the future (simulating a deferred coordination outage).
    pending_file = worker.pending_files()[0]
    cmd = json.loads(pending_file.read_text(encoding="utf-8"))
    cmd["defer_attempts"] = 3
    cmd["retry_after_ts"] = 1_700_000_200.0
    pending_file.write_text(json.dumps(cmd), encoding="utf-8")

    monkeypatch.setattr(inbox_mod.time, "time", lambda: 1_700_000_000.0)
    mono = [100.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: mono[0])

    passes = []

    def fake_run_pass(command, cfg, data_root, *, inbox_only=False, mcp_only=False, inbox=None):
        passes.append((command, inbox_only, mcp_only))
        return 0

    waits = []

    class FakeStop:
        def __init__(self):
            self.stopped = False

        def is_set(self):
            return self.stopped

        def set(self):
            self.stopped = True

        def wait(self, timeout=None):
            waits.append(timeout)
            mono[0] += max(timeout or 0.0, 2.0)
            if len(waits) >= 3:
                self.stopped = True
            return self.stopped

    monkeypatch.setattr(cli, "_run_pass", fake_run_pass)
    assert cli.serve(config, root, poll_seconds=300, inbox_interval=2.0, stop_event=FakeStop()) == 0
    # Full pass ran on schedule despite deferred pending file, and zero inbox_only passes spun during backoff.
    assert passes == [("run", False, False), ("monitor", False, False)]
    assert len(waits) == 3


def test_cli_serve_wakes_promptly_on_autoresearch_inbox_job(tmp_path, monkeypatch):
    import signal
    import time

    from arondir.autoresearch_store import enqueue_job

    cfg = configuration(tmp_path)
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    state.chmod(0o700)
    meta = {
        "allowed_repos": ["example/*"],
        "enabled": True,
        "default_max_iterations": 25,
        "max_iterations_limit": 100,
        "default_max_minutes": 60,
        "max_minutes_limit": 480,
        "default_open_pr": True,
    }
    enqueued = enqueue_job(state / "inbox", {"repo": "example/app", "goal": "Reduce parse latency"}, meta)
    job_file = state / "inbox" / f"job-{enqueued['job_id']}.json"
    assert job_file.is_file()

    calls = []

    def fake_supervise(args, config, trace, alerts, events):
        calls.append((args.command, bool(getattr(args, "inbox_only", False)), bool(getattr(args, "mcp_only", False))))
        if args.command == "run":
            job_file.unlink(missing_ok=True)
        if args.command == "monitor":
            os.kill(os.getpid(), signal.SIGINT)
        return True

    monkeypatch.setattr(cli, "supervise", fake_supervise)
    started = time.monotonic()
    rc = cli.main(["--config", str(cfg), "serve", "--poll-seconds", "600", "--inbox-interval", "0.01"])
    assert rc == 0
    assert time.monotonic() - started < 5.0
    assert calls == [("run", True, False), ("monitor", False, True)]


def test_cli_serve_backs_off_on_unclaimable_autoresearch_inbox_job(tmp_path, monkeypatch):
    from pathlib import Path

    from arondir.autoresearch_store import enqueue_job
    from arondir.config import load as load_config

    cfg_path = configuration(tmp_path)
    config = load_config(cfg_path)
    root = Path(config["data_dir"])
    root.mkdir(mode=0o700, exist_ok=True)
    meta = {
        "allowed_repos": ["example/*"],
        "enabled": True,
        "default_max_iterations": 25,
        "max_iterations_limit": 100,
        "default_max_minutes": 60,
        "max_minutes_limit": 480,
        "default_open_pr": True,
    }
    enqueued = enqueue_job(root / "inbox", {"repo": "example/app", "goal": "Unclaimable"}, meta)
    assert (root / "inbox" / f"job-{enqueued['job_id']}.json").is_file()

    mono = [100.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: mono[0])

    passes = []

    def fake_run_pass(command, cfg, data_root, *, inbox_only=False, mcp_only=False, inbox=None):
        passes.append((command, inbox_only, mcp_only))
        # Simulate an unclaimable job that stays untouched in inbox/job-*.json.
        return 0

    waits = []

    class FakeStop:
        def __init__(self):
            self.stopped = False

        def is_set(self):
            return self.stopped

        def set(self):
            self.stopped = True

        def wait(self, timeout=None):
            waits.append(timeout)
            # Advance 2s per tick: 100 -> 102 (full pass) -> 104 (backed off, still < 105) -> stop.
            mono[0] += 2.0
            if len(waits) == 3:
                # Dropping a brand-new job must wake immediately without waiting for backoff.
                enqueue_job(root / "inbox", {"repo": "example/app", "goal": "Brand new"}, meta)
            if len(waits) >= 4:
                self.stopped = True
            return self.stopped

    monkeypatch.setattr(cli, "_run_pass", fake_run_pass)
    assert cli.serve(config, root, poll_seconds=300, inbox_interval=2.0, stop_event=FakeStop()) == 0
    # Tick 1 (t=100): inbox attempt fails to make progress -> backs off to t=105.
    # Tick 2 (t=102): backed off for inbox, so runs scheduled full pass once (no hot loop).
    # Tick 3 (t=104): still backed off for inbox -> zero passes.
    # Tick 4 (t=106, new job dropped): wakes immediately for the new job.
    assert passes == [
        ("run", True, False),
        ("monitor", False, True),
        ("run", False, False),
        ("monitor", False, False),
        ("run", True, False),
        ("monitor", False, True),
    ]

    with pytest.raises(ValueError, match="inbox_interval"):
        cli.serve(config, root, poll_seconds=60, inbox_interval=float("nan"))



def test_busy_worker_reports_the_active_job_and_run_without_private_fields(tmp_path, monkeypatch):
    cfg = cli.load(configuration(tmp_path))
    root = tmp_path / "state"
    inbox = cli.InboxWorker(root)
    inbox.ensure_dirs()
    status = root / "public-state/worker-status.json"
    job = SimpleNamespace(key="job", meta={
        "target_repo": "example/demo", "work_type": "autoresearch", "instructions": "private prompt",
    })
    seen = []
    worker = SimpleNamespace(eligible=lambda j: True, run=lambda j: seen.append(json.loads(status.read_text())))
    store = SimpleNamespace(next_job=lambda *args, **kwargs: job)
    monkeypatch.setattr(cli, "components", lambda config, emit: (store, worker))

    assert cli._run_pass("run", cfg, root, inbox=inbox) == 0
    busy, = seen
    assert busy["worker_busy"] and busy["command"] == "run"
    assert busy["repo"] == "example/demo" and busy["work_type"] == "autoresearch"
    assert (root / "logs" / f"run-{busy['run_id']}.jsonl").is_file()
    assert "private prompt" not in json.dumps(busy)
    idle = json.loads(status.read_text())
    assert not idle["worker_busy"] and not {"repo", "work_type", "run_id", "command"}.intersection(idle)


def test_autoresearch_status_explains_rejection_without_exposing_credentials(tmp_path, capsys):
    from arondir.autoresearch_store import write_state

    jid = "d" * 32
    write_state(tmp_path / "autoresearch-state", jid, {
        "status": "failed", "stop_reason": "benchmark_setup_failed",
        "diagnostic_tail": "No offline browser available for cold launch. token=private-key",
    })
    assert cli.show_autoresearch_status(tmp_path, jid) == 0
    out = capsys.readouterr().out
    assert "No offline browser available for cold launch." in out and "private-key" not in out
