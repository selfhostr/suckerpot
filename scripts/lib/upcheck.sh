#!/usr/bin/env bash
# Says why a start of the stack failed (just up, scripts/compose-fresh.sh). Source it after
# scripts/lib/engine.sh; it defines functions only.
#
#   up_with_hint MODE ARGS...  runs `engine_stack_up ARGS...`; when it fails, prints why
#                              (up_failure_hint) and returns its exit code.
#   up_failure_hint MODE [SINCE]
#                              MODE is the install mode (images or source), SINCE the Unix time
#                              the start began. Prints one explanation on stderr, the first that
#                              applies:
#                              1. containers of this project were killed for lack of memory: the
#                                 engine reported an "oom" event, or a container died with exit
#                                 code 137 (SIGKILL, the way the kernel's OOM killer ends it),
#                                 since SINCE; or a container is still marked OOMKilled;
#                              2. images mode: images the stack needs are not on this host;
#                              3. otherwise: where to look (just ps, just logs).
#
# A missing image is not the only reason a start fails: on a small host the containers start and
# are then killed, and "run: just update" would send the owner the wrong way. Everything here only
# reads (docker events, ps, inspect, image inspect, compose config).

# The compose project of this checkout: the environment (just), else .env.
_up_project() {
  local p=${COMPOSE_PROJECT_NAME:-}
  [ -n "$p" ] || p=$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' "${ENV_FILE:-.env}" 2> /dev/null | tail -n 1 | tr -d "\"' \r")
  printf '%s' "$p"
}

# Prints the services of the project that were killed for lack of memory, one per line.
up_oom_killed() {
  local since=${1:-} project ids
  project=$(_up_project)
  [ -n "$project" ] || return 0
  {
    if [[ $since =~ ^[0-9]+$ ]]; then
      ctr events --since "$since" --until "$(date +%s)" --filter type=container \
        --filter "label=com.docker.compose.project=$project" --filter event=oom --filter event=die \
        --format '{{.Action}} {{index .Actor.Attributes "exitCode"}} {{index .Actor.Attributes "com.docker.compose.service"}}' 2> /dev/null |
        awk '$1 == "oom" { print $NF } $1 == "die" && $2 == 137 { print $3 }' || true
    fi
    ids=$(ctr ps -aq --filter "label=com.docker.compose.project=$project" 2> /dev/null || true)
    if [ -n "$ids" ]; then
      # shellcheck disable=SC2086 # one argument per container id
      ctr inspect --format '{{.State.OOMKilled}} {{index .Config.Labels "com.docker.compose.service"}}' $ids 2> /dev/null |
        awk '$1 == "true" { print $2 }' || true
    fi
  } | grep -E '^[a-z0-9][a-z0-9_-]*$' | sort -u || true
}

# Prints the images the stack would run that are not on this host.
up_missing_images() {
  local img
  dc config --images 2> /dev/null | sort -u | while IFS= read -r img; do
    [ -n "$img" ] || continue
    ctr image inspect "$img" > /dev/null 2>&1 || echo "$img"
  done
}

up_failure_hint() {
  local mode=${1:-source} since=${2:-} killed missing mem_mib
  killed=$(up_oom_killed "$since")
  if [ -n "$killed" ]; then
    mem_mib=$(awk '/^MemTotal:/ { printf "%d", $2 / 1024 }' "${SELFHOSTR_MEMINFO:-/proc/meminfo}" 2> /dev/null || true)
    {
      echo "the start failed because containers were killed for lack of memory (out of memory, exit code 137):"
      printf '%s\n' "$killed" | sed 's/^/  /'
      echo "This host has ${mem_mib:-an unknown number of} MiB of memory. No image is missing: just update would not help."
      echo "Give the host more memory (a sensors host of a split node needs 2 GiB, a full node see docs/install.md,"
      echo "Requirements), or turn sensors off (just sensors), then run just up again."
    } >&2
    return 0
  fi
  if [ "$mode" = images ]; then
    missing=$(up_missing_images)
    if [ -n "$missing" ]; then
      {
        echo "these images are missing locally:"
        printf '%s\n' "$missing" | sed 's/^/  /'
        echo "run: just update (it verifies and pulls the release images)"
      } >&2
      return 0
    fi
  fi
  echo "the stack did not start or did not become healthy. See which service: just ps, then just logs <service>" >&2
}

up_with_hint() {
  local mode=$1 since rc=0
  shift
  since=$(date +%s)
  engine_stack_up "$@" || rc=$?
  [ "$rc" = 0 ] || up_failure_hint "$mode" "$since"
  return "$rc"
}
