#!/usr/bin/env bash
# Split a node across two hosts (M39, docs/dev/design/m39.md, docs/deployment.md "Split across two
# hosts"): a core (database, Valkey, ingest, dashboard, backups, VPN) and a sensors host (the
# sensors only), joined by a WireGuard tunnel that the operating system manages.
#
#   scripts/split.sh role core --bind IP [--port N]   this host becomes the core; IP is its tunnel
#                                                     address (Valkey's TLS listener binds there only)
#   scripts/split.sh role all                         back to one host (the sensors run here again)
#   scripts/split.sh link-init [--force]              core: make the TLS certificate of the link
#   scripts/split.sh export FILE [--force]            core: write what the sensors host needs
#   scripts/split.sh import FILE                      sensors host: build .env from that file
#   scripts/split.sh traps-export FILE [--force]      core: copy its verified trap pack bundle to
#                                                     FILE and FILE.minisig (export does it too)
#   scripts/split.sh traps-import FILE [SIG]          sensors host: check that bundle and load it
#                                                     into the web sensor (also: just trap-import)
#   scripts/split.sh show                             the role and the link settings (no secret)
#
# Nothing here ever prints a secret: values go from .env to a file (mode 0600) and back, never to
# the terminal or a log. Each command says what to do next.
set -euo pipefail

cd "$(dirname "$0")/.."
# shellcheck source=scripts/lib/env.sh
. scripts/lib/env.sh

die() { echo "split: $*" >&2; exit 1; }
usage() { sed -n '2,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'; }

# Variables a sensors host may receive (besides REDIS_SENSOR_<NAME>_PASSWORD of enabled sensors).
LINK_VARS=(SUCKERPOT_ROLE SENSORS_LINK_HOST SENSORS_LINK_PORT SENSORS_LINK_CA)
NODE_VARS=(COMPOSE_PROJECT_NAME SUCKERPOT_VOLUME_PREFIX SUCKERPOT_INSTALL_MODE SUCKERPOT_IMAGE_PREFIX SUCKERPOT_VERSION)
# Never exported, whatever a sensor block of the compose file references.
SECRET_NAME_RE='(PASSWORD|SECRET|_KEY|TOKEN|HASH)'
# Public values that look like secrets by name: the trap pack PUBLIC key (M37). The web sensor of the
# sensors host checks downloaded packs with it, so an override in the core's .env goes along.
PUBLIC_VARS=(TRAP_PACK_KEY)
# The trap pack bundle (M37) is at most 1 MiB, its minisign signature at most 1 KiB.
TRAP_MAX_BYTES=1048576
TRAP_MAX_SIG=1024

# The variables the sensor services of docker-compose.yml read (switches, ports, banners, limits),
# minus anything that looks like a secret and the build metadata.
sensor_settings() {
  awk '
    /^  sensor-[a-z]+:$/ { on = 1; next }
    /^  [a-z][a-z0-9_-]*:$/ { on = 0 }
    /^[a-z]/ { on = 0 }
    on { while (match($0, /\$\{[A-Z][A-Z0-9_]*/)) { print substr($0, RSTART + 2, RLENGTH - 2); $0 = substr($0, RSTART + RLENGTH) } }
  ' docker-compose.yml | grep -Ev "$SECRET_NAME_RE" | grep -Ev '^(SUCKERPOT_|COMPOSE_)' | sort -u
}

# Allowed names in an export file, one per line.
allowed_names() {
  printf '%s\n' "${LINK_VARS[@]}" "${NODE_VARS[@]}" "${PUBLIC_VARS[@]}"
  sensor_settings
  local s
  for s in "${SENSORS[@]}"; do sensor_password_var "$s"; echo; done
}

sensor_password_var() { printf 'REDIS_SENSOR_%s_PASSWORD' "$(printf %s "$1" | tr '[:lower:]' '[:upper:]')"; }

valid_ipv4() {
  local IFS=. o
  [[ $1 =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || return 1
  # shellcheck disable=SC2086 # split on dots on purpose
  set -- $1
  for o in "$@"; do [[ $o =~ ^(0|[1-9][0-9]*)$ ]] && ((o <= 255)) || return 1; done
  ((10#$1 != 0 && 10#$1 != 127 && 10#$1 < 224))
}

# A minisign PUBLIC key: "RW" and base64 of 42 bytes starting with "Ed" (algorithm), then the key id
# and the Ed25519 key. A secret key line also starts with "RW", but is far longer: it is refused.
valid_pack_pubkey() {
  local raw
  [[ $1 =~ ^RW[A-Za-z0-9+/]{54}$ ]] || return 1
  raw=$(printf '%s' "$1" | base64 -d 2> /dev/null | od -An -c -N 2 | tr -d ' \n') || return 1
  [ "$raw" = Ed ] && [ "$(printf '%s' "$1" | base64 -d 2> /dev/null | wc -c)" -eq 42 ]
}

need_env() { [ -f .env ] || die ".env not found: SuckerPot is not installed in this folder"; }

# Rewrites COMPOSE_FILE without either role overlay, then adds the one of ROLE (if any).
set_compose_file() {
  local cf overlay
  cf=$(env_get COMPOSE_FILE docker-compose.yml)
  cf=":$cf:"
  cf=${cf//:docker-compose.core.yml:/:}
  cf=${cf//:docker-compose.sensors.yml:/:}
  cf=${cf#:}
  cf=${cf%:}
  [ -n "$cf" ] || cf=docker-compose.yml
  overlay=$(role_overlay "$1")
  [ -z "$overlay" ] || cf="$cf:$overlay"
  env_set_line .env COMPOSE_FILE "$cf"
}

# remove_service SERVICE: stops and removes the containers of SERVICE in this compose project,
# found by their labels (never by name). Succeeds only when it removed one. Data volumes stay.
remove_service() {
  local project ids
  project=$(env_get COMPOSE_PROJECT_NAME)
  [ -n "$project" ] || return 1
  command -v "${ENGINE_CTR[0]}" > /dev/null 2>&1 || return 1
  ids=$(ctr ps -aq --filter "label=com.docker.compose.project=$project" \
    --filter "label=com.docker.compose.service=$1" 2> /dev/null || true)
  [ -n "$ids" ] || return 1
  # shellcheck disable=SC2086 # one argument per container id
  ctr rm -f $ids > /dev/null 2>&1
}

# Compose leaves the containers of a service whose profile is no longer active running: remove the
# sensor containers of this project by their labels (their data volumes stay).
stop_local_sensors() {
  local s n=0
  for s in "${SENSORS[@]}"; do
    if remove_service "sensor-$s"; then n=$((n + 1)); fi
  done
  [ "$n" = 0 ] || echo "Stopped and removed $n sensor service(s) on this host (their data volumes are kept)."
}

# Back to one host: corelink exists only in docker-compose.core.yml, so `just up` without that
# overlay would leave it running, still published on the tunnel address and no longer filtered by
# the host firewall. Remove it by its labels, and its published network (nothing else uses it).
stop_core_link() {
  local project nets
  remove_service corelink || return 0
  echo "Stopped and removed the corelink relay (the link to the sensors host is closed)."
  project=$(env_get COMPOSE_PROJECT_NAME)
  nets=$(ctr network ls -q --filter "label=com.docker.compose.project=$project" \
    --filter "label=com.docker.compose.network=sensors-link" 2> /dev/null || true)
  # shellcheck disable=SC2086 # one argument per network id
  [ -z "$nets" ] || ctr network rm $nets > /dev/null 2>&1 || true
}

# need_value OPTION [VALUE]: an option that takes a value must have one.
need_value() { { [ "$#" -ge 2 ] && [ -n "$2" ] && [[ $2 != -* ]]; } || die "$1 needs a value"; }

# parse_file_force CMD ARGS...: "FILE [--force]" in either order, into the caller's file and force.
parse_file_force() {
  local cmd=$1
  shift
  file="" force=0
  while [ "$#" -gt 0 ]; do
    case $1 in
      --force) force=1 ;;
      -*) die "unknown argument: $1 (usage: split.sh $cmd FILE [--force])" ;;
      *) [ -z "$file" ] || die "usage: split.sh $cmd FILE [--force]"; file=$1 ;;
    esac
    shift
  done
  [ -n "$file" ] || die "usage: split.sh $cmd FILE [--force]"
}

cmd_role() {
  local role=${1:-} bind="" port=""
  [ -n "$role" ] || die "usage: split.sh role core --bind IP [--port N] | role all"
  shift
  while [ "$#" -gt 0 ]; do
    case $1 in
      --bind) need_value "$@"; bind=$2; shift 2 ;;
      --port) need_value "$@"; port=$2; shift 2 ;;
      *) die "unknown argument: $1" ;;
    esac
  done
  need_env
  case $role in
    core)
      [ "$(env_get SUCKERPOT_STACK_MODE full)" = full ] || die "a split node is a full install; this one is a participant (./scripts/install.sh --full first)"
      [ -n "$bind" ] || bind=$(env_get SENSORS_LINK_BIND)
      valid_ipv4 "$bind" || die "--bind must be this host's tunnel address, one IPv4 address (not 0.0.0.0, not loopback)"
      if [ -n "$port" ]; then
        [[ $port =~ ^[1-9][0-9]{0,4}$ ]] && ((port <= 65535)) || die "--port must be a port number"
        env_set_line .env SENSORS_LINK_PORT "$port"
      fi
      env_set_line .env SENSORS_LINK_BIND "$bind"
      env_set_line .env SUCKERPOT_ROLE core
      set_compose_file core
      stop_local_sensors
      echo "This host is now the core of a split node (SUCKERPOT_ROLE=core)."
      if [ -z "$(env_get SENSORS_LINK_TLS_CERT)" ]; then
        echo "Next: ./scripts/split.sh link-init, then just up, then ./scripts/split.sh export FILE."
      else
        echo "Next: just up (the sensors stop here), then ./scripts/split.sh export FILE."
      fi
      ;;
    all)
      [ "$(node_role)" != sensors ] || die "this is a sensors host: it has no database to run alone. Install a full node instead (./scripts/install.sh in a new folder)."
      env_set_line .env SUCKERPOT_ROLE all
      set_compose_file all
      stop_core_link
      echo "This host runs the whole node again (SUCKERPOT_ROLE=all). Next: just up."
      echo "Stop the sensors on the sensors host first (just down there), so one sensor never runs twice."
      ;;
    sensors) die "a sensors host is set up from the core's export: ./scripts/split.sh import FILE" ;;
    *) die "the role must be core or all" ;;
  esac
}

# The image of a service (redis, sensor-web...), as docker-compose.yml names it.
node_image() {
  local prefix version project
  project=$(env_get COMPOSE_PROJECT_NAME unset)
  prefix=$(env_get SUCKERPOT_IMAGE_PREFIX "local/$project")
  version=$(env_get SUCKERPOT_VERSION dev)
  engine_image "$prefix-$1:$version"
}
redis_image() { node_image redis; }

# ensure_redis_image IMAGE: link-init needs the node's Valkey image. On a fresh core it is not there
# yet, and `just up` cannot fetch it before the certificate exists (the core overlay needs it to
# render). Images mode: verify its signature and pull it by the verified digest (verify-images.sh
# --only redis, which does not render the stack). Source mode: build it from this checkout, with the
# base compose file only (the same image name, without the core overlay).
ensure_redis_image() {
  local image=$1 version
  ctr image inspect "$image" > /dev/null 2>&1 && return 0
  if [ "$(env_get SUCKERPOT_INSTALL_MODE source)" = images ]; then
    version=$(env_get SUCKERPOT_VERSION)
    [ -n "$version" ] || die "the Valkey image $image is not on this host, and SUCKERPOT_VERSION is not set in .env to fetch it"
    echo "The Valkey image is not on this host yet: verifying its signature and pulling it ($version)."
    bash scripts/verify-images.sh --pull --only redis "$version" ||
      die "the Valkey image $image could not be verified and pulled; nothing was changed"
  else
    echo "The Valkey image is not on this host yet: building it from this checkout."
    COMPOSE_FILE=docker-compose.yml dc build redis || die "the Valkey image $image could not be built; nothing was changed"
  fi
  ctr image inspect "$image" > /dev/null 2>&1 || die "the Valkey image $image is still not on this host; nothing was changed"
}

cmd_link_init() {
  local force=0 image out name b64 n=0
  [ "${1:-}" != --force ] || force=1
  need_env
  [ "$(node_role)" = core ] || die "link-init runs on the core (./scripts/split.sh role core --bind IP first)"
  if [ -n "$(env_get SENSORS_LINK_TLS_CERT)" ] && [ "$force" = 0 ]; then
    die "the link already has a certificate. --force makes a new one; the sensors host then needs a new export."
  fi
  image=$(redis_image)
  ensure_redis_image "$image"
  # openssl inside the node's own Valkey image, with no network, as the image's user, in a tmpfs.
  # The CA key exists only there: it signs one certificate and is gone with the container. The
  # server key comes back on the container's output: --log-driver none keeps it out of the engine's
  # logs (json-file, journald), so it is only ever in this variable and then in .env.
  # shellcheck disable=SC2016 # expanded inside the container
  out=$(ctr run --rm --log-driver none --network none --read-only --cap-drop ALL --security-opt no-new-privileges:true \
    --user 999:999 --tmpfs /w:rw,noexec,nosuid,nodev,size=1m,mode=0700,uid=999,gid=999 \
    --entrypoint /bin/sh "$image" -c '
      set -eu; umask 077; cd /w
      openssl ecparam -name prime256v1 -genkey -noout -out ca.key 2>/dev/null
      openssl req -x509 -new -key ca.key -sha256 -days 3650 -subj /CN=suckerpot-link-ca \
        -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign \
        -out ca.crt 2>/dev/null
      openssl ecparam -name prime256v1 -genkey -noout -out tls.key 2>/dev/null
      openssl req -new -key tls.key -subj /CN=redis -out tls.csr 2>/dev/null
      printf "subjectAltName=DNS:redis\nextendedKeyUsage=serverAuth\nkeyUsage=critical,digitalSignature\nbasicConstraints=critical,CA:FALSE\n" > ext
      openssl x509 -req -in tls.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 3650 -sha256 \
        -extfile ext -out tls.crt 2>/dev/null
      rm -f ca.key
      for f in ca.crt tls.crt tls.key; do printf "%s " "$f"; base64 -w0 < "$f"; echo; done
    ') || die "openssl failed in the Valkey image; nothing was changed"
  while read -r name b64; do
    [[ $b64 =~ ^[A-Za-z0-9+/=]{100,8000}$ ]] || continue
    case $name in
      ca.crt) env_set_line .env SENSORS_LINK_CA "$b64"; n=$((n + 1)) ;;
      tls.crt) env_set_line .env SENSORS_LINK_TLS_CERT "$b64"; n=$((n + 1)) ;;
      tls.key) env_set_line .env SENSORS_LINK_TLS_KEY "$b64"; n=$((n + 1)) ;;
    esac
  done <<< "$out"
  out=""
  [ "$n" = 3 ] || die "the certificate could not be read back; .env may be incomplete: run link-init --force"
  chmod 600 .env
  echo "The link certificate is in .env (SENSORS_LINK_CA, SENSORS_LINK_TLS_CERT, SENSORS_LINK_TLS_KEY)."
  echo "Valid 10 years; the CA key was never written down, so no other certificate can be signed with it."
  if [ "$(env_get SUCKERPOT_INSTALL_MODE source)" = images ]; then
    echo "Next: ./scripts/verify-images.sh --pull $(env_get SUCKERPOT_VERSION) (a new core may not have every release image yet),"
    echo "then just up, then ./scripts/split.sh export FILE."
  else
    echo "Next: just up, then ./scripts/split.sh export FILE."
  fi
}

cmd_export() {
  local file force caller_umask names name value n=0 s tmp
  parse_file_force export "$@"
  need_env
  [ "$(node_role)" = core ] || die "export runs on the core (SUCKERPOT_ROLE=core)"
  for name in SENSORS_LINK_BIND SENSORS_LINK_CA SENSORS_LINK_TLS_CERT; do
    [ -n "$(env_get "$name")" ] || die "$name is missing: run ./scripts/split.sh link-init first"
  done
  [ ! -e "$file" ] || [ "$force" = 1 ] || die "$file exists (--force replaces it)"
  [ ! -e "$file.traps.json" ] || [ "$force" = 1 ] || die "$file.traps.json exists (--force replaces it)"
  value=$(env_get TRAP_PACK_KEY)
  [ -z "$value" ] || valid_pack_pubkey "$value" || die "TRAP_PACK_KEY in .env is not a minisign public key (RW... of 56 characters); nothing was exported"
  caller_umask=$(umask)
  umask 077
  # A fresh name next to the target (never a fixed FILE.tmp another user could have planted).
  tmp=$(mktemp "$(dirname "$file")/.split-export.XXXXXX") || die "cannot write next to $file"
  # shellcheck disable=SC2064 # the name is fixed now
  trap "rm -f '$tmp'" EXIT
  {
    echo "# SuckerPot split node: settings for the sensors host, exported from the core on $(date -u +%Y-%m-%d)."
    echo "# Holds the Valkey passwords of the enabled sensors. Copy it to the sensors host over SSH,"
    echo "# run ./scripts/split.sh import FILE there, then delete it on both hosts."
    echo "SUCKERPOT_ROLE=sensors"
    echo "SENSORS_LINK_HOST=$(env_get SENSORS_LINK_BIND)"
    echo "SENSORS_LINK_PORT=$(env_get SENSORS_LINK_PORT 6379)"
    echo "SENSORS_LINK_CA=$(env_get SENSORS_LINK_CA)"
    for name in "${NODE_VARS[@]}" "${PUBLIC_VARS[@]}"; do
      value=$(env_get "$name")
      [ -z "$value" ] || echo "$name=$value"
    done
    while read -r name; do
      [ -n "$name" ] || continue
      env_has .env "$name" || continue
      # Kept as written in .env (quotes included): banners hold spaces.
      sed -n "s/^$name=//p" .env | tail -n 1 | sed "s/^/$name=/"
    done < <(sensor_settings)
    for s in "${SENSORS[@]}"; do
      [ "$(env_get "$(sensor_var "$s")" 1)" = 1 ] || continue
      name=$(sensor_password_var "$s")
      value=$(env_get "$name")
      [ -n "$value" ] || continue
      echo "$name=$value"
    done
  } > "$tmp"
  chmod 600 "$tmp"
  mv -f "$tmp" "$file"
  trap - EXIT
  umask "$caller_umask"
  n=$(grep -c '^[A-Z]' "$file" || true)
  names=$(grep -c '^REDIS_SENSOR_' "$file" || true)
  echo "Wrote $file (mode 0600): $n settings, of which $names sensor passwords. No other secret of this node is in it."
  if [ "$(env_get SUCKERPOT_INSTALL_MODE source)" != images ]; then
    echo "Note: this core builds its images from source (SUCKERPOT_INSTALL_MODE=source), and the export says so: the sensors"
    echo "host will build its images too. To run the signed release images on both hosts, switch this core first"
    echo "(./scripts/update.sh --images vX.Y.Z, see docs/updates.md), then export again."
  fi
  local copies=$file
  if traps_copy "$file.traps.json" "$force"; then
    copies="$file $file.traps.json $file.traps.json.minisig"
    echo "Wrote $file.traps.json and its signature: the core's verified trap packs, for the web sensor there."
  fi
  echo "Copy it to the sensors host over SSH (for example: scp $copies <admin>@<sensors host>:suckerpot/),"
  echo "never through a chat, a mail or a shared folder. Then delete it here: rm $copies"
}

# traps_copy FILE FORCE (core): copies the trap pack bundle that ingest verified and installed on
# this core (the trap-packs volume: active.json and its minisign signature) to FILE and
# FILE.minisig, unchanged. Returns 3, with a note, when the core has none (no TRAP_PACK_KEY, or
# nothing downloaded or imported yet): the sensors host then runs the packs of its image.
traps_copy() {
  local file=$1 force=$2 tmp tmpsig size
  if [ "$force" != 1 ] && { [ -e "$file" ] || [ -e "$file.minisig" ]; }; then
    die "$file or $file.minisig exists (--force replaces them)"
  fi
  tmp=$(mktemp "$(dirname "$file")/.split-traps.XXXXXX") || die "cannot write next to $file"
  tmpsig=$(mktemp "$(dirname "$file")/.split-traps.XXXXXX") || { rm -f "$tmp"; die "cannot write next to $file"; }
  # The volume is ingest's (read-write there): read the two files through it, never a path of the
  # host. Nothing is printed.
  if ! dc exec -T ingest cat /traps/active.json > "$tmp" 2> /dev/null \
    || ! dc exec -T ingest cat /traps/active.json.minisig > "$tmpsig" 2> /dev/null \
    || [ ! -s "$tmp" ] || [ ! -s "$tmpsig" ]; then
    rm -f "$tmp" "$tmpsig"
    echo "No trap pack bundle on this core (no TRAP_PACK_KEY, nothing downloaded or imported yet, or ingest is not running):"
    echo "the web sensor on the sensors host runs the packs its image ships with."
    return 3
  fi
  size=$(wc -c < "$tmp")
  if [ "$size" -gt "$TRAP_MAX_BYTES" ] || [ "$(wc -c < "$tmpsig")" -gt "$TRAP_MAX_SIG" ]; then
    rm -f "$tmp" "$tmpsig"
    die "the trap pack bundle on this core is larger than a bundle can be; it was not copied"
  fi
  chmod 600 "$tmp" "$tmpsig"
  mv -f "$tmpsig" "$file.minisig"
  mv -f "$tmp" "$file"
  return 0
}

cmd_traps_export() {
  local file force rc=0
  parse_file_force traps-export "$@"
  need_env
  [ "$(node_role)" = core ] || die "traps-export runs on the core (SUCKERPOT_ROLE=core); on one host the web sensor reads the bundle itself"
  traps_copy "$file" "$force" || rc=$?
  [ "$rc" = 0 ] || exit "$rc"
  echo "Wrote $file and $file.minisig: the trap pack bundle this core verified (public, signed data)."
  echo "Copy both to the sensors host (scp $file $file.minisig <admin>@<sensors host>:suckerpot/),"
  echo "then run there: ./scripts/split.sh traps-import $(basename "$file")"
}

# cmd_traps_import FILE [SIG] (sensors host): checks a bundle with the web sensor's own code, in its
# image, with no network, and installs it on the trap-packs volume. The sensor reloads it within
# 30 s and checks the signature again. Needs no secret: only the release's public pack key.
cmd_traps_import() {
  local file=${1:-} sig=${2:-} image volume out err code seq packs
  [ -n "$file" ] || die "usage: split.sh traps-import FILE [SIG] (SIG defaults to FILE.minisig)"
  sig=${sig:-$file.minisig}
  need_env
  [ "$(node_role)" = sensors ] || die "traps-import runs on the sensors host of a split node; on a core or one host, use just trap-import"
  [ -f "$file" ] && [ -f "$sig" ] || die "$file and $sig must both exist (the bundle and its signature)"
  [ "$(wc -c < "$file")" -le "$TRAP_MAX_BYTES" ] || die "$file is larger than 1 MiB: not a trap pack bundle"
  [ "$(wc -c < "$sig")" -le "$TRAP_MAX_SIG" ] || die "$sig is larger than 1 KiB: not a minisign signature"
  [ "$(env_get SENSOR_WEB 1)" = 1 ] || die "the web sensor is off on this node (SENSOR_WEB=0): trap packs have nothing to load them"
  image=$(node_image sensor-web)
  ctr image inspect "$image" > /dev/null 2>&1 || die "the web sensor image $image is not on this host yet (just up first)"
  volume="$(env_get SUCKERPOT_VOLUME_PREFIX)_trap-packs"
  ctr volume inspect "$volume" > /dev/null 2>&1 || die "the volume $volume does not exist yet (just up first)"
  err=$(mktemp)
  # shellcheck disable=SC2064 # the name is fixed now
  trap "rm -f '$err'" EXIT
  out=$(ctr run --rm -i --network none --read-only --cap-drop ALL --security-opt no-new-privileges:true \
    --user 10001:10001 --tmpfs /tmp:rw,noexec,nosuid,nodev,size=1m \
    --memory 128m --memory-swap 128m --pids-limit 32 \
    -e TRAP_PACK_KEY="$(env_get TRAP_PACK_KEY)" -e TRAP_SIG_B64="$(base64 -w0 < "$sig")" \
    -v "$volume:/traps" "$image" python -I -c "$(cat scripts/lib/trap_install.py)" < "$file" 2> "$err") || true
  out=$(printf '%s\n' "$out" | tail -n 1)
  if [[ $out == *'"ok": true'* ]]; then
    seq=$(sed -n 's/.*"seq": \([0-9]\{1,16\}\).*/\1/p' <<< "$out")
    packs=$(sed -n 's/.*"packs": \([0-9]\{1,4\}\).*/\1/p' <<< "$out")
    if [[ $out == *'"unchanged": true'* ]]; then
      echo "This bundle (seq ${seq:-?}, ${packs:-?} packs) is already loaded: nothing to do."
    else
      echo "Trap pack bundle seq ${seq:-?} (${packs:-?} packs) checked and installed. The web sensor loads it within 30 s."
    fi
    echo "Delete the copies now: rm $file $sig"
    return 0
  fi
  code=$(sed -n 's/.*"error": "\([a-z_]\{1,32\}\)".*/\1/p' <<< "$out")
  case ${code:-} in
    no_key) die "this release has no trap pack public key (TRAP_PACK_KEY): downloaded packs are off; the web sensor runs its bundled packs" ;;
    older) die "the bundle is older than the one installed here: refused (a bundle never goes back)" ;;
    wrong_key | bad_signature | bad_format | bad_signature_file | wrong_seq) die "the signature does not verify with this release's trap pack key ($code): refused, nothing was changed" ;;
    "") sed 's/^/  /' "$err" | tail -n 3 >&2; die "the check could not run in the web sensor image; nothing was changed" ;;
    *) die "the bundle was refused ($code); nothing was changed" ;;
  esac
}

cmd_import() {
  local file=${1:-} line name value fresh=0 s tmp
  [ -n "$file" ] || die "usage: split.sh import FILE"
  [ -f "$file" ] || die "$file not found"
  [ "$(wc -c < "$file")" -le 65536 ] || die "$file is larger than 64 KiB: not an export"
  grep -q '^SUCKERPOT_ROLE=sensors$' "$file" || die "$file is not an export of a core (no SUCKERPOT_ROLE=sensors)"
  if [ -f .env ]; then
    [ "$(node_role)" = sensors ] || die ".env here is a $(node_role) install: a sensors host must be a separate checkout"
  else
    fresh=1
  fi
  declare -A allowed=()
  while read -r name; do allowed[$name]=1; done < <(allowed_names)
  # Every line is checked before anything is written.
  while IFS= read -r line || [ -n "$line" ]; do
    case $line in '' | '#'*) continue ;; esac
    name=${line%%=*}
    [[ $name =~ ^[A-Z][A-Z0-9_]*$ ]] && [ "$name" != "$line" ] || die "$file has a line that is not NAME=value"
    [ -n "${allowed[$name]:-}" ] || die "$file sets $name, which a sensors host never receives; nothing was changed"
    if [ "$name" = TRAP_PACK_KEY ] && ! valid_pack_pubkey "${line#*=}"; then
      die "$file sets TRAP_PACK_KEY to something that is not a minisign public key; nothing was changed"
    fi
  done < "$file"
  tmp=$(mktemp .env.import.XXXXXX)
  chmod 600 "$tmp"
  trap 'rm -f "$tmp"' EXIT
  if [ "$fresh" = 1 ]; then
    {
      echo "# SuckerPot sensors host of a split node (docs/deployment.md, \"Split across two hosts\")."
      echo "# Made by scripts/split.sh import. The core keeps the database and every other secret."
    } > "$tmp"
  else
    cat .env > "$tmp"
  fi
  while IFS= read -r line || [ -n "$line" ]; do
    case $line in '' | '#'*) continue ;; esac
    env_set_line "$tmp" "${line%%=*}" "${line#*=}"
  done < "$file"
  env_set_line "$tmp" COMPOSE_FILE docker-compose.yml:docker-compose.sensors.yml
  env_set_line "$tmp" COMPOSE_PROFILES ""
  env_set_line "$tmp" SUCKERPOT_STACK_MODE full
  grep -q '^SUCKERPOT_ENGINE=' "$tmp" || env_set_line "$tmp" SUCKERPOT_ENGINE docker
  grep -q '^SUCKERPOT_INSTALL_MODE=' "$tmp" || env_set_line "$tmp" SUCKERPOT_INSTALL_MODE source
  grep -q '^AUTO_UPDATE_ENABLED=' "$tmp" || env_set_line "$tmp" AUTO_UPDATE_ENABLED false
  # The compose file names every secret of the stack, even of services that never start here.
  # Those get random local values: unused on this host, unrelated to the core's.
  if ! grep -q '^# local placeholders' "$tmp"; then
    echo "# local placeholders: the compose file needs these names; nothing on this host uses them" >> "$tmp"
  fi
  for name in "${SECRET_VARS[@]}" POSTGRES_PASSWORD; do
    grep -q "^$name=" "$tmp" || env_set_line "$tmp" "$name" "$(gen_for "$name")"
  done
  grep -q '^ADMIN_PASSWORD_HASH=' "$tmp" || env_set_line "$tmp" ADMIN_PASSWORD_HASH unused-on-a-sensors-host
  # A sensor that is off on the core gets no password from it; one that is on must have one.
  for s in "${SENSORS[@]}"; do
    if [ "$(ENV_FILE=$tmp env_get "$(sensor_var "$s")" 1)" = 1 ] && ! grep -q "^$(sensor_password_var "$s")=" "$file"; then
      die "$file enables the $s sensor but carries no password for it; export again on the core"
    fi
  done
  mv "$tmp" .env
  trap - EXIT
  bash scripts/check-role.sh || die "the imported settings were refused (see above); fix them on the core and export again"
  echo "This host is now the sensors host of a split node (SUCKERPOT_ROLE=sensors)."
  echo "Delete the file now: rm $file"
  if [ -f "$file.traps.json" ] && [ -f "$file.traps.json.minisig" ]; then
    echo "The core's trap packs came along ($file.traps.json): once just up has run, load them with"
    echo "  ./scripts/split.sh traps-import $file.traps.json"
  fi
  echo "Next: install the host firewall with --sensors-link $(env_get SENSORS_LINK_HOST):$(env_get SENSORS_LINK_PORT 6379),"
  if [ "$(env_get SUCKERPOT_INSTALL_MODE source)" = images ]; then
    echo "then ./scripts/verify-images.sh --pull $(env_get SUCKERPOT_VERSION) and just up."
  else
    echo "then just up (it builds the sensor images)."
  fi
}

cmd_show() {
  need_env
  local role
  role=$(node_role)
  echo "role: $role"
  case $role in
    core)
      echo "link: listens on $(env_get SENSORS_LINK_BIND '(unset)'):$(env_get SENSORS_LINK_PORT 6379)"
      if [ -n "$(env_get SENSORS_LINK_TLS_CERT)" ]; then echo "tls:  certificate present"; else echo "tls:  missing (split.sh link-init)"; fi
      ;;
    sensors) echo "link: core at $(env_get SENSORS_LINK_HOST '(unset)'):$(env_get SENSORS_LINK_PORT 6379)" ;;
  esac
}

case ${1:-} in
  role) shift; cmd_role "$@" ;;
  link-init) shift; cmd_link_init "$@" ;;
  export) shift; cmd_export "$@" ;;
  import) shift; cmd_import "$@" ;;
  traps-export) shift; cmd_traps_export "$@" ;;
  traps-import) shift; cmd_traps_import "$@" ;;
  show) shift; cmd_show ;;
  -h | --help | help | "") usage ;;
  *) die "unknown command: $1 (see --help)" ;;
esac
