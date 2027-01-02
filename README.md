<img src="assets/arondir-logo.png" width="220" height="220" alt="Arondir, a woodland elf holding a plan and pencil">

# Arondir

Arondir is a self-hosted coding agent that turns Markdown specifications into GitHub pull requests. It uses OpenCode with a local model to plan changes, edit code, and run project checks. It can also review pull requests, follow up on CI failures and review feedback, and run autonomous [`pi-autoresearch` optimization loops](#autoresearch-optimization-loops).

Start with [Chat](#draft-a-task-in-chat), try a [manual assignment](#feed-an-assignment) in a disposable repository, [assign a PR for fixes and merging](#maintain-and-merge-assigned-prs), [run a staged GitHub issue workflow](#staged-github-issue-workflow-beta--release), [enable automatic PR reviews](#automatic-pr-reviews), use a private Git repository as a queue, or [delegate work over MCP](#mcp-server-for-external-coding-agents).

## Companion projects

Arondir implements externally written specs. Two companion tools cover dependency maintenance and deployment:

- [Sadoc](https://github.com/tomusdrw/sadoc) updates dependencies, opens pull requests and follows their checks.
- [Nori](https://github.com/tomusdrw/nori) manages self-hosted Docker services and can deploy Arondir from GHCR. See the [Arondir deployment guide](deploy/README.md).

## Install

The container image includes OpenCode, `pi` with `pi-autoresearch`, the GitHub CLI (`gh`), Git, Python and bubblewrap. Supply one or more OpenAI-compatible chat completions endpoints (local loopback servers and/or remote HTTPS providers such as OpenRouter), GitHub credentials and the build tools needed by your target repositories. For Docker host requirements, see the [Nori deployment guide](deploy/README.md).

| Source install requirement | How Arondir uses it |
| --- | --- |
| **OpenCode v2.2.5** | Required for implementation, verification repairs, PR reviews and the benchmark and diff reviews in Autoresearch. Install the self-contained Linux executable on `PATH` and check it with `opencode --version`. The image pins this release by checksum and CI exercises its `opencode run --standalone --format json` interface. Other versions are unverified. [OpenCode release](https://github.com/anomalyco/opencode/releases/tag/v2.2.5) |
| **Pi 1.12.0 (`@earendil-works/pi-coding-agent`) + `pi-autoresearch` v2.4.0** | Required for `autoresearch` optimization jobs. The container image bundles Node.js v26.15.0, `pi`, and `davebcn87/pi-autoresearch` offline under `/opt/pi/`. For source installs, install them separately and set `autoresearch.pi_bin` (if not on `PATH`) and `autoresearch.extension_path` in `config.toml`. |
| **GitHub CLI (`gh`) and Git** | The controller calls `gh api` for GitHub REST and GraphQL operations and `gh search issues` for assignment reconciliation. Git fetches and pushes over HTTPS using `gh auth git-credential` for target repositories. |
| **Linux, Python 3.11+, bubblewrap (`bwrap`)** | The controller runs OpenCode and repository checks in separate sandboxes. The host must permit unprivileged user namespaces. |

### GitHub authentication

Set `owner` to the GitHub user who receives issue assignments and direct review requests. Arondir also uses this login for `claimed_by` in the queue. By default, all work runs as this user. You can [select a GitHub App for some or all tasks](#choose-an-identity-per-task). The controller holds the credentials. The model and repository checks run with a separate environment.

For user mode in a container, set `GH_TOKEN` to the worker account's token in the service environment. The image configures the GitHub Git credential helper. To install from source, use [uv](https://docs.astral.sh/uv/). Run these commands from the repository root as the account that will run Arondir. Skip the three `gh` commands for app-only operation.

```sh
uv tool install .
mkdir -p ~/.config/arondir
cp config.example.toml ~/.config/arondir/config.toml
gh auth login --hostname github.com
gh auth setup-git
gh api --hostname github.com user --jq .login  # must match owner
```

Edit the [example configuration](config.example.toml) for your login, repository allowlist, private specs remote, model endpoint and verification commands. The default config path is `~/.config/arondir/config.toml`. Override it with `ARONDIR_CONFIG` or `arondir --config FILE …`. Use a dedicated private data directory and one active controller per worker identity. Stop earlier schedules that implement or maintain assignments for that identity before enabling Arondir. An external spec writer can keep running.

#### Configure endpoints, model profiles, and task routing

Define one or more OpenAI-compatible endpoints under `[endpoints.<name>]`, bind named model labels under `[models.<label>]` (with `endpoint`, `model`, `reasoning_effort`, and optional per-model `timeout`), and assign labels to tasks under `[routing]`:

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
```

- **Endpoints & credentials:** Loopback endpoints accept `http` or `https`; non-loopback endpoints require `https`. Set `api_key_env` to the host environment variable name holding the Bearer token (never store the secret in TOML). Sandboxes remain completely networkless—the host-side Unix socket relay attaches the Bearer header and rewrites slash/colon model IDs transparently. When `ARONDIR_CONFIG_SYNC=1` is enabled, `[endpoints.*]` stays pinned to the host bootstrap while `[models.*]` and `[routing]` remain editable from the dashboard Config editor.
- **Reasoning effort & timeouts:** Each `[models.<label>]` defaults to `reasoning_effort = "high"` (`"low"`, `"medium"`, `"high"`, or `"default"` to omit the parameter). An optional per-model `timeout` caps model calls and stages only; non-model verification checks keep the top-level `timeout`.
- **Automatic migration:** Existing configs with top-level `endpoint`, `model`, and optional `reasoning_effort` are automatically migrated into `[endpoints.default]`, `[models.default]`, and `[routing]` on startup (both on the host file and in Git when `ARONDIR_CONFIG_SYNC=1` runs `arondir serve`).

Arondir accepts a complete JSON object, including one enclosed in a Markdown code fence. Invalid agent reports can receive up to two corrections. Corrections cannot rerun edits or supply new review IDs and replies. An unreadable benchmark review gets one fresh read-only assessment of the original evidence. An explicit rejection stands. The controller still checks permissions, Git state, benchmark values and command results.

#### Run independent jobs in parallel

Set `workers` at the top level of the TOML file, before the first table. The supported range is 1–64. Start with two if the host and model server can handle two concurrent tasks. Each active job needs its own checkout and sandbox.

```toml
workers = 2
```

Use **Save & apply** in [Settings → Configuration](#editing-configuration-in-the-dashboard) or restart `arondir serve` after editing the host file. The default is `1`. Keep one service and one state directory. A second process using that directory yields to the controller holding `worker.lock`.

The limit applies within each assignment or PR monitoring pass. Independent Chat, MCP, autoresearch and Git assignments can run together, including jobs in the same repository. Work on the same known issue or PR runs in sequence. Task dependencies still apply. During an assignment pass a free worker can pick up new inbox submissions. Automatic GitHub review scans run separately, one review at a time. One-shot CLI commands keep their existing behavior.

Each parallel job has its own run log in **Tasks**. PR follow-up runs appear in **Tasks → Monitoring**. The MCP tool `arondir_capabilities` reports the configured `workers` and the current `active_workers`. A busy controller may be scanning with zero active jobs.

#### Manage the queue

Open **Tasks → Overview** at `/` on the [dashboard](deploy/README.md#tasks-dashboard-and-mcp-server). **New task** offers the task types enabled by the worker.

| What you want to do | Where to start |
|---|---|
| Implement a change or hand off a PR | Choose **New task → Implementation** or **PR handoff**. Enter the repository or PR URL, choose **Create draft**, then check the draft and start the task in Chat. |
| Review a PR once | Choose **New task → PR review**. Paste the PR URL and choose **Create draft**. Findings stay private by default. Check **Review visibility** before selecting **Start review**. |
| Approve an incoming GitHub request | Open **Reviews** or **View requests**. **This PR only** allows public reviews of that PR. See [automatic PR reviews](#automatic-pr-reviews) before granting repository-wide trust. |
| Run an experiment | Choose **New task → Autoresearch**. This opens the experiment form when direct submission is enabled. Workers that only support research through Chat open a draft. |
| Discuss a goal or plan several tasks | Open [Chat](#draft-a-task-in-chat) and send a message or attach a specification. |

Overview shows running tasks, both waiting lists and recent task history. The old `/queue` link still works. Open **All statuses** to filter by **Running**, **Waiting**, **Finished** or **Attention**. On a phone, use the filter button next to the tabs. **Configure workers** opens the TOML editor when enabled.

| List | What the controls affect |
|---|---|
| **Waiting** | Chat and MCP submissions, followed by standalone Autoresearch jobs. Move jobs up or down to change this order. Chat and MCP controls require `jobs:steer` in the worker's `mcp.max_scopes`. |
| **Git queue** | Unclaimed assignments from the latest scan of the private specs branch. These have their own order. The worker rechecks the exact file before claiming or cancelling it. Editing the spec creates a new queue entry. |

Use **Previous** and **Next** to browse each list in groups of 50. The arrows move a job one position, including across page boundaries. After an edit, the dashboard returns to the page containing that job.

**Pause** keeps a waiting job in place until **Resume**. Workers skip paused jobs, unmet dependencies and conflicts with a running assignment. Ordering and pauses survive restarts. A stale form shows the current queue so you can retry the change.

Choose **Cancel** and confirm the request. For an unclaimed Git assignment, **Mark cancelled in Git** asks the controller to record `status: cancelled` on the specs branch. Running Chat, MCP and standalone Autoresearch jobs use their usual cancellation checkpoints. A request cannot undo a published change. Manage automatic GitHub review requests under **Tasks → Reviews**.

#### Choose an identity per task

To publish reviews as a GitHub App and implement changes as `owner`, add these tables to the local worker configuration. Replace both example IDs and restart the worker.

```toml
[github]
default = "user"
implementation = "user"
pr_review = "app"

[github.app]
id = 123456
installation_id = 789012
private_key_file = "github-app.pem"

# Optional: map additional GitHub users or organizations to their own installation IDs
# [github.app.installations]
# example-org = 789012
# partner-org = 998877
```

1. [Register a GitHub App](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/registering-a-github-app) and install it on the repositories it needs. Use the numeric App ID from the app settings and each installation ID from the installation settings URL. To work across multiple GitHub users or organizations with one worker, list each owner under `[github.app.installations]` (case-insensitive); `installation_id` then becomes an optional fallback default.
2. Store the app's private PEM file outside repositories, shared volumes and sandbox mounts. Keep it readable only by the worker. Relative paths start at the TOML directory. To use a secret store, omit `private_key_file` and supply the PEM in `ARONDIR_GITHUB_APP_PRIVATE_KEY`. Actual line breaks and literal `\n` separators both work.
3. Grant each identity access to its repositories and operations. For reviews, allow reading contents, issues, checks and commit statuses, and writing pull requests. Add contents write access for pushes and Actions access for reading logs or rerunning jobs. Give the queue identity read/write access to the specs repository. Check the [GitHub App permission reference](https://docs.github.com/en/rest/authentication/permissions-required-for-github-apps) for the endpoints you use.

Each entry accepts `"user"` or `"app"` and inherits `github.default` when omitted. For **app-only** operation, set `default = "app"`, remove all overrides and keep `[github.app]`. This requires no user token. Keep `owner` as the user login for incoming assignments in either mode.

**Reviewing a PR opened by `owner`** requires a GitHub App as the reviewer and [explicit publication consent](#review-a-pr-opened-by-owner). With [repository auto-review](#review-every-pr-in-selected-repositories), the app can also comment on PRs it opened. It cannot approve them or request changes.

| Key under `[github]` | Operations |
| --- | --- |
| `pr_review` | Manual, queued, MCP and automatic reviews, including discovery, shared policy reads and follow-up |
| `implementation` | Issue reconciliation, implementation, PR creation and maintenance of those PRs |
| `pr_maintenance` | Standalone PR maintenance, including discovery, fixes and merging of assigned PRs |
| `autoresearch` | Experiment checkout, publication and maintenance of the resulting PRs |
| `specs` | Fetches and pushes to the private assignment queue. App mode supports GitHub.com HTTPS remotes. Local paths need no credentials. |
| `propose_config` | Branch, commit and PR creation for `arondir propose-config` |

Arondir uses the selected identity for GitHub API calls, Git fetches, commits and pushes. The controller verifies the app, obtains a [short-lived installation token](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app) and refreshes it in memory. An authentication failure stops that operation. Arondir never falls back to another account. Finish pending writes and open implementation PRs before switching their identity. If the worker reports a pending write from another identity, restore the previous setting and rerun to reconcile it.

### Editing configuration in the dashboard

The **Settings → Configuration** tab at `/config` uses the worker's existing private specs repository and branch. Arondir reads `specs_url` and `specs_branch` from the host configuration. The file `arondir/config.toml` is separate from assignments under `<project>/requirements/*.md` and the optional review policy in `reviews.policy_repo`.

1. [Enable sync in Nori](deploy/README.md#configuration-editor) or set `ARONDIR_CONFIG_SYNC=1` for `arondir serve`. When running the dashboard separately, pass `--config-socket <data_dir>/config-editor/worker.sock` to `python -m arondir.web` and configure admin authentication.
2. Open **Settings → Configuration**. If the file is absent in Git, the editor starts with the deployment's TOML. Check the draft before the first save. Nothing is published at startup.
3. Edit the TOML or ask the **Configuration agent** about your draft. The editor, proposal diffs, **Full proposal** views, validation snapshots, and fenced `toml` blocks in agent replies include TOML syntax highlighting. Review the proposed changes and choose **Apply to editor**. The agent uses the active local model, the draft, the schema and recent chat history. Invalid proposals are retried automatically up to 3 attempts with validation feedback (bounded to the 900-second chat budget); host-only settings are explained rather than edited, failed turns remain in recent chat history as `[Previous attempt failed: ...]`, and the latest failed chat turn offers **Try again**. **Validate** checks the draft without saving and shows a numbered preview. If validation fails, **Ask agent to repair** requests a fix. **Configuration reference** lists fields, types and defaults and links to the JSON Schema.
4. **Save & apply** validates the file, commits changes to the specs branch and writes a private copy to the state volume. The worker applies the saved settings after its current pass. The status changes from **Applying** to **Active** when the worker starts using them. The worker also reads Git on startup.

**Check reply** and the conversation history controls keep your draft and its last validation result in view. **Reload file** replaces the TOML with the version in Git and keeps your unsent question. Editing the TOML while the file is loading cancels the reload.

You can edit in several tabs at once. Each tab keeps the version of the TOML it opened. Changes to assignments on the same branch do not invalidate that version.

If another tab or an external commit changes the file, **Save & apply** stops before overwriting it. The editor keeps your draft and asks the local agent to merge your edits into the latest file. Choose **Review merge** to see what would change in Git. When the proposal already matches Git, the preview shows what adopting it would change in your draft. Check any settings edited on both sides. **Use merged draft** puts the proposal in the editor. Only **Save & apply** publishes it, after checking the version again.

If the agent is unavailable, open the latest file in a new tab and copy your edits across. For a failed chat turn, use **Try again** on the latest error to resubmit the same request without retyping it. **Reload file** discards your draft. If the connection drops during a save, retry **Save & apply** with the same draft. The worker reuses the existing commit if the file already matches.

### Globalne reguły zadań OpenCode

Zapisz reguły w `~/.config/agents/AGENTS.md` na koncie, które uruchamia Arondira.
Sadoc domyślnie czyta ten sam plik. W kontenerze ścieżka musi być dostępna
dla procesu Arondira. **Model otrzyma treść pliku**, więc pomiń hasła i klucze.

Aby zmienić ścieżkę, ustaw `rules_file` na początku [konfiguracji](config.example.toml),
przed pierwszą sekcją TOML. Ścieżki względne zaczynają się w katalogu konfiguracji.

```toml
rules_file = "~/.config/agents/AGENTS.md"  # Ustaw "", aby wyłączyć reguły.
```

Arondir czyta plik przed każdym wywołaniem OpenCode, także podczas recenzji.
Zmiany działają bez restartu. Do piaskownicy trafia treść reguł w `assignment.md`.
Reguły uzupełniają [wytyczne projektu](#project-rules-and-review-depth).
Nie dotyczą poleceń weryfikacji ani zadań `autoresearch` wykonywanych przez Pi.

Użyj zwykłego pliku UTF-8 do 16 KiB. Brak pliku, błąd odczytu lub przekroczenie
limitu powoduje wpis `rules_file_warning` w [dzienniku](#diagnostics-and-email)
i wykonanie zadania bez reguł. Pusty plik jest pomijany bez ostrzeżenia.

## Draft a task in Chat

Open **Chat** at `/chat` on the [dashboard](deploy/README.md#task-conversations). Run `arondir serve` with `enabled = true` under `[mcp]` and allow `jobs:read` and `jobs:submit` in `max_scopes`. Chat uses this worker inbox policy even when the HTTP MCP endpoint is off.

After **Save & apply** in **Settings → Configuration**, wait for **Active**. Chat uses the new model and worker policy on subsequent turns.

1. Describe what you want, attach a UTF-8 Markdown or text file up to 32 KiB, or do both. A message such as “Add CSV export to acme/shop and review the resulting PR” is enough to start. Choose **Send**.
2. Answer any questions. Arondir works out which tasks are needed, their targets and the order in which to run them. The model can correct an invalid response up to three times. Arondir explains any remaining issues in the conversation. Send a clarification or choose **Retry reply** to repeat the last request. **Stop waiting** cancels further corrections and discards a late reply.
3. Expand any proposed task to inspect its brief and settings. Choose **Start tasks** to approve the whole proposal. Arondir queues nothing before confirmation. If the conversation has changed in another tab, reopen it to see the latest proposal.
4. Use **View progress** for job status, results and available PR links. Keep the conversation open for follow-up work. Each new confirmation starts only the tasks in the new proposal.

| Task | What the agent prepares |
| --- | --- |
| Implementation | Repository, requirements, acceptance criteria and optional branch or issue link |
| Autoresearch | Goal, measurement settings, iteration and time limits and whether to open a PR |
| PR review | Inspection scope for an existing PR or one opened by an earlier task. Findings stay private |
| PR handoff | Monitoring and repair context for an existing PR. The worker can push fixes |

A proposal can contain up to eight tasks. Independent tasks may run separately. A review of a new PR waits for its URL. If the earlier task fails, is cancelled or finishes without a PR, the review does not run. Auto-merge is off.

The [example files](examples/) use optional YAML frontmatter. The local model sees the attachment, your messages, the current proposal and summaries of earlier work in this thread. It has no tools or repository checkout. Jobs receive the confirmed briefs and settings. Operators share dashboard history. MCP conversations are private to the creating authorization session. See [limits, recovery and private storage](docs/task-conversations.md).

## Feed an assignment

For a manual trial, copy [the example implementation](examples/implementation.md), set its target to a **disposable repository you control**, replace its requirements, and run:

```sh
arondir run ./my-spec.md
arondir monitor
```

These commands can publish to GitHub. The target must match an entry in `allowed_repos`, and Arondir uses the configured or discovered verification commands. Manual files use local state. Reuse the same file to resume an interrupted job. Set `specs_url = ""` to use only manual assignments.

Arondir keeps planning notes private by default. A small change can proceed with just a title. If the assignment or repository calls for a written plan, the agent can put it in the project's chosen location. A plan alone cannot satisfy an implementation task.

When a model response has a formatting error, the worker can request up to two corrections without repeating edits. The formatter gets the validation error and a sanitized response, with no tools or access to the project. If a review verdict is ambiguous, the read-only reviewer inspects the evidence again. The usual permission, privacy and verification checks still apply.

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

`arondir run` resumes or claims one assignment. The claim must reach the remote branch before development begins. A missing work type means implementation. `arondir monitor` revisits owned PRs and active reviews, with a configurable batch size. Repeated invocations retain job state. Merge-ready PRs await the operator by default.

A [queued review](examples/queued-review.md) identifies a PR, the intended head and the requested focus. The worker checks the live request and compares the reviewed head and base with GitHub immediately before submitting a verdict. If the PR was retargeted during review, Arondir discards the pending verdict and inspects the new diff on a later run. A manual review file can explicitly authorize publication with `publish_review: true`.

### Maintain and merge assigned PRs

1. Add this setting under `[pr_maintenance]`. Use exact repositories inside `allowed_repos`. The default is an empty list.

   ```toml
   [pr_maintenance]
   auto_merge_assigned_prs = ["example-org/widget"]
   ```

2. Apply the configuration in **Settings → Configuration** or restart `arondir serve`. **This also covers existing assignments.** Enable it only where you trust everyone who can assign a PR to `owner` to authorize fixes and merging.
3. Add the configured `owner` under **Assignees** on a same-repository PR. A review request alone starts no maintenance. With `github.pr_maintenance = "app"`, assign the user and grant the app access to read assignments, checks, rules and logs, rerun jobs, push fixes, reply to reviews and merge.

The next full `arondir monitor` pass picks it up (`arondir serve` runs one every 10 minutes by default). PRs share the rotating `scan_limit` batch. An active explicit maintenance or implementation job keeps its existing permissions and takes precedence. Drafts wait and forks are skipped. Remove the assignee to stop further writes. The worker checks the assignment again before each write. If you retarget a PR, remove the assignment for one scan before assigning it again.

Arondir retries transient CI failures, repairs failing checks, updates branches that must catch up with their base, resolves conflicts and addresses review feedback. Only feedback from repository owners, members and collaborators can trigger edits. This applies to bots too, except GitHub App review bots listed in `pr_maintenance.trusted_review_bots` (e.g. `["wp-kodus[bot]"]`), whose unresolved inline review threads and change requests are trusted despite `author_association = NONE`. Arondir verifies fixes before pushing and waits for checks on the new commit.

Open review threads, outstanding change requests, required reviews, failing or pending checks, and unanswered questions prevent merging. The worker merges the checked SHA directly through the GitHub API. It leaves no queued merge behind when unassigned.

This setting works without an MCP session. The shared `[mcp]` settings `allow_pr_maintenance`, `default_merge_method` (default `squash`), `allowed_merge_methods`, `auto_merge_require_checks` (default `true`) and `merge_check_settle_seconds` apply. MCP clients still need their own merge permission. See **Tasks → Monitoring** for progress. Recovery state stays in the worker's private `assigned-prs.json`.

### Staged GitHub issue workflow (beta → release)

Opt individual repositories into an AI-first GitHub issue workflow under `[issues]` without changing behavior for other repositories. All three lists accept exact `owner/repo` names, `owner/*` patterns, or `group:<name>` references bounded by `allowed_repos`:

```toml
[github]
default = "user"
implementation = "user"
pr_review = "app"

[pr_maintenance]
trusted_review_bots = ["arondir-bot[bot]"]

[reviews]
enabled = true
auto_review_repos = ["example-org/widget"]
owner = true

[issues]
auto_intake_repos = ["example-org/widget"]
staged_repos = ["example-org/widget"]
auto_merge_repos = ["example-org/widget"]
auto_merge_require_checks = true
merge_check_settle_seconds = 60
default_merge_method = "squash"
beta_label = "in-beta"
```

1. **Assign an issue to `owner`:** On `arondir run`, `auto_intake_repos` automatically creates `<owner>--<repo>/requirements/issue-<N>.md` in `specs_url` (one spec file per issue, preserving full Git history across rounds).
2. **Beta PR (`Ref #N`):** In `staged_repos`, Round 1 opens a PR referencing the issue (`Ref #N`) without closing it. `arondir-bot` receives linked `Ref #N` issues (tagged `closing: false`) so repo-level rules in `.arondir/reviews/` can verify feature-flag gating.
3. **Guarded auto-merge:** In `auto_merge_repos`, Arondir merges once CI is green, all review threads are resolved, the issue is still open and assigned to `owner`, and—when the repo is also in `reviews.auto_review_repos`—the reviewing GitHub App has posted `APPROVED` on the exact current `head` SHA.
4. **Natural conversation in `in_beta`:** After a beta PR merges, Arondir records the merged PR in the spec, adds `beta_label` (best-effort), posts a short human-style update comment, and monitors the issue. Collaborators (`OWNER`, `MEMBER`, `COLLABORATOR`, non-bot `User`) reply in plain language—no slash commands needed:
   - Casual discussion (`"still testing"`) is ignored without spam (`wait`).
   - Questions get a natural reply (`reply`).
   - Change requests open a follow-up `Ref #N` PR on branch `arondir/<key>-r<round>` with controller-extracted diffs of prior merged PRs (`iterate`).
   - Clear approval to ship opens a final `Closes #N` PR removing the beta gate only for this issue's changes (`release`, requiring `confidence == "high"`—ambiguous approval asks for confirmation first). Merging removes `beta_label`, closes the issue, and completes the spec.
5. **Pause or stop:** Unassigning `owner` pauses work immediately; closing the issue marks the spec `issue_closed` and removes `beta_label`. Closing an unmerged follow-up PR in Round 2+ returns the spec to `in_beta` so already-merged beta changes are never stranded. Active `in_beta` specs and their merged PR links appear in the **In beta** section on **Tasks → Overview** (`/`) via `public-state/staged-issues.json`.

**Target repository conventions:** Feature-flag mechanics and deployment stay in the target repository rather than Arondir's controller:
- Document the `beta` flag convention in the target repository's `AGENTS.md` (how to gate new behavior behind `beta` during beta rounds and how to remove only that issue's gate on release).
- Add a repo-specific review rule in `.arondir/reviews/feature-flag.md` requiring new behavior to sit behind `beta` on non-closing (`Ref #N`, `closing: false`) PRs and verifying clean gate removal on closing (`Closes #N`, `closing: true`) PRs.

### Review a PR opened by owner

Select `pr_review = "app"` under [`[github]`](#choose-an-identity-per-task). The following options authorize a public verdict, including approval when required checks pass.

- **Repository.** [Enable auto-review](#review-every-pr-in-selected-repositories) for an exact repository and keep `owner = true`.
- **Manual file.** Copy [manual-review.md](examples/manual-review.md) to `review.md`. Update `target_repo`, `source_pr_url` and the review instructions. Keep `publish_review: true` and run `arondir run ./review.md`.
- **MCP.** Call `submit_review` with the PR URL, the review scope and `publish_review` set to `true`. Omit that flag for private findings.

## Automatic PR reviews

### Review every PR in selected repositories

Install the [GitHub App](#choose-an-identity-per-task) on each repository. In **Settings → Configuration** or the worker TOML, edit the existing sections. Keep the installation IDs under `[github.app]` and make sure `allowed_repos` includes the target.

```toml
[github]
pr_review = "app"

[reviews]
enabled = true
auto_review_repos = ["example-org/widget"]
owner = true
self = true
bots = false
drafts = false
publish_checks = false
```

Save and apply the configuration or restart the worker. **Each listed repository authorizes public reviews without a request.** Use exact repository names. The default list is empty. `trusted_repos` alone only grants consent for requested reviews.

By default the app reviews existing and new open, ready PRs by people, including the configured `owner`. **On PRs the app opened, it only posts comments.** It skips other bots and waits for drafts to be ready. These local settings apply to automatic reviews in every listed repository.

| Setting | Default | Effect when changed |
| --- | --- | --- |
| `owner` | `true` | Set to `false` to skip PRs by the GitHub login in `owner`. |
| `self` | `true` | Set to `false` to skip PRs opened by the reviewing app, even when other bots are included. |
| `bots` | `false` | Set to `true` to include PRs from other bots. |
| `drafts` | `false` | Set to `true` for comment-only draft feedback. Marking the PR ready starts a new review even on the same commit. |

When `bots = false`, a direct request or authorized command for another bot’s PR follows the [review on request](#review-on-request) rules. It needs separate consent and waits for a ready PR. Commands cannot override a disabled owner or reviewing-app setting.

Arondir posts a GitHub review with a summary and inline comments for findings on verified diff lines. New commits follow [the configured delay](#what-triggers-another-review). Use `@arondir-bot stop` or **Tasks → Reviews → Stop watching** for one PR. Removing the repository from `auto_review_repos` stops unsolicited follow-up. Direct requests and commands keep their own consent rules.

### Show review progress on GitHub

To show an optional **Arondir Review** check on the reviewed commit, grant the app [**Checks → Read and write**](https://docs.github.com/en/rest/checks/runs#create-a-check-run), [approve the permission change on the installation](https://docs.github.com/en/apps/maintaining-github-apps/modifying-a-github-app-registration) and set `publish_checks = true` under `[reviews]`. This covers opted-in repositories, authorized commands and direct GitHub requests handled by the app. You can leave `auto_review_repos` empty to use checks only on request.

The check starts as `in_progress` after consent and before the model runs, and stays open while the review waits for required CI. While running, Arondir updates its output with the current public-safe stage (`Preparing review`, `Running local checks`, `Reviewing changes (pass X of Y)`, `Verifying findings`, `Publishing review`, or `Waiting for required checks`). Progress updates are best effort and never include private rule names, local commands, or raw errors. The completed check links to the submitted review. Approval reports success, comments report neutral and requested changes report failure. Stopping a review cancels the running check. Check write errors appear in **Tasks → Reviews** and leave review submission enabled.

When the reviewing account has **Issues → Read and write** permission, Arondir also adds a temporary 👀 reaction to the PR itself when a public review begins and removes it once the review finishes, stops, fails, or waits for required checks. No status comment is posted to the PR thread, except a pending re-review notice during the push delay when `pending_notice` is enabled. In **Tasks → Reviews**, the panel auto-refreshes every 5 seconds while a review or scan is running (15 seconds when idle), shows the live stage and **View run** link on active rows, and displays per-pass progress on **Tasks → Overview** and `/runs/<id>`.

### Review on request

1. Set `allowed_repos` in the [worker configuration](config.example.toml). Use exact names or an organization such as `example-org/*`. This is the outer limit for review targets.
2. Enable the following section and restart `arondir serve`. The worker account needs access to read code, PRs, discussions, checks and rules, and to submit reviews. Running `arondir reviews` performs one scan and **can publish to GitHub**.

   ```toml
   [reviews]
   enabled = true
   poll_seconds = 30
   delay_seconds = 1800
   trusted_repos = []
   ```

3. On an open PR, request a review from the `owner` user or [post a command for the GitHub App](#github-app-review-commands). With `github.pr_review = "app"`, the app publishes as `<app-slug>[bot]`. GitHub may keep the user's request pending after the app responds. Arondir tracks the submitted review to avoid repeating it.
4. Open **Tasks → Reviews** at `/reviews` on the [authenticated dashboard](deploy/README.md#review-approvals-and-webhooks). Leave **This PR only** selected and click **Review PR** to permit public reviews of that PR. To allow all current and future requests in that repository, including comment commands, select **Trust repository** and confirm with **Trust & review**.

Use **Ignore** for a pending request. Expand an **In progress** row to open the latest review, check the earliest follow-up time in UTC or **Stop watching**. Ignoring or stopping a PR lasts until closure. Expand **Trusted repositories** to revoke a dashboard grant. Explicit single-PR grants and configuration grants remain independent. **Refresh** updates the worker's latest status and remaining wait time in place. Your choices stay with the same pull requests.

Without a dashboard, set `trusted_repos = ["example-org/widget"]` for unattended reviews. A wildcard in `allowed_repos` alone never grants automatic consent. Team assignments and ordinary mentions do not start a review. Feedback on the app's own PRs or drafts requires [repository auto-review](#review-every-pr-in-selected-repositories). The opt-in mode runs independently of manual, queue and MCP assignments.

#### Repo groups

Access control is three layers, in order: **ceiling** (`allowed_repos` — the worker may never go outside it), **opt-in** (`trusted_repos`, `auto_review_repos`, `pr_maintenance.auto_merge_assigned_prs`, `issues.auto_intake_repos`, `issues.staged_repos`, `issues.auto_merge_repos` — what extra behaviour a repo gets), and **reach** (the GitHub App installation must actually cover the repo, otherwise the Reviews panel warns).

Define a set of repos once and reuse it in `allowed_repos`, `pr_maintenance.auto_merge_assigned_prs`, `issues.auto_intake_repos`, `issues.staged_repos`, `issues.auto_merge_repos`, `reviews.trusted_repos` and `reviews.auto_review_repos` with a `group:` prefix — adding a repo to a group updates every list that references it:

```toml
allowed_repos = ["group:core", "group:all_example"]

[repo_groups]
core = ["example-org/widget", "example-org/api"]
all_example = ["example-org/*"]

[pr_maintenance]
auto_merge_assigned_prs = ["group:core"]

[reviews]
trusted_repos = ["group:all_example"]
```

Groups hold exact repos or `owner/*` patterns. A wildcard in a list is a real grant for the whole owner: `trusted_repos` auto-approves requested reviews, `auto_review_repos` publishes unsolicited reviews (expanded from the owner's visible repositories once per discovery window), `pr_maintenance.auto_merge_assigned_prs` auto-merges assigned PRs, and `issues.auto_intake_repos` / `issues.staged_repos` / `issues.auto_merge_repos` apply to every matching repository under the owner. Wildcards are only accepted when `allowed_repos` contains the same `owner/*`. The shared review policy may reference groups only for `trusted_repos`. If an exact opted-in repo is not visible to the GitHub App installation, **Tasks → Reviews** shows a warning instead of failing silently.

### GitHub App review commands

With automatic reviews enabled and `github.pr_review = "app"`, post one command as the entire comment in the PR's **Conversation** tab. Replace `arondir-bot` with your app's slug. Both `@arondir-bot` and `@arondir-bot[bot]` work. You can leave **Reviewers** empty.

| Comment | Effect |
| --- | --- |
| `@arondir-bot review` | Request a general review and follow-up. |
| `@arondir-bot review security` | Prioritize security, including access control, data exposure and unsafe inputs. |
| `@arondir-bot rereview` | Request a fresh review immediately, even on the same commit. |
| `@arondir-bot stop` | Stop automatic reviews on this PR and clear its single-PR grant. A newer review command can resume them. |

With [**Issues → Read and write**](https://docs.github.com/en/rest/reactions/reactions#create-reaction-for-an-issue-comment), the app reacts to the selected comment with 👀 when it starts a review and 👍 when it applies an explicit stop to an authorized watch. Approve the updated permissions on the installation. A command waiting for consent or a ready PR gets no reaction until work starts. Reactions work independently of `publish_checks`. A failed reaction does not interrupt the review.

The author must be a human repository owner, member or collaborator with current write access. Arondir checks GitHub permissions again before publishing. The latest eligible command wins. Deleting the active command, editing it away or losing write access suspends follow-up and preserves any single-PR grant. Post a new command to resume. After an explicit `stop`, an untrusted repository requires fresh approval. A dashboard **Ignore** or **Stop watching** remains in effect until closure.

The same repository allowlist, consent, draft, author and required-check rules apply. A command on the app's own PR can only trigger comment-only feedback when `self` is enabled in a listed repository. For a PR by the configured `owner`, use [explicit publication consent](#review-a-pr-opened-by-owner). Inline replies, quoted examples and review bodies cannot issue commands.

### What triggers another review

Arondir keeps watching after approvals, comments and requests for changes. By default, it waits **30 minutes** after detecting a new head or a change of target branch. Another push resets the timer. A direct re-request, a new review command or a new or edited human message skips this delay. Messages can be PR comments, inline replies or review bodies from the PR author, repository owners, members or collaborators. Arondir answers in the next review summary. Its own messages and bot comments do not trigger another review. Closing or merging stops follow-up. Withdrawing a direct request ends that request. A repository-wide grant remains active.

During the delay, Arondir posts one pending notice in the PR conversation (when `pending_notice = true`, the default). It marks the previous review as superseded by the new push and shows the scheduled time in UTC. A further push updates the same notice instead of posting another. React 🚀 or 👀 to the notice — or post `@<app-slug> rereview` — to run the re-review immediately. Only a human owner, member or collaborator with write access can accelerate it; bot and unauthorized reactions are ignored. When the re-review runs, the notice is edited into a short link to the new review. The first review has no pending notice, and a `delay_seconds` of 0 runs immediately.

In GitHub App mode, review summaries, pending notices and questions on pull requests carry a folded `<details>` help listing only the commands relevant to that comment. User-mode comments have no help.

The worker checks up to `scan_limit` PRs per scan. [Signed webhooks](deploy/README.md#review-approvals-and-webhooks) and operator decisions wake an idle worker within its inbox interval (2 seconds by default). Busy workers finish their current work first.

Without a webhook, the worker checks known PRs every `poll_seconds` using batched GitHub queries. It caches [GitHub CLI search](https://cli.github.com/manual/gh_search_prs) results for two minutes. App mode also searches open PR comments for the app slug. Each search covers up to 1,000 recently updated open PRs. New comments can take time to appear in the GitHub search index. Enable **Issue comments** on the signed webhook for faster discovery. Running `arondir reviews` bypasses both optimizations. The worker rechecks GitHub identity, current PR and authorization before publication. It saves pending reviews privately so a restart can reconcile an accepted review.

### If a review appears stuck

Open **Tasks → Reviews → Review ledger** and compare **Last GitHub search** with the time you requested review. **Last scan** can be more recent because the worker also checks known PRs using cached results or processes inbox updates. The page auto-refreshes every 5 seconds while a review or scan is active (15 seconds when idle). **Refresh** fetches the latest snapshot in the background. It does not force a GitHub search.

- **Reviewing** shows the active PR review stage or pass and links to its live log with **View run**. **Worker busy** identifies another task occupying the worker. **Scanning** means the worker is checking requests. Use **View run** in any of these states to inspect the live log. A successful scan with no work discards its log.
- **Scan history** lists the start times of the last 30 scans, the repository rules and how many candidates were selected. Excluded requests appear as counts only. **Scan overdue** appears when the worker is idle and the last scan finished more than two polling intervals or a minute ago, whichever is longer.
- **PR history** shows the last 100 changes, including approval decisions, skipped requests, CI waits, verdicts and closures. Failed scans and individual review problems link to their run logs while retained. Times are in UTC. History starts with the first scan by the updated worker, survives restarts and resets when the owner, repository scope or GitHub installation changes.

| What you see in Reviews | What to check |
| --- | --- |
| A request is missing | Check the direct reviewer, allowed repositories and last successful search in **Review ledger**. Allow two minutes for the next search at default settings. A busy installation may need several scans. |
| Paused by the shared policy | Check `enabled` on the configured GitHub branch. If the panel reports an error instead, check the worker logs, file contents and read access. |
| Waiting for required checks | Arondir retries after 30 seconds, doubling the interval up to five minutes. A new review request or eligible comment skips this wait. |
| Review stopped before publication | Check whether the request was withdrawn or the PR changed. If the PR reports a permission denial (HTTP 403), check write access for the account submitting reviews. |
| Submission unconfirmed | Arondir checks GitHub for an accepted review before retrying after five minutes. A rejected payload (HTTP 422) gets regenerated on retry. |
| Waiting for GitHub review check cleanup | Restore access for the original app installation. The worker retries outstanding updates even after closing the PR or disabling new checks. |
| Older check updates exceeded the retry queue limit | Check GitHub for unfinished runs after an outage. Arondir retries the eight most recent pending updates per PR. |
| Review interrupted or scan failed | Open **View run**. Check **PR history** for a confirmed verdict before requesting another review. The worker can fail after GitHub has accepted a submission. |
| PR unavailable | Check that the account still has access. A temporary GitHub 404 preserves the watch and any decision to ignore the PR. |

### Project rules and review depth

Arondir combines built-in review rules, optional global operator rules on the worker host, and repository rules read strictly from the verified **base commit**. Set these optional keys under `[reviews]` in `config.toml`:

- `rules_dir` (default `"reviews"`, resolved relative to `config.toml`'s directory; set `""` to disable): host directory for global `review.toml` and `*.md` rules. Stays local to the host, is excluded from `reviews.policy_repo`, and cannot be pointed to a different path in the dashboard editor.
- `max_passes` (integer `1`–`6`, default `4`): maximum rule-evaluation passes per review. `default` runs first, followed by named passes in alphabetical order; overflow passes fold into `default`.
- `max_diff_chunks` (integer `1`–`6`, default `3`): maximum package/directory diff chunks for large PR blocking passes.
- `min_confidence` (`"low"`, `"medium"`, or `"high"`, default `"low"`): minimum finding confidence before publication. Setting `"medium"` (recommended) or `"high"` enables a single-shot self-calibration filter after Pass 2 (routed via `[routing].pr_review_verify`, falling back to `pr_review` / `default` so it runs locally at zero extra API cost) that drops weak/speculative nitpicks while preserving active repository rule findings and never escalating `REQUEST_CHANGES` to `APPROVE`.

| Built-in rule ID | Default severity | Default pass | Scope / trigger |
| --- | --- | --- | --- |
| `defects` | `blocking` | `default` | Correctness, regressions, resource cleanup, and security defects in the diff |
| `closing-issues` | `blocking` | `default` | Linked same-repository closing issues (`requires_issues: true`) |
| `docs-sync` | `advisory` | `completeness` | Missing or stale live documentation, READMEs, and example configs across the repo (`pr` scope, excludes historical plans/specs) |
| `consistency` | `advisory` | `conventions` | Adherence to existing codebase conventions, types, and patterns |
| `logging-naming` | `advisory` | `conventions` | Operational log levels, safe error logging, diagnostic values, and domain naming (non-test files) |
| `api-encapsulation` | `advisory` | `design` | Public API surface and cross-module/package boundaries (non-test files) |
| `duplication` | `advisory` | `design` | Duplicated logic or reimplemented existing helpers |
| `repo-fit` | `advisory` | `design` | Scope necessity and architectural fit (`pr` scope) |
| `alternatives` | `advisory` | `design` | Simpler or safer alternative approaches (`pr` scope) |
| `test-quality` | `advisory` | `design` | Test reliability, realism, assertions, and resource cleanup (test files only) |

All built-in rules are enabled by default and organized into four focused passes (`default`, `completeness`, `conventions`, `design`). Any repository can opt out of individual built-in rules via `[rules.<id>] enabled = false` in `.arondir/review.toml` (unless locked by the host), or collapse passes with `reviews.max_passes = 1`.

To customize rules globally across repositories, place Markdown files with YAML frontmatter (and optional `review.toml`) in `<rules_dir>/`. Setting `locked = true` prevents repositories from disabling, weakening, or overriding that rule (for example, `reviews/auth-guards.md`):

```markdown
---
id: auth-guards
title: Enforce authorization checks on new endpoints
severity: blocking
pass: security
paths:
  - "api/**"
locked: true
---
Verify every new or modified handler checks authentication and ownership before reading or mutating records.
```

To customize reviews per repository, commit `.arondir/review.toml` and optional `.arondir/reviews/*.md` files on the target base branch. In `.arondir/review.toml`, `[rules.<id>]` adjusts metadata (`enabled`, `severity`, `pass`, `model`, `paths`, `exclude`) on unlocked built-in or global rules (and rule frontmatter in global or repository `*.md` files also supports `model: <label>`). Rules assigned different `model` labels are automatically split into separate `(pass, model)` passes within `reviews.max_passes`; unknown labels emit a warning and fall back to the `pr_review` default model. A colliding `.arondir/reviews/<id>.md` file attaches as an untrusted addendum rather than replacing the trusted rule body:

```toml
# .arondir/review.toml
[review]
instructions = "Prioritize backward compatibility for public CLI flags."

[rules.alternatives]
enabled = false

[rules.defects]
pass = "core"
model = "or-smart"
```

Arondir also continues to read [AGENTS.md](https://agents.md/) (root and directories containing changed code), root `CLAUDE.md`, `.github/copilot-instructions.md`, [CodeRabbit path instructions](https://docs.coderabbit.ai/pr-reviews/review-instructions) in root `.coderabbit.yaml` or `.coderabbit.yml`, and [instruction documents](https://docs.coderabbit.ai/configuration/documents) under root `.coderabbit/instructions/`. Supported patterns include `*`, `**`, `?`, bracket classes and a single brace list. Custom checks, nested package configurations and full Minimatch syntax are outside this subset.

All review modes take repository rules from regular files at the verified **base commit**. Proposed changes to those rules remain visible in the diff. Guidance is bounded to 1,024 changed paths, 64 files (64 KiB each, 128 KiB combined), `32 KiB` of trusted rules and `24 KiB` of untrusted guidance per pass. Malformed or oversized rules can be skipped. The read-only reviewer inspects the diff, surrounding code, callers, tests, linked closing issues, prior threads and CI. In automatic mode a separate model session challenges proposed blocking findings against their cited rule criteria. The controller checks inline locations against the diff and requires passing required checks for approval. Reviews never authorize branch edits or merging.

Before a fresh review, Arondir runs the repository's [local checks](#automatic-project-preparation) on a disposable copy of the PR head. Both review sessions receive the same result. A failed local check prevents approval. A reviewer can still flag a defect supported by the diff. If no local check is configured or discovered, review proceeds with code, tests and GitHub evidence. Setup errors stay in the worker's diagnostics.

The review describes the change in behavior. Inline findings identify the trigger, impact and a suggested fix or test. Follow-ups address remaining issues and questions. The worker screens summaries, findings, questions and replies for internal commentary before sending them to GitHub.

### Shared review policy on GitHub

Keep the worker's credentials and local access limits on the host. To share the review policy, set these additional keys inside the local `[reviews]` table and put [this example](examples/arondir.toml) in the selected repository. Choose a trusted branch and restrict who can merge into it.

```toml
policy_repo = "example-org/arondir-policy"
policy_branch = "main"
policy_path = "arondir.toml"
```

The shared file accepts only `[reviews]` with optional `enabled`, `delay_seconds`, `trusted_repos` and `instructions`. Each supplied value replaces its local counterpart. Omitted values inherit local settings. Dashboard grants remain separate. The remote policy can pause locally enabled reviews. It cannot turn on a locally disabled worker, extend `allowed_repos`, set commands or change the policy source. Keep secrets out of the file and instructions. The worker reloads it each scan and checks it before publication. Invalid or unavailable policy pauses automatic reviews until it recovers.

Anyone with access can propose changes in GitHub. To have Arondir open a proposal, give its account branch and PR write access to the policy repository and run `arondir propose-config ./examples/arondir.toml` with the desired shared file. This validates the policy, commits on a separate branch and prints the PR URL. The new settings take effect after merge.

Retry with the same file contents to recover an interrupted proposal. Arondir verifies the branch, commit and author before returning an existing open PR. If the previous PR closed, retrying opens a fresh proposal against the current base. If the file already matches the configured branch, the command reports that the policy is already in effect and makes no writes.

## Autoresearch optimization loops

Arondir supports `work_type: autoresearch` assignments powered by [`davebcn87/pi-autoresearch`](https://github.com/davebcn87/pi-autoresearch) running via `pi --mode rpc` inside a networkless `bwrap` sandbox. Each run uses a disposable remote-free local `.git` repository in `work/` (with no credentials or hooks), streams experiment metrics to `data_dir/autoresearch-state/<job_id>.json` (and live MCP `public-state/jobs/<job_id>.json` projections when submitted over MCP), resets cleanly to the best kept commit when finished, and strips `.auto/` and `.pi*` runtime files before running verification and opening a PR.

Submit, inspect, or cancel jobs from the CLI (or via MCP `submit_autoresearch` / `submit_job` and **Tasks → Autoresearch** at `/autoresearch`):

```sh
arondir autoresearch --repo example-org/widget --goal "Reduce parser latency" \
  [--base main] [--public-title "Speed up parser"] \
  [--max-iterations 25] [--max-minutes 60] [--no-pr] \
  [--measure-cmd "./bench.sh"] [--checks-cmd "pytest -q"] \
  [--metric-name latency] [--metric-unit ms] [--metric-direction lower] [--now]
arondir autoresearch status [JOB_ID]
arondir autoresearch cancel JOB_ID
```

Without `--now`, `arondir autoresearch` writes an atomic job file to `data_dir/inbox/` for the worker to claim; with `--now`, it runs immediately under `worker.lock`. You can also queue or run Markdown specs like [the example autoresearch spec](examples/autoresearch.md) with `work_type: autoresearch` and the same optional frontmatter fields (`base_branch`, `public_title`, `max_iterations`, `max_minutes`, `open_pr`, `measure_cmd`, `checks_cmd`, `metric_name`, `metric_unit`, `metric_direction`).

### Running an offline benchmark

Choose an outcome users can observe. For example, to improve PWA startup, time a cold launch until the first usable screen under fixed conditions. Counting splash images cannot establish that the screen appears sooner. If the sandbox lacks the browser or fixtures needed to measure it, the job ends without publishing a branch or PR. Look in the job diagnostics for the reason.

1. **Prepare the benchmark.** A tool-free model call reads the goal alone to identify the user outcome before seeing any suggested metric, scripts or scores. If success requires a shorter wait, the worker requires elapsed time with lower values better. Supply `measure_cmd` or let OpenCode prepare scripts in an isolated copy. The command runs from the project root and must print exactly one finite primary value on stdout, for example `METRIC launch_ms=824.5`. Secondary metrics can have their own lines. Set `metric_name`, `metric_unit` and `metric_direction` to constrain the selection.
2. **Validate the goal.** A separate read-only OpenCode review checks that the script measures the requested outcome. It identifies fixed drivers and fixtures and names the application paths that Pi may optimize. If there are no fixed repository inputs, the review must name individual application files. The worker runs the benchmark on the unchanged base and saves the measurement and path restrictions before starting Pi. Pi gets read-only copies of the scripts and must record its first passing run on the original commit.
3. **Verify the candidate.** Pi's logged scores select a commit. Arondir independently reviews its staged diff and runs the frozen benchmark three times on each clean Git tree, alternating run order. Every candidate sample must beat every baseline sample in the requested direction. The difference between medians must exceed the range of each series. This also applies to runs with `open_pr: false`. A changed project runtime, an edited benchmark driver or fixture, or changes to existing package scripts prevent verification.
4. **Check for regressions.** Arondir combines repository or wildcard `[checks]`, discovered pnpm checks, agent-selected checks when no override is set, a root package `build` script when present, and `checks_cmd`. At least one check is required to open a PR. Pi gets the credential-free checks in `.auto/checks.sh`. The worker runs the required checks independently. For changed files under `public/`, it runs the production `start` script on the supplied `PORT` and checks anonymous HTTP responses for status 200 and matching content. Redirects to login fail verification.
5. **Publish the evidence.** The PR describes the user problem, the staged changes, the workload, both sample series, their medians and the local checks. The experiment history stays in the job. A rejected metric, an inconclusive comparison or a failed check prevents publication.

When `measure_cmd` is omitted, a later job with the same submission source (including MCP session), repository, branch, goal, metric settings and checks can reuse the reviewed baseline scripts. The private cache under `data_dir/autoresearch-benchmarks/` stores up to 16 scripts totaling 128 KiB per entry. It excludes `checks.sh`, configuration, logs and previous scores. Entries older than `retention_days` are ignored immediately and removed during worker cleanup.

### Reading results and retrying

1. Open a job under **Tasks → Autoresearch** and expand **Benchmark setup** to inspect failures. Pi can add a follow-up explanation when it starts the next attempt. If Pi finishes or exhausts its budget with only setup failures or an empty log, the job ends with `benchmark_setup_failed`.
2. Read **Total attempts** against the iteration budget. For example, two failed builds, a baseline and one kept improvement consume four attempts. The dashboard shows two setup failures, one kept change and zero experiment crashes. The CLI and JSON API count both the baseline and improvement as keeps.
3. Use **Retry job** on a finished inbox job to repeat the search. Look for **Reused measurement scripts** or run `arondir autoresearch status JOB_ID` and check for `benchmark_reused: true`. The flag means scripts were loaded for review. Setup may adapt them before the worker validates a fresh baseline. To specify a different measurement, submit a new job with `--measure-cmd`.

A missing or rejected measurement ends with `benchmark_setup_failed`. Changes to the frozen definition or baseline end with `invalid_benchmark`. A failed comparison or project check ends with `verification_failed`. Run `arondir autoresearch status JOB_ID` for a redacted diagnostic or read `diagnostic_tail` in the job state. Interrupted runs with existing measurements and no saved definition require a fresh job.

The JSON API retains the original attempt numbers and exposes `setup_count`, `kept_count`, `benchmark_reused` and each attempt's `phase`. Older complete histories are classified on read. Only newly observed baselines can populate the cache.

By default, the next `arondir run` resumes an interrupted search from its best kept commit or the starting commit within the remaining time and attempt budgets. Set `resume_on_restart = false` to finalize existing results immediately on restart. Failed publication checks can trigger [agent repair rounds](#verification-repairs) on a copy of the winning change. The original experiment stays intact. The worker reviews and measures each revised patch against the same baseline before publication. Unresolved verification and harness failures remain terminal. You can retry finished inbox jobs from the dashboard or JSON API.

After publication, `arondir monitor` follows CI and trusted review feedback on the same PR. It works in a separate checkout and preserves Pi's experiment history. Before pushing each fix, the worker repeats the review, measurements and checks against the same baseline. The PR description records the measurements at opening. The job shows the verified results for the latest published revision. Opening a research PR grants no permission to merge it. Existing MCP authorization and merge conditions still apply.

### Autoresearch settings

Configure defaults and hard ceilings under `[autoresearch]` in [config.example.toml](config.example.toml).

- `enabled`: enable or disable UI/API/CLI/MCP autoresearch submissions (`true`).
- `pi_bin`, `extension_path`: optional overrides for source installs (container defaults to `/opt/pi/bin/pi` and `/opt/pi/pi-autoresearch`).
- `default_max_iterations` / `max_iterations_limit`: default and ceiling for logged attempts, including setup and baseline (`25` / `100`).
- `default_max_minutes` / `max_minutes_limit`: default and ceiling for wall-clock budget in minutes (`60` / `480`).
- `default_open_pr`: whether improvements open a PR by default (`true`).
- `notify_on_complete`: send a completion email report when `[email]` is enabled (`true`).
- `resume_on_restart`: continue interrupted runs within remaining budgets (`true`).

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

### Draft through MCP

With `jobs:read` and `jobs:submit`, call `start_conversation` with a message, the UTF-8 contents of a file in `spec`, or both. The agent can infer multiple task types in one turn.

```json
{
  "message": "Add CSV export to acme/shop and review the resulting PR."
}
```

1. Call `get_conversation(conversation_id)` while the status is `waiting`. Read the assistant's reply and the proposed `tasks`. An empty list can indicate a question. Check `model_http_status` on failed turns.
2. Use `reply_to_conversation(conversation_id, revision, message)` to answer or request changes. Each reply replaces the unsubmitted proposal. `stop_conversation_turn` stops a pending turn.
3. Show the user the tasks and effects. After approval, call `submit_conversation(conversation_id, revision)` with the reviewed revision. Repeating the same request after a timeout does not duplicate work.
4. Read `batches` for submitted tasks with individual job IDs and stages. `job_ids` lists all jobs from the thread. Use `get_job` for details. Send another message to request follow-up work. `list_conversations` lists up to 30 recent threads.

A file or message can include an optional `target` hint. For a fixed single-task draft, pass `job_type` and a target in the arguments or file metadata. Those drafts support manual `draft` and `options` edits. The direct submission tools remain available.

### Tools

- **Delegate work:** `submit_implementation` (Markdown spec + optional inline reference/prototype `attachments` mounted read-only at `/attachments`, optional `base_branch`, `source_issue_url`, `auto_merge`), `submit_autoresearch` (`pi-autoresearch` optimization loop with goal, benchmark/check commands, iteration/minute budgets, metric direction, `open_pr`, and optional `auto_merge`), `handoff_pr` (babysit an already-open same-repo PR including user-authored PRs with passive `context`, optional active `initial_instruction`, and optional `auto_merge`), `submit_review` (private MCP findings by default when `publish_review=false`, or published GitHub review when `true`), and `submit_job` (extensible `job_type` + `payload` envelope).
- **Inspect & steer:** `arondir_capabilities`, `list_jobs`, `get_job` (including live autoresearch experiment metrics and sanitized diagnostics), `get_job_logs`, `answer_clarification`, `steer_job` (pre- or post-PR imperative `instruction`, passive `context`, and `auto_merge` toggles), and `cancel_job` (also aborts active `pi-autoresearch` loops cleanly).

If an implementation hits a technical failure during planning, `get_job` shows `status=in_progress` and `stage=blocked`. The worker retains the assignment and can retry it after 15 minutes. A question for the requester uses `status=needs_clarification`.

For a failed source issue read, check the `github` events in `get_job_logs(job_id, run_id=...)`. The `endpoint` field distinguishes `issue` from `issue_comments`. A failed command records its exit code, a safe reason and the HTTP status when available. Raw CLI error output stays out of the log.

Arondir reads up to 20 pages of 100 items per GitHub REST collection within one timeout. If more pages remain, the worker reports a page limit error and discards the incomplete result.

MCP auto-merge requires `mcp.allow_auto_merge = true` in `config.toml`, an active non-revoked session holding `jobs:merge`, passing checks/reviews (with a 60s zero-check settle guard), and no pending clarifications or steering instructions.

## Automatic project preparation

For implementations and reviews, a repository-specific `[checks]` entry takes precedence over `"*"`. Repository names are case-insensitive. If neither is set, Arondir uses a read-only agent to inspect the clean checkout for offline verification commands. This lets it find project-specific checks in CI, build files and documentation across languages. For implementations it keeps the checks selected on the base commit even if a candidate edits the scripts or workflow files.

For reviews of Python projects that declare pytest in `pyproject.toml`, Arondir can select `python3 -m pytest -q` directly. The worker image includes a read-only Python environment with pytest and Arondir's runtime and development dependencies. Tests import the checked-out code. Use [local toolchains](#local-toolchains) for additional dependencies or a source installation. The worker does not install arbitrary Python packages from pull requests.

For a pnpm project, commit the lockfile and declare the Node and pnpm versions. Arondir also discovers root verification scripts from CI and falls back to conventional script names. A numeric Node major such as `24` selects a release on the first cold start. A full Node version and an exact pnpm version make the runtime reproducible across hosts.

Preparation runs in three steps:

1. A separate process with an empty temporary home downloads the Linux Node runtime and pnpm from their official endpoints. It prepares public npm packages from the v9 lockfile using their integrity hashes. The checkout and its scripts stay outside the package-download sandbox.
2. Before planning, Arondir replays a frozen offline install in a disposable copy of the clean Git snapshot. Planning and implementation can use the prepared binaries. For verification, Arondir installs again into a fresh copy of the candidate tree and runs the required checks there. The sandbox mounts the runtime and package store read-only and has no external network.
3. The private worker volume retains runtime and dependency caches under `data_dir/project-cache`, scoped to the target repository and platform. A changed lockfile prepares another store. Set the top-level `project_cache_limit_mib` to a positive integer to budget retained disk space across all repositories (default 10240 MiB). After each `run` or `monitor`, Arondir evicts the least recently used stores and runtimes until their combined allocated size fits. Shared hard-linked files count once. Active preparation and verification can temporarily exceed the budget, so leave room for a cold build. A single environment larger than the limit will be rebuilt on its next use. Operator-provided bundles are outside this budget. The `preparation_cache_pruned` log event reports bytes before and after cleanup and the number of entries evicted.

Missing inputs or unsupported dependencies create an actionable blocker in the private assignment and an email when alerts are enabled. Arondir retries through its existing queue after the retry delay. If a project needs a private registry, prepare a credential-free offline bundle outside Arondir. Place `bin/node`, `bin/pnpm`, the files those executables need, and the pnpm `store/` in the exact `data_dir/provided-runtimes/…` directory named in the blocker. The next attempt validates it by running the same frozen offline install. Keep registry credentials out of the bundle. Transient download failures can recover automatically.

When the project itself breaks setup, Arondir can repair it before planning or starting an experiment. For example, the agent can update inconsistent manifests or fix a failing install script using the private install diagnostic. Arondir repeats the frozen offline installation to verify the repair. Changes stay on the task branch. Missing packages in the offline store, failed integrity checks and sandbox failures still require an environment fix. Queued implementations can retry after 15 minutes. For a manual assignment, rerun `arondir run path/to/spec.md`.

Set the top-level `auto_prepare = false` to turn off both automatic check discovery and pnpm preparation. Use `[checks]` to select commands and [local toolchains](#local-toolchains) to supply any missing tools. Discovering a command does not install its dependencies.

Verification commands can produce long logs. Arondir drains stdout and stderr until the command exits or reaches its timeout, keeping the last 64 KiB of each stream in memory. When it drops earlier output, the `sandbox_finished` trace records the byte counts in `stdout_dropped_bytes` or `stderr_dropped_bytes`. The output limits for offline installation and OpenCode still stop those processes.

## Verification repairs

When an implementation, PR update or final Autoresearch candidate fails a check, OpenCode gets the current change, the latest failure and notes from previous rounds. It can inspect the repository, run local tools and fix code or configuration in the offline sandbox. For prepared pnpm projects, Arondir mounts dependencies from a separate disposable installation so the agent can use the project's own tools. Commands flagged as containing credentials are withheld from the repair prompt along with their output.

Arondir checks the revised diff for private content and runs all verification commands again from the start. A new failure goes back to the agent. Set the top-level `max_repair_rounds` to change the default of four rounds per verification pass. Zero disables repairs. The worker stops early if the agent makes no changes or returns to a previously failed version. For a suspected transient failure the agent may request one recheck without edits within the same budget.

**Recent steps** shows the repair rounds and rechecks. Successful recovery sends no failure alert. Unresolved failures block publication and can trigger an automatic assessment. Missing infrastructure, cancellation and authorization checks retain their own handling.

## Local toolchains

Verification runs with distro tools and workspace files in a private network namespace. Prepare any extra dependencies or executables separately, then place them under `data_dir/toolchains/NAME`. Set `toolchains = ["NAME"]` in the top-level configuration. Arondir mounts each directory read-only at `/toolchain/NAME` and prepends its `bin` directory to the sandbox PATH in configuration order.

For example, place a relocatable executable at `data_dir/toolchains/widget/bin/widget-check`, set `toolchains = ["widget"]`, and use `widget-check` as a verification command. Put offline data in the same bundle and refer to it by its `/toolchain/widget/` path. Prepare bundles without credentials or socket files. Tools that need to write a cache can use the disposable home or `/tmp`. Arondir hides the controller's checkout metadata, including `.git`, from OpenCode and verification.

## Diagnostics and email

The [dashboard](deploy/README.md#tasks-dashboard-and-mcp-server) opens on **Tasks → Overview**. A review that executes a job appears here. Active staged specs waiting for beta feedback also appear in the **In beta** section (projected via `public-state/staged-issues.json`) with links to each issue and its merged PRs. For assignments with a stable job key (`mcp:*`, `research:*`, or `job:*`, including automatic PR reviews and Git specs), Overview groups consecutive attempts into one entry, shows `Failed N times` for consecutive failures along with a one-line error summary, and keeps earlier logs available at `/runs/<run_id>` until log retention expires. **Results** opens the experiment recorded for that run. Use **View run** for the worker log.

**Tasks → Monitoring** at `/monitoring` shows PR follow-ups, idle queue polls, failed queue scans, dispatch summaries and review scans. Consecutive identical failed checks collapse into one entry with `Failed N times`. Each tab keeps its own 30 most recent history entries. **View checks** opens the **Attention** filter when the latest completed check of a given kind failed in that window (for example, a **Queue scan failed** banner on Overview). A later successful check clears the alert and breaks the failure streak. The earlier failure remains in history.

Start the local dashboard with the worker directories in place.

```sh
python -m arondir.web --web-dir /path/to/data_dir
```

Otwórz [panel lokalny](http://127.0.0.1:8765/). Pełny panel wymaga katalogów `logs`, `public-state`, `autoresearch-state`, `meta`, `inbox` i `mcp-auth`. Umożliwia przekazywanie zadań i decyzji do workera. W kontenerze udostępnij wyłącznie [sześć podkatalogów](deploy/README.md#tasks-dashboard-and-mcp-server).

Do podglądu samych logów wystarczy `python -m arondir.web --logs /path/to/data_dir/logs`. Dawna komenda `python -m arondir.dashboard` uruchamia tę samą aplikację.

Dodaj `--state /path/to/data_dir/autoresearch-state`, żeby czytać wyniki eksperymentów. Zestaw `--logs` i `--inbox` pozwala przeglądać kolejkę Autoresearch i anulować oczekujące zadania. Zlecanie nowych zadań wymaga też `--meta` z włączonym Autoresearch i listą dozwolonych repozytoriów. Jeśli używasz `--public-state` i `--inbox` do obsługi Reviews lub MCP, dodaj `--state` lub `--meta`, żeby udostępnić Autoresearch.

Automatic updates and **Refresh** fetch the current view in the background. You can keep reading an open section or composing a message while the data changes. **Tasks** and **Monitoring** refresh every 15 seconds. **Autoresearch** checks every 5 seconds during a job and every 15 seconds on an idle job list. Job details include diagnostics, the playbook from `.auto/prompt.md` and experiment results. Use **Retry job** to run an eligible finished job again.

Automatic checks pause in hidden tabs. A failed refresh leaves the last available data on screen with a warning. After temporary failures, the panel gradually increases the interval up to one minute and honors longer delays requested by the server. A successful update restores the usual interval. If your session expires, copy any unsaved text before choosing **Sign in again**.

Open **Live log** in **Tasks** or **Monitoring** to follow a running Pi or OpenCode session. **Session log** shows the latest 40 entries in reading order, with the newest at the bottom. Live sessions update every two seconds. Scroll to the bottom to follow new entries or scroll up to read earlier ones. Assistant replies appear inline. Select a one-line summary to expand it and pause updates. You can open several entries together and select a summary again to collapse it. Use **Older entries** to browse history and **Resume live** to catch up. Each **Autoresearch** job also links its two latest entries to their details in the session log.

New runs keep up to 4,000 entries with up to 4,000 characters per body in `data_dir/logs/session-<run_id>.sqlite3`. These files expire with their run traces and use the existing logs mount. The dashboard masks recognized credentials and omits oversized payloads. Messages and command output can still contain private repository data. Protect dashboard access with Nori authentication or `ARONDIR_ADMIN_PASSWORD`. The CLI, MCP job logs and Autoresearch JSON API exclude session transcripts.

Open a run to see its outcome and any next step. For failed runs, the authenticated run detail page displays the secret-redacted error message, exception type, source location and a collapsible **Traceback** when multiple frames were recorded. When a task has multiple attempts or a Monitoring check repeats the same failure, a collapsible **Previous attempts** (or **Other attempts** with a **Latest** link on older runs) lists them inline. **Recent steps** shows up to eight stages in order, including individual verification checks and retries. The timeline uses the latest worker events, so the first visible step can be partway through a long run. **Run details** shows available timing, notification status (including `Already sent` when a duplicate alert was suppressed) and the run ID. For a failed verification check, **Check output** shows a redacted excerpt from that attempt. Older Autoresearch runs can recover this from their matching experiment snapshot. If no output was saved, use the check number to find and rerun the command locally.

When a task or queue scan ends in failure, the worker automatically queues a local assessment and actionable guidance. For target repository failures, the panel shows **Suggested prompt** with **Copy prompt**. For operational, worker, scan, GitHub, auth, model or configuration failures without a repository, it shows **How to fix** with **Copy steps**. Identical repeated failure fingerprints reuse the cached ready diagnosis via a compact `diagnosis_index.json` index (storing only fingerprint-to-run-ID mappings) without another model call. The dashboard updates while the model works. **Ask agent** remains available for earlier failures and **Try again** retries an unsuccessful assessment. Review the suggestion before copying it. The diagnosis has no tools and cannot edit files. It requires a running `arondir serve` worker with `[mcp]` enabled and both `jobs:read` and `jobs:submit`; repository failures also require an allowed repository. Mount the inbox and public state in the dashboard to see the response. The private answer expires with the trace.

Expand **Latest events** for a plain-text log, newest first. Each line shows the UTC time, event name and allowlisted diagnostic `key=value` fields. The stage, repository and job appear when they change. During a live session, **Pause updates & view log** pauses updates while the worker keeps running. Diagnostic links from email open the log directly.

Worker runs write private JSON Lines traces under `data_dir/logs/`. The worker discards successful idle automatic review polls to keep the activity feed useful. The run ID correlates assignment transitions, harness activity, verification, publication and errors. Use the CLI to inspect the latest runs or print a particular trace.

```sh
arondir logs
arondir logs RUN_ID
```

Logs expire after `retention_days` (default 30) on a subsequent invocation. They can contain repository names, operational details and bounded diagnostics. Keep the data directory private. Arondir redacts recognized credentials and excludes prompt and spec body fields from structured logging.

Set `enabled = true` in `[email]` and configure the sender and recipients in the [example configuration](config.example.toml).

- **Resend** (`backend = "resend"`) sends alerts through the HTTPS API. Use a sender on a verified domain and supply the API key in the worker's `RESEND_API_KEY` environment variable. Set `resend_api_key_env` to use a different variable. [Resend email API](https://resend.com/docs/api-reference/emails/send-email)
- **SMTP** (`backend = "smtp"`, also the default when omitted) supports STARTTLS and implicit TLS. Supply the relay host and, for authenticated SMTP, a username and the environment variable named by `password_env`.

Both transports send HTML and plain text. **Open autoresearch job** goes directly to the experiment results, even when no PR was opened. **Run** opens the timeline and **Diagnostic log** opens the worker events for that run. Alerts also link to the GitHub repository and any known pull request or source issue.

For dashboard links, set `ARONDIR_MCP_PUBLIC_URL` to the address recipients use, such as `https://arondir.example.org:8765`. The worker uses its own setting first. When only the web process has the address, it shares its configured `--public-url` or `ARONDIR_MCP_PUBLIC_URL` through the inbox at startup. This works with MCP disabled. Use an HTTP or HTTPS origin without a path, credentials, query or fragment. Without an address, emails still include GitHub links, run IDs and diagnostic filenames.

A blocker email includes the decision needed. Technical failure emails identify the stage, exception type, assignment and run ID. The detailed diagnostic stays in the private trace. Identical delivered faults are suppressed until the assignment recovers or the reason changes. Verification alert comparisons ignore elapsed-time summaries, pytest phase timings, and generated Arondir and pytest temporary directory names.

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

To require the live sandbox, OpenCode, and packaged `pi-autoresearch` integration tests, run:

```sh
ARONDIR_REQUIRE_SANDBOX_TESTS=1 ARONDIR_REQUIRE_OPENCODE_TESTS=1 ARONDIR_REQUIRE_PI_TESTS=1 uv run pytest -q
```

On a host where `pi` and `pi-autoresearch` live outside `/opt/pi`, pass `ARONDIR_PI_BIN=/path/to/pi` and `ARONDIR_EXTENSION_PATH=/path/to/pi-autoresearch`. Those tests run the installed OpenCode and `pi` binaries against temporary loopback servers that produce tool calls. The delivery test uses a temporary Git remote and a simulated GitHub response lost immediately after PR creation. A production trial still needs the operator's model and a disposable GitHub target.

For a recovery bug, start with the action's boundary:

| What happened | Where to look | Regression test |
|---|---|---|
| A claim was lost or a manual assignment stopped resuming | [Coordination store](arondir/coordination.py) | [Concurrent writers and interrupted assignments](tests/test_coordination.py) |
| The wrong GitHub account was selected or an installation token stopped working | [Identity and recovery rules](plan/github-auth.md), [credentials](arondir/github_auth.py), [task dispatch](arondir/workflow.py) | [Mixed identities and token refresh](tests/test_github_auth.py), [polling after an account switch](tests/test_review_polling.py) |
| GitHub accepted a write before the controller recorded the result | [Workflow](arondir/workflow.py), [PR review](arondir/review.py), [PR maintenance](arondir/maintenance.py), and [GitHub adapter](arondir/github.py) | [Delivery and restart](tests/test_delivery.py), [review lifecycle](tests/test_workflow.py) |
| An automatic review did not start or repeated unexpectedly | [Review watcher](arondir/review_watch.py), [shared policy](arondir/review_config.py) and [approval panel](arondir/dashboard_reviews.py) | [Triggers and recovery](tests/test_review_watch.py), [webhook](tests/test_review_intake.py), [policy](tests/test_review_config.py), [project guidance](tests/test_review_rules.py) |
| The review ledger shows stale activity or an unexpected decision | [Ledger state and timing](plan/review-ledger.md), [worker status](arondir/cli.py) and [review dashboard](arondir/dashboard_reviews.py) | [Rotation and cache](tests/test_review_polling.py), [dashboard and run links](tests/test_dashboard_reviews.py) |
| Project preparation stopped before planning or during verification | [Manifest discovery](arondir/discovery.py), [download worker](arondir/prepare_worker.py), [runtime and store cache](arondir/provision.py) | [Recipe discovery](tests/test_discovery.py), [offline store preparation](tests/test_provision.py), [repair and resume](tests/test_delivery.py) |
| A model or verification command failed inside the checkout | [Sandbox and model bridge](arondir/harness.py) and [Pi harness](arondir/pi_harness.py) | [Sandbox integration](tests/test_harness.py), [Pi harness and disposable git](tests/test_pi_harness.py) |
| W zadaniu brakuje globalnych reguł | [Ścieżka `rules_file`](arondir/config.py) i [zapis `assignment.md` na hoście w `Harness.ask()`](arondir/harness.py) | [Zawartość zadania](tests/test_agent_rules.py) i [wiadomość odebrana przez model](tests/test_harness.py) |
| An autoresearch job, inbox claim, or dashboard route misbehaved | [Autoresearch store](arondir/autoresearch_store.py) and [Dashboard](arondir/dashboard.py) | [Store tests](tests/test_autoresearch_store.py), [Autoresearch workflow](tests/test_autoresearch_workflow.py), [Dashboard UI and API](tests/test_dashboard.py) |
| A fault notification was missed or repeated | [Alert ledger](arondir/telemetry.py) and [CLI supervision](arondir/cli.py) | [Resend delivery and retry](tests/test_cli.py), [SMTP delivery and retry](tests/test_telemetry.py) |
| A conversation or draft submission stalled | [Chat forms](arondir/dashboard_chat.py), [Conversation store](arondir/conversations.py), [Draft agent](arondir/draft_agent.py) | [Dashboard and model integration](tests/test_dashboard_chat.py), [Draft lifecycle](tests/test_conversations.py) |
| An MCP tool call, OAuth consent, or token revocation behaved unexpectedly | [Web ASGI server](arondir/web.py), [OAuth provider](arondir/mcp_auth.py), [FastMCP server](arondir/mcp_server.py), and [Inbox bridge](arondir/inbox.py) | [Web/OAuth E2E](tests/test_web.py), [OAuth/revocation](tests/test_mcp_auth.py), [MCP tools](tests/test_mcp_server.py), [Inbox protocol](tests/test_inbox.py) |
| An MCP job, `pr_maintenance`, steering, or `auto_merge` gate stalled or misfired | [MCP store](arondir/mcp_store.py), [PR maintenance](arondir/maintenance.py), [Coordination store](arondir/coordination.py), and [Workflow](arondir/workflow.py) (`Workflow.register_handler`) | [MCP coordination](tests/test_mcp_coordination.py), [MCP workflow & auto-merge](tests/test_mcp_workflow.py) |

When adding a GitHub write, save the intended action before making the request. Test a restart after GitHub accepts it but before the local state update. The second run should reconcile the accepted action exactly once.

The [core design](docs/superpowers/specs/2026-11-26-arondir-design.md) describes assignment ownership, restart recovery, public interactions and the sandbox boundary; the [pi-autoresearch design](docs/superpowers/specs/2026-12-11-pi-autoresearch-design.md) describes the disposable `.git` sandbox, volume-isolated `inbox/` / `autoresearch-state/` / `meta/` contract, dashboard routes, and PR privacy rules; and the [MCP server design](docs/superpowers/specs/2026-12-11-arondir-mcp-server-design.md) covers OAuth 2.1 scoping, the volume-subpath inbox/state boundary, `pr_maintenance`, steering, guarded `auto_merge`, and extensible job types.

## Container deployment

GitHub Actions builds and tests the worker image on pull requests. Successful default-branch builds publish the tested image to GHCR. The [Nori deployment guide](deploy/README.md) covers model connectivity, persistent state, host sandbox requirements, and digest-pinned updates.

## Contributing and license

See [CONTRIBUTING.md](CONTRIBUTING.md) for pull request requirements. Arondir is licensed under the [MIT License](LICENSE).
