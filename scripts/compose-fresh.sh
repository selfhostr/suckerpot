#!/usr/bin/env bash
# Runs docker compose with the settings of .env as they are NOW. `just` exports the values .env
# had when the recipe started, and those beat the file; a recipe that changed .env (just set,
# just sensors) uses this wrapper for the compose call that follows, so the change takes effect.
#
#   scripts/compose-fresh.sh up -d --wait
set -euo pipefail

cd "$(dirname "$0")/.."
# shellcheck source=scripts/lib/env.sh
. scripts/lib/env.sh

env_drop_loaded
if [ "${1:-}" = up ] && ! engine_ready; then
  echo "compose-fresh: $ENGINE_UNREADY_MSG" >&2
  exit 1
fi
# Podman: the networks, and the host firewall check (scripts/ensure-networks.sh). Docker: nothing.
if [ "${1:-}" = up ]; then
  engine_prepare_networks || exit 1
fi
# A sensor switched off (SENSOR_<NAME>=0) gets deploy.replicas 0, but compose does not reliably
# remove a container that is already running. Remove it explicitly before `up`.
if [ "${1:-}" = up ]; then
  for s in "${SENSORS[@]}"; do
    if [ "$(env_get "SENSOR_${s^^}" 1)" = 0 ]; then
      dc rm -sf "sensor-$s" > /dev/null
    fi
  done
fi
# Images mode runs only images that the installer or updater verified: never build or pull here.
if [ "$(env_get SUCKERPOT_INSTALL_MODE source)" = images ] && [ "${1:-}" = up ]; then
  shift
  # On failure, says why: containers killed for lack of memory, images missing, or where to look.
  # shellcheck source=scripts/lib/upcheck.sh
  . scripts/lib/upcheck.sh
  up_with_hint images --no-build --pull never "$@" || exit 1
  exit 0
fi
if [ "$ENGINE_ID" = podman ] && [ "${1:-}" = up ]; then
  shift
  engine_stack_up "$@"
  exit
fi
exec "${ENGINE_DC[@]}" "$@"
