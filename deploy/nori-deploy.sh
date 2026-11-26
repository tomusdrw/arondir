#!/usr/bin/env bash
set -euo pipefail
: "${SERVICE:?Nori service name is required}" "${TARGET_IMAGE:?Nori image digest is required}"
: "${ENV_FILE:?Nori service environment is required}" "${ARONDIR_CONFIG_PATH:?Set a Docker host config path}"
[[ "$TARGET_IMAGE" == *@sha256:* ]] || { echo "Expected Nori's digest-pinned image" >&2; exit 2; }

docker pull "$TARGET_IMAGE"
docker volume create "${SERVICE}-state" >/dev/null
options=(
  --network host --cap-drop ALL --security-opt no-new-privileges
  --security-opt seccomp=unconfined --security-opt systempaths=unconfined
  --mount "type=bind,source=$ARONDIR_CONFIG_PATH,target=/etc/arondir/config.toml,readonly"
  --mount "type=volume,source=${SERVICE}-state,target=/var/lib/arondir"
  --env-file "$ENV_FILE"
)
if [[ -n "${ARONDIR_APPARMOR_PROFILE:-}" ]]; then
  options+=(--security-opt "apparmor=$ARONDIR_APPARMOR_PROFILE")
fi
# Verify the new image, mounts and sandbox before stopping the current worker.
docker run --rm "${options[@]}" "$TARGET_IMAGE" preflight
if docker container inspect "$SERVICE" >/dev/null 2>&1; then
  owner=$(docker inspect --format '{{ index .Config.Labels "nori.service" }}' "$SERVICE")
  [[ "$owner" == "$SERVICE" ]] || { echo "Container name belongs to another service" >&2; exit 1; }
  docker stop --time 30 "$SERVICE" >/dev/null
  docker rm "$SERVICE" >/dev/null
fi
docker run -d --restart unless-stopped --name "$SERVICE" --label "nori.service=$SERVICE" \
  "${options[@]}" "$TARGET_IMAGE"
