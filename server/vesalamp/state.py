"""Desired relay state, and putting boards back into it.

Relay state on the board is volatile: RelayControl::begin() clears every
channel, so a power cut silently returns a board to all-off while the server
still believes it is on. This module keeps the intended state, survives a
server restart, and pushes it back with a single RELAY MASK on reconnect.

It also means a command issued while a board is offline is not lost: it is
recorded and applied when the board comes back.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

log = logging.getLogger(__name__)


class StateStore:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._desired: dict[str, int] = {}
        self._reported: dict[str, int] = {}
        self._load()

    # -- persistence -------------------------------------------------------

    def _load(self) -> None:
        if self._path is None or not self._path.is_file():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            self._desired = {str(name): int(mask) for name, mask in (raw.get("desired") or {}).items()}
            log.info("restored desired state for %d boards from %s", len(self._desired), self._path)
        except (OSError, ValueError) as error:
            log.warning("could not read %s: %s", self._path, error)

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps({"desired": self._desired}, indent=2), encoding="utf-8")
        except OSError as error:
            log.warning("could not write %s: %s", self._path, error)

    # -- accessors ---------------------------------------------------------

    def desired(self, name: str) -> int | None:
        """Intended mask, or None when this board was never commanded."""
        return self._desired.get(name)

    def reported(self, name: str) -> int | None:
        """Mask last confirmed by the board itself."""
        return self._reported.get(name)

    def set_desired(self, name: str, mask: int) -> None:
        if self._desired.get(name) == mask:
            return
        self._desired[name] = mask
        self._save()

    def set_reported(self, name: str, mask: int) -> None:
        self._reported[name] = mask

    def forget_reported(self, name: str) -> None:
        """Called on disconnect: what the board reported is no longer current."""
        self._reported.pop(name, None)

    def in_sync(self, name: str) -> bool:
        desired = self._desired.get(name)
        return desired is None or self._reported.get(name) == desired


def parse_mask_reply(reply: str) -> int | None:
    """Pull the relay bitmask out of a STATUS or RELAY MASK reply."""
    for token in reply.split():
        if token.startswith("relays=0x"):
            try:
                return int(token[len("relays=0x") :], 16)
            except ValueError:
                return None
        if token.startswith("state=0x"):
            try:
                return int(token[len("state=0x") :], 16)
            except ValueError:
                return None
    return None
