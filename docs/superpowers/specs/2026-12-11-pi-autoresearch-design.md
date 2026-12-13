# Pi-Autoresearch Support in Arondir

## Intent and Why

Arondir currently handles bounded, one-shot `implementation` and `pr_review` assignments driven by OpenCode. Many valuable engineering tasks do not have a fixed implementation upfront—they are iterative optimization loops ("make the test suite faster", "shrink the bundle", "reduce query latency") where an agent tries hypotheses, benchmarks each change, keeps improvements, reverts regressions, and repeats over many iterations.

[`davebcn87/pi-autoresearch`](https://github.com/davebcn87/pi-autoresearch) already implements this autonomous experiment loop cleanly as an extension and skill package for the `pi` coding agent (`.auto/prompt.md`, `.auto/measure.sh`, `.auto/checks.sh`, `.auto/config.json`, `.auto/log.jsonl`, and git-backed keep/discard/finalize mechanics). Rather than reimplementing an optimization loop from scratch, Arondir should run upstream `pi-autoresearch` natively as a first-class job type—giving operators a way to spawn jobs (from the web UI, CLI, or specs queue), track live experiment progress, cancel runaway runs safely, and receive clean reports and PRs.

## Goals, Non-Goals, and Anti-Goals

### Goals
- Run upstream `davebcn87/pi-autoresearch` via `pi` inside Arondir's existing sandboxed, local-model, offline execution boundary.
- Support spawning, tracking, and cancelling autoresearch jobs through the Arondir web UI, CLI, and Git specs queue.
- Stream and persist structured experiment progress (baseline, best metric, iteration log, kept/discarded/crash counts, elapsed time) live while a job runs.
- Report results cleanly via the dashboard UI, an optional GitHub PR containing the winning changes, and optional completion email notifications.
- Expose a clean, stable job-inbox/state and HTTP JSON contract so a separate general-purpose Arondir MCP server (being designed in parallel) can plug directly into autoresearch jobs without duplicating execution logic.

### Non-Goals
- Reimplementing `pi-autoresearch`'s loop state machine, prompt skill, or metric parser inside OpenCode.
- Building an autoresearch-only MCP server or OpenCode subagent in this project (covered by the parallel general MCP server project).
- Running multiple concurrent GPU-backed jobs in parallel (Arondir remains single-active-job under `worker.lock`).
- Interactive terminal streaming or mid-run chat steering from the web UI (start and cancel are sufficient for v1).
- Re-running the autoresearch optimization loop in response to GitHub PR review comments.

### Anti-Goals
- Weakening Arondir's credential separation by exposing `GH_TOKEN`, host networking, or writable `.git` credentials to the web dashboard or the model sandbox.
- Requiring runtime internet access inside the sandbox to fetch npm packages, `pi`, or `pi-autoresearch`.
- Opening noisy PRs when no experiment actually improved the target metric or when verification fails.
- Leaking private workspace paths, `.auto/` scratch files, or coordination metadata into published Git commits or PR descriptions.

## Constraints and Security Invariants

1. **Sandbox & model boundary:** `pi` and all repository benchmarks run inside `bwrap` with `--unshare-all`, no external network, and model traffic routed strictly through `_model_socket` to the configured loopback OpenAI-compatible endpoint (`http://127.0.0.1:18491/v1`).
2. **Git credential isolation:** Authenticated Git operations (`TargetGit.control`) and `gh` stay exclusively in the Python controller. The sandbox never sees remote URLs, credentials, hooks, or host Git configuration.
3. **Two-container dashboard isolation:** In Nori deployments, the web-exposed dashboard container remains `--read-only` rootfs, `--cap-drop ALL`, `no-new-privileges`, with no `GH_TOKEN` and no host network access.
4. **Verification before publication:** A PR is only pushed after Arondir strips `.auto/` artifacts, transfers the winning tree into `TargetGit.control`, verifies no escaping symlinks or stray `.git` directories exist, passes Arondir's configured/discovered verification checks in a fresh verification sandbox, and passes `_public()` content sanitization.
5. **Minimal Python dependencies:** Keep the Python package's runtime dependencies unchanged (Python 3.11+ stdlib + PyYAML).
6. **Restart recovery:** Follow Arondir's intent-before-write rule for GitHub branch pushes and PR creation, and retain workspace/state safely across interruptions.

## Approaches Considered

1. **First-class `pi-autoresearch` worker + volume-isolated Dashboard UI *(Selected)***
   - Bundle pinned Node.js + `pi` + `davebcn87/pi-autoresearch` in the worker image and drive `pi --mode rpc` inside `bwrap` with a disposable remote-free local `.git` repository and the existing `_model_socket` relay.
   - Extend the dashboard container with a narrow read-write `inbox/` mount and read-only `autoresearch-state/` + `meta/` mounts on the shared state volume so the UI can submit, track, and cancel jobs without touching `GH_TOKEN` or host networking.
   - **Trade-offs:** Adds Node + `pi` + `pi-autoresearch` to the container image and introduces a small atomic-file inbox protocol between dashboard and worker. In return, Arondir runs upstream `pi-autoresearch` verbatim while preserving every existing security boundary.

2. **Merge the Dashboard UI and job API into the worker container**
   - Serve HTTP routes directly from the worker process so UI submissions go straight into memory/state without file IPC.
   - **Trade-offs:** Simpler IPC, but exposes the container holding `GH_TOKEN` and `--network host` directly to the published HTTP port, breaking Nori's two-container isolation.

3. **Queue/CLI-only (keep dashboard strictly read-only)**
   - Add `work_type: autoresearch` to the worker and CLI/Git specs queue, display results in the read-only dashboard, and omit UI job submission/cancellation.
   - **Trade-offs:** Zero new web write surface, but does not satisfy spawning and managing jobs via the UI.

**Why Approach 1:** The user specifically wants to run upstream `pi-autoresearch` rather than reimplement it, and wants UI-driven job spawning, live tracking, and result reporting. Approach 1 satisfies all of those while preserving Arondir's existing container and credential boundaries.

## Architecture and Design

### 1. Job Model (`work_type: autoresearch`)

Extend `coordination.WORK_TYPES` with `"autoresearch"`. An autoresearch assignment has:

- **Required metadata:**
  - `work_type: autoresearch`
  - `target_repo: owner/repo` (validated against `allowed_repos`)
  - Non-empty Markdown body describing the optimization goal, constraints, and scope.
- **Optional metadata (validated and clamped against operator config ceilings):**
  - `base_branch`: target branch to start from (defaults to the repository's default branch).
  - `public_title`: optional public-safe PR title override (used when `open_pr: true` so private goal prose is never copied verbatim into public GitHub).
  - `max_iterations`: positive integer cap on experiments (defaults to `autoresearch.default_max_iterations`, clamped to `autoresearch.max_iterations_limit`).
  - `max_minutes`: positive integer wall-clock budget for the run (defaults to `autoresearch.default_max_minutes`, clamped to `autoresearch.max_minutes_limit`).
  - `open_pr`: boolean controlling whether to push a branch and open a PR when an improvement is kept (defaults to `autoresearch.default_open_pr`, `true`).
  - `measure_cmd`: optional shell command for benchmarking (if omitted, `pi-autoresearch`'s setup skill discovers/creates `.auto/measure.sh`).
  - `checks_cmd`: optional correctness guardrail command for `.auto/checks.sh` (and fallback pre-PR verification check when the repo has no `[checks]` entry or auto-discovered checks).
  - `metric_name`, `metric_unit`, `metric_direction` (`lower` | `higher`): optional hints passed into the kickoff prompt if the user wants to specify the primary metric upfront.

#### Input Sources
All four input sources produce the same `Job` abstraction and share `worker.lock`:
1. **UI / Inbox (`data_dir/inbox/`):** Atomic JSON job files created by the dashboard (or CLI/future MCP server). The worker claims pending inbox jobs into `data_dir/assignments/<key>.json` (same local record model as manual jobs) and removes or marks the inbox entry processed.
2. **CLI convenience command:**
   - `arondir autoresearch --repo owner/repo --goal "..." [--base BRANCH] [--max-iterations N] [--max-minutes M] [--no-pr] [--measure-cmd CMD] [--checks-cmd CMD] [--now]`
   - Without `--now`, writes an inbox job and prints its `job_id`. With `--now`, executes immediately under `worker.lock` (matching `arondir run FILE`).
   - `arondir autoresearch status [JOB_ID]` and `arondir autoresearch cancel JOB_ID`.
3. **Manual Markdown file:** `arondir run my-opt.md` with YAML frontmatter `work_type: autoresearch`.
4. **Git specs queue:** `<project>/requirements/*.md` with `work_type: autoresearch` (same remote claim and status updates as implementation specs).

#### Priority and Scheduling
- When `arondir run` runs without an explicit file argument, it checks pending inbox jobs and Git-queued jobs under `worker.lock`. Pending inbox jobs (explicitly submitted by an operator via UI/CLI) are prioritized ahead of idle polling, and an already-claimed in-progress job always resumes first.
- `arondir monitor` tracks open autoresearch PRs (`implementation_status: pr_open`) strictly to observe terminal transitions (`merged` → `completed/merged`, closed unmerged → `blocked`), without running review-repair loops against them.

### 2. Packaging `pi` and `pi-autoresearch`

- **Container image (`Dockerfile`):**
  - Install a checksum-verified Linux Node.js runtime (amd64/arm64) and a lockfile-pinned offline bundle of `pi` (`@mariozechner/pi-coding-agent` / current upstream package) and `davebcn87/pi-autoresearch` under `/opt/pi/` (immutable, readable by UID 10001).
  - Copy upstream license notices into `/usr/share/doc/` alongside `opencode-LICENSE`.
- **Source installs:**
  - Configurable `pi_bin` and `extension_path` under `[autoresearch]` in `config.toml`, falling back to `shutil.which("pi")` and standard install/toolchain paths. If `pi` or the extension is missing when an autoresearch job runs, fail with a clear `HarnessError` diagnostic.
- **Early verification requirement:**
  - During implementation, verify `pi --mode rpc` against a pinned version of `davebcn87/pi-autoresearch` with a local mock OpenAI-compatible server to confirm exact CLI flags, `models.json` schema, `/autoresearch` RPC kickoff, `loop-state.ts` multi-turn continuation without a TUI, and clean abort semantics.

### 3. Sandbox and Disposable Git Boundary (`PiHarness`)

`pi-autoresearch` requires a real Git repository inside `/workspace` to run `git add`/`git commit` on kept experiments, `git checkout`/`git clean` on discarded/crashed experiments, and `.git/info/exclude` for `.auto/`.

To satisfy this without weakening Arondir's security boundary:
1. **Controller prepares target snapshot:** `TargetGit` fetches `base_branch` (or default branch) into `controller/` and copies the clean file tree (no `.git`) into `work/`, exactly as today.
2. **Disposable local `.git` in `work/`:** For `autoresearch` jobs only, the controller runs `git init --template=`, sets `core.hooksPath=/dev/null`, `commit.gpgsign=false`, `core.fsmonitor=false`, and a local committer identity (`Arondir <arondir@example.invalid>`), with **no remotes and no credentials**, and makes one baseline commit (`"Arondir autoresearch baseline"`).
3. **Sandbox mounts:** `PiHarness` launches `bwrap` with the exact same isolation as `Harness._run()` (`--unshare-all`, `--unshare-user`, `--disable-userns`, `--clearenv`, no network, `_model_socket` loopback relay on `127.0.0.1:18491`, read-only `toolchains`, and optional `auto_prepare` `_project_mounts(runtime)`), with two targeted differences:
   - `/workspace/.git` is **not** masked (it is the disposable local repo inside `work/`). OpenCode and verification sandboxes continue to mask `/workspace/.git` unconditionally.
   - Read-only mounts for `/opt/pi` (Node + `pi` + `pi-autoresearch`) and a generated `$HOME/.pi/agent/models.json` defining provider `arondir` (`api: "openai-completions"`, `baseUrl: "http://127.0.0.1:18491/v1"`, pinned to `config["model"]`).
4. **Seeding `.auto/`:** Before launching `pi`, the controller writes `.auto/config.json` with `{"maxIterations": max_iterations}` (and ensures `.auto/` is listed in `work/.git/info/exclude`). User-supplied `measure_cmd`, `checks_cmd`, and metric hints are included in the `/autoresearch` prompt so `pi-autoresearch`'s own setup flow configures `.auto/prompt.md`, `.auto/measure.sh`, and `.auto/checks.sh` consistently.
5. **Extracting winning work:** When the run stops:
   - Read `work/.auto/log.jsonl` (supporting fallback `work/autoresearch.jsonl` if an older schema is present) to identify the best kept experiment commit SHA (if any).
   - Reset `work/` cleanly to that kept commit SHA (discarding any uncommitted partial edit from a timed-out or cancelled iteration).
   - Remove `.auto/` (and any `.pi*` runtime files) from the staged transfer, validate there are no nested `.git` directories beneath root and no escaping symlinks, and transfer the resulting clean file tree into `TargetGit.control`.
   - `TargetGit.control` computes the real diff against `base_sha`. If empty, treat as no improvement.

### 4. Headless RPC Driver, Budgets, Live Progress, and Cancellation

- **Driving `pi --mode rpc`:**
  - Start `pi --mode rpc --provider arondir --model <model> -e <extension_path>` inside `bwrap` via the existing loopback relay launcher.
  - Send the initial RPC prompt command `/autoresearch <goal + optional hints>` over stdin.
  - Read JSONL events from stdout asynchronously (using `selectors`), emitting sanitized summary events (`pi_event`, tool calls, turn completions, token usage) to `Trace` (`run-*.jsonl`).
  - `_model_socket` deadline is set to `max_minutes * 60` (independent of OpenCode's single-stage `timeout`).
- **Live experiment tailing:**
  - While `pi` runs, a lightweight watcher in the controller checks `work/.auto/log.jsonl` (and `work/autoresearch.jsonl`) every ~2 seconds.
  - Whenever new JSONL lines appear (or status changes), the controller atomically writes a sanitized snapshot to `data_dir/autoresearch-state/<job_id>.json`.
- **Stopping conditions:**
  1. **Natural completion:** `pi` settles after reaching `maxIterations` or concluding the loop (`agent_settled` / process exit 0).
  2. **Wall-clock budget exceeded:** Controller sends RPC abort (and `/autoresearch off`), waits up to 30 seconds for graceful settle, then terminates the sandbox process group. Any previously kept experiments are still preserved and eligible for reporting/PR.
  3. **Operator cancellation:** Controller polls `data_dir/inbox/cancel-<job_id>.json` every ~2 seconds during execution. On cancellation, it performs the same graceful abort sequence, marks the job `cancelled`, and preserves the experiment log (by default, a cancelled job does **not** open a PR, though its kept commits and summary remain visible in state/dashboard).
  4. **Crash / interruption recovery (finalize-on-restart):** If the worker container stops or crashes mid-run (e.g., Nori deploy's `docker stop --time 60`), `work/` and `.auto/log.jsonl` survive on the persistent state volume. On the next `arondir run`, Arondir treats the interrupted run like a budget stop rather than trying to resume mid-loop: if `.auto/log.jsonl` already has kept commits, Arondir resets `work/` to the best kept commit, runs final verification, and reports/opens a PR (`stop_reason: interrupted_finalized`); if zero experiments were kept, it transitions to terminal `failed` (`stop_reason: interrupted`).
  5. **Failure & retry semantics (terminal by default):** Add `"failed"` and `"cancelled"` to autoresearch terminal handling (and `coordination.TERMINAL` for `work_type: autoresearch`). Once `pi` has started, harness errors, `pi` crashes, and final verification failures transition the job to terminal `failed` with an alert instead of entering Arondir's 15-minute `technical_failure` retry loop (preventing broken multi-hour GPU jobs from looping automatically). Pre-run `PreparationBlocked` and GitHub push/PR `_intent` recovery continue using Arondir's existing recovery paths.

### 5. Volume-Isolated Dashboard UI and HTTP API

#### Shared State Volume Layout
```
/var/lib/arondir/
├── logs/                    # mounted RO in dashboard (existing)
├── autoresearch-state/      # mounted RO in dashboard (sanitized per-job JSON snapshots)
├── meta/                    # mounted RO in dashboard (allowed-repos.json + limits written by worker)
├── inbox/                   # mounted RW in dashboard (job-*.json and cancel-*.json)
├── assignments/             # worker-only
├── targets/                 # worker-only
└── ...
```

- **Nori deployment (`deploy/nori-deploy.sh`):**
  - Pre-creates `logs`, `autoresearch-state`, `meta`, and `inbox` directories (mode `0700`, owned by UID 10001) on `${SERVICE}-state` before launching the dashboard container.
  - Mounts `logs`, `autoresearch-state`, and `meta` as `readonly` volume subpaths, and `inbox` as the single writable subpath. The dashboard container retains `--read-only`, `--cap-drop ALL`, `no-new-privileges`, and `--network "$NORI_PUBLISH_NETWORK"`.
- **Prompt worker wakeup (`deploy/container-entrypoint`):**
  - Instead of sleeping unconditionally for `ARONDIR_POLL_SECONDS` (600s), sleep in short increments (e.g., 5s) and immediately trigger `arondir run` whenever `inbox/` contains a pending `job-*.json`, while running remote queue polling and `arondir monitor` on the normal `ARONDIR_POLL_SECONDS` cadence.
- **Dashboard pages & JSON API (`arondir/dashboard.py`):**
  - Keep `/` (Worker activity) and `/runs/<id>` intact, and add a top navigation bar switching between **Activity** and **Autoresearch**.
  - **Zero-JS HTML UI routes (CSP `default-src 'none'` preserved):**
    - `GET /autoresearch`: Lists active, queued, and recent autoresearch jobs (status pill, repo, goal summary, iteration progress, baseline → best metric delta, kept count, elapsed time, PR link) plus a **New Autoresearch Job** HTML form (`POST /autoresearch/new` → `303 See Other` to `/autoresearch/<job_id>`). Form fields: repo selector/input constrained by `meta/allowed-repos.json`, goal textarea, optional `public_title`, base branch, `max_iterations`, `max_minutes`, `open_pr` toggle, optional `measure_cmd`/`checks_cmd`.
    - `GET /autoresearch/<job_id>`: Live detail view (auto-refreshes via `<meta http-equiv="refresh">` every 5s while running, 15s when idle) with metric summary cards, inline SVG metric trend chart, full experiment table (`#`, `status`, `metric`, `delta`, `duration`, `commit`, `description`), stop reason, PR link, and an HTML **Cancel** form (`POST /autoresearch/<job_id>/cancel` → `303 See Other`).
  - **JSON API (for non-browser/automation clients, keeping the dashboard secret-free):**
    - `GET /api/autoresearch/jobs` — list jobs (queued inbox + state snapshots) and allowed repo/limit metadata.
    - `POST /api/autoresearch/jobs` — requires `Content-Type: application/json`, validates payload against `meta/allowed-repos.json` and configured limits, writes atomic `inbox/job-<uuid>.json`, returns `201` with `job_id`.
    - `GET /api/autoresearch/jobs/<job_id>` — full structured job status & experiment history.
    - `POST /api/autoresearch/jobs/<job_id>/cancel` — requires `Content-Type: application/json`, validates `job_id`, writes atomic `inbox/cancel-<job_id>.json`, returns `202`.
    - **Auth boundary:** The dashboard container stays zero-secret (no `--env-file`, no internal API keys), relying on Nori's proxy auth or loopback/private network access. The parallel MCP server can integrate directly via the shared `inbox/` + `autoresearch-state/` filesystem or via the HTTP API behind Nori/private-network auth without changing the dashboard's zero-secret posture.
  - **Write endpoint hardening:** Enforce strict body size limits (64 KiB). HTML form POSTs require a matching same-origin `Origin`/`Referer` and a per-process HMAC/random CSRF token (stored in an `HttpOnly; SameSite=Strict` cookie + hidden form input). JSON `POST` routes require `Content-Type: application/json` and reject cross-origin `Origin` headers (blocking browser CSRF). Strictly validate repo names, branch names, and integer bounds, reject symlinks/path traversal, and preserve strict CSP (`default-src 'none'`; no scripts).

### 6. Result Reporting and PR Publication

- **State snapshot (`autoresearch-state/<job_id>.json`):**
  Contains `job_id`, `repo`, `base_branch`, `goal_summary`, `status` (`queued` | `researching` | `verifying` | `pr_open` | `completed` | `cancelled` | `failed` | `blocked`), `stop_reason`, `started_at`, `finished_at`, `iterations_completed`, `max_iterations`, `max_minutes`, `metric` (`name`, `unit`, `direction`, `baseline`, `best`, `delta_pct`), `kept_count`, `discarded_count`, `crashed_count`, `experiments` (bounded sanitized list), `branch`, `head`, `pr_url`, `verification_summary`, and `run_id`. Cleaned up alongside `retention_days`.
- **Pre-run check resolution, verification, and GitHub PR (`workflow.py`):**
  - **Fail-fast check resolution before launching `pi`:**
    - Resolve verification commands from configured `[checks]` (repo-specific or `"*"`), then auto-discovered `pnpm` checks (if `auto_prepare` is enabled), then the job's explicit `checks_cmd` as fallback.
    - When `open_pr: true` and **none** of those produce a verification command, fail fast immediately (before spending GPU time on `pi`) with an actionable blocker/failure stating that `open_pr: true` requires configured `[checks]`, auto-discovered checks, or `checks_cmd`.
    - When `open_pr: false`, allow running even without verification commands (still running `auto_prepare` for `pnpm` repos so benchmarks have Node/pnpm available, and skipping the pre-PR verification gate).
  - **Verification & PR publication when `open_pr: true` and at least one improvement was kept:**
    1. Run the resolved verification commands on the winning clean tree in Arondir's read-only-runtime verification sandbox (same as `implementation` jobs). If verification fails, do **not** open a PR—transition the job to terminal `failed` (`stop_reason: verification_failed`), retain the experiment log and diagnostics, and alert the operator.
    2. Construct the public PR title and body without echoing private spec prose or raw local shell commands:
       - Title: `public_title` if supplied, otherwise `"Autoresearch: optimize <metric_name> (<baseline> → <best>)"` (falling back to `"Autoresearch optimization (<kept_count> kept experiments)"`).
       - Body: Metric summary (`baseline → best`, percentage delta, iterations run), Markdown table of kept experiment descriptions from `.auto/log.jsonl`, and a generic verification count (`"<N> verification checks passed."`).
       - Run **both** `_public()` and `_private_content()` on the PR title, PR body, and Git diff (preserving Arondir's existing privacy boundary uniformly for both queued and manual/inbox jobs).
    3. Persist push/PR intent before calling GitHub (`_intent`), push `arondir/autoresearch-<job_id[:12]>` via `TargetGit.control`, and open/recover the PR idempotently.
    4. Record `implementation_pr` and `implementation_status: pr_open`.
  - When zero improvements are kept (or `open_pr: false`), complete cleanly (`status: completed`, `stop_reason: no_improvement` or `completed_no_pr`) with no PR opened.
- **Email notifications (`telemetry.py` / `email_template.py`):**
  - When `[email] enabled = true` and `autoresearch.notify_on_complete = true`, send a parchment-styled completion report summarizing the repo, metric delta, kept experiments count, stop reason, and PR URL (if any). Failures and blockers continue using existing fault alerts.

### 7. Configuration (`config.toml`)

Add an optional `[autoresearch]` table with safe defaults so existing configs continue working without changes:

```toml
[autoresearch]
enabled = true
# Optional overrides for source installs; container image provides /opt/pi.
# pi_bin = "/opt/pi/bin/pi"
# extension_path = "/opt/pi/pi-autoresearch"
default_max_iterations = 25
max_iterations_limit = 100
default_max_minutes = 60
max_minutes_limit = 480
default_open_pr = true
notify_on_complete = true
```

## Verification and Testing Strategy

- **Unit tests (offline, fast, deterministic):**
  - Fake `pi` RPC fixture exercising: normal multi-iteration loop, keep/discard/crash commits in disposable `.git`, `.auto/log.jsonl` live tailing, stripping `.auto/` before `TargetGit.control` staging, `max_iterations` stop, wall-clock timeout graceful abort, live cancel marker handling, empty-diff (`no_improvement`) completion, verification failure blocking PR creation, PR creation + restart recovery after PR open, and `_public()` redaction.
  - Dashboard tests exercising: UI rendering (`/autoresearch`, `/autoresearch/<id>`), `POST /api/autoresearch/jobs` allowlist & limit enforcement, CSRF/origin validation, atomic inbox writes, cancellation markers, and read-only behavior when `inbox/` is absent.
  - Config & coordination tests for `work_type: autoresearch`, `[autoresearch]` validation, inbox claiming, and `arondir autoresearch` CLI subcommands.
- **Container smoke test (`.github/workflows/test.yml`):**
  - Extend the Docker `image` CI job with `ARONDIR_REQUIRE_PI_TESTS=1` to run the real packaged `pi` + `pi-autoresearch` inside `bwrap` against a temporary loopback mock OpenAI-compatible server, proving the packaged runtime, `models.json`, disposable `.git`, and RPC loop work end-to-end in the container.

## Decisions Made (Builder Calls to Confirm)

- **Zero-secret dashboard & zero-JS UI:** HTML forms (`POST /autoresearch/new`, `/autoresearch/<id>/cancel`) use CSRF tokens + `303` redirects under the existing `default-src 'none'` CSP; JSON API routes (`/api/autoresearch/*`) require `Content-Type: application/json` and stay secret-free behind Nori/loopback auth. The parallel MCP server can use either the shared `inbox/`/`autoresearch-state/` files or the HTTP API.
- **Finalize-on-restart & terminal failures:** An interrupted worker run finalizes any already-kept commits instead of trying to resume mid-loop, and post-launch harness/verification failures end as terminal `failed` rather than entering Arondir's 15-minute auto-retry loop.
- **Strict PR privacy (`_public` + `_private_content`):** Autoresearch PR titles/bodies are built from `public_title` (or metric delta), kept experiment descriptions, and a check count—never raw spec prose or shell commands—so `_private_content()` stays enforced for public repos.
- **Fail-fast check resolution:** `open_pr: true` requires `[checks]`, auto-discovered checks, or `checks_cmd` before `pi` starts (avoiding wasted GPU time), and Arondir runs those checks in a fresh verification sandbox before pushing; `open_pr: false` allows check-free exploration runs.
- **Cancelled runs do not open a PR by default:** If an operator cancels a job mid-run, the best kept commit and full experiment log are preserved in `autoresearch-state/` and the workspace, but Arondir won't auto-publish a PR for a cancelled run.
- **Autoresearch PRs are tracked for merge/close only:** `arondir monitor` observes when an autoresearch PR merges or closes, without triggering automated review-comment follow-ups.
- **Inbox jobs take priority over idle polling, never interrupting an active run:** Submitting a job wakes the worker within ~5s if idle; if another job is running under `worker.lock`, the new job stays `queued` in the dashboard until the lock is free.

## Left to the Builder

- Exact Python module layout (e.g., `arondir/autoresearch.py`, `arondir/pi_harness.py`, `arondir/inbox.py`).
- Exact `pi` + `pi-autoresearch` pinned package versions, lockfile/checksum fetching in `Dockerfile`, and exact RPC JSON message schema confirmed against the pinned `pi` release.
- Exact HTML/CSS/SVG markup for the dashboard autoresearch pages and inline metric sparkline.
- Exact schema details for `autoresearch-state/<job_id>.json` and `inbox/job-<id>.json` (kept cleanly documented so the parallel MCP server can consume them).
