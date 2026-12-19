# GitHub identities per task

- Keep `owner` as the queue claimant, issue assignee and recipient of direct review requests. Keep existing user authentication as the default.
- Select the GitHub identity from local TOML for each work type, including eligibility checks, monitoring, recovery, Git operations and automatic review discovery. Route queue access and policy proposals separately.
- Mint renewable installation tokens on the controller. Never fall back to another identity or put credentials in the job, checkout, logs or sandbox.
- Verify mixed jobs, automatic review recovery, credential isolation and compatibility with user-only configurations. Document the settings and run the complete suite.

## Status

The worker supports one GitHub.com installation and the existing user login. The [configuration example](../config.example.toml) selects the app for reviews. The app can publicly review PRs opened by the owner only for manual or authorized MCP assignments with `publish_review` set to true. The publishing account cannot review its own PR publicly. Automated reviews and queued tasks retain both exclusions.

Tests use a temporary signing key, simulated GitHub responses and a local Git repository. They exercise restarts after GitHub has accepted a PR, a review or a configuration proposal. A live installation still needs an operator-provided key and access to the selected repositories.
