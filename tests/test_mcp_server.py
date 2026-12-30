import asyncio
import json
from pathlib import Path

import pytest
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver.exceptions import ToolError

from arondir.config import MCP_SCOPES, MERGE_METHODS
from arondir.coordination import Store
from arondir.inbox import InboxClient, InboxWorker
from arondir.mcp_auth import ArondirOAuthProvider
from arondir.mcp_server import create_mcp_server, run_stdio


EXPECTED_TOOLS = {
    "arondir_capabilities",
    "start_conversation",
    "list_conversations",
    "get_conversation",
    "reply_to_conversation",
    "stop_conversation_turn",
    "submit_conversation",
    "submit_implementation",
    "submit_autoresearch",
    "handoff_pr",
    "submit_review",
    "submit_job",
    "list_jobs",
    "get_job",
    "get_job_logs",
    "answer_clarification",
    "steer_job",
    "cancel_job",
}


def _make_env(
    tmp_path: Path,
    *,
    allowed_repos: list[str] | None = None,
    supported_job_types: list[str] | None = None,
    allow_auto_merge: bool = True,
    allow_pr_maintenance: bool = True,
    max_scopes: list[str] | None = None,
    worker_busy: bool = False,
) -> tuple[Path, dict, InboxWorker, InboxClient, Store]:
    data_dir = tmp_path / "state"
    worker = InboxWorker(data_dir)
    worker.ensure_dirs()
    config = {
        "endpoints": {"default": {"url": "http://127.0.0.1:8080/v1"}},
        "models": {"default": {"endpoint": "default", "model": "local", "reasoning_effort": "high"}},
        "routing": {"default": "default"},
        "task_timeout": 900,
        "data_dir": str(data_dir),
        "owner": "controller",
        "specs_url": "",
        "specs_branch": "main",
        "allowed_repos": allowed_repos if allowed_repos is not None else ["example/*"],
        "mcp": {
            "enabled": True,
            "allow_auto_merge": allow_auto_merge,
            "auto_merge_require_checks": True,
            "allow_pr_maintenance": allow_pr_maintenance,
            "merge_check_settle_seconds": 60,
            "monitor_interval_seconds": 60,
            "allowed_merge_methods": list(MERGE_METHODS),
            "default_merge_method": "squash",
            "max_scopes": max_scopes if max_scopes is not None else list(MCP_SCOPES),
        },
    }
    job_types = (
        supported_job_types
        if supported_job_types is not None
        else ["implementation", "pr_review", "pr_maintenance", "autoresearch"]
    )
    worker.write_capabilities(config, job_types, worker_busy=worker_busy)
    inbox = InboxClient(data_dir / "inbox", data_dir / "public-state", data_dir / "logs")
    store = Store(config, lambda *_args, **_kwargs: None)
    return data_dir, config, worker, inbox, store


def _call_tool(mcp, name: str, arguments: dict | None = None) -> dict:
    result = asyncio.run(mcp.call_tool(name, arguments or {}))
    return result.structured_content


def test_all_tools_registered_and_capabilities_intersected(tmp_path: Path):
    _, _, _, inbox, _ = _make_env(
        tmp_path,
        allowed_repos=["example/*", "other/special"],
        supported_job_types=["implementation", "pr_review", "pr_maintenance", "autoresearch"],
        allow_auto_merge=False,
        max_scopes=["jobs:read", "jobs:submit", "jobs:steer"],
        worker_busy=True,
    )
    mcp = create_mcp_server(
        inbox=inbox,
        fixed_session={
            "session_id": "sess-cap-1",
            "scopes": ["jobs:read", "jobs:submit", "jobs:merge"],
            "repos": ["example/allowed"],
        },
    )

    tools = asyncio.run(mcp.list_tools())
    assert {t.name for t in tools} == EXPECTED_TOOLS

    caps = _call_tool(mcp, "arondir_capabilities")
    assert caps["scopes"] == ["jobs:read", "jobs:submit"]
    assert caps["allowed_repos"] == ["example/allowed"]
    assert caps["worker_busy"] is True
    assert caps["workers"] == 1
    assert caps["auto_merge_available"] is False
    assert caps["supported_job_types"] == ["implementation", "pr_review", "pr_maintenance", "autoresearch"]
    assert caps["conversation_limits"] == {
        "max_plan_tasks": 8, "max_plan_bytes": 65536, "max_submitted_tasks": 32,
        "max_spec_bytes": 32768, "max_message_bytes": 8192, "max_history_bytes": 65536,
        "max_messages": 100, "max_conversations_per_session": 200, "max_pending_turns": 256, "recent_limit": 30,
    }


def test_scope_enforcement_blocks_submit_steer_and_auto_merge_escalation(tmp_path: Path):
    data_dir, _, _, inbox, _ = _make_env(tmp_path, allow_auto_merge=True)

    # Read-only session cannot submit or steer/cancel
    read_only = create_mcp_server(
        inbox=inbox,
        fixed_session={"session_id": "sess-ro", "scopes": ["jobs:read"], "repos": None},
    )
    with pytest.raises(ToolError, match="jobs:submit"):
        _call_tool(
            read_only,
            "submit_implementation",
            {"target_repo": "example/app", "spec": "# Spec\nDo work."},
        )
    with pytest.raises(ToolError, match="jobs:submit"):
        _call_tool(
            read_only,
            "handoff_pr",
            {"pr_url": "https://github.com/example/app/pull/10"},
        )
    with pytest.raises(ToolError, match="jobs:steer"):
        _call_tool(
            read_only,
            "steer_job",
            {"job_id": "mcp-missing111122223333", "instruction": "Try harder"},
        )
    with pytest.raises(ToolError, match="jobs:steer"):
        _call_tool(
            read_only,
            "cancel_job",
            {"job_id": "mcp-missing111122223333"},
        )
    assert list((data_dir / "inbox" / "pending").glob("*.json")) == []

    # Session with submit + steer but NO jobs:merge cannot escalate auto_merge=True
    no_merge = create_mcp_server(
        inbox=inbox,
        fixed_session={
            "session_id": "sess-nomerge",
            "scopes": ["jobs:read", "jobs:submit", "jobs:steer"],
            "repos": None,
        },
    )
    with pytest.raises(ToolError, match="jobs:merge"):
        _call_tool(
            no_merge,
            "submit_implementation",
            {"target_repo": "example/app", "spec": "# Spec\nDo work.", "auto_merge": True},
        )
    with pytest.raises(ToolError, match="jobs:merge"):
        _call_tool(
            no_merge,
            "handoff_pr",
            {"pr_url": "https://github.com/example/app/pull/10", "auto_merge": True},
        )
    with pytest.raises(ToolError, match="jobs:merge"):
        _call_tool(
            no_merge,
            "submit_job",
            {
                "job_type": "autoresearch",
                "target_repo": "example/app",
                "payload": {"auto_merge": True},
            },
        )
    # Create an active job first (auto_merge=False), then try enabling auto_merge via steer_job
    created = _call_tool(
        no_merge,
        "submit_implementation",
        {"target_repo": "example/app", "spec": "# Spec\nSafe job."},
    )
    job_id = created["job_id"]
    pending_before = list((data_dir / "inbox" / "pending").glob("*.json"))
    assert len(pending_before) == 1

    with pytest.raises(ToolError, match="jobs:merge"):
        _call_tool(
            no_merge,
            "steer_job",
            {"job_id": job_id, "auto_merge": True},
        )
    assert list((data_dir / "inbox" / "pending").glob("*.json")) == pending_before


def test_session_repo_restriction_enforced_on_submit_and_list(tmp_path: Path):
    _, _, _, inbox, _ = _make_env(tmp_path, allowed_repos=["example/*"])

    unrestricted = create_mcp_server(
        inbox=inbox,
        fixed_session={"session_id": "sess-all", "scopes": list(MCP_SCOPES), "repos": None},
    )
    allowed_res = _call_tool(
        unrestricted,
        "submit_implementation",
        {"target_repo": "example/allowed", "spec": "# Allowed\nBuild it."},
    )
    other_res = _call_tool(
        unrestricted,
        "submit_implementation",
        {"target_repo": "example/other", "spec": "# Other\nBuild it."},
    )

    restricted = create_mcp_server(
        inbox=inbox,
        fixed_session={
            "session_id": "sess-restricted",
            "scopes": list(MCP_SCOPES),
            "repos": ["example/allowed"],
        },
    )
    with pytest.raises(ToolError, match="session"):
        _call_tool(
            restricted,
            "submit_implementation",
            {"target_repo": "example/other", "spec": "# Forbidden\nNope."},
        )

    listed = _call_tool(restricted, "list_jobs")
    listed_ids = [item["job_id"] for item in listed["jobs"]]
    assert listed_ids == [allowed_res["job_id"]]

    with pytest.raises(ToolError, match="session"):
        _call_tool(restricted, "get_job", {"job_id": other_res["job_id"]})
    with pytest.raises(ToolError, match="session"):
        _call_tool(restricted, "steer_job", {"job_id": other_res["job_id"], "instruction": "Nope"})
    with pytest.raises(ToolError, match="session"):
        _call_tool(restricted, "cancel_job", {"job_id": other_res["job_id"]})


def test_submit_handoff_review_generic_and_lifecycle_roundtrip(tmp_path: Path):
    data_dir, _, _, inbox, store = _make_env(tmp_path, allow_auto_merge=True)
    mcp = create_mcp_server(
        inbox=inbox,
        fixed_session={"session_id": "sess-full", "scopes": list(MCP_SCOPES), "repos": None},
    )

    # 1. submit_implementation with attachment + source_issue_url + idempotency
    impl = _call_tool(
        mcp,
        "submit_implementation",
        {
            "target_repo": "Example/App",
            "title": "Add healthz",
            "spec": "# Spec\nAdd GET /healthz.",
            "base_branch": "main",
            "source_issue_url": "https://github.com/Example/App/issues/7/",
            "attachments": [
                {"path": "proto/ui.html", "content": "<h1>Hi</h1>", "description": "Mockup"},
            ],
            "auto_merge": True,
            "merge_method": "rebase",
            "idempotency_key": "impl-key-1",
        },
    )
    assert impl["status"] == "queued"
    assert impl["deduplicated"] is False

    # Immediate queued visibility before worker ingestion
    queued_job = _call_tool(mcp, "get_job", {"job_id": impl["job_id"]})
    assert queued_job["status"] == "queued"
    assert queued_job["target_repo"] == "example/app"
    assert queued_job["source_issue_url"] == "https://github.com/example/app/issues/7"
    assert queued_job["auto_merge"] is True
    assert queued_job["merge_method"] == "rebase"
    assert len(queued_job["attachments_manifest"]) == 1

    # Idempotency deduplication
    impl_dup = _call_tool(
        mcp,
        "submit_implementation",
        {
            "target_repo": "example/app",
            "spec": "# Spec\nAdd GET /healthz.",
            "idempotency_key": "impl-key-1",
        },
    )
    assert impl_dup["job_id"] == impl["job_id"]
    assert impl_dup["deduplicated"] is True

    # 2. handoff_pr with passive context + active initial_instruction
    handoff = _call_tool(
        mcp,
        "handoff_pr",
        {
            "pr_url": "https://github.com/example/app/pull/42/",
            "context": "Keep API backward compatible.",
            "initial_instruction": "Fix the flaky test first.",
            "auto_merge": False,
        },
    )
    assert handoff["status"] == "queued"

    # 3. submit_review
    review = _call_tool(
        mcp,
        "submit_review",
        {
            "pr_url": "https://github.com/example/app/pull/43",
            "scope": "Check SQL injection and auth boundaries.",
            "publish_review": False,
        },
    )
    assert review["status"] == "queued"

    # 4. submit_job (autoresearch)
    generic = _call_tool(
        mcp,
        "submit_job",
        {
            "job_type": "autoresearch",
            "target_repo": "example/app",
            "payload": {"goal": "Reduce latency", "metric_name": "latency_ms", "max_minutes": 10},
        },
    )
    assert generic["status"] == "queued"
    generic_queued = _call_tool(mcp, "get_job", {"job_id": generic["job_id"]})
    assert generic_queued["status"] == "queued"
    assert generic_queued["job_type"] == "autoresearch"
    assert generic_queued["target_repo"] == "example/app"

    # Worker ingests all 4 jobs (implementation, handoff, review, and autoresearch)
    assert store.ingest_inbox() == 4
    ar_job = store._find_mcp_job(generic["job_id"])
    assert ar_job is not None
    assert ar_job.meta["work_type"] == "autoresearch"
    assert ar_job.meta["implementation_status"] == "researching"
    assert len(ar_job.meta["job_id"]) == 32

    # Write a log line for impl["job_id"] and verify get_job_logs
    run_id = "0123456789abcdef0123456789abcdef"
    (data_dir / "logs" / f"run-{run_id}.jsonl").write_text(
        json.dumps({"time": "2026-12-11T10:00:00Z", "event": "job.started", "job": impl["job_id"]}) + "\n"
        + json.dumps({"time": "2026-12-11T10:00:01Z", "event": "job.started", "job": "other-job-1234"}) + "\n",
        encoding="utf-8",
    )
    logs = _call_tool(mcp, "get_job_logs", {"job_id": impl["job_id"], "run_id": run_id, "tail": 50})
    assert logs["count"] == 1
    assert logs["entries"][0]["event"] == "job.started"
    assert logs["entries"][0]["job"] == impl["job_id"]

    # Put impl into needs_clarification, answer via answer_clarification, ingest
    job_obj = store._find_mcp_job(impl["job_id"])
    assert job_obj is not None
    job_obj.update(status="needs_clarification", implementation_status="blocked", blocker="Which port?")

    clar = _call_tool(mcp, "answer_clarification", {"job_id": impl["job_id"], "answer": "Use port 8080."})
    assert clar["status"] == "queued"
    assert store.ingest_inbox() == 1
    assert _call_tool(mcp, "get_job", {"job_id": impl["job_id"]})["status"] == "in_progress"

    # Steer handoff PR and cancel generic/impl
    steer = _call_tool(
        mcp,
        "steer_job",
        {
            "job_id": handoff["job_id"],
            "instruction": "Also add a unit test.",
            "auto_merge": True,
            "merge_method": "squash",
        },
    )
    assert steer["status"] == "queued"
    assert store.ingest_inbox() == 1
    handoff_proj = _call_tool(mcp, "get_job", {"job_id": handoff["job_id"]})
    assert handoff_proj["auto_merge"] is True
    assert handoff_proj["merge_method"] == "squash"
    assert handoff_proj["pending_steering_count"] == 2

    cancel = _call_tool(mcp, "cancel_job", {"job_id": impl["job_id"], "reason": "No longer needed"})
    assert cancel["status"] == "queued"
    assert store.ingest_inbox() == 1
    cancelled_proj = _call_tool(mcp, "get_job", {"job_id": impl["job_id"]})
    assert cancelled_proj["status"] == "cancelled"

    listed = _call_tool(mcp, "list_jobs", {"status": "cancelled"})
    assert [item["job_id"] for item in listed["jobs"]] == [impl["job_id"]]


def test_http_bearer_session_resolution_and_error_sanitization(tmp_path: Path):
    data_dir, _, _, inbox, _ = _make_env(tmp_path, allow_auto_merge=True)
    provider = ArondirOAuthProvider(data_dir / "mcp-auth")
    static = provider.create_static_token(
        "ci-bot",
        ["jobs:read", "jobs:submit"],
        ["example/allowed"],
        max_scopes=list(MCP_SCOPES),
        allow_auto_merge=True,
    )

    mcp = create_mcp_server(
        inbox=inbox,
        auth_provider=provider,
        public_url="https://arondir.tailnet.ts.net/",
    )
    assert mcp.settings.auth is not None
    assert str(mcp.settings.auth.resource_server_url) == "https://arondir.tailnet.ts.net/mcp"
    assert mcp.settings.auth.validate_token_resource is False
    assert mcp.streamable_http_app() is not None

    # Unauthenticated call fails cleanly without leaking paths
    with pytest.raises(ToolError) as exc_info:
        _call_tool(mcp, "arondir_capabilities")
    assert str(data_dir) not in str(exc_info.value)

    # Authenticated via auth_context_var (simulating BearerAuthBackend + AuthContextMiddleware)
    user = AuthenticatedUser(
        AccessToken(
            token=static["token"],
            client_id="arondir-static",
            scopes=static["scopes"],
            expires_at=None,
            resource=None,
        )
    )
    token_ctx = auth_context_var.set(user)
    try:
        caps = _call_tool(mcp, "arondir_capabilities")
        assert caps["session_id"] == static["session_id"]
        assert caps["scopes"] == ["jobs:read", "jobs:submit"]
        assert caps["allowed_repos"] == ["example/allowed"]

        # Attachment path traversal error does not leak local filesystem paths
        with pytest.raises(ToolError) as att_exc:
            _call_tool(
                mcp,
                "submit_implementation",
                {
                    "target_repo": "example/allowed",
                    "spec": "# Spec\nTest.",
                    "attachments": [{"path": "../escape.txt", "content": "nope"}],
                },
            )
        assert str(data_dir) not in str(att_exc.value)
    finally:
        auth_context_var.reset(token_ctx)


def test_run_stdio_wires_fixed_session_and_runs_stdio(tmp_path: Path, monkeypatch):
    _, config, _, _, _ = _make_env(tmp_path, allow_auto_merge=False)
    captured: dict = {}

    def fake_run(self, transport: str = "stdio", mount_path: str | None = None):
        captured["transport"] = transport
        captured["server"] = self

    monkeypatch.setattr("mcp.server.mcpserver.MCPServer.run", fake_run)

    run_stdio(config, scopes=["jobs:read", "jobs:submit", "jobs:merge"], repos=["example/allowed"])
    assert captured["transport"] == "stdio"
    caps = _call_tool(captured["server"], "arondir_capabilities")
    assert caps["scopes"] == ["jobs:read", "jobs:submit"]
    assert caps["allowed_repos"] == ["example/allowed"]


def test_policy_flags_disarm_and_source_issue_repo_checks(tmp_path: Path):
    _, _, _, inbox, _ = _make_env(
        tmp_path,
        allowed_repos=["example/*"],
        allow_auto_merge=False,
        allow_pr_maintenance=False,
    )
    mcp = create_mcp_server(
        inbox=inbox,
        fixed_session={
            "session_id": "sess-pol",
            "scopes": list(MCP_SCOPES),
            "repos": ["example/allowed"],
        },
    )

    with pytest.raises(ToolError, match="auto_merge is disabled"):
        _call_tool(
            mcp,
            "submit_implementation",
            {"target_repo": "example/allowed", "spec": "# Spec\nWork.", "auto_merge": True},
        )
    with pytest.raises(ToolError, match="pr_maintenance is disabled"):
        _call_tool(
            mcp,
            "handoff_pr",
            {"pr_url": "https://github.com/example/allowed/pull/5"},
        )
    with pytest.raises(ToolError, match="session"):
        _call_tool(
            mcp,
            "submit_implementation",
            {
                "target_repo": "example/allowed",
                "spec": "# Spec\nWork.",
                "source_issue_url": "https://github.com/example/other/issues/9",
            },
        )
    with pytest.raises(ToolError, match="unsupported job_type"):
        _call_tool(
            mcp,
            "submit_job",
            {"job_type": "unknown_type", "target_repo": "example/allowed"},
        )

    created = _call_tool(
        mcp,
        "submit_implementation",
        {"target_repo": "example/allowed", "spec": "# Spec\nSafe."},
    )
    # Disarming auto_merge=False does not require jobs:merge or allow_auto_merge=True
    disarm = _call_tool(
        mcp,
        "steer_job",
        {"job_id": created["job_id"], "auto_merge": False},
    )
    assert disarm["status"] == "queued"


def test_submit_job_validates_both_pr_url_keys_and_sets_target_repo(tmp_path: Path):
    _, _, _, inbox, _ = _make_env(tmp_path, allowed_repos=["example/*"])
    mcp = create_mcp_server(
        inbox=inbox,
        fixed_session={
            "session_id": "sess-pr",
            "scopes": ["jobs:read", "jobs:submit"],
            "repos": ["example/allowed"],
        },
    )
    # Disallowed source_pr_url must still be rejected even when pr_url is valid
    with pytest.raises(ToolError, match="session"):
        _call_tool(
            mcp,
            "submit_job",
            {
                "job_type": "pr_maintenance",
                "payload": {
                    "pr_url": "https://github.com/example/allowed/pull/1",
                    "source_pr_url": "https://github.com/example/other/pull/2",
                },
            },
        )
    # source_pr_url-only submit populates target_repo so repo-restricted session can read it back
    res = _call_tool(
        mcp,
        "submit_job",
        {
            "job_type": "pr_maintenance",
            "payload": {"source_pr_url": "https://github.com/example/allowed/pull/5/"},
        },
    )
    job = _call_tool(mcp, "get_job", {"job_id": res["job_id"]})
    assert job["target_repo"] == "example/allowed"
    assert job["pr_url"] == "https://github.com/example/allowed/pull/5"


def test_mcp_disabled_in_capabilities_rejects_mutating_tools_only(tmp_path: Path):
    _, config, worker, inbox, _ = _make_env(tmp_path, allowed_repos=["example/*"])
    config["mcp"]["enabled"] = False
    worker.write_capabilities(config, ["implementation", "pr_review", "pr_maintenance"], worker_busy=False)

    mcp = create_mcp_server(
        inbox=inbox,
        fixed_session={
            "session_id": "sess-dis",
            "scopes": list(MCP_SCOPES),
            "repos": None,
        },
    )

    caps = _call_tool(mcp, "arondir_capabilities")
    assert caps["enabled"] is False
    listed = _call_tool(mcp, "list_jobs")
    assert listed == {"jobs": [], "count": 0}

    with pytest.raises(ToolError, match="MCP is disabled by configuration"):
        _call_tool(
            mcp,
            "submit_implementation",
            {"target_repo": "example/allowed", "spec": "# Spec\nBlocked."},
        )
    with pytest.raises(ToolError, match="MCP is disabled by configuration"):
        _call_tool(
            mcp,
            "steer_job",
            {"job_id": "mcp-1234567890abcdef", "instruction": "Do not allow"},
        )


def test_run_stdio_cold_start_writes_capabilities_when_missing(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / "cold-state"
    config = {
        "data_dir": str(data_dir),
        "owner": "controller",
        "specs_url": "",
        "specs_branch": "main",
        "allowed_repos": ["example/*"],
        "mcp": {
            "enabled": True,
            "allow_auto_merge": False,
            "auto_merge_require_checks": True,
            "allow_pr_maintenance": True,
            "merge_check_settle_seconds": 60,
            "monitor_interval_seconds": 60,
            "allowed_merge_methods": list(MERGE_METHODS),
            "default_merge_method": "squash",
            "max_scopes": list(MCP_SCOPES),
        },
    }
    captured: dict = {}

    def fake_run(self, transport: str = "stdio", mount_path: str | None = None):
        captured["transport"] = transport
        captured["server"] = self

    monkeypatch.setattr("mcp.server.mcpserver.MCPServer.run", fake_run)

    caps_file = data_dir / "public-state" / "capabilities.json"
    assert not caps_file.exists()
    run_stdio(config, scopes=["jobs:read", "jobs:submit"], repos=["example/app"])
    assert caps_file.is_file()
    caps = _call_tool(captured["server"], "arondir_capabilities")
    assert caps["worker_ready"] is True
    assert caps["enabled"] is True
    assert caps["allowed_repos"] == ["example/app"]
    assert set(caps["supported_job_types"]) == {"autoresearch", "implementation", "pr_maintenance", "pr_review"}


def test_submit_autoresearch_tool_validation_and_policy(tmp_path: Path):
    data_dir, _, _, inbox, store = _make_env(
        tmp_path,
        allowed_repos=["example/*"],
        supported_job_types=["implementation", "pr_review", "pr_maintenance", "autoresearch"],
        allow_auto_merge=True,
    )
    mcp = create_mcp_server(
        inbox=inbox,
        fixed_session={
            "session_id": "sess-ar-1",
            "scopes": ["jobs:read", "jobs:submit", "jobs:steer", "jobs:merge"],
            "repos": None,
        },
    )

    caps = _call_tool(mcp, "arondir_capabilities")
    assert caps["autoresearch"]["enabled"] is True
    assert caps["autoresearch"]["max_iterations_limit"] == 100

    # auto_merge=True with open_pr=False is rejected
    with pytest.raises(ToolError, match="open_pr=true"):
        _call_tool(
            mcp,
            "submit_autoresearch",
            {
                "target_repo": "example/app",
                "goal": "Speed up sort",
                "open_pr": False,
                "auto_merge": True,
            },
        )

    # Exceeding max_iterations_limit is rejected
    with pytest.raises(ToolError, match="max_iterations"):
        _call_tool(
            mcp,
            "submit_autoresearch",
            {
                "target_repo": "example/app",
                "goal": "Speed up sort",
                "max_iterations": 101,
            },
        )

    # Valid submission succeeds and ingests cleanly
    submitted = _call_tool(
        mcp,
        "submit_autoresearch",
        {
            "target_repo": "example/app",
            "goal": "Reduce JSON decode latency",
            "public_title": "Optimize JSON decoder",
            "max_iterations": 12,
            "max_minutes": 20,
            "measure_cmd": "./bench.sh",
            "checks_cmd": "pytest -q",
            "metric_name": "decode_ms",
            "metric_unit": "ms",
            "metric_direction": "lower",
            "auto_merge": True,
            "merge_method": "squash",
        },
    )
    assert submitted["status"] == "queued"
    assert store.ingest_inbox() == 1

    proj = _call_tool(mcp, "get_job", {"job_id": submitted["job_id"]})
    assert proj["job_type"] == "autoresearch"
    assert proj["stage"] == "researching"
    assert proj["title"] == "Optimize JSON decoder"
    assert proj["auto_merge"] is True
    assert len(proj["progress"]["autoresearch_job_id"]) == 32

    # steer_job with instruction is rejected for autoresearch, while disarming auto_merge succeeds
    _call_tool(mcp, "steer_job", {"job_id": submitted["job_id"], "instruction": "Try SIMD"})
    assert store.ingest_inbox() == 0
    _call_tool(mcp, "steer_job", {"job_id": submitted["job_id"], "auto_merge": False})
    assert store.ingest_inbox() == 1
    assert _call_tool(mcp, "get_job", {"job_id": submitted["job_id"]})["auto_merge"] is False

    # cancel_job marks MCP job cancelled and drops inbox/cancel-<32hex>.json for PiHarness
    _call_tool(mcp, "cancel_job", {"job_id": submitted["job_id"], "reason": "No longer needed"})
    assert store.ingest_inbox() == 1
    cancelled_proj = _call_tool(mcp, "get_job", {"job_id": submitted["job_id"]})
    assert cancelled_proj["status"] == "cancelled"
    ar_id = cancelled_proj["progress"]["autoresearch_job_id"]
    assert (data_dir / "inbox" / f"cancel-{ar_id}.json").is_file()



def test_conversation_tools_session_scopes_and_submission(tmp_path, monkeypatch):
    from arondir import draft_agent

    _, config, worker, inbox, store = _make_env(tmp_path, allow_pr_maintenance=False)

    def server(sid, scopes):
        return create_mcp_server(
            inbox=inbox, fixed_session={"session_id": sid, "scopes": scopes, "repos": ["example/app"]},
        )

    readonly = server("reader", ["jobs:read"])
    writer = server("writer", ["jobs:read", "jobs:submit"])
    with pytest.raises(ToolError, match="jobs:submit"):
        _call_tool(readonly, "start_conversation", {"target": "example/app", "spec": "Secret"})
    with pytest.raises(ToolError, match="session"):
        _call_tool(writer, "start_conversation", {"target": "example/other", "spec": "Secret"})
    with pytest.raises(ToolError, match="disabled"):
        _call_tool(writer, "start_conversation", {
            "job_type": "handoff_pr", "target": "https://github.com/example/app/pull/42",
        })

    result = _call_tool(writer, "start_conversation", {
        "job_type": "implementation", "spec": "---\ntarget_repo: example/app\n---\n# Original", "message": "Refine this",
    })
    ref = {"conversation_id": result["conversation_id"]}
    assert result["status"] == "waiting"
    assert not worker.pending_files()
    assert _call_tool(readonly, "list_conversations") == {"conversations": []}
    with pytest.raises(ToolError, match="not found"):
        _call_tool(readonly, "get_conversation", ref)
    with pytest.raises(ToolError, match="jobs:submit"):
        _call_tool(readonly, "reply_to_conversation", {**ref, "revision": 1, "message": "Edit"})
    monkeypatch.setattr(draft_agent, "ask_agent", lambda *_: ("Ready", "# Revised"))
    assert draft_agent.process_turn(config)
    updated = _call_tool(writer, "get_conversation", ref)
    assert updated["draft"] == "# Revised"
    waiting = _call_tool(writer, "reply_to_conversation", {
        **ref, "revision": updated["revision"], "message": "Another idea",
    })
    stopped = _call_tool(writer, "stop_conversation_turn", {**ref, "revision": waiting["revision"]})
    assert stopped["status"] == "draft"
    args = {**ref, "revision": stopped["revision"]}
    with pytest.raises(ToolError, match="Unsupported option"):
        _call_tool(writer, "submit_conversation", {**args, "options": {"auto_merge": True}})
    submitted = _call_tool(writer, "submit_conversation", args)
    assert _call_tool(writer, "submit_conversation", args)["job_id"] == submitted["job_id"]
    with pytest.raises(ToolError, match="already submitted"):
        _call_tool(writer, "submit_conversation", {**args, "draft": "Different work"})
    with pytest.raises(ToolError, match="already submitted"):
        _call_tool(writer, "submit_conversation", {**args, "options": {"title": "Changed"}})
    assert _call_tool(writer, "get_job", {"job_id": submitted["job_id"]})["status"] == "queued"
    assert store.ingest_inbox() == 1
    assert store._find_mcp_job(submitted["job_id"]).body == "# Revised"


def test_mcp_agent_plans_multiple_jobs_and_continues(tmp_path, monkeypatch):
    from arondir import draft_agent

    _, config, worker, inbox, store = _make_env(tmp_path)
    writer = create_mcp_server(
        inbox=inbox, fixed_session={"session_id": "planner", "scopes": ["jobs:read", "jobs:submit"],
                                    "repos": ["example/app"]},
    )
    asked = _call_tool(writer, "start_conversation", {"message": "Improve export and review it."})
    ref = {"conversation_id": asked["conversation_id"]}
    assert asked["status"] == "waiting" and not asked["tasks"]
    replies = iter([
        {"reply": "Which format?", "tasks": []},
        {"reply": "I can build this and review the PR.", "tasks": [
            {"title": "Export", "draft": "Build CSV", "job_type": "implementation", "target_repo": "example/app"},
            {"title": "Inspect CSV", "draft": "Check access", "job_type": "pr_review", "pr_from": 1},
        ]},
        {"reply": "I can also look into speed.", "tasks": [
            {"title": "Benchmark", "job_type": "autoresearch", "target_repo": "example/app", "draft": "Reduce time"},
        ]},
    ])
    monkeypatch.setattr(draft_agent, "request_json", lambda *_a, **_kw: next(replies))

    def next_response():
        assert draft_agent.process_turn(config)
        return _call_tool(writer, "get_conversation", ref)

    def reply(chat, message):
        _call_tool(writer, "reply_to_conversation", {**ref, "revision": chat["revision"], "message": message})

    question = next_response()
    assert not question["tasks"]
    reply(question, "CSV")
    chat = next_response()
    assert not worker.pending_files()
    assert [t["job_type"] for t in chat["tasks"]] == ["implementation", "pr_review"]
    args = dict(ref, revision=chat["revision"])
    result = _call_tool(writer, "submit_conversation", args)
    assert result == _call_tool(writer, "submit_conversation", args)
    assert len(result["job_ids"]) == 2 and store.ingest_inbox() == 1

    reply(result, "Can you make it faster?")
    chat = next_response()
    assert chat["batches"][0]["tasks"][1]["stage"] == "waiting_for_dependency"
    assert chat["tasks"][0]["job_type"] == "autoresearch"
    result = _call_tool(writer, "submit_conversation", {**ref, "revision": chat["revision"]})
    assert len(result["job_ids"]) == 3 and store.ingest_inbox() == 1
    assert len(result["batches"]) == 2


def test_file_and_target_without_type_ask_agent_for_the_work(tmp_path, monkeypatch):
    from arondir import draft_agent

    _, config, worker, inbox, _ = _make_env(tmp_path)
    writer = create_mcp_server(
        inbox=inbox, fixed_session={"session_id": "planner", "scopes": ["jobs:read", "jobs:submit"]},
    )
    target = "https://github.com/example/app/pull/42"
    chat = _call_tool(writer, "start_conversation", {"target": target, "spec": "Follow this PR and check CI."})
    assert chat["status"] == "waiting" and not chat["tasks"]

    def propose(config, messages, **kwargs):
        assert target in messages[-1]["content"] and "Follow this PR" in messages[-1]["content"]
        return {"reply": "I can follow this PR.", "tasks": [
            {"title": "Watch CI", "draft": "Check CI", "job_type": "pr_maintenance", "pr_url": target},
        ]}

    monkeypatch.setattr(draft_agent, "request_json", propose)
    assert draft_agent.process_turn(config)
    result = _call_tool(writer, "get_conversation", {"conversation_id": chat["conversation_id"]})
    assert result["tasks"][0]["job_type"] == "pr_maintenance"
    assert not worker.pending_files()


def test_steer_job_accepts_passive_context_and_documents_contract(tmp_path: Path):
    _, _, _, inbox, store = _make_env(tmp_path)
    mcp = create_mcp_server(
        inbox=inbox,
        fixed_session={"session_id": "sess-steer-ctx", "scopes": ["jobs:read", "jobs:submit", "jobs:steer"]},
    )
    tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    assert "passive" in tools["handoff_pr"].description.lower()
    assert "initial_instruction" in tools["handoff_pr"].description
    assert "passive" in tools["steer_job"].description.lower()
    assert "instruction" in tools["steer_job"].description

    handoff = _call_tool(
        mcp,
        "handoff_pr",
        {
            "pr_url": "https://github.com/example/app/pull/88",
            "context": "Keep grid SSR-safe.",
        },
    )
    assert store.ingest_inbox() == 1

    with pytest.raises(ToolError, match="instruction, context, auto_merge, or merge_method"):
        _call_tool(mcp, "steer_job", {"job_id": handoff["job_id"]})
    with pytest.raises(ToolError, match="context must be a non-empty string"):
        _call_tool(mcp, "steer_job", {"job_id": handoff["job_id"], "context": "   "})

    res = _call_tool(
        mcp,
        "steer_job",
        {"job_id": handoff["job_id"], "context": "Demo video is waived for this PR."},
    )
    assert res["status"] == "queued"
    assert store.ingest_inbox() == 1
    job = store._find_mcp_job(handoff["job_id"])
    assert job is not None
    assert "Keep grid SSR-safe." in job.record["body"]
    assert "Demo video is waived for this PR." in job.record["body"]
    proj = _call_tool(mcp, "get_job", {"job_id": handoff["job_id"]})
    assert proj["pending_steering_count"] == 0
