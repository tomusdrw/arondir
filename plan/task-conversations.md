# Task conversations

Use the same conversation service in the dashboard and MCP. A message, a
specification file or both start a thread. The agent can ask for more
information and propose several related tasks of different types. An explicit
confirmation queues the current proposal. Follow-up requests in that thread
can produce more tasks. Explicitly typed drafts retain their single-task editor.

- [x] Support implementation, autoresearch, PR review and PR maintenance.
- [x] Keep session history private and bound outstanding model turns.
- [x] Use the active worker model and policy. Keep the model free of tools.
- [x] Validate the full set of tasks, settings and dependencies before approval.
- [x] Publish each approved group atomically and reuse its job IDs across retries.
- [x] Resolve reviews against a new PR and handle failures and cancellations.
- [x] Start with a message or file in Chat and MCP. Keep the thread open after approval.
- [x] Recover missing PR links from the latest request and explain remaining failures
      in the transcript. Retry an existing failed message without duplicating it or submitting tasks.
- [x] Give the planner and single-task editor three chances to recover after invalid replies
      or timeouts. Cap each request at two minutes, respect the configured total timeout,
      carry validation feedback across attempts and honor cancellation.
- [x] Request high reasoning effort on every task chat attempt without changing the configuration assistant.

Chromium checked six conversation states at five widths from 320 to 1280
pixels. At 390 and 1280 pixels a file upload led to a question, approval of an
implementation and dependent review, then a separate research request in the
same thread. Tests use disposable state and simulated model responses.
See the [maintenance notes](../docs/task-conversations.md) for private storage,
concurrency, submission recovery and the focused test command.

Both the Python 3.15 checkout and the Python 3.11 installed wheel passed
543 tests and 7 subtests with sandbox, OpenCode and Pi tests required.
