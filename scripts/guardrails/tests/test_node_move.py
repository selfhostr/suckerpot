"""Moving a node to new hosts (docs/deployment.md, "Move an existing node to two hosts"): the gaps
a real migration found.

- ensure-volumes.sh and restore-db.sh read SUCKERPOT_VOLUME_PREFIX from .env when they run
  directly (only `just` loads .env into the environment).
- restore-db.sh finds the roles that the dump's row security policies name, so it can create the
  missing ones on a fresh host (the end-to-end proof is scripts/test-backup-restore.sh).
- split.sh link-init fetches the Valkey image it needs (verified, in images mode); verify-images.sh
  on a core without the link certificate says to run link-init first.
- update.sh --images switches a source install to the release images; rollback switches back.
- A failed `just up` says when containers were killed for lack of memory, instead of blaming a
  missing image.
"""

import subprocess
from pathlib import Path

from conftest import ROOT, Sandbox
from test_env_set import BASE_ENV
from test_update import ENV as UPDATE_ENV
from test_update import prepare, run_update

# A docker wrapper over the sandbox's fake docker: answers `image inspect`, `events` and `inspect`
# from files a test writes, and logs COMPOSE_FILE for compose builds. Everything else goes to the
# usual fake.
WRAPPER = r"""#!/bin/sh
case "$*" in
  "image inspect "*)
    echo "docker $*" >> "$SHIM_LOG"
    img=${3:-}
    [ -f "$SHIM_DIR/pulled" ] && exit 0
    for m in $(cat "$SHIM_DIR/missing-images" 2>/dev/null); do [ "$m" = "$img" ] && exit 1; done
    exit 0 ;;
  "events "*) echo "docker $*" >> "$SHIM_LOG"; cat "$SHIM_DIR/events" 2>/dev/null; exit 0 ;;
  "ps -aq "*) echo "docker $*" >> "$SHIM_LOG"; cat "$SHIM_DIR/ids" 2>/dev/null; exit 0 ;;
  "inspect "*) echo "docker $*" >> "$SHIM_LOG"; cat "$SHIM_DIR/inspect" 2>/dev/null; exit 0 ;;
  "compose config --images") echo "docker $*" >> "$SHIM_LOG"; cat "$SHIM_DIR/images" 2>/dev/null; exit 0 ;;
  "compose build "*) echo "docker $* COMPOSE_FILE=${COMPOSE_FILE:-unset}" >> "$SHIM_LOG"; exit 0 ;;
esac
exec "$SHIM_DIR/docker.orig" "$@"
"""


def wrap_docker(sb: Sandbox) -> None:
    (sb.shim / "docker").rename(sb.shim / "docker.orig")
    (sb.shim / "docker").write_text(WRAPPER)
    (sb.shim / "docker").chmod(0o755)


# ------------------------------------------------------------- .env read by the scripts themselves


def test_ensure_volumes_reads_the_prefix_from_env_file(sandbox: Sandbox) -> None:
    sandbox.write_env(BASE_ENV)
    proc = sandbox.run("scripts/ensure-volumes.sh")
    assert proc.returncode == 0, proc.stderr
    created = [c for c in sandbox.docker_calls() if c.startswith("docker volume create ")]
    assert created and all(c.split()[-1].startswith("demo_") for c in created)


def test_ensure_volumes_without_any_prefix_still_refuses(sandbox: Sandbox) -> None:
    sandbox.write_env("COMPOSE_PROJECT_NAME=demo\n")
    proc = sandbox.run("scripts/ensure-volumes.sh")
    assert proc.returncode == 1
    assert "SUCKERPOT_VOLUME_PREFIX is not set" in proc.stderr
    assert not [c for c in sandbox.docker_calls() if "volume create" in c]


def test_restore_reads_the_prefix_from_env_file(sandbox: Sandbox) -> None:
    sandbox.write_env(BASE_ENV)
    sandbox.env["SHIM_EXISTING_VOLUMES"] = "demo_backups"
    proc = sandbox.run("scripts/restore-db.sh", "--yes", "latest")
    assert "SUCKERPOT_VOLUME_PREFIX must be set" not in proc.stderr
    assert any("-v demo_backups:/b:ro" in c for c in sandbox.docker_calls())


def test_the_environment_still_wins_over_env_file(sandbox: Sandbox) -> None:
    sandbox.write_env(BASE_ENV)
    sandbox.env["SUCKERPOT_VOLUME_PREFIX"] = "other"
    sandbox.env["SHIM_EXISTING_VOLUMES"] = "other_backups"
    sandbox.run("scripts/restore-db.sh", "--yes", "latest")
    assert any("-v other_backups:/b:ro" in c for c in sandbox.docker_calls())


# ------------------------------------------------------------- roles named by the dump's policies


def _policy_roles(sql: str) -> list[str]:
    text = (ROOT / "scripts" / "restore-db.sh").read_text()
    start = text.index("dump_policy_roles() {")
    body = text[start : text.index("\n}\n", start) + 3]
    proc = subprocess.run(  # noqa: S603
        ["bash", "-c", body + "dump_policy_roles"],  # noqa: S607
        input=sql,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.split()


def test_policy_roles_are_read_from_the_post_data_sql() -> None:
    sql = """\
CREATE INDEX events_ts_idx ON public.events USING btree (ts DESC);
CREATE POLICY sp_api_status ON public.enrichment_status TO suckerpot_api USING ((name = ANY (ARRAY['x'::text])));
CREATE POLICY sp_collector_quota ON public.enrichment_quota TO suckerpot_collector USING ((provider = 'collector'::text)) WITH CHECK ((provider = 'collector'::text));
CREATE POLICY sp_ingest_terms_select ON public.report_self_terms FOR SELECT TO suckerpot_ingest USING (true);
CREATE POLICY sp_two ON public.t AS RESTRICTIVE FOR UPDATE TO suckerpot_api, custom_role;
CREATE POLICY sp_public ON public.t TO PUBLIC USING (true);
CREATE POLICY sp_quoted ON public.t TO "Odd Name" USING (true);
CREATE POLICY sp_tricky ON public.t TO suckerpot_api USING ((note = ' TO evil_role '::text));
ALTER TABLE public.enrichment_status ENABLE ROW LEVEL SECURITY;
"""
    assert _policy_roles(sql) == [
        "custom_role",
        "suckerpot_api",
        "suckerpot_collector",
        "suckerpot_ingest",
    ]


def test_policy_roles_of_a_dump_without_policies_is_empty() -> None:
    assert _policy_roles("CREATE INDEX i ON public.events USING btree (ts);\n") == []


# A fake db for restore-db.sh, up to the side database (which it refuses to create, so the script
# stops there with "nothing was changed"): answers the queries the role step needs.
DB_WRAPPER = r"""#!/bin/sh
case "$*" in
  "compose exec -T db sh -c"*)
    echo "docker $*" >> "$SHIM_LOG"
    case "$*" in
      *'printf %s "$POSTGRES_DB"'*) printf suckerpot ;;
      *"pg_restore -a -n _timescaledb_catalog"*) cat > /dev/null; printf 'timescaledb_version\t2.31.0\n' ;;
      *"pg_restore --section=post-data"*) cat > /dev/null; cat "$SHIM_DIR/postdata" ;;
      *pg_available_extensions*) echo 2.31.0 ;;
      *"FROM pg_database WHERE"*) echo 0 ;;
      *"FROM pg_roles WHERE rolname"*)
        for r in $(cat "$SHIM_DIR/existing-roles" 2>/dev/null); do
          case "$*" in *"rolname = '$r'"*) echo 1; exit 0 ;; esac
        done
        echo 0 ;;
      *"CREATE DATABASE"*) exit 1 ;;
    esac
    exit 0 ;;
esac
exec "$SHIM_DIR/docker.orig" "$@"
"""

POSTDATA = (
    "CREATE POLICY sp_api_status ON public.enrichment_status TO {api} USING (true);\n"
    "CREATE POLICY sp_ingest_status ON public.enrichment_status TO suckerpot_ingest USING (true);\n"
)


def _restore_roles(
    sb: Sandbox, postdata: str, env: str = "", existing: str = ""
) -> tuple[int, str]:
    (sb.shim / "docker").rename(sb.shim / "docker.orig")
    (sb.shim / "docker").write_text(DB_WRAPPER)
    (sb.shim / "docker").chmod(0o755)
    (sb.shim / "postdata").write_text(postdata)
    (sb.shim / "existing-roles").write_text(existing)
    sb.write_env(BASE_ENV + env)
    dump = sb.root / "x.dump"
    dump.write_text("dump")
    proc = sb.run("scripts/restore-db.sh", "--yes", str(dump))
    return proc.returncode, proc.stdout + proc.stderr


def _created(sb: Sandbox) -> list[str]:
    return [c for c in sb.calls() if "CREATE ROLE" in c]


def test_restore_creates_only_the_nodes_missing_roles(sandbox: Sandbox) -> None:
    rc, out = _restore_roles(
        sandbox, POSTDATA.format(api="suckerpot_api"), existing="suckerpot_ingest"
    )
    assert rc == 1 and "could not create the side database" in out
    assert "creating the missing database role suckerpot_api" in out
    created = _created(sandbox)
    assert len(created) == 1 and 'CREATE ROLE "suckerpot_api" NOLOGIN' in created[0]


def test_restore_takes_the_role_names_from_env_file(sandbox: Sandbox) -> None:
    _rc, out = _restore_roles(
        sandbox, POSTDATA.format(api="dash_ro"), env="POSTGRES_API_USER=dash_ro\n"
    )
    assert "creating the missing database role dash_ro" in out
    assert len(_created(sandbox)) == 2


def test_restore_refuses_a_missing_role_that_is_not_the_nodes(sandbox: Sandbox) -> None:
    rc, out = _restore_roles(sandbox, POSTDATA.format(api="intruder"))
    assert rc == 1
    assert '"intruder"' in out and "not one of this node's roles" in out
    assert "POSTGRES_API_USER" in out and "Nothing was changed" in out
    assert not _created(sandbox)


def test_restore_accepts_a_foreign_role_that_already_exists(sandbox: Sandbox) -> None:
    _rc, out = _restore_roles(sandbox, POSTDATA.format(api="legacy"), existing="legacy")
    assert "not one of this node's roles" not in out
    assert [c for c in _created(sandbox) if "suckerpot_ingest" in c]


def test_restore_refuses_a_reserved_pg_role(sandbox: Sandbox) -> None:
    rc, out = _restore_roles(sandbox, POSTDATA.format(api="pg_monitor"), existing="pg_monitor")
    assert rc == 1 and "reserved" in out
    assert not _created(sandbox)


def test_restore_refuses_a_bad_volume_prefix(sandbox: Sandbox) -> None:
    sandbox.write_env(
        BASE_ENV.replace("SUCKERPOT_VOLUME_PREFIX=demo", "SUCKERPOT_VOLUME_PREFIX=../x")
    )
    proc = sandbox.run("scripts/restore-db.sh", "--yes", "latest")
    assert proc.returncode == 2
    assert "SUCKERPOT_VOLUME_PREFIX must match" in proc.stderr
    assert not sandbox.docker_calls()


def test_restore_creates_missing_roles_before_pg_restore_and_never_with_login() -> None:
    text = (ROOT / "scripts" / "restore-db.sh").read_text()
    create_role = text.index('CREATE ROLE \\"$r\\" NOLOGIN')
    assert create_role < text.index("pg_restore -h 127.0.0.1")
    assert "LOGIN PASSWORD" not in text


# ------------------------------------------------------------- link-init and the Valkey image


def _core_env(mode: str) -> str:
    extra = (
        "SUCKERPOT_INSTALL_MODE=images\nSUCKERPOT_VERSION=v0.16.2\n"
        "SUCKERPOT_IMAGE_PREFIX=ghcr.io/selfhostr/suckerpot\n"
        if mode == "images"
        else ""
    )
    return (
        BASE_ENV
        + extra
        + "SUCKERPOT_ROLE=core\nSENSORS_LINK_BIND=192.0.2.1\n"
        + "COMPOSE_FILE=docker-compose.yml:docker-compose.core.yml\n"
    )


def test_link_init_verifies_and_pulls_a_missing_valkey_image(sandbox: Sandbox) -> None:
    wrap_docker(sandbox)
    sandbox.write_env(_core_env("images"))
    (sandbox.shim / "missing-images").write_text("ghcr.io/selfhostr/suckerpot-redis:v0.16.2\n")
    stub = sandbox.root / "scripts" / "verify-images.sh"
    stub.write_text('echo "verify-images $*" >> "$SHIM_LOG"; touch "$SHIM_DIR/pulled"\n')
    proc = sandbox.run("scripts/split.sh", "link-init")
    assert "verify-images --pull --only redis v0.16.2" in sandbox.calls()
    # The certificate step ran on the verified image (the fake openssl output is not a
    # certificate, so link-init stops after that; the order is what matters here).
    calls = sandbox.calls()
    pull = calls.index("verify-images --pull --only redis v0.16.2")
    assert any(
        "--entrypoint /bin/sh ghcr.io/selfhostr/suckerpot-redis:v0.16.2" in c for c in calls[pull:]
    )
    assert "not on this host yet" not in proc.stderr


def test_link_init_stops_when_the_valkey_image_does_not_verify(sandbox: Sandbox) -> None:
    wrap_docker(sandbox)
    sandbox.write_env(_core_env("images"))
    (sandbox.shim / "missing-images").write_text("ghcr.io/selfhostr/suckerpot-redis:v0.16.2\n")
    stub = sandbox.root / "scripts" / "verify-images.sh"
    stub.write_text('echo "verify-images $*" >> "$SHIM_LOG"; exit 1\n')
    proc = sandbox.run("scripts/split.sh", "link-init")
    assert proc.returncode != 0
    assert "could not be verified and pulled" in proc.stderr
    assert not any("--entrypoint /bin/sh" in c for c in sandbox.calls())
    assert "SENSORS_LINK_TLS_CERT" not in (sandbox.root / ".env").read_text()


def test_link_init_builds_a_missing_valkey_image_from_source(sandbox: Sandbox) -> None:
    wrap_docker(sandbox)
    sandbox.write_env(_core_env("source"))
    (sandbox.shim / "missing-images").write_text("local/demo-redis:dev\n")
    sandbox.run("scripts/split.sh", "link-init")
    # Built with the base file only: the core overlay cannot render before the certificate exists.
    assert "docker compose build redis COMPOSE_FILE=docker-compose.yml" in sandbox.calls()


def test_link_init_with_the_image_present_fetches_nothing(sandbox: Sandbox) -> None:
    wrap_docker(sandbox)
    sandbox.write_env(_core_env("images"))
    sandbox.run("scripts/split.sh", "link-init")
    calls = sandbox.calls()
    assert not any(c.startswith("verify-images") or "compose build" in c for c in calls)


def test_verify_images_on_a_core_without_certificate_points_at_link_init(sandbox: Sandbox) -> None:
    sandbox.write_env(_core_env("images"))
    # `docker compose config` fails, as it does without SENSORS_LINK_TLS_CERT.
    (sandbox.shim / "docker").rename(sandbox.shim / "docker.orig")
    (sandbox.shim / "docker").write_text(
        '#!/bin/sh\ncase "$*" in "compose config"*) exit 15 ;; esac\nexec "$SHIM_DIR/docker.orig" "$@"\n'
    )
    (sandbox.shim / "docker").chmod(0o755)
    proc = sandbox.run("scripts/verify-images.sh", "--pull", "v0.16.2")
    assert proc.returncode != 0
    assert "split.sh link-init first" in proc.stderr


def test_export_of_a_source_core_says_how_to_switch(sandbox: Sandbox) -> None:
    sandbox.write_env(_core_env("source") + "SENSORS_LINK_CA=Y2E=\nSENSORS_LINK_TLS_CERT=Y2U=\n")
    proc = sandbox.run("scripts/split.sh", "export", str(sandbox.root / "s.env"))
    assert proc.returncode == 0, proc.stderr
    assert "update.sh --images" in proc.stdout
    sandbox.write_env(_core_env("images") + "SENSORS_LINK_CA=Y2E=\nSENSORS_LINK_TLS_CERT=Y2U=\n")
    proc = sandbox.run("scripts/split.sh", "export", str(sandbox.root / "s.env"), "--force")
    assert proc.returncode == 0, proc.stderr
    assert "update.sh --images" not in proc.stdout
    assert "SUCKERPOT_INSTALL_MODE=images" in (sandbox.root / "s.env").read_text()


# ------------------------------------------------------------- update.sh --images


def _env_values(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text().splitlines():
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            out[k] = v
    return out


def _source_env(sb: Sandbox) -> None:
    prepare(sb, mode="source")
    # A source install has no image prefix and no version in .env.
    sb.write_env(
        "\n".join(
            line
            for line in UPDATE_ENV.replace("images", "source").splitlines()
            if not line.startswith("SUCKERPOT_VERSION=")
        )
        + "\n"
    )


def test_update_images_switches_a_source_install(sandbox: Sandbox) -> None:
    _source_env(sandbox)
    rc, out = run_update(sandbox, "--yes", "--images")
    assert rc == 0, out
    env = _env_values(sandbox.root / ".env")
    assert env["SUCKERPOT_INSTALL_MODE"] == "images"
    assert env["SUCKERPOT_IMAGE_PREFIX"] == "ghcr.io/selfhostr/suckerpot"
    assert env["SUCKERPOT_VERSION"] == "v0.9.0"
    calls = "\n".join(sandbox.calls())
    # The images-mode gates ran: signed manifest, signatures, pull by digest; nothing was built.
    assert "verify-release v0.9.0" in calls
    assert "docker pull --quiet ghcr.io/selfhostr/suckerpot-api@sha256:" in calls
    assert "docker compose build" not in calls
    assert "docker compose up -d --no-build --pull never --wait" in calls
    state = (sandbox.root / ".suckerpot-state" / "last-update.json").read_text()
    assert '"mode": "source"' in state
    assert '"switched_to_images": "1"' in state
    assert '"image_prefix_before": ""' in state


def test_update_images_switches_even_when_already_on_the_release(sandbox: Sandbox) -> None:
    _source_env(sandbox)
    sandbox.git_set("describe", "v0.9.0")
    sandbox.git_set("head", "b" * 40)
    rc, out = run_update(sandbox, "--yes", "--images", "v0.9.0")
    assert rc == 0, out
    assert "Nothing to update" not in out
    assert _env_values(sandbox.root / ".env")["SUCKERPOT_INSTALL_MODE"] == "images"


def test_update_images_on_an_images_node_changes_nothing_more(sandbox: Sandbox) -> None:
    prepare(sandbox)
    rc, out = run_update(sandbox, "--yes", "--images")
    assert rc == 0, out
    assert "already runs the release images" in out
    assert (
        '"switched_to_images": "0"'
        in (sandbox.root / ".suckerpot-state" / "last-update.json").read_text()
    )


def test_update_images_is_refused_with_skip_verify(sandbox: Sandbox) -> None:
    _source_env(sandbox)
    rc, out = run_update(sandbox, "--yes", "--images", "--skip-verify")
    assert rc == 2 and "--skip-verify" in out
    assert not any("backup-service.sh" in c for c in sandbox.calls())


def test_update_images_refuses_a_release_without_signed_manifest(sandbox: Sandbox) -> None:
    _source_env(sandbox)
    sandbox.env["SHIM_RELEASE_RC"] = "3"
    rc, out = run_update(sandbox, "--yes", "--images")
    assert rc == 1 and "no signed release manifest" in out
    assert not any("backup-service.sh" in c for c in sandbox.calls())
    assert _env_values(sandbox.root / ".env")["SUCKERPOT_INSTALL_MODE"] == "source"


def test_update_images_refuses_an_older_release(sandbox: Sandbox) -> None:
    _source_env(sandbox)
    sandbox.git_set("describe", "v0.8.0-4-gabcdef1")
    rc, out = run_update(sandbox, "--yes", "--images", "v0.7.0")
    assert rc == 1 and "older than the release this source install is on" in out
    assert not any("backup-service.sh" in c for c in sandbox.calls())
    # The same release (a source build ahead of its tag) is fine.
    rc, out = run_update(sandbox, "--yes", "--images", "v0.8.0")
    assert "older than" not in out


def test_update_images_is_refused_with_auto(sandbox: Sandbox) -> None:
    _source_env(sandbox)
    rc, out = run_update(sandbox, "--auto", "--images")
    assert rc == 2
    assert "--images" in out


def test_update_images_failing_verification_keeps_the_source_settings_recoverable(
    sandbox: Sandbox,
) -> None:
    _source_env(sandbox)
    sandbox.env["SHIM_RELEASE_RC"] = "1"
    rc, _ = run_update(sandbox, "--yes", "--images")
    assert rc != 0
    assert _env_values(sandbox.root / ".env")["SUCKERPOT_INSTALL_MODE"] == "source"


def test_rollback_after_a_switch_goes_back_to_the_source_build(sandbox: Sandbox) -> None:
    _source_env(sandbox)
    rc, out = run_update(sandbox, "--yes", "--images")
    assert rc == 0, out
    (sandbox.root / "scripts" / "restore-db.sh").write_text('echo "restore-db $*" >> "$SHIM_LOG"\n')
    log_before = len(sandbox.calls())
    proc = sandbox.run("scripts/rollback.sh", "--yes", "--keep-db")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "back from the release images to the source build" in proc.stdout
    env = _env_values(sandbox.root / ".env")
    assert env["SUCKERPOT_INSTALL_MODE"] == "source"
    assert "SUCKERPOT_IMAGE_PREFIX" not in env and "SUCKERPOT_VERSION" not in env
    calls = sandbox.calls()[log_before:]
    assert "docker compose build" in calls
    assert not any("cosign" in c for c in calls)


def test_rollback_refuses_a_switch_recorded_on_an_images_state(sandbox: Sandbox) -> None:
    prepare(sandbox)
    state = sandbox.root / ".suckerpot-state"
    state.mkdir(exist_ok=True)
    (state / "last-update.json").write_text(
        "{\n"
        '  "from_version": "v0.8.0",\n'
        f'  "from_ref": "{"a" * 40}",\n'
        '  "mode": "images",\n'
        '  "switched_to_images": "1",\n'
        '  "dump": "suckerpot-preupdate-20261101T020000Z.dump",\n'
        '  "completed": false,\n}\n'
    )
    proc = sandbox.run("scripts/rollback.sh", "--yes", "--keep-db")
    assert proc.returncode != 0
    assert "not from a source install" in proc.stderr


# ------------------------------------------------------------- why a start failed


def _hint(sb: Sandbox, mode: str = "images") -> str:
    probe = sb.root / "hint-probe.sh"
    probe.write_text(
        'cd "$(dirname "$0")"\n. scripts/lib/engine.sh\n. scripts/lib/upcheck.sh\n'
        f"up_failure_hint {mode} 1700000000\n"
    )
    proc = sb.run("hint-probe.sh")
    assert proc.returncode == 0, proc.stderr
    return proc.stderr


def test_hint_names_the_services_killed_for_lack_of_memory(sandbox: Sandbox) -> None:
    wrap_docker(sandbox)
    sandbox.write_env(BASE_ENV)
    (sandbox.shim / "events").write_text(
        "die 137 sensor-ssh\noom  sensor-web\ndie 0 migrate\ndie 1 sensor-adb\n"
    )
    (sandbox.shim / "meminfo").write_text("MemTotal:        1000000 kB\n")
    out = _hint(sandbox)
    assert "killed for lack of memory" in out
    assert "  sensor-ssh" in out and "  sensor-web" in out
    assert "migrate" not in out and "sensor-adb" not in out
    assert "976 MiB" in out
    assert "2 GiB" in out
    assert "missing locally" not in out
    events = next(c for c in sandbox.calls() if c.startswith("docker events "))
    assert "--since 1700000000" in events and "label=com.docker.compose.project=demo" in events


def test_hint_reads_a_container_still_marked_oomkilled(sandbox: Sandbox) -> None:
    wrap_docker(sandbox)
    sandbox.write_env(BASE_ENV)
    (sandbox.shim / "ids").write_text("abc\ndef\n")
    (sandbox.shim / "inspect").write_text("true sensor-rdp\nfalse api\n")
    out = _hint(sandbox)
    assert "  sensor-rdp" in out and "api" not in out.split("memory")[1]


def test_hint_names_the_missing_images_when_nothing_was_killed(sandbox: Sandbox) -> None:
    wrap_docker(sandbox)
    sandbox.write_env(BASE_ENV)
    (sandbox.shim / "images").write_text(
        "ghcr.io/selfhostr/suckerpot-api:v0.16.2\nghcr.io/selfhostr/suckerpot-ingest:v0.16.2\n"
    )
    (sandbox.shim / "missing-images").write_text("ghcr.io/selfhostr/suckerpot-api:v0.16.2\n")
    out = _hint(sandbox)
    assert "missing locally" in out and "suckerpot-api:v0.16.2" in out
    assert "suckerpot-ingest" not in out
    assert "just update" in out


def test_hint_without_a_known_cause_points_at_ps_and_logs(sandbox: Sandbox) -> None:
    wrap_docker(sandbox)
    sandbox.write_env(BASE_ENV)
    assert "just ps, then just logs" in _hint(sandbox)
    # Source mode never talks about release images.
    (sandbox.shim / "missing-images").write_text("local/demo-api:dev\n")
    (sandbox.shim / "images").write_text("local/demo-api:dev\n")
    assert "missing locally" not in _hint(sandbox, mode="source")


def test_compose_fresh_reports_memory_kills_instead_of_a_missing_image(sandbox: Sandbox) -> None:
    wrap_docker(sandbox)
    sandbox.write_env(BASE_ENV + "SUCKERPOT_INSTALL_MODE=images\n")
    sandbox.env["SHIM_UP_RC"] = "1"
    (sandbox.shim / "events").write_text("die 137 sensor-telnet\n")
    proc = sandbox.run("scripts/compose-fresh.sh", "up", "-d", "--wait")
    assert proc.returncode == 1
    assert "killed for lack of memory" in proc.stderr and "sensor-telnet" in proc.stderr
    assert "just update" not in proc.stderr.replace("just update would not help", "")


def test_just_up_explains_a_failed_start() -> None:
    recipe = (ROOT / "justfile").read_text().split("\nup *flags:", 1)[1].split("\n\n", 1)[0]
    assert ". scripts/lib/upcheck.sh" in recipe
    assert "up_with_hint images -d --no-build --pull never --wait" in recipe
    assert "up_with_hint source -d --build --wait" in recipe
    assert "an image is missing locally" not in recipe
