<img src="assets/arondir-logo.png" width="220" height="220" alt="Arondir, a woodland elf holding a plan and pencil">

# Arondir

Arondir is a self-hosted coding agent that turns Markdown specifications into GitHub pull requests. It uses OpenCode with a local model to plan changes, edit code, and run project checks. It can also review pull requests and follow up on CI failures and review feedback.

Start with a [manual assignment](#feed-an-assignment) in a disposable repository, use a private Git repository as a queue, or [delegate work over MCP](#mcp-server-for-external-coding-agents).

## Companion projects

Arondir implements externally written specs. Two companion tools cover dependency maintenance and deployment:

- [Sadoc](https://github.com/tomusdrw/sadoc) updates dependencies, opens pull requests and follows their checks.
- [Nori](https://github.com/tomusdrw/nori) manages self-hosted Docker services and can deploy Arondir from GHCR. See the [Arondir deployment guide](deploy/README.md).

## Install

The container image includes OpenCode, the GitHub CLI (`gh`), Git, Python and bubblewrap. Supply a local OpenAI-compatible chat completions endpoint on loopback, a GitHub worker account and the build tools needed by your target repositories. For Docker host requirements, see the [Nori deployment guide](deploy/README.md).

| Source install requirement | How Arondir uses it |
| --- | --- |
| **OpenCode v2.2.5** | Required for every model stage. Install the self-contained Linux executable on `PATH` and check it with `opencode --version`. The image pins this release by checksum and CI exercises its `opencode run --standalone --format json` interface. Other versions are unverified. [OpenCode release](https://github.com/anomalyco/opencode/releases/tag/v2.2.5) |
| **GitHub CLI (`gh`) and Git** | The controller calls `gh api` for GitHub REST and GraphQL operations and `gh search issues` for assignment reconciliation. Git fetches and pushes over HTTPS using `gh auth git-credential` for target repositories. |
| **Linux, Python 3.11+, bubblewrap (`bwrap`)** | The controller runs OpenCode and repository checks in separate sandboxes. The host must permit unprivileged user namespaces. |

### GitHub authentication

Set `owner` to the dedicated worker's GitHub login. Give the account read/write access to the private specs repository when using a queue, and access to the allowed targets to push branches, open PRs, post reviews, read checks and rerun eligible Actions jobs. The controller holds the credentials. The model and repository checks run with a separate environment.

For a container, set `GH_TOKEN` to the worker account's token in the service environment. The image configures the GitHub Git credential helper. To install from source, use [uv](https://docs.astral.sh/uv/). Run these commands from the repository root as the account that will run Arondir.

```sh
uv tool install .
mkdir -p ~/.config/arondir
cp config.example.toml ~/.config/arondir/config.toml
gh auth login --hostname github.com
gh auth setup-git
gh api --hostname github.com user --jq .login  # must match owner
```

Edit the [example configuration](config.example.toml) for your login, repository allowlist, private specs remote, model endpoint and verification commands. The default config path is `~/.config/arondir/config.toml`. Override it with `ARONDIR_CONFIG` or `arondir --config FILE …`. Use a dedicated private data directory and one active controller per worker identity. Stop earlier schedules that implement or maintain assignments for that identity before enabling Arondir. An external spec writer can keep running.

## Feed an assignment

For a manual trial, copy [the example implementation](examples/implementation.md), set its target to a **disposable repository you control**, replace its requirements, and run:

```sh
arondir run ./my-spec.md
arondir monitor
```

These commands can publish to GitHub. The target must match an entry in `allowed_repos`, and Arondir uses the configured or discovered verification commands. Manual files use local state. Reuse the same file to resume an interrupted job. Set `specs_url = ""` to use only manual assignments.

If an unlinked manual implementation asks for clarification, answer in the Markdown body and run the same file again. Keep the YAML frontmatter exactly as it was. Arondir accepts the revision while the assignment is waiting for clarification and before publication, and retains both versions in the private assignment record.

For queue mode, publish Markdown files under `<project>/requirements/*.md` on the configured branch of a private Git repository. Here is a minimal queued implementation:

```markdown
---
status: ready_for_implementation
work_type: implementation
target_repo: example-org/widget
source_repo: example-org/widget
source_issue: 17
source_issue_url: https://github.com/example-org/widget/issues/17
---
Preserve file insertion order across a manifest save and reload.
Verify the round trip with a fixture from the previous file format.
```

`arondir run` resumes or claims one assignment. The claim must reach the remote branch before development begins. A missing work type means implementation. `arondir monitor` revisits owned PRs and active reviews, with a configurable batch size. Repeated invocations retain job state. Merge-ready PRs await the operator.

A [queued review](examples/queued-review.md) identifies a PR, the intended head and the requested focus. The worker checks the live request and compares the reviewed head and base with GitHub immediately before submitting a verdict. If the PR was retargeted during review, Arondir discards the pending verdict and inspects the new diff on a later run. A manual review file can explicitly authorize publication with `publish_review: true`.

## MCP server for external coding agents

External coding agents (Claude Code, Codex, OpenCode) can delegate long-running tasks directly to Arondir over MCP without round-tripping through GitHub issues or the specs repository.

Enable `[mcp]` in `config.toml` (see [config.example.toml](config.example.toml)):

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

Run the worker with `arondir serve` (default in the container image) so inbox commands wake the worker within 2 seconds while Git queue polling remains on `ARONDIR_POLL_SECONDS` (default 600s).

### Connecting an agent

- **Remote Streamable HTTP + OAuth 2.1 (recommended on Nori over Tailscale):** Point your MCP client at `https://<your-host>.<tailnet>.ts.net/mcp`. Connecting opens `/oauth/consent` in your browser where you toggle session scopes (`jobs:read`, `jobs:submit`, `jobs:steer`, and opt-in `jobs:merge` — unchecked by default) and can restrict allowed repositories. Manage or revoke sessions and static Bearer tokens at `/mcp/sessions` or via `arondir mcp-token {create,list,revoke}`. See [Exposing MCP over Tailscale](deploy/README.md#exposing-mcp-over-tailscale).
- **Local `stdio` (same host, no HTTP):** Configure your agent to run `arondir mcp` (defaults to `jobs:read,jobs:submit,jobs:steer`; pass `--scopes` to opt into `jobs:merge` and `--repos` to restrict targets):

```json
{
  "mcpServers": {
    "arondir": {
      "command": "arondir",
      "args": ["mcp", "--config", "/path/to/config.toml"]
    }
  }
}
```

### Tools

- **Delegate work:** `submit_implementation` (Markdown spec + optional inline reference/prototype `attachments` mounted read-only at `/attachments`, optional `base_branch`, `source_issue_url`, `auto_merge`), `handoff_pr` (babysit an already-open same-repo PR including user-authored PRs with passive `context`, optional active `initial_instruction`, and optional `auto_merge`), `submit_review` (private MCP findings by default when `publish_review=false`, or published GitHub review when `true`), and `submit_job` (extensible `job_type` + `payload` envelope for future runners).
- **Inspect & steer:** `arondir_capabilities`, `list_jobs`, `get_job`, `get_job_logs`, `answer_clarification`, `steer_job` (pre- or post-PR instructions and `auto_merge` toggles), and `cancel_job`.

Auto-merge requires `mcp.allow_auto_merge = true` in `config.toml`, an active non-revoked session holding `jobs:merge`, passing checks/reviews (with a 60s zero-check settle guard), and no pending clarifications or steering instructions.

## Automatic project preparation

For a pnpm project, commit the lockfile and declare the Node and pnpm versions. Arondir reads the root manifests, version files and GitHub Actions workflows before implementation. A numeric Node major such as `24` selects a release on the first cold start. A full Node version and an exact pnpm version make the runtime reproducible across hosts. Arondir discovers root verification scripts from CI and falls back to conventional script names. A repository-specific `[checks]` entry or the `"*"` entry takes precedence.

Preparation runs in three steps:

1. A separate process with an empty temporary home downloads the Linux Node runtime and pnpm from their official endpoints. It prepares public npm packages from the v9 lockfile using their integrity hashes. The checkout and its scripts stay outside the package-download sandbox.
2. Before planning, Arondir replays a frozen offline install in a disposable copy of the clean Git snapshot. Planning and implementation can use the prepared binaries. For verification, Arondir installs again into a fresh copy of the candidate tree and runs the required checks there. The sandbox mounts the runtime and package store read-only and has no external network.
3. The private worker volume retains runtime and dependency caches under `data_dir/project-cache`, scoped to the target repository and platform. A changed lockfile prepares another store. Set the top-level `project_cache_limit_mib` to a positive integer to budget retained disk space across all repositories (default 10240 MiB). After each `run` or `monitor`, Arondir evicts the least recently used stores and runtimes until their combined allocated size fits. Shared hard-linked files count once. Active preparation and verification can temporarily exceed the budget, so leave room for a cold build. A single environment larger than the limit will be rebuilt on its next use. Operator-provided bundles are outside this budget. The `preparation_cache_pruned` log event reports bytes before and after cleanup and the number of entries evicted.

Missing inputs or unsupported dependencies create an actionable blocker in the private assignment and an email when alerts are enabled. Arondir retries through its existing queue after the retry delay. If a project needs a private registry, prepare a credential-free offline bundle outside Arondir. Place `bin/node`, `bin/pnpm`, the files those executables need, and the pnpm `store/` in the exact `data_dir/provided-runtimes/…` directory named in the blocker. The next attempt validates it by running the same frozen offline install. Keep registry credentials out of the bundle. Transient download failures can recover automatically.

If the clean base has a missing or inconsistent lockfile, fix it on the target branch. A queued implementation becomes eligible for retry after 15 minutes. For a manual assignment, rerun `arondir run path/to/spec.md`. When the model introduces a missing, malformed, or out-of-date lockfile during implementation, Arondir passes the diagnostic back to the model for repair. If verification instead needs a missing package from an offline store, Arondir saves the candidate and resumes verification after the store is supplied.

Other project types can use operator-provided checks and toolchains. Set the top-level `auto_prepare = false` to use that path for pnpm projects too.

## Local toolchains

Verification runs with distro tools and workspace files in a private network namespace. Prepare any extra dependencies or executables separately, then place them under `data_dir/toolchains/NAME`. Set `toolchains = ["NAME"]` in the top-level configuration. Arondir mounts each directory read-only at `/toolchain/NAME` and prepends its `bin` directory to the sandbox PATH in configuration order.

For example, place a relocatable executable at `data_dir/toolchains/widget/bin/widget-check`, set `toolchains = ["widget"]`, and use `widget-check` as a verification command. Put offline data in the same bundle and refer to it by its `/toolchain/widget/` path. Prepare bundles without credentials or socket files. Tools that need to write a cache can use the disposable home or `/tmp`. Arondir hides the controller's checkout metadata, including `.git`, from OpenCode and verification.

## Diagnostics and email

The [activity dashboard](deploy/README.md#activity-dashboard) shows the 30 most recent runs and the latest events in each. It refreshes every 15 seconds. To view local traces, run `python -m arondir.dashboard --logs /path/to/data_dir/logs` and open `http://127.0.0.1:8765/`.

Every invocation that acquires the worker lock writes a private JSON Lines trace under `data_dir/logs/`. The run ID printed to stderr correlates assignment transitions, harness activity, verification, publication and errors. Use the CLI to inspect the latest runs or print a particular trace:

```sh
arondir logs
arondir logs RUN_ID
```

Logs expire after `retention_days` (default 30) on a subsequent invocation. They can contain repository names, operational details and bounded diagnostics. Keep the data directory private. Arondir redacts recognized credentials and excludes prompt and spec body fields from structured logging.

Set `enabled = true` in `[email]` and configure the sender and recipients in the [example configuration](config.example.toml).

- **Resend** (`backend = "resend"`) sends alerts through the HTTPS API. Use a sender on a verified domain and supply the API key in the worker's `RESEND_API_KEY` environment variable. Set `resend_api_key_env` to use a different variable. [Resend email API](https://resend.com/docs/api-reference/emails/send-email)
- **SMTP** (`backend = "smtp"`, also the default when omitted) supports STARTTLS and implicit TLS. Supply the relay host and, for authenticated SMTP, a username and the environment variable named by `password_env`.

Both transports send a parchment-styled HTML report with an embedded ranger emblem and a plain-text alternative. A blocker email includes the decision needed. Technical failure emails identify the stage, exception type, assignment and run ID. The detailed diagnostic stays in the private trace. Identical delivered faults are suppressed until the assignment recovers or the reason changes. Verification alert comparisons ignore elapsed-time summaries, pytest phase timings, and generated Arondir and pytest temporary directory names.

Delivery failures appear as `alert.failed` in the trace and are retried the next time Arondir observes the same fault. For partial SMTP delivery, only refused recipients are retried. Arondir commits delivery intent before contacting the provider. If it stops after the provider accepts a message but before it records acceptance, a retry can send a duplicate.

## Schedule

The [systemd user units](systemd/) assume `arondir` is installed under `~/.local/bin`. Set any additional executable paths and secret environment variables in a mode-600 `~/.config/arondir/environment` file. After testing a manual invocation:

```sh
mkdir -p ~/.config/systemd/user
cp systemd/arondir* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now arondir-run.timer arondir-monitor.timer
```

The worker lock serializes queue and maintenance operations. An overlapping invocation yields to the active one. Inspect startup and configuration failures with `journalctl --user -u 'arondir@*'`.

## Development

```sh
uv sync --locked
uv run pytest
uv build
```

To require the live sandbox and OpenCode integration tests, run:

```sh
ARONDIR_REQUIRE_SANDBOX_TESTS=1 ARONDIR_REQUIRE_OPENCODE_TESTS=1 uv run pytest -q
```

Those tests run the installed OpenCode binary against a temporary loopback server that produces a tool call. The delivery test uses a temporary Git remote and a simulated GitHub response lost immediately after PR creation. A production trial still needs the operator's model and a disposable GitHub target.

For a recovery bug, start with the action's boundary:

| What happened | Where to look | Regression test |
|---|---|---|
| A claim was lost or a manual assignment stopped resuming | [Coordination store](arondir/coordination.py) | [Concurrent writers and interrupted assignments](tests/test_coordination.py) |
| GitHub accepted a write before the controller recorded the result | [Workflow](arondir/workflow.py), [PR review](arondir/review.py), [PR maintenance](arondir/maintenance.py), and [GitHub adapter](arondir/github.py) | [Delivery and restart](tests/test_delivery.py), [review lifecycle](tests/test_workflow.py) |
| Project preparation stopped before planning or during verification | [Manifest discovery](arondir/discovery.py), [download worker](arondir/prepare_worker.py), [runtime and store cache](arondir/provision.py) | [Recipe discovery](tests/test_discovery.py), [offline store preparation](tests/test_provision.py), [repair and resume](tests/test_delivery.py) |
| A model or verification command failed inside the checkout | [Sandbox and model bridge](arondir/harness.py) | [Sandbox integration](tests/test_harness.py) |
| A fault notification was missed or repeated | [Alert ledger](arondir/telemetry.py) and [CLI supervision](arondir/cli.py) | [Resend delivery and retry](tests/test_cli.py), [SMTP delivery and retry](tests/test_telemetry.py) |
| An MCP tool call, OAuth consent, or token revocation behaved unexpectedly | [Web ASGI server](arondir/web.py), [OAuth provider](arondir/mcp_auth.py), [FastMCP server](arondir/mcp_server.py), and [Inbox bridge](arondir/inbox.py) | [Web/OAuth E2E](tests/test_web.py), [OAuth/revocation](tests/test_mcp_auth.py), [MCP tools](tests/test_mcp_server.py), [Inbox protocol](tests/test_inbox.py) |
| An MCP job, `pr_maintenance`, steering, or `auto_merge` gate stalled or misfired | [MCP store](arondir/mcp_store.py), [PR maintenance](arondir/maintenance.py), [Coordination store](arondir/coordination.py), and [Workflow](arondir/workflow.py) (`Workflow.register_handler`) | [MCP coordination](tests/test_mcp_coordination.py), [MCP workflow & auto-merge](tests/test_mcp_workflow.py) |

When adding a GitHub write, save the intended action before making the request. Test a restart after GitHub accepts it but before the local state update. The second run should reconcile the accepted action exactly once.

The [core design](docs/superpowers/specs/2026-11-26-arondir-design.md) describes assignment ownership, restart recovery, public interactions and the sandbox boundary; the [MCP server design](docs/superpowers/specs/2026-12-11-arondir-mcp-server-design.md) covers OAuth 2.1 scoping, the volume-subpath inbox/state boundary, `pr_maintenance`, steering, guarded `auto_merge`, and extensible job types.

## Container deployment

GitHub Actions builds and tests the worker image on pull requests. Successful default-branch builds publish the tested image to GHCR. The [Nori deployment guide](deploy/README.md) covers model connectivity, persistent state, host sandbox requirements, and digest-pinned updates.

## Contributing and license

See [CONTRIBUTING.md](CONTRIBUTING.md) for pull request requirements. Arondir is licensed under the [MIT License](LICENSE).
