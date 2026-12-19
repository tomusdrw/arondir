# Task conversations

Use one draft and submission service for the dashboard and MCP. A Markdown
upload can stand on its own or seed a conversation. Each turn can update an
editable draft. Only an explicit submission sends that draft to the existing
job inbox. Keep conversations scoped to their creator and out of job projections.

- [x] Map implementation, autoresearch, PR review and PR maintenance to the worker.
- [x] Persist drafts, validate targets and options, and handle model turns on the worker.
- [x] Expose the same operations in Chat and through scoped MCP tools.
- [x] Verify file intake, multi-turn drafting, restart and submission safety, policy checks,
      the full test suite, packaged assets, and desktop and mobile layouts.

Verification covered Python 3.15 in the checkout and Python 3.11 from the
installed wheel, including the sandbox, OpenCode and Pi harnesses. The chat
integration test uses a loopback model fixture. Chromium exercised all four
task types against a temporary inbox at 390 and 1280 pixels.

The follow-up review added per-session storage and queue limits, legacy draft
recovery, safe model HTTP diagnostics and conflict recovery for stale forms.
Chat and Config share a bounded loopback client. Task turns pick up the
model and permissions activated between worker passes. After integrating
Config, both Python environments passed 519 tests and 7 subtests. See the
[maintenance notes](../docs/task-conversations.md) for storage, concurrency,
submission recovery and the focused test command.
