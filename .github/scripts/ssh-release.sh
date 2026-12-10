#!/usr/bin/env bash
set -euo pipefail

mode=${1:-}
[[ "$mode" == prepare || "$mode" == deploy ]] || exit 2
[[ "$GITHUB_SHA" =~ ^[0-9a-f]{40}$ ]] || exit 2
[[ "$IMAGE_DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]] || exit 2
[[ "$GITHUB_ACTOR" =~ ^[a-zA-Z0-9_-]+(\[bot\])?$ ]] || exit 2
[[ "$DEPLOY_SSH_HOST" =~ ^[a-zA-Z0-9][a-zA-Z0-9.:-]*$ ]] || exit 2
[[ "$DEPLOY_SSH_PORT" =~ ^[0-9]{1,5}$ ]] || exit 2
[[ "$DEPLOY_SSH_USER" =~ ^[a-zA-Z_][a-zA-Z0-9_-]*$ ]] || exit 2
[[ -n "$DEPLOY_SSH_PRIVATE_KEY" && -n "$DEPLOY_SSH_KNOWN_HOSTS" && -n "$GHCR_TOKEN" ]] || exit 2

umask 077
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
printf '%s\n' "$DEPLOY_SSH_PRIVATE_KEY" > "$work/key"
printf '%s\n' "$DEPLOY_SSH_KNOWN_HOSTS" > "$work/known_hosts"
printf '%s\n' "$GHCR_TOKEN" | ssh -T \
  -i "$work/key" -p "$DEPLOY_SSH_PORT" \
  -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes \
  -o UserKnownHostsFile="$work/known_hosts" -o ConnectTimeout=20 \
  -o ServerAliveInterval=15 -o ServerAliveCountMax=4 \
  "$DEPLOY_SSH_USER@$DEPLOY_SSH_HOST" \
  "$mode $GITHUB_SHA $IMAGE_DIGEST $GITHUB_ACTOR"
