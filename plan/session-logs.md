# Live session logs

1. **Capture** — OpenCode publishes each JSON line while the sandbox runs.
   Pi updates the current reply and tool calls in place. Each experiment
   adds its measurement and verdict once.
2. **Storage** — Each run keeps a bounded SQLite history on the existing
   logs volume. Sessions expire with the private trace. The CLI and MCP
   continue to read the metadata trace.
3. **Dashboard** — Tasks and Monitoring open the latest entries with a two-second
   refresh, pause and history controls. Autoresearch previews the current
   job and keeps the original session link through subsequent PR checks.
   Read the latest 40 entries from oldest to newest, with the link to
   earlier entries at the top. Use the same order in the job preview.
   Show assistant replies inline as they arrive, preserving line breaks.
   Keep other entries and job previews to one line. Opening a live summary
   pins the current page by ID so new arrivals cannot displace the entry.
   Refresh the existing view in the background. Follow new entries only
   when the reader is at the bottom. Keep pause, resume and older entries
   linkable while updating the run in place.
   Paused and completed sessions allow several entries to stay open together.
   Keep the outcome, recent steps and run details above the session.
   Match sandbox timings to verification results, keeping retries separate.
   Use the worker's elapsed time when the start leaves the bounded trace.
   Keep private error text and command output out of the summary.
   Show worker events on demand, including on runs without a session.
   Preserve the direct link to the expanded log in email alerts.
4. **Verification** — Exercise real Pi and OpenCode with synthetic model
   responses. Check redaction, pagination, cancellation and retention in
   [session tests](../tests/test_session_logs.py). Verify pause, resume and
   completion in Chromium at desktop and mobile widths. The dashboard
   browser test checks that a poll updates the original document and
   stops when the worker finishes.

## Follow-up to #22

- Pi tracks up to 64 simultaneous calls. Further calls get one completion
  summary so they cannot leave a permanent running entry.
- Experiment history follows byte offsets across the bounded log window.
  Read identity and data from one descriptor. Keep the cursor across a
  missing poll and verify the previous window before reusing its offsets.
- The dashboard checks recent session writes when the worker trace goes
  quiet. Terminal events and paused pages still stop automatic refresh.
- Reject invalid pagination before opening SQLite and scrub partial
  credentials throughout titles and bodies, including quoted values.
