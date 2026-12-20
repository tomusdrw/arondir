# Live session logs

1. **Capture** — OpenCode publishes each JSON line while the sandbox runs.
   Pi updates the current reply and tool calls in place. Each experiment
   adds its measurement and verdict once.
2. **Storage** — Each run keeps a bounded SQLite history on the existing
   logs volume. Sessions expire with the private trace. The CLI and MCP
   continue to read the metadata trace.
3. **Dashboard** — Activity opens the latest entries with a two-second
   refresh, pause and history controls. Autoresearch previews the current
   job and keeps the original session link through subsequent PR checks.
4. **Verification** — Exercise real Pi and OpenCode with synthetic model
   responses. Check redaction, pagination, cancellation and retention in
   [session tests](../tests/test_session_logs.py). Verify pause, resume and
   completion in Chromium at desktop and mobile widths.
