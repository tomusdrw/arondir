# Maintaining automatic PR reviews

See [setup and troubleshooting](../README.md#automatic-pr-reviews) for operator settings. The paths below are relative to the worker's `data_dir`.

## From a request to a review

1. [The service loop](../arondir/cli.py) runs discovery and inbox passes under `worker.lock`. [The webhook](../arondir/review_hook.py) verifies the signature and queues a repository and PR number in `inbox/review-events/`. These hints can only prompt a live GitHub read. Periodic discovery and wakeups have separate cursors so a busy PR cannot monopolize the scan limit.
2. [The dashboard](../arondir/dashboard_reviews.py) reads `public-state/reviews.json` and queues operator decisions in `inbox/reviews/`. The filename hashes the action and target so repeated submissions preserve the original queue position. [The watcher](../arondir/review_watch.py) matches decisions to opaque request IDs, saves private state in `review-watch.json` before acknowledging them and queues a refresh for a new grant. Dashboard trust is bound to the repository ID. The local allowlist applies to every grant.
3. `ReviewWatch.inspect` checks the live PR and samples the timeline and discussion. `row["change"]` controls when to refresh those inputs. `_schedule` compares the latest head, target branch, request generation and discussion with `local["review_event"]`, the last attempt. `row["handled"]` advances only after a confirmed submission. Keep these records separate so a failed attempt remains retryable.
4. `ReviewJob` adapts the watcher state to [the shared review workflow](../arondir/review.py). [Project guidance](../arondir/review_rules.py) comes from the verified base commit. A second session verifies proposed blockers. Recheck the live diff and consent before spending that second session and again before publication. Automatic reviews continue watching after every verdict.

## Local checks and author-facing text

All review sources use the same path. After consent and the evidence check, discovery reads the PR head with proposed agent instructions hidden. The worker runs selected checks in a separate offline copy of the complete head without Git metadata. Reviewers have read-only access to the code, prepared binaries and project dependencies. A second session can confirm blocking findings without repeating the checks. No review invokes a repair.

Pass only the outcome to the reviewer. A failed check prevents approval and does not establish a regression on its own. Preserve GitHub's required checks as a separate approval condition.

[Review wording](../arondir/review_text.py) applies to review bodies, inline findings, replies and clarification questions. For a draft that contains process notes or exceeds its length limit, a tool-free editor receives only the affected text fields. Validate the revised text again. Keep the verdict, locations, recipients and receipt marker under controller control. When recovering a saved submission, look for a receipt before revisiting old wording.

## Review identity

The `pr_review` setting in the [local GitHub configuration](../README.md#choose-an-identity-per-task) selects the credentials for discovery, policy reads, checkouts, reviews and follow-up. Direct requests and withdrawals always target the `owner` user. A bot review can leave that request open. The same request, head and discussion must remain idle after a confirmed submission. Check the publishing actor when reconciling a pending review or filtering earlier comments. A change of publishing identity must never cause a pending write to be sent again under the new login.

A GitHub App can review an owner-authored PR in an explicitly opted-in `auto_review_repos` repository or through a manual or MCP assignment with explicit publication consent. Only repository auto-review with `auto_review_self` enabled lets the app comment on PRs it opened. A command or a `trusted_repos` grant alone cannot grant this exception.

## Repository-wide reviews and checks

Only the local `auto_review_repos` list supplies discovery targets and consent. Check it against `allowed_repos` before making requests. The [local filters](../README.md#review-every-pr-in-selected-repositories) include PRs by `owner` and the app by default and skip other bots and drafts. Compare the PR author with the authenticated app login before applying `auto_review_bots` to other accounts with type `Bot` or a login ending in `[bot]`. A change to the list or filters invalidates discovery and idle caches. Preserve operator stops and previously handled rounds when a filter temporarily excludes an author.

For other bots excluded from unsolicited reviews, a direct request or authorized command uses the usual request-only consent path. Require a dashboard grant or trusted repository and keep draft access and check creation disabled on that path. The app and owner exceptions still require their local opt-ins. Disabling either exception restores the usual self-review guard.

The app queries up to 20 repositories per GraphQL request, newest PRs first. One timeout covers all batches and pages. After 20 pages of 100 open PRs per repository, resume each unfinished [GitHub connection cursor](https://docs.github.com/en/graphql/guides/using-pagination-in-the-graphql-api) on the next search. Use the opaque cursor even for PRs created in the same second. After a timeout, give untouched batches priority. A repository-specific error leaves other results usable. An error outside the queried aliases invalidates the batch.

Keep up to 2,000 uninspected PRs per repository. Reserve space for each page before requesting it and resume when there is room. Overflow from older state triggers a warning and restarts the affected cursor. Merge candidates with direct requests, command search and webhook hints by repository and PR number. Consume a queued candidate after inspection or a handled 404 or 410. Retain the candidate across transient failures and worker restarts.

Validate the live PR even for a signed hint. Bind review and check attempts to the commit, draft state and whether the app authored the PR. Verify these again before posting or retrying. For the app's own PRs and opted-in drafts, force `COMMENT` with inline findings and a neutral check when enabled. Also verify the event and outcome of a saved submission before retrying it. Bot messages never trigger another round. Switching between draft and ready starts a new round on the same SHA. The app's own PRs remain comment-only when ready. Include `own_pr` in the review fingerprint so a change in authorship starts a distinct round even without a saved round counter.

Older workers computed automatic review fingerprints without `own_pr`. Reuse an exact match for a handled review only when the app's authorship and the command are unchanged. A fingerprint saved while waiting for CI is valid only for the current snapshot. The scheduler clears the wait when the snapshot changes.

Keep the trigger in the review snapshot. Removing an opt-in must end unsolicited follow-up even if that repository still trusts direct requests. Reconcile any pending receipt before discarding a superseded review. A stop command or dashboard ignore takes precedence over the repository grant.

With `publish_checks`, [the check writer](../arondir/review_checks.py) starts an `in_progress` check before the model runs for approved commands, direct requests and repository auto-reviews. It saves the trigger and external ID first. Only unsolicited rounds require continued repository opt-in. After opt-out, requested checks and retries still require independent trust or single-PR approval. Recheck direct requests and their removal events before retrying. Older checks without a recorded trigger require their original repository opt-in.

When a direct request takes over a CI wait on the same commit, update the trigger before deciding whether to cancel or retry the check. This preserves the external ID even when the worker first sees the request and repository opt-out in the same scan. A request received after cancellation starts a new check. A new command can also supersede an earlier check on the same commit.

On restart match the app, head, name and external ID before using the GitHub run ID. Only that exact running check can be excluded from its own approval gate. Another provider with the same check name still counts. Save the conclusion alongside the confirmed review and retry failed updates independently of later commits. Retain the review URL as the check's details link. Keep private prompts and raw errors out of GitHub output.

After an uncertain creation, look up the external ID before retrying. If the run is missing, verify the live head, commands and consent again. A due creation retry wakes an idle PR even while the next CI poll is deferred. A published review can create its completed check directly. Removing the repository grant or turning off `publish_checks` prevents new runs. The same installation can still settle its previous runs within the local allowlist. Keep closed PRs until pending cancellations drain. Each PR retains eight outstanding updates, with a 60-second retry delay and at most two overdue updates per inspection. Overflow keeps a count and the last discarded check ID and head in private state. The Reviews panel shows the count.

## Review commands

With the app identity, search for both direct requests to the owner and top-level comments containing the authenticated app slug. Either search can supply candidates if the other fails. Only a complete scan of both sources updates the search cache. Webhooks and search results carry no command authority.

[Command parsing](../arondir/review_commands.py) accepts only a standalone command. Read the PR conversation from GitHub in ascending ID order, then check candidates newest first. Require a human with a matching GitHub account ID and current write permission. Keep the same operator consent and self-review checks as direct requests. Recognized commands are excluded from ordinary discussion triggers so a rejected command cannot start another round as a message.

Revalidate the selected comment and operator consent before reacting to it. Use `eyes` at review start and `+1` for an explicit stop under the existing grant. An implicit stop after deletion or permission loss has no author and receives no reaction. Keep one reaction record per PR, keyed by comment ID, reaction and acting account. After a transient error retry `eyes` after 60 and 120 seconds while the command remains eligible. GitHub deduplicates a reaction whose response was lost. Never retry a stop after it withdraws consent. Reaction failures emit `review_reaction_failed` and do not block checks or submissions.

The private row stores the selected command. Its comment ID is a lower bound for later scans. A deleted or revoked command suspends the watch at that ID, and a stop requires a newer command to resume. The operator's ignore flag is independent and takes precedence. The review snapshot includes the command so a new ID skips the push delay and CI backoff without bypassing required checks. Compare it with the latest authorized command again before publication, including saved writes. When a command changes during a retry, look for the original marker on GitHub first. Record an accepted review against its original round. Otherwise discard the obsolete submission and save the new command together so a restart can resume the watch.

## Polling and freshness

The private state caches allowed search results for two minutes across restarts. A change to the owner, reviewing account, app installation or allowlist invalidates the cache. For idle rows, `GitHub.review_activity` checks up to 50 GitHub node IDs per query. Only an unchanged, complete result can skip a PR read. Missing data, webhook hints, changed consent, active submissions and due timers take the regular inspection path. A full refresh after five minutes catches discussion edits with unchanged timestamps. See the [polling tests](../tests/test_review_polling.py) for call counts and fallback behavior.

## Recovering a GitHub write

Save the exact review payload, marker, head and base in `local["pending"]` before submitting. If the response is lost, look for the worker's review with that marker and head before retrying. The marker must survive a restart and distinguish a later return to the same commit. A confirmed rejection can discard the payload. An uncertain result must retain it for reconciliation.

Before cancelling a check after a stop, opt-out or change to the PR, look for a pending review receipt on the original open PR. Require matching repository and PR IDs, reviewing account, commit and marker. Record an accepted verdict and review URL against the original round before settling the check. Defer a superseding command or new head to the next inspection and skip the idle cache so the change stays visible. Recovery cannot submit another review or grant permission to create a check.

If the operator ignores a PR or excludes its author, keep the pending intent. While the repository and check publication grants stay the same, wait five minutes between receipt lookups. Store the grants and retry time with the intent across restarts, including after a failed lookup. The idle cache expires by the retry time.

Removing a repository from `auto_review_repos`, disabling `publish_checks` or retiring a PR overrides that delay. Immediately check for the receipt while the original PR is still open and accessible. If GitHub cannot list reviews, preserve the active check and retry on the next inspection until the worker can finish or cancel it. A late receipt can still confirm a review after cancellation without creating another check.

[Shared configuration](../arondir/review_config.py) is read on each scan and checked again before submission. A failed read pauses automatic reviews. Policy proposals use a separate record in `config-proposals/` containing the original base, generated branch and publishing actor. Look up this record by the stable owner, destination and proposal content. Restore the original actor to resume an interrupted proposal. A closed PR allows a new proposal under another identity. Keep credentials, proposal records and review payloads out of the dashboard projection.

## Review rules, closing issues, and passes

[The rule engine](../arondir/review_rules.py) merges three layers before planning review passes:

1. **Built-in rules** packaged in `arondir/default_rules/`: `defects` (`blocking`), `closing-issues` (`blocking`, `requires_issues: true`), `consistency` (`advisory`), `duplication` (`advisory`), `repo-fit` (`advisory`), and `alternatives` (`advisory`).
2. **Global host rules** under `reviews.rules_dir` (default `"reviews"`, resolved relative to `config.toml`'s parent directory; empty disables it; kept host-local and excluded from shared `config_repo`). Regular `<rules_dir>/*.md` files (YAML frontmatter, excluding `README.md`) and `<rules_dir>/review.toml` (`[rules.<id>]`) can add or override rules and set `locked = true`. `global_rules_digest` folds a SHA-256 digest of these files into the review fingerprint so edits apply on the next normal PR trigger without mass-invalidating watches.
3. **Repository rules** read strictly from the verified `base` commit: `.arondir/review.toml` (`[review].instructions`, `[rules.<id>]`) and `.arondir/reviews/*.md`, alongside `AGENTS.md`, `CLAUDE.md`, `.github/copilot-instructions.md`, `.coderabbit.yaml`/`.coderabbit.yml`, and `.coderabbit/instructions/*.md`. Untrusted repository files cannot set `locked`, cannot override a `locked = true` built-in or global rule (`review_rule_locked_override_ignored`), and attach colliding trusted IDs as an untrusted `repo_addendum` instead of replacing the trusted body.

Enabled rules matching changed paths (and `requires_issues` when closing issues exist) are grouped by `pass` (`default` first, then sorted named passes). `reviews.max_passes` (`1`–`6`, default `4`) caps pass count by folding overflow into `default` (`review_passes_capped`). Each pass renders trusted (`32 KiB`) and untrusted (`24 KiB`) payloads separately, limits advisory-only passes to `COMMENT`, allows clarification questions only in `default`, and merges `findings`, `pr_findings`, summaries, and verdicts deterministically (`REQUEST_CHANGES` when any blocking finding remains).

[`GitHub.closing_issues`](../arondir/github.py) fetches up to 5 same-repository linked issues via GraphQL `closingIssuesReferences` (falling back to closing keywords in the PR title and body), bounded to `24 KiB` of JSON. Issue context is included in the review fingerprint and sent only to passes with `closing-issues` or `requires_issues: true` rules.

When automatic mode (non-comment-only) returns `REQUEST_CHANGES`, Pass 2 rechecks the live snapshot and consent, then runs a separate read-only session over all proposed blocking `findings` and `pr_findings` against the checkout and their cited rule criteria (`defects`, `closing-issues` with linked issues, or custom blocking rules). Unconfirmed blockers are removed or downgraded to `advisory`, while surviving advisory findings remain in the merged review.

## Testing locally

Run `uv run --frozen pytest -q tests/test_review*.py tests/test_dashboard_reviews.py tests/test_workflow.py`. The [watcher scenarios](../tests/test_review_watch.py) rebuild the worker on each poll and keep its files. Use `supervised=True` to exercise failure handling and retry timers. The signed webhook scenario covers the dashboard, consent and inline submission together. [Policy tests](../tests/test_review_config.py) simulate lost responses during branch creation, commit and PR creation.
