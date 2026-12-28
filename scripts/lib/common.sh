#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
OPERATIONS_ROOT="${OPERATIONS_ROOT:-"$(cd -- "$script_dir/../.." && pwd)"}"
SAGO_CLOUD_ROOT="${SAGO_CLOUD_ROOT:-"$(cd -- "$OPERATIONS_ROOT/.." && pwd)"}"
SECRETS_ROOT="${SECRETS_ROOT:-"$SAGO_CLOUD_ROOT/secrets"}"
BACKUPS_ROOT="${BACKUPS_ROOT:-"$SAGO_CLOUD_ROOT/backups"}"
STATE_ROOT="${STATE_ROOT:-"$SAGO_CLOUD_ROOT/state"}"
EDGE_NETWORK_NAME="${EDGE_NETWORK_NAME:-sago_cloud_edge}"
DATA_NETWORK_NAME="${DATA_NETWORK_NAME:-sago_cloud_data}"
NETWORK_NAMES=("$EDGE_NETWORK_NAME" "$DATA_NETWORK_NAME")
STACKS=(bot-core obi minisago-worker sago-media-api edge)
VOLUME_NAMES=(
  sago_cloud_caddy-data
  sago_cloud_caddy-config
  sago_cloud_bot-core-state
  sago_cloud_obi-data
  sago_cloud_obi-config
  sago_cloud_minisago-codex
  sago_cloud_minisago-github
  sago_cloud_minisago-state
  sago_cloud_minisago-workspace
  sago_cloud_t3-state
  sago_cloud_t3-workspace
)

export OPERATIONS_ROOT SAGO_CLOUD_ROOT SECRETS_ROOT BACKUPS_ROOT STATE_ROOT
export EDGE_NETWORK_NAME DATA_NETWORK_NAME

SUDO=()
if (( EUID != 0 )); then
  SUDO=(sudo -n)
fi

if docker info >/dev/null 2>&1; then
  DOCKER=(docker)
else
  DOCKER=(sudo -n docker)
fi

stack_file() {
  case "$1" in
    edge) printf '%s/edge/compose.yaml\n' "$OPERATIONS_ROOT" ;;
    *) printf '%s/services/%s/compose.yaml\n' "$OPERATIONS_ROOT" "$1" ;;
  esac
}

compose() {
  local stack="$1"
  shift
  "${DOCKER[@]}" compose -f "$(stack_file "$stack")" "$@"
}

ensure_docker_networks() {
  local network_name

  for network_name in "${NETWORK_NAMES[@]}"; do
    if ! "${DOCKER[@]}" network inspect "$network_name" >/dev/null 2>&1; then
      "${DOCKER[@]}" network create "$network_name" >/dev/null
    fi
  done
}

ensure_docker_volumes() {
  local volume_name

  for volume_name in "${VOLUME_NAMES[@]}"; do
    if ! "${DOCKER[@]}" volume inspect "$volume_name" >/dev/null 2>&1; then
      "${DOCKER[@]}" volume create "$volume_name" >/dev/null
    fi
  done
}

compose_pull() {
  compose "$1" pull
}

compose_up() {
  local stack="$1"
  case "$stack" in
    sago-media-api | edge) require_media_mount ;;
  esac
  ensure_docker_networks
  ensure_docker_volumes
  compose "$stack" up -d --remove-orphans "${@:2}"
  "${DOCKER[@]}" image prune --force --filter dangling=true >/dev/null
}

require_media_mount() {
  local media_root="${MEDIA_ROOT:-/srv/sago-media}"
  local mounted_source

  mounted_source="$(findmnt -rn -o SOURCE --mountpoint "$media_root")" || {
    printf '%s must be a dedicated mount; run scripts/install-sago-media-storage first.\n' \
      "$media_root" >&2
    return 1
  }

  case "$mounted_source" in
    /dev/loop*) ;;
    *)
      printf '%s must be backed by its bounded loop filesystem, not %s.\n' \
        "$media_root" "$mounted_source" >&2
      return 1
      ;;
  esac
}
