"""Board registry from RCS.

RCS keeps the lamp list in its database (lamp_configs). This polls RCS for the
registered boards and their addresses, so a lamp added there is dialed directly
-- useful wherever mDNS does not reach, e.g. a board on another subnet.

RCS is called with plain urllib on a worker thread. RCS itself calls back into
this server, so a blocking call on the event loop could deadlock the two.
"""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.request

from .controller import Controller

log = logging.getLogger(__name__)


def _fetch(url: str, timeout: float) -> dict[str, str]:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        rows = json.loads(response.read().decode("utf-8"))
    return {
        str(row["board_name"]): str(row["ip_address"]).strip()
        for row in rows
        if row.get("board_name") and (row.get("ip_address") or "").strip()
    }


async def run(controller: Controller, rcs_url: str, *, port: int, interval: float = 10.0, timeout: float = 3.0) -> None:
    url = f"{rcs_url.rstrip('/')}/api/lamps/registry"
    log.info("registry: polling %s every %.0fs", url, interval)
    reachable: bool | None = None
    while True:
        try:
            boards = await asyncio.to_thread(_fetch, url, timeout)
        except Exception as error:  # noqa: BLE001 - keep the last known registry
            if reachable is not False:
                log.warning("registry: RCS unreachable (%s), keeping current boards", error)
            reachable = False
        else:
            if reachable is not True:
                log.info("registry: %d board(s) registered with an address", len(boards))
            reachable = True
            controller.apply_registry(boards, port)
        await asyncio.sleep(interval)
