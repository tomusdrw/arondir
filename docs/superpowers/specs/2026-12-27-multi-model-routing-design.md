# Multi-Model Endpoints, Named Profiles, and Task/Rule Routing Design

**Date:** 2026-12-27  
**Status:** Approved

## 1. Intent & Why

Today, Arondir configures a single global loopback model endpoint (`endpoint`, `model`, `reasoning_effort`, `timeout`) shared by every workflow, review pass, and assistant. This forces an all-or-nothing trade-off between speed, intelligence, cost, and locality:

- **PR reviews** benefit from a fast remote model (such as OpenRouter) so feedback lands quickly, whereas **implementation** and **autoresearch** jobs can run asynchronously on slower, zero-marginal-cost local models.
- **Review rules** vary widely in difficulty: straightforward style/duplication checks can run on a fast, low-reasoning model, while subtle correctness, security, or architectural rules benefit from a stronger model or higher reasoning effort—configurable both globally by the operator and per repository in `.arondir/`.

This design replaces top-level `endpoint` / `model` / `reasoning_effort` with named endpoints (including authenticated remote HTTPS APIs such as OpenRouter), named model profiles (combining endpoint, model ID, reasoning effort, and optional timeout), task-level routing in `config.toml`, per-rule model selection in global and repository review rules, and **automatic one-time migration** of existing configs to the new format.

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
- Support **multiple named endpoints** under `[endpoints.<name>]`, including both local loopback servers (`http`/`https`) and remote OpenAI-compatible HTTPS APIs (such as OpenRouter at `https://openrouter.ai/api/v1`) authenticated via environment-variable Bearer tokens (`api_key_env`).
- Support **named model profiles (labels)** under `[models.<label>]` binding an endpoint name, upstream model ID, `reasoning_effort`, and optional `timeout`.
- Support **task-level model routing** under `[routing]` mirroring `[github]`: `default`, `implementation`, `pr_review`, `pr_review_verify`, `pr_maintenance`, `autoresearch`, `chat`, `config_editor`, and `diagnostics`.
- Support **per-rule model selection** via an optional `model` field in global (`<rules_dir>/*.md`, `<rules_dir>/review.toml`) and repository (`.arondir/reviews/*.md`, `.arondir/review.toml`) review rules, automatically grouping review passes by `(pass_name, effective_model)`.
- **Automatically migrate** existing legacy configs (top-level `endpoint`, `model`, optional `reasoning_effort`) into `[endpoints.default]`, `[models.default]`, and `[routing]` on startup—both for host `config.toml` and Git-synced `arondir/config.toml`—instead of carrying dual legacy/new runtime code paths.
- Keep **API keys strictly on the host**: Bubblewrap sandboxes remain completely networkless and talk only to the host-side Unix socket relay (`_model_socket`), which attaches `Authorization: Bearer ...` and translates sandbox model aliases to upstream model IDs.
- Emit the resolved `model_label`, `model`, and `endpoint` in structured run traces so operators can observe which model ran every job and review pass.

### Non-Goals
- Ongoing dual support for legacy top-level `endpoint`, `model`, or `reasoning_effort` in the runtime schema, config editor, or internal callers (existing files are automatically migrated on load/sync instead).
- Per-label repository allowlists or cost/quota controls restricting which `[models.*]` labels a repository rule may reference (explicitly deferred for now; `locked = true` on global rules still prevents repos from altering locked global rules).
- Per-job runtime model overrides via MCP tools (`submit_job`, etc.), task chat planner, or assignment spec frontmatter (can be layered cleanly onto `[models.*]` labels later).
- Custom arbitrary HTTP headers in `[endpoints.*]` (standard `Content-Type: application/json` and optional `Authorization: Bearer <token>` suffice for OpenRouter and OpenAI-compatible servers).
- Non-OpenAI wire protocols (e.g. native Anthropic Messages API or Google Gemini REST API); all endpoints use OpenAI-compatible `/chat/completions`.
- Changing how PR review fingerprints suppress re-reviews when `config.toml` routing changes without PR or rule-file changes.

### Anti-Goals
- **Never put API keys in TOML or inside Bubblewrap sandboxes.** Endpoints reference environment variable names (`api_key_env`) only.
- **Never allow Git-synced config edits (`ConfigEditor`) to redirect host secrets or probe internal hosts.** `[endpoints.*]` is pinned to the host bootstrap configuration, matching `[github.app]` and authenticated SMTP.
- **Never send Bearer tokens over non-loopback plain HTTP or follow HTTP redirects.** Non-loopback endpoints always require HTTPS (loopback `http://` may carry `api_key_env` for local servers like `llama-server --api-key`), and the HTTP client never follows `3xx` responses.
- **Never silently corrupt a config during auto-migration.** Every migration verifies semantic equivalence via `tomllib.loads` round-trip before writing atomically, and degrades gracefully to in-memory migration if the host file is on a read-only bind mount.
- **Never leak API keys or raw provider error bodies** into traces, session logs, alerts, GitHub comments, or dashboard pages.
- **Never crash a PR review on an unknown model label in a review rule.** Unknown labels emit `review_rules_warning` and fall back to the `pr_review` task model.
- **Never break OpenCode or Pi CLI parsing on slash/colon model IDs** (such as `anthropic/claude-sonnet-4.6` or `google/gemini-2.5-flash:nitro`).

## 3. Constraints

- **No new third-party dependencies:** TOML migration uses Python stdlib (`tomllib` for verification + surgical line rewrite) without adding packages to `pyproject.toml`.
- **Sandboxed agent architecture:** OpenCode (`arondir/harness.py`) and Pi (`arondir/pi_harness.py`) execute inside `--unshare-all` Bubblewrap sandboxes and reach models exclusively via `http://127.0.0.1:18491/v1` → `/model/socket` → host `_ModelRequest` (`arondir/sandbox.py`).
- **Tool-free host calls:** `Harness.reason()`, `draft_agent`, `config_editor`, and `run_diagnostics` call `arondir/local_model.py:request_json()` directly on the host.
- **Config synchronization security (`arondir/config_editor.py`):** Workers running with `ARONDIR_CONFIG_SYNC=1` validate remote Git drafts against the host bootstrap and reject changes that could redirect host secrets or point to arbitrary host paths. Host `config.toml` may also be mounted read-only inside containers.
- **Pass ceiling (`reviews.max_passes`):** Review passes remain bounded by `reviews.max_passes` (default 4, max 6) to prevent runaway execution and cost.
- **Thread-safe multi-worker execution:** `arondir serve` can run up to `workers` concurrent jobs in separate threads; per-task and per-pass model selection must not leak across threads.
- **UI system consistency (`AGENTS.md` / `docs/ui-guidelines.md`):** Any updates to `/config` settings reference must use `arondir/ui.py` and `arondir/ui.css` and pass `tests/test_ui_consistency.py`.

## 4. Approaches Considered

### Approach A (Selected): Two-Layer Config (`[endpoints.*]` + `[models.*]` + `[routing]`) + Rule `model` Field + Auto-Migration
Separate endpoint definitions (`url`, optional `api_key_env`) from named model profiles (`endpoint`, `model`, `reasoning_effort`, optional `timeout`), route tasks in `[routing]`, allow global/repo review rules to specify `model = "<label>"` with pass grouping by `(pass_name, effective_model)`, and auto-migrate legacy configs on startup instead of maintaining dual legacy runtime support.
- *Trade-offs:* Adds one extra TOML section (`[endpoints.*]`) and requires updating existing test fixtures to the new format, but eliminates repeating URL and `api_key_env` across multiple models on the same provider (e.g. OpenRouter), keeps `[endpoints.*]` safely pinned to host bootstrap while allowing `[models.*]` and `[routing]` to be edited in the web Config Editor, and leaves a single clean config model with no legacy fallback branches.

### Approach B: Flat Model Profiles (`[models.*]` Only)
Each `[models.<label>]` inline-declares `endpoint`, `api_key_env`, `model`, and `reasoning_effort` with no separate `[endpoints.*]` table.
- *Trade-offs:* Shorter TOML for 2 models, but duplicates URL and `api_key_env` across every OpenRouter model variant and forces freezing every authenticated `[models.*]` entry to host bootstrap in `ConfigEditor`.

### Approach C: Approach A + Per-Job Runtime Model Overrides (MCP / Chat / Spec Frontmatter)
All of Approach A plus exposing label selection across MCP submission tools, conversation planner, inbox schemas, and dashboard forms.
- *Trade-offs:* Much larger initial surface area without being needed for the primary use case (config task routing + review rule routing). Because Approach A makes model labels first-class, per-job overrides can be added cleanly in a future iteration.

## 5. Architecture & Detailed Design

### 5.1. Configuration Schema

Example `config.toml`:

```toml
[endpoints.local]
url = "http://127.0.0.1:8080/v1"

[endpoints.openrouter]
url = "https://openrouter.ai/api/v1"
api_key_env = "OPENROUTER_API_KEY"

[models.local-coder]
endpoint = "local"
model = "qwen3-coder"
reasoning_effort = "high"

[models.or-fast]
endpoint = "openrouter"
model = "anthropic/claude-haiku-4.5"
reasoning_effort = "low"
timeout = 180

[models.or-smart]
endpoint = "openrouter"
model = "anthropic/claude-sonnet-4.6"
reasoning_effort = "high"
timeout = 300

[routing]
default = "local-coder"
implementation = "local-coder"
autoresearch = "local-coder"
pr_review = "or-fast"
pr_review_verify = "or-smart"
pr_maintenance = "local-coder"
chat = "or-fast"
config_editor = "or-fast"
diagnostics = "or-fast"
```

#### Naming & Field Validation
- **Top-level required sections:** `owner`, `allowed_repos`, `endpoints`, `models`, `routing`.
  - Top-level `endpoint`, `model`, and `reasoning_effort` are **not** valid in `config.parse()` (rejected with a clear error pointing to `[endpoints]`, `[models]`, and `[routing]`). Existing files on disk or in Git are migrated automatically before `parse()` (Section 5.2).
- **Endpoint names (`[endpoints.<name>]`):** non-empty table; each key matches `^[a-z0-9][a-z0-9_-]{0,31}$`.
  - `url` (required, string):
    - Loopback hosts (`localhost`, `127.0.0.1`, `::1`): `http` or `https` (including optional `api_key_env` for local authenticated servers such as `llama-server --api-key`). *(Builder call)*
    - Non-loopback hosts: `https` required. Reject `http`, userinfo (`user:pass@`), query string, fragment, `%` in host, `.` or `..` path segments, and unspecified (`0.0.0.0`, `::`), link-local (`169.254.0.0/16`, `fe80::/10`), or multicast IP literals. Private/LAN/Tailscale HTTPS IP literals are permitted because `[endpoints.*]` is host-deployed. *(Builder call)*
  - `api_key_env` (optional, string): matches `^[A-Za-z_][A-Za-z0-9_]*$`. Names an environment variable holding the Bearer token; never stores the secret itself.
- **Model labels (`[models.<label>]`):** non-empty table; each key matches `^[a-z0-9][a-z0-9_-]{0,31}$`.
  - `endpoint` (required, string): must reference a key in `[endpoints]`.
  - `model` (required, string): matches `^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$` (supports OpenRouter IDs such as `anthropic/claude-sonnet-4.6` and `google/gemini-2.5-flash:nitro`).
  - `reasoning_effort` (optional, string): one of `default`, `low`, `medium`, `high`; defaults to `DEFAULT_REASONING_EFFORT` (`"high"`).
  - `timeout` (optional, integer ≥ 1): inherits top-level `timeout` (default `900`). Applies **only to model calls and model stages** (`ask`, `reason`, `_model_socket`, `chat`, `config_editor`, `diagnostics`); non-model sandbox stages (`check`, `project_checks`, `_verification_workspace`, `measure`) always use top-level `timeout` so a fast review model timeout (e.g. `180s`) never truncates repo dependency installation or test suites. *(Builder call)*
- **Task routing (`[routing]`):**
  - Recognized keys: `default` (**required**), `implementation`, `pr_review`, `pr_review_verify`, `pr_maintenance`, `autoresearch`, `chat`, `config_editor`, `diagnostics`.
  - Every value must be a string referencing a defined key in `[models]`.
  - Unknown keys raise `ValueError`.

### 5.2. Automatic Config Migration (`arondir/models.py`, `arondir/config.py`, `arondir/config_editor.py`)

#### Pure Text Migration (`migrate_legacy_config_text(text: str) -> tuple[str, bool]`)
1. Parse `raw = tomllib.loads(text)`.
2. Detect legacy keys at top level: `legacy_keys = {"endpoint", "model", "reasoning_effort"} & raw.keys()`, `new_keys = {"endpoints", "models", "routing"} & raw.keys()`.
3. If `not legacy_keys`: return `(text, False)`.
4. If `legacy_keys and new_keys`: raise `ValueError("cannot mix legacy top-level endpoint/model/reasoning_effort with [endpoints]/[models]/[routing]")`.
5. Validate legacy values: `endpoint` and `model` must both be non-empty strings (valid URL and model ID), and optional `reasoning_effort` must be in `REASONING_EFFORTS` (default `"high"`).
6. Surgically strip top-level `endpoint`, `model`, and `reasoning_effort` assignments (only before the first `[table]` header, preserving all unrelated keys, comments, and formatting), and append:
   ```toml

   [endpoints.default]
   url = "..."

   [models.default]
   endpoint = "default"
   model = "..."
   reasoning_effort = "..."

   [routing]
   default = "default"
   ```
   (JSON-encoded TOML basic strings for exact escaping).
7. **Round-trip safety verification:** parse `migrated = tomllib.loads(new_text)` and assert that:
   - all non-legacy top-level keys and tables in `migrated` equal those in `raw`,
   - `legacy_keys` are absent from `migrated`, and
   - `migrated["endpoints"]`, `migrated["models"]`, `migrated["routing"]` match the exact expected values.
   If verification fails (for instance on exotic TOML syntax), raise `ValueError("Could not safely migrate legacy config.toml automatically; convert endpoint/model to [endpoints], [models], and [routing] manually.")` without modifying any file.

#### Automatic Persistence Points
1. **Host `config.toml` (`arondir/config.py:load(path)`):**
   - Calls `new_text, changed = migrate_legacy_config_text(raw_text)`.
   - If `changed`, validates via `parse(new_text, path)` first, then writes `new_text` atomically back to `path` (temp file in `path.parent`, preserving original file permissions, `fsync`, `os.replace`, resolving symlink target if `path` is a symlink so symlinks aren't broken).
   - If the host file is on a read-only filesystem or lacks write permission (`PermissionError` / `OSError` with `EROFS`/`EACCES`/`EPERM`), prints a clear one-line notice to `stderr` and returns the migrated in-memory config so containerized read-only bind mounts still boot cleanly.
2. **Git-synced `arondir/config.toml` (`arondir/config_editor.py`):**
   - In `ConfigEditor.start(persist=...)`: if the Git snapshot (`arondir/config.toml`) is in legacy format (`migrate_legacy_config_text` returns `changed=True`), migrate it, validate against the (already migrated) host bootstrap via `self.validate(new_text)`, and when `persist=True` (`arondir serve`), commit the migrated file back to Git (`"Migrate Arondir configuration to multi-model format"`) and update `self.mirror`. When `persist=False`, activate the migrated config in memory without pushing.
   - In `ConfigEditor._snapshot()`: if `initial=True` (file not yet in Git and host file was read-only so it couldn't be rewritten on disk), apply `migrate_legacy_config_text` to the bootstrap text so the web editor opens directly in the new format.

### 5.3. Model Resolution Module (`arondir/models.py`)

```python
@dataclass(frozen=True)
class ResolvedModel:
    label: str                  # Profile label from [models.<label>]
    endpoint_name: str          # Endpoint key from [endpoints.<name>]
    endpoint_url: str           # Base URL
    api_key_env: str | None     # Env var name for Bearer auth, or None
    model: str                  # Upstream model ID
    reasoning_effort: str       # "default" | "low" | "medium" | "high"
    timeout: int                # Seconds (model stages/calls only)
    explicit_task: bool = False # True when matched via explicit [routing].<task>
```

Key helpers:
- `validate_models(config: dict) -> None`: validates `[endpoints]`, `[models]`, `[routing]`, rejects legacy top-level keys, and normalizes defaults (`reasoning_effort`, `timeout`).
- `endpoint_secret_envs(config: dict) -> list[str]`: returns all configured `api_key_env` names for `Trace` and `ConfigEditor` secret redaction.
- `resolve_model(config: dict, task: str | None = None, *, label: str | None = None) -> ResolvedModel`:
  1. If `label` is given, resolve `config["models"][label]` (raising `ValueError` if unknown).
  2. Otherwise, check `[routing]`:
     - For `task == "pr_review_verify"`: check `routing.get("pr_review_verify")`, then `routing.get("pr_review")`, then `routing["default"]`.
     - For any other `task`: check `routing.get(task)`, then `routing["default"]`.
     - Set `explicit_task = True` only when `task` itself is present in `routing`.
- `sandbox_model_id(profile: ResolvedModel) -> str`:
  - Returns `profile.model` when `re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", profile.model)` (preserving simple sandbox names when there is no `/` or `:`).
  - Otherwise (when `profile.model` contains `/` or `:`, such as OpenRouter IDs), returns `profile.label` (guaranteed `[a-z0-9][a-z0-9_-]{0,31}`, safe for both OpenCode `--model arondir/<id>` and Pi `--provider arondir --model <id>`).
- `resolve_api_key(api_key_env: str | None) -> str | None`:
  - Returns `None` when `api_key_env` is `None`.
  - Reads `os.environ.get(api_key_env)`. Raises `HarnessError(f"Missing or invalid environment variable {api_key_env} for model endpoint")` if unset, blank, or containing control characters (`\r`, `\n`, `\0`). Never includes the variable's value in the error.

### 5.4. Transport, Authentication & Sandbox Proxy (`arondir/sandbox.py`, `arondir/local_model.py`)

#### Endpoint Parsing (`_endpoint(value)`)
- Loopback hosts (`localhost` normalized to `127.0.0.1`, `127.0.0.1`, `::1`): allow `http` or `https`.
- Non-loopback hosts: require `https`, validate hostname (either a valid IP literal that is not unspecified, link-local, or multicast—allowing self-hosted LAN/Tailscale HTTPS GPU servers—or a valid ASCII DNS hostname without `%`), reject userinfo/query/fragment and `.`/`..` path segments.
- Return `(scheme, host, port, path)` pointing to `<base_path>/chat/completions`.

#### Host-Side Relay (`_ModelRequest` & `_model_socket` in `arondir/sandbox.py`)
- `_model_socket(path, endpoint, model, timeout, *, reasoning_effort=..., api_key_env=None, sandbox_model=None)`:
  - `sandbox_model` defaults to `model`.
  - `_ModelRequest.do_POST()` validates `payload.get("model") == self.server.sandbox_model`, rewrites `payload["model"] = self.server.model` (the real upstream model ID), applies `apply_reasoning(payload, self.server.reasoning_effort)`, builds request headers `{"Content-Type": "application/json"}` plus `Authorization: Bearer <token>` when `self.server.api_key_env` is set (resolved via `resolve_api_key` on the host), and opens an `HTTPConnection` or verified `HTTPSConnection` (`ssl.create_default_context()`).
  - Never follows HTTP redirects (`http.client` returns `3xx` directly; `_ModelRequest` records a diagnostic and relays the status).
  - If `resolve_api_key()` fails before connecting, records a safe diagnostic (env var name only, never value) and responds `502` to the sandbox client.

#### Host-Side Tool-Free Calls (`arondir/local_model.py`)
- `request_json(profile: ResolvedModel, messages, *, timeout_limit, max_bytes, retry_format=False)` resolves `_endpoint(profile.endpoint_url)`, attaches `Authorization: Bearer <token>` when `profile.api_key_env` is configured, uses `ssl.create_default_context()` for HTTPS, and never follows redirects.
- If `resolve_api_key()` fails, raises `HarnessError` with the env var name only (never the token).

### 5.5. Harness & Task Routing (`arondir/harness.py`, `arondir/pi_harness.py`, `arondir/workflow.py`, `arondir/cli.py`)

#### Scoped Model Selection on `Harness`
- `Harness.__init__(config, emit, *, session=None)` resolves its default `ResolvedModel` via `resolve_model(config)` and stores a per-instance `ContextVar[ResolvedModel | None]` (`_active_model`).
- `Harness.active_model` property returns `_active_model.get() or self._default_model`.
- `@contextmanager def model_context(self, profile: ResolvedModel)` sets `_active_model` for the duration of a task or review pass and restores the previous profile on exit.
- Properties `self.endpoint`, `self._endpoint_url`, `self.model`, `self.reasoning_effort`, `self.api_key_env`, `self.sandbox_model`, `self.model_label`, and `self.model_timeout` read from `self.active_model`, while `self.timeout` stays the top-level sandbox timeout (`config["timeout"]`) for non-model sandbox stages (`check`, `project_checks`, `_verification_workspace`, `measure`):
  - `Harness.ask()` configures OpenCode with `sandbox_model`, opens `_model_socket` with `endpoint`, `model` (upstream), `sandbox_model`, `reasoning_effort`, `api_key_env`, and `self.model_timeout`, and passes `timeout=self.model_timeout` to `self._run(...)`.
  - `Harness.reason()` calls `request_json(self.active_model, ..., timeout_limit=self.model_timeout)`.
  - `PiHarness.run()` configures `models.json` and `--model` with `self.harness.sandbox_model` and opens `_model_socket` with `self.harness.endpoint`, `self.harness.model`, `self.harness.sandbox_model`, `self.harness.reasoning_effort`, and `self.harness.api_key_env`.
  - `Harness.ask()`, `Harness.reason()`, and `PiHarness.run()` emit `model_label=active.label`, `model=active.model`, `endpoint=active.endpoint_name` on `sandbox_started` and `model_request` trace events.
- **Test-double compatibility:** `Workflow._model_context(profile)` checks `if hasattr(self.harness, "model_context"): return self.harness.model_context(profile)` and otherwise returns `nullcontext()`, ensuring fake harnesses in existing unit tests continue to work without signature changes.

#### Task-to-Model Binding
- **`Workflow._dispatch(job, action)` (`arondir/workflow.py`):**
  - Wraps execution in `with self.github_task(job_type), self._model_context(resolve_model(self.config, job_type)):` where `job_type` is `"implementation"`, `"pr_review"`, `"pr_maintenance"`, or `"autoresearch"`.
  - Thus:
    - Implementation jobs (planning, implementing, repairing, check discovery, own-PR maintenance) use `routing.implementation` → `default`.
    - Standalone PR maintenance jobs use `routing.pr_maintenance` → `default`.
    - Autoresearch jobs (goal interpretation, benchmark setup/review, Pi optimization loop, PR maintenance) use `routing.autoresearch` → `default`.
    - PR review jobs start under `routing.pr_review` → `default`, then override per pass and for Pass 2 verification (Section 5.6).
- **Auxiliary tasks:**
  - `draft_agent.py`: resolves `resolve_model(config, "chat")` and passes it (with bounded timeout) to `request_json`.
  - `config_editor.py`: resolves `resolve_model(active, "config_editor")` in `_complete`.
  - `run_diagnostics.py`: resolves `profile = resolve_model(config, "diagnostics")`. If `not profile.explicit_task and profile.reasoning_effort != "default"`, overrides `reasoning_effort` to `"low"` (preserving low-effort diagnostic behavior by default while respecting explicit `routing.diagnostics` profiles).
- **Review benchmark CLI (`arondir/review_benchmark.py`):** updated to construct configs using `[endpoints]`, `[models]`, and `[routing]` (optionally accepting `--api-key-env` if needed for remote benchmarking).

### 5.6. Review Rules Model Selection & Pass Grouping (`arondir/review_rules.py`, `arondir/review.py`)

#### Rule `model` Field
- Add `model: str | None = None` to `ReviewRule`.
- Accepted in:
  - YAML frontmatter of `<rules_dir>/*.md` and `.arondir/reviews/*.md` (`_MD_FRONTMATTER_KEYS` adds `"model"`).
  - `[rules.<id>]` in `<rules_dir>/review.toml` and `.arondir/review.toml` (`_GLOBAL_TOML_KEYS` and `_REPO_TOML_KEYS` add `"model"`).
- Validation (`_validate_rule_field`):
  - String matching `^[a-z0-9][a-z0-9_-]{0,31}$`, OR empty string `""` (which explicitly resets an inherited model override back to `None` / default `pr_review` model).
  - Non-string or invalid label raises `ValueError("Rule model must match [a-z0-9][a-z0-9_-]{0,31} or be empty")`, which `review_rules.py` turns into a `review_rules_warning` without aborting the review.
- Layer precedence & `locked`:
  - Built-in rules have `model = None`.
  - Global rules (`<rules_dir>`) can set `model` on new or built-in rules, and can set `locked = true`.
  - Repo `.arondir/reviews/*.md` and `.arondir/review.toml` can set `model` on repo-defined or unlocked rules.
  - If a global rule has `locked = true`, repo overrides (including `model`) are ignored and emit `review_rule_locked_override_ignored`, matching existing `locked` semantics.
  - When a repo `.arondir/reviews/<id>.md` extends an unlocked trusted rule as an addendum, its frontmatter does not overwrite trusted fields (existing behavior); repo overrides of unlocked trusted rule metadata happen through `.arondir/review.toml` `[rules.<id>]`.

#### Resolving Unknown Labels in Rules
- `resolve_review_rules(..., available_models: Collection[str] | None = None)`:
  - After merging layers and filtering active rules, if `available_models is not None`:
    - For each active rule with `rule.model is not None` and `rule.model not in available_models`:
      - Append `("review_rules_warning", {"path": rule.source, "rule_id": rule.id, "reason": f"unknown model label '{rule.model}'"})`.
      - Set `rule.model = None` (falls back cleanly to `pr_review` default).

#### Pass Grouping by `(pass_name, effective_model)`
- Update `plan_review_passes(rules, *, max_passes=4, default_model: str | None = None)`:
  - For each enabled rule, compute `effective_model = rule.model or default_model`.
    - When a rule explicitly specifies the same label as `default_model` (e.g. `routing.pr_review = "or-fast"` and rule sets `model = "or-fast"`), normalize so it groups into the **same** pass as rules with `model = None`—no redundant LLM call.
  - Group enabled rules by `(rule.pass_name, effective_model)`.
  - Ordering:
    1. `("default", default_model)` first if present.
    2. Remaining `("default", m)` groups sorted by `m`.
    3. Named passes `(pass_name, effective_model)` sorted by `(pass_name, "" if effective_model == default_model else (effective_model or ""))`.
  - Overflow capping (`len(groups) > limit`):
    - Keep `("default", default_model)` as the overflow bucket plus up to `limit - 1` other groups in deterministic order.
    - Overflow rules merge into `("default", default_model)` (clearing their per-rule `model` to `None` on the overflow copy so the bucket runs coherently under `default_model`) and `capped = True` is returned.
  - Return shape remains `tuple[list[tuple[str, list[ReviewRule]]], bool]` so existing callers stay compatible: every rule inside a returned `(pass_name, pass_rules)` group shares one effective model (`pass_rules[0].model or default_model`).

#### Execution in `arondir/review.py`
- Resolve `default_review_profile = resolve_model(self.config, "pr_review")` and `verify_profile = resolve_model(self.config, "pr_review_verify")`.
- Pass `available_models=set(self.config["models"].keys())` to `resolve_review_rules(...)`.
- Pass `default_model=default_review_profile.label` to `plan_review_passes(...)`.
- For each `(pass_name, pass_rules)` in `passes`:
  - Determine `pass_label = next((r.model for r in pass_rules if r.model), None)` and `pass_profile = resolve_model(self.config, label=pass_label) if pass_label else default_review_profile`.
  - Allow questions only on the first `"default"` pass (`allow_question = (pass_name == "default" and not seen_default_pass)`).
  - Tag findings with `_pass = f"{pass_name}@{pass_profile.label}"` so cross-pass deduplication in `_merge_findings()` recognizes findings from distinct model passes even when both had `pass = "default"`.
  - Run `self._ask_structured(...)` inside `with self._model_context(pass_profile):`, emitting `model_label=pass_profile.label` on the workflow event.
- For Pass 2 blocker verification (`_run_verification_pass`):
  - Run inside `with self._model_context(verify_profile):`.
- For final wording cleanup (`review_text.edit`):
  - Runs under the outer `pr_review` task model context (`default_review_profile`).

### 5.7. Secret Redaction, Config Editor & Settings Reference

- **`arondir/cli.py` (`_trace`):** include `endpoint_secret_envs(config)` in `Trace(..., secret_names=...)` so all configured API keys (including `OPENROUTER_API_KEY` or custom env var names) are scrubbed from traces, session logs, and alerts.
- **`arondir/config_editor.py`:**
  - Include `endpoint_secret_envs(bootstrap)` in `ConfigEditor.secrets` so pasted API keys are rejected before saving.
  - In `ConfigEditor.validate(text)`: enforce `draft.get("endpoints", {}) == self.bootstrap.get("endpoints", {})` with error `"endpoints must match the deployment"`. Allow `[models.*]` and `[routing]` to be edited freely as long as every model references a deployed endpoint and every routing entry references a defined model.
  - Update `_PROMPT` to instruct the config assistant to preserve `[endpoints.*]` (set on the host) alongside `owner`, `data_dir`, `specs_url`, `specs_branch`, and `[github.app]`.
- **`arondir/config_schema.py` & `arondir/dashboard_config.py`:**
  - Replace top-level `endpoint`, `model`, `reasoning_effort` in `SCHEMA` with `endpoints` (object mapping endpoint names to `{url, api_key_env}`), `models` (object mapping labels to `{endpoint, model, reasoning_effort, timeout}`), and `routing` (table of recognized task keys with `default` required).
  - Update `_reference()` in `dashboard_config.py` to render `[endpoints.<name>]`, `[models.<label>]`, and `[routing]` cleanly in the Config page's reference accordion without breaking existing HTML/CSS rules.
- **Documentation & Examples:**
  - Update `config.example.toml` to use `[endpoints.*]`, `[models.*]`, and `[routing]` (showing local + commented OpenRouter example).
  - Update `README.md` and `docs/automatic-reviews.md` for multi-model configuration, automatic migration, and the rule `model` field.

## 6. Testing Strategy

- **Unit tests (`tests/test_models.py`):**
  - Config parsing & strict schema validation for `[endpoints.*]`, `[models.*]`, `[routing]`, rejection of top-level legacy keys in `parse()`, and invalid cases (remote `http://`, metadata/link-local IPs, credentials in URL, unknown endpoint reference, unknown routing label, invalid label/env var syntax, missing `routing.default`).
  - Automatic migration (`migrate_legacy_config_text`, `config.load`, and `ConfigEditor.start`): comment/formatting preservation, round-trip verification, atomic host rewrite, graceful read-only mount fallback, Git commit on `ConfigEditor.start(persist=True)`, and rejection of mixed legacy+new configs.
  - Resolution precedence (`explicit label` > `task` > `pr_review_verify -> pr_review` > `default`), `sandbox_model_id` aliasing for slash/colon OpenRouter IDs vs plain IDs, and `resolve_api_key` missing/invalid env var errors.
- **Transport & sandbox tests (`tests/test_sandbox.py`, `tests/test_local_model.py`, `tests/test_harness.py`, `tests/test_pi_harness.py`):**
  - `_ModelRequest` and `local_model.request_json` attach `Authorization: Bearer <token>` from env var, rewrite `sandbox_model` → upstream `model` (including `anthropic/claude-sonnet-4.6` and `:nitro`), reject `3xx` redirects without following, accept loopback `http://` + `api_key_env` and LAN/remote `https://`, reject non-loopback `http://` and link-local/unspecified IPs, and keep secrets out of sandbox env/files/diagnostics.
  - Per-model `timeout` bounds model calls/stages while leaving non-model sandbox verification/check timeouts on top-level `timeout`.
  - `Trace` scrubs configured `api_key_env` values.
- **Config editor & UI tests (`tests/test_config_editor.py`, `tests/test_ui_consistency.py`):**
  - `ConfigEditor.validate()` rejects adding/modifying/removing `[endpoints.*]` while allowing edits to `[models.*]` and `[routing]`.
  - `ConfigEditor` rejects drafts containing any `api_key_env` secret value.
  - `ConfigEditor.start()` auto-migrates a legacy Git `arondir/config.toml` and commits the migrated config when `persist=True`.
  - `/config` renders the updated settings reference and passes `test_ui_consistency.py`.
- **Review rules & workflow tests (`tests/test_review_rules.py`, `tests/test_review_passes.py`, `tests/test_workflow.py`):**
  - Global and repo rule `model` field parsing, `locked = true` enforcement, empty-string reset, and unknown-label warning + fallback.
  - `plan_review_passes()` grouping by `(pass_name, effective_model)`, deduplicating explicit default label with omitted label, deterministic ordering, and `max_passes` overflow merging.
  - End-to-end review execution routing different passes to different models and Pass 2 verification to `pr_review_verify`.
  - Workflow task dispatch routing `implementation`, `pr_review`, `pr_maintenance`, `autoresearch`, `chat`, `config_editor`, and `diagnostics` to their configured models.
- **Existing test suite update:** migrate the ~20 existing test files constructing synthetic config dicts/TOML to the new `[endpoints]`/`[models]`/`[routing]` shape and run the full `uv run pytest -q` suite.

## 7. Left to the Builder

- Exact helper decomposition inside `arondir/models.py` and error message phrasing (provided secret values are never exposed and test expectations remain clear).
- Whether `dashboard_config.py`'s `_reference()` displays dynamic sub-tables as `[endpoints.<name>]` / `[models.<label>]` sections or nested `<dl>` rows within the existing settings reference markup.
- Exact event field names on `review_pass` / `sandbox_started` trace entries, as long as `model_label`, `model`, and `endpoint` are recorded and redacted through `Trace`.
