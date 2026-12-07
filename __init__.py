"""mDNS discovery for VESA lamp boards.

Boards advertise _vesalamp._tcp with their device name, WebSocket path and a
provisioned flag. The server therefore holds no board list of its own: plugging
in an eleventh board makes it show up here with no configuration change.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Callable

from zeroconf import ServiceBrowser, ServiceListener, Zeroconf

SERVICE_TYPE = "_vesalamp._tcp.local."

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class BoardInfo:
    """One discovered board."""

    name: str  # vesa-lamp3
    address: str  # 192.168.0.42
    port: int
    path: str  # /ws
    provisioned: bool

    @property
    def hostname(self) -> str:
        """The name the TLS certificate is verified against."""
        return f"{self.name}.local"

    def __str__(self) -> str:
        flag = "" if self.provisioned else " (UNPROVISIONED)"
        return f"{self.name} @ {self.address}:{self.port}{flag}"


def _text(properties: dict, key: str, default: str = "") -> str:
    value = properties.get(key.encode())
    if value is None:
        return default
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)


class _Listener(ServiceListener):
    """Bridges zeroconf's own thread onto the asyncio loop."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        on_add: Callable[[BoardInfo], None],
        on_remove: Callable[[str], None],
    ) -> None:
        self._loop = loop
        self._on_add = on_add
        self._on_remove = on_remove
        self._names: dict[str, str] = {}  # service name -> device name

    def _build(self, zc: Zeroconf, type_: str, name: str) -> BoardInfo | None:
        info = zc.get_service_info(type_, name, timeout=3000)
        if info is None:
            return None
        addresses = info.parsed_addresses()
        if not addresses:
            return None
        properties = info.properties or {}
        device = _text(properties, "name")
        if not device:
            # Fall back to the mDNS hostname: "vesa-lamp3.local." -> "vesa-lamp3"
            device = (info.server or "").rstrip(".").removesuffix(".local")
        if not device:
            return None
        return BoardInfo(
            name=device,
            address=addresses[0],
            port=info.port or 0,
            path=_text(properties, "path", "/ws"),
            provisioned=_text(properties, "provisioned", "0") == "1",
        )

    def add_service(self, zc: Zeroconf, type_: str, name: str) -> None:
        board = self._build(zc, type_, name)
        if board is None:
            log.warning("discovery: %s advertised no usable record", name)
            return
        self._names[name] = board.name
        self._loop.call_soon_threadsafe(self._on_add, board)

    def update_service(self, zc: Zeroconf, type_: str, name: str) -> None:
        # An address or port change arrives as an update; treat it as a re-add
        # so the device layer reconnects to the new endpoint.
        self.add_service(zc, type_, name)

    def remove_service(self, zc: Zeroconf, type_: str, name: str) -> None:
        device = self._names.pop(name, None)
        if device:
            self._loop.call_soon_threadsafe(self._on_remove, device)


class Discovery:
    """Browses the network for boards and reports them to the fleet."""

    def __init__(self, on_add: Callable[[BoardInfo], None], on_remove: Callable[[str], None]) -> None:
        self._on_add = on_add
        self._on_remove = on_remove
        self._zeroconf: Zeroconf | None = None
        self._browser: ServiceBrowser | None = None

    def start(self) -> None:
        loop = asyncio.get_running_loop()
        self._zeroconf = Zeroconf()
        listener = _Listener(loop, self._on_add, self._on_remove)
        self._browser = ServiceBrowser(self._zeroconf, SERVICE_TYPE, listener)
        log.info("discovery: browsing %s", SERVICE_TYPE)

    async def stop(self) -> None:
        # zeroconf's shutdown does blocking I/O, so keep it off the event loop.
        browser, self._browser = self._browser, None
        zeroconf, self._zeroconf = self._zeroconf, None

        def shutdown() -> None:
            if browser is not None:
                browser.cancel()
            if zeroconf is not None:
                zeroconf.close()

        await asyncio.to_thread(shutdown)
