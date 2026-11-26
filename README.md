<img src="assets/icon.svg" width="64" height="64" alt="">

# Arondir

A self-hosted developer for GitHub repositories. Give Arondir a Markdown specification and it can plan the change, implement it with OpenCode against a local model, run the project's checks, and open a pull request. It also takes explicit review assignments and follows up on CI and review feedback. A person or a separate tool supplies the requirements.

## Install

Use Linux with Python 3.11+, Git, the GitHub CLI (`gh`), bubblewrap (`bwrap`) with working unprivileged namespaces, a self-contained OpenCode executable on PATH, and a local OpenAI-compatible chat completions endpoint listening on loopback. Arondir was exercised with OpenCode v2.2.5. Install the build tools needed by the repositories you plan to work on. The GitHub account belongs to the controller. Give it read/write access to the private coordination repository and the target permissions needed to push branches, open PRs, submit reviews, read checks and rerun eligible Actions jobs.

From the source checkout:

```sh
uv tool install .
mkdir -p ~/.config/arondir
cp config.example.toml ~/.config/arondir/config.toml
gh auth login --hostname github.com
gh auth setup-git
```

Edit the [example configuration](config.example.toml) for your login, repository allowlist, private specs remote, model endpoint and verification commands. The default config path is `~/.config/arondir/config.toml`. Override it with `ARONDIR_CONFIG` or `arondir --config FILE …`. Use a dedicated private data directory and one active controller per worker identity. Stop earlier schedules that implement or maintain assignments for that identity before enabling Arondir. An external spec writer can keep running.

## Feed an assignment

For a manual trial, copy [the example implementation](examples/implementation.md), set its target to a **disposable repository you control**, replace its requirements, and run:

```sh
arondir run ./my-spec.md
arondir monitor
```

These commands can publish to GitHub. The target must match an entry in `allowed_repos`, and `checks` supplies the verification commands (a repository-specific entry or a `"*"` default). Manual files use local state. Reuse the same file to resume an interrupted job. Set `specs_url = ""` to use only manual assignments.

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

A [queued review](examples/queued-review.md) identifies a PR, the intended head and the requested focus. The worker checks the live request and evidence before submitting a verdict. A manual review file can explicitly authorize publication with `publish_review: true`.

## Local toolchains

Verification runs with distro tools and workspace files in a private network namespace. Prepare any extra dependencies or executables separately, then place them under `data_dir/toolchains/NAME`. Set `toolchains = ["NAME"]` in the top-level configuration. Arondir mounts each directory read-only at `/toolchain/NAME` and prepends its `bin` directory to the sandbox PATH in configuration order.

For example, place a relocatable executable at `data_dir/toolchains/widget/bin/widget-check`, set `toolchains = ["widget"]`, and use `widget-check` as a verification command. Put offline data in the same bundle and refer to it by its `/toolchain/widget/` path. Prepare bundles without credentials or socket files. Tools that need to write a cache can use the disposable home or `/tmp`. Arondir hides the controller's checkout metadata, including `.git`, from OpenCode and verification.

## Diagnostics and email

Every invocation that acquires the worker lock writes a private JSON Lines trace under `data_dir/logs/`. The run ID printed to stderr correlates assignment transitions, harness activity, verification, publication and errors. Use the CLI to inspect the latest runs or print a particular trace:

```sh
arondir logs
arondir logs RUN_ID
```

Logs expire after `retention_days` (default 30) on a subsequent invocation. They can contain repository names, operational details and bounded diagnostics. Keep the data directory private. Arondir redacts recognized credentials and excludes prompt and spec body fields from structured logging.

Enable the `[email]` table for fault notifications. Supply the password through the named environment variable. SMTP supports STARTTLS and implicit TLS. A blocker email includes the decision needed. Technical failure emails identify the stage, exception type, assignment and run ID. The detailed diagnostic stays in the private trace. Identical delivered faults are suppressed until the assignment recovers or the reason changes. Delivery failures appear in the trace and leave the alert eligible on the next observation. SMTP delivery is best effort across crashes.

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

The [design](docs/superpowers/specs/2026-11-26-arondir-design.md) describes assignment ownership, restart recovery, public interactions and the sandbox boundary.
