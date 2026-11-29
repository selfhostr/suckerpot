# SuckerPot task runner. Everything runs in Docker: the host only needs Docker and `just`.
# Variables from .env are loaded so recipes can pass them through.

set dotenv-load := true
set shell := ["bash", "-euo", "pipefail", "-c"]
# Recipe arguments reach scripts as "$@" (never pasted into the command line).
set positional-arguments
# Recipes that act on the stack call compose through scripts/lib/engine.sh (`dc`). The developer
# recipes (lint, tests, web, integration) run on Docker only.

uv_image := "ghcr.io/astral-sh/uv:0.13.7-python3.15-trixie-slim"
uv_cache := "suckerpot-uv-cache"
# No default project name on purpose: recipes that touch the live stack need COMPOSE_PROJECT_NAME
# and SUCKERPOT_VOLUME_PREFIX from .env (see _need-project), so a checkout without .env can never act on the live volumes.
node_image := "node:26.13.0-trixie-slim"
web_cache := "suckerpot-web-cache"
web_env := "-e HOME=/tmp -e CI=1 -e COREPACK_ENABLE_DOWNLOAD_PROMPT=0 -e COREPACK_HOME=/cache/corepack -e npm_config_store_dir=/cache/pnpm-store -e npm_config_cache=/cache/npm -e npm_config_update_notifier=false -e npm_config_fund=false -e npm_config_audit=false"
# Node 25+ no longer bundles corepack: install a pinned one first. It then provides the exact pnpm
# version named by "packageManager" in web/package.json.
corepack_version := "0.36.0"
pnpm_setup := "npm install -g --silent --prefix /tmp/corepack corepack@" + corepack_version + " && mkdir -p /tmp/bin && /tmp/corepack/bin/corepack enable --install-directory /tmp/bin && export PATH=/tmp/bin:$PATH"
packages := "sensors/common sensors/ssh sensors/rdp sensors/web sensors/telnet sensors/redis sensors/docker sensors/mysql sensors/mssql sensors/adb sensors/smb sensors/sip sensors/synology scripts/demo scripts/guardrails egress analysis reporting netproto collector hubproxy db ingest api hub"

# Fails unless COMPOSE_PROJECT_NAME and SUCKERPOT_VOLUME_PREFIX are set (from .env). Dependency of every recipe that uses the live stack.
_need-project:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ -z "${COMPOSE_PROJECT_NAME:-}" ] || [ -z "${SUCKERPOT_VOLUME_PREFIX:-}" ]; then
      echo "COMPOSE_PROJECT_NAME and SUCKERPOT_VOLUME_PREFIX must both be set (in .env, on the live install only; never in a test checkout)." >&2
      exit 1
    fi
    re='^[a-z0-9][a-z0-9_-]{0,40}$'
    if ! [[ "$SUCKERPOT_VOLUME_PREFIX" =~ $re ]] || ! [[ "$COMPOSE_PROJECT_NAME" =~ $re ]]; then
      echo "COMPOSE_PROJECT_NAME / SUCKERPOT_VOLUME_PREFIX must match $re" >&2
      exit 1
    fi
    case "$COMPOSE_PROJECT_NAME" in sp-it-*|sp-test|sp-ci) echo "COMPOSE_PROJECT_NAME is a throwaway name" >&2; exit 1;; esac
    # A linked git worktree is a scratch checkout (the 2026-11-01 incident): never act on the live stack from it.
    if git rev-parse --git-dir > /dev/null 2>&1 \
      && [ "$(git rev-parse --absolute-git-dir)" != "$(git rev-parse --path-format=absolute --git-common-dir)" ]; then
      echo "Refusing to run a live recipe from a linked git worktree. Use the main checkout." >&2
      exit 1
    fi

# List recipes.
default:
    @just --list

# Build the images and start the stack, waiting until everything is healthy. The data volumes
# are external: they are created first, and the start is refused if the database volume is gone
# while the backups volume still holds dumps (--force-empty accepts an empty database on purpose).
up *flags: _need-project ports
    #!/usr/bin/env bash
    set -euo pipefail
    . scripts/lib/engine.sh
    bash scripts/ensure-volumes.sh "$@"
    # Podman: creates the sp-* networks (docker-compose.podman.yml marks them external).
    engine_prepare_networks
    # On failure, says why: containers killed for lack of memory, images missing, or where to look.
    . scripts/lib/upcheck.sh
    if [ "${SUCKERPOT_INSTALL_MODE:-source}" = images ]; then
      # Release images are pulled and verified by the installer and the updater: never build over them.
      # An image that is not local was never verified: --pull never fails instead of fetching it.
      up_with_hint images -d --no-build --pull never --wait || exit 1
    else
      up_with_hint source -d --build --wait || exit 1
    fi

# Start the stack for tests: dashboard authentication OFF (docker-compose.ci.yml).
# Required auth settings get dummy values when .env has none. Never on an exposed machine.
# The test recipes below (ssh-test, rdp-test, telnet-test) need this stack.
up-test: ports
    #!/usr/bin/env bash
    set -euo pipefail
    . scripts/lib/engine.sh
    # Docker only: on Podman this would skip the overlay, the host checks and the firewall.
    if [ "$ENGINE_ID" = podman ]; then
      echo "up-test runs on Docker only: on Podman it would start sensors without the overlay and the host firewall" >&2
      exit 1
    fi
    # The test overlay makes every volume project-local. Always a throwaway project, never the live one.
    export COMPOSE_PROJECT_NAME=sp-test SUCKERPOT_VOLUME_PREFIX=sp-test
    : "${ADMIN_PASSWORD_HASH:=test-placeholder}"
    : "${SESSION_SECRET:=test-placeholder-session-secret-not-used}"
    export ADMIN_PASSWORD_HASH SESSION_SECRET
    COMPOSE_FILE=docker-compose.yml:docker-compose.ci.yml dc up -d --build --wait

# Stop the stack (volumes are kept).
down: _need-project
    . scripts/lib/engine.sh; ADMIN_PASSWORD_HASH="${ADMIN_PASSWORD_HASH:-x}" SESSION_SECRET="${SESSION_SECRET:-x}" dc down

# Follow logs, optionally for some services: just logs ingest api
logs *svc: _need-project
    . scripts/lib/engine.sh; dc logs -f --tail=100 "$@"

# Show service status.
ps: _need-project
    . scripts/lib/engine.sh; dc ps

# Check the port layout (see scripts/check-ports.sh) and the node role (scripts/check-role.sh).
ports:
    scripts/check-ports.sh
    scripts/check-vpn-env.sh
    scripts/check-role.sh

# Split the node across two hosts (M39): just split role core --bind IP | link-init | export FILE | import FILE | show
split *args:
    bash scripts/split.sh "$@"

# Refuses on the sensors host of a split node: it has no database (the core keeps it).
_has-db:
    #!/usr/bin/env bash
    if [ "${SUCKERPOT_ROLE:-all}" = sensors ]; then
      echo "This is the sensors host of a split node: the database and its backups live on the core. Run this there." >&2
      exit 1
    fi

# Broker image against Redis 8 volumes and damaged data (throwaway sp-brokertest-* resources).
broker-test:
    scripts/test-broker.sh

# Static compose guardrails (network isolation, egress invariants).
guardrails:
    docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/work" -v "{{uv_cache}}:/cache" -w /work/scripts/guardrails \
      -e HOME=/tmp -e UV_CACHE_DIR=/cache -e UV_LINK_MODE=copy -e UV_PROJECT_ENVIRONMENT=/tmp/venv \
      {{uv_image}} sh -c "uv sync -q && uv run pytest -q -p no:cacheprovider"

# Live check of the anonymous egress (needs the stack up with COMPOSE_PROFILES=egress).
egress-check: _need-project
    scripts/egress-check.sh

# Live check of the sensor isolation only (any profile, Docker or Podman): no outside DNS, no way
# out, no other sensor, no host port. Also part of egress-check.
isolation-check: _need-project
    scripts/egress-check.sh --isolation

# The shared directory of abuse forms (M38): `just abuse-forms check` validates
# reporting/forms/abuse-forms.yaml and the compiled JSON; `just abuse-forms compile` rewrites it.
abuse-forms action: _cache
    docker run --rm --user "$(id -u):$(id -g)" \
      -v "$PWD:/work" -v "{{uv_cache}}:/cache" -w /work/reporting \
      -e HOME=/tmp -e UV_CACHE_DIR=/cache -e UV_LINK_MODE=copy -e UV_PROJECT_ENVIRONMENT=/tmp/venv \
      {{uv_image}} sh -c "uv sync -q && uv run python -m suckerpot_reporting.forms {{action}} forms/abuse-forms.yaml suckerpot_reporting/data/abuse-forms.json"

# Live identity check of every abuse report and CERT export (M22). Prints reason codes and counts only.
abuse-guard-check: _need-project
    . scripts/lib/engine.sh; dc exec -T api python -m api.abuse_selfcheck

# Validate the compose file.
config: _need-project ports
    . scripts/lib/engine.sh; dc config -q

# Generate demo data once: just demo --sessions 200 --days 3
demo *args: _need-project
    #!/usr/bin/env bash
    set -euo pipefail
    . scripts/lib/engine.sh
    if [ -n "${ABUSECH_AUTH_KEY:-}${VIRUSTOTAL_API_KEY:-}" ]; then
      echo "note: threat-intel keys are set. Demo indicators are marked and never sent to abuse.ch or VirusTotal," >&2
      echo "      but real traffic on this stack is. Use a separate stack for demos if that is not what you want." >&2
    fi
    dc --profile tools run --rm demo "$@"

# Keep generating live demo traffic (stop with Ctrl+C).
demo-live: _need-project
    . scripts/lib/engine.sh; dc --profile tools run --rm demo --live

# Everything: lint, type-check, unit tests and the web build.
check: lint typecheck test web-build

# Install the web dependencies (frozen lockfile).
web-install:
    {{just_executable()}} _web "true"

# Lint, format check and type-check the web app.
web-lint:
    {{just_executable()}} _web "pnpm run lint && pnpm run typecheck"

# Unit tests of the web app.
web-test:
    {{just_executable()}} _web "pnpm run test"

# Production build of the web app into web/dist.
web-build:
    {{just_executable()}} _web "pnpm run build"

# Vite dev server on http://127.0.0.1:5173 with mock data (Ctrl+C to stop).
web-dev:
    {{just_executable()}} _cache_vol
    docker run --rm -it --user "$(id -u):$(id -g)" -p 127.0.0.1:5173:5173 \
      -v "$PWD/web:/web" -v "{{web_cache}}:/cache" -w /web {{web_env}} \
      {{node_image}} sh -c "{{pnpm_setup}} && pnpm install --frozen-lockfile && VITE_MOCK=1 pnpm exec vite --host 0.0.0.0"

# Real SSH login against the sensor from a throwaway container, then check the API.
ssh-test:
    scripts/ssh-test.sh

# RDP connection request against the sensor from a throwaway container, then check the API.
rdp-test:
    scripts/rdp-test.sh

# Telnet login and fake download against the sensor from a throwaway container, then check the API.
telnet-test:
    scripts/telnet-test.sh

# Dump the database now into the suckerpot_backups volume (the backup service also does it daily, 7 kept).
backup: _need-project _has-db
    . scripts/lib/engine.sh; dc exec -T backup /bin/sh /backup-service.sh now

# Dump the database into the host folder ./backups (BACKUP_DIR, BACKUP_KEEP): see scripts/backup-db.sh.
backup-host: _need-project _has-db
    bash scripts/backup-db.sh

# List the dumps in the suckerpot_backups volume.
backups: _need-project _has-db
    . scripts/lib/engine.sh; dc exec -T backup ls -lh /backups

# Forget the node's hub epoch fence (M40) and restart ingest: only after a hub was rebuilt on purpose with a lower epoch. just hub-epochs-reset [--key KEY]
hub-epochs-reset *args: _need-project _has-db
    . scripts/lib/engine.sh; dc exec -T ingest python -m ingest.network.cli hub-epochs reset "$@" && dc restart ingest

# Restore a dump, replacing the whole database (asks for confirmation): just restore latest | FILE | volume:NAME
restore file: _need-project _has-db
    bash scripts/restore-db.sh "$@"

# End-to-end proof that a dump of the backup service restores cleanly and a damaged one changes nothing. Throwaway compose project, never the live stack.
test-backup-restore:
    #!/usr/bin/env bash
    set -euo pipefail
    # One run at a time on this host, and a project name that is unique per run and per checkout.
    # The script itself refuses the live names; this one always carries the "sp-br-" prefix.
    exec 9>/tmp/suckerpot-it.lock
    flock 9
    br="sp-br-$(printf %s "$PWD" | sha256sum | cut -c1-6)-$$"
    export COMPOSE_PROJECT_NAME="$br" SUCKERPOT_VOLUME_PREFIX="$br"
    exec bash scripts/test-backup-restore.sh

# Trap packs (M37): scaffold traps/packs/<id>.yaml and traps/fixtures/<id>/ for a CVE (docs/trap-packs.md).
trap-new cve *id:
    {{just_executable()}} _trap new "$@"

# Trap packs: compile traps/packs/*.yaml into the bundle shipped in the web sensor image.
trap-build:
    {{just_executable()}} _trap build

# Trap packs: validate every pack and the bundle, then run the fixtures, differential, cost and memory tests.
trap-check:
    #!/usr/bin/env bash
    set -euo pipefail
    {{just_executable()}} _trap check
    for spec in "sensors/common:tests/test_traps.py" "sensors/web:tests/test_traps.py tests/test_zz_trap_differential.py"; do
      pkg="${spec%%:*}"
      docker run --rm --user "$(id -u):$(id -g)" \
        -v "$PWD:/work" -v "{{uv_cache}}:/cache" -w "/work/$pkg" \
        -e HOME=/tmp -e UV_CACHE_DIR=/cache -e UV_LINK_MODE=copy -e UV_PROJECT_ENVIRONMENT=/tmp/venv \
        {{uv_image}} sh -c "uv sync -q --refresh-package suckerpot-common && uv run pytest -q -p no:cacheprovider ${spec#*:}"
    done

# Trap packs: load a signed bundle downloaded elsewhere (no egress route): just trap-import traps.json traps.json.minisig
trap-import bundle sig: _need-project
    #!/usr/bin/env bash
    set -euo pipefail
    . scripts/lib/engine.sh
    bundle=$1 sig=$2
    [ -f "$bundle" ] && [ -f "$sig" ] || { echo "usage: just trap-import traps.json traps.json.minisig" >&2; exit 2; }
    [ "$(stat -c %s "$bundle")" -le 1048576 ] || { echo "the bundle is larger than 1 MiB" >&2; exit 1; }
    [ "$(stat -c %s "$sig")" -le 4096 ] || { echo "the signature file is larger than 4 KiB" >&2; exit 1; }
    # The sensors host of a split node (M39) has no ingest: the web sensor's own code checks the
    # bundle there, in its image, with no network (scripts/split.sh traps-import).
    . scripts/lib/env.sh
    if [ "$(node_role)" = sensors ]; then exec bash scripts/split.sh traps-import "$bundle" "$sig"; fi
    # Ingest checks the signature (pack key), the seq and every pack, exactly as for a download.
    dc exec -T ingest python -m ingest.trappacks import --sig-b64 "$(base64 -w0 < "$sig")" < "$bundle"

# Run the trap pack tool (ingest/tools/trap_packs.py) in the pinned uv container.
_trap *args: _cache
    docker run --rm --user "$(id -u):$(id -g)" \
      -v "$PWD:/work" -v "{{uv_cache}}:/cache" -w /work/ingest \
      -e HOME=/tmp -e UV_CACHE_DIR=/cache -e UV_LINK_MODE=copy -e UV_PROJECT_ENVIRONMENT=/tmp/venv \
      {{uv_image}} sh -c 'uv sync -q --refresh-package suckerpot-common && uv run python -m tools.trap_packs "$@"' sh "$@"

# HTTP requests (WordPress login + PHP upload-progress) against the web sensor, then check the API.
http-test:
    scripts/web-test.sh

# First-time install on this machine (checks, secrets, .env, volumes, start): just install --help
install *args:
    bash scripts/install.sh "$@"

# The menu of this node: install, status, edit, update, ports, logs, remove (same as ./suckerpot.sh).
menu:
    bash scripts/suckerpot.sh

# Change a setting of this node and apply it: just edit [name|country|sensors|vpn|auto-update|firewall [VALUE]]
edit *args: _need-project
    bash scripts/edit.sh "$@"

# Remove SuckerPot from this machine; the data volumes and .env stay unless you say so: just uninstall --help
uninstall *args: _need-project
    bash scripts/uninstall.sh "$@"

# Safe update: backup, new code and images, restart, health check: just update [vX.Y.Z] [--yes]
update *args: _need-project
    bash scripts/update.sh "$@"

# Undo the last update: previous code and the database dump taken before it (asks to confirm).
rollback: _need-project
    bash scripts/rollback.sh

# Verify the signatures of a release's images (cosign): just verify-images [--pull] [--only "api ingest"] [vX.Y.Z]
verify-images *args:
    bash scripts/verify-images.sh "$@"

# Choose the sensors: just sensors ssh,telnet,web | recommended | all (no argument: show the selection).
sensors *list: _need-project
    #!/usr/bin/env bash
    set -euo pipefail
    bash scripts/env-set.sh sensors "$@"
    if [ "$#" -gt 0 ]; then bash scripts/compose-fresh.sh up -d --wait; fi

# Change allow-listed .env settings (never secrets): just set ABUSE_REPORTS_ENABLED=true COOKIE_SECURE=true
set *pairs: _need-project
    bash scripts/env-set.sh set "$@"
    bash scripts/compose-fresh.sh up -d --wait

# What runs, what was sent to the network, how updates do: just status [--json] [--last-batch]. Exit 0 ok, 1 warning, 2 error.
status *args: _need-project
    bash scripts/status.sh "$@"

# Show the version in git, in .env and the one running.
version:
    #!/usr/bin/env bash
    set -uo pipefail
    . scripts/lib/engine.sh
    echo "checkout: $(git describe --tags --always --dirty 2>/dev/null || echo unknown)"
    echo "mode:     ${SUCKERPOT_INSTALL_MODE:-source}"
    [ "${SUCKERPOT_INSTALL_MODE:-source}" = images ] && echo "image:    ${SUCKERPOT_VERSION:-unset}"
    if [ -n "${COMPOSE_PROJECT_NAME:-}" ]; then
      svc=api
      [ "${SUCKERPOT_ROLE:-all}" != sensors ] || svc=sensorlink
      echo "running:  $(dc exec -T "$svc" printenv SUCKERPOT_RUNNING_VERSION 2>/dev/null | tr -d '\r' || true)"
    fi
    exit 0

# Open a psql shell in the database container.
psql: _need-project _has-db
    . scripts/lib/engine.sh; dc exec db sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" exec psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'

# Lint every Python package (ruff check + format check).
lint:
    #!/usr/bin/env bash
    # Runs everything even when a step fails, then exits non-zero with a summary.
    rc=0
    {{just_executable()}} _py "uv run ruff check && uv run ruff format --check" || rc=1
    {{just_executable()}} web-lint || { echo "FAILED: web (lint/typecheck)"; rc=1; }
    exit $rc

# Format every Python package.
fmt:
    {{just_executable()}} _py "uv run ruff check --fix && uv run ruff format"

# Type-check every Python package (mypy strict).
typecheck:
    {{just_executable()}} _py "uv run mypy ."

# Unit tests of every Python package (integration tests are excluded).
test:
    #!/usr/bin/env bash
    rc=0
    {{just_executable()}} _py "uv run pytest -q -p no:cacheprovider -m 'not integration'" || rc=1
    {{just_executable()}} web-test || { echo "FAILED: web (tests)"; rc=1; }
    exit $rc

# Hub tests against a throwaway PostgreSQL (project name is always hubtest-<pid>; never the live
# project). The hub is not part of the node stack.
hub-integration:
    #!/usr/bin/env bash
    set -euo pipefail
    project="hubtest-$$"
    trap 'docker compose --env-file /dev/null -f hub/docker-compose.test.yml -p "$project" down -v --remove-orphans >/dev/null 2>&1' EXIT
    docker compose --env-file /dev/null -f hub/docker-compose.test.yml -p "$project" up -d --wait hub-db
    docker run --rm --user "$(id -u):$(id -g)" --network "${project}_default" \
      -v "$PWD:/work" -v "{{uv_cache}}:/cache" -w /work/hub \
      -e HOME=/tmp -e UV_CACHE_DIR=/cache -e UV_LINK_MODE=copy -e UV_PROJECT_ENVIRONMENT=/tmp/venv \
      -e HUB_TEST_DATABASE_URL=postgresql+asyncpg://hub:hubtest-owner-password-0001@hub-db:5432/hub \
      {{uv_image}} sh -c "uv sync --refresh-package suckerpot-netproto && uv run pytest -q -p no:cacheprovider"

# Integration tests against the real database and Redis of the compose stack.
test-integration:
    #!/usr/bin/env bash
    set -euo pipefail
    # Use a throwaway compose project: the ingest tests reset the database roles'
    # passwords, which must never touch the real stack and its data volume.
    # One run at a time on this host (parallel worktrees share the Docker daemon), and a name that
    # is unique per run and per checkout, so one run's cleanup can never tear down another's.
    # It always carries a suffix: it can never be the live project name.
    exec 9>/tmp/suckerpot-it.lock
    flock 9
    it="sp-it-$(printf %s "$PWD" | sha256sum | cut -c1-6)-$$"
    # Defence in depth: never run against the live project (its volumes would be mounted by name).
    if [ "$it" = "suckerpot" ] || [[ "$it" != *-it-* ]]; then
      echo "test-integration: refusing to run, project name '$it' is not a throwaway '-it-' project" >&2
      exit 1
    fi
    export COMPOSE_PROJECT_NAME="$it" SUCKERPOT_VOLUME_PREFIX="$it"
    trap 'docker compose -p "$it" -f docker-compose.yml -f docker-compose.it.yml down -v >/dev/null 2>&1' EXIT
    docker compose -p "$it" -f docker-compose.yml -f docker-compose.it.yml up -d --build --wait db redis
    {{just_executable()}} _cache
    for pkg in db ingest api collector; do
      [ -f "$pkg/pyproject.toml" ] || continue
      echo "== integration: $pkg"
      cid=$(docker create --user "$(id -u):$(id -g)" \
        -v "$PWD:/work" -v "{{uv_cache}}:/cache" -w "/work/$pkg" \
        -e HOME=/tmp -e UV_CACHE_DIR=/cache -e UV_LINK_MODE=copy -e UV_PROJECT_ENVIRONMENT=/tmp/venv \
        -e POSTGRES_HOST=db -e POSTGRES_PORT=5432 \
        -e "POSTGRES_DB=${POSTGRES_DB:-suckerpot}" -e "POSTGRES_USER=${POSTGRES_USER:-suckerpot}" -e POSTGRES_PASSWORD \
        -e "POSTGRES_INGEST_USER=${POSTGRES_INGEST_USER:-suckerpot_ingest}" -e POSTGRES_INGEST_PASSWORD \
        -e "POSTGRES_API_USER=${POSTGRES_API_USER:-suckerpot_api}" -e POSTGRES_API_PASSWORD \
        -e SUCKERPOT_ALLOW_DEFAULT_SECRETS -e DB_DIR=/work/db -e COMPOSE_PROJECT_NAME \
        -e REDIS_HOST=redis -e REDIS_PORT=6379 -e REDIS_USER=admin -e "REDIS_PASSWORD=$REDIS_PASSWORD" -e REDIS_ADMIN_USER=admin -e "REDIS_ADMIN_PASSWORD=$REDIS_PASSWORD" \
        {{uv_image}} sh -c "uv sync --refresh-package suckerpot-common --refresh-package suckerpot-db --refresh-package suckerpot-api --refresh-package suckerpot-netproto && uv run pytest -q -p no:cacheprovider -m integration; rc=\$?; [ \$rc -eq 5 ] && exit 0; exit \$rc")
      # Default bridge first (to download packages), then the backend network (to reach db/redis).
      docker network connect "${it}_backend" "$cid"
      docker start -a "$cid" || { docker rm -f "$cid" >/dev/null; exit 1; }
      docker rm -f "$cid" >/dev/null
    done

# Make the shared web cache volume (corepack + pnpm store) writable by any user.
_cache_vol:
    @docker run --rm --user root -v {{web_cache}}:/cache {{uv_image}} chmod 1777 /cache

# Run a shell command in the web app inside the pinned Node image, as the host user.
_web cmd: _cache_vol
    docker run --rm --user "$(id -u):$(id -g)" \
      -v "$PWD/web:/web" -v "{{web_cache}}:/cache" -w /web {{web_env}} \
      {{node_image}} sh -c "{{pnpm_setup}} && pnpm install --frozen-lockfile && {{cmd}}"

# Make the shared uv cache volume writable by any user.
_cache:
    @docker run --rm --user root -v {{uv_cache}}:/cache {{uv_image}} chmod 1777 /cache

# Run a shell command in each Python package inside the pinned uv container.
# Nothing is installed on the host; caches and the venv live in the container or the cache volume.
_py cmd: _cache
    #!/usr/bin/env bash
    set -euo pipefail
    status=0
    failed=""
    for pkg in {{packages}}; do
      [ -f "$pkg/pyproject.toml" ] || { echo "-- skip $pkg (no pyproject.toml)"; continue; }
      echo "== $pkg"
      docker run --rm --user "$(id -u):$(id -g)" \
        -v "$PWD:/work" -v "{{uv_cache}}:/cache" -w "/work/$pkg" \
        -e HOME=/tmp -e UV_CACHE_DIR=/cache -e UV_LINK_MODE=copy -e UV_PROJECT_ENVIRONMENT=/tmp/venv \
        -e RUFF_CACHE_DIR=/tmp/ruff -e MYPY_CACHE_DIR=/tmp/mypy -e USER=x -e LOGNAME=x \
        {{uv_image}} sh -c "uv sync --refresh-package suckerpot-common --refresh-package suckerpot-db --refresh-package suckerpot-api --refresh-package suckerpot-netproto && {{cmd}}" || { status=1; failed="$failed $pkg"; }
    done
    if [ "$status" -ne 0 ]; then echo "FAILED packages:$failed" >&2; fi
    exit $status
