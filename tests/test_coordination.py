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
