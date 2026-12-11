# Arondir MCP Server Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add an MCP server (remote Streamable HTTP with OAuth 2.1 scoped consent on Nori + local `stdio`) and worker inbox/workflow extensions so external coding agents can submit specs with prototype attachments, hand off PRs for babysitting and guarded auto-merge, request private/published reviews, steer active jobs, and plug in future job types like `pi-autoresearch`.

**Architecture:** The credential-free Nori web container serves the existing HTML dashboard alongside an official `mcp`-SDK `FastMCP` Streamable HTTP app (`/mcp`) and built-in OAuth 2.1 authorization server (`OAuthAuthorizationServerProvider` + `/oauth/consent` + `/mcp/sessions`). The web container and worker communicate strictly via volume-subpath directories (`inbox/`, `public-state/`, `logs/`, `mcp-auth/`) with no shared credentials; the worker wakes every 2s on `inbox/pending/`, independently re-validates every scope and `config.toml` rule, and executes implementation, `pr_maintenance`, `pr_review`, steering, and guarded `auto_merge`.

**Tech Stack:** Python >=3.11 (local tests via `uv run pytest`), official Python `mcp` SDK (`FastMCP`, `OAuthAuthorizationServerProvider`, `AuthSettings`, `streamable_http_app`), Starlette, Uvicorn, PyYAML, Git/GitHub CLI (`gh`), Bubblewrap (`bwrap`), Docker/Podman Nori deployment.

**Spec:** [docs/superpowers/specs/2026-12-11-arondir-mcp-server-design.md](/home/tomusdrw/.t3/worktrees/arondir/t3-arondir-mcp-server-b9b3c9fc4d68ef19/docs/superpowers/specs/2026-12-11-arondir-mcp-server-design.md)

## Global Constraints

- Scopes are exact strings: `jobs:read`, `jobs:submit`, `jobs:steer`, `jobs:merge`.
- Attachment bounds: max 20 files per job, max 128 KiB (131072 bytes) per file, max 512 KiB (524288 bytes) total per job; relative POSIX paths only (no absolute paths, no `..`, no symlinks); UTF-8 text content.
- Credential isolation: the web/MCP container must never receive `GH_TOKEN`, `--env-file "$ENV_FILE"`, `config.toml`, `--network host`, or access to `assignments/` / `targets/`; it runs `--read-only --cap-drop ALL --security-opt no-new-privileges`.
- MCP read/write isolation: `public-state/jobs/`, `list_jobs`, `get_job`, and `get_job_logs` expose MCP-submitted jobs only; `arondir_capabilities` exposes a `worker_busy` boolean without revealing non-MCP jobs.
- Public-content privacy: never leak `data_dir`, home paths, tokens, `specs_url`, private spec prose, or private MCP steering text into GitHub commits, PR bodies, or comments; user-supplied prototype attachments are exempt from verbatim-prose rejection.
- Default safety postures: `mcp.allow_auto_merge = false`, `mcp.auto_merge_require_checks = true`, `mcp.merge_check_settle_seconds = 60`, `stdio` default scopes exclude `jobs:merge`, OAuth consent leaves `jobs:merge` unchecked by default.
- Preserve existing `arondir run`, `arondir run <file>`, `arondir monitor`, `arondir logs`, and `arondir.dashboard.render()` behavior and all 118 existing tests.

## Review Focus

1. **Path traversal / symlink / oversize attachment submission** — `../`, leading `/`, duplicate normalized paths, >20 files, >128 KiB file, or >512 KiB total must fail with a structured error before writing to `inbox/attachments/`. *(Pinned in Task 2)*
2. **Scope escalation and revoked-session auto-merge** — Requesting `auto_merge=true` without `jobs:merge` scope, or revoking a `jobs:merge` session before a PR reaches `merge_ready`, must be denied at both the MCP layer and the worker merge gate. *(Pinned in Task 6 and Task 8)*
3. **Concurrent human push + zero-check CI race on `handoff_pr`** — A human push during maintenance must abort cleanly without overwriting; `checks == []` must never auto-merge before `merge_check_settle_seconds` elapses (and never when `auto_merge_require_checks = true`). *(Pinned in Task 6)*
4. **Corrupted inbox command & duplicate `idempotency_key`** — Malformed JSON in `inbox/pending/` must move to `inbox/rejected/` without stalling subsequent commands; reusing an `idempotency_key` (pending or already ingested) must return the original `job_id` without creating a duplicate job. *(Pinned in Task 2 and Task 3)*
5. **OAuth consent CSRF / scope tampering / unauthenticated `/mcp` / `/healthz` under admin password** — Invalid CSRF, expired nonce, or tampered scopes on `POST /oauth/consent` must fail without issuing a code; `/mcp` without a valid non-revoked token must return `401` with `WWW-Authenticate` metadata; `/healthz` must return `200` even when `ARONDIR_ADMIN_PASSWORD` is set. *(Pinned in Task 7 and Task 9)*

---

### Task 1: Dependencies and `[mcp]` Configuration

**Files:**
- Modify: `pyproject.toml`
- Modify: `arondir/config.py:26-88`
- Modify: `config.example.toml`
- Test: `tests/test_mcp_config.py`

**Interfaces:**
- Consumes: existing `arondir.config.load(path: Path) -> dict`
- Produces:
  - `arondir.config.MCP_SCOPES: tuple[str, ...] = ("jobs:read", "jobs:submit", "jobs:steer", "jobs:merge")`
  - `arondir.config.MERGE_METHODS: tuple[str, ...] = ("squash", "merge", "rebase")`
  - `config["mcp"]` normalized dict returned by `load()` with keys: `enabled: bool`, `allow_auto_merge: bool`, `auto_merge_require_checks: bool`, `merge_check_settle_seconds: int`, `allow_pr_maintenance: bool`, `default_merge_method: str`, `allowed_merge_methods: list[str]`, `max_scopes: list[str]`, `monitor_interval_seconds: int`.

- [ ] **Step 1: Add `mcp` SDK dependency in `pyproject.toml` and sync lockfile**

Add `"mcp>=1.9,<2"` to `[project].dependencies` and `"httpx>=0.27"` to `[dependency-groups].dev` in `pyproject.toml`, then run `uv sync` to verify dependency resolution and update `uv.lock`.

Run: `uv sync && uv run python -c "import mcp, starlette, uvicorn; print(mcp.__file__)"`
Expected: exits 0 and prints the installed `mcp` module path.

- [ ] **Step 2: Write failing tests for `[mcp]` config parsing and validation**

Create `tests/test_mcp_config.py`:

```python
import pytest
from arondir.config import MCP_SCOPES, load


def _base_config(tmp_path, extra=""):
    path = tmp_path / "config.toml"
    path.write_text(
        f'data_dir = "{tmp_path / "state"}"\n'
        'owner = "example-bot"\n'
        'allowed_repos = ["example/*"]\n'
        'model = "test"\n'
        'endpoint = "http://localhost:8000/v1"\n'
        + extra,
        encoding="utf-8",
    )
    return path


def test_mcp_defaults(tmp_path):
    cfg = load(_base_config(tmp_path))
    assert cfg["mcp"] == {
        "enabled": False,
        "allow_auto_merge": False,
        "auto_merge_require_checks": True,
        "merge_check_settle_seconds": 60,
        "allow_pr_maintenance": True,
        "default_merge_method": "squash",
        "allowed_merge_methods": ["squash", "merge", "rebase"],
        "max_scopes": list(MCP_SCOPES),
        "monitor_interval_seconds": 60,
    }


@pytest.mark.parametrize("snippet", [
    '[mcp]\nenabled = "yes"\n',
    '[mcp]\nallow_auto_merge = 1\n',
    '[mcp]\nmerge_check_settle_seconds = -1\n',
    '[mcp]\nmonitor_interval_seconds = 0\n',
    '[mcp]\ndefault_merge_method = "fast-forward"\n',
    '[mcp]\nallowed_merge_methods = ["merge"]\ndefault_merge_method = "squash"\n',
    '[mcp]\nmax_scopes = ["jobs:admin"]\n',
    '[mcp]\nmax_scopes = []\n',
])
def test_mcp_invalid_values_raise(tmp_path, snippet):
    with pytest.raises(ValueError):
        load(_base_config(tmp_path, snippet))
```

- [ ] **Step 3: Run test to verify it fails**

Run: `uv run pytest tests/test_mcp_config.py -v`
Expected: FAIL (`ImportError` for `MCP_SCOPES` / missing `cfg["mcp"]`).

- [ ] **Step 4: Implement `[mcp]` parsing and validation in `arondir/config.py` and document in `config.example.toml`**

Define `MCP_SCOPES` and `MERGE_METHODS` in `arondir/config.py`. In `load()`, validate `config.setdefault("mcp", {})` with exact defaults from the spec: booleans checked with `type(...) is bool`, `merge_check_settle_seconds >= 0`, `monitor_interval_seconds >= 1`, `allowed_merge_methods` non-empty subset of `MERGE_METHODS`, `default_merge_method in allowed_merge_methods`, `max_scopes` non-empty subset of `MCP_SCOPES`. Deduplicate lists preserving order. Add commented `[mcp]` example block to `config.example.toml`.

- [ ] **Step 5: Run tests to verify they pass**

Run: `uv run pytest tests/test_mcp_config.py -v && uv run pytest -q`
Expected: PASS (all existing + new config tests).

- [ ] **Step 6: Commit**

```bash
git add pyproject.toml uv.lock arondir/config.py config.example.toml tests/test_mcp_config.py
git commit -m "feat: add mcp SDK dependency and [mcp] configuration schema"
```

---

### Task 2: Shared Volume-Subpath Inbox & Public-State Protocol

**Files:**
- Create: `arondir/inbox.py`
- Test: `tests/test_inbox.py`

**Interfaces:**
- Consumes: `arondir.config.MCP_SCOPES`, `arondir.config.MERGE_METHODS`
- Produces (in `arondir/inbox.py`):
  - Constants: `SCHEMA_VERSION = 1`, `MAX_ATTACHMENTS = 20`, `MAX_ATTACHMENT_BYTES = 131072`, `MAX_TOTAL_ATTACHMENT_BYTES = 524288`
  - `class InboxError(ValueError): ...`
  - `validate_attachments(attachments: list[dict] | None) -> list[dict]` — validates relative POSIX paths (no leading `/`, no `..`, no null bytes, no duplicate normalized paths), UTF-8 string `content`, optional string `description`, and exact count/size bounds.
  - `class InboxClient`: initialized with `(inbox_dir: Path, public_state_dir: Path, logs_dir: Path)` (used by credential-free web container AND `stdio`):
    - `capabilities() -> dict` (reads `public-state/capabilities.json` + derives `worker_busy`)
    - `enqueue_command(command_type: str, *, job_id: str, session_id: str, granted_scopes: list[str], session_repos: list[str] | None, payload: dict, idempotency_key: str | None = None, attachments: list[dict] | None = None) -> dict` — deduplicates `idempotency_key` across `public-state/jobs/*.json` and `inbox/pending/*.json`; writes attachments under `inbox/attachments/<job_id>/` and atomic command JSON to `inbox/pending/<ts>-<uuid>.json`; returns `{command_id, job_id, status, deduplicated}`.
    - `list_jobs(*, status: str | None = None, job_type: str | None = None, target_repo: str | None = None, allowed_repos: list[str] | None = None, limit: int = 20) -> list[dict]` — merges `public-state/jobs/*.json` with unconsumed `inbox/pending/` submits and `public-state/submissions/` rejections.
    - `get_job(job_id: str, *, include_events: bool = True, include_artifacts: bool = False) -> dict | None`
    - `get_job_logs(job_id: str, *, run_id: str | None = None, tail: int = 100) -> list[dict]` — filters `logs/run-*.jsonl` strictly to `entry.get("job") == job_id` (only for known MCP jobs).
  - `class InboxWorker`: initialized with `(data_dir: Path)`:
    - `ensure_dirs() -> None` (creates `inbox/{pending,processed,rejected,attachments}`, `public-state/{jobs,submissions}`, `mcp-auth`, `logs` with mode `0o700`)
    - `write_capabilities(config: dict, supported_job_types: list[str], *, worker_busy: bool = False) -> None`
    - `set_worker_busy(busy: bool) -> None` (updates `public-state/worker-status.json` atomically)
    - `pending_files() -> list[Path]` (sorted pending command paths; lightweight check for 2s wakeup)
    - `drain_pending(handler: Callable[[dict], tuple[bool, str | None]]) -> int` — reads each pending `.json`; malformed JSON or handler rejection moves file to `inbox/rejected/` and records rejection under `public-state/submissions/<job_id_or_cmd_id>.json`; accepted files move to `inbox/processed/`.
    - `has_pending_control(job_id: str) -> dict` — returns `{"cancel": bool, "disable_auto_merge": bool}` by scanning `inbox/pending/*.json` (for `_assert_current()` mid-pass safety).
    - `write_job_projection(projection: dict) -> None` — atomically writes `public-state/jobs/<job_id>.json` and updates `public-state/index.json`.
    - `claim_attachments(job_id: str, dest_dir: Path) -> list[dict]` — moves/copies validated attachments from `inbox/attachments/<job_id>/` into worker-private storage.

- [ ] **Step 1: Write failing tests in `tests/test_inbox.py` (including Review Focus #1 and #4)**

Write tests covering:
- `test_validate_attachments_rejects_traversal_absolute_duplicate_and_oversize`: asserts `InboxError` for `../a.txt`, `/etc/passwd`, duplicate `a/./b.txt` & `a/b.txt`, 21 files, 128 KiB + 1 byte file, and 512 KiB + 1 byte total; verifies zero files written to `inbox/attachments/` on failure.
- `test_enqueue_idempotency_deduplicates_pending_and_ingested`: submitting twice with same `idempotency_key` while still in `inbox/pending/` returns same `job_id` with `deduplicated=True` and only 1 pending file; after projection is written to `public-state/jobs/`, submitting a third time still returns the original `job_id`.
- `test_drain_pending_quarantines_corrupt_json_and_continues`: places a corrupt `0001-bad.json` before a valid `0002-good.json` in `inbox/pending/`; asserts `drain_pending` moves corrupt file to `inbox/rejected/`, processes the valid file into `inbox/processed/`, and never raises.
- `test_has_pending_control_detects_cancel_and_disarm`: enqueues `cancel` and `steer(auto_merge=False)` commands and asserts `has_pending_control(job_id)` detects both without consuming them.
- `test_get_job_logs_filters_strictly_to_mcp_job`: writes a JSONL log containing events for an MCP job and a non-MCP job; asserts `get_job_logs(mcp_job_id)` returns only the MCP job's events and `get_job_logs(non_mcp_id)` returns `[]`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_inbox.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'arondir.inbox'`).

- [ ] **Step 3: Implement `arondir/inbox.py`**

Implement `validate_attachments`, `InboxClient`, and `InboxWorker` using atomic temp-file + `fsync` + `os.replace` writes everywhere. Keep `job_id` format clean (`mcp-<24 hex chars>` or valid identifier matched by `^[A-Za-z0-9_-]{8,64}$`). Ensure `list_jobs` and `get_job` validate `job_id` before opening any path to prevent path traversal.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_inbox.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add arondir/inbox.py tests/test_inbox.py
git commit -m "feat: add volume-subpath inbox and public-state protocol"
```

---

### Task 3: Coordination Integration — Inbox Ingestion, MCP Jobs, Public Projections, and Mid-Pass Guard

**Files:**
- Modify: `arondir/coordination.py:20-55,220-295,409-585,620-650,770-828`
- Test: `tests/test_mcp_coordination.py`

**Interfaces:**
- Consumes: `arondir.inbox.InboxWorker`, `arondir.config.MCP_SCOPES`, `arondir.config.MERGE_METHODS`
- Produces (on `arondir.coordination.Store` and `Job`):
  - `PR_MAINTENANCE = "pr_maintenance"`, `WORK_TYPES = {"implementation", REVIEW, PR_MAINTENANCE}` (and extensible `Store.registered_work_types: set[str]`).
  - `Job.is_mcp -> bool` (`self.record.get("source") == "mcp"`), `Job.mcp_id -> str | None` (`self.record.get("mcp", {}).get("job_id")`).
  - `Store.ingest_inbox() -> int` — drains `inbox/pending/`, validates every command against `config["allowed_repos"]`, `config["mcp"]` policy, `granted_scopes`, `session_repos`, and identity conflicts (against active Git-queued, manual, and MCP jobs); creates/updates MCP job records in `<data_dir>/assignments/<key>.json`, moves attachments into `<data_dir>/attachments/<key>/`, and writes `public-state/jobs/<job_id>.json` projections.
  - `Store.project_job(job: Job) -> None` — projects sanitized MCP job state to `public-state/` (no-op for non-MCP jobs); called automatically from `Job.save_local()` and `Store._update()` for MCP jobs.
  - `Store.next_job(manual=None, eligible=..., *, inbox_only: bool = False)` — ingests inbox first; picks actionable MCP jobs (queued/planning/implementing/reviewing/pr_maintenance initial pass, or clarified) prioritized ahead of idle Git queue when pending; `inbox_only=True` skips Git specs repo fetch for fast 2s wakeup passes.
  - `Store.monitor_jobs(*, mcp_only: bool = False)` — includes monitorable MCP jobs (`implementation` with PR, `pr_maintenance`, `pr_review` follow-up) and immediately yields MCP jobs with pending steering instructions or newly enabled `auto_merge`.
  - `Store._assert_current(job)` — for MCP jobs, verifies job is not cancelled/terminal, checks `InboxWorker.has_pending_control(job.mcp_id)["cancel"]` and raises `RuntimeError("MCP job was cancelled")` if cancelled; adds `Store.is_auto_merge_disarmed(job) -> bool` checking both `job.local` and `InboxWorker.has_pending_control(...)["disable_auto_merge"]`.

- [ ] **Step 1: Write failing tests in `tests/test_mcp_coordination.py`**

Write tests covering:
- `test_ingest_submit_implementation_and_next_job_inbox_only`: enqueues `submit_implementation`, calls `store.next_job(inbox_only=True)`, asserts MCP job is returned without touching `specs_url`, attachments moved to worker-private dir, and `public-state/jobs/<job_id>.json` written.
- `test_ingest_rejects_disallowed_repo_and_scope_escalation`: enqueues `submit_implementation` with repo outside `allowed_repos`, and another with `auto_merge=True` when `granted_scopes` omits `jobs:merge` or `config["mcp"]["allow_auto_merge"]` is `False`; asserts both move to `inbox/rejected/` with clear reasons recorded in `public-state/submissions/`.
- `test_ingest_identity_conflict_with_active_pr_or_issue`: enqueues two `handoff_pr` commands for the same PR URL; asserts second is rejected with identity conflict reason.
- `test_ingest_clarify_steer_and_cancel_transitions`: verifies `clarify` appends answer & clears `waiting`/`blocker`, `steer` appends pending steering entry and updates `auto_merge` (only if `jobs:merge` granted), `cancel` marks job `status="cancelled"`.
- `test_assert_current_aborts_on_midpass_pending_cancel`: while an MCP job is in progress, writes a `cancel` command to `inbox/pending/` without draining; asserts `job.assert_current()` raises `RuntimeError` mentioning cancelled, and `store.is_auto_merge_disarmed(job)` returns `True` when a pending `steer(auto_merge=False)` is present.
- `test_non_mcp_jobs_are_never_projected_to_public_state`: runs a manual file job and asserts `public-state/jobs/` remains empty.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_mcp_coordination.py -v`
Expected: FAIL (`AttributeError` / missing `PR_MAINTENANCE` and `ingest_inbox`).

- [ ] **Step 3: Implement MCP inbox ingestion, job lifecycle, projections, and mid-pass guard in `arondir/coordination.py`**

Update `Store` and `Job` in `arondir/coordination.py` to integrate `InboxWorker`:
- Add `PR_MAINTENANCE = "pr_maintenance"` to `WORK_TYPES` and support validation of `source_pr_url` for `pr_maintenance` in `_meta()` and `_identity()` (`f"pr_maintenance:{meta['source_pr_url']}"`).
- Implement `ingest_inbox()`, `_apply_inbox_submit()`, `_apply_inbox_clarify()`, `_apply_inbox_steer()`, `_apply_inbox_cancel()`, `project_job()`, `is_auto_merge_disarmed()`, and extend `_update()`, `_assert_current()`, `next_job()`, and `monitor_jobs()`.
- Keep MCP job records keyed by `_sha(identity or f"mcp:{job_id}")` with `record["source"] = "mcp"` and `record["mcp"] = {job_id, session_id, granted_scopes, session_repos, idempotency_key, auto_merge, merge_method, publish_review, steering, clarifications, attachments_manifest, ...}`.
- Ensure `_monitorable(job)` returns `True` for non-terminal `pr_maintenance` jobs and for MCP `implementation` jobs once `implementation_pr` is set.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_mcp_coordination.py tests/test_coordination.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add arondir/coordination.py tests/test_mcp_coordination.py
git commit -m "feat: integrate MCP inbox ingestion, projections, and mid-pass guards into Store"
```

---

### Task 4: Harness Read-Only Attachment Mount & GitHub Merge API

**Files:**
- Modify: `arondir/harness.py:325-386`
- Modify: `arondir/github.py:95-110`
- Test: `tests/test_harness.py`
- Test: `tests/test_mcp_github.py`

**Interfaces:**
- Consumes: existing `Harness._check_toolchain`, `Harness.ask`, `GitHub.api`
- Produces:
  - `Harness.ask(stage, checkout, prompt, *, runtime: Path | None = None, attachments: Path | None = None)` — validates `attachments` (real dir, regular files/dirs only, no symlinks or special files) and adds `["--ro-bind", str(attachments), "/attachments"]` to bubblewrap mounts.
  - `GitHub.merge_pull(repo: str, number: int, *, sha: str, method: str = "squash") -> dict` — calls `PUT repos/{repo}/pulls/{number}/merge` with `{"sha": sha, "merge_method": method}` and validates `method in {"squash", "merge", "rebase"}`.

- [ ] **Step 1: Write failing tests for attachment mount and `merge_pull`**

Add a test in `tests/test_harness.py` (`test_ask_mounts_attachments_readonly_and_rejects_symlinks`) asserting that passing `attachments=att_dir` adds `--ro-bind <att_dir> /attachments` to the bwrap command, and passing a directory containing a symlink raises `HarnessError`.

Create `tests/test_mcp_github.py`:
```python
import pytest
from unittest.mock import Mock
from arondir.github import GitHub


def test_merge_pull_sends_put_with_sha_and_method():
    gh = GitHub()
    gh.api = Mock(return_value={"merged": True, "sha": "a" * 40})
    result = gh.merge_pull("example/repo", 42, sha="b" * 40, method="squash")
    assert result["merged"] is True
    gh.api.assert_called_once_with(
        "repos/example/repo/pulls/42/merge",
        {"sha": "b" * 40, "merge_method": "squash"},
        method="PUT",
    )


def test_merge_pull_rejects_invalid_method():
    gh = GitHub()
    with pytest.raises(ValueError):
        gh.merge_pull("example/repo", 42, sha="b" * 40, method="rebase-magic")
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_harness.py -k attachments -v && uv run pytest tests/test_mcp_github.py -v`
Expected: FAIL (`unexpected keyword argument 'attachments'` and `AttributeError: 'GitHub' object has no attribute 'merge_pull'`).

- [ ] **Step 3: Implement `attachments` mount in `arondir/harness.py` and `merge_pull` in `arondir/github.py`**

In `arondir/harness.py`, add `_attachment_mounts(self, attachments: Path) -> list[str]` rejecting symlinks anywhere inside `attachments` (walk with `lstat`, allow only `S_ISDIR` and `S_ISREG`) and returning `["--ro-bind", str(attachments), "/attachments"]`; wire into `ask()`.
In `arondir/github.py`, implement `merge_pull(self, repo, number, *, sha, method="squash")` validating `method in {"squash", "merge", "rebase"}` and calling `self.api(f"repos/{repo}/pulls/{number}/merge", {"sha": sha, "merge_method": method}, method="PUT")`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_harness.py tests/test_mcp_github.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add arondir/harness.py arondir/github.py tests/test_harness.py tests/test_mcp_github.py
git commit -m "feat: add read-only attachment mounts in Harness and GitHub.merge_pull"
```

---

### Task 5: Workflow — Extensible Dispatch, MCP Implementation, Private/Published MCP Review, and Clarifications

**Files:**
- Modify: `arondir/workflow.py:63-260,438-460,529-684,690-950`
- Test: `tests/test_mcp_workflow.py`

**Interfaces:**
- Consumes: `Job.is_mcp`, `Harness.ask(..., attachments=...)`, `Store.project_job`, `arondir.coordination.PR_MAINTENANCE`
- Produces (on `arondir.workflow.Workflow`):
  - `Workflow.register_handler(job_type: str, *, run_fn, monitor_fn=None, eligible_fn=None)` — extensible job-type dispatch registry with built-in handlers for `"implementation"`, `"pr_review"`, and `"pr_maintenance"`.
  - MCP `implementation` behavior: optional `base_branch` respected in `_implement()`; `source_issue_url` provides context + `Closes <url>` without requiring GitHub assignee gating on `is_mcp` jobs; clarifications on `is_mcp` jobs always stay in MCP (`needs_clarification` in local/public state, never posted to GitHub); attachments mounted read-only at `/attachments` and listed in the private prompt while exempt from `_private_content()` copied-prose rejection (still enforcing secret/path/`specs_url` checks).
  - MCP `pr_review` behavior: when `is_mcp` and `publish_review` is `False`, runs private review (no `requested_reviewers` gate, no self-review block, no GitHub review POST), stores `review_result = {"verdict": ..., "body": ..., "findings": [...], "head_sha": sha, "reviewed_at": ...}` in `job.local["review_result"]`, and completes `status="completed", implementation_status="reviewed"`; when `is_mcp` and `publish_review` is `True`, runs GitHub-publishing flow bypassing `requested_reviewers` (like manual `publish_review: true`).

- [ ] **Step 1: Write failing tests in `tests/test_mcp_workflow.py`**

Write tests covering:
- `test_mcp_implementation_with_attachments_base_branch_and_unassigned_issue`: submits an MCP implementation job with `base_branch="develop"`, `source_issue_url` (unassigned on GitHub!), and a prototype HTML attachment whose markup gets copied into the implemented file; asserts `eligible()` returns `True`, `harness.ask()` receives `attachments=...`, `_private_content` allows the implemented prototype markup while still rejecting secret tokens, and the PR targets `develop` with `Closes <issue_url>`.
- `test_mcp_implementation_clarification_never_posts_to_github`: harness returns `{"question": "Which format?"}` on an MCP job that has `source_issue_url`; asserts `github.comment` is NOT called, job enters `status="needs_clarification"`, and after `answer_clarification` updates the job context, `eligible()` returns `True` and implementation completes.
- `test_mcp_private_review_returns_findings_without_posting_to_github`: runs MCP `pr_review` with `publish_review=False` on a PR authored by `owner` with no `requested_reviewers`; asserts `github.review` is NOT called, `job.local["review_result"]` contains validated `{verdict, body, findings, head_sha, reviewed_at}`, and job finishes `completed/reviewed`.
- `test_mcp_published_review_bypasses_requested_reviewers_and_posts`: runs MCP `pr_review` with `publish_review=True` on another author's PR without `requested_reviewers`; asserts `github.review` IS called and recorded.
- `test_custom_job_handler_registration`: registers a dummy `"autoresearch"` handler via `workflow.register_handler(...)` and verifies `workflow.run(job)` and `workflow.monitor(job)` dispatch to it cleanly.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_mcp_workflow.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement extensible dispatch, MCP implementation/attachments/clarifications, and private/published MCP review in `arondir/workflow.py`**

Wire `self._handlers` in `Workflow.__init__` and `register_handler()`. Update `eligible()`, `_ask()` (forwarding job's attachment directory when present), `_implement()` (honoring `job.meta.get("base_branch")`, skipping `_assigned(issue)` for `job.is_mcp`, listing `/attachments` files in prompt), `_question()` (for `job.is_mcp`, always set local `needs_clarification` without GitHub comment), `_review_permission()` (treat `job.is_mcp` with `publish_review=True` like manual `publish_review=True`), and `_review_pull()` (add the private review completion path when `job.is_mcp` and `not job.meta.get("publish_review")`). Ensure `job.body` prose check only inspects `job.body` (not attachment contents).

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_mcp_workflow.py tests/test_workflow.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add arondir/workflow.py tests/test_mcp_workflow.py
git commit -m "feat: add extensible job dispatch, MCP attachments/clarifications, and private MCP review"
```

---

### Task 6: Workflow — `pr_maintenance`, Post-PR Steering, and Guarded `auto_merge`

**Files:**
- Modify: `arondir/workflow.py:1018-1218`
- Test: `tests/test_mcp_workflow.py`

**Interfaces:**
- Consumes: `GitHub.merge_pull`, `Store.is_auto_merge_disarmed`, `arondir.mcp_auth.is_session_revoked` (injected callable or optional `revocation_check(session_id: str) -> bool` on `Workflow`, defaulting to reading `mcp-auth/revoked.json`)
- Produces:
  - `Workflow._maintain(job)` handling both `implementation` (with PR) and `pr_maintenance` jobs:
    - Allows `pull.user.login != self.owner` when `job.meta["work_type"] == "pr_maintenance"` (still rejecting fork PRs and verifying `config["mcp"]["allow_pr_maintenance"]`).
    - On first sighting of a `pr_maintenance` job, seeds `job.local["addressed"]` with all pre-existing top-level PR discussion comment IDs while keeping unresolved inline review threads and `CHANGES_REQUESTED` reviews actionable.
    - Folds pending MCP steering entries (`job.record["mcp"]["steering"]` with `status == "pending"`, including `initial_instruction` from `handoff_pr`) into the maintenance fingerprint and private OpenCode prompt; marks them `status = "applied", applied_sha = sha, applied_at = _now()` after verified push.
    - Tracks `head_observed = {"sha": head, "at": time()}` in `job.local` for the `merge_check_settle_seconds` grace window.
    - Executes guarded `auto_merge` via `_intent(job, "merge", sha=head, method=method)` + `GitHub.merge_pull(...)` only when all 6 spec conditions pass (config `allow_auto_merge`, job `auto_merge` + allowed `merge_method`, `jobs:merge` scope + not revoked + not disarmed in `inbox/pending/`, no pending steering/clarifications, non-draft `CLEAN`/`HAS_HOOKS` + `_reviewable_checks` + `reviewDecision` ok + all checks green, and settle window + `auto_merge_require_checks` satisfied).

- [ ] **Step 1: Add failing tests to `tests/test_mcp_workflow.py` (including Review Focus #2 and #3)**

Add tests covering:
- `test_pr_maintenance_user_authored_pr_ignores_preexisting_discussion_but_fixes_inline_thread`: hands off a PR authored by `"alice"` (not `owner`) that has an old top-level comment from `"alice"` and an unresolved inline review thread from `"bob"`; asserts `"alice"`'s pre-handoff top-level comment is seeded into `addressed` without editing, `"bob"`'s inline thread is fixed, replied to, and resolved, and fork PRs are rejected with a blocker.
- `test_handoff_pr_passive_context_vs_active_initial_instruction`: a green `CLEAN` PR with passive `context` only does NOT run OpenCode; a green `CLEAN` PR with `initial_instruction` DOES run OpenCode, pushes the fix, marks the steering entry `applied` with the new SHA, and only then becomes eligible for `auto_merge`.
- `test_post_pr_steer_job_triggers_maintenance_on_green_pr`: appends a pending steering instruction to an open green PR job; asserts `_maintain()` runs OpenCode with the private steering text (keeping it out of public replies), pushes, and marks it `applied`.
- `test_pr_maintenance_aborts_cleanly_on_concurrent_human_push`: simulates `pull["head"]["sha"]` moving before push; asserts maintenance aborts cleanly without pushing over the human commit.
- `test_auto_merge_settle_window_and_require_checks`: verifies `checks == []` never merges before `merge_check_settle_seconds` elapses; with `auto_merge_require_checks=True`, never merges even after settle window; with `auto_merge_require_checks=False`, merges only after `merge_check_settle_seconds` elapses.
- `test_auto_merge_blocks_when_config_scope_revoked_or_disarmed`: verifies `merge_pull` is NOT called when any of (a) `mcp.allow_auto_merge=False`, (b) `jobs:merge` missing from `granted_scopes`, (c) session revoked, (d) pending `steer(auto_merge=False)` in `inbox/pending/`, or (e) PR is draft.
- `test_auto_merge_succeeds_and_recovers_idempotently_after_crash`: verifies `_intent("merge")` is persisted before `merge_pull`, HTTP 409 clears intent and stays `pr_open`, HTTP 403 blocks cleanly, and a restart after GitHub merged transitions directly to `completed/merged` without calling `merge_pull` twice.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_mcp_workflow.py -k "pr_maintenance or steer or auto_merge or handoff" -v`
Expected: FAIL.

- [ ] **Step 3: Implement `pr_maintenance`, post-PR steering, and guarded `auto_merge` in `arondir/workflow.py`**

Update `Workflow._maintain()` and register `"pr_maintenance"` in `self._handlers`. Add `_try_auto_merge(job, repo, number, pull, head, checks, decision)` and `_recover_merge(job, repo, number, pull)` keeping every gate explicit and ordered. Never mutate GitHub without calling `self._assert_current(job)` right beforehand.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_mcp_workflow.py tests/test_workflow.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add arondir/workflow.py tests/test_mcp_workflow.py
git commit -m "feat: add pr_maintenance, post-PR MCP steering, and guarded auto_merge"
```

---

### Task 7: MCP OAuth 2.1 Provider, Scoped Sessions, Static Tokens, and Revocation

**Files:**
- Create: `arondir/mcp_auth.py`
- Test: `tests/test_mcp_auth.py`

**Interfaces:**
- Consumes: `mcp.server.auth.provider` (`OAuthAuthorizationServerProvider`, `AccessToken`, `AuthorizationCode`, `AuthorizationParams`, `RefreshToken`), `mcp.shared.auth` (`OAuthClientInformationFull`, `OAuthToken`), `arondir.config.MCP_SCOPES`
- Produces (in `arondir/mcp_auth.py`):
  - `class ArondirAccessToken(AccessToken)` (or `session_id` + `session_repos` lookup helper `get_session_context(token: str) -> dict | None`)
  - `class AuthStore`: file-backed atomic storage in `mcp_auth_dir: Path` (mode `0o700`, `fcntl.flock` lock file for concurrent Uvicorn safety) storing SHA-256 hashes of all access/refresh/static tokens, OAuth clients, pending consent requests (10-min TTL + CSRF token), active sessions, and `revoked.json` (read-only safe for worker).
  - `is_session_revoked(mcp_auth_dir: Path, session_id: str) -> bool` — standalone lightweight check used by the worker merge gate.
  - `class ArondirOAuthProvider(OAuthAuthorizationServerProvider)`:
    - `get_client`, `register_client`
    - `authorize(client, params) -> str`: persists pending consent request (requiring PKCE `S256`) and returns `/oauth/consent?request=<id>`
    - `approve_consent(request_id: str, *, csrf_token: str, selected_scopes: list[str], selected_repos: list[str] | None, max_scopes: list[str], allow_auto_merge: bool) -> str` — validates CSRF, TTL, and intersects `selected_scopes` with server ceiling (`allow_auto_merge=False` strips `jobs:merge`), issues authorization code, returns client `redirect_uri` with `code` and `state`.
    - `deny_consent(request_id: str, *, csrf_token: str) -> str` — returns `redirect_uri` with `error=access_denied` and `state`.
    - `load_authorization_code`, `exchange_authorization_code` (1h opaque access token + 30d rotating refresh token), `load_refresh_token`, `exchange_refresh_token` (rotates & invalidates old refresh token), `load_access_token` (validates both OAuth and static tokens, rejects expired/revoked), `revoke_token`.
    - Static token helpers: `create_static_token(label: str, scopes: list[str], repos: list[str] | None, *, max_scopes: list[str], allow_auto_merge: bool) -> dict` (returns plaintext token once + session metadata), `list_sessions() -> list[dict]`, `revoke_session(session_id: str) -> bool`.

- [ ] **Step 1: Write failing tests in `tests/test_mcp_auth.py` (including Review Focus #5 auth cases)**

Write tests covering:
- `test_oauth_pkce_consent_scope_narrowing_and_refresh_rotation`: registers client, calls `authorize()` -> gets `/oauth/consent?request=...`, approves with `["jobs:read", "jobs:submit"]` (omitting `jobs:merge`), exchanges code for access + refresh token, verifies `load_access_token` returns narrowed scopes, verifies raw tokens are NEVER written in plaintext inside `mcp_auth_dir`, rotates refresh token, and verifies old refresh token is rejected.
- `test_consent_rejects_bad_csrf_expired_request_and_disallowed_merge`: verifies `approve_consent` rejects wrong CSRF token, expired nonce, and strips/rejects `jobs:merge` when `allow_auto_merge=False`.
- `test_static_token_and_session_revocation_updates_worker_revoked_list`: mints static token with `jobs:merge`, validates via `load_access_token`, revokes via `revoke_session(session_id)`, asserts `load_access_token` returns `None` immediately AND `is_session_revoked(mcp_auth_dir, session_id)` returns `True`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_mcp_auth.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'arondir.mcp_auth'`).

- [ ] **Step 3: Implement `arondir/mcp_auth.py`**

Implement `AuthStore`, `is_session_revoked`, and `ArondirOAuthProvider` against the installed `mcp.server.auth.provider` interfaces. Use `secrets.token_urlsafe(32)` for tokens/codes/nonces/CSRF, `hashlib.sha256` + `hmac.compare_digest` for verification, and atomic JSON writes guarded by `mcp-auth/.lock`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_mcp_auth.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add arondir/mcp_auth.py tests/test_mcp_auth.py
git commit -m "feat: add MCP OAuth 2.1 provider, scoped consent store, static tokens, and revocation"
```

---

### Task 8: Core `FastMCP` Tool Server and Local `stdio` Transport

**Files:**
- Create: `arondir/mcp_server.py`
- Test: `tests/test_mcp_server.py`

**Interfaces:**
- Consumes: `arondir.inbox.InboxClient`, `arondir.mcp_auth.ArondirOAuthProvider`, `mcp.server.fastmcp.FastMCP`, `mcp.server.auth.middleware.auth_context.get_access_token`
- Produces (in `arondir/mcp_server.py`):
  - `create_mcp_server(*, inbox: InboxClient, auth_provider: ArondirOAuthProvider | None = None, public_url: str | None = None, fixed_session: dict | None = None) -> FastMCP`
    - When `auth_provider` + `public_url` are given, configures `FastMCP` with `auth_server_provider=auth_provider` and `auth=AuthSettings(issuer_url=..., resource_server_url=..., required_scopes=["jobs:read"], client_registration_options=..., revocation_options=...)`.
    - When `fixed_session` is given (used by `stdio` mode), resolves session `{session_id, scopes, repos}` from `fixed_session` instead of HTTP bearer context.
    - Registers all 11 tools with exact spec names and scope enforcement: `arondir_capabilities`, `submit_implementation`, `handoff_pr`, `submit_review`, `submit_job`, `list_jobs`, `get_job`, `get_job_logs`, `answer_clarification`, `steer_job`, `cancel_job`.
  - `run_stdio(config: dict, *, scopes: list[str], repos: list[str] | None = None) -> None` — runs `mcp.run(transport="stdio")` with `fixed_session`.

- [ ] **Step 1: Write failing tests in `tests/test_mcp_server.py` (including Review Focus #2 MCP-layer cases)**

Write tests (invoking `FastMCP` tools directly / via in-memory session) covering:
- `test_all_eleven_tools_registered_and_capabilities_intersected`: asserts exact 11 tool names exist; `arondir_capabilities` returns session scopes intersected with server `capabilities.json`, `worker_busy`, `auto_merge_available`, and `supported_job_types`.
- `test_scope_enforcement_blocks_submit_steer_and_auto_merge_escalation`: with `scopes=["jobs:read"]`, calling `submit_implementation` / `handoff_pr` / `steer_job` / `cancel_job` fails cleanly with scope error; with `scopes=["jobs:read", "jobs:submit", "jobs:steer"]` (no `jobs:merge`), `submit_implementation(..., auto_merge=True)`, `handoff_pr(..., auto_merge=True)`, and `steer_job(..., auto_merge=True)` all fail cleanly without writing to `inbox/pending/`.
- `test_session_repo_restriction_enforced_on_submit_and_list`: session restricted to `["example/allowed"]` rejects `submit_implementation(target_repo="example/other")` and filters `list_jobs` to `"example/allowed"`.
- `test_submit_handoff_review_generic_and_lifecycle_roundtrip`: exercises `submit_implementation` (with attachments), `handoff_pr` (with `context` + `initial_instruction`), `submit_review`, `submit_job(job_type="autoresearch", ...)`, `list_jobs`, `get_job`, `get_job_logs`, `answer_clarification`, `steer_job`, and `cancel_job`, verifying immediate queued visibility in `get_job` before worker ingestion.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_mcp_server.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'arondir.mcp_server'`).

- [ ] **Step 3: Implement `arondir/mcp_server.py`**

Implement `create_mcp_server()` and `run_stdio()`. Resolve effective session context (`session_id`, `scopes`, `repos`) from `get_access_token()` (HTTP) or `fixed_session` (`stdio`). Validate required scopes, session repo restriction, `capabilities.json` policy (`allow_auto_merge`, `allowed_repos`), and canonical GitHub URLs (`pr_url`, `source_issue_url`) before writing to `InboxClient`. Never include stack traces or local filesystem paths in tool error messages.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_mcp_server.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add arondir/mcp_server.py tests/test_mcp_server.py
git commit -m "feat: add FastMCP tool server and local stdio transport"
```

---

### Task 9: Unified Credential-Free Web + Streamable HTTP ASGI Server & Consent/Sessions UI

**Files:**
- Create: `arondir/web.py`
- Modify: `arondir/dashboard.py:12-35` (export shared `STYLE` / `escape` cleanly if needed; preserve `render()` and `main()` backward compatibility)
- Test: `tests/test_web.py`

**Interfaces:**
- Consumes: `arondir.dashboard.render`, `arondir.inbox.InboxClient`, `arondir.mcp_auth.ArondirOAuthProvider`, `arondir.mcp_server.create_mcp_server`
- Produces (in `arondir/web.py`):
  - `create_app(*, logs_dir: Path, public_state_dir: Path | None = None, inbox_dir: Path | None = None, mcp_auth_dir: Path | None = None, mcp_enabled: bool = False, public_url: str | None = None, admin_password: str | None = None) -> Starlette`
    - Always serves: `GET /healthz` (unauthenticated `200 OK` JSON `{"ok": true}`), `GET /`, `GET /runs/{run_id}`, `GET /logo.png` (preserving existing CSP and `Cache-Control: no-store`).
    - When `admin_password` is set: `GET/POST /login`, `POST /logout` with HMAC-signed `HttpOnly; SameSite=Lax` cookie guarding browser HTML routes (`/`, `/runs/*`, `/oauth/consent`, `/mcp/sessions`) while NEVER gating `/healthz`, `/.well-known/*`, `/register`, `/token`, `/revoke`, or `/mcp`.
    - When `mcp_enabled=True`: mounts `FastMCP.streamable_http_app()` (passing its lifespan to the parent Starlette app and NOT wrapping with `BaseHTTPMiddleware`!), OAuth 2.1 routes (`/.well-known/oauth-protected-resource`, `/.well-known/oauth-authorization-server`, `/register`, `/authorize`, `/token`, `/revoke`), interactive `GET/POST /oauth/consent` (with scope checkboxes, `jobs:merge` unchecked and highlighted by default, optional repo filter, CSRF token), and `GET/POST /mcp/sessions` (list sessions, create static scoped token, revoke session).
  - CLI entrypoint `python -m arondir.web --logs ... --public-state ... --inbox ... --mcp-auth ... --bind 0.0.0.0 --port 8765` (reading `ARONDIR_MCP_ENABLED`, `ARONDIR_MCP_PUBLIC_URL`, `ARONDIR_ADMIN_PASSWORD` from env).

- [ ] **Step 1: Write failing tests in `tests/test_web.py` (including Review Focus #5 HTTP/ASGI cases)**

Use `starlette.testclient.TestClient` to test:
- `test_dashboard_routes_and_healthz_preserved`: `GET /`, `GET /runs/<id>`, `GET /logo.png`, `GET /healthz` return `200`; CSP header preserved.
- `test_admin_password_gates_browser_routes_not_healthz_or_mcp_metadata`: with `admin_password="secret"`, `GET /` and `GET /mcp/sessions` redirect to `/login`, `GET /healthz` returns `200`, `GET /.well-known/oauth-authorization-server` returns `200`, and `POST /mcp` without Bearer token returns `401` with `WWW-Authenticate` header (not a login redirect).
- `test_full_oauth_pkce_consent_and_streamable_http_mcp_call`: performs Dynamic Client Registration (`POST /register`), `GET /authorize` (PKCE S256) -> follows redirect to `/oauth/consent`, verifies `jobs:merge` checkbox is unchecked in rendered HTML, submits `POST /oauth/consent` with valid CSRF + `jobs:read,jobs:submit`, exchanges `POST /token` for Bearer token, calls Streamable HTTP `/mcp` `initialize` + `tools/call` (`arondir_capabilities`, `submit_implementation`), verifies `200` and job created in `inbox/pending/`.
- `test_consent_post_rejects_missing_or_invalid_csrf`: submits `POST /oauth/consent` without valid CSRF token and asserts `400`/`403` and no authorization code issued.
- `test_sessions_ui_creates_and_revokes_static_token`: creates static token via `POST /mcp/sessions`, verifies `/mcp` accepts it, revokes it via `POST /mcp/sessions`, verifies `/mcp` immediately returns `401`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_web.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'arondir.web'`).

- [ ] **Step 3: Implement `arondir/web.py`**

Build the Starlette app cleanly (wiring `mcp.session_manager.run()` inside the parent Starlette `lifespan` context manager so Streamable HTTP works cleanly without `BaseHTTPMiddleware`). Ensure `GET /` includes a clean header link to `/mcp/sessions` when MCP is enabled. Verify `uvicorn` runs with `--proxy-headers` disabled/safe for Tailscale direct access and `public_url` drives OAuth metadata URLs.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_web.py tests/test_dashboard.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add arondir/web.py arondir/dashboard.py tests/test_web.py
git commit -m "feat: add unified credential-free ASGI web + Streamable HTTP MCP server with OAuth consent UI"
```

---

### Task 10: CLI Subcommands (`serve`, `mcp`, `mcp-token`), Container Entrypoint, and Nori Deployment

**Files:**
- Modify: `arondir/cli.py:131-233`
- Modify: `deploy/container-entrypoint`
- Modify: `deploy/nori-deploy.sh:117-140`
- Modify: `Dockerfile`
- Modify: `deploy/README.md`
- Test: `tests/test_cli.py`
- Test: `tests/test_delivery.py`

**Interfaces:**
- Consumes: `arondir.inbox.InboxWorker`, `arondir.mcp_auth.AuthStore`, `arondir.mcp_server.run_stdio`, `arondir.web`
- Produces:
  - CLI subcommands in `arondir/cli.py`:
    - `arondir serve [--poll-seconds N] [--inbox-interval 2]` — writes `public-state/capabilities.json` on startup, loops checking `inbox/pending/` every 2s for immediate `inbox_only` run/monitor passes, runs active-MCP monitor pass every `config["mcp"]["monitor_interval_seconds"]`, and runs full `run` + `monitor` on `ARONDIR_POLL_SECONDS` (default 600s); updates `worker_busy` around active passes and handles `SIGTERM`/`SIGINT` cleanly.
    - `arondir mcp [--scopes jobs:read,jobs:submit,jobs:steer] [--repos owner/repo,...]` — runs `stdio` MCP server (default scopes exclude `jobs:merge`).
    - `arondir mcp-token {create,list,revoke}` — CLI management of static scoped tokens in `<data_dir>/mcp-auth`.
  - Updated `deploy/container-entrypoint` invoking `exec arondir serve` after preflight.
  - Updated `deploy/nori-deploy.sh` creating `logs`, `inbox`, `public-state`, `mcp-auth` on `${SERVICE}-state`, mounting only those 4 subpaths into `${SERVICE}-dashboard` (ro for `logs` & `public-state`, rw for `inbox` & `mcp-auth`), passing ONLY explicit `-e ARONDIR_MCP_ENABLED`, `-e ARONDIR_MCP_PUBLIC_URL`, `-e ARONDIR_ADMIN_PASSWORD` (NEVER `--env-file "$ENV_FILE"`), running `python -m arondir.web`, and probing `/healthz`.
  - Verified `Dockerfile` base Python image builds cleanly with `mcp` SDK wheels (`python:3.14-slim-trixie` or `3.15-slim-trixie` depending on verified wheel availability).

- [ ] **Step 1: Write failing tests in `tests/test_cli.py` and `tests/test_delivery.py`**

Add tests in `tests/test_cli.py`:
- `test_cli_mcp_token_create_list_revoke`: runs `cli.main(["--config", cfg, "mcp-token", "create", "--label", "ci", "--scopes", "jobs:read,jobs:submit"])`, verifies token printed, listed, and revoked cleanly; verifies requesting `jobs:merge` when `allow_auto_merge=false` exits non-zero.
- `test_cli_mcp_stdio_defaults_exclude_merge`: patches `run_stdio` and verifies `cli.main(["--config", cfg, "mcp"])` passes `scopes=["jobs:read", "jobs:submit", "jobs:steer"]` (no `jobs:merge`).
- `test_cli_serve_writes_capabilities_and_wakes_on_inbox`: runs one bounded iteration of `serve` (via stop callback/signal) with a pending inbox command and verifies `public-state/capabilities.json` is written and inbox pass runs without waiting for `poll_seconds`.

Add assertions in `tests/test_delivery.py` (inspecting existing deployment tests first so we match style):
- Verify `deploy/nori-deploy.sh` mounts `logs` (ro), `public-state` (ro), `inbox` (rw), `mcp-auth` (rw) into `${SERVICE}-dashboard`, NEVER passes `--env-file` to `${SERVICE}-dashboard`, launches `-m arondir.web`, and probes `/healthz`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_cli.py tests/test_delivery.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement CLI subcommands, `container-entrypoint`, `nori-deploy.sh`, `Dockerfile` check, and `deploy/README.md` docs**

Implement `serve`, `mcp`, and `mcp-token` in `arondir/cli.py`. Update `deploy/container-entrypoint`, `deploy/nori-deploy.sh`, and `deploy/README.md` (documenting Tailscale MCP setup, disabling Nori browser cookie auth when MCP is enabled, setting `ARONDIR_MCP_ENABLED=true`, `ARONDIR_MCP_PUBLIC_URL`, and optional `ARONDIR_ADMIN_PASSWORD`). Check whether `pip wheel` / `mcp` resolves wheels for `Dockerfile`'s Python base image (switch `Dockerfile` from `python:3.15-slim-trixie` to `python:3.14-slim-trixie` if `pydantic-core` has no prebuilt 3.15 wheels, keeping `pip install --no-index` reproducible).

- [ ] **Step 4: Run full test suite**

Run: `uv run pytest -v`
Expected: ALL tests pass (existing 118+ tests and all new MCP, auth, inbox, workflow, web, CLI, and delivery tests).

- [ ] **Step 5: Commit**

```bash
git add arondir/cli.py deploy/container-entrypoint deploy/nori-deploy.sh Dockerfile deploy/README.md tests/test_cli.py tests/test_delivery.py
git commit -m "feat: add serve/mcp/mcp-token CLI commands and Nori web+MCP deployment"
```

---

## Self-Review Notes (Completed)

- **Spec coverage:** Every spec section maps to a task: `[mcp]` config (Task 1), volume-subpath `inbox/` + `public-state/` + attachments + idempotency (Task 2), `Store` ingestion + MCP-only projections + mid-pass `_assert_current()` guard (Task 3), bubblewrap `/attachments` ro-bind + `GitHub.merge_pull` (Task 4), extensible handler dispatch + MCP implementation (`source_issue_url`, MCP-only clarifications, prototype leak exemption) + private/published MCP review (Task 5), `pr_maintenance` (non-owner PRs, pre-handoff comment seeding, passive `context` vs active `initial_instruction`) + post-PR steering + 6-condition guarded `auto_merge` (Task 6), OAuth 2.1 PKCE + consent + static tokens + revocation (Task 7), 11 `FastMCP` tools + `stdio` (Task 8), credential-free Starlette/Uvicorn web + `/mcp` + `/oauth/consent` + `/mcp/sessions` + `/healthz` + optional admin login (Task 9), `serve`/`mcp`/`mcp-token` CLI + `container-entrypoint` + `nori-deploy.sh` + `Dockerfile` + docs (Task 10).
- **Type & name consistency:** Verified `MCP_SCOPES`, `MERGE_METHODS`, `InboxClient`, `InboxWorker`, `PR_MAINTENANCE`, `is_session_revoked`, `ArondirOAuthProvider`, `create_mcp_server`, `run_stdio`, `create_app`, `GitHub.merge_pull`, and `Harness.ask(..., attachments=...)` match across all tasks.
- **Review Focus:** All 5 high-risk failure modes are explicitly pinned to tests in Tasks 2, 3, 6, 7, 8, and 9.
