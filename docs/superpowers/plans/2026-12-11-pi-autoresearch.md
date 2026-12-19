# Pi-Autoresearch Support Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add first-class `davebcn87/pi-autoresearch` support to Arondir so operators can spawn, track, cancel, and review autonomous optimization runs via the web dashboard, CLI, and Git specs queue.

**Architecture:** Arondir gains `work_type: autoresearch` backed by a new `PiHarness` that drives `pi --mode rpc -e <extension_path>` inside Arondir's networkless `bwrap` sandbox using the existing `_model_socket` loopback relay and a disposable remote-free local `.git` repository in `work/`. The Nori two-container security split is preserved via narrow shared volume subpaths (`inbox/` RW, `autoresearch-state/` RO, `meta/` RO, `logs/` RO) powering zero-JS CSRF-protected HTML forms and a secret-free JSON API in `arondir/dashboard.py`.

**Tech Stack:** Python 3.11+ stdlib, PyYAML (no new Python runtime dependencies), Bubblewrap (`bwrap`), Git, GitHub CLI (`gh`), pinned Node.js + `pi` + `davebcn87/pi-autoresearch` in Docker.

**Spec:** `docs/superpowers/specs/2026-12-11-pi-autoresearch-design.md`

## Global Constraints

- Python runtime dependencies stay limited to Python 3.11+ stdlib and `PyYAML>=6.0.1,<7`.
- `pi` and all benchmark/verification commands run inside `bwrap --unshare-all --unshare-user --disable-userns` with no external network and model traffic restricted to `_model_socket` (`http://127.0.0.1:18491/v1`).
- Authenticated Git (`TargetGit.control`) and `gh` remain exclusively in the Python controller; OpenCode and verification sandboxes continue masking `/workspace/.git` unconditionally.
- Dashboard container keeps `--read-only` rootfs, `--cap-drop ALL`, `no-new-privileges`, zero secrets (`GH_TOKEN`, env files, API keys), and strict CSP (`default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'`).
- Every GitHub push/PR write persists `_intent` before contacting GitHub and validates PR title, PR body, and diff with both `_public()` and `_private_content()`.
- All JSON/state/inbox file writes use atomic write-fsync-replace with mode `0600` inside mode `0700` directories; symlinked state/inbox entries are rejected.
- Default config ceilings: `default_max_iterations = 25`, `max_iterations_limit = 100`, `default_max_minutes = 60`, `max_minutes_limit = 480`, `default_open_pr = true`, `notify_on_complete = true`.

## Review Focus

1. **Dirty working tree / `.auto/` leakage after timeout, cancel, or restart:** Resetting `work/` to the best `keep` commit SHA must discard partial uncommitted edits and strip `.git`, `.auto/`, and `.pi*` before staging into `TargetGit.control` (tested in Task 2 & Task 4).
2. **Partial or malformed lines written concurrently to `.auto/log.jsonl` (or legacy `autoresearch.jsonl`):** Truncated trailing lines and records missing optional fields must be skipped cleanly without losing prior kept experiments or crashing state projection (tested in Task 1).
3. **CSRF, cross-origin, oversized-body, allowlist, and symlink/traversal attacks on dashboard write routes:** Cross-origin or tokenless form POSTs, non-JSON `POST /api/autoresearch/*`, >64 KiB bodies, disallowed repos, out-of-range limits, and symlinked inbox/state files must be rejected with `400`/`403`/`413` and zero files written (tested in Task 6).
4. **Public PR privacy leakage:** Private paths, tokens, copied spec prose (`>=70` chars / `>=10` words from `job.body`), or raw verification shell commands must never be published in PR title/body/diff (tested in Task 4).
5. **Cancelled or failed post-launch runs looping or opening a PR:** Mid-run cancellation must finish as terminal `cancelled` without opening a PR even if improvements were kept; post-launch harness/verification failures must finish as terminal `failed` without entering the 15-minute `technical_failure` auto-retry loop (tested in Task 3, Task 4, Task 5).

## File Structure

- Create: `arondir/autoresearch_store.py` — Shared `inbox/`, `autoresearch-state/`, and `meta/allowed-repos.json` contract, payload validation/clamping, atomic file helpers, `.auto/log.jsonl` parser, metric summary calculator, retention pruning.
- Create: `arondir/pi_harness.py` — Sandboxed `pi --mode rpc -e <extension_path>` runner with `_model_socket` relay, generated `models.json`, writable disposable `/workspace/.git`, live experiment log tailing, `max_minutes` deadline, and graceful abort/cancel handling.
- Modify: `arondir/config.py` — Optional `[autoresearch]` table defaults and validation.
- Modify: `arondir/targetgit.py` — Disposable local `.git` init/reset helpers and clean extraction into `controller/` stripping `.git`/`.auto`/`.pi*`.
- Modify: `arondir/coordination.py` — `AUTORESEARCH` work type, frontmatter validation, inbox job claiming & priority ordering, terminal `failed`/`cancelled` handling for autoresearch, `monitor_jobs()` for `pr_open` autoresearch PRs.
- Modify: `arondir/workflow.py` — Autoresearch eligibility, fail-fast check resolution, `_autoresearch()` execution + finalize-on-restart recovery, verification gate, privacy-safe PR title/body + intent recovery, merge/close-only `_monitor_autoresearch_pr()`.
- Modify: `arondir/telemetry.py` & `arondir/email_template.py` — Parchment-styled `"completed"` email report for finished autoresearch jobs.
- Modify: `arondir/cli.py` — `arondir autoresearch` CLI (`submit`/`--now`/`status`/`cancel`), `meta/allowed-repos.json` refresh, terminal failure handling in `process_job`, completion notifications.
- Modify: `arondir/dashboard.py` — Optional `--state`, `--meta`, `--inbox` args; Activity/Autoresearch nav; zero-JS HTML views + CSRF-protected form POSTs; secret-free `/api/autoresearch/*` JSON API; inline SVG metric sparkline.
- Modify: `Dockerfile`, `deploy/container-entrypoint`, `deploy/nori-deploy.sh`, `.github/workflows/test.yml`, `config.example.toml`, `README.md`, `deploy/README.md` — Pinned Node + `pi` + `pi-autoresearch` under `/opt/pi/`, 5s inbox wakeup, Nori subpath mounts, CI `ARONDIR_REQUIRE_PI_TESTS=1` smoke test, docs.
- Create: `tests/test_autoresearch_store.py`, `tests/test_pi_harness.py`, `tests/test_autoresearch_workflow.py`
- Modify: `tests/test_coordination.py`, `tests/test_cli.py`, `tests/test_dashboard.py`, `tests/test_telemetry.py`

---

### Task 1: Autoresearch Configuration and Shared Volume Store

**Files:**
- Modify: `arondir/config.py:50-88`
- Create: `arondir/autoresearch_store.py`
- Test: `tests/test_autoresearch_store.py`

**Interfaces:**
- Consumes: `arondir.config.REPO_NAME`, `arondir.config.load(path: Path) -> dict`
- Produces:
  - `config["autoresearch"]` dict with keys: `enabled: bool`, `pi_bin: str | None`, `extension_path: str | None`, `default_max_iterations: int`, `max_iterations_limit: int`, `default_max_minutes: int`, `max_minutes_limit: int`, `default_open_pr: bool`, `notify_on_complete: bool`
  - `JOB_ID_RE = re.compile(r"[0-9a-f]{32}")`
  - `write_meta(data_dir: Path, config: dict) -> Path` (atomically writes `meta/allowed-repos.json`)
  - `read_meta(meta_dir: Path) -> dict`
  - `validate_submission(payload: dict, meta: dict) -> dict` (validates repo against `allowed_repos`, branch ref syntax, non-empty goal <= 32 KiB, clamps/rejects `max_iterations` and `max_minutes` against ceilings, validates optional `public_title`, `open_pr`, `measure_cmd`, `checks_cmd`, `metric_name`, `metric_unit`, `metric_direction`)
  - `enqueue_job(inbox_dir: Path, payload: dict, meta: dict) -> dict` (returns `{job_id, ...}` written atomically to `inbox/job-<job_id>.json`)
  - `request_cancel(inbox_dir: Path, job_id: str) -> Path` (writes atomic `inbox/cancel-<job_id>.json`)
  - `is_cancelled(inbox_dir: Path, job_id: str) -> bool`
  - `list_inbox_jobs(inbox_dir: Path) -> list[dict]`
  - `consume_inbox_job(inbox_dir: Path, job_id: str) -> dict | None`
  - `parse_experiment_log(work_dir: Path) -> dict` (reads `.auto/log.jsonl` with fallback `autoresearch.jsonl`; returns `{experiments: list[dict], metric: dict, kept_count: int, discarded_count: int, crashed_count: int, best_commit: str | None}`)
  - `write_state(state_dir: Path, job_id: str, snapshot: dict) -> Path`
  - `read_state(state_dir: Path, job_id: str) -> dict | None`
  - `list_states(state_dir: Path, limit: int = 50) -> list[dict]`
  - `prune_states(state_dir: Path, retention_days: int) -> int`

- [ ] **Step 1: Write failing tests for `[autoresearch]` config loading and `autoresearch_store.py`**

Create `tests/test_autoresearch_store.py` with tests:
- `test_config_autoresearch_defaults_and_validation`: asserts omitting `[autoresearch]` populates the exact spec defaults (`enabled=True`, `default_max_iterations=25`, `max_iterations_limit=100`, `default_max_minutes=60`, `max_minutes_limit=480`, `default_open_pr=True`, `notify_on_complete=True`), and invalid combinations (`default_max_iterations > max_iterations_limit`, non-bool `enabled`, `max_minutes_limit < 1`, non-string `pi_bin`) raise `ValueError`.
- `test_meta_and_inbox_submission_validation`: writes `meta/allowed-repos.json` via `write_meta`, enqueues a valid job via `enqueue_job`, asserts `inbox/job-<id>.json` has mode `0o600`, rejects disallowed repos, rejects `max_iterations > max_iterations_limit`, rejects invalid `base_branch` (like `../bad` or `-flag`), rejects empty goal, rejects invalid `metric_direction`, and tests `request_cancel` / `is_cancelled` / `consume_inbox_job` rejecting non-hex `job_id` or symlinks.
- `test_parse_experiment_log_handles_auto_legacy_partial_and_directions`: tests both `.auto/log.jsonl` and fallback `autoresearch.jsonl` with `lower` and `higher` metric directions, trailing truncated JSON line, missing optional fields, and mixed `keep`/`discard`/`crash` statuses; asserts `baseline`, `best`, `delta_pct`, counts, and `best_commit` pick the best kept commit rather than a discarded or crashed entry.
- `test_state_snapshot_roundtrip_symlink_rejection_and_pruning`: writes/lists/reads state snapshots, rejects symlinked state files, and verifies `prune_states` removes files older than `retention_days` while keeping active `researching`/`queued` jobs.

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run pytest tests/test_autoresearch_store.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'arondir.autoresearch_store'`)

- [ ] **Step 3: Implement `[autoresearch]` validation in `arondir/config.py`**

Extend `load(path: Path) -> dict` in `arondir/config.py` to parse and validate the optional `[autoresearch]` table with defaults from Global Constraints, ensuring `1 <= default_max_iterations <= max_iterations_limit` and `1 <= default_max_minutes <= max_minutes_limit`, optional non-empty string `pi_bin` and `extension_path`, and boolean `enabled`, `default_open_pr`, `notify_on_complete`.

- [ ] **Step 4: Implement `arondir/autoresearch_store.py`**

Implement the produced interfaces using atomic write-fsync-replace (`tempfile.NamedTemporaryFile` in target dir + `os.chmod(0o600)` + `os.fsync` + `os.replace` + directory `fsync`), strict `JOB_ID_RE` checks, symlink rejection on every read/write, and tolerant JSONL parsing (skipping incomplete trailing lines without newline or malformed JSON, reading `.auto/log.jsonl` first and falling back to `autoresearch.jsonl`). Normalize common `pi-autoresearch` record shapes (`status`/`verdict`, `metric`/`metrics`, `commit`/`sha`, `description`/`summary`, `duration_ms`/`duration`, `direction`/`higher_is_better`).

- [ ] **Step 5: Run tests to verify they pass**

Run: `uv run pytest tests/test_autoresearch_store.py -v`
Expected: PASS

- [ ] **Step 6: Commit**

```bash
git add arondir/config.py arondir/autoresearch_store.py tests/test_autoresearch_store.py
git commit -m "feat: add autoresearch config and volume store contract"
```

---

### Task 2: Disposable Workspace Git and `PiHarness`

**Files:**
- Modify: `arondir/targetgit.py:102-150`
- Modify: `arondir/harness.py:489-570` (only if refactoring shared sandbox helpers; keep OpenCode & verification `.git` masking untouched)
- Create: `arondir/pi_harness.py`
- Test: `tests/test_pi_harness.py`

**Interfaces:**
- Consumes: `arondir.harness._endpoint`, `arondir.harness._model_socket`, `arondir.harness._LAUNCH`, `arondir.harness.Harness`, `arondir.harness.HarnessError`, `arondir.autoresearch_store.parse_experiment_log`
- Produces:
  - `TargetGit.init_disposable_git(baseline_message: str = "Arondir autoresearch baseline") -> str` (initializes remote-free, hook-free local `.git` inside `self.work`, appends `.auto/` and `.pi-session/` to `work/.git/info/exclude`, commits clean tree, returns baseline SHA)
  - `TargetGit.reset_work_commit(sha: str) -> None` (runs `git reset --hard <sha>` + `git clean -ffdx -e .auto` inside `self.work` using remote-free/hook-free git flags, discarding uncommitted dirty edits while keeping `.auto/` readable)
  - `TargetGit.stage_autoresearch() -> bytes` (copies `self.work` into `self.control` skipping top-level `.git`, `.auto`, and `.pi*` runtime dirs/files while still rejecting any nested `.git` beneath root or escaping symlinks, stages with `git add --all -- .`, and returns cached binary diff)
  - `PiRunResult` dataclass: `stop_reason: str` (`completed` | `max_iterations` | `timeout` | `cancelled` | `error`), `exit_status: int | None`, `best_commit: str | None`, `log: dict`, `error_detail: str`
  - `PiHarness(config: dict, harness: Harness, emit: Callable)`
  - `PiHarness.run(checkout: Path, prompt: str, *, max_iterations: int, max_minutes: int, runtime: Path | None = None, on_progress: Callable[[dict], None] | None = None, is_cancelled: Callable[[], bool] | None = None) -> PiRunResult`

- [ ] **Step 1: Write failing tests for disposable Git and `PiHarness`**

Create `tests/test_pi_harness.py` with tests:
- `test_disposable_git_isolation_reset_and_clean_stage`: creates a `TargetGit` repo, prepares `work`, calls `init_disposable_git()`, asserts `work/.git` has zero remotes and `core.hooksPath=/dev/null`, creates a kept commit + an uncommitted dirty file + `.auto/log.jsonl` + `.pi-session/state`, calls `reset_work_commit(kept_sha)`, asserts dirty file is gone while `.auto/log.jsonl` survives, calls `stage_autoresearch()`, asserts `control` receives only the kept change and zero `.auto/` or `.pi*` files; also asserts nested `sub/.git` raises `TargetGitError`.
- `test_pi_harness_rpc_loop_live_progress_and_sandbox_isolation`: requires `bwrap` (skips cleanly unless `ARONDIR_REQUIRE_SANDBOX_TESTS=1`), runs a fake `pi` executable script inside `PiHarness.run(...)` verifying:
  - `/workspace/.git` is writable (fake `pi` commits a kept change and appends to `.auto/log.jsonl`)
  - `$HOME/.pi/agent/models.json` points `arondir` provider at `http://127.0.0.1:18491/v1` with `api: "openai-completions"` and the configured model ID
  - `.auto/config.json` is pre-seeded with `{"maxIterations": max_iterations}`
  - fake `pi` receives the `/autoresearch ...` RPC command on stdin and can hit `http://127.0.0.1:18491/v1/chat/completions` through `_model_socket`
  - `on_progress` callback fires with parsed experiment progress while running
  - `_project_mounts(runtime)` is mounted read-only when `runtime` is provided, and no external network is reachable
- `test_pi_harness_graceful_cancel_and_timeout_preserve_kept_commit`: tests both `is_cancelled` returning `True` mid-run (sends RPC abort, returns `stop_reason="cancelled"` with `best_commit`) and `max_minutes` deadline expiry (using a small overrideable deadline/clock in test, sends RPC abort, returns `stop_reason="timeout"` with `best_commit`), plus non-zero exit returning `stop_reason="error"`.
- `test_pi_harness_missing_binary_raises_harness_error`: asserts clear `HarnessError` when `pi_bin` or `extension_path` is missing.

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run pytest tests/test_pi_harness.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'arondir.pi_harness'`)

- [ ] **Step 3: Implement disposable Git methods in `arondir/targetgit.py`**

Add `init_disposable_git`, `reset_work_commit`, and `stage_autoresearch` to `TargetGit`. Reuse `TargetGit.git(..., cwd=self.work)` with `GIT_CONFIG_GLOBAL=/dev/null`, `core.hooksPath=/dev/null`, `protocol.allow=never`, no credential helper for `work` operations, and validate symlinks / nested `.git` outside top-level root identically to `transfer()`. Ensure existing `transfer()` and `stage()` behavior for OpenCode/implementation jobs is completely unchanged.

- [ ] **Step 4: Implement `arondir/pi_harness.py`**

Implement `PiRunResult` and `PiHarness`:
- Resolve `pi_bin` (`config["autoresearch"]["pi_bin"]` → `/opt/pi/bin/pi` if present → `shutil.which("pi")`) and `extension_path` (`config["autoresearch"]["extension_path"]` → `/opt/pi/pi-autoresearch` if present). Validate both exist and contain no special files/sockets.
- Pre-seed `checkout/.auto/config.json` with `{"maxIterations": max_iterations}` and ensure `.auto/` is in `checkout/.git/info/exclude`.
- Generate `models.json` in a private temporary dir, bind it read-only to `/home/sandbox/.pi/agent/models.json`, bind `/opt/pi` (or resolved `pi` runtime root + `extension_path`) read-only, and launch `bwrap` **without** masking `/workspace/.git` (while keeping `--unshare-all --unshare-user --disable-userns --die-with-parent --new-session --clearenv`, `toolchains`, and optional `harness._project_mounts(runtime)`).
- Start `_model_socket(sock_path, endpoint, model, deadline_seconds)` and launch `pi --mode rpc --no-session --provider arondir --model <model> -e <extension_path>` via `_LAUNCH`.
- Send initial RPC prompt message `{"type": "prompt", "message": "/autoresearch " + prompt}\n` on stdin (flush, keep stdin open for abort).
- Loop with `selectors` (2s poll tick): parse stdout JSONL `AgentSessionEvent`s into sanitized `emit("pi_event", ...)` records; tail `parse_experiment_log(checkout)` whenever mtime/size changes and invoke `on_progress`; check `is_cancelled()` and wall-clock deadline (`max_minutes * 60`); on cancel or timeout send `{"type": "abort"}\n` + close stdin, wait up to 30s (`grace_seconds`, injectable for tests) before `SIGKILL`ing process group.
- Return `PiRunResult` with final `parse_experiment_log(checkout)` and `best_commit`.

- [ ] **Step 5: Run tests to verify they pass**

Run: `ARONDIR_REQUIRE_SANDBOX_TESTS=1 uv run pytest tests/test_pi_harness.py -v`
Expected: PASS

- [ ] **Step 6: Commit**

```bash
git add arondir/targetgit.py arondir/pi_harness.py tests/test_pi_harness.py
git commit -m "feat: add disposable workspace git and sandboxed PiHarness"
```

---

### Task 3: Coordination, Frontmatter Validation, and Inbox Claiming

**Files:**
- Modify: `arondir/coordination.py:21-40,326-404,466-564,677-722,786-828`
- Test: `tests/test_coordination.py`

**Interfaces:**
- Consumes: `arondir.autoresearch_store.list_inbox_jobs`, `arondir.autoresearch_store.consume_inbox_job`, `arondir.autoresearch_store.write_meta`
- Produces:
  - `AUTORESEARCH = "autoresearch"` in `WORK_TYPES`
  - `Store.next_job(...)` checks: (1) already-claimed runnable local inbox/autoresearch jobs, (2) pending `inbox/job-*.json` jobs claimed into `assignments/<key>.json` (with `job.source = "inbox"`, `job.meta["job_id"] = <32-hex>`), (3) existing Git specs queue (which now also accepts `work_type: autoresearch`)
  - `Store.claim_inbox_job(job_id: str, eligible: Callable = lambda job: True) -> Job | None` (claims and returns a specific inbox job by `job_id`, used by `arondir autoresearch --now`)
  - Autoresearch jobs with `status` or `implementation_status` in `{"failed", "cancelled"}` are treated as terminal (`_is_terminal`), and `Job.record_failure()` does not re-queue a job once `job.local.get("pi_started")` is truthy
  - `Store.monitor_jobs()` yields `work_type == "autoresearch"` jobs when `implementation_pr` is set and not terminal

- [ ] **Step 1: Write failing tests in `tests/test_coordination.py`**

Add tests to `tests/test_coordination.py`:
- `test_autoresearch_spec_frontmatter_validation_and_clamping`: validates `work_type: autoresearch` in both manual and Git-queued specs, checks valid/invalid `base_branch`, `public_title`, `max_iterations`, `max_minutes`, `open_pr`, `measure_cmd`, `checks_cmd`, `metric_name`, `metric_unit`, `metric_direction`, and ensures `implementation_status` starts as `"researching"` when claimed.
- `test_inbox_job_claimed_and_prioritized_over_idle_git_queue`: enqueues an inbox job via `enqueue_job`, calls `store.next_job()`, asserts it claims into `assignments/`, removes the `inbox/job-*.json` file, sets `job.meta["work_type"] == "autoresearch"`, `job.meta["job_id"] == job_id`, and resumes on a subsequent `next_job()` call while in progress.
- `test_autoresearch_terminal_failed_and_cancelled_not_retried`: marks an autoresearch job `failed` and another `cancelled`; asserts `_is_terminal` is `True`, neither is returned by `next_job()` or `monitor_jobs()`, and calling `job.record_failure()` when `job.local["pi_started"] = True` transitions to terminal `status="failed", implementation_status="failed"` without setting `technical_failure`.
- `test_autoresearch_pr_open_is_monitorable`: asserts an autoresearch job with `implementation_pr` and `implementation_status="pr_open"` is yielded by `store.monitor_jobs()`.

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run pytest tests/test_coordination.py -k autoresearch -v`
Expected: FAIL

- [ ] **Step 3: Update `arondir/coordination.py`**

- Add `AUTORESEARCH = "autoresearch"` to `WORK_TYPES` and `"failed"` to autoresearch terminal checks.
- Extend `_meta()` to validate optional autoresearch fields (`base_branch` with safe ref regex, `public_title` str, `max_iterations` int >= 1, `max_minutes` int >= 1, `open_pr` bool, `measure_cmd`/`checks_cmd`/`metric_name`/`metric_unit` str, `metric_direction` in `{"lower", "higher"}`, `job_id` matching `JOB_ID_RE`).
- In `_claim()` and `_manual()`, set initial `implementation_status = "researching"` when `work_type == AUTORESEARCH`.
- Add `_next_inbox_job(eligible)` in `Store`: first check existing local non-terminal inbox-sourced autoresearch jobs in `assignments/`, then inspect `inbox/` via `list_inbox_jobs()`, claim oldest valid entry via `consume_inbox_job()`, create local record with `record["inbox"] = ...` (and `record["manual"]`-compatible `meta`/`body` storage so `job.update()` and `monitor_jobs()` work cleanly without a Git spec path), and return the `Job`.
- In `Job.record_failure()`, if `self.meta.get("work_type") == AUTORESEARCH and self.local.get("pi_started")`, update `status="failed", implementation_status="failed", blocker=blocker` without creating `technical_failure`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_coordination.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add arondir/coordination.py tests/test_coordination.py
git commit -m "feat: add autoresearch work type and inbox job claiming"
```

---

### Task 4: Autoresearch Workflow, Verification, PR Publication, and PR Monitoring

**Files:**
- Modify: `arondir/workflow.py:63-106,364-437,670-684`
- Test: `tests/test_autoresearch_workflow.py`

**Interfaces:**
- Consumes: `PiHarness`, `PiRunResult`, `TargetGit.init_disposable_git`, `TargetGit.reset_work_commit`, `TargetGit.stage_autoresearch`, `autoresearch_store.write_state`, `autoresearch_store.is_cancelled`, `autoresearch_store.parse_experiment_log`
- Produces:
  - `Workflow.__init__(..., pi_harness=None)` (constructs `PiHarness(config, harness, emit)` lazily when needed if omitted)
  - `Workflow.run(job)` dispatches `work_type == "autoresearch"` to `_autoresearch(job)` (or `_monitor_autoresearch_pr(job)` if `implementation_pr` already exists)
  - `Workflow.monitor(job)` dispatches `work_type == "autoresearch"` to `_monitor_autoresearch_pr(job)` (merge/close only, no review-comment loops)
  - `Workflow.eligible(job)` handles `work_type == "autoresearch"` without requiring `source_issue_url` or `source_pr_url`
  - Live and final `autoresearch-state/<job_id>.json` snapshots written on every lifecycle transition and experiment update

- [ ] **Step 1: Write failing end-to-end workflow tests in `tests/test_autoresearch_workflow.py`**

Create `tests/test_autoresearch_workflow.py` with tests (using a fake `PiHarness`, local bare Git remote, and fake `GitHub` adapter matching `tests/test_delivery.py` / `tests/test_workflow.py`):
- `test_autoresearch_happy_path_verifies_and_opens_privacy_safe_pr`: runs an autoresearch job that keeps 2 experiments (with `metric_name="test_ms"`, baseline `1000`, best `720`, `-28.0%`) and leaves `.auto/log.jsonl` + a dirty file in `work/`. Asserts:
  - `autoresearch-state/<job_id>.json` records `status="pr_open"`, metric delta, kept count, experiments, `pr_url`
  - Arondir runs verification checks on the clean extracted tree before pushing
  - pushed commit on `arondir/autoresearch-<id[:12]>` excludes `.auto/` and dirty edits
  - PR title & body contain metric delta, kept experiment table, `"1 configured check passed."` (NO raw shell command, NO copied >=70-char private spec line from `job.body`)
  - `_private_content` rejects a kept experiment description or `public_title` that copies a >=70-char line from `job.body` or leaks a token/home path
- `test_autoresearch_fail_fast_when_open_pr_without_checks_and_checks_cmd_fallback`:
  - `open_pr=True` with no `[checks]`, no `pnpm`, and no `checks_cmd` fails fast BEFORE calling `PiHarness.run()`
  - `open_pr=True` with `checks_cmd="pytest -q"` runs `PiHarness`, then runs `checks_cmd` in Arondir's verification sandbox before opening PR
  - `open_pr=False` with no `[checks]` runs `PiHarness`, finishes `status="completed"`, `stop_reason="completed_no_pr"`, opens zero PRs
- `test_autoresearch_zero_improvements_and_cancelled_do_not_open_pr`:
  - Run with zero kept commits finishes `status="completed"`, `stop_reason="no_improvement"`, opens no PR
  - Run returning `stop_reason="cancelled"` (even with kept commits) finishes `status="cancelled"`, preserves experiments in `autoresearch-state/`, opens no PR
- `test_autoresearch_verification_failure_is_terminal_failed`: verification failure after `PiHarness` marks `status="failed"`, `stop_reason="verification_failed"`, writes state snapshot, opens no PR, does NOT retry.
- `test_autoresearch_finalize_on_restart_and_pr_recovery`:
  - Simulates worker restart mid-run (`job.local["pi_started"] = True` with `.auto/log.jsonl` containing a kept commit + dirty file): second `workflow.run(job)` does NOT invoke `PiHarness.run()` again; it resets to best kept commit, verifies, pushes, opens PR, and records `stop_reason="interrupted_finalized"`.
  - Simulates restart with `pi_started=True` and zero kept commits: marks terminal `failed` (`stop_reason="interrupted"`).
  - Simulates crash immediately after `create_pull` before state update (intent recovery): second run adopts existing PR cleanly without duplicate creation.
- `test_autoresearch_monitor_tracks_merge_and_close_only`:
  - Open PR with review comments/changes requested stays `pr_open` without invoking OpenCode or `PiHarness`.
  - Merged PR transitions to `completed`/`merged` and updates `autoresearch-state/<job_id>.json`.
  - Closed unmerged PR transitions to `blocked` and updates `autoresearch-state/<job_id>.json`.

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run pytest tests/test_autoresearch_workflow.py -v`
Expected: FAIL

- [ ] **Step 3: Implement autoresearch workflow methods in `arondir/workflow.py`**

- Add `_autoresearch_check(job)` helper (`job.meta.get("work_type") == "autoresearch"`).
- Add `_resolve_autoresearch_checks(job, repo, checkout)` returning `(runtime, commands)` using configured `[checks]` → auto-discovered `pnpm` checks → `[job.meta["checks_cmd"]]` if provided. If `open_pr` is true and `commands` is empty, mark state `failed` (`stop_reason="missing_checks"`) and raise `WorkflowError` before launching `pi`. If `open_pr` is false, prepare `pnpm` runtime when present and allow empty `commands`.
- Implement `_autoresearch(job)`:
  1. Resolve `job_id = job.meta.get("job_id") or job.key[:32]`, clamp `max_iterations` and `max_minutes` against `config["autoresearch"]`, resolve `open_pr` and `base_branch` (defaulting to repo's `default_branch`).
  2. Recover any pending `push` or already-pushed `head` → `_open_pull(...)` first (reusing existing `_recover_push` / `_open_pull` intent recovery).
  3. If `job.local.get("pi_started")` is already true (restart recovery), skip launching `pi` and parse `work/.auto/log.jsonl` to finalize (`stop_reason="interrupted_finalized"` if a kept commit exists, else terminal `failed` with `stop_reason="interrupted"`).
  4. Otherwise fetch `base_branch`, prepare clean `work/`, resolve checks fail-fast (before `pi_started`), call `target.init_disposable_git()`, set `job.local["pi_started"] = True` and save, write initial `researching` state snapshot, build kickoff prompt (goal + optional `measure_cmd`/`checks_cmd`/metric hints), and invoke `pi_harness.run(...)` with live `on_progress` writing `autoresearch-state/<job_id>.json` and `is_cancelled` polling `inbox/`.
  5. Handle `cancelled` and `error` stops immediately as terminal (`cancelled` / `failed`), updating state snapshot and returning without PR creation.
  6. If `best_commit` exists, call `target.reset_work_commit(best_commit)` and `diff = target.stage_autoresearch()`. If no `best_commit` or empty `diff`, finish `completed` (`stop_reason="no_improvement"`).
  7. If not `open_pr`, finish `completed` (`stop_reason="completed_no_pr"`).
  8. If `open_pr`, verify `diff` with `_private_content()`, run resolved verification checks in a fresh verification sandbox (on failure → terminal `failed`, `stop_reason="verification_failed"`), build privacy-safe PR title & body (from `public_title` or metric delta + kept experiments table + `"N verification checks passed."`), validate both with `_public()` and `_private_content()`, commit on `TargetGit.control`, `_push(...)`, `_open_pull(...)`, and update `autoresearch-state/<job_id>.json` to `pr_open`.
- Implement `_monitor_autoresearch_pr(job)`: fetch PR status via `self.github.pull`, transition merged → `completed`/`merged` and closed → `blocked`, sync `autoresearch-state/<job_id>.json`, and leave open PRs in `pr_open` with no code-edit or review-reply actions.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_autoresearch_workflow.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add arondir/workflow.py tests/test_autoresearch_workflow.py
git commit -m "feat: implement autoresearch workflow, verification, PR publishing, and monitoring"
```

---

### Task 5: CLI Subcommands and Completion Email Reports

**Files:**
- Modify: `arondir/email_template.py:10-44`
- Modify: `arondir/telemetry.py:126-173`
- Modify: `arondir/cli.py:76-233`
- Test: `tests/test_cli.py`, `tests/test_telemetry.py`

**Interfaces:**
- Consumes: `arondir.autoresearch_store.{write_meta, enqueue_job, request_cancel, list_states, read_state, list_inbox_jobs, prune_states}`, `Store.claim_inbox_job`
- Produces:
  - `render_alert(kind, ...)` supports `kind == "completed"` (heading `"Autoresearch complete"`, forest-green accent `#25533f`)
  - `Alerts.notify_autoresearch_complete(job_id, repo, summary, *, url="")` (respects `email.enabled` and deduplicates via existing SQLite ledger)
  - CLI subcommand `arondir autoresearch`:
    - `arondir autoresearch --repo OWNER/REPO --goal TEXT [--base BRANCH] [--public-title TITLE] [--max-iterations N] [--max-minutes M] [--no-pr] [--measure-cmd CMD] [--checks-cmd CMD] [--metric-name NAME] [--metric-unit UNIT] [--metric-direction lower|higher] [--now]`
    - `arondir autoresearch status [JOB_ID]`
    - `arondir autoresearch cancel JOB_ID`
  - Worker `run`/`monitor` refreshes `meta/allowed-repos.json` and calls `prune_states(root / "autoresearch-state", config["retention_days"])`

- [ ] **Step 1: Write failing tests in `tests/test_cli.py` and `tests/test_telemetry.py`**

Add tests:
- `tests/test_telemetry.py::test_completed_autoresearch_email_renders_and_deduplicates`: asserts `kind="completed"` renders `"Autoresearch complete"`, includes metric summary & PR link when present, and deduplicates on repeated calls.
- `tests/test_cli.py::test_autoresearch_cli_submit_status_cancel_and_now`: tests submitting via `arondir autoresearch --repo ... --goal ...` (writes to `inbox/`, prints `job_id`), `arondir autoresearch status`, `arondir autoresearch cancel <job_id>` (writes cancel marker), and `--now` executing immediately under `worker.lock`.
- `tests/test_cli.py::test_process_job_autoresearch_completion_notification_and_terminal_failure`: asserts finished autoresearch job triggers `notify_autoresearch_complete` when `notify_on_complete=True` (and skips when `False`), and a post-launch failure marks terminal `failed` + sends fault alert without creating a retryable `technical_failure`.

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run pytest tests/test_cli.py tests/test_telemetry.py -k autoresearch -v`
Expected: FAIL

- [ ] **Step 3: Update `arondir/email_template.py`, `arondir/telemetry.py`, and `arondir/cli.py`**

- In `email_template.py`, handle `kind == "completed"` with heading `"Autoresearch complete"` and green accent `#25533f`.
- In `telemetry.py`, add `Alerts.notify_autoresearch_complete(job_id, repo, detail, *, url="")` calling `self.issue(f"autoresearch:{job_id}:complete", "completed", detail, repo=repo, url=url)`.
- In `cli.py`:
  - Add `autoresearch` subparser supporting both direct submit flags (`--repo`, `--goal`, etc., plus `--now`) and `status`/`cancel` actions cleanly.
  - On `run` and `monitor`, call `write_meta(root, config)` right after acquiring `worker.lock`, and `prune_states(root / "autoresearch-state", config["retention_days"])` during post-run cleanup.
  - In `process_job()`, when an autoresearch job finishes in `completed`/`pr_open` and `config["autoresearch"]["notify_on_complete"]` is true, send completion email with metric delta & PR URL; when an autoresearch job fails with `job.local.get("pi_started")`, ensure `record_failure()` transitions to terminal `failed` and returns `False`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_cli.py tests/test_telemetry.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add arondir/email_template.py arondir/telemetry.py arondir/cli.py tests/test_cli.py tests/test_telemetry.py
git commit -m "feat: add autoresearch CLI commands and completion email reports"
```

---

### Task 6: Volume-Isolated Dashboard UI and Secret-Free JSON API

**Files:**
- Modify: `arondir/dashboard.py:1-188`
- Test: `tests/test_dashboard.py`

**Interfaces:**
- Consumes: `arondir.autoresearch_store.{JOB_ID_RE, read_meta, enqueue_job, request_cancel, list_inbox_jobs, list_states, read_state}`
- Produces:
  - `python -m arondir.dashboard --logs /logs [--state /autoresearch-state] [--meta /meta] [--inbox /inbox] [--bind 127.0.0.1] [--port 8765]` (backwards-compatible when only `--logs` is supplied)
  - Zero-JS HTML routes (strict CSP preserved):
    - `GET /` & `GET /runs/<id>` (existing, with nav bar linking to `/autoresearch` when state/inbox enabled)
    - `GET /autoresearch` (active/queued/recent list + **New Autoresearch Job** HTML form with hidden CSRF token + `Set-Cookie: arondir_csrf=...; HttpOnly; SameSite=Strict; Path=/`)
    - `POST /autoresearch/new` (validates Origin/Referer + CSRF cookie/field + <=64 KiB body, enqueues into `inbox/`, returns `303 See Other` to `/autoresearch/<job_id>`)
    - `GET /autoresearch/<job_id>` (auto-refresh 5s while `queued`/`researching`/`verifying`, 15s otherwise; metric cards, inline SVG sparkline, experiment table, PR link, CSRF-protected **Cancel** form while queued/running)
    - `POST /autoresearch/<job_id>/cancel` (validates Origin/Referer + CSRF, writes cancel marker, returns `303 See Other` to `/autoresearch/<job_id>`)
  - Secret-free JSON API:
    - `GET /api/autoresearch/jobs`
    - `POST /api/autoresearch/jobs` (requires `Content-Type: application/json`, rejects cross-origin `Origin`, <=64 KiB body, returns `201` with `{job_id, status: "queued"}`)
    - `GET /api/autoresearch/jobs/<job_id>`
    - `POST /api/autoresearch/jobs/<job_id>/cancel` (requires `Content-Type: application/json`, rejects cross-origin `Origin`, returns `202` with `{job_id, cancel_requested: true}`)

- [ ] **Step 1: Write failing tests in `tests/test_dashboard.py`**

Add tests to `tests/test_dashboard.py`:
- `test_autoresearch_html_pages_and_svg_sparkline`: seeds `meta/allowed-repos.json`, a queued inbox job, and a running/completed `autoresearch-state/<id>.json` with 3 experiments (including HTML special chars `<script>` in goal/description); asserts `GET /autoresearch` and `GET /autoresearch/<id>` return `200`, escape untrusted strings, include `<svg`, preserve strict CSP header, and use 5s refresh for running jobs vs 15s for finished jobs.
- `test_autoresearch_form_post_csrf_origin_and_redirect`: exercises `GET /autoresearch` to obtain CSRF cookie + hidden token, `POST /autoresearch/new` returns `303` and creates `inbox/job-<id>.json`, `POST /autoresearch/<id>/cancel` returns `303` and creates `inbox/cancel-<id>.json`; asserts missing/mismatched CSRF token or cross-origin `Origin: https://evil.example` returns `403` and writes zero files.
- `test_autoresearch_json_api_validation_and_hardening`: exercises `GET /api/autoresearch/jobs`, `POST /api/autoresearch/jobs` (`201`), `GET /api/autoresearch/jobs/<id>` (`200`), `POST /api/autoresearch/jobs/<id>/cancel` (`202`); asserts:
  - wrong `Content-Type` (e.g. `text/plain` or `application/x-www-form-urlencoded`) returns `415` or `400`
  - cross-origin `Origin` header returns `403`
  - body > 64 KiB returns `413`
  - disallowed repo or `max_iterations > max_iterations_limit` returns `400`
  - invalid/traversal `job_id` returns `404` or `400`
  - symlinked state file returns `404`
- `test_dashboard_logs_only_mode_remains_read_only`: starting with only `--logs` still serves `/` and returns `404` on `/autoresearch` and `/api/autoresearch/jobs`.

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run pytest tests/test_dashboard.py -v`
Expected: FAIL

- [ ] **Step 3: Implement Autoresearch UI and JSON API in `arondir/dashboard.py`**

- Keep `render(logs, route)` backwards-compatible with existing tests.
- Add `DashboardApp(logs, state=None, meta=None, inbox=None)` encapsulating route dispatch, per-process HMAC CSRF signing (`secrets.token_bytes(32)` + `hmac.compare_digest`), same-origin `Origin`/`Referer` verification against the `Host` header, 64 KiB body limit, inline SVG sparkline builder (pure string/escaped floats, zero JS), HTML form views, and JSON API responses (`Cache-Control: no-store`, `X-Content-Type-Options: nosniff`).
- Wire `--state`, `--meta`, `--inbox` optional arguments in `main()`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_dashboard.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add arondir/dashboard.py tests/test_dashboard.py
git commit -m "feat: add volume-isolated autoresearch UI and JSON API to dashboard"
```

---

### Task 7: Container Packaging, Nori Deployment, CI Smoke Test, and Documentation

**Files:**
- Modify: `Dockerfile:1-36`
- Create: `deploy/licenses/pi-LICENSE` (and `pi-autoresearch-LICENSE` as applicable)
- Modify: `deploy/container-entrypoint:1-31`
- Modify: `deploy/nori-deploy.sh:117-140`
- Modify: `.github/workflows/test.yml:35-55`
- Modify: `tests/test_pi_harness.py` (add `ARONDIR_REQUIRE_PI_TESTS=1` real-package container smoke test)
- Modify: `config.example.toml`, `README.md`, `deploy/README.md`

**Interfaces:**
- Consumes: `PiHarness`, `arondir.dashboard` (`--state`, `--meta`, `--inbox`), `arondir.cli`
- Produces:
  - Container image with checksum-verified Node.js + pinned `pi` + pinned `davebcn87/pi-autoresearch` installed offline under `/opt/pi/`
  - Verified real `pi --mode rpc -e /opt/pi/pi-autoresearch` smoke test passing inside nested `bwrap` against a temporary loopback mock OpenAI-compatible server
  - Prompt inbox wakeup (~5s) in `deploy/container-entrypoint`
  - Updated Nori subpath mounts (`logs`, `autoresearch-state`, `meta` RO; `inbox` RW) in `deploy/nori-deploy.sh`

- [ ] **Step 1: Verify exact upstream `pi` and `davebcn87/pi-autoresearch` package versions & RPC protocol**

Verify in a temporary directory (or container build):
1. Exact npm package name & pinned version for `pi` (e.g., `@mariozechner/pi-coding-agent`) and exact pinned commit/version for `davebcn87/pi-autoresearch`.
2. Confirm `pi --mode rpc --no-session --provider arondir --model fixture-model -e /opt/pi/pi-autoresearch` with `PI_CODING_AGENT_DIR` / `$HOME/.pi/agent/models.json` successfully loads `pi-autoresearch`, accepts `{"type":"prompt","message":"/autoresearch ..."}` over stdin, sends requests to the loopback mock server, executes tool calls inside `bwrap`, and honors `{"type":"abort"}`.
3. Adjust any exact CLI flag, `models.json` field, or RPC message type in `arondir/pi_harness.py` if upstream differs, and keep `tests/test_pi_harness.py` in sync.

- [ ] **Step 2: Add `ARONDIR_REQUIRE_PI_TESTS=1` smoke test in `tests/test_pi_harness.py`**

Add `test_real_pi_autoresearch_rpc_smoke_in_sandbox`: skips unless `ARONDIR_REQUIRE_PI_TESTS=1`, starts a temporary loopback OpenAI-compatible mock server (like `SyntheticModel`), invokes real `PiHarness.run(...)` with the packaged `/opt/pi/bin/pi` + `/opt/pi/pi-autoresearch` inside `bwrap` on a disposable Git checkout, verifies `pi` talks to the loopback mock endpoint through `_model_socket` and terminates cleanly.

- [ ] **Step 3: Update `Dockerfile`, `deploy/licenses/`, `deploy/container-entrypoint`, `deploy/nori-deploy.sh`, and `.github/workflows/test.yml`**

- `Dockerfile`: download checksum-verified Node.js (amd64/arm64) in `build` stage, install pinned `pi` and `davebcn87/pi-autoresearch` offline into `/opt/pi`, copy `/opt/pi` and license files into final stage, set executable permissions readable by UID `10001`.
- `deploy/container-entrypoint`: call `write_meta(state, config)` during startup preflight (so the dashboard has `meta/allowed-repos.json` immediately on a fresh volume), replace single `sleep "$interval"` with a 5-second wakeup loop that immediately runs `arondir run` whenever `/var/lib/arondir/inbox/job-*.json` exists, while keeping remote queue polling + `arondir monitor` on the `ARONDIR_POLL_SECONDS` cadence.
- `deploy/nori-deploy.sh`: pre-create `logs`, `autoresearch-state`, `meta`, and `inbox` (mode `0700`) on `${SERVICE}-state`; mount `logs`, `autoresearch-state`, and `meta` `readonly` and `inbox` read-write into the dashboard container; pass `--logs /logs --state /autoresearch-state --meta /meta --inbox /inbox` to `arondir.dashboard`.
- `.github/workflows/test.yml`: run `test_pi_harness.py` with `ARONDIR_REQUIRE_SANDBOX_TESTS=1 ARONDIR_REQUIRE_PI_TESTS=1` in the `image` CI job alongside `test_harness.py`.

- [ ] **Step 4: Update `config.example.toml`, `README.md`, and `deploy/README.md`**

Document `[autoresearch]` config options, `arondir autoresearch` CLI usage, the Autoresearch dashboard tab & JSON API, and Nori volume subpath mounts.

- [ ] **Step 5: Run full verification**

Run:
```bash
uv run pytest -q
ARONDIR_REQUIRE_SANDBOX_TESTS=1 uv run pytest tests/test_harness.py tests/test_pi_harness.py -q
```
If Docker is available on this host, also build and run the container smoke test (`docker build -t arondir:local .` + `ARONDIR_REQUIRE_SANDBOX_TESTS=1 ARONDIR_REQUIRE_PI_TESTS=1`).
Expected: All tests PASS.

- [ ] **Step 6: Commit**

```bash
git add Dockerfile deploy/ .github/workflows/test.yml tests/test_pi_harness.py arondir/pi_harness.py config.example.toml README.md deploy/README.md
git commit -m "feat: package pi-autoresearch in container, Nori deploy, and CI smoke test"
```
