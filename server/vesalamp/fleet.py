"""Fleet controller: discovery plus one connection per board.

A single process and a single event loop hold every board connection. All the
boards share one SSL context because they share one certificate, which is the
whole point of the shared-certificate design.
"""

from __future__ import annotations

import asyncio
import logging
import ssl
from pathlib import Path
from typing import Awaitable, Callable

from .device import Device
from .discovery import BoardInfo, Discovery

log = logging.getLogger(__name__)


def build_ssl_context(cafile: Path) -> ssl.SSLContext:
    if not cafile.is_file():
        raise SystemExit(
            f"certificate not found: {cafile}\n"
            "Copy cert/wss_server.crt from the build machine, or regenerate it with\n"
            "  python tools/generate_wss_certificate.py"
        )
    # Hostname checking stays on: the board is verified as vesa-lampN.local.
    return ssl.create_default_context(cafile=str(cafile))


class Fleet:
    def __init__(
        self,
        cafile: Path,
        *,
        on_event: Callable[[str, str], None] | None = None,
        on_connect: Callable[[str], Awaitable[None]] | None = None,
        resolve_by_name: bool = False,
        discovery: bool = True,
    ) -> None:
        self._ssl = build_ssl_context(cafile)
        self._on_event = on_event
        self._on_connect = on_connect
        self._resolve_by_name = resolve_by_name
        self._devices: dict[str, Device] = {}
        # Boards added by address from the RCS registry rather than found by
        # mDNS. mDNS wins: once a board announces itself it leaves this set.
        self._static: set[str] = set()
        self._discovery = Discovery(self._handle_found, self._handle_lost) if discovery else None

    @property
    def devices(self) -> dict[str, Device]:
        return self._devices

    def names(self) -> list[str]:
        return sorted(self._devices)

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        if self._discovery is not None:
            self._discovery.start()
        else:
            log.info("discovery: mDNS disabled, boards come from the registry only")

    async def stop(self) -> None:
        if self._discovery is not None:
            await self._discovery.stop()
        await asyncio.gather(*(device.stop() for device in self._devices.values()), return_exceptions=True)
        self._devices.clear()

    def _handle_found(self, info: BoardInfo) -> None:
        if not info.provisioned:
            log.warning("%s is unprovisioned. Connect USB and run: NAME vesa-lamp<n>", info)
        self._static.discard(info.name)
        existing = self._devices.get(info.name)
        if existing is None:
            device = Device(
                info,
                self._ssl,
                on_event=self._on_event,
                on_connect=self._on_connect,
                resolve_by_name=self._resolve_by_name,
            )
            self._devices[info.name] = device
            device.start()
            log.info("discovered %s", info)
        elif existing.update(info):
            asyncio.create_task(self._restart(existing))

    async def _restart(self, device: Device) -> None:
        await device.stop()
        device.start()

    # -- boards registered by address ---------------------------------------

    def static_names(self) -> set[str]:
        return set(self._static)

    def add_static(self, info: BoardInfo) -> None:
        """Connect to a board by its registered address.

        Ignored for a board mDNS already found: its own announcement is more
        current than a typed-in address.
        """
        existing = self._devices.get(info.name)
        if existing is None:
            device = Device(
                info,
                self._ssl,
                on_event=self._on_event,
                on_connect=self._on_connect,
                resolve_by_name=False,  # the whole point is dialing the address
            )
            self._devices[info.name] = device
            self._static.add(info.name)
            device.start()
            log.info("registered %s", info)
        elif info.name in self._static and existing.update(info):
            asyncio.create_task(self._restart(existing))

    async def remove(self, name: str) -> None:
        """Disconnect and forget a board (registry removal or failed identity check)."""
        self._static.discard(name)
        device = self._devices.pop(name, None)
        if device is not None:
            await device.stop()
            log.info("%s removed", name)

    def _handle_lost(self, name: str) -> None:
        # The board stopped advertising. Keep the device so the reconnect loop
        # picks it up when it comes back; only log the transition.
        log.info("%s went away", name)

    # -- commands ----------------------------------------------------------

    async def send(self, name: str, command: str, timeout: float = 5.0) -> str:
        device = self._devices.get(name)
        if device is None:
            raise KeyError(f"unknown board: {name}")
        return await device.send(command, timeout)

    async def broadcast(self, command: str, timeout: float = 5.0) -> dict[str, str | Exception]:
        """Run one command on every connected board, in parallel."""
        targets = [device for device in self._devices.values() if device.connected]
        results = await asyncio.gather(
            *(device.send(command, timeout) for device in targets),
            return_exceptions=True,
        )
        return {device.name: result for device, result in zip(targets, results)}

    async def wait_for_boards(self, count: int = 1, timeout: float = 10.0) -> bool:
        """Wait until `count` boards are connected. Useful for one-shot runs."""
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if sum(1 for device in self._devices.values() if device.connected) >= count:
                return True
            await asyncio.sleep(0.2)
        return False
