"""Ingest marks its Valkey connections CLIENT NO-EVICT (maxmemory-clients in redis.conf)."""

from __future__ import annotations

from typing import Any

import pytest
from redis.exceptions import NoPermissionError

from ingest.main import keep_ingest_connected


class Conn:
    def __init__(self, answer: Any = "OK") -> None:
        self.sent: list[tuple[str, ...]] = []
        self.connected = False
        self.answer = answer

    async def on_connect(self) -> None:
        self.connected = True

    async def send_command(self, *args: str) -> None:
        self.sent.append(args)

    async def read_response(self) -> Any:
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


async def test_logs_in_then_asks_for_no_evict() -> None:
    conn = Conn()
    await keep_ingest_connected(conn)
    assert conn.connected
    assert conn.sent == [("CLIENT", "NO-EVICT", "on")]


async def test_an_older_broker_without_the_right_is_only_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    conn = Conn(NoPermissionError("no permissions"))
    await keep_ingest_connected(conn)
    assert conn.connected
    assert "no-evict" in caplog.text
