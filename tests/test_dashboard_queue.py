"""Queue forms control real inbox assignments and cannot race job dispatch."""

import fcntl
import json
import re

import pytest
from starlette.testclient import TestClient

from arondir import cli, dashboard_queue, inbox as inbox_module
from arondir.autoresearch_store import enqueue_job, is_cancelled
from arondir.cache import cache_lock
from arondir.config import parse
from arondir.coordination import Store
from arondir.inbox import InboxClient, InboxWorker
from arondir.job_queue import QueueOrder
from arondir.web import create_app
from arondir.workflow import Workflow


ORIGIN = {"Origin": "http://testserver"}


@pytest.fixture
def controller(tmp_path):
    config = parse(f'''owner = "example-bot"
allowed_repos = ["example/*"]
endpoints = {{ default = {{ url = "http://localhost:8000/v1" }} }}
models = {{ default = {{ endpoint = "default", model = "test" }} }}
routing = {{ default = "default" }}
data_dir = "{tmp_path}"
workers = 2
[mcp]
enabled = true
''', tmp_path / "config.toml")
    worker = InboxWorker(tmp_path)
    worker.ensure_dirs()
    worker.write_capabilities(config, ["implementation", "pr_maintenance", "autoresearch"])
    inbox = InboxClient(worker.inbox_dir, worker.public_state_dir, worker.logs_dir)
    app = create_app(
        logs_dir=inbox.logs_dir, public_state_dir=inbox.public_state_dir, inbox_dir=inbox.inbox_dir,
        admin_password="secret", allowed_hosts={"testserver"}, meta_dir=tmp_path / "meta",
        state_dir=tmp_path / "autoresearch-state",
    )
    return app, inbox, Store(config, lambda *args, **kwargs: None)


@pytest.fixture
def browser(controller):
    with TestClient(controller[0], follow_redirects=False) as client:
        assert client.post("/login", data={"password": "secret", "next": "/queue"}).status_code == 303
        yield client


def submit(inbox, name, **options):
    inbox.enqueue_command(
        "submit", job_id=f"job-{name}", session_id="session", granted_scopes=["jobs:submit"],
        session_repos=None, payload={"job_type": "implementation", "target_repo": "example/app",
                                     "title": name, "spec": "private instructions", **options},
    )
    return f"mcp:job-{name}"


def fields(browser, ref, action, url="/"):
    page = browser.get(url)
    assert page.status_code == 200
    rows = re.findall(r'<form method="post" action="/queue">(.*?)</form>', page.text, re.S)
    form = next(row for row in rows if f'value="{ref}"' in row)
    data = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form))
    return dict(data, action=action)


def edit(browser, ref, action):
    response = browser.post("/queue", data=fields(browser, ref, action), headers=ORIGIN)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/?updated=")


def test_queue_requires_admin_and_valid_same_origin_forms(controller, browser):
    app, inbox, store = controller
    ref = submit(inbox, "alpha", title="<script>alert(1)</script>")
    submit(inbox, "hidden", target_repo="another/repo")
    with TestClient(app, follow_redirects=False) as anonymous:
        assert anonymous.get("/queue").headers["location"] == "/login?next=%2Fqueue"
        assert anonymous.post("/queue").status_code == 303
    page = browser.get("/queue")
    assert 'action="/queue"' in browser.get("/").text
    assert "form-action 'self'" in page.headers["content-security-policy"]
    assert page.headers["cache-control"] == "no-store"
    assert "&lt;script&gt;" in page.text and "private instructions" not in page.text and "another/repo" not in page.text
    data = fields(browser, ref, "pause")
    assert browser.post("/queue", data=data, headers={"Origin": "https://invalid.test"}).status_code == 403
    assert browser.post("/queue", data=dict(data, _csrf=""), headers=ORIGIN).status_code == 403
    for changes in ({"action": "merge"}, {"action": ["pause", "cancel"]}, {"repo": "other/repo"}):
        assert browser.post("/queue", data=dict(data, **changes), headers=ORIGIN).status_code == 400
    assert browser.post("/queue", data=dict(data, ref="mcp:job-hidden"), headers=ORIGIN).status_code == 409
    assert store.next_job().mcp_id == "job-alpha"


def test_reorder_pause_resume_cancel_survive_ingestion_and_restart(controller, browser):
    _, inbox, store = controller
    first = submit(inbox, "first")
    second = submit(inbox, "second")
    third = submit(inbox, "third")
    stale = fields(browser, second, "down")
    edit(browser, second, "up")
    assert browser.post("/queue", data=stale, headers=ORIGIN).status_code == 409
    assert store.next_job().mcp_id == "job-second"
    edit(browser, second, "pause")
    edit(browser, first, "down")
    store = Store(store.config, store.emit)
    assert store.next_job().mcp_id == "job-third"
    edit(browser, third, "cancel")
    assert store.inbox.has_pending_control("job-third")["cancel"]
    assert store.next_job().mcp_id == "job-first"
    assert store._find_mcp_job("job-third").meta["status"] == "cancelled"
    edit(browser, second, "resume")
    assert store.next_job().mcp_id == "job-second"
    assert "job-third" not in browser.get("/queue").text


def test_queue_reads_only_active_index_after_worker_restart(controller, browser, monkeypatch):
    _, inbox, store = controller
    ref = submit(inbox, "first")
    store.ingest_inbox()
    store.inbox.write_job_projection({"job_id": "job-done", "status": "completed", "stage": "completed",
                                      "target_repo": "example/app"})
    (inbox.submissions_dir / "rejected.json").write_text('{"job_id":"rejected","status":"rejected"}')
    index = inbox.public_state_dir / "queue-jobs.json"
    index.unlink(missing_ok=True)
    store.inbox.write_capabilities(store.config, ["implementation"])
    reads = []
    read = inbox_module._read_json

    def record(path, **kwargs):
        if path.parent in (inbox.jobs_dir, inbox.submissions_dir):
            reads.append(path.name)
        return read(path, **kwargs)

    monkeypatch.setattr(inbox_module, "_read_json", record)
    edit(browser, ref, "pause")
    assert reads == []
    assert "job-done" not in index.read_text()
    assert "private instructions" not in index.read_text()
    index.write_text("invalid")
    assert browser.get("/queue").status_code == 503


def test_edit_does_not_hold_dispatch_lock_while_reading_and_rechecks_running(controller, browser, monkeypatch):
    _, inbox, store = controller
    ref = submit(inbox, "first")
    data = fields(browser, ref, "pause")
    observed = []

    def concurrent_start(directory):
        with cache_lock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB):
            observed.append(ref)
            store.inbox.set_worker_busy(True, running=[
                {"ref": ref, "run_id": "a" * 32, "work_type": "implementation", "repo": "example/app"},
            ])
        return []

    monkeypatch.setattr(dashboard_queue, "list_inbox_jobs", concurrent_start)
    assert browser.post("/queue", data=data, headers=ORIGIN).status_code == 409
    assert observed and ref not in QueueOrder.read(inbox.inbox_dir).paused


def test_running_monitor_outside_waiting_index_can_be_cancelled(controller, browser):
    _, inbox, store = controller
    store.inbox.write_job_projection({"job_id": "job-monitor", "job_type": "pr_maintenance",
                                      "target_repo": "example/app", "title": "Monitor my PR",
                                      "status": "in_progress", "stage": "pr_open"})
    assert "Monitor my PR" not in browser.get("/queue").text
    store.inbox.set_worker_busy(True, running=[
        {"ref": "mcp:job-monitor", "run_id": "a" * 32, "work_type": "pr_maintenance", "repo": "example/app"},
    ])
    assert "Monitor my PR" in browser.get("/queue").text
    edit(browser, "mcp:job-monitor", "cancel")
    assert store.inbox.has_pending_control("job-monitor")["cancel"]


def test_queue_pages_follow_manual_order_and_move_across_boundaries(controller, browser):
    _, inbox, _ = controller
    refs = [submit(inbox, f"page-{n:03}") for n in range(52)]
    QueueOrder().save(inbox.inbox_dir, list(reversed(refs)))
    first = browser.get("/queue").text
    assert first.count('name="ref"') == 50
    assert refs[2] in first and refs[1] not in first
    more = re.search(r'<a data-refresh data-refresh-page [^>]*href="(/queue\?after=[^"]+)">Next', first)[1]
    second = browser.get(more, headers={"X-Arondir-Refresh": "1"}).text
    assert second.startswith('<main data-refresh-seconds="15">') and second.endswith("</main>")
    assert f'<a data-refresh class="ui-refresh" href="{more.split("#")[0]}"' in second
    assert re.findall('data-key="([^"]+)"', second) == [refs[1], refs[0]]
    assert second.count('name="ref"') == 2
    assert refs[2] not in second and refs[1] in second and refs[0] in second
    assert 'href="/queue#waiting">Previous' in second
    data = fields(browser, refs[2], "down")
    moved = browser.post("/queue", data=data, headers=ORIGIN)
    assert moved.status_code == 303
    page = browser.get(moved.headers["location"]).text
    assert refs[2] in page and refs[1] not in page
    assert refs[1] in browser.get("/queue").text
    assert refs[51] in browser.get("/queue?after=mcp:job-missing").text
    filtered = browser.get("/?view=waiting").text
    assert 'href="/?view=waiting&amp;after=' in filtered
    assert 'action="/queue?view=waiting"' in filtered
    paused = browser.post("/queue?view=waiting", data=fields(browser, refs[51], "pause"), headers=ORIGIN)
    assert paused.status_code == 303 and "view=waiting" in paused.headers["location"]
    assert "Job paused." in browser.get(paused.headers["location"]).text


def test_reorder_during_research_eligibility_reselects_in_same_pass(controller, browser):
    _, inbox, store = controller
    def enqueue(title):
        return enqueue_job(inbox.inbox_dir, {"repo": "example/app", "goal": title},
                           {"enabled": True, "allowed_repos": ["example/app"]})["job_id"]

    first, second = enqueue("First"), enqueue("Second")
    QueueOrder().save(inbox.inbox_dir, ["research:" + first, "research:" + second])
    checked = []

    def eligible(job):
        checked.append(job.meta["job_id"])
        if len(checked) == 1:
            edit(browser, "research:" + second, "up")
        return True

    job = store.next_job(eligible=eligible)
    assert job is not None and job.meta["job_id"] == second
    assert checked == [first, second]
    assert (inbox.inbox_dir / f"job-{first}.json").exists()


def test_paused_pr_cannot_start_via_monitor_and_can_be_cancelled(controller, browser):
    _, inbox, store = controller
    ref = submit(inbox, "maintain", job_type="pr_maintenance", pr_url="https://github.com/example/app/pull/42")
    edit(browser, ref, "pause")
    assert store.next_job() is None
    assert list(store.monitor_jobs()) == []
    assert store.managed_prs == {"https://github.com/example/app/pull/42"}
    edit(browser, ref, "cancel")
    assert list(store.monitor_jobs(mcp_only=True)) == []
    assert store._find_mcp_job("job-maintain").meta["status"] == "cancelled"


def test_research_and_chat_share_order_without_exposing_research_goal(controller, browser):
    _, inbox, store = controller
    submit(inbox, "first")
    job = enqueue_job(inbox.inbox_dir, {"repo": "example/app", "goal": "private goal"},
                      {"enabled": True, "allowed_repos": ["example/app"]})
    ref = "research:" + job["job_id"]
    assert "private goal" not in browser.get("/queue").text
    edit(browser, ref, "up")
    edit(browser, ref, "pause")
    assert store.next_job().mcp_id == "job-first"
    edit(browser, ref, "resume")
    assert store.next_job().meta["job_id"] == job["job_id"]
    other = enqueue_job(inbox.inbox_dir, {"repo": "example/app", "goal": "private goal"},
                        {"enabled": True, "allowed_repos": ["example/app"]})
    edit(browser, "research:" + other["job_id"], "cancel")
    assert is_cancelled(inbox.inbox_dir, other["job_id"])


def test_running_jobs_reject_stale_pause_but_accept_cancellation(controller, browser, monkeypatch, tmp_path):
    _, inbox, store = controller
    first = submit(inbox, "first")
    stale = fields(browser, first, "pause")
    monkeypatch.setattr(Workflow, "_login", lambda *_: None)
    checked = []

    def run(self, job):
        page = browser.get("/queue")
        assert "1 of 2 workers busy" in page.text
        assert f'href="/runs/{job.record["mcp"]["run_ids"][0]}"' in page.text
        assert browser.post("/queue", data=stale, headers=ORIGIN).status_code == 409
        edit(browser, first, "cancel")
        with pytest.raises(RuntimeError, match="cancelled"):
            job.assert_current()
        checked.append(job.mcp_id)

    monkeypatch.setattr(Workflow, "run", run)
    assert cli._run_pass("run", store.config, tmp_path, inbox=store.inbox, inbox_only=True) == 0
    assert checked == ["job-first"]


@pytest.mark.parametrize("workers", [1, 2])
def test_pause_during_eligibility_wins_before_dispatch(controller, browser, monkeypatch, tmp_path, workers):
    _, inbox, store = controller
    store.config["workers"] = workers
    first = submit(inbox, "first")
    started = []

    def eligible(self, job):
        edit(browser, first, "pause")
        return True

    monkeypatch.setattr(Workflow, "eligible", eligible)
    monkeypatch.setattr(Workflow, "run", lambda self, job: started.append(job.mcp_id))
    assert cli._run_pass("run", store.config, tmp_path, inbox=store.inbox, inbox_only=True) == 0
    assert not started
    edit(browser, first, "resume")
    assert store.next_job().mcp_id == "job-first"


def test_read_only_policy_disables_controls(controller, browser):
    _, inbox, store = controller
    ref = submit(inbox, "first")
    data = fields(browser, ref, "cancel")
    store.config["mcp"]["max_scopes"] = ["jobs:read", "jobs:submit"]
    store.inbox.write_capabilities(store.config, ["implementation"])
    assert 'action="/queue"' not in browser.get("/queue").text
    assert browser.post("/queue", data=data, headers=ORIGIN).status_code == 403
    assert not store.inbox.has_pending_control("job-first")["cancel"]


def test_moving_a_dependent_job_cannot_bypass_the_plan(controller, browser):
    _, inbox, store = controller
    payload = {"job_type": "implementation", "target_repo": "example/app", "spec": "private"}
    inbox.enqueue_plan("d" * 32, [
        {"job_id": "job-parent", "payload": dict(payload, title="Parent"), "dependencies": {"depends_on": []}},
        {"job_id": "job-child", "payload": dict(payload, title="Child"),
         "dependencies": {"depends_on": ["job-parent"]}},
    ], "dashboard", None)
    edit(browser, "mcp:job-child", "up")
    assert store.next_job().mcp_id == "job-parent"
    assert "Waiting for dependencies" in browser.get("/queue").text
    edit(browser, "mcp:job-child", "cancel")
    store.ingest_inbox()
    assert inbox.get_job("job-child")["status"] == "cancelled"


def test_resume_wakes_free_slot_without_new_submission(controller, browser, monkeypatch, tmp_path):
    import threading

    _, inbox, store = controller
    submit(inbox, "first")
    ref = submit(inbox, "second")
    edit(browser, ref, "pause")
    started = []
    woke = threading.Event()
    resumed = threading.Event()
    real_wait = cli.wait

    def idle(*args, **kwargs):
        if not resumed.is_set():
            assert not store.inbox.due_pending_files()
            edit(browser, ref, "resume")
            resumed.set()
        return real_wait(*args, **kwargs)

    def run(self, job):
        started.append(job.mcp_id)
        if job.mcp_id == "job-first":
            assert woke.wait(3)
        else:
            assert "2 of 2 workers busy" in browser.get("/queue").text
            woke.set()
        job.update(status="completed", implementation_status="completed")

    monkeypatch.setattr(cli, "wait", idle)
    monkeypatch.setattr(Workflow, "_login", lambda *_: None)
    monkeypatch.setattr(Workflow, "run", run)
    assert cli._run_pass("run", store.config, tmp_path, inbox=store.inbox, inbox_only=True, inbox_interval=0.01) == 0
    assert started == ["job-first", "job-second"]


def test_git_queue_change_wakes_controller_before_next_full_poll(controller, monkeypatch, tmp_path):

    _, inbox, store = controller
    store.config["specs_url"] = str(tmp_path / "example.git")
    full_runs = []

    class Stop:
        ticks = 0

        def is_set(self):
            return self.ticks >= 2

        def wait(self, timeout):
            if self.ticks == 0:
                QueueOrder(git=True).save(inbox.inbox_dir, [])
            self.ticks += 1

    def run_pass(command, config, root, **kwargs):
        if command == "run" and not kwargs.get("inbox_only"):
            full_runs.append(True)
        return 0

    monkeypatch.setattr(cli, "_run_pass", run_pass)
    assert cli.serve(store.config, tmp_path, stop_event=Stop(), poll_seconds=600) == 0
    assert len(full_runs) == 2


def test_paused_experiment_does_not_trigger_idle_polls(controller, browser, tmp_path):
    _, inbox, _ = controller
    payload = enqueue_job(inbox.inbox_dir, {"repo": "example/app", "goal": "Reduce latency"},
                          {"enabled": True, "allowed_repos": ["example/app"]})
    ref = "research:" + payload["job_id"]
    edit(browser, ref, "pause")
    assert not cli._autoresearch_inbox_signature(tmp_path)
    edit(browser, ref, "cancel")
    assert cli._autoresearch_inbox_signature(tmp_path)


def test_one_shot_run_obeys_pause_during_eligibility(controller, browser, monkeypatch, tmp_path):
    _, inbox, store = controller
    ref = submit(inbox, "first")
    started = []

    def eligible(self, job):
        edit(browser, ref, "pause")
        return True

    monkeypatch.setattr(Workflow, "eligible", eligible)
    monkeypatch.setattr(Workflow, "run", lambda self, job: started.append(job.mcp_id))
    assert cli._run_pass("run", store.config, tmp_path) == 0
    assert started == []


def test_ordered_maintenance_waits_for_dispatch_instead_of_skipping_ahead_in_monitor(controller, browser):
    _, inbox, store = controller
    submit(inbox, "first")
    ref = submit(inbox, "maintain", job_type="pr_maintenance", pr_url="https://github.com/example/app/pull/42")
    edit(browser, ref, "up")
    edit(browser, ref, "down")
    assert store.next_job().mcp_id == "job-first"
    assert not list(store.monitor_jobs(mcp_only=True))


def test_cancel_deferred_submit_while_same_issue_is_busy(controller, browser):
    _, inbox, store = controller
    issue = "https://github.com/example/app/issues/17"
    submit(inbox, "first", source_issue_url=issue)
    active = store.next_job()
    store.in_flight.update([active.key, active.mcp_id])
    waiting = submit(inbox, "second", source_issue_url=issue)
    store.ingest_inbox()
    assert inbox.get_job("job-second")["status"] == "queued"
    edit(browser, waiting, "cancel")
    store.ingest_inbox()
    assert inbox.get_job("job-second")["status"] == "cancelled"
    assert not store.inbox.pending_files()
    active.assert_current()


def test_one_shot_run_reselects_after_reorder_during_eligibility(controller, browser, monkeypatch, tmp_path):
    _, inbox, store = controller
    submit(inbox, "first")
    ref = submit(inbox, "second")
    checked, started = [], []

    def eligible(self, job):
        checked.append(job.mcp_id)
        if len(checked) == 1:
            edit(browser, ref, "up")
        return True

    monkeypatch.setattr(Workflow, "eligible", eligible)
    monkeypatch.setattr(Workflow, "run", lambda self, job: started.append(job.mcp_id))
    assert cli._run_pass("run", store.config, tmp_path) == 0
    assert checked == ["job-first", "job-second"]
    assert started == ["job-second"]


def test_home_combines_queue_live_logs_and_history_without_duplicates(controller, browser):
    _, inbox, store = controller
    live = submit(inbox, "live", title="Fix the upload")
    waiting = submit(inbox, "later", title="Review the migration")
    running, done, failed = ("a" * 32, "b" * 32, "c" * 32)
    store.inbox.set_worker_busy(True, command="run", running=[
        {"ref": live, "run_id": running, "work_type": "implementation", "repo": "example/app"},
    ])
    for run_id, event in [
        (running, {"event": "workflow", "stage": "verifying"}),
        (done, {"event": "run.finished", "success": True}),
        (failed, {"event": "job.failed", "blocker": "Needs & input"}),
    ]:
        (inbox.logs_dir / f"run-{run_id}.jsonl").write_text(json.dumps(dict(event, command="run")) + "\n")
    page = browser.get("/")
    assert "form-action 'self'" in page.headers["content-security-policy"]
    assert page.text.count(f'href="/runs/{running}"') == 1
    assert page.text.index("Fix the upload") < page.text.index("Review the migration") < page.text.index("Run history")
    assert "Verifying" in page.text and "Needs &amp; input" in page.text
    assert 'href="/queue"' not in page.text and "private instructions" not in page.text
    assert 'aria-current="page">Tasks</a>' in browser.get("/queue").text
    attention = browser.get("/?view=attention", headers={"X-Arondir-Refresh": "1"}).text
    assert failed in attention and running not in attention and done not in attention and waiting not in attention
    assert "Needs &amp; input" in attention and 'href="/?view=attention"' in attention
    assert browser.post("/queue", data=fields(browser, waiting, "pause", "/"), headers=ORIGIN).status_code == 303
    assert "Paused" in browser.get("/").text


def test_current_queue_and_slot_take_precedence_over_a_recent_abandoned_attempt(controller, browser):
    from arondir.telemetry import Trace

    _, inbox, store = controller
    ref = submit(inbox, "resume", title="Resume work")
    previous = Trace(inbox.logs_dir.parent, "run")
    previous.emit("job.started", job_id="job-resume", repo="example/app")
    page = browser.get("/").text
    assert f'data-key="{ref}"' in page and previous.run_id not in page
    current = Trace(inbox.logs_dir.parent, "run")
    store.inbox.set_worker_busy(True, command="run", running=[
        {"ref": ref, "run_id": current.run_id, "work_type": "implementation", "repo": "example/app"},
    ])
    page = browser.get("/").text
    assert f'href="/runs/{current.run_id}"' in page and previous.run_id not in page
    assert browser.get(f"/runs/{previous.run_id}").status_code == 200


def test_automatic_review_and_queued_job_for_same_pr_are_distinguishable(controller, browser):
    _, inbox, store = controller
    queued = submit(inbox, "queued", job_type="pr_review",
                    pr_url="https://github.com/example/app/pull/289")
    run = "a" * 32
    # An automatic review slot carries no queue ref, unlike an MCP job slot.
    store.inbox.set_worker_busy(True, command="reviews", running=[
        {"run_id": run, "work_type": "pr_review", "repo": "example/app",
         "url": "https://github.com/example/app/pull/289"},
    ])
    (inbox.logs_dir / f"run-{run}.jsonl").write_text(json.dumps({
        "event": "workflow", "stage": "reviewing", "command": "reviews", "repo": "example/app",
        "work_type": "pr_review", "pr": "https://github.com/example/app/pull/289",
        "pass_index": 1, "pass_total": 2, "pass_name": "default",
    }) + "\n")
    page = browser.get("/").text
    # Same PR, two independent assignments: the live review and the queued job.
    assert f'href="/runs/{run}"' in page
    assert f'data-key="{queued}"' in page
    running_at, automatic_at, waiting_at = (
        page.index("<h2>Running"), page.index("Automatic review"), page.index("<h2>Waiting"))
    assert running_at < automatic_at < waiting_at
    assert f'title="{queued}"' in page[waiting_at:]


def test_monitoring_owns_live_checks_and_keeps_cancellation(controller, browser):
    _, inbox, store = controller
    ref = submit(inbox, "live", title="Watch the release")
    waiting = submit(inbox, "later")
    run_id = "d" * 32
    store.inbox.set_worker_busy(True, command="monitor", running=[
        {"ref": ref, "run_id": run_id, "work_type": "pr_maintenance", "repo": "example/app"},
    ])
    home = browser.get("/").text
    assert waiting in home and run_id not in home and "Watch the release" not in home
    (inbox.logs_dir / f"run-{run_id}.jsonl").write_text('{"event":"job.started","command":"monitor"}\n')
    page = browser.get("/monitoring")
    assert page.text.count(f'href="/runs/{run_id}"') == 1 and waiting not in page.text
    assert "Watch the release" in page.text and "private instructions" not in page.text
    form = re.search(r'<form method="post" action="([^"]+)">(.*?)</form>', page.text.split("<main", 1)[1], re.S)
    data = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form[2]))
    response = browser.post(form[1], data=dict(data, action="cancel"), headers=ORIGIN)
    assert response.status_code == 303 and response.headers["location"].startswith("/monitoring")
    assert store.inbox.has_pending_control("job-live")["cancel"]


@pytest.mark.parametrize(("command", "tab"), [("monitor", "/monitoring"), ("reviews", "/")])
def test_reserved_run_and_its_detail_share_the_worker_slot_before_first_event(controller, browser, command, tab):
    _, inbox, store = controller
    run = "e" * 32
    path = inbox.logs_dir / f"run-{run}.jsonl"
    path.touch()
    store.inbox.set_worker_busy(True, command=command, running=[
        {"run_id": run, "work_type": "pr_maintenance" if command == "monitor" else "pr_review", "repo": "example/app"},
    ])
    for content in ("", json.dumps(dict(event="run.started", command=command)) + "\n"):
        path.write_text(content)
        assert f'href="/runs/{run}"' in browser.get(tab).text
        detail = browser.get(f"/runs/{run}").text
        assert f'class="ui-back" href="{tab}"' in detail and "In progress" in detail
        assert "example/app" in detail and ">Incomplete</span>" not in detail


def test_experiment_row_links_results_to_the_right_run_and_retains_log_and_controls(controller, browser, tmp_path):
    from arondir.autoresearch_store import write_state

    _, inbox, store = controller
    jid, run = "1" * 32, "2" * 32
    store.inbox.set_worker_busy(True, command="run", running=[
        {"ref": f"research:{jid}", "run_id": run, "work_type": "autoresearch", "repo": "example/app"},
    ])
    trace = inbox.logs_dir / f"run-{run}.jsonl"
    trace.write_text(json.dumps(dict(command="run", event="job.started", repo="example/app",
                                     research_id=jid, work_type="autoresearch")) + "\n")
    state = {
        "repo": "example/app", "status": "researching", "goal_summary": "Reduce <latency>",
        "iterations_completed": 2, "max_iterations": 10, "run_id": run,
        "metric": {"name": "latency", "unit": "ms", "baseline": 50, "best": 42, "delta_pct": -16},
        "experiments": [{"index": 1, "metric": 50}, {"index": 2, "metric": 42}],
    }
    write_state(tmp_path / "autoresearch-state", jid, state)
    home = browser.get("/").text
    assert f'class="ui-title" href="/autoresearch/{jid}"' in home
    assert home.count(f'href="/runs/{run}"') == 1
    assert "Reduce &lt;latency&gt;" in home and "2 of 10 iterations" in home
    assert 'class="queue-cancel"' in home
    assert f'href="/autoresearch/{jid}"' in browser.get(f"/runs/{run}").text
    experiments = browser.get("/autoresearch").text
    assert "Active experiments" in experiments and "Experiment metric sparkline" in experiments
    assert "42ms" in experiments
    assert "experiments" not in browser.get("/api/autoresearch/jobs").json()["jobs"][0]
    trace.write_text(trace.read_text() + '{"event":"run.finished","command":"run"}\n')
    store.inbox.set_worker_busy(False)
    assert f'href="/autoresearch/{jid}"' in browser.get("/?view=finished").text
    for change in ({"run_id": "3" * 32}, {"repo": "example/other"}):
        write_state(tmp_path / "autoresearch-state", jid, state | change)
        page = browser.get("/").text
        assert f'href="/autoresearch/{jid}"' not in page and f'href="/runs/{run}"' in page
        assert "Reduce &lt;latency&gt;" not in page
        assert f'href="/autoresearch/{jid}"' not in browser.get(f"/runs/{run}").text


def test_history_uses_only_public_titles_linked_to_the_run_and_recovers_without_queue(controller, browser, monkeypatch):
    _, inbox, store = controller
    run_id = "1" * 32
    job = dict(job_id="job-finished", target_repo="example/app", status="completed", stage="completed",
               title="Fix <upload>", spec="private instructions", run_ids=[run_id])
    store.inbox.write_job_projection(job)
    trace = inbox.logs_dir / f"run-{run_id}.jsonl"
    event = dict(event="job.finished", command="run", job_id=job["job_id"], repo=job["target_repo"])
    trace.write_text(json.dumps(event) + '\n{"event":"run.finished"}\n')
    page = browser.get("/?view=finished").text
    assert "Fix &lt;upload&gt;" in page and "private instructions" not in page
    detail = browser.get(f"/runs/{run_id}").text
    assert "<h1>Fix &lt;upload&gt;</h1>" in detail and "private instructions" not in detail
    read_json = dashboard_queue._read_json

    def missing_title(path, **kwargs):
        if path.name == "job-finished.json":
            raise PermissionError
        return read_json(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(dashboard_queue, "_read_json", missing_title)
        for route in ("/", f"/runs/{run_id}"):
            response = browser.get(route)
            assert response.status_code == 200 and "example/app" in response.text
            assert "Fix &lt;upload&gt;" not in response.text
    store.inbox.write_job_projection(dict(job, run_ids=["2" * 32]))
    assert "Fix &lt;upload&gt;" not in browser.get(f"/runs/{run_id}").text
    assert "Fix &lt;upload&gt;" not in browser.get("/").text
    (inbox.public_state_dir / "queue-jobs.json").write_text("unavailable")
    page = browser.get("/")
    assert page.status_code == 200 and "Queue state unavailable" in page.text
    assert f'href="/runs/{run_id}"' in page.text and 'action="/queue"' not in page.text


def test_waiting_queue_and_running_slots_render_validated_source_links(controller, browser):
    _, _, store = controller
    store.inbox.write_job_projection(dict(
        job_id="job-wait-pr", job_type="pr_review", target_repo="example/app", status="queued",
        stage="queued", title="Review PR", pr_url="https://github.com/example/app/pull/42/",
    ))
    store.inbox.write_job_projection(dict(
        job_id="job-wait-issue", job_type="implementation", target_repo="example/app", status="queued",
        stage="queued", title="Implement issue", source_issue_url="https://github.com/example/app/issues/17",
    ))
    store.inbox.write_job_projection(dict(
        job_id="job-wait-cross", job_type="pr_review", target_repo="example/app", status="queued",
        stage="queued", title="Cross repo", pr_url="https://github.com/other/repo/pull/99",
    ))
    page = browser.get("/").text
    assert 'href="https://github.com/example/app/pull/42"' in page and "PR #42" in page
    assert 'href="https://github.com/example/app/issues/17"' in page and "Issue #17" in page
    assert "other/repo/pull/99" not in page
