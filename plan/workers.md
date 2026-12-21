# Parallel assignment and monitoring passes

See [operator setup](../README.md#run-independent-jobs-in-parallel). One `arondir serve` controller owns the queue. The default of one worker preserves the original execution path.

1. [Supervision](../arondir/cli.py) holds `worker.lock` through job selection, thread completion and cleanup. Each dispatched job gets a workflow, trace and session log. The supervisor keeps assignment keys unique within a pass and checks known issue, PR and research targets against active jobs.
2. The [store](../arondir/coordination.py) serializes changes to the specs branch so local writers do not consume the retry budget for competing pushes. The private assignment index and [public projection index](../arondir/inbox.py) have separate locks. All jobs in a pass share one store.
3. Keep inbox controls for active jobs pending until the worker finishes. Cancellation and merge disarming must stay visible before external writes. Rebuilding the store after a restart drops the in-memory reservations and resumes from the usual durable records.
4. The monitor cursor advances only past consecutive finished jobs in selection order. [Assigned PRs](assigned-prs.md) use the executing workflow's GitHub identity. Their monitors share a lock for saving independent checkpoints in `assigned-prs.json`. A paused explicit assignment still reserves its PR against automatic maintenance.
5. A stop or configuration change drains running jobs before the next configuration takes effect. Automatic review discovery and its review ledger still use the separate serial review pass.

## Queue controls

The [dashboard](../arondir/dashboard_queue.py) merges pending submissions, the active run list and `public-state/queue-jobs.json`. The worker filters waiting jobs during projection updates and rebuilds this compact index at startup. Live monitors that have left the index can be looked up by their exact job IDs. Keep historical projections, rejected submissions and private assignment records out of the dashboard scan. Each waiting list uses the last visible reference as the next page cursor. The active order spans all pages.

[Queue preferences](../arondir/job_queue.py) live on the shared inbox mount. Construct the editable snapshot outside the dispatch lock. Check the submitted revision, then verify the files and directories still match the snapshot under the lock before writing. Publish files by atomic replacement. A stale edit returns HTTP 409. Recheck the revision at the final handoff, before claiming an experiment, publishing a running MCP job or reserving a Git assignment. If it changed during eligibility, reselect within the same pass. Only acknowledge a queue wakeup after acquiring `worker.lock` and running the pass.

The worker publishes a separate list of unclaimed Git assignments. A reference covers the repository, branch, owner, file path and exact file contents. A conflicting push requires a fresh scan. A cancellation survives a restart and is retired when its exact entry disappears. The dashboard receives only the reference, work type, target repository and optional issue or PR number.

Run `uv run pytest -q tests/test_workers.py tests/test_coordination.py tests/test_dashboard_queue.py tests/test_cli.py tests/test_assigned_prs.py` to check overlap, Git contention, queue changes, cancellation and rotation.
