# Task conversations

Use [Chat](../README.md#draft-a-task-in-chat) or [the MCP conversation tools](../README.md#draft-through-mcp) to discuss a goal and approve related tasks. Both use the same worker policy and proposal lifecycle. The web service needs the inbox and public state mounts. Only the worker connects to the configured model.

For one task with a known target, use [Tasks → New task](../README.md#manage-the-queue). **Create draft** opens an editable draft in Chat. You can start it directly after checking the settings or send a message for help refining it. After submission, **View in Tasks** returns to Overview. Autoresearch can also open its dedicated experiment form, which submits directly to the research inbox.

## How a proposal works

The agent returns a conversational `reply` and a complete list of `tasks`. It can ask questions without proposing work. Each task carries a title, type, target, Markdown brief and validated settings. Ask for revisions in the conversation. Approval queues the displayed list once. Subsequent turns include summaries of earlier tasks and their current stages.

Task conversations use the [worker's reasoning effort](../README.md#choose-the-reasoning-effort) on every attempt, including corrections and single-task edits. The configuration assistant uses the same setting. It can retry an unreadable model reply once within the original time limit. Saving and applying a proposal still require operator action.

`depends_on` contains one-based indices of earlier tasks in this proposal. A dependent task waits for completion, review, merge or an open PR. For a review of a new PR, `pr_from` names an earlier implementation or PR-producing research task. The worker takes the URL from that job and checks the repository again. References never cross submissions. An existing PR can be referenced by URL in a later turn.

## Recovery

If exactly one task lacks a link to an existing PR, the worker can fill it in from one unambiguous GitHub pull request URL in the latest user message. This also works when the proposal includes other tasks. The worker checks each PR against links in the request and references in that task's title and brief. Conflicting targets require clarification. The full proposal must pass worker and session policy checks.

For malformed replies, proposals and single-task drafts, the model gets up to three corrections after its first attempt. Each correction includes the original request and the validation errors from every previous attempt. Only the final reply or explanation appears in the conversation. Each attempt has up to 120 seconds. A timeout counts as a failed attempt and can be retried. All four attempts share the configured timeout, capped at eight minutes. Stopping the turn, revoking the session, a policy denial, an HTTP error or a refused connection prevents further attempts. A repair never starts a task.

| What you see | What to do |
| --- | --- |
| The Chat tab is missing | Check the [dashboard mounts](../deploy/README.md#task-conversations). A logs-only dashboard cannot submit work. |
| Worker settings unavailable or submissions disabled | Start `arondir serve` with `[mcp]` enabled and both `jobs:read` and `jobs:submit` permitted. Check the target against `allowed_repos`. |
| Unsaved changes after choosing Create draft | Copy the target and draft before leaving the page. The worker policy changed while you were writing. Reopen **New task** after access is restored. |
| Waiting for Arondir | The worker processes one model turn at a time. Use **Stop waiting** to send a new message. The in-flight model request may finish later. Its answer cannot replace your edits. |
| Failed reply | Read Arondir's explanation and reply in the same conversation. **Retry reply** reuses the last message without duplicating it, including for failures from older workers. For HTTP 429, wait before retrying. For HTTP 404, check the loopback endpoint and model name. The worker appends `/chat/completions` to the configured base URL. |
| Stale revision | Copy the edits shown on the conflict page, open the current version and reconcile the changes. MCP clients should read `get_conversation` again before editing. |
| Timeout during submission | Reopen the conversation. Check the IDs of submitted tasks. If the proposal is still editable, check it and submit with the current revision. |

## Storage and capacity

The dashboard uses one shared operator history. OAuth and static bearer tokens each use their authorization session. Each stdio process gets its own session. The last 30 visible conversations are listed. Keep the conversation URL or ID to reopen an older record within the same session.

A session can keep 200 conversations. Each thread supports up to 100 messages (8 KiB each, 64 KiB total) and 32 submitted tasks. A proposal can contain up to eight tasks and 64 KiB of descriptions and settings combined. Very large threads may reach the 1 MiB storage limit earlier. The shared queue accepts 256 outstanding model turns. When it fills, you can still submit a confirmed proposal. MCP clients can discover the limits in `arondir_capabilities().conversation_limits`.

Treat `inbox/conversations/` and backups as private. Each session directory is named with the SHA-256 digest of the session ID. Find a record by its `<conversation_id>.json` filename. Conversation retention is separate from log retention. There is no automatic deletion. To free space, pause the worker and writers, back up the directory, and move selected old `submitted` records to private storage outside the inbox. This removes their Chat history from the dashboard or MCP session. Their jobs remain available through the normal job APIs. Leave pending requests and in-progress records in place.

## Maintenance notes

- [New task](../arondir/dashboard_chat.py) checks the selected type and write access when listing choices and opening a draft. The form posts to `/chat`. Only redisplay user input after same-origin and CSRF validation. If the policy has changed, return a copyable draft without submission controls.
- [Task parsing](../arondir/task_specs.py) checks the selected type, target, file metadata and settings. [Plan validation](../arondir/task_plans.py) checks every task against the worker and session policy before display and again before submission. The planner cannot publish reviews, add active steering instructions or grant merge authority.
- [Conversation storage](../arondir/conversations.py) serializes mutations on the conversations directory. Every save advances the revision. The worker moves flat records from the earlier layout into their session directories at startup.
- [Worker drafting](../arondir/draft_agent.py) holds a separate lock on `turns/` across inference. A request marker precedes the `waiting` record. The worker drops stale markers and accepts a result only when the revision still matches. Avoid holding the history lock during model I/O.
- Chat and Config share the [loopback model client](../arondir/local_model.py). Each task turn reads the active worker configuration. The two assistants have separate prompts, reply schemas, storage and permissions. Keep configuration proposals out of the task inbox.
- Submission persists `submitting` with all allocated IDs. Each ID is also the job's idempotency key. [The inbox](../arondir/inbox.py) publishes the complete group with one directory rename under `pending/plan-<id>/`. The worker ignores hidden staging directories. A restart reconciles the receipt against pending commands and job projections.
- [Worker ingestion](../arondir/mcp_store.py) checks authorization for each job and defers unresolved dependencies using the normal inbox backoff. Atomic publication covers the queue write. Jobs can still succeed, fail or be cancelled independently. The conversation and attachment stay out of public job records.
- When adding a task type, update the worker handler, shared option allowlist and payload mapping, [Chat controls](../arondir/dashboard_chat.py) and [MCP tool descriptions](../arondir/mcp_server.py). Test the payload through worker ingestion and keep authorization checks in the worker.

Run the focused checks from the repository root.

```sh
uv run pytest -q tests/test_conversations.py tests/test_task_plans.py tests/test_dashboard_chat.py tests/test_mcp_server.py \
  tests/test_web.py tests/test_ui_consistency.py tests/test_local_model.py tests/test_config_editor.py
```

The tests use disposable state and a loopback model fixture. For view changes, follow the [UI guidelines](ui-guidelines.md) and run the complete suite.
