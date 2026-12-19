# Task conversations

Use [Chat](../README.md#draft-a-task-in-chat) or [the MCP conversation tools](../README.md#draft-through-mcp) to prepare a task. Both use the same worker policy and draft lifecycle. The web service needs the inbox and public state mounts. Only the worker connects to the configured model.

## Recover a draft

| What you see | What to do |
| --- | --- |
| The Chat tab is missing | Check the [dashboard mounts](../deploy/README.md#task-conversations). A logs-only dashboard cannot submit work. |
| Worker settings unavailable or submissions disabled | Start `arondir serve` with `[mcp]` enabled and both `jobs:read` and `jobs:submit` permitted. Check the target against `allowed_repos`. |
| Waiting for Arondir | The worker processes one model turn at a time. Use **Stop waiting** to edit the draft now. The in-flight model request may finish later. Its answer cannot replace your edits. |
| Failed reply | The draft survives. HTTP 429 means wait before retrying. For HTTP 404, check the loopback endpoint and model name. The worker appends `/chat/completions` to the configured base URL. Send another message to retry or finish manually. |
| Stale revision | Copy the edits shown on the conflict page, open the current version and reconcile the changes. MCP clients should read `get_conversation` again before editing. |
| Timeout during submission | Reopen the conversation. If submitted, follow its job ID. If still editable, check the saved text and submit with the current revision. Repeating the confirmed input returns the same job. |

## Storage and capacity

The dashboard uses one shared operator history. OAuth and static bearer tokens each use their authorization session. Each stdio process gets its own session. The last 30 visible conversations are listed. Keep the conversation URL or ID to reopen an older record within the same session.

A session can keep 200 conversations, including submitted ones. A full history still permits editing and submitting existing drafts. The shared queue accepts 256 outstanding model turns. When it fills, you can still upload a file without a message, save a draft or submit it. MCP clients can discover the limits in `arondir_capabilities().conversation_limits`.

Treat `inbox/conversations/` and backups as private. Each session directory is named with the SHA-256 digest of the session ID. Find a record by its `<conversation_id>.json` filename. Conversation retention is separate from log retention. There is no automatic deletion. To free space, pause the worker and writers, back up the directory, and move selected old `submitted` records to private storage outside the inbox. This removes their Chat history from the dashboard or MCP session. Their jobs remain available through the normal job APIs. Leave pending requests and in-progress records in place.

## Maintenance notes

- [Task parsing](../arondir/task_specs.py) checks the selected type, target, file metadata and settings. The model can suggest Markdown. Only a user action can publish a review or add a handoff instruction. Chat never grants merge authority.
- [Conversation storage](../arondir/conversations.py) serializes mutations on the conversations directory. Every save advances the revision. The worker moves flat records from the earlier layout into their session directories at startup.
- [Worker drafting](../arondir/draft_agent.py) holds a separate lock on `turns/` across inference. A request marker precedes the `waiting` record. The worker drops stale markers and accepts a result only when the revision still matches. Avoid holding the history lock during model I/O.
- Chat and Config share the [loopback model client](../arondir/local_model.py). Each task turn reads the active worker configuration. The two assistants have separate prompts, reply schemas, storage and permissions. Keep configuration proposals out of the task inbox.
- Submission persists `submitting` with the confirmed input and a job ID before the inbox write. The same ID is the idempotency key. A restart reconciles against [the inbox and job projections](../arondir/inbox.py). Only the draft and settings enter the job payload.
- When adding a task type, update the worker handler, shared option allowlist and payload mapping, [Chat controls](../arondir/dashboard_chat.py) and [MCP tool descriptions](../arondir/mcp_server.py). Test the payload through worker ingestion and keep authorization checks in the worker.

Run the focused checks from the repository root.

```sh
uv run pytest -q tests/test_conversations.py tests/test_dashboard_chat.py tests/test_mcp_server.py \
  tests/test_web.py tests/test_ui_consistency.py tests/test_local_model.py tests/test_config_editor.py
```

The tests use disposable state and a loopback model fixture. For view changes, follow the [UI guidelines](ui-guidelines.md) and run the complete suite.
