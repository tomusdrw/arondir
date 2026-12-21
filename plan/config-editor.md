# Arondir configuration editor

1. **UI** — the editor, agent and reference share the dashboard shell. Only the read-only progress view polls. Manual history checks submit the current draft for proposal comparisons and update `#config-agent`, including its `after` cursor. Keep the file revision and validation preview with the editor. Only **Reload file** replaces the draft from Git. See the [browser tests](../tests/test_dashboard.py).
2. **Sync** — reuse the worker's specs repository and branch, keeping `arondir/config.toml` outside assignment directories. The first save requires an explicit action. Concurrent assignment changes must survive.
3. **Application** — **Save & apply** commits the validated draft and queues it for activation between passes in a single worker request. The JSON API keeps separate save and apply operations. Keep deployment identity and Git access on the worker. Use a private socket for dashboard requests.
4. **Regression tests** — exercise Git conflicts, lost push acknowledgements, restart, permissions, concurrent requests, stale proposals, validation, activation failures and desktop/mobile layouts.
5. **Rollout** — see the [Nori instructions](../deploy/README.md#configuration-editor) for setup and recovery.
