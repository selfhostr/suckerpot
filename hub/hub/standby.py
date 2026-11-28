"""The hub's role: active or standby (design M40 section 6).

A hub is a **standby** while its database is a streaming replica (``pg_is_in_recovery()``), or
while ``HUB_ROLE=standby`` fences it. Otherwise it is **active**. A standby never writes: the API
answers read-only and refuses everything else with a signed ``hub_standby``, the worker runs no
step and sends no mail. ``hub-admin promote`` turns a standby into the active hub; the role is
read again within ``ROLE_TTL_S`` by the API and within ``STANDBY_POLL_S`` by the worker.

``hub_epoch`` (one replicated row) counts promotions. ``/v1/info?role=1`` publishes it; nodes
never go back to an active hub with a lower epoch than one they have seen.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .config import Settings

ROLE_TTL_S: Final = 10.0
STANDBY_POLL_S: Final = 30.0


@dataclass(frozen=True, slots=True)
class RoleState:
    in_recovery: bool  # the database is a replica
    fenced: bool  # HUB_ROLE=standby
    epoch: int
    promoted_at: datetime | None

    @property
    def standby(self) -> bool:
        return self.in_recovery or self.fenced

    @property
    def role(self) -> str:
        return "standby" if self.standby else "active"

    @property
    def why(self) -> str:
        """Why the hub has its role, in a word (``hub-admin status``)."""
        if self.in_recovery:
            return "replica"
        return "fenced" if self.fenced else "primary"


async def read_role(session: AsyncSession, settings: Settings) -> RoleState:
    row = (
        await session.execute(
            text(
                "SELECT pg_is_in_recovery(), "
                "(SELECT epoch FROM hub_epoch WHERE id = 1), "
                "(SELECT promoted_at FROM hub_epoch WHERE id = 1)"
            )
        )
    ).one()
    return RoleState(
        in_recovery=bool(row[0]),
        fenced=settings.role == "standby",
        epoch=int(row[1] or 1),
        promoted_at=row[2],
    )


class RoleCache:
    """The role, read at most every ``ROLE_TTL_S`` seconds (one cheap query per API process)."""

    def __init__(self, settings: Settings, clock: Callable[[], float] = time.monotonic) -> None:
        self._settings = settings
        self._clock = clock
        self._lock = asyncio.Lock()
        self._state: RoleState | None = None
        self._read_at = 0.0

    def set(self, state: RoleState | None) -> None:
        """Tests and promote: replace the cached value (None reads again on the next request)."""
        self._state, self._read_at = state, self._clock()

    async def get(self, session: AsyncSession) -> RoleState:
        state = self._state
        if state is not None and self._clock() - self._read_at < ROLE_TTL_S:
            return state
        async with self._lock:
            if self._state is None or self._clock() - self._read_at >= ROLE_TTL_S:
                self._state = await read_role(session, self._settings)
                self._read_at = self._clock()
            return self._state
