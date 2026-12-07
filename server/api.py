#!/usr/bin/env python3
"""REST API for the VESA lamp AC fleet.

    uvicorn api:app --host 0.0.0.0 --port 8000
    python api.py                       # same thing, with defaults

Boards are addressed by device name only; the API never exposes an IP as an
identifier. Addresses appear in responses for diagnostics, but nothing upstream
needs them: replace a board, give it the same name, and every caller keeps
working.

Environment:
    VESALAMP_CONFIG   board inventory YAML   (default ./fleet.yaml)
    VESALAMP_CA       trusted certificate    (default ./cert/wss_server.crt)
    VESALAMP_STATE    desired-state file     (default ./state.json)
    VESALAMP_RCS_URL  RCS backend to read the lamp registry from (default http://127.0.0.1:8002, empty = off)
    VESALAMP_BOARD_PORT  WSS port for boards added by address (default 5000)
    VESALAMP_MDNS     0 to turn mDNS discovery off and use the registry only (default 1)
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field

sys.path.insert(0, str(Path(__file__).resolve().parent))

from vesalamp.config import load_config  # noqa: E402
from vesalamp import registry  # noqa: E402
from vesalamp.controller import ApplyResult, BoardNotFound, BoardView, Controller  # noqa: E402

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("VESALAMP_CONFIG", ROOT / "fleet.yaml"))
CA_PATH = Path(os.environ.get("VESALAMP_CA", ROOT / "cert" / "wss_server.crt"))
STATE_PATH = Path(os.environ.get("VESALAMP_STATE", ROOT / "state.json"))
RCS_URL = os.environ.get("VESALAMP_RCS_URL", "http://127.0.0.1:8002")
BOARD_PORT = int(os.environ.get("VESALAMP_BOARD_PORT", "5000"))
MDNS = os.environ.get("VESALAMP_MDNS", "1") != "0"

log = logging.getLogger("vesalamp.api")
controller: Controller | None = None


# -- schemas ---------------------------------------------------------------


class BoardOut(BaseModel):
    name: str
    label: str
    online: bool
    address: str | None = None
    port: int | None = None
    provisioned: bool
    known: bool
    desired: str | None = Field(None, description="intended relay mask, hex")
    reported: str | None = Field(None, description="mask last confirmed by the board, hex")
    in_sync: bool
    channels: dict[str, bool]
    error: str | None = Field(None, description="why the board was disconnected, e.g. a registry address pointing at another board")

    @classmethod
    def of(cls, view: BoardView) -> "BoardOut":
        return cls(
            name=view.name,
            label=view.label,
            online=view.online,
            address=view.address,
            port=view.port,
            provisioned=view.provisioned,
            known=view.known,
            desired=None if view.desired is None else f"0x{view.desired:02x}",
            reported=None if view.reported is None else f"0x{view.reported:02x}",
            in_sync=view.in_sync,
            channels=view.channels,
            error=view.error,
        )


class ApplyOut(BaseModel):
    name: str
    desired: str
    applied: bool = Field(description="False when the board was offline and the change was only recorded")
    reported: str | None = None
    detail: str

    @classmethod
    def of(cls, result: ApplyResult) -> "ApplyOut":
        return cls(
            name=result.name,
            desired=f"0x{result.desired:02x}",
            applied=result.applied,
            reported=None if result.reported is None else f"0x{result.reported:02x}",
            detail=result.detail,
        )


class ChannelsIn(BaseModel):
    channels: dict[str, bool] = Field(description='alias or channel number to state, e.g. {"red": true, "2": false}')


class MaskIn(BaseModel):
    mask: int = Field(ge=0, description="full relay bitmask, bit 0 = CH1")


class AllIn(BaseModel):
    on: bool


class CommandIn(BaseModel):
    command: str
    timeout: float = Field(5.0, gt=0, le=60)


# -- app -------------------------------------------------------------------


@asynccontextmanager
async def lifespan(_: FastAPI):
    global controller
    config = load_config(CONFIG_PATH)
    controller = Controller(config, CA_PATH, STATE_PATH, discovery=MDNS)
    await controller.start()
    log.info("discovery running; boards appear as they announce themselves")
    registry_task = None
    if RCS_URL:
        registry_task = asyncio.create_task(registry.run(controller, RCS_URL, port=BOARD_PORT), name="registry")
    try:
        yield
    finally:
        if registry_task is not None:
            registry_task.cancel()
        await controller.stop()
        controller = None


app = FastAPI(title="VESA Lamp AC Fleet", version="1.0.0", lifespan=lifespan)


def require_controller() -> Controller:
    if controller is None:
        raise HTTPException(503, "controller is not running")
    return controller


def resolve(result: ApplyResult, response: Response) -> ApplyOut:
    # 202 means "recorded but not on the hardware yet", which is the honest
    # answer for an offline board rather than pretending it succeeded.
    response.status_code = 200 if result.applied else 202
    return ApplyOut.of(result)


@app.get("/health")
async def health() -> dict:
    instance = require_controller()
    views = instance.views()
    return {
        "status": "ok",
        "boards": len(views),
        "online": sum(1 for view in views if view.online),
        "out_of_sync": [view.name for view in views if not view.in_sync],
    }


@app.get("/boards", response_model=list[BoardOut])
async def list_boards() -> list[BoardOut]:
    return [BoardOut.of(view) for view in require_controller().views()]


@app.get("/boards/{name}", response_model=BoardOut)
async def get_board(name: str) -> BoardOut:
    try:
        return BoardOut.of(require_controller().view(name))
    except BoardNotFound:
        raise HTTPException(404, f"unknown board: {name}") from None


@app.post("/boards/{name}/relays", response_model=ApplyOut)
async def set_channels(name: str, body: ChannelsIn, response: Response) -> ApplyOut:
    try:
        return resolve(await require_controller().set_channels(name, body.channels), response)
    except BoardNotFound:
        raise HTTPException(404, f"unknown board: {name}") from None
    except ValueError as error:
        raise HTTPException(400, str(error)) from None


@app.put("/boards/{name}/relays", response_model=ApplyOut)
async def set_mask(name: str, body: MaskIn, response: Response) -> ApplyOut:
    try:
        return resolve(await require_controller().set_mask(name, body.mask), response)
    except BoardNotFound:
        raise HTTPException(404, f"unknown board: {name}") from None
    except ValueError as error:
        raise HTTPException(400, str(error)) from None


@app.post("/boards/{name}/relays/all", response_model=ApplyOut)
async def set_board_all(name: str, body: AllIn, response: Response) -> ApplyOut:
    try:
        return resolve(await require_controller().set_all(name, body.on), response)
    except BoardNotFound:
        raise HTTPException(404, f"unknown board: {name}") from None


@app.post("/broadcast/relays/all", response_model=list[ApplyOut])
async def broadcast_all(body: AllIn) -> list[ApplyOut]:
    results = await require_controller().broadcast_all(body.on)
    return [ApplyOut.of(result) for result in results]


@app.post("/boards/{name}/command")
async def raw_command(name: str, body: CommandIn) -> dict:
    """Escape hatch for anything the typed endpoints do not cover.

    WIFI SET is deliberately not usable here: it drops the link before a reply
    can arrive. Use the CLI for provisioning.
    """
    try:
        return {"name": name, "reply": await require_controller().raw(name, body.command, body.timeout)}
    except BoardNotFound:
        raise HTTPException(404, f"unknown board: {name}") from None
    except (ConnectionError, TimeoutError) as error:
        raise HTTPException(503, str(error)) from None


def main() -> int:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    uvicorn.run(app, host=os.environ.get("VESALAMP_HOST", "0.0.0.0"), port=int(os.environ.get("VESALAMP_PORT", "8000")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
