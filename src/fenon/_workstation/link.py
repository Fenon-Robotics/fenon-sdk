"""The local link between this computer's arms and the Console page in its browser: a WebSocket.

It listens on 127.0.0.1 only. The browser names the page's origin, and only the Console the person signed in
to is let in; a request without an origin is refused too. The program sends ``State`` about 15 times a
second. The page may send ``PlaceArm``, which only says where an arm stands. ``version`` changes when an
older page could misread the messages.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed
from websockets.typing import Origin

from .config import WORKSTATION_LIMITS
from .places import Place, Places
from .rig import ArmReading, ArmStatus, Rig

LINK_VERSION = 1
_REFUSED = 1008


class ArmState(BaseModel):
    id: str
    device: str
    status: ArmStatus
    used_by: str | None
    place: Place | None
    joints: dict[str, int] | None
    moved: bool


class State(BaseModel):
    type: Literal["state"] = "state"
    version: int = LINK_VERSION
    computer: str
    project: str
    arms: list[ArmState]


class PlaceArm(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["place_arm"]
    arm: str
    place: Place | None


class ConsoleLink:
    def __init__(self, rig: Rig, places: Places, *, computer: str, project: str, console: str) -> None:
        self._rig = rig
        self._places = places
        self._computer = computer
        self._project = project
        self._console = console
        self.page_joined = asyncio.Event()

    def state(self) -> State:
        return State(
            computer=self._computer, project=self._project, arms=[self._arm(arm) for arm in self._rig.arms()]
        )

    def _arm(self, arm: ArmReading) -> ArmState:
        return ArmState(
            id=arm.id,
            device=arm.device,
            status=arm.status,
            used_by=arm.used_by,
            place=self._places.of(arm.id),
            joints=arm.joints,
            moved=arm.moved,
        )

    @asynccontextmanager
    async def open(self, port: int = WORKSTATION_LIMITS.link_port) -> AsyncGenerator[int]:
        async with serve(
            self._talk,
            WORKSTATION_LIMITS.link_host,
            port,
            origins=[Origin(self._console)],
            compression=None,
            max_size=WORKSTATION_LIMITS.max_message_bytes,
        ) as server:
            yield next(iter(server.sockets)).getsockname()[1]

    async def _talk(self, page: ServerConnection) -> None:
        self.page_joined.set()
        sending = asyncio.create_task(self._send_state(page))
        try:
            with suppress(ConnectionClosed):
                async for message in page:
                    try:
                        request = PlaceArm.model_validate_json(message)
                    except ValidationError:
                        await page.close(_REFUSED, "Unknown message")
                        return
                    if any(arm.id == request.arm for arm in self._rig.arms()):
                        await asyncio.to_thread(self._places.put, request.arm, request.place)
        finally:
            sending.cancel()

    async def _send_state(self, page: ServerConnection) -> None:
        with suppress(ConnectionClosed):
            while True:
                await page.send(self.state().model_dump_json())
                await asyncio.sleep(WORKSTATION_LIMITS.state_period_s)
