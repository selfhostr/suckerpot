#!/bin/sh
# Validates the node role of a split node (SUCKERPOT_ROLE, M39, docs/dev/design/m39.md), from the
# environment or .env. Prints variable NAMES only, never values. Exit 0 when the settings agree.
#   - SUCKERPOT_ROLE is all (default), core or sensors; core and sensors run on Docker only;
#   - COMPOSE_FILE lists exactly the overlay of the role (none for all), and never both;
#   - core: a full install, without the remote-sensors profile; SENSORS_LINK_BIND is one IPv4 address (not 0.0.0.0, not loopback),
#     SENSORS_LINK_PORT a port that is not the dashboard or admin SSH port, and the TLS material
#     of scripts/split.sh link-init is present;
#   - sensors: no participant overlay, COMPOSE_PROFILES empty, SENSORS_LINK_HOST an IPv4 address,
#     SENSORS_LINK_PORT a port, SENSORS_LINK_CA present.
set -eu

cd "$(dirname "$0")/.."

get() {
  eval "val=\${$1:-}"
  if [ -z "$val" ] && [ -f .env ]; then
    val=$(sed -n "s/^$1=//p" .env | tail -n 1 | tr -d "\"' \r")
  fi
  printf '%s' "${val:-$2}"
}

fail=0
err() { echo "check-role: $*" >&2; fail=1; }

# A dotted IPv4 address whose first octet is usable as a unicast host address.
usable_ipv4() {
  printf '%s' "$1" | grep -Eq '^([0-9]{1,3}\.){3}[0-9]{1,3}$' || return 1
  old_ifs=$IFS
  IFS=.
  # shellcheck disable=SC2086 # split on dots on purpose
  set -- $1
  IFS=$old_ifs
  for o in "$@"; do
    case $o in 0?*) return 1 ;; esac
    [ "$o" -le 255 ] || return 1
  done
  [ "$1" -ne 0 ] && [ "$1" -ne 127 ] && [ "$1" -lt 224 ]
}

valid_port() {
  case $1 in '' | *[!0-9]* | 0*) return 1 ;; esac
  [ "$1" -ge 1 ] && [ "$1" -le 65535 ]
}

role=$(get SUCKERPOT_ROLE all)
files=":$(get COMPOSE_FILE docker-compose.yml):"
has() { case $files in *":$1:"*) return 0 ;; *) return 1 ;; esac; }

if [ "$role" != all ] && { has docker-compose.podman.yml || [ "$(get SUCKERPOT_ENGINE docker)" = podman ]; }; then
  err "a split node runs on Docker only (SUCKERPOT_ENGINE=docker)"
fi

case $role in
  all)
    has docker-compose.core.yml && err "COMPOSE_FILE lists docker-compose.core.yml but SUCKERPOT_ROLE is all (./scripts/split.sh role all)"
    has docker-compose.sensors.yml && err "COMPOSE_FILE lists docker-compose.sensors.yml but SUCKERPOT_ROLE is all (./scripts/split.sh role all)"
    ;;
  core)
    has docker-compose.core.yml || err "SUCKERPOT_ROLE=core needs docker-compose.core.yml in COMPOSE_FILE (./scripts/split.sh role core)"
    has docker-compose.sensors.yml && err "COMPOSE_FILE must not list docker-compose.sensors.yml on the core"
    [ "$(get SUCKERPOT_STACK_MODE full)" = full ] || err "a split node is a full install (SUCKERPOT_STACK_MODE=full)"
    # remote-sensors is the profile that keeps the sensors off the core: set, it would start them
    # here (and their images would skip the image check, which leaves sensor images out on a core).
    case ",$(get COMPOSE_PROFILES "")," in
      *,remote-sensors,*) err "COMPOSE_PROFILES must not list remote-sensors on the core (the sensors run on the sensors host)" ;;
    esac
    bind=$(get SENSORS_LINK_BIND "")
    usable_ipv4 "$bind" || err "SENSORS_LINK_BIND must be the core's tunnel address, one IPv4 address (not 0.0.0.0, not loopback)"
    port=$(get SENSORS_LINK_PORT 6379)
    if ! valid_port "$port"; then
      err "SENSORS_LINK_PORT is not a port number"
    else
      [ "$port" != "$(get DASHBOARD_PORT 8443)" ] || err "SENSORS_LINK_PORT and DASHBOARD_PORT must differ"
      [ "$port" != "$(get ADMIN_SSH_PORT "")" ] || err "SENSORS_LINK_PORT must not be the admin SSH port (ADMIN_SSH_PORT)"
    fi
    for v in SENSORS_LINK_TLS_CERT SENSORS_LINK_TLS_KEY SENSORS_LINK_CA; do
      [ -n "$(get "$v" "")" ] || err "$v is missing: run ./scripts/split.sh link-init"
    done
    ;;
  sensors)
    has docker-compose.sensors.yml || err "SUCKERPOT_ROLE=sensors needs docker-compose.sensors.yml in COMPOSE_FILE (./scripts/split.sh import FILE)"
    has docker-compose.core.yml && err "COMPOSE_FILE must not list docker-compose.core.yml on a sensors host"
    has docker-compose.participant.yml && err "COMPOSE_FILE must not list docker-compose.participant.yml on a sensors host"
    [ -z "$(get COMPOSE_PROFILES "")" ] || err "COMPOSE_PROFILES must be empty on a sensors host (no vpn, hubproxy or collector there)"
    usable_ipv4 "$(get SENSORS_LINK_HOST "")" || err "SENSORS_LINK_HOST must be the core's tunnel address, one IPv4 address"
    valid_port "$(get SENSORS_LINK_PORT 6379)" || err "SENSORS_LINK_PORT is not a port number"
    [ -n "$(get SENSORS_LINK_CA "")" ] || err "SENSORS_LINK_CA is missing: import the file the core exported (./scripts/split.sh import FILE)"
    ;;
  *) err "SUCKERPOT_ROLE must be all, core or sensors" ;;
esac

[ "$fail" -eq 0 ] && [ "$role" != all ] && echo "check-role: ok ($role)"
exit "$fail"
