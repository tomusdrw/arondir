# Arondir configuration editor

1. **UI** — the editor, agent and reference share the dashboard shell. Only the read-only progress view polls. Manual history checks submit the current draft for proposal comparisons and update `#config-agent`, including its `after` cursor. Keep the file revision and validation preview with the editor. Only **Reload file** replaces the draft from Git. See the [browser tests](../tests/test_dashboard.py).
2. **Sync** — reuse the worker's specs repository and branch, keeping `arondir/config.toml` outside assignment directories. The first save requires an explicit action. Concurrent assignment changes must survive.
3. **Application** — **Save & apply** commits the validated draft and queues it for activation between passes in a single worker request. The JSON API keeps separate save and apply operations. Keep deployment identity and Git access on the worker. Use a private socket for dashboard requests.
4. **Regression tests** — exercise Git conflicts, lost push acknowledgements, restart, permissions, concurrent requests, stale proposals, validation, activation failures and desktop/mobile layouts.
5. **Rollout** — see the [Nori instructions](../deploy/README.md#configuration-editor) for setup and recovery.

## Concurrent edits

Reads fetch independent Git snapshots. The socket admits one active writer and one waiting writer so reads, status and chat remain available. Further writes return HTTP 503 with the draft intact. Writers serialize through publication of the private copy and activation request. A revision covers the repository, branch, path, initial-file flag and exact TOML. Check it on each push attempt, including after a competing push. Matching content still recovers an interrupted save. A stale JSON write returns HTTP 409 with `code=stale_revision` and the current file revision.

Only the dashboard's combined save and apply action starts a merge on conflict. The worker keeps the original text of recent revisions because shallow fetches lack the earlier file. The agent works outside the write lock with the original, draft and latest text, isolated from other conversations. The worker validates the proposal and checks that fields changed on only one side survived. Show overlapping settings for review. Accepting the proposal updates the draft and its base revision together. The next explicit save checks Git again.
