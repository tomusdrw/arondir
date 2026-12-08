#!/usr/bin/env bash
set -euo pipefail
: "${SERVICE:?}" "${TARGET_IMAGE:?}" "${NORI_PUBLISH_NETWORK:?Enable Nori port publishing}"
: "${NORI_PUBLISH_TARGET_PORT:?}" "${ARONDIR_STATE_VOLUME:?Set the existing worker state volume name}"
[[ "$TARGET_IMAGE" == *@sha256:* ]] || exit 2
docker volume inspect "$ARONDIR_STATE_VOLUME" >/dev/null
docker pull "$TARGET_IMAGE"
engine=(docker)
remote=${ARONDIR_PODMAN_REMOTE:-/config/podman-remote}
socket=${DOCKER_HOST:-unix:///var/run/docker.sock}
user_flags=()
if [[ -x "$remote" ]] && [[ $("$remote" --url "$socket" info --format '{{.Host.Security.Rootless}}' 2>/dev/null) == true ]]; then
  engine=("$remote" --url "$socket")
  user_flags=(--userns=keep-id:uid=10001,gid=10001 --user=10001:10001)
fi
options=("${user_flags[@]}" --network "$NORI_PUBLISH_NETWORK" --cap-drop ALL --read-only --security-opt no-new-privileges
  --mount "type=volume,source=$ARONDIR_STATE_VOLUME,target=/logs,volume-subpath=logs,readonly"
  --entrypoint python)
# Exercise the exact image and permissions before replacing the running dashboard.
"${engine[@]}" run --rm "${options[@]}" "$TARGET_IMAGE" -c 'from pathlib import Path; from arondir.dashboard import render; assert render(Path("/logs"), "/")'
if docker container inspect "$SERVICE" >/dev/null 2>&1; then
  owner=$(docker inspect --format '{{ index .Config.Labels "nori.service" }}' "$SERVICE")
  [[ "$owner" == "$SERVICE" ]] || exit 1
  docker rm -f "$SERVICE" >/dev/null
fi
"${engine[@]}" run -d --name "$SERVICE" --label "nori.service=$SERVICE" --restart unless-stopped \
  "${options[@]}" "$TARGET_IMAGE" -m arondir.dashboard --logs /logs --bind 0.0.0.0 --port "$NORI_PUBLISH_TARGET_PORT"
