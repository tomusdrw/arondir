# Review diagnostics

1. Show when the worker last scanned and when it last searched GitHub. Distinguish cached results and inbox wakeups. Link to the job that currently occupies the worker.
2. Keep the latest 30 scans and 100 PR events independently in the existing worker state. Record only counts for excluded results. Clear history when the owner, repository scope or GitHub installation changes.
3. Render the read-only history on Reviews with the shared UI components. Preserve the existing approval flow, polling intervals and worker lock.
4. Verify with simulated GitHub responses, restarts, scope changes, busy workers, failure cases and desktop and mobile renders.
