# GitHub identities per task

The [operator guide](../README.md#choose-an-identity-per-task) covers one GitHub.com installation and the existing user login. The [manual example](../examples/manual-review.md) authorizes public review of a PR opened by the owner when a different account publishes as the app.

## Where to make changes

- [Configuration](../arondir/config.py) validates task names and resolves the PEM path relative to the host file. Keep the [editor schema](../arondir/config_schema.py) in sync. The editor uses the host's specs identity to fetch the configuration before task overrides are available.
- [Workflow.github_task](../arondir/workflow.py) binds API calls and target Git operations for eligibility, execution and monitoring. `owner` receives assignments and direct requests. `actor` authors writes and identifies accepted writes during recovery. Monitoring an implementation PR keeps the implementation identity. A standalone handoff uses `pr_maintenance`.
- [Credentials](../arondir/github_auth.py) stay on the controller. The editor and worker share a renewable token per installation. Invalidate only the rejected token. Never retry a write in the credential layer.
- [Review permissions](../arondir/review.py) distinguish private MCP analysis from consent to publish. The app can review an owner-authored PR publicly only for a manual or authorized MCP assignment with `publish_review` set to true. The publishing account cannot publicly review its own PR.

## Testing recovery

Save the publishing actor before the first write. Keep the record key stable across account changes and interpret older records without an actor as user operations. When a response is lost, check the remote author and the saved intent before repeating the operation. See [review and proposal recovery](../docs/automatic-reviews.md#recovering-a-github-write).

Run `uv run pytest -q tests/test_github_auth.py tests/test_review_config.py tests/test_review_polling.py tests/test_config_editor.py`. These tests use a temporary signing key, simulated GitHub responses and local Git repositories. No installation secrets are needed.

## Source issue reads

The worker image ships Debian's GitHub CLI 2.46.0. It rejects `--slurp` before making an HTTP request. Use `gh api --paginate` and decode the JSON stream in the [GitHub adapter](../arondir/github.py). This handles merged arrays, separate page arrays and the object pages returned by check runs and commit statuses.

Keep the comments read even when the issue reports zero comments. Only a successful read can establish an empty thread. [Pagination tests](../tests/test_mcp_github.py) cover both CLI formats. [MCP workflow tests](../tests/test_mcp_workflow.py) cover redacted diagnostics and retry eligibility after a failed read.
