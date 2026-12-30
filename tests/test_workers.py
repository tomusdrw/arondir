"""Multiple job workers share the supervisor's lock and durable inbox."""

import fcntl
import json
import threading

import pytest

from arondir import cli
from arondir.config import parse
from arondir.github import GitHub, GitHubError
from arondir.inbox import InboxClient, InboxWorker
from arondir.workflow import Workflow


BASE = """owner = "example-bot"
allowed_repos = ["example/*"]
endpoints = { default = { url = "http://localhost:8000/v1" } }
models = { default = { endpoint = "default", model = "test" } }
routing = { default = "default" }
"""


def test_workers_default_and_editor_override(tmp_path):
    path = tmp_path / "config.toml"
    assert parse(BASE, path).get("workers") == 1
    assert parse(BASE + "workers = 2", path, strict=True)["workers"] == 2


@pytest.mark.parametrize("strict", [False, True])
def test_verification_repair_budget(tmp_path, strict):
    path = tmp_path / "config.toml"
    assert parse(BASE, path, strict=strict)["max_repair_rounds"] == 4
    for rounds in (0, 1, 8):
        assert parse(BASE + f"max_repair_rounds = {rounds}", path, strict=strict)["max_repair_rounds"] == rounds
    for bad in ("-1", "false", "1.5"):
        with pytest.raises(ValueError, match="max_repair_rounds"):
            parse(BASE + f"max_repair_rounds = {bad}", path, strict=strict)


@pytest.mark.parametrize("value", ["false", "0", "-1", "1.5", '"2"'])
def test_invalid_worker_count_rejected(tmp_path, value):
    with pytest.raises(ValueError, match="workers"):
        parse(BASE + f"workers = {value}", tmp_path / "config.toml")


@pytest.fixture
def queue(tmp_path, monkeypatch):
    config = parse(BASE + f'data_dir = "{tmp_path}"\nworkers = 2\n[mcp]\nenabled = true', tmp_path / "config.toml")
    inbox = InboxWorker(tmp_path)
    inbox.ensure_dirs()
    client = InboxClient(inbox.inbox_dir, inbox.public_state_dir, inbox.logs_dir)
    monkeypatch.setattr(Workflow, "_login", lambda self: None)
    return config, inbox, client


def submit(client, name, **options):
    job_id = f"mcp-example-{name}"
    client.enqueue_command(
        "submit", job_id=job_id, session_id="session", granted_scopes=["jobs:submit"],
        session_repos=None, payload={"job_type": "implementation", "target_repo": "example/app",
                                     "spec": name, **options},
    )
    return job_id


def test_parallel_assigned_pr_monitors_keep_private_workflows_and_durable_snapshots(queue, tmp_path, monkeypatch):
    config, inbox, _ = queue
    config["pr_maintenance"] = {"auto_merge_assigned_prs": ["example/app"], "trusted_review_bots": []}
    monkeypatch.setattr(GitHub, "assigned_pull_numbers", lambda *_: [12, 13])
    overlap = threading.Barrier(2)
    checkpoint = threading.Event()
    workers = {}

    def maintain(self, job):
        workers[job.number] = (self, job.worker)
        overlap.wait(timeout=3)
        if job.number == 12:
            job.local["checkpoint"] = {"saved": True}
            job.save_local()
            job.local["checkpoint"]["saved"] = False
            checkpoint.set()
        else:
            assert checkpoint.wait(3)
            job.local["checkpoint"] = {"saved": True}
            job.save_local()

    monkeypatch.setattr(Workflow, "_maintain", maintain)
    assert cli._run_pass("monitor", config, tmp_path, inbox=inbox) == 0
    assert workers[12][0] is not workers[13][0]
    assert all(worker is bound for worker, bound in workers.values())
    state = json.loads((tmp_path / "assigned-prs.json").read_text())
    assert len(state["pulls"]) == 2
    assert all(row["local"]["checkpoint"]["saved"] for row in state["pulls"].values())


def test_two_jobs_overlap_and_keep_separate_run_logs(queue, monkeypatch, tmp_path):
    config, inbox, client = queue
    ids = {submit(client, name) for name in ("first", "second")}
    ready = threading.Barrier(2, timeout=3)

    def run(self, job):
        ready.wait()
        self._event(job, "implementing")
        job.update(status="completed", implementation_status="completed")

    monkeypatch.setattr(Workflow, "run", run)
    assert cli._run_pass("run", config, tmp_path, inbox=inbox, inbox_only=True) == 0
    index = json.loads((inbox.public_state_dir / "index.json").read_text())
    assert {row["job_id"] for row in index["jobs"] if row["status"] == "completed"} == ids
    for job_id in ids:
        job = json.loads((inbox.jobs_dir / f"{job_id}.json").read_text())
        run_id, = job["run_ids"]
        log = (inbox.logs_dir / f"run-{run_id}.jsonl").read_text().splitlines()
        assert [event["job_id"] for event in map(json.loads, log) if event["event"] == "job.started"] == [job_id]
        assert json.loads(log[-1])["success"] is True
    assert not client.capabilities()["worker_busy"]


def test_serve_picks_up_late_job_without_consuming_active_controls(queue, monkeypatch, tmp_path):
    config, inbox, client = queue
    first = submit(client, "first")
    stop = threading.Event()
    second_started = threading.Event()
    seen = []
    vetoed = []

    def run(self, job):
        seen.append(job.mcp_id)
        if job.mcp_id == first:
            client.enqueue_command("cancel", job_id=first, session_id="session", granted_scopes=["jobs:steer"],
                                   session_repos=None, payload={})
            submit(client, "late")
            if not second_started.wait(3):
                stop.set()
                raise RuntimeError("The free worker did not pick up a new submission")
            with pytest.raises(RuntimeError, match="cancelled"):
                job.assert_current()
            vetoed.append(job.mcp_id)
        else:
            with (tmp_path / "worker.lock").open("a") as probe, pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            job.update(status="completed", implementation_status="completed")
            stop.set()
            second_started.set()

    monkeypatch.setattr(Workflow, "run", run)
    assert cli.serve(config, tmp_path, stop_event=stop, inbox_interval=0.01) == 0
    assert seen == [first, "mcp-example-late"]
    assert vetoed == [first]
    assert inbox.has_pending_control(first)["cancel"]
    assert cli._run_pass("run", config, tmp_path, inbox=inbox, inbox_only=True) == 0
    assert json.loads((inbox.jobs_dir / f"{first}.json").read_text())["status"] == "cancelled"


def test_conflicting_prs_wait_while_a_free_worker_takes_other_work(queue, monkeypatch, tmp_path):
    config, inbox, client = queue
    for name in ("one", "two"):
        submit(client, name, job_type="pr_review", pr_url="https://github.com/example/app/pull/42",
               review_request_id=name)
    other = submit(client, "independent")
    monkeypatch.setattr(Workflow, "_eligible_review", lambda *_: True)
    started = []
    ready = threading.Barrier(2, timeout=3)

    def run(self, job):
        started.append(job.mcp_id)
        if len(started) <= 2:
            ready.wait()
        job.update(status="completed", implementation_status="completed")

    monkeypatch.setattr(Workflow, "run", run)
    assert cli._run_pass("run", config, tmp_path, inbox=inbox, inbox_only=True) == 0
    assert other in started[:2]
    assert sorted(started) == ["mcp-example-independent", "mcp-example-one", "mcp-example-two"]


def test_parallel_monitor_advances_cursor_in_queue_order_after_one_failure(queue, monkeypatch, tmp_path):
    config, inbox, client = queue
    for number in (1, 2, 3):
        submit(client, f"pr{number}", job_type="pr_maintenance", pr_url=f"https://github.com/example/app/pull/{number}")
    config["scan_limit"] = 2
    ready = threading.Barrier(2, timeout=3)
    finished = []

    def monitor(self, job):
        index = ready.wait()
        finished.append(job.key)
        if index == 0:
            raise RuntimeError("One PR failed")
        job.update(status="completed", implementation_status="completed")

    monkeypatch.setattr(Workflow, "monitor", monitor)
    assert cli._run_pass("monitor", config, tmp_path, inbox=inbox, mcp_only=True) == 1
    keys = sorted(p.stem for p in (tmp_path / "assignments").glob("*.json"))
    assert sorted(finished) == keys[:2]
    assert (tmp_path / "monitor-cursor-mcp").read_text() == keys[1]
    assert not client.capabilities()["worker_busy"]


def test_stopping_does_not_skip_unstarted_monitor_jobs(queue, monkeypatch, tmp_path):
    config, inbox, client = queue
    for number in (1, 2, 3):
        submit(client, f"pr{number}", job_type="pr_maintenance", pr_url=f"https://github.com/example/app/pull/{number}")
    stop = threading.Event()
    started = []
    ready = threading.Barrier(2, timeout=3)

    def monitor(self, job):
        started.append(job.key)
        ready.wait()
        stop.set()

    monkeypatch.setattr(Workflow, "monitor", monitor)
    assert cli._run_pass("monitor", config, tmp_path, inbox=inbox, stopping=stop.is_set) == 0
    keys = sorted(p.stem for p in (tmp_path / "assignments").glob("*.json"))
    assert sorted(started) == keys[:2]
    assert (tmp_path / "monitor-cursor").read_text() == keys[1]


def test_busy_count_tracks_active_jobs_until_the_last_worker_finishes(queue, monkeypatch, tmp_path):
    config, inbox, client = queue
    inbox.write_capabilities(config, ["implementation"])
    ids = {submit(client, name) for name in ("left", "right", "next")}
    ready = threading.Barrier(2, timeout=3)
    started = []
    counts = []

    def run(self, job):
        started.append(job.mcp_id)
        if len(started) <= 2:
            ready.wait()
            counts.append(client.capabilities().get("active_workers"))
            ready.wait()
        job.update(status="completed", implementation_status="completed")

    monkeypatch.setattr(Workflow, "run", run)
    assert cli._run_pass("run", config, tmp_path, inbox=inbox) == 0
    assert counts == [2, 2]
    assert sorted(started) == sorted(ids)
    caps = client.capabilities()
    assert caps["workers"] == 2 and caps["active_workers"] == 0 and not caps["worker_busy"]


def test_idle_slot_does_not_recheck_unavailable_pr_on_each_inbox_poll(queue, monkeypatch, tmp_path):
    config, inbox, client = queue
    submit(client, "running")
    submit(client, "unavailable", job_type="pr_review", pr_url="https://github.com/example/app/pull/42")
    polls = []
    requests = []
    stop = threading.Event()
    wait = cli.wait

    def unavailable(self, repo, number):
        requests.append(number)
        raise GitHubError("HTTP 404")

    def tick(*args, **kwargs):
        polls.append(len(requests))
        if len(polls) >= 3:
            stop.set()
        return wait(*args, **kwargs)

    def run(self, job):
        assert stop.wait(3)
        job.update(status="completed", implementation_status="completed")

    monkeypatch.setattr(Workflow, "run", run)
    monkeypatch.setattr(GitHub, "pull", unavailable)
    monkeypatch.setattr(cli, "wait", tick)
    assert cli._run_pass("run", config, tmp_path, inbox=inbox, inbox_interval=0.01, stopping=stop.is_set) == 0
    assert requests and len(polls) >= 3
    assert len(requests) == polls[0]


def test_worker_startup_errors_keep_exception_details_in_private_trace(queue, monkeypatch, tmp_path):
    from arondir.coordination import Store

    config, inbox, client = queue
    submit(client, "private")
    job = Store(config, lambda *args, **kwargs: None).next_job()
    trace = cli._trace(tmp_path, "run", config)
    alerts = []

    def fail(*args):
        raise RuntimeError("private customer detail")

    monkeypatch.setattr(cli, "_workflow", fail)
    monkeypatch.setattr(cli.Alerts, "issue", lambda self, *args, **kwargs: alerts.append((args, kwargs)))
    assert not cli._execute_job(job, config, trace)
    assert "private customer detail" in trace.path.read_text()
    assert "private customer detail" not in repr(alerts)
    assert "RuntimeError" in repr(alerts) and "private run log" in repr(alerts)


@pytest.mark.parametrize("git", [False, True])
def test_busy_controller_retries_queue_only_wakeup(queue, monkeypatch, tmp_path, git):
    from arondir.job_queue import QueueOrder

    config, inbox, _ = queue
    if git:
        config["specs_url"] = str(tmp_path / "example.git")
    runs, waits = [], []

    class Stop:
        def is_set(self):
            return len(waits) == 3

        def wait(self, timeout):
            waits.append(timeout)
            if len(waits) == 1:
                QueueOrder(git=git).save(inbox.inbox_dir, [])
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            elif len(waits) == 2:
                fcntl.flock(held, fcntl.LOCK_UN)

    def supervise(args, *rest):
        if args.command == "run":
            runs.append((len(waits), args.inbox_only))
        return True

    monkeypatch.setattr(cli, "supervise", supervise)
    with (tmp_path / "worker.lock").open("a") as held:
        assert cli.serve(config, tmp_path, stop_event=Stop(), poll_seconds=600, inbox_interval=0.1) == 0
    assert waits[1] == pytest.approx(0.1)
    assert runs == [(0, False), (2, not git)]


@pytest.mark.parametrize("strict", [False, True])
def test_pool_size_limit_is_shared_by_host_and_editor(tmp_path, strict):
    path = tmp_path / "config.toml"
    assert parse(BASE + "workers = 64", path, strict=strict)["workers"] == 64
    with pytest.raises(ValueError, match="workers must be at most 64"):
        parse(BASE + "workers = 65", path, strict=strict)


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("outcome", ["failed", "exception", "recovered", "awaiting_input"])
def test_only_final_failures_queue_a_diagnosis_without_opening_the_dashboard(queue, tmp_path, monkeypatch,
                                                                          workers, outcome):
    from arondir import run_diagnostics

    config, inbox, client = queue
    config["workers"] = workers
    submit(client, "diagnosis")
    alerts = []
    model_calls = []

    def answer(active, messages, **opts):
        model_calls.append(json.loads(messages[1]["content"]))
        return {"assessment": "A test failed.", "prompt": "Reproduce and fix it."}

    def run(self, job):
        self._event(job, "verification", check_number=1, exit_status=1)
        if outcome == "exception":
            raise RuntimeError("Unexpected failure with token ghp_secret1234567890")
        if outcome == "failed":
            job.update(status="failed", implementation_status="failed",
                       blocker="Verification check 1 failed with status 1")
        elif outcome == "awaiting_input":
            self._event(job, "awaiting_input")
            job.update(status="needs_clarification", implementation_status="blocked", blocker="Which option?")
        else:
            self._event(job, "verification", check_number=1, exit_status=0)
            job.update(status="completed", implementation_status="completed")

    monkeypatch.setattr(Workflow, "run", run)
    monkeypatch.setattr(cli.Alerts, "issue", lambda self, *args, **kwargs: alerts.append(args))
    monkeypatch.setattr(run_diagnostics, "request_json", answer)
    assert cli._run_pass("run", config, tmp_path, inbox=inbox) == int(outcome != "recovered")
    assert not model_calls
    if outcome in ("recovered", "awaiting_input"):
        if outcome == "recovered":
            assert not alerts
        assert not run_diagnostics.process_diagnosis(config)
        return
    marker, = (inbox.inbox_dir / "diagnoses").glob("*.json")
    assert len(json.loads(marker.read_text())) == 64
    assert run_diagnostics.process_diagnosis(config)
    assert model_calls[0]["repo"] == "example/app"
    if outcome == "exception":
        assert "Unexpected failure" in model_calls[0]["error"]
        assert "ghp_secret1234567890" not in str(model_calls)
    assert len(model_calls) == 1 and len(alerts) == 1
    assert (inbox.logs_dir / f"diagnosis-{marker.stem}.json").is_file()
    run_diagnostics.schedule_failure(config, marker.stem)
    assert not run_diagnostics.process_diagnosis(config)
