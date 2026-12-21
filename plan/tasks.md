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
