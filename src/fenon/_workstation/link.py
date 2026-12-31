"""The local link between this computer's arms and the Console page in its browser: a WebSocket.

It listens on 127.0.0.1 only. The browser names the page's origin, and only the Console the person signed in
to is let in; a request without an origin is refused too. The program sends ``State`` about 15 times a
second. The page may say five things: ``PlaceArm``, where an arm stands; ``ShowingArms``, which project's
arms are on screen, which other open Console pages don't say; ``CalibrateArm``, the person's next step in a
calibration; ``FollowArm``, that a robot arm may copy the one in hand; and ``LetGo``, to switch it off.
A page names each attempt and each session; no other page can steer them. When the page goes away a
calibration is cancelled, and a robot arm stops and holds. Any page may let an arm go.
``version`` changes when an older page could misread the messages.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed
from websockets.typing import Origin

from .calibration import Step
from .config import WORKSTATION_LIMITS
from .follow import FollowStep, HoldReason
from .places import Place, Places
from .ports import ArmKind
from .rig import ArmReading, ArmStatus, CalibrationAction, FollowProblem, PairReading, Rig

LINK_VERSION = 1
_REFUSED = 1008


class CalibrationReport(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    attempt: str
    step: Step
    ranges: dict[str, tuple[int, int]]
    short: tuple[str, ...]
    past_turn: tuple[str, ...]


class ArmState(BaseModel):
    id: str
    device: str
    status: ArmStatus
    kind: ArmKind
    used_by: str | None
    place: Place | None
    joints: dict[str, float] | None
    gripper_range: tuple[int, int] | None
    moved: bool
    calibration: CalibrationReport | None
    can_calibrate: bool
    unfinished: bool
    motors_on: bool


class State(BaseModel):
    type: Literal["state"] = "state"
    version: int = LINK_VERSION
    computer: str
    project: str
    arms: list[ArmState]
    pairs: list[PairReport]


class PlaceArm(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["place_arm"]
    arm: str
    place: Place | None


class ShowingArms(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["showing_arms"]
    project: str


class PairReport(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    leader: str
    follower: str
    session: str
    step: FollowStep | None
    reason: HoldReason | None
    apart: tuple[str, ...]
    problem: FollowProblem | None


class FollowArm(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["follow_arm"]
    leader: str
    follower: str
    session: str = Field(min_length=8, max_length=64)
    action: Literal["start", "stay", "hold"]


class LetGo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["let_go"]
    arm: str


class CalibrateArm(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["calibrate_arm"]
    arm: str
    attempt: str = Field(min_length=8, max_length=64)
    action: CalibrationAction


_PageMessage = PlaceArm | ShowingArms | CalibrateArm | FollowArm | LetGo
_PAGE_MESSAGE: TypeAdapter[_PageMessage] = TypeAdapter(Annotated[_PageMessage, Field(discriminator="type")])


def _pair(pair: PairReading) -> PairReport:
    state = pair.state
    return PairReport(
        leader=pair.leader,
        follower=pair.follower,
        session=pair.session,
        step=state and state.step,
        reason=state and state.reason,
        apart=state.apart if state else (),
        problem=pair.problem,
    )


class ConsoleLink:
    def __init__(self, rig: Rig, places: Places, *, computer: str, project: str, console: str) -> None:
        self._rig = rig
        self._places = places
        self._computer = computer
        self._project = project
        self._console = console
        self._attempts: dict[tuple[str, str], ServerConnection] = {}
        self._sessions: dict[tuple[str, str, str], ServerConnection] = {}
        self.arms_shown = asyncio.Event()

    def state(self) -> State:
        return State(
            computer=self._computer,
            project=self._project,
            arms=[self._arm(arm) for arm in self._rig.arms()],
            pairs=[_pair(pair) for pair in self._rig.pairs()],
        )

    def _arm(self, arm: ArmReading) -> ArmState:
        return ArmState(
            id=arm.id,
            device=arm.device,
            status=arm.status,
            kind=arm.kind,
            used_by=arm.used_by,
            place=self._places.of(arm.id),
            joints=arm.joints,
            gripper_range=arm.gripper_range,
            moved=arm.moved,
            calibration=arm.calibration and CalibrationReport.model_validate(arm.calibration),
            can_calibrate=arm.can_calibrate,
            unfinished=arm.unfinished,
            motors_on=arm.motors_on,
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
        sending = asyncio.create_task(self._send_state(page))
        try:
            with suppress(ConnectionClosed):
                async for message in page:
                    try:
                        request = _PAGE_MESSAGE.validate_json(message)
                    except ValidationError:
                        await page.close(_REFUSED, "Unknown message")
                        return
                    if isinstance(request, PlaceArm):
                        await self._place(request)
                    elif isinstance(request, CalibrateArm):
                        attempt = (request.arm, request.attempt)
                        if request.action == "start":
                            self._attempts.setdefault(attempt, page)
                        if self._attempts.get(attempt) is page:
                            self._rig.calibrate(*attempt, request.action)
                    elif isinstance(request, LetGo):
                        self._rig.let_go(request.arm)
                    elif isinstance(request, FollowArm):
                        session = (request.leader, request.follower, request.session)
                        if request.action == "start":
                            self._sessions.setdefault(session, page)
                        if self._sessions.get(session) is page:
                            self._rig.follow(*session, request.action)
                    elif request.project == self._project:
                        self.arms_shown.set()
        finally:
            sending.cancel()
            for attempt in [attempt for attempt, owner in self._attempts.items() if owner is page]:
                self._rig.calibrate(*attempt, "cancel")
                del self._attempts[attempt]
            for session in [session for session, owner in self._sessions.items() if owner is page]:
                self._rig.follow(*session, "leave")
                del self._sessions[session]

    async def _place(self, request: PlaceArm) -> None:
        here = any(arm.id == request.arm for arm in self._rig.arms())
        if here or (request.place is None and self._places.of(request.arm) is not None):
            await asyncio.to_thread(self._places.put, request.arm, request.place)

    async def _send_state(self, page: ServerConnection) -> None:
        with suppress(ConnectionClosed):
            while True:
                await page.send(self.state().model_dump_json())
                await asyncio.sleep(WORKSTATION_LIMITS.state_period_s)
