import asyncio
import logging
import signal

import pytest

from ingest.main import request_stop


async def test_signal_stop_is_logged_before_the_clean_exit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    stop = asyncio.Event()
    with caplog.at_level(logging.WARNING, logger="ingest.main"):
        request_stop(stop, signal.SIGTERM)
    assert stop.is_set()
    assert any(r.levelno == logging.WARNING and "SIGTERM" in r.getMessage() for r in caplog.records)
