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
