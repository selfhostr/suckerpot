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
  printf '%s\n' "${LINK_VARS[@]}" "${NODE_VARS[@]}"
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

# Compose leaves the containers of a service whose profile is no longer active running: remove the
# sensor containers of this project by their labels (their data volumes stay).
stop_local_sensors() {
  local project ids s n=0
  project=$(env_get COMPOSE_PROJECT_NAME)
  [ -n "$project" ] || return 0
  command -v "${ENGINE_CTR[0]}" > /dev/null 2>&1 || return 0
  for s in "${SENSORS[@]}"; do
    ids=$(ctr ps -aq --filter "label=com.docker.compose.project=$project" \
      --filter "label=com.docker.compose.service=sensor-$s" 2> /dev/null || true)
    [ -n "$ids" ] || continue
    # shellcheck disable=SC2086 # one argument per container id
    ctr rm -f $ids > /dev/null 2>&1 && n=$((n + 1))
  done
  [ "$n" = 0 ] || echo "Stopped and removed $n sensor service(s) on this host (their data volumes are kept)."
}

cmd_role() {
  local role=${1:-} bind="" port=""
  [ -n "$role" ] || die "usage: split.sh role core --bind IP [--port N] | role all"
  shift
  while [ "$#" -gt 0 ]; do
    case $1 in
      --bind) bind=${2:-}; shift 2 ;;
      --port) port=${2:-}; shift 2 ;;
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
      echo "This host runs the whole node again (SUCKERPOT_ROLE=all). Next: just up."
      echo "Stop the sensors on the sensors host first (just down there), so one sensor never runs twice."
      ;;
    sensors) die "a sensors host is set up from the core's export: ./scripts/split.sh import FILE" ;;
    *) die "the role must be core or all" ;;
  esac
}

# The image of the redis service, as docker-compose.yml names it.
redis_image() {
  local prefix version project
  project=$(env_get COMPOSE_PROJECT_NAME unset)
  prefix=$(env_get SUCKERPOT_IMAGE_PREFIX "local/$project")
  version=$(env_get SUCKERPOT_VERSION dev)
  engine_image "$prefix-redis:$version"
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
  ctr image inspect "$image" > /dev/null 2>&1 || die "the Valkey image $image is not on this host yet (just up, or just update, first)"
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
  echo "Next: just up, then ./scripts/split.sh export FILE."
}

cmd_export() {
  local file=${1:-} force=0 caller_umask names name value n=0 s tmp
  [ -n "$file" ] || die "usage: split.sh export FILE [--force]"
  [ "${2:-}" != --force ] || force=1
  need_env
  [ "$(node_role)" = core ] || die "export runs on the core (SUCKERPOT_ROLE=core)"
  for name in SENSORS_LINK_BIND SENSORS_LINK_CA SENSORS_LINK_TLS_CERT; do
    [ -n "$(env_get "$name")" ] || die "$name is missing: run ./scripts/split.sh link-init first"
  done
  [ ! -e "$file" ] || [ "$force" = 1 ] || die "$file exists (--force replaces it)"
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
    for name in "${NODE_VARS[@]}"; do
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
  echo "Copy it to the sensors host over SSH (for example: scp $file <admin>@<sensors host>:suckerpot/),"
  echo "never through a chat, a mail or a shared folder. Then delete it here: rm $file"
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
  show) shift; cmd_show ;;
  -h | --help | help | "") usage ;;
  *) die "unknown command: $1 (see --help)" ;;
esac
