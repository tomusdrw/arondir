import json
from pathlib import Path

import pytest

from arondir.config import MCP_SCOPES, MERGE_METHODS
from arondir.coordination import PR_MAINTENANCE, REVIEW, WORK_TYPES, Store
from arondir.inbox import InboxClient, InboxWorker


def _make_store(tmp_path: Path, **overrides) -> tuple[Store, InboxClient, list]:
    events: list[tuple[str, dict]] = []
    mcp_cfg = {
        "enabled": True,
        "allow_auto_merge": False,
        "auto_merge_require_checks": True,
        "allow_pr_maintenance": True,
        "merge_check_settle_seconds": 60,
        "monitor_interval_seconds": 60,
        "allowed_merge_methods": list(MERGE_METHODS),
        "default_merge_method": "squash",
        "max_scopes": list(MCP_SCOPES),
    }
    if "mcp" in overrides:
        mcp_cfg.update(overrides.pop("mcp"))
    data_dir = tmp_path / "state"
    config = {
        "data_dir": str(data_dir),
        "owner": "controller",
        "specs_url": "",
        "specs_branch": "main",
        "allowed_repos": ["example/*"],
        "mcp": mcp_cfg,
        **overrides,
    }
    store = Store(config, lambda event, **fields: events.append((event, fields)))
    InboxWorker(data_dir).ensure_dirs()
    client = InboxClient(data_dir / "inbox", data_dir / "public-state", data_dir / "logs")
    return store, client, events


def test_ingest_submit_implementation_and_next_job_inbox_only(tmp_path: Path, monkeypatch):
    assert PR_MAINTENANCE in WORK_TYPES
    store, client, _ = _make_store(tmp_path, specs_url="https://example.invalid/specs.git")
    monkeypatch.setattr(store, "_git", lambda: pytest.fail("inbox_only must not touch specs_url"))

    job_id = "mcp-impl11112222333344445555"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit", "jobs:read"],
        session_repos=["example/*"],
        payload={
            "job_type": "implementation",
            "target_repo": "example/app",
            "title": "Add health endpoint",
            "spec": "# Spec\n\nAdd GET /healthz returning 200 OK.",
        },
        idempotency_key="idem-impl-1",
        attachments=[
            {"path": "notes/design.md", "content": "# Design\nKeep it minimal.", "description": "Design notes"},
        ],
    )

    job = store.next_job(inbox_only=True)
    assert job is not None
    assert job.is_mcp is True
    assert job.is_manual is False
    assert job.mcp_id == job_id
    assert job.meta["target_repo"] == "example/app"
    assert job.meta["work_type"] == "implementation"
    assert job.meta["status"] == "in_progress"
    assert job.meta["implementation_status"] == "planning"
    assert "GET /healthz" in job.body

    # Attachments moved to worker-private dir and removed from shared inbox
    private_att = tmp_path / "state" / "attachments" / job.key / "notes" / "design.md"
    assert private_att.read_text(encoding="utf-8") == "# Design\nKeep it minimal."
    assert not (tmp_path / "state" / "inbox" / "attachments" / job_id).exists()

    # Public projection written with sanitized state
    proj_path = tmp_path / "state" / "public-state" / "jobs" / f"{job_id}.json"
    assert proj_path.is_file()
    proj = json.loads(proj_path.read_text(encoding="utf-8"))
    assert proj["job_id"] == job_id
    assert proj["job_type"] == "implementation"
    assert proj["status"] == "in_progress"
    assert proj["stage"] == "planning"
    assert proj["target_repo"] == "example/app"
    assert proj["idempotency_key"] == "idem-impl-1"
    assert "attachments_dir" not in proj


def test_ingest_rejects_disallowed_repo_and_scope_escalation(tmp_path: Path):
    store, client, _ = _make_store(tmp_path, mcp={"allow_auto_merge": False})

    bad_repo_id = "mcp-badrepo1111222233334444"
    client.enqueue_command(
        "submit",
        job_id=bad_repo_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=None,
        payload={
            "job_type": "implementation",
            "target_repo": "outside/repo",
            "spec": "Should be rejected.",
        },
    )

    no_scope_id = "mcp-noscope1111222233334444"
    client.enqueue_command(
        "submit",
        job_id=no_scope_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=["example/*"],
        payload={
            "job_type": "implementation",
            "target_repo": "example/app",
            "spec": "Auto-merge without jobs:merge scope.",
            "auto_merge": True,
        },
    )

    policy_denied_id = "mcp-nopolicy111222233334444"
    client.enqueue_command(
        "submit",
        job_id=policy_denied_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit", "jobs:merge"],
        session_repos=["example/*"],
        payload={
            "job_type": "implementation",
            "target_repo": "example/app",
            "spec": "Auto-merge when policy forbids it.",
            "auto_merge": True,
        },
    )

    accepted = store.ingest_inbox()
    assert accepted == 0

    rejected_files = list((tmp_path / "state" / "inbox" / "rejected").glob("*.json"))
    assert len(rejected_files) == 3

    sub_bad_repo = client.get_job(bad_repo_id)
    assert sub_bad_repo is not None
    assert sub_bad_repo["status"] == "rejected"
    assert "allowed_repos" in sub_bad_repo["blocker"]

    sub_no_scope = client.get_job(no_scope_id)
    assert sub_no_scope is not None
    assert sub_no_scope["status"] == "rejected"
    assert "jobs:merge" in sub_no_scope["blocker"]

    sub_policy = client.get_job(policy_denied_id)
    assert sub_policy is not None
    assert sub_policy["status"] == "rejected"
    assert "auto_merge" in sub_policy["blocker"]


def test_ingest_identity_conflict_with_active_pr_or_issue(tmp_path: Path):
    store, client, _ = _make_store(tmp_path, mcp={"allow_pr_maintenance": True})

    pr_url = "https://github.com/example/app/pull/42"
    first_id = "mcp-prhand1111222233334444"
    second_id = "mcp-prhand5555666677778888"

    client.enqueue_command(
        "submit",
        job_id=first_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=["example/*"],
        payload={
            "job_type": PR_MAINTENANCE,
            "pr_url": pr_url,
            "context": "Watch CI and address review comments.",
            "initial_instruction": "Fix the flaky timeout test first.",
        },
    )
    client.enqueue_command(
        "submit",
        job_id=second_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=["example/*"],
        payload={
            "job_type": PR_MAINTENANCE,
            "pr_url": pr_url,
            "context": "Duplicate handoff.",
        },
    )

    accepted = store.ingest_inbox()
    assert accepted == 1

    # First job is accepted, has initial_instruction queued in steering, and is monitorable
    monitored = list(store.monitor_jobs(mcp_only=True))
    assert len(monitored) == 1
    assert monitored[0].mcp_id == first_id
    assert monitored[0].meta["work_type"] == PR_MAINTENANCE
    steering = monitored[0].record["mcp"]["steering"]
    assert len(steering) == 1
    assert steering[0]["instruction"] == "Fix the flaky timeout test first."
    assert steering[0]["applied"] is False

    # Second job rejected with identity conflict
    rejected = client.get_job(second_id)
    assert rejected is not None
    assert rejected["status"] == "rejected"
    assert "conflict" in rejected["blocker"].lower()


def test_ingest_clarify_steer_and_cancel_transitions(tmp_path: Path):
    store, client, _ = _make_store(tmp_path, mcp={"allow_auto_merge": True})

    job_id = "mcp-trans11112222333344445"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit", "jobs:steer", "jobs:merge"],
        session_repos=["example/*"],
        payload={
            "job_type": "implementation",
            "target_repo": "example/app",
            "spec": "Implement caching.",
        },
    )
    job = store.next_job(inbox_only=True)
    assert job is not None

    # Put job into needs_clarification / blocked with waiting fingerprint
    job.local["waiting"] = "fingerprint-1"
    job.save_local()
    job.update(status="needs_clarification", implementation_status="blocked", blocker="Redis or in-memory?")

    # Clarify
    client.enqueue_command(
        "clarify",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:steer"],
        session_repos=["example/*"],
        payload={"answer": "Use in-memory LRU cache."},
    )
    assert store.ingest_inbox() == 1
    refreshed = store.next_job(inbox_only=True)
    assert refreshed is not None
    assert refreshed.mcp_id == job_id
    assert refreshed.meta["status"] == "in_progress"
    assert refreshed.meta.get("blocker") is None
    assert "waiting" not in refreshed.local
    assert refreshed.record["mcp"]["clarifications"][-1]["answer"] == "Use in-memory LRU cache."

    # Open a PR so the job becomes monitorable
    refreshed.update(
        implementation_pr="https://github.com/example/app/pull/99",
        implementation_status="pr_open",
    )

    # Steer enabling auto_merge WITHOUT jobs:merge scope -> rejected
    client.enqueue_command(
        "steer",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:steer"],
        session_repos=["example/*"],
        payload={"instruction": "Add metrics", "auto_merge": True},
    )
    assert store.ingest_inbox() == 0

    # Steer WITH jobs:merge scope -> accepted
    client.enqueue_command(
        "steer",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:steer", "jobs:merge"],
        session_repos=["example/*"],
        payload={"instruction": "Add metrics", "auto_merge": True, "merge_method": "rebase"},
    )
    assert store.ingest_inbox() == 1
    monitored = list(store.monitor_jobs(mcp_only=True))
    assert len(monitored) == 1
    assert monitored[0].mcp_id == job_id
    assert monitored[0].record["mcp"]["auto_merge"] is True
    assert monitored[0].record["mcp"]["merge_method"] == "rebase"
    assert monitored[0].record["mcp"]["steering"][-1]["instruction"] == "Add metrics"
    assert monitored[0].record["mcp"]["steering"][-1]["applied"] is False

    # Cancel
    client.enqueue_command(
        "cancel",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:steer"],
        session_repos=["example/*"],
        payload={"reason": "No longer needed"},
    )
    assert store.ingest_inbox() == 1
    assert list(store.monitor_jobs(mcp_only=True)) == []
    proj = client.get_job(job_id)
    assert proj is not None
    assert proj["status"] == "cancelled"


def test_assert_current_aborts_on_midpass_pending_cancel(tmp_path: Path):
    store, client, _ = _make_store(tmp_path, mcp={"allow_auto_merge": True})

    job_id = "mcp-guard11112222333344445"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit", "jobs:merge"],
        session_repos=["example/*"],
        payload={
            "job_type": "implementation",
            "target_repo": "example/app",
            "spec": "Refactor auth.",
            "auto_merge": True,
        },
    )
    job = store.next_job(inbox_only=True)
    assert job is not None
    assert store.is_auto_merge_disarmed(job) is False
    job.assert_current()

    # Pending steer(auto_merge=False) without draining disarms auto_merge
    client.enqueue_command(
        "steer",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:steer"],
        session_repos=["example/*"],
        payload={"auto_merge": False},
    )
    assert store.is_auto_merge_disarmed(job) is True
    job.assert_current()

    # Pending cancel without draining aborts assert_current()
    client.enqueue_command(
        "cancel",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:steer"],
        session_repos=["example/*"],
        payload={},
    )
    with pytest.raises(RuntimeError, match="cancelled"):
        job.assert_current()


def test_non_mcp_jobs_are_never_projected_to_public_state(tmp_path: Path):
    store, _client, _ = _make_store(tmp_path)
    manual = tmp_path / "manual.md"
    manual.write_text(
        "---\ntarget_repo: example/app\nstatus: ready_for_implementation\n---\n# Manual\n\nDo work.\n",
        encoding="utf-8",
    )
    job = store.next_job(manual)
    assert job is not None
    assert job.is_mcp is False
    assert job.is_manual is True
    job.local["branch"] = "feature/manual"
    job.save_local()
    job.update(implementation_status="implementing")

    jobs_dir = tmp_path / "state" / "public-state" / "jobs"
    assert not jobs_dir.exists() or list(jobs_dir.glob("*.json")) == []


def test_mcp_pr_review_defaults_publish_review_false(tmp_path: Path):
    store, client, _ = _make_store(tmp_path)
    job_id = "mcp-rev1111122223333444455"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=["example/*"],
        payload={
            "job_type": REVIEW,
            "pr_url": "https://github.com/example/app/pull/7",
        },
    )
    job = store.next_job(inbox_only=True)
    assert job is not None
    assert job.meta["work_type"] == REVIEW
    assert job.meta["publish_review"] is False
    assert job.record["mcp"]["publish_review"] is False


def test_is_auto_merge_disarmed_rereads_disk_after_drain(tmp_path: Path):
    store, client, _ = _make_store(tmp_path, mcp={"allow_auto_merge": True})
    job_id = "mcp-disk11112222333344445"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit", "jobs:merge"],
        session_repos=["example/*"],
        payload={
            "job_type": "implementation",
            "target_repo": "example/app",
            "spec": "Ship feature.",
            "auto_merge": True,
        },
    )
    stale_job = store.next_job(inbox_only=True)
    assert stale_job is not None
    assert store.is_auto_merge_disarmed(stale_job) is False

    # Drain a steer(auto_merge=False) to disk while caller holds stale_job in memory.
    client.enqueue_command(
        "steer",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:steer"],
        session_repos=["example/*"],
        payload={"auto_merge": False},
    )
    store.ingest_inbox()
    assert store.is_auto_merge_disarmed(stale_job) is True


def test_rejected_submit_cleans_up_staged_attachments(tmp_path: Path):
    store, client, _ = _make_store(tmp_path)
    job_id = "mcp-rejatt11223344556677"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=["example/*"],
        payload={
            "job_type": "implementation",
            "target_repo": "other/disallowed",
            "spec": "Nope.",
        },
        attachments=[{"path": "proto.html", "content": "<div>hi</div>"}],
    )
    assert (tmp_path / "state" / "inbox" / "attachments" / job_id).is_dir()
    store.ingest_inbox()
    assert not (tmp_path / "state" / "inbox" / "attachments" / job_id).exists()


def test_private_mcp_review_request_changes_is_terminal_and_allows_resubmit(tmp_path: Path):
    store, client, _ = _make_store(tmp_path)
    pr_url = "https://github.com/example/app/pull/88"
    first_id = "mcp-revpriv112233445566"
    client.enqueue_command(
        "submit",
        job_id=first_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=["example/*"],
        payload={
            "job_type": "review",
            "pr_url": pr_url,
            "scope": "Check security.",
            "publish_review": False,
        },
    )
    job = store.next_job(inbox_only=True)
    assert job is not None
    job.update(
        status="completed",
        implementation_status="reviewed",
        review_outcome="changes_requested",
        reviewed_head_sha="a" * 40,
        blocker=None,
    )

    assert Store._is_followup(job) is False
    assert Store._is_terminal(job) is True
    assert Store._monitorable(job) is False
    assert list(store.monitor_jobs()) == []
    assert list(store.monitor_jobs(mcp_only=True)) == []

    # Subsequent submit_review on the same PR must succeed (no identity conflict)
    second_id = "mcp-revpriv223344556677"
    client.enqueue_command(
        "submit",
        job_id=second_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=["example/*"],
        payload={
            "job_type": "review",
            "pr_url": pr_url,
            "scope": "Re-check after fixes.",
            "publish_review": False,
        },
    )
    assert store.ingest_inbox() == 1
    next_job = store.next_job(inbox_only=True)
    assert next_job is not None
    assert next_job.mcp_id == second_id


def test_ingest_inbox_rejects_commands_when_mcp_disabled(tmp_path: Path):
    store, client, _ = _make_store(tmp_path, mcp={"enabled": False})
    job_id = "mcp-disabled1122334455"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=["example/*"],
        payload={
            "job_type": "implementation",
            "target_repo": "example/app",
            "spec": "Should be rejected.",
        },
        attachments=[{"path": "note.txt", "content": "hello"}],
    )
    assert store.ingest_inbox() == 0
    assert not (tmp_path / "state" / "inbox" / "attachments" / job_id).exists()
    rejected = client.get_job(job_id)
    assert rejected is not None
    assert rejected["status"] == "rejected"
    assert rejected["reason"] == "MCP is disabled by configuration"


def test_resubmit_same_identity_clears_stale_attachments(tmp_path: Path):
    store, client, _ = _make_store(tmp_path)
    pr_url = "https://github.com/example/app/pull/91"
    first_id = "mcp-attold112233445566"
    client.enqueue_command(
        "submit",
        job_id=first_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=["example/*"],
        payload={"job_type": "review", "pr_url": pr_url, "scope": "Round 1"},
        attachments=[{"path": "stale.txt", "content": "old-secret-note"}],
    )
    job1 = store.next_job(inbox_only=True)
    assert job1 is not None
    att_dir = store.attachments_dir / job1.key
    assert (att_dir / "stale.txt").is_file()

    # Mark job 1 terminal so the same identity key can be reused
    job1.update(status="completed", implementation_status="reviewed", review_outcome="approved")

    second_id = "mcp-attnew112233445566"
    client.enqueue_command(
        "submit",
        job_id=second_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=["example/*"],
        payload={"job_type": "review", "pr_url": pr_url, "scope": "Round 2"},
        attachments=[{"path": "fresh.txt", "content": "new-note"}],
    )
    job2 = store.next_job(inbox_only=True)
    assert job2 is not None
    assert job2.key == job1.key
    assert not (att_dir / "stale.txt").exists()
    assert (att_dir / "fresh.txt").read_text(encoding="utf-8") == "new-note"


def test_identity_submit_fails_closed_when_coordination_git_unavailable(tmp_path: Path, monkeypatch):
    from contextlib import contextmanager
    import arondir.inbox as inbox_mod

    now = [1_700_000_000.0]
    monkeypatch.setattr(inbox_mod.time, "time", lambda: now[0])

    store, client, _ = _make_store(tmp_path, specs_url="https://github.com/example/private-specs.git")
    job_id = "mcp-gitfail11223344556"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=["example/*"],
        payload={
            "job_type": "handoff_pr",
            "pr_url": "https://github.com/example/app/pull/42",
        },
        attachments=[{"path": "note.txt", "content": "kept for retry"}],
    )

    git_calls = [0]

    def fail_git():
        git_calls[0] += 1
        raise RuntimeError("coordination repo fetch timed out")

    store._git = fail_git
    # Transient coordination failure leaves command pending with exponential backoff + attachments intact.
    assert store.ingest_inbox() == 0
    assert git_calls[0] == 1
    assert len(store.inbox.pending_files()) == 1
    assert store.inbox.due_pending_files() == []
    assert list(store.inbox.rejected_dir.glob("*.json")) == []
    assert (tmp_path / "state" / "inbox" / "attachments" / job_id / "note.txt").is_file()
    pending_cmd = json.loads(store.inbox.pending_files()[0].read_text(encoding="utf-8"))
    assert pending_cmd["defer_attempts"] == 1
    assert pending_cmd["retry_after_ts"] == pytest.approx(now[0] + inbox_mod.DEFER_BASE_SECONDS)
    queued = client.get_job(job_id)
    assert queued is not None
    assert queued["status"] == "queued"
    assert store._find_mcp_job(job_id) is None

    # Immediate re-ingest while backed off must NOT re-attempt the failing git fetch.
    assert store.ingest_inbox() == 0
    assert git_calls[0] == 1

    # Advancing past first backoff retries once and doubles backoff (10s).
    now[0] += inbox_mod.DEFER_BASE_SECONDS + 0.1
    assert store.ingest_inbox() == 0
    assert git_calls[0] == 2
    pending_cmd_2 = json.loads(store.inbox.pending_files()[0].read_text(encoding="utf-8"))
    assert pending_cmd_2["defer_attempts"] == 2
    assert pending_cmd_2["retry_after_ts"] == pytest.approx(now[0] + 2 * inbox_mod.DEFER_BASE_SECONDS)

    # Once backoff elapses and coordination store recovers, deferred submit ingests cleanly with its attachment.
    now[0] += 2 * inbox_mod.DEFER_BASE_SECONDS + 0.1

    @contextmanager
    def ok_git():
        yield object()

    store._git = ok_git
    store._queued_for_identity = lambda git, key: []
    store._queued = lambda git: []
    assert store.ingest_inbox() == 1
    assert store.inbox.pending_files() == []
    job = store._find_mcp_job(job_id)
    assert job is not None
    assert (store.attachments_dir / job.key / "note.txt").read_text(encoding="utf-8") == "kept for retry"


def test_mcp_jobs_index_skips_unchanged_non_mcp_and_terminal_records(tmp_path: Path, monkeypatch):
    store, client, _ = _make_store(tmp_path)

    # Create 2 non-MCP assignment files directly on disk.
    non_mcp_keys = [f"{idx:064x}" for idx in (1, 2)]
    for key in non_mcp_keys:
        (store.records / f"{key}.json").write_text(
            json.dumps({"manual": {"meta": {"target_repo": "example/app"}, "body": "manual"}}),
            encoding="utf-8",
        )

    # Create 1 terminal MCP job and 1 active MCP job via inbox.
    term_id = "mcp-term1111222233334444"
    active_id = "mcp-actv1111222233334444"
    for jid, spec in ((term_id, "Done job"), (active_id, "Active job")):
        client.enqueue_command(
            "submit",
            job_id=jid,
            session_id="sess-idx",
            granted_scopes=["jobs:submit"],
            session_repos=["example/*"],
            payload={"job_type": "implementation", "target_repo": "example/app", "spec": spec},
        )
    assert store.ingest_inbox() == 2
    term_job = store._find_mcp_job(term_id)
    active_job = store._find_mcp_job(active_id)
    assert term_job is not None and active_job is not None
    term_job.update(status="completed", implementation_status="merged")

    # Warm index on a fresh Store (simulating a new worker pass reading .mcp-keys.json).
    store2, _, _ = _make_store(tmp_path)
    assert list(store2._mcp_jobs(active_only=True))  # warms & persists .mcp-keys.json

    # Fresh Store pass #3 must NOT open/parse unchanged non-MCP or terminal MCP records.
    store3, _, _ = _make_store(tmp_path)
    parsed_keys: list[str] = []
    orig_record = store3._record

    def counting_record(key):
        parsed_keys.append(key)
        return orig_record(key)

    monkeypatch.setattr(store3, "_record", counting_record)
    next_found = store3.next_job(inbox_only=True)
    assert next_found is not None and next_found.mcp_id == active_id
    assert parsed_keys == [active_job.key]
    for skipped_key in (*non_mcp_keys, term_job.key):
        assert skipped_key not in parsed_keys

    # Direct on-disk edit to a terminal record invalidates its stat entry and is discovered automatically.
    term_path = store3.records / f"{term_job.key}.json"
    edited = json.loads(term_path.read_text(encoding="utf-8"))
    edited["meta"]["status"] = "in_progress"
    edited["meta"]["implementation_status"] = "planning"
    term_path.write_text(json.dumps(edited, indent=2), encoding="utf-8")
    refreshed_active = {j.mcp_id for j in store3._mcp_jobs(active_only=True)}
    assert refreshed_active == {active_id, term_id}


def test_apply_inbox_submit_rejects_invalid_autoresearch_field_types(tmp_path: Path):
    store, client, _ = _make_store(tmp_path, allow_auto_merge=True)
    bad_payloads = [
        {"open_pr": "false", "auto_merge": True},
        {"open_pr": 0, "auto_merge": True},
        {"max_iterations": True},
        {"max_iterations": 2.5},
        {"max_iterations": 0},
        {"max_minutes": "10"},
        {"public_title": 123},
        {"measure_cmd": ["pytest"]},
    ]
    for idx, extra in enumerate(bad_payloads):
        jid = f"mcp-badar{idx:016d}"
        client.enqueue_command(
            "submit",
            job_id=jid,
            session_id="sess-ar-val",
            granted_scopes=["jobs:submit", "jobs:merge"],
            session_repos=["example/*"],
            payload={
                "job_type": "autoresearch",
                "target_repo": "example/app",
                "goal": "Reduce latency",
                **extra,
            },
        )
    assert store.ingest_inbox() == 0
    assert list(store._mcp_jobs()) == []
    assert len(list(store.inbox.rejected_dir.glob("*.json"))) == len(bad_payloads)


def test_pr_closed_parent_does_not_release_dependents(tmp_path: Path):
    store, client, _ = _make_store(tmp_path)
    plan_id = "plan-1111222233334444"
    parent_id = "mcp-parent111122223333"
    client.enqueue_command(
        "submit",
        job_id=parent_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit", "jobs:read"],
        session_repos=["example/*"],
        payload={
            "job_type": "implementation",
            "target_repo": "example/app",
            "title": "Add endpoint",
            "spec": "# Spec\n\nAdd the endpoint.",
        },
    )
    parent = store.next_job(inbox_only=True)
    assert parent is not None
    parent.record["mcp"]["plan"] = {"id": plan_id, "depends_on": [], "pr_from": None}
    parent.save_local()
    parent.update(
        status="completed",
        implementation_status="pr_closed",
        implementation_pr="https://github.com/example/app/pull/9",
        blocker=None,
    )
    cmd = {
        "job_id": "mcp-child111122223333",
        "session_id": "sess-1",
        "session_repos": ["example/*"],
        "plan": {"id": plan_id, "depends_on": [parent_id], "pr_from": None},
    }
    payload = {"job_type": "implementation", "target_repo": "example/app", "spec": "# Spec\n\nDependent work."}
    with pytest.raises(ValueError, match="did not succeed"):
        store._resolve_plan(cmd, payload)

