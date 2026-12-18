# Maintaining automatic PR reviews

See [setup and troubleshooting](../README.md#automatic-pr-reviews) for operator settings. The paths below are relative to the worker's `data_dir`.

## From a request to a review

1. [The service loop](../arondir/cli.py) runs discovery and inbox passes under `worker.lock`. [The webhook](../arondir/review_hook.py) verifies the signature and queues a repository and PR number in `inbox/review-events/`. These hints can only prompt a live GitHub read. Periodic discovery and wakeups have separate cursors so a busy PR cannot monopolize the scan limit.
2. [The dashboard](../arondir/dashboard_reviews.py) reads `public-state/reviews.json` and queues operator decisions in `inbox/reviews/`. [The watcher](../arondir/review_watch.py) matches decisions to opaque request IDs, saves private state in `review-watch.json` before acknowledging them and queues a refresh for a new grant. Dashboard trust is bound to the repository ID. The local allowlist applies to every grant.
3. `ReviewWatch.inspect` checks the live PR and samples the timeline and discussion. `row["change"]` controls when to refresh those inputs. `_schedule` compares the latest head, target branch, request generation and discussion with `local["review_event"]`, the last attempt. `row["handled"]` advances only after a confirmed submission. Keep these records separate so a failed attempt remains retryable.
4. `ReviewJob` adapts the watcher state to [the shared review workflow](../arondir/review.py). [Project guidance](../arondir/review_rules.py) comes from the verified base commit. A second session verifies proposed blockers. Recheck the live diff and consent before spending that second session and again before publication. Automatic reviews continue watching after every verdict.

## Recovering a GitHub write

Save the exact review payload, marker, head and base in `local["pending"]` before submitting. If the response is lost, look for the worker's review with that marker and head before retrying. The marker must survive a restart and distinguish a later return to the same commit. A confirmed rejection can discard the payload. An uncertain result must retain it for reconciliation.

[Shared configuration](../arondir/review_config.py) is read on each scan and checked again before submission. A failed read pauses automatic reviews. Policy proposals use a separate record in `config-proposals/` containing the original base and generated branch. Verify the proposed commit and open PR before reusing them. Keep credentials, proposal records and review payloads out of the dashboard projection.

## Testing locally

Run `uv run --frozen pytest -q tests/test_review*.py tests/test_dashboard_reviews.py tests/test_workflow.py`. The [watcher scenarios](../tests/test_review_watch.py) rebuild the worker on each poll and keep its files. Use `supervised=True` to exercise failure handling and retry timers. The signed webhook scenario covers the dashboard, consent and inline submission together. [Policy tests](../tests/test_review_config.py) simulate lost responses during branch creation, commit and PR creation.
