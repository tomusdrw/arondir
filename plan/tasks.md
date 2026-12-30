# Tasks and monitoring

1. Serve Tasks at `/` and keep `/queue` as an alias when the inbox is mounted.
   Keep the existing queue revision, permissions and CSRF checks on writes.
2. Use the same classification for lists, detail links and live worker slots.
   PR monitoring, idle polls, dispatch summaries and review scans belong in
   Monitoring. A review that executes a job belongs in Tasks.
3. Match active slots to traces by run ID. Keep cancellation on the live row
   and show each run once. Select the most recent 30 history entries per tab
   after splitting the feeds. Logs-only installations keep both tabs read-only.
4. Exercise filtering, refresh, queue edits, missing projections and direct
   run links. Check both tabs in Chromium at 1280×900 and 390×844, then run
   `uv run pytest -q`.

## Task navigation and creation

1. Keep Tasks, Chat and Settings in the primary navigation. Expose Overview,
   Reviews, Autoresearch and Monitoring under Tasks, and Configuration and
   MCP Sessions under Settings. Omit unavailable destinations.
2. Open the allowed draft types or the existing experiment form from New
   task. Keep review approval scoped to one PR by default. Decisions stay
   in the worker inbox until acknowledged.
3. Surface pending approvals and unresolved checks on Overview. A successful
   idle review scan can remove its trace, so also check the public ledger.
   Match results to their run and fold retries into the latest assignment.
4. Check the draft, decision and queue flows, access policies, browser history,
   small screens, refresh and direct links. Verify a review remains a task
   after its start event leaves the log tail.

## Maintenance notes

- [Web routes](../arondir/web.py) decide which features are mounted.
  [Shared navigation](../arondir/ui.py) renders each group. Check primary
  links on every authenticated page and local tabs only on their parent
  pages. Update both [route tests](../tests/test_ui_consistency.py) and the
  [container smoke test](../.github/workflows/test.yml) when changing links.
  The container test mounts MCP sessions without a configuration socket.
- [RunIndex](../arondir/dashboard_runs.py) reads the last 120 complete lines
  within a 128 KiB tail. Keep `work_type` in the job scope and `executed_job`
  on later review events. Keep `_MCP_CONTROL_EVENTS` excluded from `_check_kind`,
  `_extract_research_id` and `Run.kind` so parallel (`workers > 1`) supervisor
  passes with `mcp_job_submitted` and `job.dispatched` stay in Monitoring as
  `Task dispatch`. `task_ref` falls back to `job:{job}` and `_Classification`
  caches `task_ref`, `failed` and a hashed `failure_key` (zero private text) so
  consecutive failure counts in Tasks and Monitoring avoid re-reading collapsed
  traces. `RunIndex.related_attempts` powers the collapsible **Previous
  attempts** / **Other attempts** list on run detail pages. Overview needs both
  30-entry windows for alerts. Incomplete checks occupy history rows and live
  checks do not.
- [Worker slots](../arondir/dashboard_queue.py) match traces by run ID.
  For retries, prefer a live or waiting assignment over abandoned attempts.
  [Experiment results](../arondir/dashboard_autoresearch.py) must match both
  job and run IDs. Check the repository whenever the trace records it.
- Run `uv run pytest -q tests/test_dashboard*.py tests/test_ui_consistency.py tests/test_web.py tests/test_session_logs.py`
  for focused feedback. The full suite and visual checks are described in
  the [UI guidelines](../docs/ui-guidelines.md).
