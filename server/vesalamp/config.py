"""Board inventory: labels and channel aliases.

Device names are constrained to vesa-lamp1..64 because they are baked into the
certificate SAN, which the AC boards share with the ESP32-S3-Relay-6CH ones, so
anything meaningful about a board -- where it is, what each relay drives --
lives here instead of in the name.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

import yaml

log = logging.getLogger(__name__)


@dataclass
class BoardConfig:
    name: str
    label: str
    channels: dict[str, int] = field(default_factory=dict)  # alias -> channel 1..2

    def mask_for(self, alias: str) -> int:
        channel = self.channels[alias]
        return 1 << (channel - 1)

    def aliases_of(self, mask: int) -> dict[str, bool]:
        return {alias: bool(mask & (1 << (channel - 1))) for alias, channel in self.channels.items()}


@dataclass
class FleetConfig:
    boards: dict[str, BoardConfig] = field(default_factory=dict)
    channel_count: int = 2

    @property
    def full_mask(self) -> int:
        return (1 << self.channel_count) - 1

    def get(self, name: str) -> BoardConfig:
        """Known boards use their configured labels; unknown ones still work."""
        existing = self.boards.get(name)
        if existing is not None:
            return existing
        return BoardConfig(name=name, label=name)

    def is_known(self, name: str) -> bool:
        return name in self.boards


def load_config(path: Path, channel_count: int = 2) -> FleetConfig:
    if not path.is_file():
        log.warning("no board inventory at %s, running with names only", path)
        return FleetConfig(channel_count=channel_count)

    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    boards: dict[str, BoardConfig] = {}
    for name, entry in (raw.get("boards") or {}).items():
        entry = entry or {}
        channels: dict[str, int] = {}
        for channel, alias in (entry.get("channels") or {}).items():
            channel = int(channel)
            if not 1 <= channel <= channel_count:
                raise ValueError(f"{name}: channel {channel} is outside 1..{channel_count}")
            alias = str(alias)
            if alias in channels:
                raise ValueError(f"{name}: alias {alias!r} is used twice")
            channels[alias] = channel
        boards[str(name)] = BoardConfig(name=str(name), label=str(entry.get("label", name)), channels=channels)

    log.info("board inventory: %d boards from %s", len(boards), path)
    return FleetConfig(boards=boards, channel_count=channel_count)
