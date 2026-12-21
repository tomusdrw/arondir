# GitHub identities per task

The [operator guide](../README.md#choose-an-identity-per-task) covers one GitHub.com installation and the existing user login. The [manual example](../examples/manual-review.md) authorizes public review of a PR opened by the owner when a different account publishes as the app.

## Where to make changes

- [Configuration](../arondir/config.py) validates task names and resolves the PEM path relative to the host file. Keep the [editor schema](../arondir/config_schema.py) in sync. The editor uses the host's specs identity to fetch the configuration before task overrides are available.
- [Workflow.github_task](../arondir/workflow.py) binds API calls and target Git operations for eligibility, execution and monitoring. `owner` receives assignments and direct requests. `actor` authors writes and identifies accepted writes during recovery. Monitoring an implementation PR keeps the implementation identity. A standalone handoff uses `pr_maintenance`.
- [Credentials](../arondir/github_auth.py) stay on the controller. The editor and worker share a renewable token per installation. Invalidate only the rejected token. Never retry a write in the credential layer.
- [Review permissions](../arondir/review.py) distinguish private MCP analysis from consent to publish. The app can review an owner-authored PR with `publish_review` on a manual or authorized MCP assignment, or a local [repository-wide grant](../docs/automatic-reviews.md#repository-wide-reviews-and-checks) with `auto_review_owner` enabled.
- Repository auto-review includes open, ready human PRs and comment-only feedback on the app's own PRs by default. Local settings control owner, app, other bot and draft coverage. Draft reviews are also comments. Revalidate authorship, draft state and saved verdicts before posting or retrying. Retain per-repository GraphQL cursors and uninspected PRs across scan windows.
- Other bots excluded from automatic discovery consent can still receive independently authorized requested reviews. Reserve space for each discovery page within 2,000 queued PRs per repository. Preserve pending hints after transient errors and reject GraphQL errors outside the requested aliases.
- Include app authorship in the automatic review fingerprint. Preserve matching pre-upgrade evidence for unchanged reviews and CI waits. An authorship change still starts a fresh round.
- Retry receipt lookups for ignored or author-excluded reviews every five minutes across restarts while the grants are unchanged. Removing the repository or disabling check publication triggers an immediate lookup, even for an ignored PR. Settle the existing check without resubmitting the review.
- The app acknowledges accepted commands with 👀 for a review and 👍 for an explicit stop. Limit retries to live, authorized commands. Grant Issues write for reactions and Checks write for optional progress checks. With `publish_checks`, approved commands and direct requests can publish a check without repository auto-review.
- Bind a check to the current review trigger before cancellation or retry. A trusted direct request can take over a CI wait on the same commit even if the worker discovers the repository opt-out in that scan. Recover an accepted submission and its URL before cancelling a superseded check. Inspect the new command or head on the following pass.

## Testing recovery

Save the publishing actor before the first write. Keep the record key stable across account changes and interpret older records without an actor as user operations. When a response is lost, check the remote author and the saved intent before repeating the operation. See [review and proposal recovery](../docs/automatic-reviews.md#recovering-a-github-write).

Run `uv run pytest -q tests/test_review*.py tests/test_github_auth.py` for repository opt-in, command and dashboard stops, check ownership, interrupted submissions and recovery across multiple commits.

Run `uv run pytest -q tests/test_github_auth.py tests/test_review_config.py tests/test_review_polling.py tests/test_config_editor.py`. These tests use a temporary signing key, simulated GitHub responses and local Git repositories. No installation secrets are needed.

## Source issue reads

Debian's GitHub CLI 2.46.0 rejects `--slurp` before making an HTTP request. The [GitHub adapter](../arondir/github.py) uses `gh api --include` to read one REST page and its [next link](https://docs.github.com/en/rest/using-the-rest-api/using-pagination-in-the-rest-api) at a time. Only pagination parameters carry over. The original endpoint, filters and page size stay fixed.

Consumers require complete lists to reconcile writes and evaluate merge conditions. Each collection shares one timeout and allows up to 20 pages of 100 items. If the last allowed page has a continuation, the read fails. GitHub orders [issue comments](https://docs.github.com/en/rest/issues/comments#list-issue-comments) and [review comments](https://docs.github.com/en/rest/pulls/comments#list-review-comments-on-a-pull-request) by ascending ID. The adapter checks that order and requests oldest-first creation order for assignment and pull searches. Check results use the server's order.

Keep the comments read even when the issue reports zero comments. Only a successful read can establish an empty thread. [Pagination tests](../tests/test_mcp_github.py) cover continuation, ordering and limits. [MCP workflow tests](../tests/test_mcp_workflow.py) cover redacted diagnostics and retry eligibility after a failed read.
