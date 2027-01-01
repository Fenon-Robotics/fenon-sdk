"""The local link between this computer's arms and the Console page in its browser: a WebSocket.

It listens on 127.0.0.1 only. The browser names the page's origin, and only the Console the person signed in
to is let in; a request without an origin is refused too. The program sends ``State`` about 15 times a
second. A page that sends ``WatchBench`` also gets every camera's picture and the list of takes; one that
never does hears only ``State``, so an older page isn't confused. Pictures and a take's files are binary:
one line of JSON, then the bytes. The page may say where things stand (``PlaceArm``, ``PlaceCamera``),
start, finish, answer, delete and open takes, and say four things more: ``ShowingArms``, which project's
arms are on screen, which other open Console pages don't say; ``CalibrateArm``, the person's next step in a
calibration; ``FollowArm``, that a robot arm may copy the one in hand; and ``StopArms``, to switch every arm
that may be powered off. A page names each attempt and each session; no other page can steer them. When the
page goes away a calibration is cancelled, and a robot arm stops and holds. Any page may stop the arms.
Copying starts only between arms placed as a pair at that moment, with a picture from every placed camera,
which has to last until the motors are on.

Whatever touches the disk waits in a queue of its own for each page, so ``StopArms`` and ``FollowArm`` never
wait behind it. An arm that is copying, or being copied, keeps its place until that has ended. A take's
files are sent in parts, under the name the page gave its request.

``version`` changes when an older page could misread the messages.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from io import SEEK_CUR
from typing import Annotated, BinaryIO, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed
from websockets.typing import Origin

from .calibration import Step
from .cameras import Cameras, CameraStatus, CameraView, Previews
from .config import WORKSTATION_LIMITS
from .follow import FollowStep, HoldReason
from .places import Place, Places
from .ports import ArmKind
from .rig import ArmReading, ArmStatus, CalibrationAction, FollowProblem, PairReading, Rig
from .takes import Recorder, RecorderStep, Take, TakeArm, TakeProblem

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
    stays_on: bool


class State(BaseModel):
    type: Literal["state"] = "state"
    version: int = LINK_VERSION
    computer: str
    project: str
    arms: list[ArmState]
    pairs: list[PairReport]
    cameras: list[CameraReport]
    recorder: RecorderReport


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


class CameraReport(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    view: CameraView | None
    status: CameraStatus
    width: int | None
    height: int | None


class RecorderReport(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    step: RecorderStep
    number: int | None
    seconds: float
    problem: TakeProblem | None
    taken: Take | None
    is_full: bool


class FollowArm(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["follow_arm"]
    leader: str
    follower: str
    session: str = Field(min_length=8, max_length=64)
    action: Literal["start", "stay", "hold"]


class PlaceCamera(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["place_camera"]
    camera: str
    view: CameraView | None


class WatchBench(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["watch_bench"]
    on: bool


class StartTake(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["start_take"]
    task: str = Field(min_length=1, max_length=200)


class FinishTake(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["finish_take"]


class AnswerTake(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["answer_take"]
    take: str
    worked: bool | None


class DeleteTake(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["delete_take"]
    take: str


class OpenTake(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["open_take"]
    take: str
    request: str = Field(min_length=8, max_length=64)


class TakeList(BaseModel):
    type: Literal["takes"] = "takes"
    takes: list[Take]


class TakeFailed(BaseModel):
    type: Literal["take_failed"] = "take_failed"
    request: str


class PictureHeader(BaseModel):
    type: Literal["picture"] = "picture"
    view: CameraView


class TakeFileHeader(BaseModel):
    type: Literal["take_file"] = "take_file"
    request: str
    name: str
    left: int
    more: bool


class StopArms(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["stop_arms"]


class CalibrateArm(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["calibrate_arm"]
    arm: str
    attempt: str = Field(min_length=8, max_length=64)
    action: CalibrationAction


_Chore = PlaceArm | PlaceCamera | AnswerTake | DeleteTake
_NoWait = CalibrateArm | FollowArm | StopArms | ShowingArms | WatchBench | StartTake | FinishTake | OpenTake
_PageMessage = _Chore | _NoWait
_PAGE_MESSAGE: TypeAdapter[_PageMessage] = TypeAdapter(Annotated[_PageMessage, Field(discriminator="type")])


def _part_of(file: BinaryIO) -> tuple[bytes, bool]:
    data = file.read(WORKSTATION_LIMITS.file_part_bytes)
    more = file.read(1)
    file.seek(-len(more), SEEK_CUR)
    return data, bool(more)


def _with_header(header: BaseModel, data: bytes) -> bytes:
    return header.model_dump_json().encode() + b"\n" + data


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
    def __init__(
        self,
        rig: Rig,
        places: Places,
        cameras: Cameras,
        recorder: Recorder,
        *,
        computer: str,
        project: str,
        console: str,
    ) -> None:
        self._rig = rig
        self._cameras = cameras
        self._recorder = recorder
        self._places = places
        self._computer = computer
        self._project = project
        self._console = console
        self._attempts: dict[tuple[str, str], ServerConnection] = {}
        self._sessions: dict[tuple[str, str, str], ServerConnection] = {}
        self._working: set[asyncio.Task[None]] = set()
        self.arms_shown = asyncio.Event()

    def state(self) -> State:
        return State(
            computer=self._computer,
            project=self._project,
            arms=[self._arm(arm) for arm in self._rig.arms()],
            pairs=[_pair(pair) for pair in self._rig.pairs()],
            cameras=[CameraReport.model_validate(camera) for camera in self._cameras.readings()],
            recorder=RecorderReport.model_validate(self._recorder.state),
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
            stays_on=arm.stays_on,
        )

    @asynccontextmanager
    async def open(self, port: int = WORKSTATION_LIMITS.link_port) -> AsyncGenerator[int]:
        try:
            async with serve(
                self._talk,
                WORKSTATION_LIMITS.link_host,
                port,
                origins=[Origin(self._console)],
                compression=None,
                max_size=WORKSTATION_LIMITS.max_message_bytes,
            ) as server:
                yield next(iter(server.sockets)).getsockname()[1]
        finally:
            if self._working:
                await asyncio.wait(self._working, timeout=WORKSTATION_LIMITS.longest_save_s)

    async def _talk(self, page: ServerConnection) -> None:
        sending = asyncio.create_task(self._send_state(page))
        watching: asyncio.Task[None] | None = None
        opening: asyncio.Task[None] | None = None
        chores: asyncio.Queue[_Chore | None] = asyncio.Queue()
        working = asyncio.create_task(self._do(chores))
        self._working.add(working)
        working.add_done_callback(self._working.discard)
        try:
            with suppress(ConnectionClosed):
                async for message in page:
                    try:
                        request = _PAGE_MESSAGE.validate_json(message)
                    except ValidationError:
                        await page.close(_REFUSED, "Unknown message")
                        return
                    if isinstance(request, PlaceArm):
                        if self._may_place(request):
                            self._places.change(request.arm, request.place)
                            chores.put_nowait(request)
                    elif isinstance(request, _Chore):
                        chores.put_nowait(request)
                    elif isinstance(request, CalibrateArm):
                        attempt = (request.arm, request.attempt)
                        if request.action == "start":
                            self._attempts.setdefault(attempt, page)
                        if self._attempts.get(attempt) is page:
                            self._rig.calibrate(*attempt, request.action)
                    elif isinstance(request, WatchBench):
                        if watching is not None:
                            watching.cancel()
                        watching = asyncio.create_task(self._send_bench(page)) if request.on else None
                    elif isinstance(request, OpenTake):
                        if opening is not None:
                            opening.cancel()
                        opening = asyncio.create_task(self._send_take(page, request))
                    elif isinstance(request, StartTake):
                        self._recorder.record(request.task, self._following(), list(self._cameras.pictures()))
                    elif isinstance(request, FinishTake):
                        self._recorder.stop()
                    elif isinstance(request, StopArms):
                        self._rig.stop_all()
                    elif isinstance(request, FollowArm):
                        session = (request.leader, request.follower, request.session)
                        is_start = request.action == "start"
                        if is_start and not self._may_start(request.leader, request.follower):
                            continue
                        if is_start:
                            self._sessions.setdefault(session, page)
                        if self._sessions.get(session) is page:
                            self._rig.follow(*session, request.action, self._cameras.are_live)
                    elif request.project == self._project:
                        self.arms_shown.set()
        finally:
            sending.cancel()
            chores.put_nowait(None)
            for task in (watching, opening):
                if task is not None:
                    task.cancel()
            for attempt in [attempt for attempt, owner in self._attempts.items() if owner is page]:
                self._rig.calibrate(*attempt, "cancel")
                del self._attempts[attempt]
            for session in [session for session, owner in self._sessions.items() if owner is page]:
                self._rig.follow(*session, "leave")
                del self._sessions[session]

    def _may_place(self, request: PlaceArm) -> bool:
        copying = {arm for pair in self._rig.pairs() for arm in (pair.leader, pair.follower)}
        if request.arm in copying or any(self._places.of(arm) == request.place for arm in copying):
            return False
        here = any(arm.id == request.arm for arm in self._rig.arms())
        return here or (request.place is None and self._places.of(request.arm) is not None)

    async def _do(self, chores: asyncio.Queue[_Chore | None]) -> None:
        while (chore := await chores.get()) is not None:
            match chore:
                case PlaceArm():
                    await asyncio.to_thread(self._places.save)
                case PlaceCamera(camera=camera, view=view):
                    await asyncio.to_thread(self._cameras.put, camera, view)
                case AnswerTake(take=take, worked=worked):
                    with suppress(OSError):
                        await asyncio.to_thread(self._recorder.answer, take, worked)
                case DeleteTake(take=take):
                    with suppress(OSError):
                        await asyncio.to_thread(self._recorder.delete, take)

    async def _send_take(self, page: ServerConnection, take: OpenTake) -> None:
        with suppress(ConnectionClosed):
            try:
                files = await asyncio.to_thread(self._recorder.files, take.take)
                await self._send_files(page, take.request, files)
            except OSError:
                files = {}
            if not files:
                await page.send(TakeFailed(request=take.request).model_dump_json())

    async def _send_files(self, page: ServerConnection, request: str, files: dict[str, BinaryIO]) -> None:
        try:
            for left, (name, file) in zip(range(len(files) - 1, -1, -1), files.items(), strict=True):
                more = True
                while more:
                    data, more = await asyncio.to_thread(_part_of, file)
                    header = TakeFileHeader(request=request, name=name, left=left, more=more)
                    await page.send(_with_header(header, data))
        finally:
            for file in files.values():
                file.close()

    def _may_start(self, leader: str, follower: str) -> bool:
        return self._is_a_pair(leader, follower) and self._cameras.are_live()

    def _is_a_pair(self, leader: str, follower: str) -> bool:
        lead, follow = self._places.of(leader), self._places.of(follower)
        if lead is None or follow is None or lead.side != follow.side:
            return False
        return (lead.role, follow.role) == ("leader", "follower")

    def _following(self) -> list[TakeArm]:
        arms: list[TakeArm] = []
        for pair in self._rig.pairs():
            place = self._places.of(pair.follower)
            if place is not None and pair.state is not None and pair.state.step == "following":
                arms.append(
                    TakeArm(side=place.side, follower=pair.follower, leader=pair.leader, ranges=pair.ranges)
                )
        return arms

    async def _send_bench(self, page: ServerConnection) -> None:
        previews, sent = Previews(), None
        with suppress(ConnectionClosed):
            while True:
                changes, takes = self._recorder.takes
                if changes != sent:
                    await page.send(TakeList(takes=takes).model_dump_json())
                    sent = changes
                for view, picture in await asyncio.to_thread(previews.fresh, self._cameras.pictures()):
                    await page.send(_with_header(PictureHeader(view=view), picture))
                await asyncio.sleep(WORKSTATION_LIMITS.preview_period_s)

    async def _send_state(self, page: ServerConnection) -> None:
        with suppress(ConnectionClosed):
            while True:
                await page.send(self.state().model_dump_json())
                await asyncio.sleep(WORKSTATION_LIMITS.state_period_s)
