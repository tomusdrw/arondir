# Multi-Model Endpoints, Named Profiles, and Task/Rule Routing Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace single-endpoint config with named endpoints (`[endpoints.*]`, including authenticated remote HTTPS APIs like OpenRouter), named model profiles (`[models.*]`), task routing (`[routing]`), per-rule review model selection, and automatic migration of legacy configs.

**Architecture:** Introduce `arondir/models.py` as the single source of truth for endpoint/profile/routing validation, resolution, API key lookup, sandbox model aliasing, and legacy TOML migration. Keep Bubblewrap sandboxes networkless by handling Bearer auth, HTTPS/TLS, and model ID rewriting inside host-side `_ModelRequest` (`arondir/sandbox.py`) and `local_model.request_json`. Bind task and review-pass models via a thread-safe `ContextVar` (`Harness.model_context`) while pinning `[endpoints.*]` to the host bootstrap in `ConfigEditor`.

**Tech Stack:** Python 3.11+ stdlib (`tomllib`, `http.client`, `ssl`, `ipaddress`, `contextvars`, `dataclasses`), PyYAML, Starlette, pytest.

**Spec:** `docs/superpowers/specs/2026-12-27-multi-model-routing-design.md`

## Global Constraints

- No new third-party dependencies in `pyproject.toml`; TOML migration uses Python stdlib with `tomllib.loads` round-trip verification.
- API keys live only in host environment variables (`api_key_env`), never in TOML or Bubblewrap sandboxes, and are scrubbed by `Trace` and rejected by `ConfigEditor`.
- Non-loopback endpoints require `https://`, reject userinfo/query/fragment/`%`/`.`/`..` and unspecified/link-local/multicast IP literals, and never follow `3xx` redirects; loopback `http://` may carry `api_key_env`.
- `[endpoints.*]` is pinned to host bootstrap in `ConfigEditor.validate()`; `[models.*]` and `[routing]` remain editable in the Config Editor.
- `[models.<label>].timeout` applies only to model calls/stages; non-model sandbox stages (`check`, `project_checks`, `_verification_workspace`, `measure`) use top-level `timeout`.
- Any `/config` HTML changes use `arondir/ui.py` + `arondir/ui.css`, pass `tests/test_ui_consistency.py`, and are visually checked at desktop (`1280×900`) and mobile (`390×844`).

## Review Focus

1. **Read-only host `config.toml` bind mount during auto-migration:** `config.load()` must log a warning to `stderr` and return the migrated in-memory config instead of crashing with `EROFS`/`PermissionError`, and `ConfigEditor._snapshot()` must migrate initial read-only bootstrap text too.
2. **Mixed legacy + new config rejection:** A file containing both top-level `endpoint`/`model`/`reasoning_effort` and `[endpoints]`/`[models]`/`[routing]` must fail loudly without modifying disk or Git.
3. **Slash/colon OpenRouter model IDs inside OpenCode and Pi sandboxes:** Models like `anthropic/claude-sonnet-4.6` or `google/gemini-2.5-flash:nitro` must use `sandbox_model_id` (`profile.label`) inside the sandbox and rewrite `payload["model"]` to the full upstream ID in `_ModelRequest`.
4. **Cross-pass finding deduplication when `"default"` splits across two models:** Two rules in `pass = "default"` with different models run in two passes; `_pass` tags (`f"{pass_name}@{pass_profile.label}"`) must distinguish them and `allow_question` must only apply on the first `"default"` pass.
5. **Fast model timeout vs slow repo verification checks:** A PR review routed to `[models.or-fast]` (`timeout = 180`) with top-level `timeout = 900` must cap OpenCode/model calls at `180s` while keeping `pnpm install` / `check` / `project_checks` at `900s`.

---

### Task 1: Core Model Profiles, Validation, Resolution & Auto-Migration

**Files:**
- Create: `arondir/models.py`
- Modify: `arondir/sandbox.py` (`_endpoint`)
- Modify: `arondir/config.py` (`load`, `parse`)
- Modify: `arondir/config_schema.py` (`SCHEMA`, `validate_fields`)
- Create: `tests/test_models.py`

**Interfaces:**
- Produces in `arondir/models.py`:
  - `ROUTING_TASKS: tuple[str, ...]`
  - `ResolvedModel(label, endpoint_name, endpoint_url, api_key_env, model, reasoning_effort, timeout, explicit_task=False)`
  - `validate_models(config: dict) -> None`
  - `resolve_model(config: dict, task: str | None = None, *, label: str | None = None) -> ResolvedModel`
  - `endpoint_secret_envs(config: dict) -> list[str]`
  - `sandbox_model_id(profile: ResolvedModel) -> str`
  - `resolve_api_key(api_key_env: str | None) -> str | None`
  - `migrate_legacy_config_text(text: str) -> tuple[str, bool]`
- Produces in `arondir/sandbox.py`:
  - `_endpoint(value: str) -> tuple[str, str, int | None, str]` accepting loopback `http`/`https` and non-loopback `https` (excluding unspecified/link-local/multicast IPs, userinfo, query, fragment, `%`, `.`/`..`).

- [ ] **Step 1:** Write failing unit tests in `tests/test_models.py` covering schema validation, endpoint URL validation (loopback `http`/`https`, remote `https`, LAN/Tailscale `https`, rejected remote `http`, link-local/unspecified/multicast IPs, userinfo/query), resolution precedence (`label`, `pr_review_verify -> pr_review -> default`, `explicit_task`), `sandbox_model_id`, `resolve_api_key`, `migrate_legacy_config_text` (comments preserved, round-trip check, mixed-config rejection), and `config.load()` atomic rewrite + read-only mount fallback.
- [ ] **Step 2:** Run `uv run pytest -q tests/test_models.py` and confirm failure.
- [ ] **Step 3:** Implement `arondir/models.py`, update `arondir/sandbox.py:_endpoint`, `arondir/config.py`, and `arondir/config_schema.py`.
- [ ] **Step 4:** Run `uv run pytest -q tests/test_models.py` and verify all pass.
- [ ] **Step 5:** Commit.

### Task 2: Host Relay, Bearer Auth, Sandbox Aliasing & Tool-Free Transport

**Files:**
- Modify: `arondir/sandbox.py` (`_ModelRequest`, `_model_socket`)
- Modify: `arondir/local_model.py` (`request_json`, `_complete`)
- Modify: `arondir/cli.py` (`_trace`)
- Test: `tests/test_sandbox.py`, `tests/test_local_model.py`, `tests/test_telemetry.py`

**Interfaces:**
- Consumes: `ResolvedModel`, `endpoint_secret_envs`, `resolve_api_key` from `arondir/models.py`.
- Produces:
  - `_model_socket(path, endpoint, model, timeout, *, reasoning_effort=..., api_key_env=None, sandbox_model=None)`
  - `local_model.request_json(active: ResolvedModel, messages: list[dict], *, timeout_limit: int, max_bytes: int, retry_format: bool = False) -> dict`

- [ ] **Step 1:** Add failing tests for Bearer auth injection from `api_key_env` (on both loopback `http://` and host relay), `sandbox_model` → upstream `model` rewriting (including `anthropic/claude-sonnet-4.6` and `:nitro`), non-following `302` redirect rejection, missing/invalid env var safe error (no value leak), and `Trace` redaction of custom `api_key_env`.
- [ ] **Step 2:** Run `uv run pytest -q tests/test_sandbox.py tests/test_local_model.py tests/test_telemetry.py` to verify failure.
- [ ] **Step 3:** Implement `_ModelRequest`/`_model_socket`, `local_model.py`, and `cli._trace` updates.
- [ ] **Step 4:** Run `uv run pytest -q tests/test_sandbox.py tests/test_local_model.py tests/test_telemetry.py` and verify pass.
- [ ] **Step 5:** Commit.

### Task 3: Scoped Harness, PiHarness & Workflow/Assistant Task Routing

**Files:**
- Modify: `arondir/harness.py` (`Harness`, `model_context`, `active_model`, `model_timeout`, `_run` timeout override, trace metadata)
- Modify: `arondir/pi_harness.py` (`PiHarness.run` using `sandbox_model`, `model`, `api_key_env`, trace metadata)
- Modify: `arondir/workflow.py` (`_model_context`, `_dispatch`)
- Modify: `arondir/draft_agent.py` (`chat` routing)
- Modify: `arondir/run_diagnostics.py` (`diagnostics` routing + implicit low-effort fallback)
- Modify: `arondir/review_benchmark.py` (new config format)
- Test: `tests/test_harness.py`, `tests/test_pi_harness.py`, `tests/test_workflow.py`, `tests/test_run_diagnostics.py`, `tests/test_review_benchmark.py`

**Interfaces:**
- Consumes: `ResolvedModel`, `resolve_model`, `sandbox_model_id` from `arondir/models.py`.
- Produces:
  - `Harness.active_model -> ResolvedModel`
  - `Harness.model_context(profile: ResolvedModel)` context manager
  - `Harness.model_timeout`, `Harness.sandbox_model`, `Harness.api_key_env`, `Harness.model_label`
  - `Workflow._model_context(profile: ResolvedModel)` (test-double safe)

- [ ] **Step 1:** Update existing tests in these 5 files to new config format and add tests verifying `model_context` scoping, `model_timeout` vs `self.timeout` separation (model stage uses `model_timeout`, `check()` uses top-level `timeout`), OpenRouter slash/colon model IDs in OpenCode & Pi, `Workflow._dispatch` task routing, `draft_agent` (`chat`), and `run_diagnostics` (`diagnostics` explicit vs implicit low effort).
- [ ] **Step 2:** Run targeted tests to verify failures.
- [ ] **Step 3:** Implement changes across `harness.py`, `pi_harness.py`, `workflow.py`, `draft_agent.py`, `run_diagnostics.py`, `review_benchmark.py`.
- [ ] **Step 4:** Run `uv run pytest -q tests/test_harness.py tests/test_pi_harness.py tests/test_workflow.py tests/test_run_diagnostics.py tests/test_review_benchmark.py` and verify pass.
- [ ] **Step 5:** Commit.

### Task 4: Review Rules `model` Field, Pass Grouping & Per-Pass Routing

**Files:**
- Modify: `arondir/review_rules.py` (`ReviewRule.model`, `_validate_rule_field`, `resolve_review_rules`, `plan_review_passes`)
- Modify: `arondir/review.py` (per-pass `model_context`, `_pass` tagging, `allow_question` on first default pass, `pr_review_verify` on Pass 2)
- Test: `tests/test_review_rules.py`, `tests/test_review_passes.py`

**Interfaces:**
- Consumes: `resolve_model` from `arondir/models.py`, `Workflow._model_context` from Task 3.
- Produces:
  - `ReviewRule.model: str | None = None`
  - `resolve_review_rules(..., available_models: Collection[str] | None = None)`
  - `plan_review_passes(rules, *, max_passes=4, default_model: str | None = None)`

- [ ] **Step 1:** Add failing tests in `tests/test_review_rules.py` and `tests/test_review_passes.py` covering frontmatter & TOML `model` field (global + repo), `locked = true` protection, `""` reset, unknown label warning + fallback, grouping by `(pass_name, effective_model)`, deduplicating explicit default label with omitted label, `max_passes` overflow merging, cross-pass `_pass` tagging when `"default"` splits by model, `allow_question` only on first default pass, and Pass 2 using `pr_review_verify`.
- [ ] **Step 2:** Run `uv run pytest -q tests/test_review_rules.py tests/test_review_passes.py` to verify failure.
- [ ] **Step 3:** Implement changes in `arondir/review_rules.py` and `arondir/review.py`.
- [ ] **Step 4:** Run `uv run pytest -q tests/test_review_rules.py tests/test_review_passes.py` and verify pass.
- [ ] **Step 5:** Commit.

### Task 5: Config Editor Host-Pinning, Git Auto-Migration & Settings Reference UI

**Files:**
- Modify: `arondir/config_editor.py` (`secrets`, `validate`, `start`, `_snapshot`, `_complete`, `_PROMPT`)
- Modify: `arondir/dashboard_config.py` (`_reference`)
- Test: `tests/test_config_editor.py`, `tests/test_ui_consistency.py`

**Interfaces:**
- Consumes: `endpoint_secret_envs`, `migrate_legacy_config_text`, `resolve_model` from `arondir/models.py`.

- [ ] **Step 1:** Update `tests/test_config_editor.py` to new config format and add tests for: pinning `[endpoints.*]` to bootstrap, allowing edits to `[models.*]` and `[routing]`, rejecting drafts containing `api_key_env` secret values, routing config assistant to `routing.config_editor`, auto-migrating legacy `arondir/config.toml` in `ConfigEditor.start(persist=True)` (committing to Git + updating mirror) and `persist=False`, and `_snapshot()` migrating initial read-only legacy bootstrap text.
- [ ] **Step 2:** Run `uv run pytest -q tests/test_config_editor.py tests/test_ui_consistency.py` to verify failure.
- [ ] **Step 3:** Implement changes in `arondir/config_editor.py` and `arondir/dashboard_config.py`.
- [ ] **Step 4:** Run `uv run pytest -q tests/test_config_editor.py tests/test_ui_consistency.py` and verify pass.
- [ ] **Step 5:** Commit.

### Task 6: Migrate Remaining Test Fixtures & Update Documentation

**Files:**
- Modify: remaining test files in `tests/` constructing synthetic config TOML/dicts
- Modify: `config.example.toml`
- Modify: `README.md`
- Modify: `docs/automatic-reviews.md`

- [ ] **Step 1:** Update remaining test fixtures in `tests/` to `[endpoints]`/`[models]`/`[routing]`.
- [ ] **Step 2:** Update `config.example.toml`, `README.md`, and `docs/automatic-reviews.md`.
- [ ] **Step 3:** Run full `uv run pytest -q` and confirm 0 failures.
- [ ] **Step 4:** Commit.

### Task 7: Visual UI Verification & Whole-Branch Code Review

- [ ] **Step 1:** Render `/config` at desktop (`1280×900`) and mobile (`390×844`) via headless browser and inspect screenshots to confirm layout, alignment, and absence of horizontal overflow.
- [ ] **Step 2:** Dispatch a fresh code-review subagent to audit the branch diff against the spec and tests; fix any issues found.
- [ ] **Step 3:** Run full `uv run pytest -q` (plus `tests/test_dashboard.py -k browser` if Chromium is installed) and confirm clean pass and clean `git status`.
