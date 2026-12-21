# Parallel assignment and monitoring passes

See [operator setup](../README.md#run-independent-jobs-in-parallel). One `arondir serve` controller owns the queue. The default of one worker preserves the original execution path.

1. [Supervision](../arondir/cli.py) holds `worker.lock` through job selection, thread completion and cleanup. Each dispatched job gets a workflow, trace and session log. The supervisor keeps assignment keys unique within a pass and checks known issue, PR and research targets against active jobs.
2. The [store](../arondir/coordination.py) serializes changes to the specs branch so local writers do not consume the retry budget for competing pushes. The private assignment index and [public projection index](../arondir/inbox.py) have separate locks. All jobs in a pass share one store.
3. Keep inbox controls for active jobs pending until the worker finishes. Cancellation and merge disarming must stay visible before external writes. Rebuilding the store after a restart drops the in-memory reservations and resumes from the usual durable records.
4. The monitor cursor advances only past consecutive finished jobs in selection order. A stop or configuration change drains running jobs before the next configuration takes effect. Automatic discovery and its review ledger still use the separate serial review pass.

## Queue controls

The [dashboard](../arondir/dashboard_queue.py) merges pending submissions, public projections and the active run list. Only the worker reads private assignment records. [Queue preferences](../arondir/job_queue.py) live on the shared inbox mount. A short directory lock protects operator edits and the transition from waiting to running. Slow eligibility checks and Git operations run outside that lock.

The worker publishes a separate list of unclaimed Git assignments. A reference covers the repository, branch, owner, file path and exact file contents. A conflicting push requires a fresh scan. A cancellation survives a restart and is retired when its exact entry disappears. The dashboard receives only the reference, work type, target repository and optional issue or PR number.

Run `uv run pytest -q tests/test_workers.py tests/test_coordination.py tests/test_dashboard_queue.py tests/test_cli.py` to check overlap, Git contention, queue changes, cancellation and rotation.
