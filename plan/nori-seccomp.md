# Worker seccomp profile for Nori

The [unified deployment script](../deploy/nori-deploy.sh) already supports
rootless Podman and worker rollback. Keep the dashboard on the engine's
default profile. Use the [worker profile](../deploy/README.md#worker-sandbox)
for both preflight and the replacement worker.

- [x] Pin the upstream filter and verify its digest before writing JSON.
- [x] Reject a missing, explicitly selected Nori profile before pulling the image.
- [x] Warn when a legacy installation falls back to unconfined seccomp.
- [x] Run the OpenCode and Pi container tests with the generated filter in CI.

Run `uv run pytest -q tests/test_nori_deploy.py` for offline regression tests.
When changing the upstream pin or worker sandbox, repeat the following checks
using a disposable service name, a private test volume and no credentials.

1. Deploy twice on rootless Podman with dashboard publishing enabled. Verify
   the worker runs as 10001 with seccomp filter mode 2, the dashboard returns
   HTTP 200 on `/healthz` and a marker in the state volume survives replacement.
2. Select malformed JSON. Verify preflight fails with both container IDs unchanged.
3. Fail the candidate's start command. Verify the original worker and dashboard
   IDs are running again and the failed containers are gone.
