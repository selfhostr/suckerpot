"""Guardrails for the hub's own VPN egress (docker-compose.vpn.yml).

With the overlay, the worker and the admin CLI must have no route out but the hub-vpn proxy, in
every combination of files, and a half-configured or conflicting setup must make compose refuse to
start. The static tests read the YAML; the rendering tests run ``docker compose config`` (skipped
when the docker CLI with the compose plugin is not available, for example inside the test
container) on each combination of overlays.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

HUB = Path(__file__).resolve().parents[1]
ROOT = HUB.parent
BASE, TUNNEL, VPN = "docker-compose.yml", "docker-compose.tunnel.yml", "docker-compose.vpn.yml"
COMPOSE_FILE = f"{BASE}:{TUNNEL}:{VPN}"
PROXY = "http://egress:${HUB_VPN_PROXY_PASSWORD:?HUB_VPN_PROXY_PASSWORD must be set}@hub-vpn:8888"
WG_VARS = (
    "HUB_VPN_WG_PRIVATE_KEY",
    "HUB_VPN_WG_PEER_PUBLIC_KEY",
    "HUB_VPN_WG_ADDRESSES",
    "HUB_VPN_WG_ENDPOINT_IP",
    "HUB_VPN_WG_ENDPOINT_PORT",
)


class _Loader(yaml.SafeLoader):
    pass


def _tag(loader: yaml.SafeLoader, tag_suffix: str, node: yaml.Node) -> Any:
    if isinstance(node, yaml.SequenceNode):
        value: Any = loader.construct_sequence(node, deep=True)
    elif isinstance(node, yaml.MappingNode):
        value = loader.construct_mapping(node, deep=True)
    else:
        value = loader.construct_scalar(node)  # type: ignore[arg-type]
    return (tag_suffix, value)


_Loader.add_multi_constructor("!", _tag)


def _load(path: Path) -> dict[str, Any]:
    doc = yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader)  # noqa: S506
    assert isinstance(doc, dict)
    return doc


def _vpn() -> dict[str, Any]:
    return _load(HUB / VPN)


# --- static checks ---


def test_hub_vpn_uses_the_node_vpn_image_so_nothing_new_is_pinned_or_signed() -> None:
    node = _load(ROOT / "docker-compose.yml")["services"]["vpn"]
    hub = _vpn()["services"]["hub-vpn"]
    assert hub["image"] == node["image"]
    assert "@sha256:" in hub["image"]
    assert "build" not in hub


def test_hub_vpn_keeps_the_node_vpn_settings() -> None:
    """Same gluetun settings as the node, apart from where the secrets come from."""
    node = _load(ROOT / "docker-compose.yml")["services"]["vpn"]
    hub = _vpn()["services"]["hub-vpn"]
    secrets = {f"WIREGUARD_{k}" for k in ("PRIVATE_KEY", "PUBLIC_KEY", "ADDRESSES")} | {
        "WIREGUARD_ENDPOINT_IP",
        "WIREGUARD_ENDPOINT_PORT",
        "HTTPPROXY_PASSWORD",
    }
    node_env = {k: v for k, v in node["environment"].items() if k not in secrets}
    hub_env = {k: v for k, v in hub["environment"].items() if k not in secrets}
    assert hub_env == node_env
    for key in ("read_only", "cap_drop", "cap_add", "devices", "security_opt", "entrypoint"):
        assert hub[key] == node[key], key
    assert hub["sysctls"] == node["sysctls"]
    assert hub["tmpfs"] == node["tmpfs"]
    assert hub["dns"] == ["127.0.0.1"]
    assert hub["healthcheck"]["test"] == node["healthcheck"]["test"]
    assert "ports" not in hub
    # The node's files, from the repository root; no uploaded settings volume on the hub.
    targets = {m.split(":")[1]: m for m in hub["volumes"]}
    assert set(targets) == {"/gluetun/auth/config.toml", "/vpn/entrypoint.sh", "/vpn/health.sh"}
    assert all(m.startswith("../vpn/") and m.endswith(":ro") for m in hub["volumes"])


def test_every_secret_of_hub_vpn_is_required() -> None:
    env = _vpn()["services"]["hub-vpn"]["environment"]
    pairs = {
        "WIREGUARD_PRIVATE_KEY": "HUB_VPN_WG_PRIVATE_KEY",
        "WIREGUARD_PUBLIC_KEY": "HUB_VPN_WG_PEER_PUBLIC_KEY",
        "WIREGUARD_ADDRESSES": "HUB_VPN_WG_ADDRESSES",
        "WIREGUARD_ENDPOINT_IP": "HUB_VPN_WG_ENDPOINT_IP",
        "WIREGUARD_ENDPOINT_PORT": "HUB_VPN_WG_ENDPOINT_PORT",
        "HTTPPROXY_PASSWORD": "HUB_VPN_PROXY_PASSWORD",
    }
    for key, var in pairs.items():
        assert env[key].startswith("${" + var + ":?"), key
    assert env["HTTPPROXY_USER"] == "egress"
    assert "FIREWALL_OUTBOUND_SUBNETS" not in env


def test_egress_clients_are_on_internal_networks_only_with_the_proxy_set() -> None:
    doc = _vpn()
    for name in ("hub-worker", "hub-admin"):
        svc = doc["services"][name]
        assert svc["networks"] == ("override", ["hub-internal", "hub-egress"])
        env = svc["environment"]
        assert env["HTTPS_PROXY"] == PROXY and env["HTTP_PROXY"] == PROXY
        assert env["NO_PROXY"] == "hub-db,localhost,127.0.0.1"
        assert env["HUB_EGRESS_REQUIRE_PROXY"] == "true"
        assert svc["dns"] == ["127.0.0.1"]
        assert svc["depends_on"] == {"hub-vpn": {"condition": "service_healthy"}}
    nets = doc["networks"]
    assert nets["hub-egress"]["internal"] is True
    assert nets["hub-egress"]["driver_opts"] == {
        "com.docker.network.bridge.gateway_mode_ipv4": "isolated"
    }
    assert nets["hub-out"] == {"internal": True}
    assert not nets["hub-vpn-uplink"].get("internal")
    assert doc["services"]["hub-vpn"]["networks"] == ["hub-vpn-uplink", "hub-egress"]


def test_base_file_passes_the_proxy_requirement_and_closes_hub_out_with_it() -> None:
    base = _load(HUB / BASE)
    for name in ("hub-worker", "hub-admin"):
        env = base["services"][name]["environment"]
        assert env["HUB_EGRESS_REQUIRE_PROXY"] == "${HUB_EGRESS_REQUIRE_PROXY:-}", name
    assert base["networks"]["hub-out"]["internal"] == "${HUB_EGRESS_REQUIRE_PROXY:-false}"


def test_env_example_documents_the_vpn_variables() -> None:
    example = (HUB / ".env.example").read_text(encoding="utf-8")
    for var in (*WG_VARS, "HUB_VPN_PROXY_PASSWORD"):
        assert re.search(rf"^#{var}=", example, flags=re.M), var
    assert "docker-compose.vpn.yml" in example
    assert re.search(rf"^#COMPOSE_FILE={re.escape(COMPOSE_FILE)}$", example, flags=re.M)
    assert re.search(r"^#HUB_EGRESS_REQUIRE_PROXY=true$", example, flags=re.M)


def test_readme_forbids_direct_egress_behind_a_node_address() -> None:
    readme = (HUB / "README.md").read_text(encoding="utf-8")
    assert "docker-compose.vpn.yml" in readme
    assert "must not use direct egress" in readme
    assert f"COMPOSE_FILE={COMPOSE_FILE}" in readme
    assert "HUB_EGRESS_REQUIRE_PROXY=true" in readme


# --- rendering with docker compose ---


def _compose_cli() -> bool:
    docker = shutil.which("docker")
    if docker is None:
        return False
    try:
        out = subprocess.run(  # noqa: S603
            [docker, "compose", "version"], capture_output=True, timeout=30, check=False
        )
    except OSError, subprocess.SubprocessError:
        return False
    return out.returncode == 0


needs_compose = pytest.mark.skipif(not _compose_cli(), reason="docker compose not available")

ENV = {
    "HUB_DOMAIN": "hub.example.org",
    "HUB_FEEDS_DOMAIN": "feeds.example.org",
    "HUB_DB_PASSWORD": "test-owner",
    "HUB_API_DB_PASSWORD": "test-api",
    "HUB_WORKER_DB_PASSWORD": "test-worker",
    "HUB_VOLUME_PREFIX": "hubvpntest",
    "HUB_BIND": "192.0.2.10",
    "HUB_HTTP_PORT": "18088",
    "HUB_TRUSTED_PROXY": "192.0.2.20",
    "HUB_VPN_WG_PRIVATE_KEY": "A" * 43 + "=",
    "HUB_VPN_WG_PEER_PUBLIC_KEY": "B" * 43 + "=",
    "HUB_VPN_WG_ADDRESSES": "198.51.100.2/32",
    "HUB_VPN_WG_ENDPOINT_IP": "203.0.113.5",
    "HUB_VPN_WG_ENDPOINT_PORT": "51820",
    "HUB_VPN_PROXY_PASSWORD": "testpassword",
}


def _render(
    tmp_path: Path,
    files: list[str],
    drop: tuple[str, ...] = (),
    extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env_file = tmp_path / "hub.env"
    values = {k: v for k, v in ENV.items() if k not in drop} | (extra or {})
    env_file.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    keep = ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_CONTEXT", "XDG_RUNTIME_DIR")
    proc_env = {k: v for k, v in os.environ.items() if k in keep}
    args = ["docker", "compose", "-p", "hubvpntest", "--env-file", str(env_file)]
    for f in files:
        args += ["-f", f]
    args += ["--profile", "tools", "config", "--format", "json"]
    return subprocess.run(  # noqa: S603
        args, cwd=HUB, env=proc_env, capture_output=True, text=True, timeout=60, check=False
    )


def _config(
    tmp_path: Path, files: list[str], extra: dict[str, str] | None = None
) -> dict[str, Any]:
    out = _render(tmp_path, files, extra=extra)
    assert out.returncode == 0, out.stderr
    doc = json.loads(out.stdout)
    assert isinstance(doc, dict)
    return doc


def _open_networks(doc: dict[str, Any]) -> set[str]:
    return {n for n, v in doc["networks"].items() if not v.get("internal")}


def _members(doc: dict[str, Any], net: str) -> set[str]:
    return {n for n, s in doc["services"].items() if net in (s.get("networks") or {})}


VPN_COMBOS = [[BASE, VPN], [BASE, TUNNEL, VPN]]


@needs_compose
@pytest.mark.parametrize("files", VPN_COMBOS, ids=["base+vpn", "base+tunnel+vpn"])
def test_rendered_vpn_mode_has_one_way_out(tmp_path: Path, files: list[str]) -> None:
    doc = _config(tmp_path, files)
    services = doc["services"]
    proxy = "http://egress:testpassword@hub-vpn:8888"
    for name in ("hub-worker", "hub-admin"):
        svc = services[name]
        assert set(svc["networks"]) == {"hub-internal", "hub-egress"}, name
        assert all(doc["networks"][n].get("internal") for n in svc["networks"]), name
        assert svc["environment"]["HTTPS_PROXY"] == proxy
        assert svc["environment"]["HTTP_PROXY"] == proxy
        assert svc["depends_on"]["hub-vpn"]["condition"] == "service_healthy"
    # The only open networks: Caddy's and the tunnel uplink, each with one member.
    assert _open_networks(doc) == {"hub-public", "hub-vpn-uplink"}
    assert _members(doc, "hub-public") == {"caddy"}
    assert _members(doc, "hub-vpn-uplink") == {"hub-vpn"}
    assert _members(doc, "hub-egress") == {"hub-vpn", "hub-worker", "hub-admin"}
    assert "hub-out" not in doc["networks"]
    vpn = services["hub-vpn"]
    assert "ports" not in vpn
    assert vpn["environment"]["WIREGUARD_ENDPOINT_IP"] == "203.0.113.5"
    assert vpn["environment"]["HTTPPROXY_PASSWORD"] == "testpassword"
    sources = {m["source"] for m in vpn["volumes"]}
    assert sources == {
        str(ROOT / "vpn" / f) for f in ("control-auth.toml", "entrypoint.sh", "health.sh")
    }
    assert [n for n, s in services.items() if s.get("ports")] == ["caddy"]


@needs_compose
@pytest.mark.parametrize("var", ["HUB_EGRESS_PROXY", "HUB_EGRESS_NETWORK"])
@pytest.mark.parametrize("files", VPN_COMBOS, ids=["base+vpn", "base+tunnel+vpn"])
def test_rendered_vpn_mode_refuses_an_external_proxy_too(
    tmp_path: Path, files: list[str], var: str
) -> None:
    out = _render(tmp_path, files, extra={var: "http://user:pw@vpn:8888"})
    assert out.returncode != 0
    assert f"{var} must be unset with docker-compose.vpn.yml" in out.stderr


@needs_compose
@pytest.mark.parametrize("var", [*WG_VARS, "HUB_VPN_PROXY_PASSWORD"])
def test_rendered_vpn_mode_refuses_a_missing_setting(tmp_path: Path, var: str) -> None:
    out = _render(tmp_path, [BASE, TUNNEL, VPN], drop=(var,))
    assert out.returncode != 0
    assert f"{var} must be set" in out.stderr


@needs_compose
def test_rendered_wrong_file_order_keeps_the_proxy_and_has_no_direct_route(
    tmp_path: Path,
) -> None:
    """The tunnel overlay after the vpn one puts the worker back on hub-out, which the vpn overlay
    made internal: no route out at all (fail closed), never direct egress. The proxy variables
    still name hub-vpn and the requirement stays on, so nothing resolves or leaves locally."""
    doc = _config(tmp_path, [BASE, VPN, TUNNEL])
    for name in ("hub-worker", "hub-admin"):
        svc = doc["services"][name]
        assert all(doc["networks"][n].get("internal") for n in svc["networks"]), name
        assert svc["environment"]["HTTPS_PROXY"] == "http://egress:testpassword@hub-vpn:8888"
        assert svc["environment"]["HTTP_PROXY"] == svc["environment"]["HTTPS_PROXY"]
        assert svc["environment"]["HUB_EGRESS_REQUIRE_PROXY"] == "true"
        assert svc["dns"] == ["127.0.0.1"]
    assert _open_networks(doc) == {"hub-public", "hub-vpn-uplink"}


@needs_compose
def test_rendered_compose_file_from_env_loads_every_overlay(tmp_path: Path) -> None:
    """COMPOSE_FILE in .env: a plain command (no -f) renders the full VPN mode."""
    doc = _config(tmp_path, [], extra={"COMPOSE_FILE": COMPOSE_FILE})
    assert "hub-vpn" in doc["services"]
    worker = doc["services"]["hub-worker"]
    assert set(worker["networks"]) == {"hub-internal", "hub-egress"}
    assert worker["environment"]["HTTPS_PROXY"] == "http://egress:testpassword@hub-vpn:8888"
    assert doc["services"]["caddy"]["ports"][0]["target"] == 8080  # the tunnel overlay too


@needs_compose
@pytest.mark.parametrize("files", [[BASE], [BASE, TUNNEL]], ids=["base", "base+tunnel"])
def test_rendered_command_without_the_vpn_overlay_fails_closed(
    tmp_path: Path, files: list[str]
) -> None:
    """The operator's .env, but a command without docker-compose.vpn.yml: the worker gets the
    requirement, and hub-out has no route out. With the tunnel overlay, the proxy variables
    still name hub-vpn as well."""
    doc = _config(tmp_path, files, extra={"HUB_EGRESS_REQUIRE_PROXY": "true"})
    assert "hub-vpn" not in doc["services"]
    assert doc["networks"]["hub-out"]["internal"] is True
    assert _open_networks(doc) == {"hub-public"}
    for name in ("hub-worker", "hub-admin"):
        env = doc["services"][name]["environment"]
        assert env["HUB_EGRESS_REQUIRE_PROXY"] == "true", name
        expected = "http://egress:testpassword@hub-vpn:8888" if TUNNEL in files else None
        assert env.get("HTTPS_PROXY") == expected, name


@needs_compose
def test_rendered_requirement_rejects_a_value_compose_cannot_read(tmp_path: Path) -> None:
    out = _render(tmp_path, [BASE], extra={"HUB_EGRESS_REQUIRE_PROXY": "1"})
    assert out.returncode != 0 and "networks.hub-out.internal" in out.stderr


@needs_compose
def test_rendered_tunnel_without_vpn_is_unchanged(tmp_path: Path) -> None:
    """Without the vpn overlay and its settings: no hub-vpn, and the direct route of a hub on
    its own address."""
    out = _render(tmp_path, [BASE, TUNNEL], drop=(*WG_VARS, "HUB_VPN_PROXY_PASSWORD"))
    assert out.returncode == 0, out.stderr
    doc = json.loads(out.stdout)
    assert "hub-vpn" not in doc["services"]
    assert _members(doc, "hub-out") == {"hub-worker", "hub-admin"}
    assert not doc["networks"]["hub-out"].get("internal")
    assert doc["services"]["hub-worker"]["environment"]["HTTPS_PROXY"] == ""
