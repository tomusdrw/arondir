import json
from types import SimpleNamespace

from arondir import cli


def configuration(tmp_path):
    p = tmp_path / "worker.toml"
    p.write_text(f'data_dir = "{tmp_path / "state"}"\nowner = "example-bot"\n'
                 'allowed_repos = ["example/*"]\nmodel = "test"\nendpoint = "http://localhost:8000/v1"\n')
    return p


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
    monkeypatch.setattr(alerts, "_send", lambda message: sent.append(message.get_content()))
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
