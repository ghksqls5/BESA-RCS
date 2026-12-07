"""Board control with intent tracking.

Sits between the REST layer and the raw fleet. Every relay change is recorded
as intent first, then applied if the board is reachable. A board that is
offline -- or that rebooted and came back all-off -- is brought back to its
intended state automatically on reconnect.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

from .config import FleetConfig
from .fleet import Fleet
from .state import StateStore, parse_mask_reply

log = logging.getLogger(__name__)


class BoardNotFound(KeyError):
    pass


@dataclass
class ApplyResult:
    name: str
    desired: int
    applied: bool  # False when the board is offline and intent was only recorded
    reported: int | None
    detail: str


@dataclass
class BoardView:
    name: str
    label: str
    online: bool
    address: str | None
    port: int | None
    provisioned: bool
    known: bool
    desired: int | None
    reported: int | None
    in_sync: bool
    channels: dict[str, bool]


class Controller:
    def __init__(self, config: FleetConfig, cafile: Path, state_path: Path | None, *, resolve_by_name: bool = False) -> None:
        self.config = config
        self.store = StateStore(state_path)
        self.fleet = Fleet(
            cafile,
            on_event=self._handle_event,
            on_connect=self._reconcile,
            resolve_by_name=resolve_by_name,
        )

    async def start(self) -> None:
        await self.fleet.start()

    async def stop(self) -> None:
        await self.fleet.stop()

    # -- board events ------------------------------------------------------

    def _handle_event(self, name: str, line: str) -> None:
        log.info("[%s] %s", name, line)

    async def _reconcile(self, name: str) -> None:
        """Runs on every (re)connection, including the first."""
        desired = self.store.desired(name)
        try:
            if desired is None:
                # Never commanded: adopt whatever the board currently holds so
                # the API reports truth rather than a guess.
                reply = await self.fleet.send(name, "STATUS")
                mask = parse_mask_reply(reply)
                if mask is not None:
                    self.store.set_reported(name, mask)
                    self.store.set_desired(name, mask)
                return
            reply = await self.fleet.send(name, f"RELAY MASK {desired:02x}")
            mask = parse_mask_reply(reply)
            if mask is None:
                log.warning("%s: could not read the mask back from %r", name, reply)
                return
            self.store.set_reported(name, mask)
            if mask != desired:
                log.warning("%s: board settled on 0x%02x, wanted 0x%02x", name, mask, desired)
            else:
                log.info("%s: restored relays to 0x%02x", name, mask)
        except (ConnectionError, TimeoutError, KeyError) as error:
            log.warning("%s: reconcile failed: %s", name, error)

    # -- queries -----------------------------------------------------------

    def view(self, name: str) -> BoardView:
        device = self.fleet.devices.get(name)
        if device is None and not self.config.is_known(name):
            raise BoardNotFound(name)
        board = self.config.get(name)
        desired = self.store.desired(name)
        reported = self.store.reported(name)
        mask = reported if reported is not None else (desired or 0)
        return BoardView(
            name=name,
            label=board.label,
            online=bool(device and device.connected),
            address=device.info.address if device else None,
            port=device.info.port if device else None,
            provisioned=device.info.provisioned if device else False,
            known=self.config.is_known(name),
            desired=desired,
            reported=reported,
            in_sync=self.store.in_sync(name),
            channels=board.aliases_of(mask),
        )

    def views(self) -> list[BoardView]:
        names = set(self.fleet.devices) | set(self.config.boards)
        return [self.view(name) for name in sorted(names)]

    # -- commands ----------------------------------------------------------

    async def set_mask(self, name: str, mask: int) -> ApplyResult:
        if not 0 <= mask <= self.config.full_mask:
            raise ValueError(f"mask must be 0..0x{self.config.full_mask:02x}")
        if name not in self.fleet.devices and not self.config.is_known(name):
            raise BoardNotFound(name)

        self.store.set_desired(name, mask)
        device = self.fleet.devices.get(name)
        if device is None or not device.connected:
            self.store.forget_reported(name)
            return ApplyResult(name, mask, False, None, "board is offline, intent recorded and will be applied on reconnect")

        try:
            reply = await self.fleet.send(name, f"RELAY MASK {mask:02x}")
        except (ConnectionError, TimeoutError) as error:
            self.store.forget_reported(name)
            return ApplyResult(name, mask, False, None, f"send failed, intent recorded: {error}")

        reported = parse_mask_reply(reply)
        if reported is not None:
            self.store.set_reported(name, reported)
        return ApplyResult(name, mask, True, reported, reply)

    async def set_channels(self, name: str, changes: dict[str, bool]) -> ApplyResult:
        """Change some channels by alias or number, leaving the rest alone."""
        board = self.config.get(name)
        current = self.store.desired(name) or 0
        mask = current
        for key, on in changes.items():
            bit = self._bit_for(board, key)
            mask = mask | bit if on else mask & ~bit
        return await self.set_mask(name, mask & self.config.full_mask)

    def _bit_for(self, board, key: str) -> int:
        if key in board.channels:
            return board.mask_for(key)
        if key.isdigit() and 1 <= int(key) <= self.config.channel_count:
            return 1 << (int(key) - 1)
        known = ", ".join(sorted(board.channels)) or "(none configured)"
        raise ValueError(f"unknown channel {key!r} on {board.name}. Aliases: {known}")

    async def set_all(self, name: str, on: bool) -> ApplyResult:
        return await self.set_mask(name, self.config.full_mask if on else 0)

    async def broadcast_all(self, on: bool) -> list[ApplyResult]:
        names = sorted(set(self.fleet.devices) | set(self.config.boards))
        return list(await asyncio.gather(*(self.set_all(name, on) for name in names)))

    async def raw(self, name: str, command: str, timeout: float = 5.0) -> str:
        if name not in self.fleet.devices:
            raise BoardNotFound(name)
        reply = await self.fleet.send(name, command, timeout)
        mask = parse_mask_reply(reply)
        if mask is not None:
            # A raw RELAY/STATUS command moves the board; keep intent aligned
            # so reconnect does not undo what was just asked for.
            self.store.set_reported(name, mask)
            self.store.set_desired(name, mask)
        return reply
