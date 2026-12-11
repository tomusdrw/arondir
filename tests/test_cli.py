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
                    "iterations_completed": 2,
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
    # Clean status reflects state snapshot from --now run.
    assert cli.main(["--config", str(cfg), "autoresearch", "status", ran_jobs[0]]) == 0
    assert "completed_no_pr" in capsys.readouterr().out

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

