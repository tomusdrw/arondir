#!/usr/bin/env bash
set -euo pipefail

: "${SERVICE:?Nori service name is required}" "${TARGET_IMAGE:?Nori image digest is required}"
: "${ENV_FILE:?Nori service environment is required}" "${ARONDIR_CONFIG_PATH:?Set a host config path}"
[[ "$TARGET_IMAGE" == *@sha256:* ]] || { echo "Expected Nori's digest-pinned image" >&2; exit 2; }

profile=${ARONDIR_SECCOMP_PROFILE:-/config/arondir-seccomp.json}
if [[ -z "${ARONDIR_SECCOMP_PROFILE:-}" && ! -e "$profile" && ! -L "$profile" ]]; then
  echo "Warning: $profile is absent. The worker will run with seccomp=unconfined." >&2
  profile=unconfined
fi
if [[ "$profile" == /config/* && ! -f "$profile" ]]; then
  echo "Missing seccomp profile at $profile." >&2
  exit 1
fi

engine=(docker)
flags=()
podman_mode=false
podman_remote=${ARONDIR_PODMAN_REMOTE:-/config/podman-remote}
engine_mode=${ARONDIR_CONTAINER_ENGINE:-auto}
url=${DOCKER_HOST:-unix:///var/run/docker.sock}

case "$engine_mode" in
  docker)
    ;;
  podman)
    [[ "$url" == unix://* ]] || { echo "Podman mode requires a local Unix socket." >&2; exit 1; }
    [[ -x "$podman_remote" ]] || { echo "Missing executable podman-remote at $podman_remote." >&2; exit 1; }
    [[ $("$podman_remote" --url "$url" info --format '{{.Host.Security.Rootless}}') == true ]] ||
      { echo "Podman mode requires a rootless Podman service." >&2; exit 1; }
    podman_mode=true
    ;;
  auto)
    if [[ "$url" == unix://* && -x "$podman_remote" ]] &&
      [[ $("$podman_remote" --url "$url" info --format '{{.Host.Security.Rootless}}' 2>/dev/null || true) == true ]]; then
      podman_mode=true
    fi
    ;;
  *)
    echo "ARONDIR_CONTAINER_ENGINE must be auto, docker, or podman." >&2
    exit 2
    ;;
esac

if [[ "$podman_mode" == true ]]; then
  # Docker CLI rejects --userns=keep-id before contacting the engine.
  # Use the native remote client on the same socket Nori already manages.
  engine=("$podman_remote" --url "$url")
  flags=(--pull=never "--userns=keep-id:uid=10001,gid=10001" --user=10001:10001)
  if [[ "$profile" == /config/* ]]; then
    # Podman resolves seccomp profiles on the daemon host.
    config_source=$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/config"}}{{.Source}}{{end}}{{end}}' "$HOSTNAME")
    [[ -n "$config_source" ]] || { echo "Missing host /config mount source for seccomp profile." >&2; exit 1; }
    profile="$config_source/${profile#/config/}"
  fi
fi

docker pull "$TARGET_IMAGE"
docker volume create "${SERVICE}-state" >/dev/null
options=(
  --network host --cap-drop ALL --security-opt no-new-privileges
  --security-opt "seccomp=$profile" --security-opt systempaths=unconfined
  --mount "type=bind,source=$ARONDIR_CONFIG_PATH,target=/etc/arondir/config.toml,readonly"
  --mount "type=volume,source=${SERVICE}-state,target=/var/lib/arondir"
  --env-file "$ENV_FILE"
)
if [[ -n "${ARONDIR_APPARMOR_PROFILE:-}" ]]; then
  options+=(--security-opt "apparmor=$ARONDIR_APPARMOR_PROFILE")
fi

# Verify the new image, mounts and sandbox before stopping the current worker.
"${engine[@]}" run --rm "${flags[@]}" "${options[@]}" "$TARGET_IMAGE" preflight

dashboard_name="${SERVICE}-dashboard"
old_dashboard=
new_dashboard=
if docker container inspect "$dashboard_name" >/dev/null 2>&1; then
  owner=$(docker inspect --format '{{ index .Config.Labels "nori.service" }}' "$dashboard_name")
  [[ "$owner" == "$SERVICE" ]] || { echo "Dashboard name belongs to another service" >&2; exit 1; }
  old_dashboard=$(docker inspect --format '{{.Id}}' "$dashboard_name")
fi

previous=
previous_running=false
if docker container inspect "$SERVICE" >/dev/null 2>&1; then
  owner=$(docker inspect --format '{{ index .Config.Labels "nori.service" }}' "$SERVICE")
  [[ "$owner" == "$SERVICE" ]] || { echo "Container name belongs to another service" >&2; exit 1; }
  previous_running=$(docker inspect --format '{{.State.Running}}' "$SERVICE")
  previous=$(docker inspect --format '{{.Id}}' "$SERVICE")
fi

# Create with all final mounts and options while the current worker is running.
candidate=$("${engine[@]}" create "${flags[@]}" --label "nori.service=$SERVICE" --restart unless-stopped \
  "${options[@]}" "$TARGET_IMAGE")

restore() {
  local result=$?
  trap - EXIT
  if [[ -n "$new_dashboard" ]]; then docker rm -f "$new_dashboard" >/dev/null 2>&1 || true; fi
  if [[ -n "$old_dashboard" ]]; then docker rename "$old_dashboard" "$dashboard_name" 2>/dev/null || true; fi
  docker rm -f "$candidate" >/dev/null 2>&1 || true
  if [[ -n "$previous" ]]; then
    docker rename "$previous" "$SERVICE" 2>/dev/null || true
    if [[ "$previous_running" == true ]]; then
      docker start "$previous" >/dev/null 2>&1 || true
    fi
  fi
  exit "$result"
}
trap restore EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [[ -n "${NORI_PUBLISH_NETWORK:-}" ]]; then
  port=${NORI_PUBLISH_TARGET_PORT:?Missing dashboard container port}
  # On a fresh volume the worker may not have emitted its first trace yet.
  "${engine[@]}" run --rm "${flags[@]}" --network none --cap-drop ALL \
    --mount "type=volume,source=${SERVICE}-state,target=/state" --entrypoint python "$TARGET_IMAGE" \
    -c 'from pathlib import Path
for name in ("logs", "inbox", "public-state", "mcp-auth", "autoresearch-state", "meta", "config-editor"):
    p = Path("/state") / name
    p.mkdir(mode=0o700, exist_ok=True)
    p.chmod(0o700)'
  dashboard_env=()
  if [[ -n "${ARONDIR_REVIEW_WEBHOOK_SECRET:-}" ]]; then
    dashboard_env+=(-e ARONDIR_REVIEW_WEBHOOK_SECRET)
  fi
  if [[ -n "${ARONDIR_MCP_ENABLED:-}" ]]; then
    dashboard_env+=(-e "ARONDIR_MCP_ENABLED=$ARONDIR_MCP_ENABLED")
  fi
  if [[ -n "${ARONDIR_MCP_PUBLIC_URL:-}" ]]; then
    dashboard_env+=(-e "ARONDIR_MCP_PUBLIC_URL=$ARONDIR_MCP_PUBLIC_URL")
  fi
  if [[ -n "${ARONDIR_ADMIN_PASSWORD:-}" ]]; then
    dashboard_env+=(-e ARONDIR_ADMIN_PASSWORD)
  fi
  if [[ "${ARONDIR_CONFIG_SYNC:-}" == 1 ]]; then
    if [[ -z "${ARONDIR_ADMIN_PASSWORD:-}" ]]; then
      [[ "${ARONDIR_CONFIG_TRUST_PROXY:-}" == 1 ]] || {
        echo "Config requires ARONDIR_ADMIN_PASSWORD or an authenticated proxy with ARONDIR_CONFIG_TRUST_PROXY=1." >&2
        exit 1
      }
      dashboard_env+=(-e ARONDIR_CONFIG_TRUST_PROXY=1)
    fi
    dashboard_env+=(
      -e ARONDIR_CONFIG_SOCKET=/var/lib/arondir-web/config-editor/worker.sock
      --mount "type=volume,source=${SERVICE}-state,target=/var/lib/arondir-web/config-editor,volume-subpath=config-editor,readonly"
    )
  fi
  new_dashboard=$("${engine[@]}" run -d "${flags[@]}" --name "${dashboard_name}-candidate" \
    --label "nori.service=$SERVICE" --label nori.role=app --restart unless-stopped \
    --network "$NORI_PUBLISH_NETWORK" --cap-drop ALL --read-only --security-opt no-new-privileges \
    ${dashboard_env[@]+"${dashboard_env[@]}"} \
    --mount "type=volume,source=${SERVICE}-state,target=/var/lib/arondir-web/logs,volume-subpath=logs,readonly" \
    --mount "type=volume,source=${SERVICE}-state,target=/var/lib/arondir-web/public-state,volume-subpath=public-state,readonly" \
    --mount "type=volume,source=${SERVICE}-state,target=/var/lib/arondir-web/autoresearch-state,volume-subpath=autoresearch-state,readonly" \
    --mount "type=volume,source=${SERVICE}-state,target=/var/lib/arondir-web/meta,volume-subpath=meta,readonly" \
    --mount "type=volume,source=${SERVICE}-state,target=/var/lib/arondir-web/inbox,volume-subpath=inbox" \
    --mount "type=volume,source=${SERVICE}-state,target=/var/lib/arondir-web/mcp-auth,volume-subpath=mcp-auth" \
    --entrypoint python "$TARGET_IMAGE" -m arondir.web \
    --logs /var/lib/arondir-web/logs --public-state /var/lib/arondir-web/public-state \
    --state /var/lib/arondir-web/autoresearch-state --meta /var/lib/arondir-web/meta \
    --inbox /var/lib/arondir-web/inbox --mcp-auth /var/lib/arondir-web/mcp-auth \
    --bind 0.0.0.0 --port "$port")
  docker exec "$new_dashboard" python -c '
import json, sys, time, urllib.request
for attempt in range(10):
    try:
        with urllib.request.urlopen("http://127.0.0.1:" + sys.argv[1] + "/healthz", timeout=3) as response:
            payload = json.loads(response.read().decode("utf-8"))
            assert payload.get("ok") is True
        break
    except (OSError, ValueError):
        if attempt == 9: raise
        time.sleep(1)
' "$port"
fi

if [[ -n "$previous" ]]; then
  docker stop --time 60 "$previous" >/dev/null
  docker rename "$previous" "${SERVICE}-previous-${previous:0:12}"
fi
docker rename "$candidate" "$SERVICE"
docker start "$candidate" >/dev/null

# Confirm the candidate survives startup preflight and stays running.
ready=false
for _ in 1 2 3; do
  sleep 1
  state=$(docker inspect --format '{{.State.Running}} {{.RestartCount}}' "$candidate" 2>/dev/null || echo "false 1")
  if [[ "$state" != "true 0" ]]; then
    echo "The candidate failed to stay running after startup ($state)." >&2
    exit 1
  fi
  ready=true
done
if [[ "$ready" != true ]]; then
  echo "The candidate did not become ready." >&2
  exit 1
fi

if [[ -n "$old_dashboard" ]]; then docker rename "$old_dashboard" "${dashboard_name}-rollback"; fi
if [[ -n "$new_dashboard" ]]; then docker rename "$new_dashboard" "$dashboard_name"; fi
trap - EXIT INT TERM
if [[ -n "$old_dashboard" ]]; then docker rm -f "$old_dashboard" >/dev/null; fi
if [[ -n "$previous" ]]; then
  docker rm "$previous" >/dev/null
fi
