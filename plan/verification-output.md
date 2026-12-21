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

## Run details and local diagnosis

- The worker writes a failed check to its private session. The verification
  event carries only the entry ID and status metadata. Match the attempt
  before reading its output. For legacy experiments, require a matching
  repository, run ID and failed verification snapshot.
- After `run.finished`, queue a fingerprint in `inbox/diagnoses` for eligible
  failures. Use the same queue for manual requests after a same-origin CSRF
  check. Successful repairs and questions awaiting input skip automatic review.
  The draft worker checks the active policy and reconstructs the evidence
  from its own files. The model has no tools. The private answer
  expires with the trace. Keep the web container's logs mount read-only.
- Exercise the form, worker, redaction, retries and retention with
  `uv run pytest -q tests/test_run_diagnostics.py tests/test_dashboard_run.py`.
  Run `uv run pytest -q tests/test_dashboard.py -k browser` to check the
  clipboard and refresh behavior.

## Verification repair rounds

- Implementations, PR updates and Autoresearch winners share the same loop.
  Every failed check can supply a repair prompt, regardless of tool or language.
  Preserve both output streams and keep commands, output and model notes private.
- Allow four rounds by default, configurable via `max_repair_rounds`. Compare
  staged diffs to detect no progress or cycles. Allow one explicit request to
  recheck unchanged code for a suspected transient failure.
- Repeat privacy validation and all required checks from the start on each
  changed candidate. Keep Pi's original checkpoint isolated. When the repaired
  change differs, label the measurements as taken before repair.
- Run `uv run pytest -q tests/test_delivery.py tests/test_autoresearch_workflow.py tests/test_workflow.py tests/test_harness.py tests/test_workers.py`
  to cover multi-round publication, environment recovery, sandbox isolation,
  cancellation and automatic assessment in serial and parallel workers.
