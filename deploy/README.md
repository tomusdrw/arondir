# Run Arondir with Nori

The CI workflow publishes the tested Linux/amd64 image to `ghcr.io/<owner>/<repo>:latest` after a passing push to the default branch. Every published commit also receives `sha-<full-git-sha>`. A private GHCR package requires registry credentials in Nori with package read access.

Choose **Immediate** in Nori to deploy each new `latest` digest automatically. [Retry failed release](../.github/workflows/retry-release.yml) requests a retry of the failed jobs and their dependents only for a first-attempt failure on a default-branch push. Later attempts do not trigger recovery.

The retry check is best effort. GitHub's [rerun endpoint](https://docs.github.com/en/rest/actions/workflow-runs#re-run-failed-jobs-from-a-workflow-run) accepts a run ID without an expected attempt or commit. A simultaneous push or manual retry can cause extra work. Publication still requires **Required CI** to pass. The publish job reads the branch head again and skips `latest` if the commit has been superseded.

If the dashboard stays behind, check the **CI** push run for the latest commit, including **Publish tested image to GHCR**. A second failure needs investigation. If the image was published, compare its digest with the latest Nori deployment and check the deployment logs for a failed preflight or rollback.

1. Copy [config.example.toml](../config.example.toml) to a durable path on the Linux host, such as `/srv/arondir/config.toml`. Set **`data_dir = "/var/lib/arondir"`**, the GitHub worker account, repositories, model identifier, loopback endpoint and check commands. Choose [GitHub identities for each task](../README.md#choose-an-identity-per-task) and grant access to the relevant repositories.
2. On Docker, make the file readable by container UID 10001. On [rootless Podman](#rootless-podman), keep the file owned by the account running Podman. Both engines need nested unprivileged user namespaces. [Install the worker sandbox profile](#worker-sandbox) before deploying.
3. In Nori, create an image-watching service using **Custom deployment script**. Watch the GHCR `latest` tag and paste [nori-deploy.sh](nori-deploy.sh) into the script field. Set `ARONDIR_CONFIG_PATH` to the **host's absolute path** to the config. Set `ARONDIR_SECCOMP_PROFILE=/config/arondir-seccomp.json` to require the profile on every deployment.
4. For user tasks set `GH_TOKEN` to the worker token. For app tasks configure `[github.app]`, omit `private_key_file` and set `ARONDIR_GITHUB_APP_PRIVATE_KEY` to the PEM with literal `\n` separators on one line. Set both secrets for mixed operation. For Resend email alerts, add `RESEND_API_KEY` (or the variable named by `resend_api_key_env`). For authenticated SMTP, add the variable named by `password_env`. Keep secrets in Nori's environment store.
5. Deploy manually first. Nori pulls the selected digest, checks that the image can read configuration, write state (including `meta/allowed-repos.json`) and run bubblewrap, then creates the replacement worker. If publishing is enabled, it also probes the candidate dashboard's `/healthz` before stopping the old worker. If the new worker fails to start or restarts during the three startup checks, the script attempts to restore the previous containers. The shared state volume is not rolled back.

Use Nori's logs to find a run ID. On the host, run `docker exec <service> arondir logs <run-id>` or the equivalent `podman exec` command to see the trace. The image includes Git, `gh`, `ripgrep`, OpenCode v2.2.5, and offline Node.js v26.15.0 + `@earendil-works/pi-coding-agent` 1.12.0 (`pi`) + `davebcn87/pi-autoresearch` v2.4.0 under `/opt/pi`.

Arondir runs `arondir serve`, polling the local `inbox/` every 2 seconds for immediate MCP command and autoresearch job wakeups, monitoring active MCP jobs every `mcp.monitor_interval_seconds` (default 60s), and running full assignment and PR-monitoring passes every `ARONDIR_POLL_SECONDS` (default 600s). Each active pass acquires the normal `worker.lock`. Stop other schedulers for the same worker identity at cutover. The named volume `<service>-state` persists checkouts, action intents, manual specs, inbox commands, public-state projections, autoresearch state snapshots, metadata, MCP auth sessions, logs, and alert deduplication across image updates. Back it up as private data. Verification tools and offline dependencies can be staged under its `toolchains/` directory.

To [run independent jobs in parallel](../README.md#run-independent-jobs-in-parallel), keep one worker container and set `workers = 2` at the top level of the active TOML configuration. Allow enough memory and disk for both sandboxes. Set `workers = 1` to return to serial execution.

The [queue in Tasks](../README.md#manage-the-queue) uses the existing `public-state` and `inbox` mounts. Upgrade the worker alongside the dashboard. Protect dashboard access with Nori authentication or `ARONDIR_ADMIN_PASSWORD`. Operators can reorder, pause, resume and cancel jobs, including unclaimed assignments on the private specs branch when configured. Queue changes persist in `inbox/queue.json` and `inbox/git-queue.json`. The worker handles all Git operations.

For a local build use `docker build -t arondir:local .`. The Dockerfile selects checksum-verified OpenCode, Node.js, and `pi-autoresearch` releases for amd64 or arm64 alongside a lockfile-pinned `pi` install. The published image and CI smoke test currently target amd64.

## Rootless Podman

Mount the user's Podman socket at `/var/run/docker.sock` inside Nori. Install a matching executable `podman-remote` at `/config/podman-remote` inside Nori or set `ARONDIR_PODMAN_REMOTE` to its path. Keep the Docker CLI available for image pulls, volumes and container management.

The script uses the native client for `run` and `create` when the local socket reports a rootless Podman service. It maps the host account to UID and GID 10001 with `--userns=keep-id:uid=10001,gid=10001`. Set `ARONDIR_CONTAINER_ENGINE=podman` to require this mode or `docker` to skip detection. The default is `auto`.

## Worker sandbox

From the repository root, generate the profile and copy it to Nori's persistent `/config` mount. Replace `nori` with the container name. On Podman, use `podman cp` in the second command.

```sh
python3 deploy/seccomp.py > arondir-seccomp.json &&
  docker cp arondir-seccomp.json nori:/config/arondir-seccomp.json
```

[The generator](seccomp.py) downloads a [pinned Moby filter](https://github.com/moby/profiles/blob/a0fa70805f742f7da15b367770d802ea2a86c68b/seccomp/default.json), checks its SHA-256 digest and allows five calls for nested bubblewrap (`clone`, `unshare`, `mount`, `umount2` and `pivot_root`). Docker reads the profile inside Nori. For Podman, the script maps paths under `/config/` to the mount's source on the host.

**Set `ARONDIR_SECCOMP_PROFILE=/config/arondir-seccomp.json` to stop deployment if the file is missing.** With the variable unset, the script uses that file when present. If absent, it warns and runs the worker with `seccomp=unconfined` for compatibility. This disables the [outer syscall filter](https://docs.docker.com/engine/security/seccomp/).

On Ubuntu 24.04 with AppArmor, copy the [worker profile](apparmor-profile) to `/etc/apparmor.d/arondir-worker` on the host, run `sudo apparmor_parser -r /etc/apparmor.d/arondir-worker` and set `ARONDIR_APPARMOR_PROFILE=arondir-worker` in Nori. On hosts without AppArmor, omit that variable.

The worker runs as UID 10001, drops all Linux capabilities and has no engine socket or host home mount. It uses host networking for the loopback model endpoint and `systempaths=unconfined` for nested bubblewrap. The inner OpenCode, `pi-autoresearch` and verification sandboxes retain their filesystem and network isolation. Use a dedicated worker host if this outer policy is unsuitable on a shared daemon.

<a id="activity-dashboard-and-mcp-server"></a>

## Tasks dashboard and MCP server

Arondir ma jeden panel pod jednym adresem. Proces `arondir.web` obsługuje wszystkie zakładki, logowanie i API. Osobny proces workera wykonuje zadania i ma dostęp do tokenu GitHuba oraz prywatnych kopii repozytoriów. Panel przekazuje mu polecenia przez `inbox`.

Obraz ustawia `ARONDIR_WEB_DIR=/var/lib/arondir-web`. Przy starcie aplikacja sprawdza sześć podkatalogów i możliwość zapisu w `inbox` oraz `mcp-auth`. Brak któregoś z nich zatrzymuje start przed podmianą działającej wersji. Skrypt Nori przekazuje te same ścieżki jawnie, żeby można było wrócić do wcześniejszego obrazu.

**Aktualizacja istniejącej usługi.** Jeżeli skrypt uruchamia `arondir.web` i podłącza wszystkie sześć podkatalogów, wystarczy aktualizacja obrazu. Jeżeli uruchamia `arondir.dashboard --logs /logs` lub brakuje podkatalogów, jednorazowo zastąp go [aktualnym skryptem](nori-deploy.sh), zachowaj lokalne ustawienia i wdróż usługę. Nori przechowuje własną kopię skryptu. Nowe widoki korzystające z obecnych danych nie wymagają jej zmiany. Zmiany montowań, uprawnień lub przekazywanych zmiennych mogą wymagać aktualizacji tej kopii.

Do celowego podglądu samych logów w kontenerze wyczyść `ARONDIR_WEB_DIR` wyłącznie w procesie panelu i przekaż `--logs`. Nie udostępniaj panelowi całego wolumenu workera.

The engine must support volume subpath mounts. Enable **Publish HTTP port** on the worker service and select container port **8765**. On the next deployment the worker script starts both containers from one digest. The web container (`<service>-dashboard`) joins the publish network and mounts only six narrow subpaths of `<service>-state`: `logs`, `public-state`, `autoresearch-state`, and `meta` read-only, plus `inbox` and `mcp-auth` read-write. It retains `--read-only` rootfs, `--cap-drop ALL`, and `no-new-privileges`, and never receives `--env-file` or worker credentials (`GH_TOKEN`, `ARONDIR_GITHUB_APP_PRIVATE_KEY`, email API keys, or SMTP passwords). The worker keeps host networking for its local model endpoint. With publishing disabled, the same script deploys the worker alone.

With `ARONDIR_ADMIN_PASSWORD` set, dashboard sessions last 12 hours by default. On a trusted device, select **Remember me for 30 days** at sign-in to keep this browser signed in for 30 days. **Log out** clears the session cookie from this browser.

**Tasks → Overview** (`/`) shows assignments, the live queue and task history. **Monitoring** (`/monitoring`) shows background checks. Both tabs open run details at `/runs/<run_id>` and work read-only with only the logs mount. With the inbox enabled, keep `/queue` accessible for queue forms and old bookmarks, and allow `/tasks/new/<kind>` and `/chat` for starting drafts. Settings links directly to the available page when only one of Configuration and MCP Sessions is enabled.

### Task conversations

The [Chat tab](../README.md#draft-a-task-in-chat) uses the existing `public-state` and `inbox` mounts. Protect the dashboard with Nori authentication or `ARONDIR_ADMIN_PASSWORD`. Anyone with dashboard access can read dashboard conversations and submit work within the worker's repository policy.

Enable `[mcp]` with `enabled = true` on the worker and keep `jobs:read` and `jobs:submit` in `max_scopes`. The worker uses its configured loopback model to plan tasks independently of long-running jobs. Upgrade the worker before the web container so it can consume grouped submissions from `inbox/pending/plan-<id>/`. The web container only handles the forms and inbox. Set `ARONDIR_MCP_ENABLED=true` only if you also want [remote MCP](#exposing-mcp-over-tailscale).

Include `inbox/conversations/` in private backups. The worker preserves existing drafts across upgrades. See [conversation storage and recovery](../docs/task-conversations.md) for capacity limits, manual archiving and model errors.

### Configuration editor

Optional configuration sync requires an existing branch in a private specs repository with direct push access. On GitHub the worker verifies repository privacy. **Restrict write access to trusted operators.** Anyone with access to the editor or write access to `arondir/config.toml` on this branch can change the repository allowlist, MCP permissions and review policy.

1. Check `specs_url` and `specs_branch` (default `main`) in the file at `ARONDIR_CONFIG_PATH`. The worker reuses the assignment queue's Git credentials. Keep passwords and API keys in the service environment. The host file remains mounted read-only.
2. Set `ARONDIR_CONFIG_SYNC=1` and protect the dashboard with `ARONDIR_ADMIN_PASSWORD`. If the dashboard is accessible exclusively through Nori's proxy with **Require authentication** enabled, you can use `ARONDIR_CONFIG_TRUST_PROXY=1` instead of a password. This grants operator access to everyone admitted by the proxy.
3. Enable dashboard publishing and update the [deployment script](nori-deploy.sh) in Nori, preserving local paths. After deployment open [Config](../README.md#editing-configuration-in-the-dashboard). **Save & apply** creates the file if missing and queues changes for the worker.

The dashboard gets an additional read-only `config-editor/` mount with the worker's Unix socket. The worker handles Git and model requests. Chat history, drafts submitted to the assistant and the local TOML copy stay in the private `data_dir/worker-config/` directory. The file limit is 64 KiB of UTF-8. The assistant has no tool or environment access.

The worker keeps up to 64 recently opened configuration versions per repository and branch in the private conversation database. This lets the agent compare a stale draft with its original version and the latest file even after a restart. Clearing the conversation removes the messages and proposals. The version cache remains available to other tabs. If a version has expired, open the latest file in a separate tab and transfer the edits manually.

The repository stores the complete TOML. Host-only settings must match the deployment: `owner`, `data_dir`, `specs_url`, `specs_branch`, `[endpoints.*]`, Pi paths (`autoresearch.pi_bin`, `autoresearch.extension_path`), authenticated mail and secret environment variable settings, and `[github.app]` (including `[github.app.installations]`). Set `rules_file` and `reviews.rules_dir` to their host paths or empty strings. Relative paths resolve from the host file.

The editor uses the host's `github.specs` identity to verify and sync the private repository. You can edit per-task modes under `[github]`. If you use `[github.app]` (including `[github.app.installations]`), its IDs and optional key path must match the host configuration. Keep the PEM itself out of Git.

With sync enabled, a failed fetch or invalid configuration prevents worker startup. Restore a valid file in Git if it was changed or removed. To return to the host configuration, disable `ARONDIR_CONFIG_SYNC` and restart the service.

### Email links

Set `ARONDIR_MCP_PUBLIC_URL` to the dashboard origin recipients can reach, including any published port. If this is already set on the web container, the worker can read it from `inbox/dashboard-url.json`. The worker's own environment setting takes precedence. [Email alerts](../README.md#diagnostics-and-email) use the existing dashboard sign-in and work with MCP disabled.

### Review approvals and webhooks

Enable [automatic PR reviews](../README.md#automatic-pr-reviews) in the worker TOML. Protect the dashboard with Nori authentication or set `ARONDIR_ADMIN_PASSWORD`. Anyone with dashboard access can authorize public reviews within the worker's `allowed_repos`. The **Tasks → Reviews** tab at `/reviews` reads `public-state/reviews.json` and sends decisions through `inbox/reviews/`. Consent, delayed reviews and pending GitHub writes persist in the worker's private `review-watch.json`.

Polling works without exposing a webhook. To wake the worker promptly for review requests and discussion, follow these steps.

1. Generate a dedicated secret and configure `ARONDIR_REVIEW_WEBHOOK_SECRET` on the service. Redeploy with the updated [deployment script](nori-deploy.sh) to pass that secret to the web container. Leave the variable unset to disable the endpoint.
2. Route only `POST /hooks/github` to the web container through a GitHub-reachable HTTPS endpoint. Exempt that path from browser login while protecting all dashboard pages. Preserve the raw body and the `X-GitHub-Event` and `X-Hub-Signature-256` headers. A private tailnet address alone cannot receive public GitHub deliveries.
3. Configure the GitHub repository or organization webhook with the same secret and `application/json`. Select **Pull requests**, **Issue comments**, **Pull request reviews** and **Pull request review comments**. Check that the signed ping succeeds.

The web endpoint [verifies GitHub's signature](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries), drops repositories outside `meta/allowed-repos.json` (`HTTP 204`) before consuming rate-limit or backlog budget, and writes only the repository and PR number to `inbox/review-events/`. It rejects bodies over 2 MiB (HTTP 413) or taking longer than 30 seconds to read (HTTP 408).

Repeated deliveries for an already queued PR coalesce. Each web process admits up to 60 new wakeups per rolling minute. The endpoint returns HTTP 429 with `Retry-After: 60` when this limit is reached, when 256 hints are pending across repositories or when the queue lock is busy. Dashboard decisions bypass webhook limits. The worker fetches live data and verifies permission. Periodic scans remain active for missed or rejected deliveries.

### Autoresearch UI and JSON API

The **Tasks → Autoresearch** tab provides server-rendered HTML views (`GET /autoresearch`, `POST /autoresearch/new`, `GET /autoresearch/<job_id>`, `POST /autoresearch/<job_id>/cancel`, `POST /autoresearch/<job_id>/retry`) with strict CSP (`default-src 'none'`), inline SVG metric charts, sanitized diagnostic tails and `.auto/prompt.md` playbooks, CSRF tokens, and same-origin enforcement. Interactive pages allow the bundled refresh script by its SHA-256 hash. Preserve the dashboard’s CSP response headers and the `X-Arondir-Refresh` request header through any reverse proxy. For automation behind Nori's authentication proxy (or authenticated admin sessions), the web container also exposes a secret-free JSON API:

- `GET /api/autoresearch/jobs` — list queued/active/completed jobs and operator metadata from `meta/allowed-repos.json`.
- `POST /api/autoresearch/jobs` — enqueue `inbox/job-<job_id>.json` (`Content-Type: application/json`, 64 KiB body limit, same-origin check when `Origin` is sent, validated against `allowed_repos` and configured limits; returns `201`).
- `GET /api/autoresearch/jobs/<job_id>` — full job snapshot, sanitized diagnostics, and experiment history (without exposing private `retry_spec` or commands).
- `POST /api/autoresearch/jobs/<job_id>/cancel` — write `inbox/cancel-<job_id>.json` (`Content-Type: application/json`; returns `202`).
- `POST /api/autoresearch/jobs/<job_id>/retry` — re-enqueue an inbox-submitted terminal job from its stored `retry_spec` (`Content-Type: application/json`; returns `201`).

### Exposing MCP over Tailscale

To enable remote Streamable HTTP MCP (`/mcp`) and OAuth 2.1 (`/authorize`, `/token`, `/.well-known/*`) alongside the dashboard:

1. In Nori's **Publish HTTP port** settings, **disable Nori's "Require authentication"** browser cookie gate on the published port so machine-to-machine OAuth metadata, dynamic client registration, token exchange, and `/mcp` Bearer requests are not redirected to a Nori login page.
2. In Nori's service environment, set:
   - `ARONDIR_MCP_ENABLED=true`
   - `ARONDIR_MCP_PUBLIC_URL=https://<your-host>.<tailnet>.ts.net` (the public Tailscale HTTPS URL without a trailing path, used for OAuth metadata and redirect URIs)
   - `ARONDIR_ADMIN_PASSWORD=<strong-password>` (recommended when Nori browser authentication is disabled — protects `/`, `/runs/*`, `/oauth/consent`, and `/mcp/sessions` with an HttpOnly login cookie while leaving `/healthz` open for deploy probes and `/mcp` protected by scoped Bearer tokens)
3. Enable `[mcp]` settings in `config.toml` (for example `enabled = true`, `allow_auto_merge = false`, `allow_pr_maintenance = true`, `max_scopes`, and `monitor_interval_seconds`).
4. Manage headless tokens and active OAuth sessions under **Settings → MCP Sessions** (`/mcp/sessions`) or via the worker CLI (without holding `worker.lock`):
   - `docker exec <service> arondir mcp-token create --label claude --scopes jobs:read,jobs:submit,jobs:steer`
   - `docker exec <service> arondir mcp-token list`
   - `docker exec <service> arondir mcp-token revoke <session-id>`
5. For local `stdio` MCP access without HTTP, run `arondir mcp` (defaults to `jobs:read,jobs:submit,jobs:steer`, excluding `jobs:merge` unless explicitly requested with `--scopes` and allowed by `mcp.allow_auto_merge`).

To migrate from the former separate dashboard service, pause automatic updates on that service and release its published port. Enable publishing on the worker and deploy the combined script. Confirm `/healthz` and run history on the assigned port before removing the old dashboard service. Keep the existing worker service name and state volume.
