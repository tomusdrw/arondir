# Verbose verification commands

- Both direct and prepared project checks use the verification stage in
  [Harness](../arondir/harness.py). Keep a separate 64 KiB tail per pipe.
  Stopping reads on a full pipe would block the child before it could exit.
- Only the discarded byte counts go into the run trace. Keep the existing
  4,000-character limit on private failure evidence. Setup output and
  OpenCode JSON events still require their hard limits.
- Run `ARONDIR_REQUIRE_SANDBOX_TESTS=1 uv run pytest -q tests/test_harness.py`
  to check both streams, a failed project command, and timeout handling.
  To reproduce a reported failure, run the command in a disposable checkout
  with the matching offline store and compare its exit status and trace.
