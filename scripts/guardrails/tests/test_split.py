"""M39 split node: the core and sensors overlays, check-role.sh, split.sh, update.sh on a sensors
host and the link rules of the host firewall (docs/dev/design/m39.md)."""

import copy
import os
import re
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import Sandbox
from test_firewall import _chain, render
from test_scripts import PATH

from suckerpot_guardrails import (
    active_services,
    check_bridge_names,
    check_compose,
    check_split,
    check_split_overlay,
    load_compose,
)

ROOT = Path(__file__).resolve().parents[3]
BASE = ROOT / "docker-compose.yml"
LOWMEM = ROOT / "docker-compose.lowmem.yml"
CORE = ROOT / "docker-compose.core.yml"
SENSORS = ROOT / "docker-compose.sensors.yml"
SENSOR_NAMES = "ssh rdp telnet web redis docker mysql mssql adb smb sip synology".split()
LINK_NAMES = {"corelink", "sensorlink", "sensors-link", "link-backend", "link-uplink"}

# --- Compose renderings ------------------------------------------------------------------------


def test_role_all_renders_exactly_as_before() -> None:
    """The base file knows nothing of the split: role all is today's stack, unchanged."""
    base = load_compose([BASE])
    assert not LINK_NAMES & (set(base["services"]) | set(base["networks"]))
    text = BASE.read_text()
    assert "SENSORS_LINK" not in text and "REDIS_TLS" not in text and "EVENTS_RETRY" not in text
    for svc in base["services"].values():
        assert "remote-sensors" not in (svc.get("profiles") or [])
        assert "core" not in (svc.get("profiles") or [])


@pytest.mark.parametrize("files", [[BASE, CORE], [BASE, LOWMEM, CORE]], ids=["core", "lowmem"])
@pytest.mark.parametrize("profiles", [[], ["egress"]], ids=["no-vpn", "egress"])
def test_core_rendering(files: list[Path], profiles: list[str]) -> None:
    compose = load_compose(files)
    assert check_compose(compose) == []
    assert check_bridge_names(compose) == []
    assert check_split(compose, "core", profiles) == []
    active = active_services(compose, profiles)
    assert not {n for n in active if n.startswith("sensor-")}
    assert {"redis", "db", "migrate", "backup", "ingest", "api", "corelink"} <= active


def test_sensors_rendering() -> None:
    compose = load_compose([BASE, SENSORS])
    assert check_compose(compose) == []
    assert check_bridge_names(compose) == []
    assert check_split(compose, "sensors") == []
    active = active_services(compose, [])
    assert active == {f"sensor-{s}" for s in SENSOR_NAMES} | {"sensorlink"}
    services = compose["services"]
    # Each sensor keeps its own internal network and its own Valkey user.
    for s in SENSOR_NAMES:
        svc = services[f"sensor-{s}"]
        assert set(svc["networks"]) == {"ingress", f"sensors-{s}"}
        assert svc["environment"]["REDIS_USER"] == f"sensor-{s}"
        assert svc["environment"]["EVENTS_RETRY"] == "1"
        assert svc["depends_on"] == {"sensorlink": {"condition": "service_started"}}
    link = services["sensorlink"]
    assert "ports" not in link
    for s in SENSOR_NAMES:
        assert link["networks"][f"sensors-{s}"] == {"aliases": ["redis"]}


@pytest.mark.parametrize("role,overlay", [("core", CORE), ("sensors", SENSORS)])
def test_overlays_only_change_the_allowed_keys(role: str, overlay: Path) -> None:
    base = load_compose([BASE])
    assert check_split_overlay(base, load_compose([overlay]), role) == []
    merged = load_compose([BASE, overlay])
    allowed = {
        "core": {("redis", "environment"), ("redis", "networks")}
        | {(f"sensor-{s}", "profiles") for s in SENSOR_NAMES},
        "sensors": {(n, "profiles") for n in ("redis", "db", "migrate", "backup", "ingest", "api")}
        | {(f"sensor-{s}", k) for s in SENSOR_NAMES for k in ("environment", "depends_on")},
    }[role]
    for name, svc in base["services"].items():
        for key, value in svc.items():
            if (name, key) not in allowed:
                assert merged["services"][name].get(key) == value, (name, key)
    for name, cfg in base["networks"].items():
        assert merged["networks"][name] == cfg
    assert merged["volumes"] == base["volumes"]


def test_core_publishes_only_on_the_tunnel_address() -> None:
    core = load_compose([BASE, CORE])["services"]["corelink"]
    assert core["ports"] == [
        "${SENSORS_LINK_BIND:?SENSORS_LINK_BIND must be set in .env (the tunnel address of the core)}"
        ":${SENSORS_LINK_PORT:-6379}:6379"
    ]
    assert (core["environment"]["RELAY_TARGET_HOST"], core["environment"]["RELAY_TARGET_PORT"]) == (
        "redis",
        "6380",
    )


def _broken(files: list[Path], mutate: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    compose = copy.deepcopy(load_compose(files))
    mutate(compose)
    return compose


@pytest.mark.parametrize(
    "files,mutate,message",
    [
        (
            [BASE, CORE],
            lambda c: c["services"]["corelink"].update(ports=["0.0.0.0:6379:6379"]),
            "SENSORS_LINK_BIND only",
        ),
        (
            [BASE, CORE],
            lambda c: c["services"]["redis"]["networks"].append("sensors-link"),
            "non-internal network 'sensors-link'",
        ),
        (
            [BASE, CORE],
            lambda c: c["services"]["corelink"]["environment"].update(RELAY_TARGET_PORT="6379"),
            "redis:6380",
        ),
        (
            [BASE, SENSORS],
            lambda c: c["services"]["sensor-ssh"].update(networks=["ingress", "link-uplink"]),
            "link-uplink",
        ),
        (
            [BASE, SENSORS],
            lambda c: c["services"]["sensorlink"].update(ports=["0.0.0.0:6379:6379"]),
            "must not publish ports",
        ),
        (
            [BASE, SENSORS],
            lambda c: c["services"]["sensorlink"]["networks"].update({"backend": None}),
            "sensor networks only",
        ),
    ],
)
def test_mistakes_are_caught(
    files: list[Path], mutate: Callable[[dict[str, Any]], None], message: str
) -> None:
    compose = _broken(files, mutate)
    role = "core" if CORE in files else "sensors"
    problems = check_compose(compose) + check_split(compose, role)
    assert any(message in p for p in problems), problems


def test_sensors_overlay_cannot_add_a_service() -> None:
    overlay = load_compose([SENSORS])
    overlay["services"]["extra"] = {"image": "x"}
    assert check_split_overlay(load_compose([BASE]), overlay, "sensors")


# --- check-role.sh -----------------------------------------------------------------------------

CORE_ENV = {
    "SUCKERPOT_ROLE": "core",
    "COMPOSE_FILE": "docker-compose.yml:docker-compose.core.yml",
    "SENSORS_LINK_BIND": "192.0.2.1",
    "SENSORS_LINK_TLS_CERT": "Y2VydA==",
    "SENSORS_LINK_TLS_KEY": "a2V5",
    "SENSORS_LINK_CA": "Y2E=",
}
SENSORS_ENV = {
    "SUCKERPOT_ROLE": "sensors",
    "COMPOSE_FILE": "docker-compose.yml:docker-compose.sensors.yml",
    "SENSORS_LINK_HOST": "192.0.2.1",
    "SENSORS_LINK_CA": "Y2E=",
}


def _role(tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    (tmp_path / "scripts").mkdir(exist_ok=True)
    script = tmp_path / "scripts" / "check-role.sh"
    script.write_bytes((ROOT / "scripts" / "check-role.sh").read_bytes())
    return subprocess.run(  # noqa: S603
        ["/bin/sh", str(script)],
        env={"PATH": PATH, **env},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_check_role_accepts_the_three_layouts(tmp_path: Path) -> None:
    assert _role(tmp_path).returncode == 0
    assert (
        _role(tmp_path, COMPOSE_FILE="docker-compose.yml:docker-compose.lowmem.yml").returncode == 0
    )
    assert _role(tmp_path, **CORE_ENV).returncode == 0
    assert _role(tmp_path, **{**CORE_ENV, "COMPOSE_PROFILES": "egress"}).returncode == 0
    assert _role(tmp_path, **SENSORS_ENV).returncode == 0


@pytest.mark.parametrize(
    "env,message",
    [
        ({"COMPOSE_FILE": "docker-compose.yml:docker-compose.core.yml"}, "SUCKERPOT_ROLE is all"),
        ({"SUCKERPOT_ROLE": "both"}, "must be all, core or sensors"),
        ({**CORE_ENV, "COMPOSE_FILE": "docker-compose.yml"}, "needs docker-compose.core.yml"),
        ({**CORE_ENV, "SENSORS_LINK_BIND": "0.0.0.0"}, "SENSORS_LINK_BIND"),  # noqa: S104
        ({**CORE_ENV, "SENSORS_LINK_BIND": "127.0.0.1"}, "SENSORS_LINK_BIND"),
        ({**CORE_ENV, "SENSORS_LINK_BIND": "192.0.2.300"}, "SENSORS_LINK_BIND"),
        ({**CORE_ENV, "SENSORS_LINK_PORT": "8443"}, "DASHBOARD_PORT must differ"),
        ({**CORE_ENV, "SENSORS_LINK_PORT": "2200", "ADMIN_SSH_PORT": "2200"}, "admin SSH"),
        ({**CORE_ENV, "SENSORS_LINK_TLS_KEY": ""}, "SENSORS_LINK_TLS_KEY is missing"),
        ({**CORE_ENV, "SUCKERPOT_STACK_MODE": "participant"}, "full install"),
        ({**CORE_ENV, "COMPOSE_PROFILES": "egress,remote-sensors"}, "remote-sensors"),
        ({**SENSORS_ENV, "COMPOSE_PROFILES": "egress"}, "COMPOSE_PROFILES must be empty"),
        ({**SENSORS_ENV, "SENSORS_LINK_HOST": "core.example.org"}, "SENSORS_LINK_HOST"),
        ({**SENSORS_ENV, "SENSORS_LINK_CA": ""}, "SENSORS_LINK_CA is missing"),
        (
            {
                **SENSORS_ENV,
                "COMPOSE_FILE": SENSORS_ENV["COMPOSE_FILE"] + ":docker-compose.core.yml",
            },
            "must not list docker-compose.core.yml",
        ),
    ],
)
def test_check_role_refuses(tmp_path: Path, env: dict[str, str], message: str) -> None:
    result = _role(tmp_path, **env)
    assert result.returncode == 1
    assert message in result.stderr
    # Names only, never a value.
    for value in ("Y2VydA==", "a2V5"):
        assert value not in result.stderr


# --- split.sh ----------------------------------------------------------------------------------

SECRETS = {
    "POSTGRES_PASSWORD": "owner-secret-aaaaaaaaaaaaaaaaaaaaaaaa",
    "POSTGRES_INGEST_PASSWORD": "ingest-db-secret-bbbbbbbbbbbbbbbbbbbb",
    "REDIS_PASSWORD": "valkey-admin-secret-cccccccccccccccccc",
    "REDIS_INGEST_PASSWORD": "valkey-ingest-secret-dddddddddddddddd",
    "REDIS_HEALTH_PASSWORD": "valkey-health-secret-eeeeeeeeeeeeeeee",
    "REDIS_DEMO_PASSWORD": "valkey-demo-secret-ffffffffffffffffff",
    "SESSION_SECRET": "session-secret-gggggggggggggggggggggggg",
    "ADMIN_PASSWORD_HASH": "'$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$aGFzaA'",
    "SENSORS_LINK_TLS_KEY": "UFJJVkFURUtFWS1zZWNyZXQtaGhoaGhoaGho",  # gitleaks:allow (a fake value: the test checks it never leaves the core)
    "VPN_WG_PRIVATE_KEY": "wg-private-key-secret-iiiiiiiiiiiiii",
}


def _core_env() -> str:
    lines = [
        "COMPOSE_PROJECT_NAME=demo",
        "SUCKERPOT_VOLUME_PREFIX=demo",
        "SUCKERPOT_INSTALL_MODE=images",
        "SUCKERPOT_IMAGE_PREFIX=ghcr.io/selfhostr/suckerpot",
        "SUCKERPOT_VERSION=v0.16.0",
        "SUCKERPOT_STACK_MODE=full",
        "COMPOSE_PROFILES=egress",
        "SSH_BANNER='SSH-2.0-OpenSSH_9.6p1 Ubuntu-3ubuntu13.14'",
        "SSH_HOST_PORT=22",
        "DASHBOARD_PORT=8443",
        "SENSORS_LINK_TLS_CERT=Q0VSVElGSUNBVEU=",
        "SENSORS_LINK_CA=Q0EtQ0VSVElGSUNBVEU=",
    ]
    lines += [f"{k}={v}" for k, v in SECRETS.items()]
    for s in SENSOR_NAMES:
        on = 0 if s in ("rdp", "smb") else 1
        lines.append(f"SENSOR_{s.upper()}={on}")
        lines.append(f"REDIS_SENSOR_{s.upper()}_PASSWORD=sensor-{s}-password-0123456789")
    return "\n".join(lines) + "\n"


def _env(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text().splitlines():
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            out[k] = v
    return out


def test_role_core_writes_the_role_and_the_overlay(sandbox: Sandbox) -> None:
    sandbox.write_env(_core_env() + "COMPOSE_FILE=docker-compose.yml:docker-compose.lowmem.yml\n")
    proc = sandbox.run("scripts/split.sh", "role", "core", "--bind", "192.0.2.1")
    assert proc.returncode == 0, proc.stderr
    env = _env(sandbox.root / ".env")
    assert env["SUCKERPOT_ROLE"] == "core"
    assert env["SENSORS_LINK_BIND"] == "192.0.2.1"
    assert env["COMPOSE_FILE"] == (
        "docker-compose.yml:docker-compose.lowmem.yml:docker-compose.core.yml"
    )
    # And back: the overlay goes, the low-memory one stays.
    proc = sandbox.run("scripts/split.sh", "role", "all")
    assert proc.returncode == 0, proc.stderr
    env = _env(sandbox.root / ".env")
    assert env["COMPOSE_FILE"] == "docker-compose.yml:docker-compose.lowmem.yml"
    assert env["SUCKERPOT_ROLE"] == "all"


def test_role_all_removes_the_corelink_relay(sandbox: Sandbox) -> None:
    """corelink is only in the core overlay: `just up` without it would leave it running, still
    published on the tunnel address. role all removes it by its compose labels."""
    sandbox.write_env(
        _core_env()
        + "SUCKERPOT_ROLE=core\nSENSORS_LINK_BIND=192.0.2.1\n"
        + "COMPOSE_FILE=docker-compose.yml:docker-compose.core.yml\n"
    )
    sandbox.env["SHIM_SERVICE_CONTAINERS"] = "corelink=c0ffee redis=beef01"
    sandbox.env["SHIM_NETWORKS"] = "net0001"
    proc = sandbox.run("scripts/split.sh", "role", "all")
    assert proc.returncode == 0, proc.stderr
    calls = sandbox.docker_calls()
    assert (
        "docker ps -aq --filter label=com.docker.compose.project=demo"
        " --filter label=com.docker.compose.service=corelink"
    ) in calls
    assert "docker rm -f c0ffee" in calls
    assert not any("beef01" in c for c in calls)  # only corelink, never by name
    assert (
        "docker network ls -q --filter label=com.docker.compose.project=demo"
        " --filter label=com.docker.compose.network=sensors-link"
    ) in calls
    assert "docker network rm net0001" in calls
    assert "corelink" in proc.stdout
    assert _env(sandbox.root / ".env")["COMPOSE_FILE"] == "docker-compose.yml"


def test_role_all_without_a_corelink_removes_nothing(sandbox: Sandbox) -> None:
    sandbox.write_env(_core_env() + "SUCKERPOT_ROLE=core\n")
    proc = sandbox.run("scripts/split.sh", "role", "all")
    assert proc.returncode == 0, proc.stderr
    assert not any(c.startswith(("docker rm", "docker network")) for c in sandbox.docker_calls())
    assert "corelink" not in proc.stdout


def test_role_core_removes_the_local_sensors(sandbox: Sandbox) -> None:
    sandbox.write_env(_core_env())
    sandbox.env["SHIM_SERVICE_CONTAINERS"] = "sensor-ssh=aa01 sensor-web=bb02 corelink=cc03"
    proc = sandbox.run("scripts/split.sh", "role", "core", "--bind", "192.0.2.1")
    assert proc.returncode == 0, proc.stderr
    calls = sandbox.docker_calls()
    assert "docker rm -f aa01" in calls and "docker rm -f bb02" in calls
    assert "docker rm -f cc03" not in calls
    assert "removed 2 sensor service(s)" in proc.stdout


@pytest.mark.parametrize(
    "args", [["--bind"], ["--port"], ["--bind", "192.0.2.1", "--port"], ["--bind", "--port", "1"]]
)
def test_role_core_says_which_option_lacks_a_value(sandbox: Sandbox, args: list[str]) -> None:
    sandbox.write_env(_core_env())
    proc = sandbox.run("scripts/split.sh", "role", "core", *args)
    assert proc.returncode == 1
    assert "needs a value" in proc.stderr
    assert "SUCKERPOT_ROLE" not in (sandbox.root / ".env").read_text()


@pytest.mark.parametrize("bind", ["0.0.0.0", "127.0.0.1", "", "core.example.org"])  # noqa: S104
def test_role_core_refuses_a_bad_bind(sandbox: Sandbox, bind: str) -> None:
    sandbox.write_env(_core_env())
    proc = sandbox.run("scripts/split.sh", "role", "core", "--bind", bind)
    assert proc.returncode != 0
    assert "SUCKERPOT_ROLE" not in (sandbox.root / ".env").read_text()


def _exported(sandbox: Sandbox) -> tuple[Path, subprocess.CompletedProcess[str]]:
    sandbox.write_env(
        _core_env()
        + "SUCKERPOT_ROLE=core\nSENSORS_LINK_BIND=192.0.2.1\n"
        + "COMPOSE_FILE=docker-compose.yml:docker-compose.core.yml\n"
    )
    out = sandbox.root / "sp-sensors.env"
    return out, sandbox.run("scripts/split.sh", "export", str(out))


def test_export_carries_only_what_a_sensors_host_needs(sandbox: Sandbox) -> None:
    out, proc = _exported(sandbox)
    assert proc.returncode == 0, proc.stderr
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    text = out.read_text()
    env = _env(out)
    for value in SECRETS.values():
        assert value.strip("'") not in text
    for name in SECRETS:
        assert name not in env
    assert env["SUCKERPOT_ROLE"] == "sensors"
    assert env["SENSORS_LINK_HOST"] == "192.0.2.1"
    assert env["SENSORS_LINK_CA"] == "Q0EtQ0VSVElGSUNBVEU="
    assert env["SSH_BANNER"] == "'SSH-2.0-OpenSSH_9.6p1 Ubuntu-3ubuntu13.14'"
    assert env["SENSOR_RDP"] == "0"
    # Passwords of the enabled sensors only.
    passwords = {k for k in env if k.startswith("REDIS_SENSOR_")}
    want = {f"REDIS_SENSOR_{s.upper()}_PASSWORD" for s in SENSOR_NAMES if s not in ("rdp", "smb")}
    assert passwords == want
    assert "COMPOSE_PROFILES" not in env
    # Nothing secret on the terminal.
    for value in [*SECRETS.values(), "sensor-ssh-password-0123456789", "Q0EtQ0VSVElGSUNBVEU="]:
        assert value not in proc.stdout + proc.stderr


def test_export_takes_force_before_or_after_the_file(sandbox: Sandbox) -> None:
    out, proc = _exported(sandbox)
    assert proc.returncode == 0, proc.stderr
    proc = sandbox.run("scripts/split.sh", "export", str(out))
    assert proc.returncode != 0 and "exists" in proc.stderr
    proc = sandbox.run("scripts/split.sh", "export", "--force", str(out))
    assert proc.returncode == 0, proc.stderr
    assert not (sandbox.root / "--force").exists()
    proc = sandbox.run("scripts/split.sh", "export", "--forse", str(out))
    assert proc.returncode != 0 and "unknown argument" in proc.stderr
    proc = sandbox.run("scripts/split.sh", "export", str(out), "other")
    assert proc.returncode != 0 and "usage" in proc.stderr


def test_export_needs_the_core_role_and_the_certificate(sandbox: Sandbox) -> None:
    sandbox.write_env(_core_env())
    proc = sandbox.run("scripts/split.sh", "export", str(sandbox.root / "x.env"))
    assert proc.returncode != 0 and "core" in proc.stderr
    assert not (sandbox.root / "x.env").exists()


def test_import_builds_a_sensors_env(sandbox: Sandbox, tmp_path: Path) -> None:
    out, proc = _exported(sandbox)
    assert proc.returncode == 0, proc.stderr
    exported = tmp_path / "sp-sensors.env"
    exported.write_bytes(out.read_bytes())
    (sandbox.root / ".env").unlink()
    proc = sandbox.run("scripts/split.sh", "import", str(exported))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    path = sandbox.root / ".env"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    env = _env(path)
    assert env["SUCKERPOT_ROLE"] == "sensors"
    assert env["COMPOSE_FILE"] == "docker-compose.yml:docker-compose.sensors.yml"
    assert env["COMPOSE_PROFILES"] == ""
    assert env["REDIS_SENSOR_SSH_PASSWORD"] == "sensor-ssh-password-0123456789"  # noqa: S105
    # The names the compose file needs exist, with local values unrelated to the core's.
    for name, value in SECRETS.items():
        if name in ("SENSORS_LINK_TLS_KEY", "VPN_WG_PRIVATE_KEY"):
            assert name not in env
            continue
        assert env[name] and env[name] != value
    assert env["REDIS_SENSOR_RDP_PASSWORD"] != "sensor-rdp-password-0123456789"  # noqa: S105
    assert "sensor-ssh-password-0123456789" not in proc.stdout + proc.stderr
    assert "check-role: ok (sensors)" in proc.stdout


def test_import_refuses_a_foreign_variable(sandbox: Sandbox, tmp_path: Path) -> None:
    bad = tmp_path / "bad.env"
    bad.write_text("SUCKERPOT_ROLE=sensors\nREDIS_PASSWORD=sneaky-admin-password-0000000\n")
    (sandbox.root / ".env").unlink(missing_ok=True)
    proc = sandbox.run("scripts/split.sh", "import", str(bad))
    assert proc.returncode != 0
    assert "REDIS_PASSWORD" in proc.stderr
    assert not (sandbox.root / ".env").exists()


def test_import_never_overwrites_a_full_install(sandbox: Sandbox, tmp_path: Path) -> None:
    sandbox.write_env(_core_env())
    before = (sandbox.root / ".env").read_text()
    good = tmp_path / "good.env"
    good.write_text("SUCKERPOT_ROLE=sensors\nSENSORS_LINK_HOST=192.0.2.1\n")
    proc = sandbox.run("scripts/split.sh", "import", str(good))
    assert proc.returncode != 0
    assert (sandbox.root / ".env").read_text() == before


# --- update.sh and rollback.sh on a sensors host -----------------------------------------------

SENSORS_HOST_ENV = """\
COMPOSE_PROJECT_NAME=demo
SUCKERPOT_VOLUME_PREFIX=demo
SUCKERPOT_INSTALL_MODE=images
SUCKERPOT_VERSION=v0.8.0
SUCKERPOT_ROLE=sensors
COMPOSE_FILE=docker-compose.yml:docker-compose.sensors.yml
COMPOSE_PROFILES=
SENSORS_LINK_HOST=192.0.2.1
SENSORS_LINK_CA=Y2E=
"""


def test_update_on_a_sensors_host_needs_no_backup(sandbox: Sandbox) -> None:
    from test_update import prepare, run_update

    prepare(sandbox)
    sandbox.write_env(SENSORS_HOST_ENV)
    sandbox.env["SHIM_BACKUP_HEALTH"] = "none"
    sandbox.env["SHIM_HEALTH_BEFORE"] = "sensorlink healthy\nsensor-ssh healthy"
    sandbox.env["SHIM_HEALTH_AFTER"] = "sensorlink healthy\nsensor-ssh healthy"
    rc, out = run_update(sandbox, "--yes")
    assert rc == 0, out
    joined = "\n".join(sandbox.calls())
    assert "backup-service.sh" not in joined
    assert "compose ps backup" not in joined
    assert "compose exec -T db" not in joined
    assert "compose exec -T sensorlink printenv SUCKERPOT_RUNNING_VERSION" in joined
    assert "/healthz" not in joined
    assert "no database" in out


def test_update_refuses_an_inconsistent_role(sandbox: Sandbox) -> None:
    from test_update import prepare, run_update

    prepare(sandbox)
    sandbox.write_env(SENSORS_HOST_ENV.replace(":docker-compose.sensors.yml", ""))
    rc, out = run_update(sandbox, "--yes")
    assert rc != 0
    assert "docker-compose.sensors.yml" in out
    assert not any(c.startswith("git checkout") for c in sandbox.calls())


# --- Host firewall -----------------------------------------------------------------------------


@pytest.fixture
def resolv(tmp_path: Path) -> Path:
    path = tmp_path / "resolv.conf"
    path.write_text("nameserver 192.0.2.53\n")
    return path


def test_sensors_link_rule(resolv: Path) -> None:
    result = render(
        "--full",
        "--admin-ssh-port",
        "22222",
        "--sensors-link",
        "192.0.2.1:6379",
        "--resolv-conf",
        str(resolv),
    )
    assert result.returncode == 0, result.stderr
    assert "define LINK_IP = 192.0.2.1" in result.stdout
    forward = _chain(result.stdout, "forward")
    accept = (
        'iifname "sp-linkup" ct state new ip daddr $LINK_IP tcp dport $LINK_PORT counter accept'
    )
    assert forward.index(accept) == forward.index('iifname "sp-linkup" counter drop') - 1
    assert "TUNNEL_IF" not in result.stdout and '"sp-link"' not in result.stdout
    inp = _chain(result.stdout, "input")
    assert 'iifname "sp-linkup" counter drop' in inp


def _core(resolv: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return render(
        "--full",
        "--admin-ssh-port",
        "2200",
        "--core-link",
        "--tunnel-if",
        "wg0",
        *extra,
        "--resolv-conf",
        str(resolv),
    )


def test_core_link_rules_cover_forward_and_input(resolv: Path) -> None:
    """Docker DNATs the published link: the tunnel must be filtered in forward, not only input."""
    result = _core(resolv)
    assert result.returncode == 0, result.stderr
    assert 'define TUNNEL_IF = "wg0"' in result.stdout
    assert "define LINK_PORT = 6379" in result.stdout
    forward = _chain(result.stdout, "forward")
    accept = 'iifname $TUNNEL_IF oifname "sp-link" ct state new tcp dport 6379 counter accept'
    drop = "iifname $TUNNEL_IF ct state new counter drop"
    assert forward.index(accept) == forward.index(drop) - 1
    # Only the tunnel may open a connection to the relay, and the relay opens none.
    assert 'oifname "sp-link" ct state new counter drop' in forward
    assert forward.index('oifname "sp-link" ct state new counter drop') > forward.index(accept)
    assert 'iifname "sp-link" counter drop' in forward
    # The only forward accept for the tunnel is the relay's port.
    assert [r for r in forward if "$TUNNEL_IF" in r and r.endswith("accept")] == [accept]
    inp = _chain(result.stdout, "input")
    accept_in = "iifname $TUNNEL_IF ct state new tcp dport $LINK_PORT counter accept"
    assert inp.index(accept_in) == inp.index(drop) - 1
    assert 'iifname { "sp-link", "sp-linkbk" } counter drop' in inp
    # No sensors-host rule on the core.
    assert "sp-linkup" not in result.stdout
    # Without --sensors-ip the whole interface is the sensors host: say so.
    assert "define SENSORS_IP" not in result.stdout
    assert not [r for r in forward + inp if "SENSORS_IP" in r]
    assert "--sensors-ip" in result.stderr


def test_core_link_with_sensors_ip_matches_the_sensors_host_only(resolv: Path) -> None:
    """An admin peer on the same wg0 keeps its SSH: the drops match the sensors host's address,
    and the relay is still closed to every other source."""
    result = _core(resolv, "--sensors-ip", "198.51.100.2")
    assert result.returncode == 0, result.stderr
    assert "define SENSORS_IP = 198.51.100.2" in result.stdout
    assert "--sensors-ip" not in result.stderr
    src = "iifname $TUNNEL_IF ip saddr $SENSORS_IP"
    forward = _chain(result.stdout, "forward")
    accept = f'{src} oifname "sp-link" ct state new tcp dport 6379 counter accept'
    drop = f"{src} ct state new counter drop"
    assert forward.index(accept) == forward.index(drop) - 1
    relay_drop = 'oifname "sp-link" ct state new counter drop'
    assert forward.index(relay_drop) == forward.index(drop) + 1
    assert 'iifname "sp-link" counter drop' in forward
    inp = _chain(result.stdout, "input")
    accept_in = f"{src} ct state new tcp dport $LINK_PORT counter accept"
    assert inp.index(accept_in) == inp.index(drop) - 1
    # Every rule that names the tunnel names the sensors host too.
    rules = [r for r in result.stdout.splitlines() if not r.lstrip().startswith("#")]
    tunnel = [r for r in rules if "iifname $TUNNEL_IF" in r]
    assert len(tunnel) == 4
    assert all(src in r for r in tunnel)
    assert "ip saddr $SENSORS_IP ip saddr" not in result.stdout


def test_core_link_port_follows_sensors_link_port(resolv: Path) -> None:
    result = _core(resolv, "--link-port", "16379")
    assert result.returncode == 0, result.stderr
    assert "define LINK_PORT = 16379" in result.stdout
    # The relay itself still listens on 6379 inside its container (the DNAT target).
    assert 'oifname "sp-link" ct state new tcp dport 6379' in result.stdout


@pytest.mark.parametrize(
    "args",
    [
        ["--core-link"],
        ["--core-link", "--tunnel-if", "sp-link"],
        ["--core-link", "--tunnel-if", "lo"],
        ["--core-link", "--tunnel-if", "wg0;drop"],
        ["--core-link", "--tunnel-if", "wg0", "--link-port", "0"],
        ["--tunnel-if", "wg0"],
        ["--sensors-ip", "198.51.100.2"],
        ["--core-link", "--tunnel-if", "wg0", "--sensors-ip"],
        ["--core-link", "--tunnel-if", "wg0", "--sensors-ip", "198.51.100"],
        ["--core-link", "--tunnel-if", "wg0", "--sensors-ip", "127.0.0.1"],
        ["--core-link", "--tunnel-if", "wg0", "--sensors-ip", "0.0.0.0"],  # noqa: S104
        ["--core-link", "--tunnel-if", "wg0", "--sensors-ip", "198.51.100.2/24"],
    ],
)
def test_core_link_refuses_bad_values(resolv: Path, args: list[str]) -> None:
    result = render("--full", "--admin-ssh-port", "2200", *args, "--resolv-conf", str(resolv))
    assert result.returncode == 2


def test_one_host_rendering_has_no_split_rule(resolv: Path) -> None:
    """Role all: the ruleset is the one of before M39, byte for byte (test_podman's golden)."""
    result = render("--full", "--admin-ssh-port", "2200", "--resolv-conf", str(resolv))
    assert result.returncode == 0, result.stderr
    assert "sp-link" not in result.stdout and "LINK_IP" not in result.stdout
    assert "#core" not in result.stdout and "#sensors" not in result.stdout


def test_core_link_and_sensors_link_exclude_each_other(resolv: Path) -> None:
    result = render(
        "--full",
        "--admin-ssh-port",
        "2200",
        "--core-link",
        "--tunnel-if",
        "wg0",
        "--sensors-link",
        "192.0.2.1:6379",
        "--resolv-conf",
        str(resolv),
    )
    assert result.returncode == 2


@pytest.mark.parametrize("value", ["192.0.2.1", "0.0.0.0:6379", "127.0.0.1:6379", "192.0.2.1:0"])
def test_sensors_link_refuses_bad_values(resolv: Path, value: str) -> None:
    result = render(
        "--full", "--admin-ssh-port", "2200", "--sensors-link", value, "--resolv-conf", str(resolv)
    )
    assert result.returncode == 2


def test_scripts_are_executable() -> None:
    for name in ("split.sh", "check-role.sh"):
        assert os.access(ROOT / "scripts" / name, os.X_OK), name


# --- Relays: resource bounds (security review) -------------------------------------------------


def test_relays_never_route_and_sensorlink_caps_each_sensor() -> None:
    core = load_compose([BASE, CORE])["services"]["corelink"]
    link = load_compose([BASE, SENSORS])["services"]["sensorlink"]
    for svc in (core, link):
        assert svc["sysctls"] == {"net.ipv4.ip_forward": "0"}
    assert link["environment"]["RELAY_MAX_PER_SOURCE"] == "4"
    # corelink sees every connection from the one sensors host: no per-address cap there.
    assert "RELAY_MAX_PER_SOURCE" not in core["environment"]


def test_a_relay_that_may_route_is_caught() -> None:
    compose = _broken([BASE, SENSORS], lambda c: c["services"]["sensorlink"].update(sysctls={}))
    assert any("ip_forward" in p for p in check_compose(compose))
    compose = _broken(
        [BASE, SENSORS],
        lambda c: c["services"]["sensorlink"]["environment"].pop("RELAY_MAX_PER_SOURCE"),
    )
    assert any("per sensor" in p for p in check_compose(compose))


def test_valkey_bounds_client_memory_and_ingest_is_exempt() -> None:
    conf = (ROOT / "redis" / "redis.conf").read_text()
    assert re.search(r"^maxmemory-clients 50%$", conf, re.M)
    entry = (ROOT / "redis" / "entrypoint.sh").read_text()
    ingest_acl = next(line for line in entry.splitlines() if line.startswith("user ingest "))
    assert "+client|no-evict" in ingest_acl
    # No other CLIENT right, for ingest or anyone else.
    assert entry.count("+client") == 1
    main = (ROOT / "ingest" / "ingest" / "main.py").read_text()
    assert "redis_connect_func=keep_ingest_connected" in main


def test_link_init_keeps_the_key_out_of_engine_logs() -> None:
    text = (ROOT / "scripts" / "split.sh").read_text()
    run = text[text.index("out=$(ctr run") :].split("\n", 1)[0]
    assert "--log-driver none" in run


def test_export_never_writes_a_fixed_temporary_name(sandbox: Sandbox) -> None:
    _out, proc = _exported(sandbox)
    assert proc.returncode == 0, proc.stderr
    assert not list(sandbox.root.glob("*.tmp")) and not list(sandbox.root.glob(".split-export.*"))
    assert '"$file.tmp"' not in (ROOT / "scripts" / "split.sh").read_text()


# --- status.sh on both hosts -------------------------------------------------------------------


def _status(sandbox: Sandbox, role: str, ps: str, **env: str) -> tuple[int, str]:
    from test_status import Status

    st = Status(sandbox)
    return _status_run(st, role, ps, **env)


def _status_run(st: Any, role: str, ps: str, **env: str) -> tuple[int, str]:
    extra = {"SUCKERPOT_ROLE": role, "SUCKERPOT_STACK_MODE": "full"}
    if role == "sensors":
        extra |= {"SENSORS_LINK_HOST": "192.0.2.1", "SENSORS_LINK_CA": "Y2E="}
    st.set_env(**extra)
    st.set_ps(ps)
    rc, out, err = st.run(**env)
    return rc, out + err


SENSORS_PS = "sensorlink running healthy\nsensor-ssh running healthy\n"


def test_sensors_status_checks_the_link_with_tls_and_login(sandbox: Sandbox) -> None:
    rc, out = _status(sandbox, "sensors", SENSORS_PS)
    assert "Link     up: sensor-ssh logged in" in out
    calls = "\n".join(sandbox.calls())
    assert "compose exec -T sensor-ssh python -m suckerpot_common.linkcheck" in calls
    assert rc in (0, 1), out  # 1 only when the firewall is not loaded in the sandbox


def test_sensors_status_reports_a_failed_login(sandbox: Sandbox) -> None:
    sandbox.env["SHIM_LINKCHECK"] = "AuthenticationError"
    rc, out = _status(sandbox, "sensors", SENSORS_PS)
    assert rc == 2
    assert "Link     DOWN" in out
    assert "AuthenticationError" in out


def test_sensors_status_without_a_sensor_checks_tcp_only(sandbox: Sandbox) -> None:
    rc, out = _status(sandbox, "sensors", "sensorlink running healthy\n")
    assert rc == 1
    assert "no sensor runs to check TLS" in out


def test_core_status_flags_a_missing_corelink(sandbox: Sandbox) -> None:
    from test_status import HEALTHY_PS, Status

    st = Status(sandbox)
    rc, out = _status_run(st, "core", HEALTHY_PS)
    assert rc >= 1
    assert "corelink is not running" in out
    rc, out = _status_run(st, "core", HEALTHY_PS + "corelink running healthy\n")
    assert "corelink" not in out


# --- Trap packs on the sensors host (split.sh traps-export / traps-import) ---------------------

# Wraps the sandbox's fake docker: ingest serves the core's bundle from $SHIM_DIR, and the check in
# the web sensor image answers $SHIM_TRAP_OUT.
TRAPS_DOCKER = r"""#!/bin/sh
case "$*" in
  "compose exec -T ingest cat /traps/active.json"|"compose exec -T ingest cat /traps/active.json.minisig")
    echo "docker $*" >> "$SHIM_LOG"
    cat "$SHIM_DIR/core-traps/${6#/traps/}" 2>/dev/null
    exit 0 ;;
  "run "*TRAP_SIG_B64*)
    echo "docker $*" >> "$SHIM_LOG"
    cat > "$SHIM_DIR/trap-stdin"
    echo "${SHIM_TRAP_OUT:-}"
    exit 0 ;;
esac
exec "$(dirname "$0")/docker.real" "$@"
"""
BUNDLE = b'{"schema":"suckerpot-traps/1","seq":12,"packs":[]}'
SIG = "untrusted comment: test\nRUQAAAAAAAAAAA==\ntrusted comment: suckerpot-traps seq=12\nAAAA\n"


def _traps_shim(sandbox: Sandbox, core_bundle: bool = True) -> None:
    (sandbox.shim / "docker").rename(sandbox.shim / "docker.real")
    path = sandbox.shim / "docker"
    path.write_text(TRAPS_DOCKER)
    path.chmod(0o755)
    if core_bundle:
        d = sandbox.shim / "core-traps"
        d.mkdir()
        (d / "active.json").write_bytes(BUNDLE)
        (d / "active.json.minisig").write_text(SIG)


def test_export_carries_the_cores_verified_trap_bundle(sandbox: Sandbox) -> None:
    _traps_shim(sandbox)
    out, proc = _exported(sandbox)
    assert proc.returncode == 0, proc.stderr
    bundle = Path(f"{out}.traps.json")
    sig = Path(f"{out}.traps.json.minisig")
    # The bytes ingest verified, unchanged; mode 0600 like the export.
    assert bundle.read_bytes() == BUNDLE
    assert sig.read_text() == SIG
    for p in (bundle, sig):
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert f"scp {out} {bundle} {sig} " in proc.stdout
    assert not list(sandbox.root.glob(".split-traps.*"))


def test_export_without_a_trap_bundle_says_the_image_packs_run(sandbox: Sandbox) -> None:
    _traps_shim(sandbox, core_bundle=False)
    out, proc = _exported(sandbox)
    assert proc.returncode == 0, proc.stderr
    assert not Path(f"{out}.traps.json").exists()
    assert "runs the packs its image ships with" in proc.stdout
    assert not list(sandbox.root.glob(".split-traps.*"))


def test_export_carries_a_trap_pack_key_override_and_import_takes_it(
    sandbox: Sandbox, tmp_path: Path
) -> None:
    """The pack PUBLIC key: the sensors host's web sensor verifies with it."""
    key = PACK_KEY
    sandbox.write_env(
        _core_env()
        + f"TRAP_PACK_KEY={key}\nSUCKERPOT_ROLE=core\nSENSORS_LINK_BIND=192.0.2.1\n"
        + "COMPOSE_FILE=docker-compose.yml:docker-compose.core.yml\n"
    )
    out = sandbox.root / "sp-sensors.env"
    assert sandbox.run("scripts/split.sh", "export", str(out)).returncode == 0
    assert _env(out)["TRAP_PACK_KEY"] == key
    exported = tmp_path / "sp-sensors.env"
    exported.write_bytes(out.read_bytes())
    (sandbox.root / ".env").unlink()
    proc = sandbox.run("scripts/split.sh", "import", str(exported))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _env(sandbox.root / ".env")["TRAP_PACK_KEY"] == key


# A minisign public key ("Ed", key id, Ed25519 key) and the start of a secret key line, which
# also begins with "RW" (fake values).
PACK_KEY = (
    "RWQHBwcHBwcHBwABAgMEBQYHCAkKCwwNDg8QERITFBUWFxgZGhscHR4f"  # gitleaks:allow (a fake public key)
)
SECRET_LIKE = "RWRTY0Iy" + "A" * 140  # gitleaks:allow (a fake value: the test checks it is refused)


@pytest.mark.parametrize("bad", [SECRET_LIKE, PACK_KEY[:-1], PACK_KEY + "AAAA", "<TRAP_PACK_KEY>"])
def test_export_refuses_a_trap_pack_key_that_is_not_a_public_key(
    sandbox: Sandbox, bad: str
) -> None:
    sandbox.write_env(
        _core_env()
        + f"TRAP_PACK_KEY={bad}\nSUCKERPOT_ROLE=core\nSENSORS_LINK_BIND=192.0.2.1\n"
        + "COMPOSE_FILE=docker-compose.yml:docker-compose.core.yml\n"
    )
    out = sandbox.root / "sp-sensors.env"
    proc = sandbox.run("scripts/split.sh", "export", str(out))
    assert proc.returncode != 0
    assert "not a minisign public key" in proc.stderr
    assert not out.exists()
    assert bad not in proc.stdout + proc.stderr


def test_import_refuses_a_trap_pack_key_that_is_not_a_public_key(
    sandbox: Sandbox, tmp_path: Path
) -> None:
    out, proc = _exported(sandbox)
    assert proc.returncode == 0, proc.stderr
    bad = tmp_path / "sp-sensors.env"
    bad.write_text(out.read_text() + f"TRAP_PACK_KEY={SECRET_LIKE}\n")
    (sandbox.root / ".env").unlink()
    proc = sandbox.run("scripts/split.sh", "import", str(bad))
    assert proc.returncode != 0
    assert "not a minisign public key" in proc.stderr
    assert not (sandbox.root / ".env").exists()


def test_import_points_at_the_trap_bundle_that_came_along(sandbox: Sandbox, tmp_path: Path) -> None:
    _traps_shim(sandbox)
    out, proc = _exported(sandbox)
    assert proc.returncode == 0, proc.stderr
    for suffix in ("", ".traps.json", ".traps.json.minisig"):
        (tmp_path / f"sp-sensors.env{suffix}").write_bytes(Path(f"{out}{suffix}").read_bytes())
    (sandbox.root / ".env").unlink()
    proc = sandbox.run("scripts/split.sh", "import", str(tmp_path / "sp-sensors.env"))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert f"split.sh traps-import {tmp_path}/sp-sensors.env.traps.json" in proc.stdout


def test_traps_export_runs_on_the_core_only(sandbox: Sandbox) -> None:
    sandbox.write_env(_core_env())
    proc = sandbox.run("scripts/split.sh", "traps-export", str(sandbox.root / "t.json"))
    assert proc.returncode != 0 and "core" in proc.stderr


def _sensors_host(sandbox: Sandbox, tmp_path: Path, extra: str = "") -> tuple[Path, Path]:
    _traps_shim(sandbox, core_bundle=False)
    sandbox.write_env(SENSORS_HOST_ENV + extra)
    sandbox.env["SHIM_EXISTING_VOLUMES"] = "demo_trap-packs"
    bundle = tmp_path / "traps.json"
    bundle.write_bytes(BUNDLE)
    sig = tmp_path / "traps.json.minisig"
    sig.write_text(SIG)
    return bundle, sig


def test_traps_import_checks_in_the_web_sensor_image_with_no_network(
    sandbox: Sandbox, tmp_path: Path
) -> None:
    bundle, _sig = _sensors_host(sandbox, tmp_path)
    sandbox.env["SHIM_TRAP_OUT"] = '{"ok": true, "packs": 3, "seq": 12}'
    proc = sandbox.run("scripts/split.sh", "traps-import", str(bundle))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "seq 12 (3 packs) checked and installed" in proc.stdout
    run = next(
        c for c in sandbox.docker_calls() if c.startswith("docker run ") and "TRAP_SIG_B64" in c
    )
    for part in (
        "--network none",
        "--read-only",
        "--cap-drop ALL",
        "--user 10001:10001",
        "--memory 128m --memory-swap 128m --pids-limit 32",
        "-v demo_trap-packs:/traps ",
        "local/demo-sensor-web:v0.8.0 python -I -c",
    ):
        assert part in run
    # The bundle goes on stdin, unchanged.
    assert (sandbox.shim / "trap-stdin").read_bytes() == BUNDLE


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (
            '{"error": "older", "installed": 14, "ok": false, "seq": 12}',
            "older than the one installed",
        ),
        ('{"error": "wrong_key", "ok": false}', "does not verify"),
        ('{"error": "no_key", "ok": false}', "no trap pack public key"),
        ("", "could not run"),
    ],
)
def test_traps_import_refusals_say_why(
    sandbox: Sandbox, tmp_path: Path, answer: str, message: str
) -> None:
    bundle, sig = _sensors_host(sandbox, tmp_path)
    sandbox.env["SHIM_TRAP_OUT"] = answer
    proc = sandbox.run("scripts/split.sh", "traps-import", str(bundle), str(sig))
    assert proc.returncode != 0
    assert message in proc.stderr


def test_traps_import_refuses_before_running_anything(sandbox: Sandbox, tmp_path: Path) -> None:
    bundle, sig = _sensors_host(sandbox, tmp_path)
    bundle.write_bytes(b"x" * (1024 * 1024 + 1))
    assert (
        "larger than 1 MiB" in sandbox.run("scripts/split.sh", "traps-import", str(bundle)).stderr
    )
    bundle.write_bytes(BUNDLE)
    sig.unlink()
    assert "must both exist" in sandbox.run("scripts/split.sh", "traps-import", str(bundle)).stderr
    sig.write_text(SIG)
    sandbox.write_env(SENSORS_HOST_ENV + "SENSOR_WEB=0\n")
    assert "SENSOR_WEB=0" in sandbox.run("scripts/split.sh", "traps-import", str(bundle)).stderr
    sandbox.write_env(_core_env())
    assert "sensors host" in sandbox.run("scripts/split.sh", "traps-import", str(bundle)).stderr
    assert not [c for c in sandbox.docker_calls() if "TRAP_SIG_B64" in c]


def test_just_trap_import_goes_through_split_on_a_sensors_host() -> None:
    text = (ROOT / "justfile").read_text()
    recipe = text[text.index("trap-import bundle sig:") :].split("\n\n", 1)[0]
    assert 'exec bash scripts/split.sh traps-import "$bundle" "$sig"' in recipe
    assert recipe.index("traps-import") < recipe.index("dc exec -T ingest")
