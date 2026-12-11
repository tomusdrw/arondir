# Arondir MCP Server Design

## Intent and why

External coding agents (Claude Code, Codex, OpenCode) running frontier models are well suited to interactive design, prototyping, and exploratory work, while Arondir runs a local or much cheaper model optimized for autonomous, drive-to-completion execution. Today Arondir only accepts work through a private GitHub specs repository or local manual files (`arondir run <file>`), which forces external agents to round-trip through GitHub issues, comments, and separate repos.

This project adds an MCP server to Arondir so external coding agents can delegate long-running jobs directly to Arondir, monitor progress, answer clarifications, steer active work, and hand off prepared pull requests for babysitting and guarded auto-merge—while establishing a general, extensible job control plane that future job types (such as `pi-autoresearch`) can plug into.

## Goals, non-goals, and anti-goals

### Goals

- Expose a remote **Streamable HTTP** MCP server on Nori's credential-free web container (reached over Tailscale) and a local **`stdio`** MCP entrypoint (`arondir mcp`) sharing one core MCP layer built on the official Python `mcp` SDK.
- Support **per-session scoped authorization** via MCP OAuth 2.1 (Authorization Code + PKCE + Dynamic Client Registration) with an interactive browser consent screen where the operator toggles scopes (including opting out of `jobs:merge`) and can optionally narrow allowed repositories. Also support static scoped Bearer tokens and session revocation from the dashboard.
- Support four job entry workflows over MCP:
  1. **Spec implementation (`implementation`)**: submit a Markdown spec plus optional inline reference files (e.g., UI prototypes/mockups), optional `base_branch` / `source_issue_url`, and optional `auto_merge`.
  2. **PR babysitting (`pr_maintenance`)**: hand off an already-open PR (including user-authored PRs, not only worker-authored PRs) with optional instructions/attachments so Arondir resolves conflicts, repairs CI, addresses review feedback, accepts MCP steering, and auto-merges when ready.
  3. **PR review (`pr_review`)**: submit an existing PR review assignment via MCP.
  4. **Extensible future job types (`submit_job`)**: generic `job_type` + `payload` envelope and generic status/progress/log/artifact/steering/cancel tools so future job runners (e.g. `pi-autoresearch`) plug in without changing the MCP protocol.
- Support **post-PR steering** (`steer_job`) and **MCP-native clarifications** (`answer_clarification`) without requiring GitHub issue/comment round-trips.
- Pick up new MCP jobs, clarifications, steering commands, and merge toggles within seconds rather than waiting for the full `ARONDIR_POLL_SECONDS` (default 600s) sleep.
- Preserve Arondir's strict container and credential isolation: the HTTP-facing container never holds `GH_TOKEN`, never uses `--network host`, and communicates with the worker strictly through volume-subpath directories.

### Non-goals

- Synchronous blocking MCP tool calls that wait for an implementation, PR maintenance pass, or experiment to complete.
- Accessing unpushed local workstation filesystems directly from a remote Arondir host (callers pass an allowlisted GitHub repo / PR URL plus inline reference attachments).
- Replacing or breaking the existing GitHub specs repository workflow or `arondir run <file>`.
- Implementing the `pi-autoresearch` runner itself (designed separately; this spec defines the shared inbox/state and MCP extension points).
- Exposing Arondir directly to the public internet without Tailscale or an external reverse proxy.

### Anti-goals

- Giving the HTTP/MCP container access to `GH_TOKEN`, host networking, target Git checkouts, or raw internal worker state.
- Letting an MCP client escalate beyond its authorized session scopes or operator `config.toml` policy (for example, triggering `auto_merge` without both session `jobs:merge` scope and server-side `mcp.allow_auto_merge = true`).
- Auto-merging a PR whose head moved after checks, whose required checks or review rules are unsatisfied, or that is still a draft.
- Leaking private specs, MCP steering instructions, local paths, or secrets into public GitHub PR descriptions, commits, or review replies.
- Blocking user-supplied prototype/reference code from being implemented due to over-aggressive verbatim prose leak checks.

## Approaches

Three architectures were considered:

1. **Built-in MCP OAuth 2.1 + Streamable HTTP on the credential-free Nori web container + volume-subpath inbox bridge + `arondir mcp` stdio (Selected)**
   - Extends the existing credential-free HTTP container (`arondir/dashboard.py`) using the official Python `mcp` SDK (`FastMCP`, `OAuthAuthorizationServerProvider`, `streamable_http_app()`).
   - Preserves single-port Nori publishing (`NORI_PUBLISH_NETWORK`) and strict credential isolation via volume subpaths (`inbox/`, `public-state/`, `logs/`, `mcp-auth/`), aligning directly with the volume-isolated inbox/state model used for `pi-autoresearch`.
   - Delivers interactive per-session scope selection in Claude Code, OpenCode, and Codex when connecting over Tailscale, plus static bearer tokens and local `stdio`.
   - *Trade-off:* Adds OAuth 2.1 consent/token storage and the `mcp` SDK dependency footprint, which must be carefully tested and kept compatible with the container Python version.
2. **Dashboard-minted static scoped Bearer tokens only (no OAuth)**
   - Same isolated web container and volume-subpath inbox, but operators manually create scoped tokens in the dashboard and paste headers into MCP client configs.
   - *Trade-off:* Simpler auth code, but loses interactive per-session scope selection when authorizing a client.
3. **Unix-socket RPC from the HTTP container directly into the worker container**
   - HTTP container proxies live RPC calls to the worker process.
   - *Trade-off:* Enables synchronous live GitHub validation on submit, but introduces a direct RPC attack surface into the `GH_TOKEN`-holding `--network host` worker and diverges from the volume-isolated inbox pattern.

## System architecture and trust boundary

### Container topology on Nori

Nori publishes one HTTP port per service (`NORI_PUBLISH_NETWORK` / `NORI_PUBLISH_TARGET_PORT`). The existing two-container deployment in `deploy/nori-deploy.sh` stays intact, with the dashboard container expanded into the unified web + MCP ASGI server:

```
External Agent (Tailscale)
   │  Streamable HTTP (/mcp) + OAuth 2.1 (/authorize, /token, /.well-known/*)
   ▼
┌──────────────────────────────────────────────────────────┐
│  ${SERVICE}-dashboard  (credential-free web + MCP)       │
│  --network $NORI_PUBLISH_NETWORK  --read-only            │
│  --cap-drop ALL  no GH_TOKEN  no config.toml  no hostnet │
│                                                          │
│  Mounts from ${SERVICE}-state:                           │
│    inbox/         (rw)  command submissions & blobs      │
│    mcp-auth/      (rw)  OAuth clients, tokens, revokes   │
│    public-state/  (ro)  worker-written job projections   │
│    logs/          (ro)  sanitized JSONL run traces       │
└───────────────────────────┬──────────────────────────────┘
                            │ volume subpaths only
┌───────────────────────────▼──────────────────────────────┐
│  ${SERVICE}  (worker controller)                         │
│  --network host  GH_TOKEN  /etc/arondir/config.toml (ro) │
│  Mounts full ${SERVICE}-state at /var/lib/arondir        │
│  Runs bubblewrap sandboxes for OpenCode + verification   │
└──────────────────────────────────────────────────────────┘
```

- **Secret isolation in `deploy/nori-deploy.sh`**: Never pass `--env-file "$ENV_FILE"` to the web container. Pass only explicit non-secret / web-specific environment variables (`ARONDIR_MCP_ENABLED`, `ARONDIR_MCP_PUBLIC_URL`, optional `ARONDIR_ADMIN_PASSWORD`). Worker secrets (`GH_TOKEN`, email API keys, SMTP passwords) remain exclusively in the worker container.
- **Capabilities handshake**: On startup (and whenever config reloads), the worker writes `<data_dir>/public-state/capabilities.json` containing non-secret policy: `allowed_repos`, `supported_job_types`, `allow_auto_merge`, `allow_pr_maintenance`, `allowed_merge_methods`, `default_merge_method`, `max_scopes`. The web container reads this file read-only to render consent UI options and perform early input validation.
- **Defense in depth**: The worker never trusts the web container alone for policy enforcement. On every inbox command and before every privileged GitHub action (especially `auto_merge` and `pr_maintenance`), the worker independently re-checks `config.toml` (`allowed_repos`, `mcp.allow_auto_merge`, `mcp.allow_pr_maintenance`, `mcp.max_scopes`), verifies the job's recorded `granted_scopes` and `allowed_repos`, and checks `mcp-auth/` revocation state before executing `auto_merge`.
- **Nori HTTP authentication note**: When exposing `/mcp` over Tailscale via Nori's published port, disable Nori's browser cookie authentication on that port so machine-to-machine requests to `/.well-known/*`, `/register`, `/token`, and `/mcp` are not redirected to a web login page. Browser routes (`/`, `/runs/*`, `/oauth/consent`, `/mcp/sessions`) can be protected by an optional operator password (`ARONDIR_ADMIN_PASSWORD` -> HttpOnly session cookie); `/mcp` always requires a valid scoped Bearer token regardless of whether `ARONDIR_ADMIN_PASSWORD` is set.

### Local `stdio` transport

- `arondir mcp [--config PATH] [--scopes SCOPES] [--repos REPOS]` runs the same `FastMCP` tool handlers over `stdio`, pointing directly at `<data_dir>/inbox`, `<data_dir>/public-state`, and `<data_dir>/logs`.
- Default `stdio` scopes are `jobs:read,jobs:submit,jobs:steer`. `jobs:merge` is excluded by default and must be explicitly opted into via `--scopes`.
- `stdio` commands are recorded with the configured local scopes and enforced by the worker identically to HTTP-submitted commands.

## Authorization and scopes

### Scopes

| Scope | Permits |
|---|---|
| `jobs:read` | Inspect capabilities, list/get jobs, inspect progress/artifacts, read job logs |
| `jobs:submit` | Submit `implementation`, `pr_maintenance`, `pr_review`, and generic `submit_job` requests with optional attachments |
| `jobs:steer` | Answer `needs_clarification`, send follow-up instructions (`steer_job`), cancel jobs (`cancel_job`) |
| `jobs:merge` | Request `auto_merge: true` at submission or enable `auto_merge` via `steer_job` |

Scopes are intersected with server-side `config.toml` policy (`mcp.max_scopes`, `mcp.allow_auto_merge`). If `mcp.allow_auto_merge` is `false`, `jobs:merge` cannot be granted or exercised.

### MCP OAuth 2.1 flow

Built on the official `mcp` Python SDK's `OAuthAuthorizationServerProvider` and `AuthSettings`:

- Exposes RFC 9728 Protected Resource Metadata (`/.well-known/oauth-protected-resource`), RFC 8414 Authorization Server Metadata (`/.well-known/oauth-authorization-server`), Dynamic Client Registration (`/register`), Authorization (`/authorize`), Token (`/token`), and Revocation (`/revoke`).
- Requires PKCE (`S256`) for all authorization code flows.
- `/authorize` validates `client_id`, `redirect_uri`, PKCE challenge, and requested scopes, persists a short-lived pending consent request (e.g., 10-minute TTL), and redirects the browser to `/oauth/consent?request=<id>`.
- `/oauth/consent` renders an interactive form (matching Arondir's dashboard styling) displaying:
  - Client name and redirect URI.
  - Checkboxes for each grantable scope (`jobs:read`, `jobs:submit`, `jobs:steer`, `jobs:merge`). `jobs:merge` is visually highlighted as high-privilege and unchecked by default (or explicitly opt-in/opt-out so the operator makes a deliberate choice even if the client requested all scopes).
  - Optional repository restriction (default: all `allowed_repos`; operator may restrict the session to a subset).
  - CSRF token protection, and optional operator password verification if `ARONDIR_ADMIN_PASSWORD` is configured.
- Approving issues an authorization code bound strictly to the operator-selected scopes and repo subset; `/token` exchanges it for an opaque access token (1-hour TTL) and rotating refresh token (30-day TTL).
- All secrets (access tokens, refresh tokens, static tokens) are stored hashed (SHA-256) in `mcp-auth/`.
- **Session management & static tokens**: The dashboard adds `/mcp/sessions` to list active OAuth sessions and static tokens (label, client, granted scopes, repo filter, created/last-used timestamps), mint static scoped Bearer tokens for headless/non-OAuth clients, and revoke any session or token immediately.
- **Revocation behavior**: Revoking a session/token immediately rejects new MCP requests AND records the `session_id` in a revocation list readable by the worker, which blocks future `auto_merge` execution for jobs authorized by that revoked session.

## MCP tool surface

All tools return structured JSON payloads (never raw stack traces or private host paths). Every mutating tool validates session scopes and session repo restrictions before writing an atomic inbox command.

| Tool | Required scope | Purpose and key inputs |
|---|---|---|
| `arondir_capabilities` | `jobs:read` | Returns effective session scopes, allowed repos, supported `job_types`, `auto_merge` availability, default merge method, and a `worker_busy` boolean (without exposing non-MCP job details). |
| `submit_implementation` | `jobs:submit` (+ `jobs:merge` if `auto_merge=true`) | Submits a spec implementation job: `target_repo`, `spec` (Markdown), optional `title`, `base_branch`, `source_issue_url`, `attachments` (`[{path, content, description?}]`), `auto_merge` (default `false`), `merge_method`, `idempotency_key`. |
| `handoff_pr` | `jobs:submit` (+ `jobs:merge` if `auto_merge=true`) | Hands off an existing open PR for babysitting: `pr_url`, optional passive `context` (Markdown design intent/invariants), optional active `initial_instruction` (Markdown change that must be applied before merge), optional `attachments`, `auto_merge` (default `false`), `merge_method`, `idempotency_key`. |
| `submit_review` | `jobs:submit` | Submits a PR review job: `pr_url`, `scope` (Markdown), optional `publish_review` (default `false` = private MCP review; `true` = publish formal review to GitHub), `idempotency_key`. |
| `submit_job` | `jobs:submit` (+ `jobs:merge` if requested) | Extensible submission envelope for future job types (e.g. `autoresearch`): `job_type`, optional `target_repo`, `payload` (object), optional `attachments`, `idempotency_key`. |
| `list_jobs` | `jobs:read` | Lists MCP-submitted jobs only, filtered by `status`, `job_type`, `target_repo`, `limit` (default 20, max 100). Returns concise status summaries including `pr_url`, `blocker`, `auto_merge`, and `progress_summary`. |
| `get_job` | `jobs:read` | Returns full sanitized projection for an MCP job by `job_id`: status, stage, PR URL, branch, head SHA, checks summary, review decision, pending clarification question, steering history (`pending` / `applied` + commit SHA), private `review_result` (for unpublished reviews), verification summary, recent events, and extensible `progress` / `artifacts`. |
| `get_job_logs` | `jobs:read` | Returns sanitized JSONL trace entries strictly filtered to MCP `job_id` (optional `run_id`, `tail` default 100, max 500) from `logs/`. |
| `answer_clarification` | `jobs:steer` | Supplies `answer` (Markdown) for a job currently in `needs_clarification`, unblocking and resuming it. |
| `steer_job` | `jobs:steer` (+ `jobs:merge` if setting `auto_merge=true`) | Sends a follow-up `instruction` (Markdown) to an active/PR-open job and/or toggles `auto_merge` / `merge_method`. |
| `cancel_job` | `jobs:steer` | Marks a queued or active MCP job `cancelled` so the worker stops further execution and PR maintenance. Non-destructive on GitHub (does not close existing PRs or delete branches). |

### Attachments (prototypes and reference context)

- Accepted on `submit_implementation`, `handoff_pr`, and `submit_job`.
- Each attachment has a relative POSIX `path` (no absolute paths, no `..`, no symlinks), UTF-8 text `content`, and optional `description`.
- Enforced bounds: max 20 files per job, max 128 KiB per file, max 512 KiB total per job.
- Stored privately under `inbox/attachments/<job_id>/` at submission, then moved into the worker's private job state on ingestion.
- Inside the OpenCode bubblewrap sandbox (`arondir/harness.py`), the job's attachment directory is bind-mounted **read-only** at `/attachments` (outside the Git worktree) and listed in the private prompt. Files are never auto-staged into the target repo unless the model explicitly writes implementation files per the spec.
- Public-content leak checks (`_private_content`) continue blocking secrets, local paths, `specs_url`, and copied private spec prose, while **not** rejecting code or markup intentionally implemented from user-supplied prototype attachments.

## Inbox, state projection, and worker execution

### Inbox protocol (`inbox/` and `public-state/`)

- **Atomic submission**: The MCP server writes each command (`submit`, `clarify`, `steer`, `cancel`) to `<inbox>/pending/<timestamp>-<uuid>.json` via write-to-temp + `fsync` + `os.replace`.
- **Command envelope**: Includes `command_id`, `command_type`, `created_at`, `job_id` (generated on submit for immediate tracking), `session_id`, `granted_scopes`, `session_repos`, `idempotency_key`, and type-specific payload.
- **Immediate visibility**: When `submit_*` writes a command, the MCP server returns the `job_id` immediately with `status: "queued"`. `list_jobs` / `get_job` merge `public-state/jobs/*.json` with unconsumed `inbox/pending/` entries (and `public-state/submissions/` rejections) so a newly submitted job is visible to `get_job` immediately before the worker even wakes.
- **Idempotency**: Submissions with an `idempotency_key` deduplicate against existing jobs (both in `public-state/` and `inbox/pending/`) and return the existing `job_id` instead of creating a duplicate job.
- **Worker ingestion**: At the start of every worker pass under `worker.lock`, the worker drains `inbox/pending/*.json` in order, re-validates policy/scopes/conflicts against `config.toml` and `Store`, updates `<data_dir>/assignments/<key>.json`, moves commands to `inbox/processed/` or `inbox/rejected/`, and writes updated sanitized projections for **MCP jobs only** to `public-state/jobs/<job_id>.json` and `public-state/index.json` (keeping Git specs-repo and manual CLI jobs isolated from MCP clients).
- **Mid-pass cancellation and auto-merge disarming (design call)**: Because OpenCode and verification run synchronously under `worker.lock`, `Store._assert_current()` (already invoked immediately before every external GitHub mutation: push, open PR, comment, review, thread reply/resolve, merge) also checks `inbox/pending/` for any pending `cancel` or `auto_merge=false` command targeting the active job. A pending `cancel` aborts the mutation cleanly before anything hits GitHub; a pending `auto_merge=false` aborts merge execution and leaves the PR open. Actively killing an in-progress bubblewrap subprocess mid-turn is not required.

### Worker responsiveness

- Update `deploy/container-entrypoint` (and add a corresponding `arondir serve` command or loop) so the worker no longer sleeps blindly for `ARONDIR_POLL_SECONDS` (600s):
  - Check `inbox/pending/` every **2 seconds** (local filesystem check only; zero Git/GitHub calls). When pending inbox commands exist, wake immediately and process them.
  - Maintain two independent timers in the loop:
    - **Full queue + monitor poll**: every `ARONDIR_POLL_SECONDS` (default 600s), matching existing behavior for the Git specs repo and all PRs.
    - **Active MCP monitor poll**: every `ARONDIR_MCP_MONITOR_SECONDS` (default 60s) when at least one non-terminal MCP job is awaiting CI or review, so handed-off PRs and auto-merge react promptly once checks turn green.
  - All mutating passes retain the exclusive `worker.lock` (`fcntl.flock`).

### Workflow behaviors

#### 1. Spec implementation (`implementation`) with optional `source_issue_url`

- When an MCP `implementation` job supplies `source_issue_url`, Arondir reads the issue as context (applying existing `_source_can_publish` privacy rules) and adds `Closes <url>` to the PR body when publishable—without requiring the GitHub issue to be assigned to `config["owner"]` (the MCP submission itself is the assignment authority; design call).
- Clarifications for MCP jobs always route through MCP (`needs_clarification` in `public-state/`, answered via `answer_clarification`) and are never posted publicly on GitHub issues.

#### 2. Handed-off PR maintenance (`pr_maintenance`)

- New work type `pr_maintenance` in `arondir/coordination.py` and `arondir/workflow.py` keyed by canonical `source_pr_url` (`pr_maintenance:<pr_url>`).
- Identity conflict check rejects handing off a PR already actively managed by another job.
- `handoff_pr` separates passive background `context` (design intent/invariants, stored as `job.body` and used only when maintenance runs) from optional active `initial_instruction` (enqueued as a pending steering instruction that must be applied, verified, and pushed before `auto_merge` can run; design call).
- On first inspection of a `pr_maintenance` job:
  - Validate `pr_url` is in `allowed_repos` and `config["mcp"]["allow_pr_maintenance"]` is true.
  - Fetch live PR via `GitHub.pull()`. If already merged, transition immediately to `completed/merged`. If closed unmerged, transition to `blocked`.
  - Reject fork PRs (`head.repo.full_name != target_repo`) with a clear blocker.
  - Unlike worker-created implementation PRs, **allow `pull.user.login != config["owner"]`** for `pr_maintenance` jobs. Verify push access implicitly via clean compare-and-swap pushes; if push returns permission denied, block with a clear reason.
  - **Pre-existing PR comments (design call)**: Seed `job.local["addressed"]` with all top-level PR discussion comment IDs already present at handoff time so historical PR chatter (including comments by the human PR author) does not trigger spurious edits or block `auto_merge`. Pre-existing **unresolved inline review threads** and active **`CHANGES_REQUESTED` reviews** remain actionable immediately, and any **new** collaborator top-level comments posted after handoff (excluding `self.owner`) are treated as actionable as usual.
- Reuses `_maintain()` for conflict resolution, transient CI reruns, CI failure diagnosis/repair, review comment/thread resolution, and MCP steering.
- Human-push safety: `_maintain()` already verifies `remote_head == head` before starting and before pushing, and pushes with expected-old-OID compare-and-swap. If the human or external agent pushes new commits while Arondir is mid-maintenance, Arondir aborts the stale push cleanly and re-evaluates from the new head on the next cycle.

#### 3. PR review (`pr_review`) via MCP

- **`publish_review=false` (default, private MCP review)**: Arondir fetches the PR diff and surrounding code, runs OpenCode review and diff-line validation, and stores the structured result (`review_result`: `{verdict, body, findings: [{path, line, body}], head_sha, reviewed_at}`) in `public-state/jobs/<job_id>.json` without posting anything to GitHub, then marks the job `completed/reviewed` (no GitHub follow-up loop, no `requested_reviewers` gate, and no self-review block). Still rejects unavailable/closed PRs or empty diffs cleanly.
- **`publish_review=true` (published GitHub review)**: Runs the existing GitHub-publishing review + follow-up flow, bypassing the `requested_reviewers` gate (since the MCP caller explicitly authorized publication, matching manual review files with `publish_review: true`) while preserving self-review protection, head-SHA binding, and required-checks gating on `APPROVE`.

#### 4. Clarifications and post-PR steering

- **Clarification routing**: For `source == "mcp"` jobs, when planning, implementation, or maintenance needs a product decision (`question`), Arondir sets `status = "needs_clarification"`, `implementation_status = "blocked"`, `blocker = <question>` in local state and `public-state/`—and never posts the question publicly on GitHub.
- Calling `answer_clarification` appends the answer to the job's private context, updates the input fingerprint (making `eligible()` true), clears the blocker, and triggers immediate pickup.
- **Post-PR steering (`steer_job`)**:
  - Pending steering instructions (`[{id, instruction, created_at, status}]`) are folded into `_maintain()`'s fingerprint so they trigger a maintenance pass even when CI is green and no GitHub review comments exist.
  - OpenCode receives unapplied steering instructions in the private maintenance prompt (never copied into public PR replies) alongside any CI/review feedback.
  - After verification passes and the commit is pushed, those steering entries are marked `status = "applied"` with the resulting `head_sha` and timestamp in `public-state/`.
  - If a steering instruction arrives while an implementation job is still pre-PR (queued/planning/implementing), it is appended to the job's private requirements context and reflected on the next planning/implementation pass.

#### 5. Guarded auto-merge

- Add `GitHub.merge_pull(repo, number, *, sha, method)` in `arondir/github.py` (`PUT repos/{repo}/pulls/{number}/merge` with `{"sha": sha, "merge_method": method}`).
- In `Workflow._maintain()`, when a PR reaches `merge_ready`, execute auto-merge **only** if every condition holds:
  1. `config["mcp"]["allow_auto_merge"]` is `true`.
  2. Job has `auto_merge == True` and its `merge_method` is in `config["mcp"]["allowed_merge_methods"]`.
  3. Job's authorizing session held `jobs:merge` scope and is **not** listed as revoked in `mcp-auth/`, and no pending `cancel` or `auto_merge=false` command exists in `inbox/pending/`.
  4. No pending unapplied steering instructions (including any `initial_instruction`) and no open clarification.
  5. PR is open, not draft (`draft is False`), `mergeStateStatus in {"CLEAN", "HAS_HOOKS"}`, `_reviewable_checks(...)` passes, `reviewDecision not in {"REVIEW_REQUIRED", "CHANGES_REQUESTED"}`, and all reported checks have conclusions in `{"success", "neutral", "skipped"}`.
  6. **Zero-check settle and check requirement**: Record the first-observed timestamp for the current head SHA in `job.local`. When `checks == []`, never auto-merge until at least `mcp.merge_check_settle_seconds` (default `60`) have elapsed since that head was first observed (preventing races with GitHub Actions check queueing). Additionally, when `mcp.auto_merge_require_checks` is `true` (default), require at least one reported passing check; operators with CI-less repos may explicitly set `auto_merge_require_checks = false` in `config.toml` to allow zero-check merges after the settle window.
- Persist `_intent(job, "merge", sha=head, method=method)` before calling the GitHub merge API. On restart, check `pull.get("merged_at")` first to recover idempotently.
- On successful merge, transition immediately to `status = "completed"`, `implementation_status = "merged"`, `merged_at = ...`.
- If GitHub rejects with HTTP 409/405 (head moved or branch rules changed), clear intent and stay `pr_open` to re-evaluate on the next pass. If HTTP 403 (token lacks merge permission), block with a clear operational message.

### Extensibility for future job types (e.g. `pi-autoresearch`)

- Introduce a clean handler dispatch interface in `arondir/workflow.py` (and `WORK_TYPES` registry in `arondir/coordination.py`) so new job types register their validation, `run`, and `monitor` behavior without modifying MCP transport or auth code.
- `public-state/jobs/<job_id>.json` reserves standard fields (`progress`: dict for live metrics/iteration summaries; `artifacts`: list of sanitized `{name, kind, summary}` entries) surfaced directly by `list_jobs` and `get_job`.
- `inbox/` uses a shared, versioned JSON command envelope (`schema_version: 1`) so future dashboard forms or CLI tools (including `pi-autoresearch` intake) can enqueue work through the same boundary.

## Configuration

Optional `[mcp]` table in `config.toml` (`arondir/config.py`):

```toml
[mcp]
enabled = true
allow_auto_merge = false
auto_merge_require_checks = true
merge_check_settle_seconds = 60
allow_pr_maintenance = true
default_merge_method = "squash"
allowed_merge_methods = ["squash", "merge", "rebase"]
max_scopes = ["jobs:read", "jobs:submit", "jobs:steer", "jobs:merge"]
monitor_interval_seconds = 60
```

Web container environment variables (passed explicitly in `deploy/nori-deploy.sh`, never via the worker `--env-file`):

- `ARONDIR_MCP_ENABLED` (`true`/`false`, default `false` for backward compatibility when omitted)
- `ARONDIR_MCP_PUBLIC_URL` (e.g. `https://arondir.tailnet.ts.net` — required for OAuth metadata & redirect URIs when MCP is enabled)
- `ARONDIR_ADMIN_PASSWORD` (optional — enables password + HttpOnly cookie login on browser routes `/`, `/runs/*`, `/oauth/consent`, `/mcp/sessions`)

## Constraints and operational notes

- **Python / wheel compatibility**: `Dockerfile` currently uses `python:3.15-slim-trixie`. The official `mcp` Python SDK depends on `pydantic` (`pydantic-core`, Rust extension), `starlette`, `uvicorn`, and `anyio`. Before finalizing dependency pinning, verify prebuilt wheels (or adjust the base Python version in `Dockerfile`, e.g., `python:3.14-slim-trixie` if 3.15 wheels are unavailable for `pydantic-core` on amd64/arm64).
- **Dashboard compatibility**: Preserve existing `/` and `/runs/<run_id>` HTML dashboard behavior, CSP headers, and `/logo.png`, plus add `/mcp/sessions` and `/oauth/consent` under the same visual theme. Keep `nori-deploy.sh` health probe passing on `GET /` (note: if `ARONDIR_ADMIN_PASSWORD` is enabled, provide an unauthenticated `/healthz` endpoint for the Nori deploy probe so health checks don't fail on a login redirect).
- **Testing**: Cover OAuth 2.1 PKCE/consent/scope-narrowing/revocation, static tokens, `stdio` transport, inbox ingestion + idempotency + conflict rejection, attachment read-only sandbox mounting, `pr_maintenance` on non-worker-authored PRs, post-PR steering, and guarded `auto_merge` (including scope denial, config denial, revoked-session denial, draft/check/review blocking, and crash-recovery idempotency) using temporary Git remotes and mocked GitHub/harness fixtures.

## What's left to the builder

- Exact internal Python module layout (e.g., `arondir/mcp_server.py`, `arondir/mcp_auth.py`, `arondir/inbox.py`, `arondir/web.py`).
- Storage format inside `mcp-auth/` (atomic JSON files vs SQLite with WAL, ensuring safe concurrent access under `uvicorn` and read-only worker revocation checks).
- Exact HTML/CSS markup for `/oauth/consent`, `/mcp/sessions`, and optional admin login pages (following `arondir/dashboard.py`'s existing visual palette).
- Exact `mcp` SDK version pin and verifying container build/wheels against the `Dockerfile` Python version.
- Exact `arondir serve` CLI subcommand vs updating `deploy/container-entrypoint` to invoke it.
