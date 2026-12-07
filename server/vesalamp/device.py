"""One board, one persistent WSS connection.

The connection is held open because a TLS handshake costs 100-200 ms on the
ESP32; reconnecting per command would make fleet-wide operations sluggish.
Commands are tagged with "#<n>" so a reply can be matched to the command that
caused it, and untagged lines are surfaced as asynchronous board events.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import os
import re
import ssl
from typing import Awaitable, Callable

import websockets

from .discovery import BoardInfo

log = logging.getLogger(__name__)

# 2026-11-25: the shared WSS certificate (BESA_LAMP_S3 firmware) now lists
# besa-lamp1..64.local, so besa-lampN boards are verified against their own
# name. Any other name falls back to a name from the certificate. That loses
# nothing: every board carries the same certificate and key, so a hostname
# match never proved which board it was -- the controller checks the board's
# STATUS name right after connecting.
CERT_NAME = re.compile(r"^besa-lamp([1-9]|[1-5][0-9]|6[0-4])$")
FALLBACK_TLS_NAME = os.environ.get("VESALAMP_TLS_NAME", "besa-lamp1.local")

RECONNECT_DELAY = 3.0
DEFAULT_TIMEOUT = 5.0


class Device:
    def __init__(
        self,
        info: BoardInfo,
        ssl_context: ssl.SSLContext,
        *,
        on_event: Callable[[str, str], None] | None = None,
        on_connect: Callable[[str], Awaitable[None]] | None = None,
        resolve_by_name: bool = False,
    ) -> None:
        self.info = info
        self._ssl = ssl_context
        self._on_event = on_event
        self._on_connect = on_connect
        self._resolve_by_name = resolve_by_name
        self._connection = None
        self._task: asyncio.Task | None = None
        self._stopping = False
        self._sequence = itertools.count(1)
        self._pending: dict[str, asyncio.Future[str]] = {}

    @property
    def name(self) -> str:
        return self.info.name

    @property
    def connected(self) -> bool:
        return self._connection is not None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stopping = False
            self._task = asyncio.create_task(self._run(), name=f"device:{self.name}")

    async def stop(self) -> None:
        self._stopping = True
        if self._connection is not None:
            await self._connection.close()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def update(self, info: BoardInfo) -> bool:
        """Adopt a new endpoint. Returns True when a reconnect is needed."""
        if (info.address, info.port) == (self.info.address, self.info.port):
            self.info = info
            return False
        log.info("%s: endpoint moved to %s:%s", self.name, info.address, info.port)
        self.info = info
        return True

    # -- connection loop ---------------------------------------------------

    def _target(self) -> tuple[str, dict]:
        """URI plus the kwargs that pin the TCP target and the verified name.

        Discovery already resolved the address, so by default we dial the IP
        and still verify the certificate against the board's mDNS name. That
        keeps TLS verification intact without relying on the operating system
        to resolve .local names.
        """
        tls_name = self.info.hostname if CERT_NAME.match(self.name) else FALLBACK_TLS_NAME
        if self._resolve_by_name and tls_name == self.info.hostname:
            return f"wss://{self.info.hostname}:{self.info.port}{self.info.path}", {}
        uri = f"wss://{self.info.hostname}:{self.info.port}{self.info.path}"
        return uri, {"host": self.info.address, "server_hostname": tls_name}

    async def _run(self) -> None:
        while not self._stopping:
            uri, kwargs = self._target()
            try:
                async with websockets.connect(uri, ssl=self._ssl, open_timeout=8, **kwargs) as connection:
                    self._connection = connection
                    log.info("%s: connected (%s)", self.name, self.info.address)
                    # Reconciliation runs as its own task: it issues commands
                    # and waits for replies, which only arrive once the read
                    # loop below is running.
                    if self._on_connect is not None:
                        asyncio.create_task(self._on_connect(self.name), name=f"reconcile:{self.name}")
                    await self._read_loop(connection)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - report and retry
                log.warning("%s: %s", self.name, error)
            finally:
                self._connection = None
                self._fail_pending("connection closed")
            if self._stopping:
                break
            await asyncio.sleep(RECONNECT_DELAY)

    async def _read_loop(self, connection) -> None:
        async for message in connection:
            if isinstance(message, bytes):
                message = message.decode("utf-8", errors="replace")
            self._dispatch(message)

    def _dispatch(self, line: str) -> None:
        tag, _, body = self._split_tag(line)
        if tag is not None:
            future = self._pending.pop(tag, None)
            if future is not None and not future.done():
                future.set_result(body)
                return
        if self._on_event is not None:
            self._on_event(self.name, line)

    @staticmethod
    def _split_tag(line: str) -> tuple[str | None, str, str]:
        if not line.startswith("#"):
            return None, "", line
        head, separator, rest = line.partition(" ")
        tag = head[1:]
        if not separator or not tag.isdigit():
            return None, "", line
        return tag, head, rest

    def _fail_pending(self, reason: str) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(ConnectionError(reason))
        self._pending.clear()

    # -- commands ----------------------------------------------------------

    async def send(self, command: str, timeout: float = DEFAULT_TIMEOUT) -> str:
        """Send a command and return its matching reply."""
        connection = self._connection
        if connection is None:
            raise ConnectionError(f"{self.name} is not connected")
        tag = str(next(self._sequence))
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._pending[tag] = future
        try:
            await connection.send(f"#{tag} {command}")
            return await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError as error:
            raise TimeoutError(f"{self.name} did not answer {command!r} in {timeout}s") from error
        finally:
            self._pending.pop(tag, None)

    async def send_nowait(self, command: str) -> None:
        """Fire and forget, for commands that drop the link (WIFI SET)."""
        connection = self._connection
        if connection is None:
            raise ConnectionError(f"{self.name} is not connected")
        await connection.send(command)
