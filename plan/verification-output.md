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
  `run_diagnostics` covers both repository check failures and non-repo
  operational/scan failures (when `[mcp]` enables `jobs:read` and `jobs:submit`).
  `dashboard_runs.safe_event_fields` is the single per-event allowlist shared by
  `dashboard.py` and `run_diagnostics.py`. `_diagnostic_events` omits volatile
  fields and `alert.*` events so identical repeated failures reuse
  `_cached_ready` via `logs/diagnosis_index.json` (an O(1) `{fingerprint: run_id}`
  index with no private text, pruned and validated against live `run-*.jsonl` /
  `diagnosis-*.json` files on reuse and write) without calling the model again.
  The draft worker checks the
  active policy and reconstructs the evidence from its own files. The model has
  no tools. The private answer expires with the trace. Keep the web container's
  logs mount read-only.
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
  changed candidate. Keep Pi's original checkpoint isolated. Review and
  remeasure every repaired Git tree against the frozen baseline. Discard
  earlier measurements if a repair loses the improvement.
- Run `uv run pytest -q tests/test_delivery.py tests/test_autoresearch_workflow.py tests/test_workflow.py tests/test_harness.py tests/test_workers.py`
  to cover multi-round publication, environment recovery, sandbox isolation,
  cancellation and automatic assessment in serial and parallel workers.

## Verification across the task lifecycle

- Read operator overrides before discovery. On the clean base, combine
  conventional pnpm checks with local commands selected by a read-only agent.
  Keep the original requirements through repairs. An unavailable model can
  retry discovery on an unchanged base if no checks were found.
- Include the job's `checks_cmd` in Pi's checks, independent verification and
  subsequent PR updates. A missing offline store or integrity failure still
  requires intervention. For project errors, retry the frozen install on the
  repaired tree. The setup patch alone cannot qualify as an optimization.
- Maintain the original Autoresearch PR through the regular CI and feedback
  workflow in a separate directory. Preserve experiment history. Verify
  the repaired PR against the same baseline and attach its new samples to
  the job only after the verified commit reaches the remote branch.
  Check the author, branch, expected commit, cancellation and authorization
  before acting. Reconcile interrupted pushes or replies on restart.
- Use private planning notes unless the repository needs a plan file. A plan
  alone cannot be published. Correct invalid responses in a tool-free session.
  A missing review verdict requires a new read-only assessment of the diff.
- Exercise the boundaries with
  `uv run pytest -q tests/test_agent_responses.py tests/test_verification_discovery.py tests/test_project_commands.py tests/test_autoresearch_workflow.py tests/test_dashboard_run.py`.
