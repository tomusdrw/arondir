# Maintain assigned pull requests

1. Opt in with an exact list of repositories inside `allowed_repos`. Use the
   configured owner as assignee and the PR maintenance identity for GitHub.
2. Discover PRs during full monitor passes. Share the existing cursor and limit,
   prefer explicit assignments, and keep recovery state private across restarts.
3. Reuse verified maintenance and SHA-bound merging. Check live assignment,
   repository, branches and revision before writes. Keep MCP grants independent.
4. Exercise assignment removal, competing jobs, CI and review gates, branch
   updates, and restart after an accepted merge. Check the configuration reference.
