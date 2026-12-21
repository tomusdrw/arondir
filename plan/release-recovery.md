# Release recovery

A browser timeout on the default branch once left Nori on the previous
image even though the PR checks had passed. Retrying the failed CI jobs
published the original smoke-tested image and Nori picked it up automatically.

1. Keep the retry limited to the first failed push run for the current
   default-branch commit. Read fresh run and branch metadata before writing.
   The workflow with Actions write access must never execute repository code.
2. Keep the test gate, artifact download and final head check in the original
   CI workflow. A second failure stays visible for investigation.
3. Run `uv run pytest -q tests/test_release_retry.py` for the event filters,
   an overtaking push and a retry already in progress or completed. Validate
   both workflows with `actionlint`.
4. After a release, compare the GHCR `latest` digest with both containers,
   check the `org.opencontainers.image.revision` labels and probe `/healthz`.
