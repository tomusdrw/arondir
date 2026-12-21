# Reliable offline autoresearch

1. [Read Pi logs](../arondir/autoresearch_store.py) with the original attempt numbers. Separate leading setup failures, the first measured baseline and later candidates. Redact diagnostics and omit placeholder crash scores.
2. [Prepare checks and recovery](../arondir/autoresearch_workflow.py) before starting Pi. Ask for an offline smoke test before the baseline, preserve independent publication checks and resume within remaining budgets by default.
3. [Reuse measurement scripts](../arondir/autoresearch_benchmark.py) only for matching jobs with an observed passing baseline. Follow the [publication validation steps](autoresearch-validation.md) before trusting a candidate. Keep them private, remeasure on each checkout and apply worker retention.
4. [Track Pi session entries](../arondir/pi_harness.py) by byte offset and timestamp. Pi can rewrite the previous entry's `asi.learning` in place before appending the next attempt. Keep the last complete snapshot during a partial rewrite, including a pause between two rows. When only the tail fits in memory, use the start of the last complete attempt to recognize a finished edit. Continue numbering even if the edited attempt leaves the window or the session database was unavailable. A different first attempt starts a new history and must never overwrite an old session entry. An annotation alone must never refresh the cached scripts.

## Regression checks

- [Workflow tests](../tests/test_autoresearch_workflow.py) cover interrupted setup, exhausted budgets and retries. The first numeric keep counts towards the budget. Only the dashboard subtracts it from the change count.
- [Benchmark tests](../tests/test_autoresearch_benchmark.py) cover cache boundaries and repeated check preparation. Keep custom checks after the generated block. Treat every file the sandbox can write as untrusted.
- Run `uv run pytest -q`. In the [packaged sandbox](../.github/workflows/test.yml), run `ARONDIR_REQUIRE_SANDBOX_TESTS=1 ARONDIR_REQUIRE_PI_TESTS=1 python -m pytest -q tests/test_pi_harness.py`. The real extension writes `prev_learning` and runs both check sources for each passing measurement.
- For dashboard changes, render a complete legacy history and a setup failure at 1280 × 900 and 390 × 844. Verify the setup rows keep their original numbers and that failed builds contribute no zeroes to the metric chart.
