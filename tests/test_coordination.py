import subprocess

import pytest

from arondir.coordination import Store

SPEC = """---
target_repo: example/project
source_issue_url: https://github.com/example/project/issues/12
status: ready_for_implementation
custom: [left, right]
---
# Requirements

Add a greeting.
"""
REL = "project/requirements/greeting.md"


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


class Queue:
    def __init__(self, root):
        self.root = root
        self.remote = root / "remote.git"
        self.writer = root / "writer"
        self.writer.mkdir()
        git(root, "init", "--bare", "--initial-branch=main", str(self.remote))
        git(self.writer, "init", "--initial-branch=main")
        git(self.writer, "config", "user.email", "writer@example.invalid")
        git(self.writer, "config", "user.name", "Writer")
        git(self.writer, "remote", "add", "origin", str(self.remote))
        self.write(REL, SPEC)

    def write(self, rel, content):
        if git(self.remote, "for-each-ref", "refs/heads/main"):
            git(self.writer, "pull", "--ff-only", "origin", "main")
        path = self.writer / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        git(self.writer, "add", rel)
        git(self.writer, "commit", "-m", "Update spec")
        git(self.writer, "push", "origin", "main")

    def store(self, owner="controller", **settings):
        return Store({
            "data_dir": str(self.root / owner),
            "owner": owner,
            "specs_url": str(self.remote),
            "specs_branch": "main",
            "allowed_repos": ["example/*"],
            **settings,
        }, lambda *args, **kwargs: None)

    def spec(self):
        return git(self.remote, "show", f"main:{REL}")


def test_claim_rechecks_after_competing_push(tmp_path):
    queue = Queue(tmp_path)
    winner = queue.store("first")

    def compete(job):
        if "claimed_by" not in job.meta:
            assert winner.next_job().meta["claimed_by"] == "first"
        return True

    assert queue.store("second").next_job(eligible=compete) is None
    assert "claimed_by: first" in queue.spec()


def test_concurrent_writer_content_survives_state_update(tmp_path):
    queue = Queue(tmp_path)
    worker = queue.store()
    job = worker.next_job()
    queue.write(REL, queue.spec().replace("Add a greeting.", "Add a kind greeting.") + "\n")
    job.update(implementation_status="implementing")
    assert "Add a kind greeting." in queue.spec()
    assert "left" in queue.spec()
    assert "right" in queue.spec()
    assert "implementation_status: implementing" in queue.spec()


def test_workers_can_finish_more_assignments_than_the_git_retry_budget(tmp_path, monkeypatch):
    import threading

    from arondir import cli
    from arondir.config import parse
    from arondir.workflow import Workflow

    queue = Queue(tmp_path)
    for i in range(1, 8):
        queue.write(f"project/requirements/{i}.md", SPEC.replace("issues/12", f"issues/{12+i}"))
    root = tmp_path / "state"
    inbox = cli.InboxWorker(root)
    inbox.ensure_dirs()
    config = parse(
        f'data_dir = "{root}"\nspecs_url = "{queue.remote}"\nworkers = 8\n'
        'owner = "controller"\nallowed_repos = ["example/*"]\n'
        'endpoints = { default = { url = "http://localhost:8000/v1" } }\n'
        'models = { default = { endpoint = "default", model = "test" } }\n'
        'routing = { default = "default" }',
        tmp_path / "config.toml",
    )
    ready = threading.Barrier(8, timeout=30)

    def finish(self, job):
        ready.wait()
        job.update(implementation_status="implementing")
        job.update(implementation_status="completed", status="completed")

    monkeypatch.setattr(Workflow, "eligible", lambda self, job: True)
    monkeypatch.setattr(Workflow, "run", finish)
    assert cli._run_pass("run", config, root, inbox=inbox) == 0
    completed = git(queue.remote, "grep", "-l", "implementation_status: completed", "main")
    assert len(completed.splitlines()) == 8


def test_material_legacy_update_normalizes_owner(tmp_path):
    queue = Queue(tmp_path)
    queue.write(REL, SPEC.replace("ready_for_implementation", "in_progress\nclaimed_by: old-controller"))
    job = queue.store(legacy_owner="old-controller").next_job()
    assert "claimed_by: old-controller" in queue.spec()
    job.update(implementation_status="implementing")
    assert "claimed_by: controller" in queue.spec()


def test_manual_resumes_private_state_and_surfaces_input_edits(tmp_path):
    queue = Queue(tmp_path)
    manual = tmp_path / "private.md"
    manual.write_text(SPEC.replace("source_issue_url: https://github.com/example/project/issues/12\n", ""))
    job = queue.store(specs_url="").next_job(manual)
    job.local["branch"] = "existing-branch"
    job.save_local()
    same = queue.store(specs_url="").next_job(manual)
    assert (same.key, same.local["branch"]) == (job.key, "existing-branch")
    manual.write_text(manual.read_text().replace("greeting", "salutation"))
    with pytest.raises((RuntimeError, ValueError), match="changed"):
        queue.store(specs_url="").next_job(manual)


def test_manual_adoption_transfers_pending_external_action(tmp_path):
    queue = Queue(tmp_path)
    manual = tmp_path / "private.md"
    manual.write_text(SPEC.replace("/12", "/13"))
    job = queue.store().next_job(manual)
    job.local["branch"] = "existing-branch"
    job.save_local()
    queue.write(REL, manual.read_text())
    adopted = queue.store().next_job(manual)
    assert adopted.key == job.key
    assert adopted.local["branch"] == "existing-branch"
    assert "claimed_by: controller" in queue.spec()


def test_claim_preserves_yaml_comments_and_markdown(tmp_path):
    queue = Queue(tmp_path)
    text = SPEC.replace("custom: [left, right]", "# Intake note\ncustom: [left, right] # keep this")
    queue.write(REL, text)
    assert queue.store().next_job()
    assert "# Intake note\ncustom: [left, right] # keep this" in queue.spec()
    assert queue.spec().endswith("# Requirements\n\nAdd a greeting.")


def test_ignores_nested_discovery_and_skips_stale_issue(tmp_path):
    queue = Queue(tmp_path)
    queue.write("project/deep/requirements/wrong.md", SPEC.replace("/12", "/13"))
    queue.write("second/requirements/ready.md", SPEC.replace("/12", "/14"))
    seen = []

    def eligible(job):
        url = job.meta["source_issue_url"]
        seen.append(url)
        return url.endswith("/14")

    assert queue.store().next_job(eligible=eligible).meta["source_issue_url"].endswith("/14")
    assert not any(url.endswith("/13") for url in seen)
    assert "status: ready_for_implementation" in queue.spec()


def test_linked_manual_cannot_reclaim_existing_queue_record(tmp_path):
    queue = Queue(tmp_path)
    manual = tmp_path / "private.md"
    manual.write_text(SPEC)
    with pytest.raises(RuntimeError, match="identity conflict.*greeting.md"):
        queue.store().next_job(manual)
    assert "claimed_by" not in queue.spec()


def test_changed_requirements_invalidate_external_action(tmp_path):
    queue = Queue(tmp_path)
    job = queue.store().next_job()
    queue.write(REL, queue.spec().replace("Add a greeting.", "Add a kind greeting.") + "\n")
    with pytest.raises(RuntimeError, match="requirements changed"):
        job.assert_current()


def test_unsupported_work_type_is_blocked(tmp_path):
    queue = Queue(tmp_path)
    queue.write(REL, SPEC.replace("custom:", "work_type: unsupported_kind\ncustom:"))
    assert queue.store().next_job() is None
    assert "status: blocked" in queue.spec()
    assert "blocker: unsupported work type" in queue.spec()


def test_legacy_changes_requested_is_monitorable(tmp_path):
    queue = Queue(tmp_path)
    text = SPEC.replace("/issues/", "/pull/").replace("source_issue_url", "source_pr_url")
    queue.write(REL, text.replace("status: ready_for_implementation", """status: reviewed
work_type: pr_review
review_outcome: CHANGES_REQUESTED
claimed_by: old-controller"""))
    worker = queue.store(legacy_owner="old-controller")
    assert worker.next_job() is None
    job, = worker.monitor_jobs()
    assert job.meta["review_outcome"] == "CHANGES_REQUESTED"
    head = git(queue.remote, "rev-parse", "main")
    job.update(review_outcome="CHANGES_REQUESTED")
    assert git(queue.remote, "rev-parse", "main") == head


def test_manual_review_withdrawal_stops_adoption(tmp_path):
    queue = Queue(tmp_path)
    manual = tmp_path / "private.md"
    text = SPEC.replace("/issues/12", "/pull/13").replace("source_issue_url", "source_pr_url")
    text = text.replace("custom:", "work_type: pr_review\npublish_review: true\ncustom:")
    manual.write_text(text)
    job = queue.store().next_job(manual)
    job.update(implementation_status="review_followup", review_outcome="changes_requested")
    queue.write(REL, text)
    manual.write_text(text.replace("ready_for_implementation", "withdrawn"))
    assert list(queue.store().monitor_jobs()) == []
    assert "status: ready_for_implementation" in queue.spec()


def test_linked_manual_runs_when_queue_explicitly_disabled(tmp_path):
    queue = Queue(tmp_path)
    manual = tmp_path / "private.md"
    manual.write_text(SPEC)
    job = queue.store(specs_url="").next_job(manual)
    assert job.is_manual


def test_linked_manual_defers_when_configured_queue_is_unavailable(tmp_path):
    queue = Queue(tmp_path)
    manual = tmp_path / "private.md"
    manual.write_text(SPEC)
    with pytest.raises(RuntimeError, match="coordination git fetch failed"):
        queue.store(specs_url=str(tmp_path / "missing.git")).next_job(manual)
    assert list((tmp_path / "controller" / "assignments").glob("*.json")) == []


def test_cross_repo_source_must_be_allowed(tmp_path):
    queue = Queue(tmp_path)
    manual = tmp_path / "private.md"
    manual.write_text(SPEC.replace("github.com/example/project", "github.com/outside/project"))
    with pytest.raises(ValueError, match="source repository outside/project is outside allowed_repos"):
        queue.store(specs_url="").next_job(manual)


def test_update_rejects_changed_owner(tmp_path):
    queue = Queue(tmp_path)
    job = queue.store().next_job()
    queue.write(REL, queue.spec().replace("claimed_by: controller", "claimed_by: replacement") + "\n")
    with pytest.raises(RuntimeError, match="claimed_by changed"):
        job.update(implementation_status="implementing")
    assert "claimed_by: replacement" in queue.spec()
    assert "implementation_status: implementing" not in queue.spec()


def test_manual_publication_stops_when_intake_appears(tmp_path):
    queue = Queue(tmp_path)
    manual = tmp_path / "private.md"
    manual.write_text(SPEC.replace("/12", "/13"))
    job = queue.store().next_job(manual)
    queue.write(REL, manual.read_text())
    with pytest.raises(RuntimeError, match="coordination record"):
        job.assert_current()


def test_explicit_review_comments_are_distinct_assignments(tmp_path):
    queue = Queue(tmp_path)
    text = SPEC.replace("/issues/12", "/pull/13").replace("source_issue_url", "source_pr_url")
    text = text.replace("custom:", """work_type: pr_review
review_request_url: https://github.com/example/project/pull/13#issuecomment-123
custom:""")
    queue.write(REL, text)
    queue.write("project/requirements/another.md", text.replace("issuecomment-123", "issuecomment-456"))
    first = queue.store().next_job()
    first.update(status="completed", implementation_status="reviewed")
    second = queue.store().next_job()
    assert first.key != second.key


def test_review_request_comment_must_belong_to_source_pr(tmp_path):
    queue = Queue(tmp_path)
    manual = tmp_path / "private.md"
    text = SPEC.replace("/issues/12", "/pull/13").replace("source_issue_url", "source_pr_url")
    manual.write_text(text.replace("custom:", """work_type: pr_review
review_request_url: https://github.com/example/project/pull/14#issuecomment-123
custom:"""))
    with pytest.raises(ValueError, match="review request must link to a comment on its source PR"):
        queue.store(specs_url="").next_job(manual)


def test_legacy_source_fields_produce_canonical_issue_identity(tmp_path):
    queue = Queue(tmp_path)
    text = SPEC.replace("source_issue_url: https://github.com/example/project/issues/12",
                        "source_repo: Example/Project\nsource_issue: 12")
    queue.write(REL, text)
    worker = queue.store()
    assert worker.next_job().meta["source_issue_url"] == "https://github.com/example/project/issues/12"
    assert worker.known_issue_urls == {"https://github.com/example/project/issues/12"}


class IssueEvidence:
    def __init__(self):
        self.thread = []

    def login(self):
        return "controller"

    def issue(self, repo, number):
        return {"state": "open", "assignees": [{"login": "controller"}]}

    def comments(self, repo, number):
        return self.thread


def test_waiting_owned_assignment_yields_to_ready_work(tmp_path):
    from arondir.workflow import Workflow

    queue = Queue(tmp_path)
    store = queue.store()
    evidence = IssueEvidence()
    workflow = Workflow(store.config, None, store.emit, github=evidence)
    blocked = store.next_job()
    blocked.update(status="needs_clarification", implementation_status="blocked")
    # A controller can stop after the coordination update and before its ledger write.
    queue.write("project/requirements/second.md", SPEC.replace("/12", "/13"))

    selected = store.next_job(eligible=workflow.eligible)
    assert selected.meta["source_issue_url"].endswith("/13")


def test_legacy_blocked_assignment_resumes_after_source_evidence_changes(tmp_path):
    from arondir.workflow import Workflow

    queue = Queue(tmp_path)
    store = queue.store()
    evidence = IssueEvidence()
    workflow = Workflow(store.config, None, store.emit, github=evidence)
    blocked = store.next_job()
    blocked.update(implementation_status="blocked")

    assert store.next_job(eligible=workflow.eligible) is None
    evidence.thread.append({"id": 99, "body": "This is the missing decision."})
    assert store.next_job(eligible=workflow.eligible).key == blocked.key


def test_waiting_fingerprint_does_not_hide_pending_intent(tmp_path):
    from arondir.workflow import Workflow

    queue = Queue(tmp_path)
    store = queue.store()
    evidence = IssueEvidence()
    workflow = Workflow(store.config, None, store.emit, github=evidence)
    blocked = store.next_job()
    blocked.update(implementation_status="blocked")
    blocked.local["waiting"] = workflow._issue_fingerprint(blocked, workflow._issue_context(blocked))
    blocked.local["pending"] = {"kind": "pull"}
    blocked.save_local()
    assert store.next_job(eligible=workflow.eligible).key == blocked.key


def test_unsupported_block_is_reported_after_claim_and_on_repeated_scan(tmp_path):
    queue = Queue(tmp_path)
    queue.write(REL, SPEC.replace("custom:", "work_type: unsupported_kind\ncustom:"))
    store = queue.store()
    events = []
    store.emit = lambda event, **fields: events.append((event, fields))
    for _ in range(2):
        events.clear()
        assert store.next_job() is None
        assert any(event == "assignment_blocked" and fields["path"] == REL
                   and fields["reason"] == "unsupported work type" for event, fields in events)


def test_manual_unlinked_clarification_resume_keeps_both_inputs(tmp_path):
    from arondir.workflow import Workflow

    queue = Queue(tmp_path)
    store = queue.store(specs_url="")
    workflow = Workflow(store.config, None, store.emit, github=IssueEvidence())
    path = tmp_path / "private.md"
    original = SPEC.replace("source_issue_url: https://github.com/example/project/issues/12\n", "")
    path.write_text(original)
    job = store.next_job(path, eligible=workflow.eligible)
    job.local["waiting"] = workflow._issue_fingerprint(job, {})
    job.update(status="needs_clarification", implementation_status="blocked",
               blocker="Which greeting should be used?")
    revised = original + "\nUse the greeting Hello.\n"
    path.write_text(revised)
    with pytest.raises(RuntimeError, match="changed"):
        job.assert_current()

    resumed = store.next_job(path, eligible=workflow.eligible)
    assert resumed.key == job.key
    assert "Use the greeting Hello." in resumed.body
    manual = store._record(job.key)["manual"]
    assert manual["original"] == original
    assert manual["revisions"][-1]["input"] == revised
    assert manual["digest"] == manual["revisions"][-1]["digest"]
    assert manual["original_digest"] != manual["digest"]
    resumed.assert_current()


@pytest.mark.parametrize("pending", [False, True])
def test_manual_clarification_rejects_authority_or_pending_changes(tmp_path, pending):
    queue = Queue(tmp_path)
    store = queue.store(specs_url="")
    path = tmp_path / "private.md"
    original = SPEC.replace("source_issue_url: https://github.com/example/project/issues/12\n", "")
    path.write_text(original)
    job = store.next_job(path)
    if pending:
        job.local["pending"] = {"kind": "push"}
    job.update(status="needs_clarification", implementation_status="blocked")
    revised = original + "\nClarification.\n"
    if not pending:
        revised = revised.replace("example/project", "example/other")
    path.write_text(revised)
    with pytest.raises(RuntimeError, match="changed"):
        store.next_job(path)


def test_last_checked_changes_only_with_material_transition(tmp_path, monkeypatch):
    queue = Queue(tmp_path)
    monkeypatch.setattr("arondir.coordination._now", lambda: "2026-01-01T00:00:00Z")
    job = queue.store().next_job()
    assert job.meta["last_checked_at"] == "2026-01-01T00:00:00Z"
    head = git(queue.remote, "rev-parse", "main")
    monkeypatch.setattr("arondir.coordination._now", lambda: "2026-01-01T00:00:01Z")
    job.update(implementation_status="planning", last_checked_at="2026-01-01T00:00:01Z")
    assert git(queue.remote, "rev-parse", "main") == head
    job.update(implementation_status="implementing")
    assert job.meta["last_checked_at"] == "2026-01-01T00:00:01Z"


def test_technical_block_retries_behind_ready_work(tmp_path, monkeypatch):
    queue = Queue(tmp_path)
    store = queue.store()
    monkeypatch.setattr("arondir.coordination.time", lambda: 1_000)
    failed = store.next_job()
    failed.record_failure()
    assert failed.meta["implementation_status"] == "blocked"
    assert store.next_job() is None
    queue.write("project/requirements/second.md", SPEC.replace("/12", "/13"))
    monkeypatch.setattr("arondir.coordination.time", lambda: 10_000)
    other = store.next_job()
    assert other.meta["source_issue_url"].endswith("/13")
    other.update(status="completed", implementation_status="merged")
    retry = store.next_job()
    assert retry.key == failed.key
    retry.finish_work()
    assert retry.meta["implementation_status"] == "planning"


def test_technical_failure_preserves_pending_action_and_manual_can_retry(tmp_path, monkeypatch):
    queue = Queue(tmp_path)
    store = queue.store(specs_url="")
    monkeypatch.setattr("arondir.coordination.time", lambda: 1_000)
    path = tmp_path / "private.md"
    path.write_text(SPEC.replace("source_issue_url: https://github.com/example/project/issues/12\n", ""))
    job = store.next_job(path)
    job.local["pending"] = {"kind": "push"}
    job.save_local()
    job.record_failure()
    assert job.meta["implementation_status"] == "planning"
    assert store.next_job(path).local["pending"] == {"kind": "push"}
    job.local.pop("pending")
    job.record_failure()
    assert store.next_job(path).meta["implementation_status"] == "blocked"


def test_monitor_reuses_queue_snapshot_and_defers_duplicate_identity(tmp_path, monkeypatch):
    queue = Queue(tmp_path)
    store = queue.store()
    manual = tmp_path / "manual.md"
    manual.write_text(SPEC.replace("/12", "/13"))
    job = store.next_job(manual)
    job.update(implementation_pr="https://github.com/example/project/pull/15", implementation_status="pr_open")
    monkeypatch.setattr(store, "_queued_for_identity", lambda *_: pytest.fail("redundant queue scan"))
    assert [candidate.key for candidate in store.monitor_jobs()] == [job.key]
    queue.write(REL, manual.read_text())
    queue.write("other/requirements/duplicate.md", manual.read_text())
    assert list(store.monitor_jobs()) == []


def test_environment_request_retries_and_clears_after_recovery(tmp_path, monkeypatch):
    queue = Queue(tmp_path)
    store = queue.store()
    monkeypatch.setattr("arondir.coordination.time", lambda: 1000)
    job = store.next_job()
    request = "Provide an offline toolchain for the requested package manager."
    job.record_failure(blocker=request)
    assert job.meta["blocker"] == request
    assert store.next_job() is None
    monkeypatch.setattr("arondir.coordination.time", lambda: 10000)
    retry = store.next_job()
    assert retry.key == job.key
    retry.finish_work()
    assert retry.meta["implementation_status"] == "planning"
    assert not retry.meta.get("blocker")


def test_preparation_blocker_is_emailed_once_and_cleared_on_retry(tmp_path, monkeypatch):
    from arondir.cli import process_job
    from arondir.discovery import PreparationBlocked
    from arondir.telemetry import Alerts, Trace

    store = Queue(tmp_path).store()
    trace = Trace(tmp_path, "run")
    alerts = Alerts(tmp_path, {"enabled": True, "from": "a@example.org", "to": ["b@example.org"]}, trace)
    messages = []
    monkeypatch.setattr(alerts, "_send", messages.append)
    request = "Provide an offline package store."
    def missing(job):
        raise PreparationBlocked(request)
    for clock in (1000, 10000):
        monkeypatch.setattr("arondir.coordination.time", lambda: clock)
        job = store.next_job()
        assert not process_job(job, missing, trace, alerts)
        assert job.meta["blocker"] == request
    assert len(messages) == 1
    assert request in messages[0].get_body(("plain",)).get_content()
    monkeypatch.setattr("arondir.coordination.time", lambda: 20000)
    recovered = store.next_job()
    assert process_job(recovered, lambda job: None, trace, alerts)
    assert recovered.meta["implementation_status"] == "planning"
    assert not recovered.meta.get("blocker")


def test_autoresearch_spec_frontmatter_validation_and_clamping(tmp_path):
    from arondir import autoresearch_store
    from arondir.coordination import AUTORESEARCH, WORK_TYPES

    assert AUTORESEARCH == "autoresearch"
    assert AUTORESEARCH in WORK_TYPES

    queue = Queue(tmp_path)
    ar_cfg = {
        "enabled": True,
        "default_max_iterations": 12,
        "max_iterations_limit": 30,
        "default_max_minutes": 20,
        "max_minutes_limit": 90,
        "default_open_pr": False,
    }
    valid_id = "a" * 32
    valid_spec = """---
target_repo: example/project
work_type: autoresearch
status: ready_for_implementation
base_branch: feature/bench-suite
public_title: Optimize hot parser loop
max_iterations: 999
max_minutes: 500
open_pr: true
measure_cmd: pytest -q --benchmark
checks_cmd: pytest -q
metric_name: latency_ms
metric_unit: ms
metric_direction: lower
job_id: """ + valid_id + """
---
# Goal

Reduce parser allocations by at least 20%.
"""
    queue.write(REL, valid_spec)
    queued_store = queue.store(autoresearch=ar_cfg)
    queued_job = queued_store.next_job()
    assert queued_job is not None
    assert queued_job.meta["work_type"] == "autoresearch"
    assert queued_job.meta["implementation_status"] == "researching"
    assert queued_job.meta["base_branch"] == "feature/bench-suite"
    assert queued_job.meta["public_title"] == "Optimize hot parser loop"
    assert queued_job.meta["max_iterations"] == 30
    assert queued_job.meta["max_minutes"] == 90
    assert queued_job.meta["open_pr"] is True
    assert queued_job.meta["measure_cmd"] == "pytest -q --benchmark"
    assert queued_job.meta["checks_cmd"] == "pytest -q"
    assert queued_job.meta["metric_name"] == "latency_ms"
    assert queued_job.meta["metric_unit"] == "ms"
    assert queued_job.meta["metric_direction"] == "lower"
    assert queued_job.meta["job_id"] == valid_id

    manual_defaults = tmp_path / "manual-defaults.md"
    manual_defaults.write_text(
        "---\ntarget_repo: example/project\nwork_type: autoresearch\n---\nOptimize memory usage.\n",
        encoding="utf-8",
    )
    manual_store = queue.store("manual-worker", specs_url="", autoresearch=ar_cfg)
    manual_job = manual_store.next_job(manual_defaults)
    assert manual_job is not None
    assert manual_job.meta["work_type"] == "autoresearch"
    assert manual_job.meta["implementation_status"] == "researching"
    assert manual_job.meta["max_iterations"] == 12
    assert manual_job.meta["max_minutes"] == 20
    assert manual_job.meta["open_pr"] is False

    invalid_fields = [
        ("base_branch", "../escape"),
        ("base_branch", "-flag"),
        ("base_branch", "bad.lock"),
        ("base_branch", "has space"),
        ("base_branch", 123),
        ("public_title", ""),
        ("public_title", 42),
        ("public_title", "line1\nline2"),
        ("max_iterations", 0),
        ("max_iterations", -5),
        ("max_iterations", True),
        ("max_iterations", "10"),
        ("max_minutes", 0),
        ("max_minutes", -1),
        ("max_minutes", False),
        ("max_minutes", "60"),
        ("open_pr", "yes"),
        ("open_pr", 1),
        ("measure_cmd", ""),
        ("measure_cmd", 123),
        ("checks_cmd", "   "),
        ("checks_cmd", False),
        ("metric_name", ""),
        ("metric_name", "bad\nname"),
        ("metric_unit", ""),
        ("metric_unit", 99),
        ("metric_direction", "sideways"),
        ("metric_direction", True),
        ("job_id", "not-hex"),
        ("job_id", "A" * 32),
    ]
    for idx, (field, bad_value) in enumerate(invalid_fields):
        bad_manual = tmp_path / f"bad-{idx}.md"
        import yaml

        frontmatter = yaml.safe_dump(
            {"target_repo": "example/project", "work_type": "autoresearch", field: bad_value},
            sort_keys=False,
        )
        bad_manual.write_text(f"---\n{frontmatter}---\nOptimize.\n", encoding="utf-8")
        with pytest.raises(ValueError):
            manual_store.next_job(bad_manual)

        queue.write(f"project/requirements/bad-{idx}.md", f"---\n{frontmatter}status: ready_for_implementation\n---\nOptimize.\n")

    events = []
    scan_store = queue.store("scanner", autoresearch=ar_cfg)
    scan_store.emit = lambda event, **fields: events.append((event, fields))
    # Existing valid REL is already claimed by "controller", and invalid specs are skipped cleanly.
    assert scan_store.next_job() is None
    invalid_paths = {fields["path"] for event, fields in events if event == "invalid_spec"}
    assert len(invalid_paths) == len(invalid_fields)
    assert autoresearch_store.JOB_ID_RE.fullmatch(valid_id)


def test_inbox_job_claimed_and_prioritized_over_idle_git_queue(tmp_path):
    from arondir import autoresearch_store

    queue = Queue(tmp_path)
    store = queue.store()
    data_dir = tmp_path / "controller"
    meta = {
        "allowed_repos": ["example/*"],
        "enabled": True,
        "default_max_iterations": 25,
        "max_iterations_limit": 100,
        "default_max_minutes": 60,
        "max_minutes_limit": 480,
        "default_open_pr": True,
    }
    inbox_dir = data_dir / "inbox"
    enqueued = autoresearch_store.enqueue_job(
        inbox_dir,
        {
            "repo": "example/project",
            "goal": "Speed up JSON serialization without changing wire output.",
            "public_title": "Speed up serialization",
            "measure_cmd": "pytest -q",
        },
        meta,
    )
    job_id = enqueued["job_id"]
    inbox_file = inbox_dir / f"job-{job_id}.json"
    assert inbox_file.is_file()

    # Prioritized ahead of Git queue (which currently has an untouched SPEC).
    job = store.next_job()
    assert job is not None
    assert job.source == "inbox"
    assert job.is_manual
    assert job.meta["work_type"] == "autoresearch"
    assert job.meta["job_id"] == job_id
    assert job.meta["target_repo"] == "example/project"
    assert job.meta["implementation_status"] == "researching"
    assert job.meta["status"] == "in_progress"
    assert not inbox_file.exists()
    assignment_file = data_dir / "assignments" / f"{job.key}.json"
    assert assignment_file.is_file()
    assert (assignment_file.stat().st_mode & 0o777) == 0o600
    assert (assignment_file.parent.stat().st_mode & 0o777) == 0o700
    assert "status: ready_for_implementation" in queue.spec()

    # Subsequent next_job() resumes the already-claimed in-progress inbox job.
    job.local["pi_started"] = True
    job.save_local()
    resumed = store.next_job()
    assert resumed is not None
    assert resumed.key == job.key
    assert resumed.source == "inbox"
    assert resumed.meta["job_id"] == job_id
    assert resumed.local["pi_started"] is True
    resumed.assert_current()
    resumed.update(implementation_status="verifying")
    assert resumed.meta["implementation_status"] == "verifying"

    # Specific claim_inbox_job claims targeted job out of multiple pending entries.
    resumed.update(status="completed", implementation_status="completed")
    first = autoresearch_store.enqueue_job(inbox_dir, {"repo": "example/project", "goal": "First goal"}, meta)
    second = autoresearch_store.enqueue_job(inbox_dir, {"repo": "example/project", "goal": "Second goal"}, meta)
    assert store.claim_inbox_job(second["job_id"], eligible=lambda j: False) is None
    assert (inbox_dir / f"job-{second['job_id']}.json").is_file()
    targeted = store.claim_inbox_job(second["job_id"])
    assert targeted is not None
    assert targeted.source == "inbox"
    assert targeted.meta["job_id"] == second["job_id"]
    assert not (inbox_dir / f"job-{second['job_id']}.json").exists()
    assert (inbox_dir / f"job-{first['job_id']}.json").is_file()
    assert store.claim_inbox_job(second["job_id"]).key == targeted.key

    # Invalid job_id and symlinked inbox/assignment entries are rejected.
    with pytest.raises(ValueError):
        store.claim_inbox_job("../bad")
    decoy = tmp_path / "decoy.json"
    decoy.write_text('{"repo": "example/project", "goal": "Symlinked"}', encoding="utf-8")
    symlink_id = "f" * 32
    (inbox_dir / f"job-{symlink_id}.json").symlink_to(decoy)
    with pytest.raises(ValueError, match="symbolic link"):
        store.claim_inbox_job(symlink_id)

    # An invalid inbox entry emits invalid_spec without blocking valid entries behind it.
    targeted.update(status="completed", implementation_status="completed")
    bad_id = "e" * 32
    (inbox_dir / f"job-{bad_id}.json").write_text(
        '{"job_id": "' + bad_id + '", "repo": "forbidden/repo", "goal": "Bad repo"}',
        encoding="utf-8",
    )
    events = []
    store.emit = lambda event, **fields: events.append((event, fields))
    claimed_first = store.next_job()
    assert claimed_first is not None
    assert claimed_first.meta["job_id"] == first["job_id"]
    assert any(event == "invalid_spec" and bad_id in fields.get("path", "") for event, fields in events)


def test_autoresearch_terminal_failed_and_cancelled_not_retried(tmp_path, monkeypatch):
    from arondir import autoresearch_store

    queue = Queue(tmp_path)
    store = queue.store(specs_url="")
    data_dir = tmp_path / "controller"
    meta = {
        "allowed_repos": ["example/*"],
        "enabled": True,
        "default_max_iterations": 25,
        "max_iterations_limit": 100,
        "default_max_minutes": 60,
        "max_minutes_limit": 480,
        "default_open_pr": True,
    }
    inbox_dir = data_dir / "inbox"

    first = autoresearch_store.enqueue_job(inbox_dir, {"repo": "example/project", "goal": "Job one"}, meta)
    job_failed = store.claim_inbox_job(first["job_id"])
    assert job_failed is not None

    # Pre-pi_started failure still records retryable technical_failure and retries once due.
    monkeypatch.setattr("arondir.coordination.time", lambda: 1_000)
    job_failed.record_failure(blocker="Pre-run preparation needed.")
    assert job_failed.technical_failure is not None
    assert job_failed.meta["implementation_status"] == "blocked"
    assert store.next_job() is None

    monkeypatch.setattr("arondir.coordination.time", lambda: 10_000)
    retried = store.next_job()
    assert retried is not None and retried.key == job_failed.key

    # Once pi_started is truthy, record_failure transitions to terminal failed without technical_failure.
    retried.update(implementation_status="researching", blocker=None)
    retried.local["pi_started"] = True
    retried.save_local()
    retried.record_failure(blocker="Verification failed after run.")
    assert retried.technical_failure is None
    assert "technical_failure" not in retried.local
    assert retried.meta["status"] == "failed"
    assert retried.meta["implementation_status"] == "failed"
    assert retried.meta["blocker"] == "Verification failed after run."
    assert store._is_terminal(retried) is True

    second = autoresearch_store.enqueue_job(inbox_dir, {"repo": "example/project", "goal": "Job two"}, meta)
    job_cancelled = store.claim_inbox_job(second["job_id"])
    assert job_cancelled is not None
    job_cancelled.update(status="cancelled", implementation_status="cancelled")
    assert store._is_terminal(job_cancelled) is True

    third = autoresearch_store.enqueue_job(inbox_dir, {"repo": "example/project", "goal": "Job three"}, meta)
    job_stage_failed = store.claim_inbox_job(third["job_id"])
    assert job_stage_failed is not None
    job_stage_failed.update(implementation_status="failed")
    assert store._is_terminal(job_stage_failed) is True

    monkeypatch.setattr("arondir.coordination.time", lambda: 20_000)
    assert store.next_job() is None
    assert list(store.monitor_jobs()) == []


def test_autoresearch_pr_open_is_monitorable(tmp_path):
    from arondir import autoresearch_store

    queue = Queue(tmp_path)
    store = queue.store()
    data_dir = tmp_path / "controller"
    meta = {
        "allowed_repos": ["example/*"],
        "enabled": True,
        "default_max_iterations": 25,
        "max_iterations_limit": 100,
        "default_max_minutes": 60,
        "max_minutes_limit": 480,
        "default_open_pr": True,
    }
    enqueued = autoresearch_store.enqueue_job(
        data_dir / "inbox",
        {"repo": "example/project", "goal": "Optimize query plan"},
        meta,
    )
    inbox_job = store.claim_inbox_job(enqueued["job_id"])
    assert inbox_job is not None
    inbox_job.update(
        implementation_pr="https://github.com/example/project/pull/42",
        implementation_status="pr_open",
    )

    queue.write(
        REL,
        "---\ntarget_repo: example/project\nwork_type: autoresearch\nstatus: ready_for_implementation\n---\nOptimize cache.\n",
    )
    queued_job = store.next_job()
    assert queued_job is not None
    assert queued_job.meta["work_type"] == "autoresearch"
    queued_job.update(
        implementation_pr="https://github.com/example/project/pull/43",
        implementation_status="pr_open",
    )

    monitored = {job.key: job for job in store.monitor_jobs()}
    assert set(monitored) == {inbox_job.key, queued_job.key}
    assert monitored[inbox_job.key].meta["implementation_pr"] == "https://github.com/example/project/pull/42"
    assert monitored[queued_job.key].meta["implementation_pr"] == "https://github.com/example/project/pull/43"
    assert store.next_job() is None


def test_autoresearch_record_failure_keeps_pushed_head_and_pr_open_retryable(tmp_path, monkeypatch):
    from arondir import autoresearch_store

    queue = Queue(tmp_path)
    store = queue.store(specs_url="")
    meta = {
        "allowed_repos": ["example/*"],
        "enabled": True,
        "default_max_iterations": 25,
        "max_iterations_limit": 100,
        "default_max_minutes": 60,
        "max_minutes_limit": 480,
        "default_open_pr": True,
    }
    inbox_dir = tmp_path / "controller" / "inbox"

    # Case 1: pushed head before PR creation remains retryable despite pi_started=True.
    first = autoresearch_store.enqueue_job(inbox_dir, {"repo": "example/project", "goal": "Pushed head"}, meta)
    pushed_job = store.claim_inbox_job(first["job_id"])
    assert pushed_job is not None
    pushed_job.local["pi_started"] = True
    pushed_job.local["head"] = "a" * 40
    pushed_job.save_local()

    monkeypatch.setattr("arondir.coordination.time", lambda: 1_000)
    pushed_job.record_failure(blocker="Transient GitHub error creating PR.")
    assert pushed_job.technical_failure is not None
    assert pushed_job.meta["status"] == "in_progress"
    assert pushed_job.meta["implementation_status"] == "blocked"
    assert store._is_terminal(pushed_job) is False
    assert store.next_job() is None

    monkeypatch.setattr("arondir.coordination.time", lambda: 10_000)
    retried = store.next_job()
    assert retried is not None and retried.key == pushed_job.key
    retried.finish_work()
    assert retried.meta["implementation_status"] == "researching"
    assert not retried.meta.get("blocker")

    # Case 2: pr_open job during monitor remains monitorable via technical_failure despite pi_started=True.
    retried.update(
        implementation_pr="https://github.com/example/project/pull/44",
        implementation_status="pr_open",
    )
    monkeypatch.setattr("arondir.coordination.time", lambda: 20_000)
    retried.record_failure(blocker="Transient GitHub API error during monitor.")
    assert retried.technical_failure is not None
    assert retried.technical_failure["stage"] == "pr_open"
    assert retried.meta["status"] == "in_progress"
    assert retried.meta["implementation_status"] == "blocked"
    assert store._is_terminal(retried) is False
    assert list(store.monitor_jobs()) == []

    monkeypatch.setattr("arondir.coordination.time", lambda: 30_000)
    monitored = list(store.monitor_jobs())
    assert [job.key for job in monitored] == [retried.key]
    monitored[0].finish_work()
    assert monitored[0].meta["implementation_status"] == "pr_open"
    assert not monitored[0].meta.get("blocker")


def test_inbox_claim_persists_before_unlinking_and_recovers_leftover_file(tmp_path, monkeypatch):
    import json

    from arondir import autoresearch_store, coordination

    events = []
    queue = Queue(tmp_path)
    store = queue.store(specs_url="")
    store.emit = lambda name, **fields: events.append((name, fields))
    meta = {
        "allowed_repos": ["example/*"],
        "enabled": True,
        "default_max_iterations": 25,
        "max_iterations_limit": 100,
        "default_max_minutes": 60,
        "max_minutes_limit": 480,
        "default_open_pr": True,
    }
    inbox_dir = tmp_path / "controller" / "inbox"

    # Case 1: failure during save_local() must leave inbox/job-<id>.json intact on disk.
    first = autoresearch_store.enqueue_job(inbox_dir, {"repo": "example/project", "goal": "Durable claim"}, meta)
    first_id = first["job_id"]
    first_file = inbox_dir / f"job-{first_id}.json"
    orig_save_local = coordination.Job.save_local

    def fail_save(self, *, exclusive=False):
        raise OSError("simulated disk full")

    monkeypatch.setattr(coordination.Job, "save_local", fail_save)
    with pytest.raises(OSError, match="simulated disk full"):
        store.next_job()
    assert first_file.exists()

    monkeypatch.setattr(coordination.Job, "save_local", orig_save_local)
    claimed = store.next_job()
    assert claimed is not None
    assert claimed.meta["job_id"] == first_id
    assert not first_file.exists()

    # Case 2: crash after save_local() and before unlink leaves both assignment record and inbox file.
    # Re-create the leftover inbox file and confirm claim_inbox_job & next_job clean it up cleanly.
    first_file.write_text(json.dumps(first), encoding="utf-8")
    resumed = store.claim_inbox_job(first_id)
    assert resumed is not None and resumed.key == claimed.key
    assert not first_file.exists()

    # Even after the job becomes terminal, a leftover duplicate inbox file is cleaned up without identity_conflict.
    resumed.update(status="completed", implementation_status="completed")
    first_file.write_text(json.dumps(first), encoding="utf-8")
    events.clear()
    assert store.next_job() is None
    assert not first_file.exists()
    assert not any(name == "identity_conflict" for name, _ in events)

    # Case 3: a non-matching existing record still emits identity_conflict and leaves inbox file alone.
    second = autoresearch_store.enqueue_job(inbox_dir, {"repo": "example/project", "goal": "Conflict test"}, meta)
    second_id = second["job_id"]
    second_key = coordination._sha(f"inbox:{second_id}")
    store.records.mkdir(parents=True, exist_ok=True)
    (store.records / f"{second_key}.json").write_text(
        json.dumps({"manual": {"meta": {"target_repo": "example/project"}, "body": "other"}}),
        encoding="utf-8",
    )
    events.clear()
    assert store.next_job() is None
    assert any(name == "identity_conflict" for name, _ in events)
    assert (inbox_dir / f"job-{second_id}.json").exists()


def test_inbox_claim_exclusive_prevents_competing_claimer_overwrite(tmp_path):
    from arondir import autoresearch_store, coordination

    queue = Queue(tmp_path)
    shared_dir = str(tmp_path / "shared")
    winner_store = queue.store("winner", data_dir=shared_dir, specs_url="")
    loser_store = queue.store("loser", data_dir=shared_dir, specs_url="")
    meta = {
        "allowed_repos": ["example/*"],
        "enabled": True,
        "default_max_iterations": 25,
        "max_iterations_limit": 100,
        "default_max_minutes": 60,
        "max_minutes_limit": 480,
        "default_open_pr": True,
    }
    inbox_dir = tmp_path / "shared" / "inbox"
    enqueued = autoresearch_store.enqueue_job(inbox_dir, {"repo": "example/project", "goal": "Race claim"}, meta)
    job_id = enqueued["job_id"]
    key = coordination._sha(f"inbox:{job_id}")

    # Simulate winner claiming the inbox job after loser already passed _record(key) and read inbox/job-<id>.json.
    winner_result = {}

    def compete(candidate):
        winner_result["job"] = winner_store.claim_inbox_job(job_id)
        return True

    loser_job = loser_store.next_job(eligible=compete)
    assert winner_result["job"] is not None
    assert winner_result["job"].meta["claimed_by"] == "winner"
    assert loser_job is None
    persisted = winner_store._record(key)
    assert persisted["inbox"]["meta"]["claimed_by"] == "winner"
    assert not (inbox_dir / f"job-{job_id}.json").exists()


def test_dashboard_orders_and_cancels_only_unchanged_unclaimed_git_specs(tmp_path):
    import re
    from starlette.testclient import TestClient
    from arondir.web import create_app

    queue = Queue(tmp_path)
    queue.write("project/requirements/second.md", SPEC.replace("issues/12", "issues/13"))
    store = queue.store()
    inbox = store.inbox
    inbox.ensure_dirs()
    inbox.write_capabilities(store.config, ["implementation"])
    app = create_app(logs_dir=inbox.logs_dir, public_state_dir=inbox.public_state_dir, inbox_dir=inbox.inbox_dir,
                     allowed_hosts={"testserver"})
    assert store.next_job(eligible=lambda job: False) is None
    with TestClient(app, follow_redirects=False) as browser:
        def edit(index, action):
            page = browser.get("/queue").text
            assert "Git queue" in page and "Add a greeting" not in page and REL not in page
            forms = re.findall(r'<form method="post" action="/queue">(.*?)</form>', page, re.S)
            form = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', forms[index]))
            assert form["ref"].startswith("git:")
            response = browser.post("/queue", data=dict(form, action=action), headers={"Origin": "http://testserver"})
            assert response.status_code == 303, response.text

        page = browser.get("/queue").text
        assert "Issue #12" in page and "Issue #13" in page
        edit(1, "up")
        edit(0, "pause")
        assert store.next_job(eligible=lambda job: bool(job.meta["source_issue_url"].endswith("/13"))) is None
        edit(0, "resume")
        job = store.next_job()
        assert job.meta["source_issue_url"].endswith("/13")
        assert "Issue #13" not in browser.get("/queue").text
        edit(0, "cancel")
        queue.write(REL, SPEC.replace("Add a greeting.", "Changed requirements."))
        assert store.next_job(eligible=lambda job: False) is None
        assert "ready_for_implementation" in queue.spec()
        assert "Cancellation requested" not in browser.get("/queue").text
        edit(0, "cancel")
        assert queue.store().next_job(eligible=lambda job: False) is None
        assert "status: cancelled" in queue.spec() and "Changed requirements." in queue.spec()
        assert "claimed_by" not in queue.spec()
        assert "Issue #12" not in browser.get("/queue").text


def test_deferred_git_request_runs_when_conflicting_worker_finishes(tmp_path, monkeypatch):
    from arondir import cli
    from arondir.config import parse
    from arondir.workflow import Workflow

    queue = Queue(tmp_path)
    review = SPEC.replace("source_issue_url: https://github.com/example/project/issues/12",
                          "work_type: pr_review\nsource_pr_url: https://github.com/example/project/pull/42")
    queue.write(REL, review)
    queue.write("project/requirements/second.md", review.replace("custom:", "review_request_id: another\ncustom:"))
    config = parse(
        f'data_dir = "{tmp_path}"\nspecs_url = "{queue.remote}"\nworkers = 2\n'
        'owner = "controller"\nallowed_repos = ["example/*"]\n'
        'endpoints = { default = { url = "http://localhost:8000/v1" } }\n'
        'models = { default = { endpoint = "default", model = "test" } }\n'
        'routing = { default = "default" }',
        tmp_path / "config.toml",
    )
    started = []

    def finish(self, job):
        started.append(job.path)
        job.update(status="completed", implementation_status="completed")

    monkeypatch.setattr(Workflow, "eligible", lambda self, job: True)
    monkeypatch.setattr(Workflow, "run", finish)
    assert cli._run_pass("run", config, tmp_path, inbox=cli.InboxWorker(tmp_path)) == 0
    assert started == [REL, "project/requirements/second.md"]


def test_serve_picks_up_git_and_inbox_work_together_at_startup(tmp_path, monkeypatch):
    import threading

    from arondir import cli
    from arondir.config import parse
    from arondir.inbox import InboxClient
    from arondir.workflow import Workflow

    queue = Queue(tmp_path)
    root = tmp_path / "state"
    inbox = cli.InboxWorker(root)
    inbox.ensure_dirs()
    config = parse(
        f'data_dir = "{root}"\nspecs_url = "{queue.remote}"\nworkers = 2\n'
        'owner = "controller"\nallowed_repos = ["example/*"]\n'
        'endpoints = { default = { url = "http://localhost:8000/v1" } }\n'
        'models = { default = { endpoint = "default", model = "test" } }\n'
        'routing = { default = "default" }\n[mcp]\nenabled = true',
        tmp_path / "config.toml",
    )
    client = InboxClient(inbox.inbox_dir, inbox.public_state_dir, inbox.logs_dir)
    client.enqueue_command("submit", job_id="job-inbox", session_id="dashboard", granted_scopes=["jobs:submit"],
                           session_repos=None, payload={"target_repo": "example/project", "spec": "Second job"})
    ready = threading.Barrier(2, timeout=3)
    stop = threading.Event()
    started = []

    def finish(self, job):
        try:
            ready.wait()
            started.append(job.mcp_id or job.path)
            job.update(status="completed", implementation_status="completed")
        finally:
            stop.set()

    monkeypatch.setattr(Workflow, "eligible", lambda self, job: True)
    monkeypatch.setattr(Workflow, "run", finish)
    assert cli.serve(config, root, stop_event=stop, inbox_interval=0.01) == 0
    assert sorted(started) == ["job-inbox", REL]


def test_second_git_cancellation_during_first_push_prevents_claim(tmp_path, monkeypatch):
    from arondir.job_queue import QueueOrder

    remote = Queue(tmp_path)
    second = "project/requirements/second.md"
    remote.write(second, SPEC.replace("issues/12", "issues/13"))
    store = remote.store()
    with store._git() as git_repo:
        refs = {job.path: job.queue_ref for job in store._queued(git_repo)}
    QueueOrder(git=True, cancelling={refs[REL]}).save(store.inbox_dir, [refs[second]])
    write = store._write

    def cancel_during_push(git_repo, path, spec, changes):
        if path == REL:
            order = QueueOrder.read(store.inbox_dir, git=True)
            order.cancelling.add(refs[second])
            order.save(store.inbox_dir, [])
        return write(git_repo, path, spec, changes)

    monkeypatch.setattr(store, "_write", cancel_during_push)
    assert store.next_job() is None
    for path in (REL, second):
        contents = git(remote.remote, "show", f"main:{path}")
        assert "status: cancelled" in contents and "claimed_by" not in contents
    assert not QueueOrder.read(store.inbox_dir, git=True).cancelling


def test_slow_eligibility_allows_another_worker_to_finish_git_update(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    remote = Queue(tmp_path)
    second = "project/requirements/second.md"
    remote.write(second, SPEC.replace("issues/12", "issues/13"))
    store = remote.store()
    active = store.next_job()
    assert active.path == REL
    completed = []

    with ThreadPoolExecutor(max_workers=1) as pool:
        def eligible(job):
            if job.path == REL:
                return False
            if not completed:
                # Model a network check that finishes after the first worker's push.
                saved = pool.submit(active.update, status="completed", implementation_status="completed")
                saved.result(timeout=3)
                completed.append(True)
            return True

        assert store.next_job(eligible=eligible).path == second
    assert "status: completed" in remote.spec()
    assert "claimed_by: controller" in git(remote.remote, "show", f"main:{second}")
