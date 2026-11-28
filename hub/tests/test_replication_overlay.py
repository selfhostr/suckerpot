"""Guardrails of docker-compose.replication.yml and the pg_hba template (design M40)."""

from __future__ import annotations

from pathlib import Path

import yaml

HUB = Path(__file__).resolve().parents[1]


def _load(name: str) -> dict:  # type: ignore[type-arg]
    doc = yaml.safe_load((HUB / name).read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    return doc


def test_the_overlay_keeps_every_logging_setting_of_the_base_file() -> None:
    base = _load("docker-compose.yml")["services"]["hub-db"]["command"]
    repl = _load("docker-compose.replication.yml")["services"]["hub-db"]["command"]
    assert repl[: len(base)] == base
    flags = " ".join(repl)
    for needed in ("hba_file=/etc/hub/pg_hba.conf", "wal_level=replica", "wal_log_hints=on"):
        assert needed in flags
    assert "max_slot_wal_keep_size=" in flags


def test_postgres_is_published_on_the_tunnel_address_only() -> None:
    db = _load("docker-compose.replication.yml")["services"]["hub-db"]
    (port,) = db["ports"]
    assert port.startswith("${HUB_REPL_BIND:?") and port.endswith(":5432")
    assert db["networks"] == ["hub-internal", "hub-repl"]


def test_hub_internal_has_a_fixed_subnet_and_the_hba_names_it() -> None:
    nets = _load("docker-compose.replication.yml")["networks"]
    subnet = nets["hub-internal"]["ipam"]["config"][0]["subnet"]
    assert subnet == "${HUB_INTERNAL_SUBNET:-198.18.78.0/24}"
    hba = (HUB / "pg" / "pg_hba.conf.example").read_text(encoding="utf-8")
    rules = [line.split() for line in hba.splitlines() if line and not line.startswith("#")]
    assert ["host", "all", "all", "198.18.78.0/24", "scram-sha-256"] in rules
    assert not any("samenet" in r or "all" == r[3] for r in rules if r[0] == "host")
    repl = [r for r in rules if r[1] == "replication"]
    assert repl == [["host", "replication", "replicator", "192.0.2.2/32", "scram-sha-256"]]


def test_the_real_hba_file_is_not_tracked() -> None:
    assert "pg/pg_hba.conf" in (HUB / ".gitignore").read_text(encoding="utf-8").splitlines()
