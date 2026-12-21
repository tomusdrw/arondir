# Release recovery

A browser timeout on the default branch once left Nori on the previous
image even though the PR checks had passed. Retrying the failed CI jobs
published the original smoke-tested image and Nori picked it up automatically.

1. Handle only first-attempt failures of default-branch pushes. Serialize
   recovery jobs per run. Check the live attempt and then the branch head.
   The rerun request is best effort because a push or manual retry can race
   those checks. Never execute repository code with Actions write access.
2. Keep the test gate, artifact download and final head check in the original
   CI workflow. A second failure stays visible for investigation.
3. Run `uv run pytest -q tests/test_release_retry.py` for the event filters,
   manual retries and pushes between the API calls. Verify that a stale
   retry can publish only its commit tag when the head has advanced before
   publication. Validate both workflows with `actionlint`.
4. After a release, compare the GHCR `latest` digest with both containers,
   check the `org.opencontainers.image.revision` labels and probe `/healthz`.
