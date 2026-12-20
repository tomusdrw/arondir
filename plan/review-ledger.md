# Review diagnostics

Start with the [operator guide](../README.md#if-a-review-appears-stuck). The ledger observes the existing worker under `worker.lock`. Opening or refreshing Reviews reads a snapshot and cannot start a scan.

## Following a request

1. [CLI supervision](../arondir/cli.py) publishes the active command and run ID in `public-state/worker-status.json`. Repository and task fields apply only while a job runs. The same pass may inspect more PRs after it finishes.
2. [ReviewWatch](../arondir/review_watch.py) stores the last 30 scans and 100 PR transitions in `review-watch.json`. A watched row remembers its last event even after that event leaves the history. Reset both when the owner, repository scope or installation changes.
3. The worker publishes `public-state/reviews.json` for the [dashboard](../arondir/dashboard_reviews.py). Keep PR text, private job data and exception messages out of the ledger. Excluded repositories contribute only to counts. A missing or malformed ledger must leave approvals usable.

## Timing and recovery

- `discovery.at` is the time of the last successful GitHub search. Cached scans and inbox wakeups leave it unchanged. Scan history uses `at` for start time. The overdue timer uses `finished_at` because `serve` schedules the next poll after the pass returns. Older snapshots fall back to `at`.
- `ReviewJob.update` records this attempt's confirmed verdict or stop. A blocked job can also fail the scan. An exception while writing an alert after submission must preserve the verdict. The scan records the failure and its run ID before propagating the exception.
- An unconfirmed submission retains its private intent for reconciliation. Never infer acceptance from a missing reviewer or retry a submission from the dashboard. Successful idle scans discard their traces.

Run `uv run pytest -q tests/test_review_watch.py tests/test_review_polling.py tests/test_review_intake.py tests/test_dashboard_reviews.py` for restart, rotation, run link and approval coverage. For view changes follow the [UI guidelines](../docs/ui-guidelines.md) and run the full suite.
