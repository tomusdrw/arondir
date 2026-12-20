# Arondir configuration editor

1. **UI** — port Sadoc's Config workflow (bc42c90) to Arondir’s shared shell, stylesheet, navigation and form policy. The editor, agent and reference share the same page. Only the read-only progress view refreshes.
2. **Sync** — reuse the worker's specs repository and branch, keeping `arondir/config.toml` outside assignment directories. The first save requires an explicit action. Concurrent assignment changes must survive.
3. **Application** — **Save & apply** commits the validated draft and queues it for activation between passes in a single worker request. The JSON API keeps separate save and apply operations. Keep deployment identity and Git access on the worker. Use a private socket for dashboard requests.
4. **Regression tests** — exercise Git conflicts, lost push acknowledgements, restart, permissions, concurrent requests, stale proposals, validation, activation failures and desktop/mobile layouts.
5. **Rollout** — see the [Nori instructions](../deploy/README.md#configuration-editor) for setup and recovery.
