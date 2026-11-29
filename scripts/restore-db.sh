#!/usr/bin/env bash
# shellcheck disable=SC2016 # dc exec ... sh -c '...': expanded by the shell inside the container
# Restores a dump made by scripts/backup-db.sh or by the `backup` service into the running db
# container. THE CURRENT DATABASE IS REPLACED, but only once the dump has restored cleanly.
#
#   scripts/restore-db.sh [--yes] [--keep-previous] FILE|latest|volume:NAME
#
# FILE is a dump on the host (made by scripts/backup-db.sh). "latest" and "volume:NAME" read
# a dump of the daily `backup` service from the external suckerpot_backups volume. "latest" is
# the newest dump by modification time, of either kind: a regular one or a pre-update one
# (suckerpot-preupdate-*.dump, taken by `just update`). Both are complete database dumps, and the
# newest one loses the least data. Name a file with volume:NAME to pick a particular one.
# SUCKERPOT_BACKUPS_VOLUME names another backups volume (the end-to-end test uses it).
#
# The dump is restored into a SIDE database (<db>_restore) first, while ingest and api keep
# running on the live database. Only when that restore succeeded and the side database looks
# sane (alembic_version has one row, the events hypertable exists) are ingest, api and backup
# stopped and the two databases swapped with ALTER DATABASE ... RENAME: the live one becomes
# <db>_before_restore, the side one becomes the live one. Then the migrations run (they
# re-apply the role grants) and the services start. When all of it worked, <db>_before_restore
# is dropped, unless --keep-previous is given. A restore refuses to start while <db>_before_restore
# exists (it may be the only copy of older data): drop it by hand first. When the restore fails before the swap, the side
# database is dropped and nothing was changed. When the migration or the start fails after the
# swap, both databases are kept and the exact commands to swap back are printed.
#
# TimescaleDB versions: a dump restores only into the extension version that made it (the dump
# names it in _timescaledb_catalog.metadata). The side database is created at that version, the
# dump is restored, then the extension is updated to the image's version (ALTER EXTENSION
# timescaledb UPDATE, first statement of a fresh psql -X session), all before the swap. A dump of
# a version the image does not ship (too old) or of a newer version is refused before anything is
# changed: update the node the dump comes from (or this node) first.
#
# Fresh host: the restricted database roles that the dump's row security policies name do not exist
# on a new machine (no migration ran there yet). They are created first, as bare NOLOGIN roles; the
# migration after the swap sets them up. Only the node's own role names (POSTGRES_*_USER or their
# defaults) are created: another missing name, or a pg_* name, is refused before anything changes. So the restore works on an empty database volume too:
# create the volumes, start only db, restore.
#
# SUCKERPOT_VOLUME_PREFIX comes from the environment (`just restore`), else from .env.
#
# The restore needs room for a second copy of the database. Sensors keep running; their events
# wait in Redis and are ingested afterwards.
#
# SUCKERPOT_RESTORE_ROOT names the checkout to work on (its docker-compose.yml, .env and compose
# project) when this script runs from a copy elsewhere: scripts/rollback.sh copies the restore-db.sh
# of the version it leaves (with scripts/lib/) before it checks out the older code, so the dump is
# restored by the script that knows the TimescaleDB version handling above. The script sources its
# libraries from its own folder.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd -P)
cd "${SUCKERPOT_RESTORE_ROOT:-$here/..}"
if [ ! -f docker-compose.yml ]; then
  echo "restore: no docker-compose.yml in $(pwd -P) (SUCKERPOT_RESTORE_ROOT must name the checkout)" >&2
  exit 2
fi
# shellcheck source=scripts/lib/env.sh
. "$here/lib/env.sh"
if ! engine_ready; then
  echo "restore: $ENGINE_UNREADY_MSG" >&2
  exit 1
fi
yes=0
keep_previous=0
while [ $# -gt 0 ]; do
  case $1 in
    --yes) yes=1; shift ;;
    --keep-previous) keep_previous=1; shift ;;
    *) break ;;
  esac
done
file=${1:-}
image=$(engine_image "$(awk '/^  db:/ {indb=1} indb && /image: / {print $2; exit}' docker-compose.yml)")
# The environment first (`just` loads .env into it), else .env itself: the script also runs directly.
SUCKERPOT_VOLUME_PREFIX=${SUCKERPOT_VOLUME_PREFIX:-$(env_get SUCKERPOT_VOLUME_PREFIX)}
if [ -n "$SUCKERPOT_VOLUME_PREFIX" ] && ! [[ $SUCKERPOT_VOLUME_PREFIX =~ ^[a-z0-9][a-z0-9_-]{0,40}$ ]]; then
  echo "restore: SUCKERPOT_VOLUME_PREFIX must match ^[a-z0-9][a-z0-9_-]{0,40}\$" >&2
  exit 2
fi
backups_volume=${SUCKERPOT_BACKUPS_VOLUME:-${SUCKERPOT_VOLUME_PREFIX:?SUCKERPOT_VOLUME_PREFIX must be set (in the environment or in .env)}_backups}
# Runs a command on the backups volume (read-only, no network).
in_backups() {
  ctr run --rm --network none --cap-drop ALL --security-opt no-new-privileges:true \
    --user 70:70 -v "$backups_volume:/b:ro" --entrypoint "$1" "$image" "${@:2}"
}
from_volume=""
case $file in
  latest)
    from_volume=$(in_backups sh -c 'ls -1t /b/suckerpot-*.dump 2>/dev/null | head -n 1' || true)
    from_volume=${from_volume##*/}
    [ -n "$from_volume" ] || { echo "restore: no dump in the backups volume" >&2; exit 2; }
    file="volume:$from_volume"
    ;;
  volume:*)
    from_volume=${file#volume:}
    case $from_volume in *[!A-Za-z0-9._-]* | .* | "") echo "restore: bad dump name" >&2; exit 2 ;; esac
    in_backups test -s "/b/$from_volume" || { echo "restore: $from_volume not found in the backups volume" >&2; exit 2; }
    ;;
  *)
    if [ -z "$file" ] || [ ! -f "$file" ]; then
      echo "usage: $0 [--yes] [--keep-previous] DUMP_FILE|latest|volume:NAME" >&2
      exit 2
    fi
    ;;
esac
# Streams the chosen dump to stdout.
read_dump() {
  if [ -n "$from_volume" ]; then in_backups cat "/b/$from_volume"; else cat "$file"; fi
}
if [ -n "$from_volume" ]; then
  dump_bytes=$(in_backups stat -c %s "/b/$from_volume" | tr -d '\r')
else
  dump_bytes=$(stat -c %s "$file")
fi

echo "restore: dump $file ($dump_bytes bytes)"
echo "restore: the restore needs room for a second copy of the database next to the current one"
if [ "$yes" -ne 1 ]; then
  echo "WARNING: this REPLACES the current SuckerPot database with:"
  echo "  $file"
  echo "The dump is restored into a separate database first. The current database is replaced"
  echo "only if the dump restores cleanly; otherwise nothing is changed."
  printf 'Type "restore" to continue: '
  read -r answer
  [ "$answer" = "restore" ] || { echo "aborted"; exit 1; }
fi

# Runs psql in the db container as the owner role, against the given database. -X: no psqlrc,
# so the first statement of a session is the one given (ALTER EXTENSION ... UPDATE needs that).
psqlx() {
  local database=$1
  shift
  dc exec -T db sh -c \
    'PGPASSWORD="$POSTGRES_PASSWORD" exec psql -X -v ON_ERROR_STOP=1 -q -h 127.0.0.1 -U "$POSTGRES_USER" -d "$0" "$@"' "$database" "$@"
}

# Reads the SQL of a dump's post-data section on stdin and prints, once each, the role names its
# CREATE POLICY statements grant to ("... ON public.t [AS ...] [FOR ...] TO a, b [USING ...]").
# Only plain lower-case names are printed (the roles SuckerPot creates); PUBLIC is skipped.
dump_policy_roles() {
  sed -n 's/^CREATE POLICY [^ ]* ON [^ ]*\( AS [A-Z]*\)\{0,1\}\( FOR [A-Z]*\)\{0,1\} TO \([^ ;,]*\(, [^ ;,]*\)*\).*$/\3/p' |
    tr ',' '\n' | tr -d ' ' | grep -E '^[a-z_][a-z0-9_]{0,62}$' | grep -vx public | sort -u || true
}

db=$(dc exec -T db sh -c 'printf %s "$POSTGRES_DB"' | tr -d '\r')
case $db in *[!A-Za-z0-9_]* | "") echo "restore: unexpected database name" >&2; exit 2 ;; esac
# PostgreSQL cuts identifiers at 63 bytes: the longest suffix ("_before_restore") must still fit.
if [ "${#db}" -gt 47 ]; then
  echo "restore: the database name '$db' is longer than 47 characters, so '<db>_before_restore' would be cut and could collide with it. Nothing was changed." >&2
  exit 2
fi
side="${db}_restore"
prev="${db}_before_restore"
# Unique per run, so the swap-back commands never meet an existing name.
failed="${db}_bad_$(date -u +%s)"

echo "restore: checking that the dump is readable"
# Reads the table of contents and the one row that names the TimescaleDB version the dump was made
# with (_timescaledb_catalog.metadata, key timescaledb_version). The rest of the stream is read
# inside the container: an early exit of pg_restore would make the writer fail with SIGPIPE under
# pipefail.
if ! meta=$(read_dump | dc exec -T db sh -c 'pg_restore -a -n _timescaledb_catalog -t metadata -f -; rc=$?; cat > /dev/null; exit $rc'); then
  echo "restore: the dump is not readable (pg_restore failed), nothing was changed" >&2
  exit 1
fi

# TimescaleDB restores a dump only into the extension version that made it: the side database gets
# that version, and is updated to the image's version after the restore. The db image ships the
# libraries of many older versions; a dump older than all of them cannot be restored here.
image_tsdb=$(psqlx postgres -At -c "SELECT default_version FROM pg_available_extensions WHERE name = 'timescaledb'" | tr -d '\r')
dump_tsdb=$(printf '%s\n' "$meta" | awk -F '\t' '$1 == "timescaledb_version" { print $2; exit }' | tr -d '\r')
if ! [[ $image_tsdb =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "restore: the db image does not report its TimescaleDB version, nothing was changed" >&2
  exit 1
fi
if [ -z "$dump_tsdb" ]; then
  echo "restore: the dump does not say which TimescaleDB version made it; restoring it with the image's $image_tsdb" >&2
  dump_tsdb=$image_tsdb
fi
if ! [[ $dump_tsdb =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "restore: unexpected TimescaleDB version in the dump, nothing was changed" >&2
  exit 1
fi
echo "restore: the dump was made with TimescaleDB $dump_tsdb; this db image runs $image_tsdb"
if [ "$dump_tsdb" != "$image_tsdb" ]; then
  if [ "$(printf '%s\n%s\n' "$dump_tsdb" "$image_tsdb" | sort -V | tail -n 1)" = "$dump_tsdb" ]; then
    echo "restore: the dump was made with TimescaleDB $dump_tsdb, newer than the $image_tsdb of this node's db image. Update this node first (just update), then restore. Nothing was changed." >&2
    exit 1
  fi
  # The versions the image can load: timescaledb-X.Y.Z.so in the PostgreSQL library folder.
  # shellcheck disable=SC2016 # expanded inside the container
  shipped=$(dc exec -T db sh -c 'ls "$(pg_config --pkglibdir)"' | tr -d '\r' | sed -n 's/^timescaledb-\([0-9][0-9.]*\)\.so$/\1/p' | sort -V)
  if ! printf '%s\n' "$shipped" | grep -qxF "$dump_tsdb"; then
    oldest=$(printf '%s\n' "$shipped" | head -n 1)
    cat >&2 <<EOF
restore: the dump was made with TimescaleDB $dump_tsdb, and this db image (TimescaleDB $image_tsdb)
does not ship that version (it ships ${oldest:-none} to $image_tsdb). A TimescaleDB dump can only be
restored into the version that made it. Nothing was changed.
Update the node the dump comes from first (just update there: its migrate step brings the
extension to the version of its image), take a new dump there (just backup) and restore that one.
EOF
    exit 1
  fi
fi

# The restore failed before the swap: drop the side database and say that nothing changed.
side_failed() {
  echo "restore: $1" >&2
  psqlx postgres -c "DROP DATABASE IF EXISTS \"$side\" WITH (FORCE)" > /dev/null 2>&1 || true
  echo "restore: nothing was changed: the live database and the running services are untouched" >&2
  exit 1
}

# <db>_before_restore is the only copy of the data that an earlier restore replaced (kept by
# --keep-previous, or left after a failure): never drop it silently.
if [ "$(psqlx postgres -At -c "SELECT count(*) FROM pg_database WHERE datname = '$prev'" | tr -d '\r')" != "0" ]; then
  cat >&2 <<EOF
restore: the database "$prev" exists. It is the copy of the data that an earlier restore replaced
(kept by --keep-previous, or left after a failed restore), and it may be the only copy of it.
Nothing was changed: the live database and the running services are untouched.
Once you no longer need it, drop it and run the restore again:

${ENGINE_DC[*]} exec -T db sh -c 'PGPASSWORD="\$POSTGRES_PASSWORD" exec psql -v ON_ERROR_STOP=1 -h 127.0.0.1 -U "\$POSTGRES_USER" -d postgres -c "DROP DATABASE \"$prev\" WITH (FORCE)"'

To go back to it instead, see "If the migration or the start fails after the swap" in docs/deployment.md.
EOF
  exit 1
fi

# The dump's row security policies name the restricted roles (CREATE POLICY ... TO suckerpot_api).
# --no-owner and --no-acl do not cover them, and on a fresh host (a new machine, an empty data
# volume) those roles do not exist yet, so pg_restore would stop there. Each missing role is
# created first, as a bare NOLOGIN role with no privilege; the migration after the swap gives the
# roles of this node their login, password and grants, and re-creates their policies. A role the
# node does not use (another name, or the collector without the egress profile) stays NOLOGIN.
echo "restore: checking the database roles the dump refers to"
if ! policy_sql=$(read_dump | dc exec -T db sh -c 'pg_restore --section=post-data -f -; rc=$?; cat > /dev/null; exit $rc'); then
  echo "restore: the dump is not readable (pg_restore failed), nothing was changed" >&2
  exit 1
fi
mapfile -t policy_roles < <(printf '%s\n' "$policy_sql" | dump_policy_roles)
policy_sql=""
# Only this node's own restricted roles may be created: the names it gives them (the environment
# first, as compose reads it, then .env), else the defaults of docker-compose.yml. A dump that names
# another missing role is refused before anything is created; pg_* names are reserved.
node_roles=" "
for kind in INGEST API COLLECTOR ANALYZER; do
  var=POSTGRES_${kind}_USER
  node_roles+="${!var:-$(env_get "$var" "suckerpot_$(printf %s "$kind" | tr '[:upper:]' '[:lower:]')")} "
done
missing_roles=()
for r in ${policy_roles[@]+"${policy_roles[@]}"}; do
  case $r in
    pg_*)
      echo "restore: the dump's row security policies name the role $r: pg_* names are reserved by PostgreSQL, and SuckerPot never uses them. Nothing was changed." >&2
      exit 1
      ;;
  esac
  [ "$(psqlx postgres -At -c "SELECT count(*) FROM pg_roles WHERE rolname = '$r'" | tr -d '\r')" = "0" ] || continue
  case $node_roles in
    *" $r "*) missing_roles+=("$r") ;;
    *)
      echo "restore: the dump's row security policies name the database role \"$r\", which does not exist here and is not one of this node's roles (${node_roles# }). Nothing was changed." >&2
      echo "restore: if the node the dump comes from used other role names, set the same POSTGRES_INGEST_USER, POSTGRES_API_USER, POSTGRES_COLLECTOR_USER or POSTGRES_ANALYZER_USER in .env here, then restore again." >&2
      exit 1
      ;;
  esac
done
for r in ${missing_roles[@]+"${missing_roles[@]}"}; do
  echo "restore: creating the missing database role $r (no login until the migration sets it up)"
  psqlx postgres -c "CREATE ROLE \"$r\" NOLOGIN" > /dev/null ||
    { echo "restore: could not create the database role $r; the live database and the running services are untouched" >&2; exit 1; }
done

echo "restore: loading the dump into the side database $side (the live database is not touched)"
# From template0: template1 may already hold the extension, at the version it was created with.
psqlx postgres -c "DROP DATABASE IF EXISTS \"$side\" WITH (FORCE)" -c "CREATE DATABASE \"$side\" TEMPLATE template0" ||
  side_failed "could not create the side database"
psqlx "$side" -c "CREATE EXTENSION timescaledb VERSION '$dump_tsdb'" -c "SELECT timescaledb_pre_restore()" > /dev/null ||
  side_failed "could not prepare the side database for the restore (TimescaleDB $dump_tsdb)"
# Owners and ACLs are not restored: the roles are re-created by the migration below.
restore_cmd='PGPASSWORD="$POSTGRES_PASSWORD" exec pg_restore -h 127.0.0.1 -U "$POSTGRES_USER" -d "$0" --no-owner --no-acl --exit-on-error'
# Podman: pg_restore may stop before the end of the stream, and the compat exec then fails with
# "connection reset by peer" although the restore succeeded. Drain the rest, keep its exit code.
if [ "$ENGINE_ID" = podman ]; then
  restore_cmd='PGPASSWORD="$POSTGRES_PASSWORD" pg_restore -h 127.0.0.1 -U "$POSTGRES_USER" -d "$0" --no-owner --no-acl --exit-on-error; rc=$?; cat > /dev/null; exit $rc'
fi
dc exec -T db sh -c "$restore_cmd" "$side" < <(read_dump) ||
  side_failed "pg_restore failed (the dump may be corrupted, or from a newer TimescaleDB)"
psqlx "$side" -c "SELECT timescaledb_post_restore()" > /dev/null ||
  side_failed "timescaledb_post_restore failed"

# The restored data is at the dump's TimescaleDB version: update it to the image's, as the first
# statement of a fresh session (psql -X), before the live database is touched. The other sessions
# of the side database (its TimescaleDB background jobs) are ended first, and a lock it cannot get
# within 30 s fails the attempt instead of waiting. The update is one transaction.
if [ "$dump_tsdb" != "$image_tsdb" ]; then
  echo "restore: updating TimescaleDB in the side database from $dump_tsdb to $image_tsdb"
  updated=0
  for attempt in 1 2 3; do
    psqlx postgres -c "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity WHERE datname = '$side' AND pid <> pg_backend_pid()" > /dev/null || true
    # shellcheck disable=SC2016 # expanded inside the container
    if dc exec -T db sh -c 'PGOPTIONS="-c lock_timeout=30s" PGPASSWORD="$POSTGRES_PASSWORD" exec psql -X -v ON_ERROR_STOP=1 -q -h 127.0.0.1 -U "$POSTGRES_USER" -d "$0" -c "ALTER EXTENSION timescaledb UPDATE"' "$side"; then
      updated=1
      break
    fi
    echo "restore: the TimescaleDB update did not work (attempt $attempt of 3)" >&2
    sleep 2
  done
  [ "$updated" = 1 ] || side_failed "updating TimescaleDB in the side database from $dump_tsdb to $image_tsdb failed"
  now_tsdb=$(psqlx "$side" -At -c "SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'" | tr -d '\r') || now_tsdb=""
  [ "$now_tsdb" = "$image_tsdb" ] || side_failed "TimescaleDB in the side database is at '${now_tsdb:-none}' after the update, not $image_tsdb"
fi

echo "restore: checking the side database"
versions=$(psqlx "$side" -At -c "SELECT count(*) FROM alembic_version" 2> /dev/null | tr -d '\r') || versions=""
[ "$versions" = "1" ] || side_failed "alembic_version is missing or does not have exactly one row (found: ${versions:-none})"
hyper=$(psqlx "$side" -At -c "SELECT count(*) FROM timescaledb_information.hypertables WHERE hypertable_name = 'events'" 2> /dev/null | tr -d '\r') || hyper=""
[ "$hyper" = "1" ] || side_failed "the events hypertable is missing"

# From here on the live database is replaced. Prints how to go back to the previous one.
swap_back_help() {
  cat >&2 <<EOF
restore: both databases are still in place. To go back to the previous database:

${ENGINE_DC[*]} stop ingest api backup
${ENGINE_DC[*]} exec -T db sh -c 'PGPASSWORD="\$POSTGRES_PASSWORD" exec psql -v ON_ERROR_STOP=1 -h 127.0.0.1 -U "\$POSTGRES_USER" -d postgres' <<'SQL'
ALTER DATABASE "$db" ALLOW_CONNECTIONS false;
SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '$db' AND pid <> pg_backend_pid();
ALTER DATABASE "$db" RENAME TO "$failed";
ALTER DATABASE "$prev" RENAME TO "$db";
ALTER DATABASE "$db" ALLOW_CONNECTIONS true;
SQL
${ENGINE_DC[*]} exec -T db sh -c 'PGPASSWORD="\$POSTGRES_PASSWORD" exec psql -v ON_ERROR_STOP=1 -h 127.0.0.1 -U "\$POSTGRES_USER" -d "$db" -c "SELECT timescaledb_post_restore()"'
${ENGINE_DC[*]} up -d --wait ingest api backup

The restored (new) database is kept as "$failed" until you drop it.
EOF
}

echo "restore: stopping ingest, api and backup"
dc stop ingest api backup

# Swap the databases. TimescaleDB keeps a background worker connected to every database with the
# extension, and the collector or a psql session may be connected too: new connections are refused
# and the existing ones are terminated before the rename, which is retried a few times. Both
# renames are one transaction: either both happen or none. "<db>_before_restore" cannot exist
# here (checked above), so nothing is dropped.
echo "restore: swapping the databases"
swapped=0
for attempt in 1 2 3 4 5; do
  if psqlx postgres \
    -c "ALTER DATABASE \"$db\" ALLOW_CONNECTIONS false" \
    -c "ALTER DATABASE \"$side\" ALLOW_CONNECTIONS false" \
    -c "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity WHERE datname IN ('$db', '$side') AND pid <> pg_backend_pid()" \
    -c "ALTER DATABASE \"$db\" RENAME TO \"$prev\"; ALTER DATABASE \"$side\" RENAME TO \"$db\"" > /dev/null; then
    swapped=1
    break
  fi
  echo "restore: the swap did not work (attempt $attempt of 5), retrying" >&2
  sleep 2
done
if [ "$swapped" -ne 1 ]; then
  # Nothing was renamed (the two renames are one transaction): reopen the live database.
  psqlx postgres -c "ALTER DATABASE \"$db\" ALLOW_CONNECTIONS true" > /dev/null 2>&1 || true
  psqlx postgres -c "DROP DATABASE IF EXISTS \"$side\" WITH (FORCE)" > /dev/null 2>&1 || true
  engine_stack_up -d --wait ingest api backup || true
  echo "restore: could not swap the databases, the live database was not replaced" >&2
  exit 1
fi
if ! psqlx postgres -c "ALTER DATABASE \"$db\" ALLOW_CONNECTIONS true" -c "ALTER DATABASE \"$prev\" ALLOW_CONNECTIONS true" > /dev/null; then
  echo "restore: could not reopen the databases for connections" >&2
  swap_back_help
  exit 1
fi

# A renamed database loses its TimescaleDB scheduler: start the workers again and make sure no
# restore flag is left on, so continuous aggregate policies and retention run again.
echo "restore: starting the TimescaleDB background jobs on the restored database"
if ! { psqlx postgres -c "ALTER DATABASE \"$db\" RESET timescaledb.restoring" > /dev/null &&
  psqlx "$db" -c "SELECT timescaledb_post_restore()" > /dev/null; }; then
  echo "restore: could not restart the TimescaleDB background jobs" >&2
  swap_back_help
  exit 1
fi

echo "restore: running migrations"
if ! dc run --rm migrate; then
  echo "restore: the migration failed" >&2
  swap_back_help
  exit 1
fi
echo "restore: starting ingest, api and backup"
if ! engine_stack_up -d --wait ingest api backup; then
  echo "restore: the services did not become healthy" >&2
  swap_back_help
  exit 1
fi

if [ "$keep_previous" -eq 1 ]; then
  echo "restore: the previous database is kept as \"$prev\". It uses disk space, and the next restore refuses to run while it exists: drop it by hand once you no longer need it (DROP DATABASE \"$prev\" WITH (FORCE), see docs/deployment.md)"
else
  psqlx postgres -c "DROP DATABASE \"$prev\" WITH (FORCE)" > /dev/null
fi
echo "restore: done"
