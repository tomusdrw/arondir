import json
from pathlib import Path

import pytest

from arondir.config import MCP_SCOPES, MERGE_METHODS
from arondir.inbox import (
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS,
    MAX_COMMAND_BYTES,
    MAX_LOG_FILES_SCAN,
    MAX_LOG_READ_BYTES,
    MAX_TOTAL_ATTACHMENT_BYTES,
    SCHEMA_VERSION,
    InboxClient,
    InboxError,
    InboxWorker,
    dashboard_url,
    is_session_revoked,
    publish_dashboard_url,
    validate_attachments,
)


def _setup_dirs(tmp_path: Path) -> tuple[InboxWorker, InboxClient]:
    worker = InboxWorker(tmp_path)
    worker.ensure_dirs()
    client = InboxClient(
        tmp_path / "inbox",
        tmp_path / "public-state",
        tmp_path / "logs",
    )
    return worker, client


def test_dashboard_address_override_and_removal(tmp_path, monkeypatch):
    worker, client = _setup_dirs(tmp_path)
    monkeypatch.setenv("ARONDIR_MCP_PUBLIC_URL", "https://worker.example.org/")
    publish_dashboard_url(client.inbox_dir, "http://[::1]:8765/")
    assert dashboard_url(worker.inbox_dir) == "https://worker.example.org"
    monkeypatch.delenv("ARONDIR_MCP_PUBLIC_URL")
    assert dashboard_url(worker.inbox_dir) == "http://[::1]:8765"
    publish_dashboard_url(client.inbox_dir, None)
    assert not dashboard_url(worker.inbox_dir)
    assert not worker.pending_files()

    path = worker.inbox_dir / "dashboard-url.json"
    path.write_text(json.dumps("https://example.org/?secret=1"))
    assert not dashboard_url(worker.inbox_dir)
    publish_dashboard_url(client.inbox_dir, "https://user:password@example.org")
    assert not path.exists()


def test_validate_attachments_rejects_traversal_absolute_duplicate_and_oversize(tmp_path: Path):
    worker, client = _setup_dirs(tmp_path)

    for bad_path in ("../a.txt", "a/../b.txt", "/etc/passwd", "a\\b.txt", "dir/", ".", "", "a\x00b.txt"):
        with pytest.raises(InboxError):
            validate_attachments([{"path": bad_path, "content": "hello"}])

    with pytest.raises(InboxError):
        validate_attachments([
            {"path": "a/./b.txt", "content": "one"},
            {"path": "a/b.txt", "content": "two"},
        ])

    too_many = [{"path": f"file-{i}.txt", "content": "x"} for i in range(MAX_ATTACHMENTS + 1)]
    with pytest.raises(InboxError):
        validate_attachments(too_many)

    with pytest.raises(InboxError):
        validate_attachments([{"path": "big.txt", "content": "a" * (MAX_ATTACHMENT_BYTES + 1)}])

    # 5 files * 102,400 bytes + 1 file * 12,289 bytes = 524,289 bytes (512 KiB + 1)
    chunk_size = 102400
    oversize_total = [
        {"path": f"part-{i}.txt", "content": "b" * chunk_size} for i in range(5)
    ] + [
        {"path": "part-5.txt", "content": "c" * (MAX_TOTAL_ATTACHMENT_BYTES - 5 * chunk_size + 1)}
    ]
    with pytest.raises(InboxError):
        validate_attachments(oversize_total)

    # Enqueue failure must write zero files into inbox/attachments or inbox/pending
    with pytest.raises(InboxError):
        client.enqueue_command(
            "submit",
            job_id="mcp-111111111111111111111111",
            session_id="sess-1",
            granted_scopes=["jobs:submit"],
            session_repos=None,
            payload={"job_type": "implementation", "target_repo": "example/app", "spec": "do x"},
            attachments=[{"path": "../escape.txt", "content": "bad"}],
        )

    assert list((tmp_path / "inbox" / "attachments").rglob("*")) == []
    assert worker.pending_files() == []


def test_enqueue_idempotency_deduplicates_pending_and_ingested(tmp_path: Path):
    worker, client = _setup_dirs(tmp_path)

    first = client.enqueue_command(
        "submit",
        job_id="mcp-aaaa1111bbbb2222cccc3333",
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=None,
        payload={"job_type": "implementation", "target_repo": "example/app", "spec": "spec 1"},
        idempotency_key="idem-key-1",
    )
    assert first["job_id"] == "mcp-aaaa1111bbbb2222cccc3333"
    assert first["status"] == "queued"
    assert first["deduplicated"] is False
    assert len(worker.pending_files()) == 1

    # Second submit while still in inbox/pending/
    second = client.enqueue_command(
        "submit",
        job_id="mcp-dddd4444eeee5555ffff6666",
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=None,
        payload={"job_type": "implementation", "target_repo": "example/app", "spec": "spec 1"},
        idempotency_key="idem-key-1",
    )
    assert second["job_id"] == "mcp-aaaa1111bbbb2222cccc3333"
    assert second["command_id"] == first["command_id"]
    assert second["deduplicated"] is True
    assert len(worker.pending_files()) == 1

    # Simulate worker ingestion + projection written to public-state/jobs/
    assert worker.drain_pending(lambda _cmd: (True, None)) == 1
    worker.write_job_projection({
        "schema_version": SCHEMA_VERSION,
        "job_id": "mcp-aaaa1111bbbb2222cccc3333",
        "job_type": "implementation",
        "status": "in_progress",
        "stage": "planning",
        "target_repo": "example/app",
        "idempotency_key": "idem-key-1",
        "command_id": first["command_id"],
        "created_at": "2026-12-11T10:00:00Z",
        "updated_at": "2026-12-11T10:01:00Z",
    })

    # Third submit after projection exists
    third = client.enqueue_command(
        "submit",
        job_id="mcp-999999998888888877777777",
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=None,
        payload={"job_type": "implementation", "target_repo": "example/app", "spec": "spec 1"},
        idempotency_key="idem-key-1",
    )
    assert third["job_id"] == "mcp-aaaa1111bbbb2222cccc3333"
    assert third["status"] == "in_progress"
    assert third["deduplicated"] is True
    assert len(worker.pending_files()) == 0


def test_drain_pending_quarantines_corrupt_json_and_continues(tmp_path: Path):
    worker, client = _setup_dirs(tmp_path)

    bad_path = tmp_path / "inbox" / "pending" / "0001-bad.json"
    bad_path.write_text("{not valid json", encoding="utf-8")

    good_cmd = {
        "schema_version": SCHEMA_VERSION,
        "command_id": "cmd-good0001good0001good0001",
        "command_type": "submit",
        "created_at": "2026-12-11T10:00:00Z",
        "job_id": "mcp-1234567890abcdef12345678",
        "session_id": "sess-1",
        "granted_scopes": ["jobs:submit"],
        "session_repos": None,
        "idempotency_key": None,
        "payload": {"job_type": "implementation", "target_repo": "example/app", "spec": "build it"},
        "attachments_manifest": [],
    }
    good_path = tmp_path / "inbox" / "pending" / "0002-good.json"
    good_path.write_text(json.dumps(good_cmd), encoding="utf-8")

    seen = []

    def handler(cmd: dict) -> tuple[bool, str | None]:
        seen.append(cmd["command_id"])
        return True, None

    processed = worker.drain_pending(handler)
    assert processed == 1
    assert seen == ["cmd-good0001good0001good0001"]
    assert not bad_path.exists()
    assert not good_path.exists()
    assert (tmp_path / "inbox" / "rejected" / "0001-bad.json").exists()
    assert (tmp_path / "inbox" / "processed" / "0002-good.json").exists()
    assert (tmp_path / "public-state" / "submissions" / "0001-bad.json").exists()

    # Handler rejection moves command to rejected and records submission rejection visible via get_job
    client.enqueue_command(
        "submit",
        job_id="mcp-badrepo1234567890abcdef",
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=None,
        payload={"job_type": "implementation", "target_repo": "forbidden/repo", "spec": "nope"},
    )
    assert worker.drain_pending(lambda _c: (False, "repo not allowed")) == 0
    rejected_job = client.get_job("mcp-badrepo1234567890abcdef")
    assert rejected_job is not None
    assert rejected_job["status"] == "rejected"
    assert rejected_job["blocker"] == "repo not allowed"


def test_has_pending_control_detects_cancel_and_disarm(tmp_path: Path):
    worker, client = _setup_dirs(tmp_path)
    job_id = "mcp-ctrl11112222333344445555"

    assert worker.has_pending_control(job_id) == {"cancel": False, "disable_auto_merge": False}

    client.enqueue_command(
        "steer",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:steer"],
        session_repos=None,
        payload={"auto_merge": False},
    )
    assert worker.has_pending_control(job_id) == {"cancel": False, "disable_auto_merge": True}

    client.enqueue_command(
        "cancel",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:steer"],
        session_repos=None,
        payload={},
    )
    assert worker.has_pending_control(job_id) == {"cancel": True, "disable_auto_merge": True}
    # Pending files must NOT be consumed by has_pending_control
    assert len(worker.pending_files()) == 2


def test_get_job_logs_filters_strictly_to_mcp_job(tmp_path: Path):
    worker, client = _setup_dirs(tmp_path)
    mcp_job_id = "mcp-logs11112222333344445555"
    other_mcp_id = "mcp-other1112222333344445555"
    non_mcp_id = "example/app#42"
    non_mcp_valid_shape_id = "manual-job-123456"

    worker.write_job_projection({
        "schema_version": SCHEMA_VERSION,
        "job_id": mcp_job_id,
        "job_type": "implementation",
        "status": "in_progress",
        "target_repo": "example/app",
        "created_at": "2026-12-11T10:00:00Z",
        "updated_at": "2026-12-11T10:00:00Z",
    })

    run_id = "a" * 32
    log_path = tmp_path / "logs" / f"run-{run_id}.jsonl"
    entries = [
        {"time": "2026-12-11T10:00:01Z", "run_id": run_id, "job": non_mcp_id, "event": "workflow", "stage": "plan"},
        {"time": "2026-12-11T10:00:02Z", "run_id": run_id, "job": non_mcp_valid_shape_id, "event": "workflow", "stage": "plan"},
        {"time": "2026-12-11T10:00:03Z", "run_id": run_id, "job": mcp_job_id, "event": "workflow", "stage": "implement"},
        {"time": "2026-12-11T10:00:04Z", "run_id": run_id, "job": other_mcp_id, "event": "workflow", "stage": "review"},
        {"time": "2026-12-11T10:00:05Z", "run_id": run_id, "job": mcp_job_id, "event": "workflow", "stage": "verify"},
    ]
    log_path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

    logs = client.get_job_logs(mcp_job_id)
    assert [e["stage"] for e in logs] == ["implement", "verify"]
    assert all(e["job"] == mcp_job_id for e in logs)
    assert client.get_job_logs(mcp_job_id, tail=1) == [entries[-1]]
    assert client.get_job_logs(mcp_job_id, run_id=run_id) == [entries[2], entries[4]]
    assert client.get_job_logs(mcp_job_id, run_id="../bad") == []

    # Non-MCP jobs (both Git-style ID and unprojected valid-shape ID) must return []
    assert client.get_job_logs(non_mcp_id) == []
    assert client.get_job_logs(non_mcp_valid_shape_id) == []


def test_is_session_revoked(tmp_path: Path):
    mcp_auth_dir = tmp_path / "mcp-auth"
    mcp_auth_dir.mkdir(mode=0o700)

    # Missing revoked.json -> False
    assert is_session_revoked(mcp_auth_dir, "sess-1") is False

    (mcp_auth_dir / "revoked.json").write_text(
        json.dumps({"revoked_sessions": ["sess-revoked", "sess-old"]}),
        encoding="utf-8",
    )
    assert is_session_revoked(mcp_auth_dir, "sess-1") is False
    assert is_session_revoked(mcp_auth_dir, "sess-revoked") is True


def test_capabilities_worker_busy_list_get_and_claim_attachments(tmp_path: Path):
    worker, client = _setup_dirs(tmp_path)

    for sub in (
        tmp_path / "inbox" / "pending",
        tmp_path / "inbox" / "processed",
        tmp_path / "inbox" / "rejected",
        tmp_path / "inbox" / "attachments",
        tmp_path / "public-state" / "jobs",
        tmp_path / "public-state" / "submissions",
        tmp_path / "mcp-auth",
        tmp_path / "logs",
    ):
        assert sub.is_dir()
        assert (sub.stat().st_mode & 0o777) == 0o700

    config = {
        "allowed_repos": ["example/*", "other/repo"],
        "mcp": {
            "allow_auto_merge": True,
            "auto_merge_require_checks": True,
            "allow_pr_maintenance": True,
            "merge_check_settle_seconds": 60,
            "allowed_merge_methods": list(MERGE_METHODS),
            "default_merge_method": "squash",
            "max_scopes": list(MCP_SCOPES),
        },
    }
    worker.write_capabilities(config, ["implementation", "pr_maintenance", "pr_review"], worker_busy=False)
    caps = client.capabilities()
    assert caps["worker_busy"] is False
    assert caps["allow_auto_merge"] is True
    assert caps["allowed_repos"] == ["example/*", "other/repo"]
    assert caps["supported_job_types"] == ["implementation", "pr_maintenance", "pr_review"]

    worker.set_worker_busy(True)
    assert client.capabilities()["worker_busy"] is True

    # Enqueue with attachments -> immediate visibility in list_jobs / get_job -> claim_attachments
    job_id = "mcp-att11112222333344445555"
    client.enqueue_command(
        "submit",
        job_id=job_id,
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=["example/*"],
        payload={
            "job_type": "implementation",
            "target_repo": "example/frontend",
            "title": "Build widget",
            "spec": "Build it",
        },
        attachments=[
            {"path": "ui/./App.tsx", "content": "export const App = () => null;", "description": "prototype"},
            {"path": "README.md", "content": "# Notes"},
        ],
    )

    jobs = client.list_jobs(allowed_repos=["example/*"])
    assert len(jobs) == 1
    assert jobs[0]["job_id"] == job_id
    assert jobs[0]["status"] == "queued"
    assert client.list_jobs(allowed_repos=["other/repo"]) == []
    assert client.get_job("../etc/passwd") is None

    fetched = client.get_job(job_id, include_events=True, include_artifacts=False)
    assert fetched is not None
    assert "events" in fetched
    assert "artifacts" not in fetched

    dest = tmp_path / "private-attachments" / job_id
    claimed = worker.claim_attachments(job_id, dest)
    assert [c["path"] for c in claimed] == ["README.md", "ui/App.tsx"]
    assert (dest / "ui" / "App.tsx").read_text(encoding="utf-8") == "export const App = () => null;"
    assert (dest / "README.md").read_text(encoding="utf-8") == "# Notes"
    assert not (tmp_path / "inbox" / "attachments" / job_id).exists()


def test_is_session_revoked_fails_closed_on_non_list_revoked_sessions(tmp_path: Path):
    auth_dir = tmp_path / "mcp-auth"
    auth_dir.mkdir(mode=0o700, parents=True)
    for bad_value in ("sess-other", 123, {"sess-other": True}, None):
        (auth_dir / "revoked.json").write_text(
            json.dumps({"revoked_sessions": bad_value}),
            encoding="utf-8",
        )
        assert is_session_revoked(auth_dir, "sess-active") is True


def test_idempotency_key_scoped_to_command_type_and_session_repos(tmp_path: Path):
    worker, client = _setup_dirs(tmp_path)

    # 1. Submit projected in jobs_dir must NOT swallow steer/cancel using the same idempotency_key
    job_a = "mcp-idem1111222233334444"
    worker.write_job_projection({
        "job_id": job_a,
        "command_id": "cmd-submit-a",
        "job_type": "implementation",
        "status": "in_progress",
        "stage": "pr_open",
        "target_repo": "org/repo-a",
        "idempotency_key": "shared-key-1",
    })

    # Re-submitting in org/repo-a deduplicates cleanly
    dup_submit = client.enqueue_command(
        "submit",
        job_id="mcp-unused11223344556677",
        session_id="sess-a",
        granted_scopes=["jobs:submit"],
        session_repos=["org/repo-a"],
        payload={"job_type": "implementation", "target_repo": "org/repo-a", "spec": "x"},
        idempotency_key="shared-key-1",
    )
    assert dup_submit["deduplicated"] is True
    assert dup_submit["job_id"] == job_a

    # Control commands (steer / cancel) with the same idempotency_key must NOT be swallowed by jobs_dir
    steer_res = client.enqueue_command(
        "steer",
        job_id=job_a,
        session_id="sess-a",
        granted_scopes=["jobs:steer"],
        session_repos=["org/repo-a"],
        payload={"instruction": "Update README"},
        idempotency_key="shared-key-1",
    )
    assert steer_res["deduplicated"] is False
    cancel_res = client.enqueue_command(
        "cancel",
        job_id=job_a,
        session_id="sess-a",
        granted_scopes=["jobs:steer"],
        session_repos=["org/repo-a"],
        payload={"reason": "Stop"},
        idempotency_key="shared-key-1",
    )
    assert cancel_res["deduplicated"] is False

    # 2. Repo-restricted session B (org/repo-b) must not see or collide with org/repo-a in jobs_dir
    job_b = "mcp-idem5555666677778888"
    sub_b = client.enqueue_command(
        "submit",
        job_id=job_b,
        session_id="sess-b",
        granted_scopes=["jobs:submit"],
        session_repos=["org/repo-b"],
        payload={"job_type": "implementation", "target_repo": "org/repo-b", "spec": "y"},
        idempotency_key="shared-key-1",
    )
    assert sub_b["deduplicated"] is False
    assert sub_b["job_id"] == job_b

    # 3. Repo-restricted session C (org/repo-c) must not collide with org/repo-b in pending_dir
    job_c = "mcp-idem9999000011112222"
    sub_c = client.enqueue_command(
        "submit",
        job_id=job_c,
        session_id="sess-c",
        granted_scopes=["jobs:submit"],
        session_repos=["org/repo-c"],
        payload={"job_type": "implementation", "target_repo": "org/repo-c", "spec": "z"},
        idempotency_key="shared-key-1",
    )
    assert sub_c["deduplicated"] is False
    assert sub_c["job_id"] == job_c


def test_claim_attachments_pre_read_size_and_utf8_errors(tmp_path: Path):
    worker, _ = _setup_dirs(tmp_path)

    # Oversized staged file rejected via lstat before reading
    big_job = "mcp-bigfile112233445566"
    big_dir = worker.attachments_dir / big_job
    big_dir.mkdir(mode=0o700, parents=True)
    (big_dir / "huge.txt").write_bytes(b"a" * (MAX_ATTACHMENT_BYTES + 1))
    with pytest.raises(InboxError, match="exceeds"):
        worker.claim_attachments(big_job, tmp_path / "dest-big")

    # Invalid UTF-8 staged file wrapped as InboxError (not raw UnicodeDecodeError)
    bin_job = "mcp-binfile112233445566"
    bin_dir = worker.attachments_dir / bin_job
    bin_dir.mkdir(mode=0o700, parents=True)
    (bin_dir / "invalid.bin").write_bytes(b"\xff\xfe\x00\x80")
    with pytest.raises(InboxError, match="UTF-8"):
        worker.claim_attachments(bin_job, tmp_path / "dest-bin")


def test_write_capabilities_advertises_enabled_flag(tmp_path: Path):
    worker, client = _setup_dirs(tmp_path)
    worker.write_capabilities({"allowed_repos": ["example/*"], "mcp": {"enabled": False}}, ["implementation"])
    assert client.capabilities()["enabled"] is False
    worker.write_capabilities({"allowed_repos": ["example/*"], "mcp": {"enabled": True}}, ["implementation"])
    assert client.capabilities()["enabled"] is True


def test_drain_pending_quarantines_oversized_and_handler_exception_commands(tmp_path: Path):
    worker, client = _setup_dirs(tmp_path)

    # 1. Oversized pending command file (> MAX_COMMAND_BYTES) is quarantined before reading into memory.
    oversized = worker.pending_dir / "0001-oversized.json"
    oversized.write_bytes(b" " * (MAX_COMMAND_BYTES + 64))

    # 2. A valid command whose handler raises an unexpected RuntimeError is quarantined without blocking later commands.
    cmd_bad = client.enqueue_command(
        "submit",
        job_id="mcp-poison112233445566",
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=["example/*"],
        payload={"job_type": "implementation", "target_repo": "example/app", "spec": "trigger crash"},
    )
    cmd_good = client.enqueue_command(
        "submit",
        job_id="mcp-healthy11223344556",
        session_id="sess-1",
        granted_scopes=["jobs:submit"],
        session_repos=["example/*"],
        payload={"job_type": "implementation", "target_repo": "example/app", "spec": "should still drain"},
    )

    seen = []

    def handler(envelope):
        seen.append(envelope["job_id"])
        if envelope["job_id"] == "mcp-poison112233445566":
            raise RuntimeError("unexpected handler crash")
        return True, None

    processed = worker.drain_pending(handler)
    assert processed == 1
    assert seen == ["mcp-poison112233445566", "mcp-healthy11223344556"]
    assert list(worker.pending_dir.glob("*.json")) == []
    assert (worker.rejected_dir / "0001-oversized.json").is_file()
    rejected_cmd_ids = {
        json.loads(p.read_text(encoding="utf-8")).get("command_id")
        for p in worker.rejected_dir.glob("*.json")
        if p.name != "0001-oversized.json"
    }
    processed_cmd_ids = {
        json.loads(p.read_text(encoding="utf-8")).get("command_id")
        for p in worker.processed_dir.glob("*.json")
    }
    assert cmd_bad["command_id"] in rejected_cmd_ids
    assert cmd_good["command_id"] in processed_cmd_ids


def test_get_job_logs_bounded_newest_first_and_invalid_tail(tmp_path: Path):
    import os

    worker, client = _setup_dirs(tmp_path)
    job_id = "mcp-logbound1122334455"
    worker.write_job_projection({
        "job_id": job_id,
        "job_type": "implementation",
        "status": "in_progress",
        "target_repo": "example/app",
    })

    # Invalid / non-positive / boolean tail must return [] instead of whole history.
    log_old = tmp_path / "logs" / f"run-{'0' * 31}1.jsonl"
    log_new = tmp_path / "logs" / f"run-{'0' * 31}2.jsonl"
    log_old.write_text(
        json.dumps({"event": "workflow", "job_id": job_id, "stage": "old-1"}) + "\n"
        + json.dumps({"event": "workflow", "job_id": job_id, "stage": "old-2"}) + "\n",
        encoding="utf-8",
    )
    # Prepend > MAX_LOG_READ_BYTES of unrelated noise before the recent matching entries in log_new.
    noise_line = json.dumps({"event": "unrelated", "pad": "x" * 1000}) + "\n"
    noise_count = (MAX_LOG_READ_BYTES // len(noise_line)) + 10
    recent_lines = [
        json.dumps({"event": "workflow", "job_id": job_id, "stage": "new-1"}) + "\n",
        json.dumps({"event": "workflow", "job_id": job_id, "stage": "new-2"}) + "\n",
    ]
    log_new.write_text((noise_line * noise_count) + "".join(recent_lines), encoding="utf-8")
    os.utime(log_old, (1_700_000_000, 1_700_000_000))
    os.utime(log_new, (1_700_000_100, 1_700_000_100))

    assert client.get_job_logs(job_id, tail=0) == []
    assert client.get_job_logs(job_id, tail=-5) == []
    assert client.get_job_logs(job_id, tail=True) == []
    assert client.get_job_logs(job_id, tail=float("nan")) == []
    assert client.get_job_logs(job_id, tail=float("inf")) == []
    assert client.get_job_logs(job_id, tail=float("-inf")) == []
    assert client.get_job_logs(job_id, tail=1.5) == []

    # Very large integers (exceeding float range) must clamp to 500 instead of raising OverflowError.
    huge_tail = client.get_job_logs(job_id, tail=10**400)
    assert [entry["stage"] for entry in huge_tail] == ["old-1", "old-2", "new-1", "new-2"]

    # Tail=3 walks newest-first across log_new then log_old, returning chronological order.
    tail_3 = client.get_job_logs(job_id, tail=3)
    assert [entry["stage"] for entry in tail_3] == ["old-2", "new-1", "new-2"]

    # Exact line-boundary alignment at end - MAX_LOG_READ_BYTES must preserve the edge record.
    edge_job = "mcp-edgealign112233445"
    worker.write_job_projection({
        "job_id": edge_job,
        "job_type": "implementation",
        "status": "in_progress",
        "target_repo": "example/app",
    })
    edge_run_id = "f" * 32
    edge_log = tmp_path / "logs" / f"run-{edge_run_id}.jsonl"
    edge_record = (json.dumps({"event": "workflow", "job_id": edge_job, "stage": "exact-edge"}) + "\n").encode("utf-8")
    tail_record = (json.dumps({"event": "workflow", "job_id": edge_job, "stage": "after-edge"}) + "\n").encode("utf-8")
    spacer_needed = MAX_LOG_READ_BYTES - len(edge_record) - len(tail_record)
    assert spacer_needed > 0
    # Prefix ends with '\n' so `end - MAX_LOG_READ_BYTES` lands on the exact first byte of edge_record.
    prefix = b"x" * 1023 + b"\n"
    middle = (b"y" * (spacer_needed - 1)) + b"\n"
    edge_log.write_bytes(prefix + edge_record + middle + tail_record)
    edge_entries = client.get_job_logs(edge_job, run_id=edge_run_id, tail=10)
    assert [e["stage"] for e in edge_entries] == ["exact-edge", "after-edge"]

    # Bounded file scan stops after MAX_LOG_FILES_SCAN newest files when run_ids are unknown...
    for idx in range(MAX_LOG_FILES_SCAN + 5):
        pad_log = tmp_path / "logs" / f"run-{idx + 100:032x}.jsonl"
        pad_log.write_text(json.dumps({"event": "other"}) + "\n", encoding="utf-8")
        ts = 1_700_001_000 + idx
        os.utime(pad_log, (ts, ts))
    assert client.get_job_logs(job_id, tail=10) == []

    # ...but when run_ids are recorded on the job projection, those run files remain discoverable.
    worker.write_job_projection({
        "job_id": job_id,
        "job_type": "implementation",
        "status": "completed",
        "target_repo": "example/app",
        "run_ids": ["0" * 31 + "1", "0" * 31 + "2"],
    })
    recovered = client.get_job_logs(job_id, tail=3)
    assert [entry["stage"] for entry in recovered] == ["old-2", "new-1", "new-2"]

