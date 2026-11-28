"""``python -m suckerpot_common.linkcheck``: can this sensor reach Valkey as its own user?

Run inside a sensor container by ``just status`` on the sensors host of a split node (M39). It
opens one connection the way the sensor does (TLS against the pinned CA, then AUTH with the
sensor's user) and sends no command. Prints ``ok`` or the error class name; exit 0 or 1.
"""

from __future__ import annotations

import asyncio
import sys

from suckerpot_common.publisher import EventPublisher, PublisherConfigError


async def _check() -> str:
    publisher = EventPublisher.from_env()
    try:
        return await publisher.check_link()
    finally:
        await publisher.close()


def main() -> int:
    try:
        result = asyncio.run(_check())
    except PublisherConfigError, KeyError:
        result = "config_error"
    print(result)
    return 0 if result == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
