# Reliable offline autoresearch

1. [Read Pi logs](../arondir/autoresearch_store.py) with the original attempt numbers. Separate leading setup failures, the first measured baseline and later candidates. Redact diagnostics and omit placeholder crash scores.
2. [Prepare checks and recovery](../arondir/autoresearch_workflow.py) before starting Pi. Ask for an offline smoke test before the baseline, preserve independent publication checks and resume within remaining budgets by default.
3. [Reuse measurement scripts](../arondir/autoresearch_benchmark.py) only for matching jobs with an observed passing baseline. Keep them private, remeasure on each checkout and apply worker retention.
4. [Test the workflow](../tests/test_autoresearch_workflow.py) with interrupted setup, exhausted budgets, a repeated job and failed verification. Run the full suite and the packaged Pi sandbox tests. Check dashboard rendering on desktop and mobile with both older histories and failed setup.
