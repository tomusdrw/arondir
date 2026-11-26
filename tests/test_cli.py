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
