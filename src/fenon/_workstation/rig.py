"""The arms plugged into this computer, found and read continuously.

One thread looks for boards; each board has its own thread, so a slow or unplugged one never holds up the
others. A board is an SO-101 when motors 1 to 6 all answer with the model number we know. Joints are only
ever the latest complete reading: they are ``None`` from the moment a motor stops answering, so an old pose
is never passed on as live. A silent board stays open between tries, because reopening one can restart
whatever is behind it.

A Piper is only listened to (``piper.py``). Two of them can share one adapter: the robot arm keeps the board's
ID, and the one a person holds is the same ID with ``-held``.

A calibration runs on the arm's own thread, so nothing else talks to its motors meanwhile. ``_attempts`` holds
the one attempt an arm can have, from its start until its page is done with how it ended, whatever happens to
the board in between: it can leave, come back as another reader, or go silent. Only the attempt's own ID can
steer it. Cancelling takes effect at once, before the next motor is switched off and before anything still
queued, until saving has begun; then the save runs to its end, and ``close`` waits for it.

An arm whose save never finished, in this run or an earlier one, is ``unfinished`` until it's calibrated
again. That comes from the records on disk, so it shows with the arm unplugged too. A record whose
board can't be told for certain is shown on its own. The record a save has just made isn't a warning yet.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event, Lock, Thread
from typing import Literal

from .calibration import ENDED, Calibration, CalibrationState, arm_named, unfinished_arms
from .can import BoardDownError, CanBoards, NoCanBoards
from .config import WORKSTATION_LIMITS
from .motors import SO101_JOINTS, SO101_MODEL_NUMBER, TICKS_PER_TURN, MotorBus, MotorSilentError
from .piper import PiperArm, PiperBus
from .ports import ArmKind, Board, BoardBusyError, BoardForbiddenError, Boards

CalibrationAction = Literal["start", "set_middle", "save", "cancel"]
ArmStatus = Literal["looking", "ready", "silent", "busy", "forbidden", "unsupported", "down"]


@dataclass(frozen=True)
class ArmReading:
    id: str
    device: str
    status: ArmStatus
    kind: ArmKind = "so101"
    used_by: str | None = None
    joints: dict[str, float] | None = None
    gripper_range: tuple[int, int] | None = None
    moved: bool = False
    motor_models: tuple[int, ...] = ()
    calibration: CalibrationState | None = None
    can_calibrate: bool = False
    unfinished: bool = False


@dataclass
class _Attempt:
    id: str
    actions: SimpleQueue[CalibrationAction] = field(default_factory=lambda: SimpleQueue[CalibrationAction]())
    cancelled: Event = field(default_factory=Event)
    saving: Event = field(default_factory=Event)
    state: CalibrationState | None = None
    made_record: bool = False
    ended: bool = False

    @property
    def explains_record(self) -> bool:
        return self.made_record and not self.ended


@dataclass
class _Reader:
    board: Board
    reading: ArmReading
    extra: tuple[ArmReading, ...] = ()
    stop: Event = field(default_factory=Event)
    thread: Thread | None = None
    attempt: _Attempt | None = None


class Rig:
    def __init__(
        self,
        boards: Boards,
        *,
        calibrations: Path,
        can: CanBoards | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._boards = boards
        self._can = can or NoCanBoards()
        self._calibrations = calibrations
        self._monotonic = monotonic
        self._readers: dict[str, _Reader] = {}
        self._leaving: list[_Reader] = []
        self._attempts: dict[str, _Attempt] = {}
        self._unfinished: set[str] = set()
        self._lock = Lock()
        self._scan = Lock()
        self._stop = Event()
        self._search: Thread | None = None

    def start(self) -> None:
        self._look_for_unfinished()
        self._search = Thread(target=self._search_loop, name="fenon-arm-search", daemon=True)
        self._search.start()

    def close(self) -> None:
        self._stop.set()
        if self._search is not None:
            self._search.join(WORKSTATION_LIMITS.stop_timeout_s)
        with self._lock:
            readers = [*self._readers.values(), *self._leaving]
            self._readers.clear()
            for reader in readers:
                reader.stop.set()
        for reader in readers:
            if reader.thread is not None:
                reader.thread.join(WORKSTATION_LIMITS.stop_timeout_s)
                if reader.attempt is not None and reader.attempt.saving.is_set():
                    reader.thread.join(WORKSTATION_LIMITS.longest_save_s)

    def arms(self) -> list[ArmReading]:
        with self._lock:
            readings = {
                reading.id: reading
                for reader in self._readers.values()
                for reading in (reader.reading, *reader.extra)
            }
            for arm in self._unfinished_ids():
                reading = readings.get(arm) or ArmReading(arm, "", "silent")
                readings[arm] = replace(reading, unfinished=True, gripper_range=None)
            for arm, attempt in self._attempts.items():
                reading = readings.get(arm) or ArmReading(arm, "", "silent")
                readings[arm] = replace(reading, calibration=attempt.state)
            return sorted(readings.values(), key=lambda arm: arm.id)

    def _unfinished_ids(self) -> set[str]:
        found: set[str] = set()
        for name in self._unfinished:
            fits = [
                reader.board.id
                for reader in self._readers.values()
                if reader.board.is_known_again and reader.board.id == arm_named(name)
            ]
            found.add(fits[0] if len(fits) == 1 else arm_named(name))
        return {arm for arm in found if arm not in self._attempts or not self._attempts[arm].explains_record}

    def calibrate(self, arm: str, attempt: str, action: CalibrationAction) -> None:
        with self._lock:
            current = self._attempts.get(arm)
            if action == "start":
                fits = [reader for reader in self._readers.values() if reader.board.id == arm]
                if current is None and len(fits) == 1 and fits[0].reading.can_calibrate:
                    self._attempts[arm] = fits[0].attempt = _Attempt(attempt)
            elif current is not None and current.id == attempt:
                if action != "cancel":
                    current.actions.put(action)
                elif current.ended:
                    del self._attempts[arm]
                else:
                    current.cancelled.set()

    def _end_attempt(self, reader: _Reader) -> None:
        self._look_for_unfinished()
        with self._lock:
            attempt, reader.attempt = reader.attempt, None
            if attempt is None:
                return
            attempt.ended = True
            is_over = attempt.state is not None and attempt.state.step in ENDED
            if attempt.cancelled.is_set() or not is_over:
                del self._attempts[reader.board.id]

    def _look_for_unfinished(self) -> None:
        with self._scan, suppress(OSError):
            found = unfinished_arms(self._calibrations)
            with self._lock:
                self._unfinished = found

    def _search_loop(self) -> None:
        while not self._stop.is_set():
            present = [*self._boards.present(), *self._can.present()]
            self._follow({board.device: board for board in present})
            self._look_for_unfinished()
            self._stop.wait(WORKSTATION_LIMITS.search_period_s)

    def _follow(self, present: dict[str, Board]) -> None:
        with self._lock:
            for device, reader in list(self._readers.items()):
                if present.get(device) != reader.board:
                    reader.stop.set()
                    self._leaving.append(self._readers.pop(device))
            self._leaving = [reader for reader in self._leaving if reader.thread and reader.thread.is_alive()]
            for device, board in present.items():
                if device not in self._readers:
                    reader = _Reader(board, ArmReading(board.id, device, "looking", board.kind))
                    reader.thread = Thread(
                        target=self._read_loop, args=(reader,), name=f"fenon-arm-{board.id}", daemon=True
                    )
                    self._readers[device] = reader
                    reader.thread.start()

    def _read_loop(self, reader: _Reader) -> None:
        try:
            while not reader.stop.is_set():
                if reader.board.kind == "piper":
                    self._listen(reader)
                else:
                    self._read_board(reader)
                self._end_attempt(reader)
                reader.stop.wait(WORKSTATION_LIMITS.search_period_s)
        finally:
            board = reader.board
            self._report(reader, ArmReading(board.id, board.device, "silent", board.kind))
            self._end_attempt(reader)

    def _report(self, reader: _Reader, reading: ArmReading, *extra: ArmReading) -> None:
        with self._lock:
            reader.reading, reader.extra = reading, extra

    def _listen(self, reader: _Reader) -> None:
        board = reader.board
        waiting = ArmReading(board.id, board.device, "silent", "piper")
        try:
            link = self._can.open(board)
        except BoardBusyError:
            self._report(reader, replace(waiting, status="busy"))
            return
        except BoardDownError:
            self._report(reader, replace(waiting, status="down"))
            return
        except OSError:
            self._report(reader, waiting)
            return
        bus = PiperBus()
        robot, held = _Piper(bus.robot, waiting), _Piper(bus.held, replace(waiting, id=f"{board.id}-held"))
        started = due = self._monotonic()
        try:
            while not reader.stop.is_set():
                frame = link.receive(WORKSTATION_LIMITS.read_period_s)
                now = self._monotonic()
                if frame is not None:
                    bus.take(*frame, now)
                if now < due:
                    continue
                due = now + WORKSTATION_LIMITS.read_period_s
                heard = [reading for piper in (robot, held) if (reading := piper.reading(now)) is not None]
                if heard:
                    self._report(reader, *heard)
                elif now - started > WORKSTATION_LIMITS.can_silence_s:
                    self._report(reader, waiting)
        except OSError:
            self._report(reader, waiting)
        finally:
            link.close()

    def _read_board(self, reader: _Reader) -> None:
        waiting = ArmReading(reader.board.id, reader.board.device, "silent")
        try:
            bus = MotorBus(self._boards.open(reader.board))
        except BoardBusyError as error:
            self._report(reader, replace(waiting, status="busy", used_by=error.program))
            return
        except BoardForbiddenError:
            self._report(reader, replace(waiting, status="forbidden"))
            return
        except OSError:
            self._report(reader, waiting)
            return
        try:
            while not reader.stop.is_set():
                try:
                    self._read_arm(reader, bus)
                except MotorSilentError:
                    self._report(reader, waiting)
                    self._end_attempt(reader)
                reader.stop.wait(WORKSTATION_LIMITS.search_period_s)
        except OSError:
            self._report(reader, waiting)
        finally:
            bus.close()

    def _read_arm(self, reader: _Reader, bus: MotorBus) -> None:
        ready = ArmReading(reader.board.id, reader.board.device, "ready")
        models = tuple(bus.model_number(motor) for motor in SO101_JOINTS.values())
        if set(models) != {SO101_MODEL_NUMBER}:
            self._report(reader, replace(ready, status="unsupported", motor_models=models))
            return
        ready = replace(ready, can_calibrate=reader.board.is_known_again)
        ready = replace(ready, gripper_range=bus.measured_range(SO101_JOINTS["gripper"]))
        history: deque[tuple[float, dict[str, int]]] = deque()
        while not reader.stop.is_set():
            if reader.attempt is not None:
                self._calibrate(reader, bus, ready, reader.attempt)
                ready = replace(ready, gripper_range=bus.measured_range(SO101_JOINTS["gripper"]))
                history.clear()
            joints = {name: bus.position(motor) for name, motor in SO101_JOINTS.items()}
            now = self._monotonic()
            history.append((now, joints))
            while now - history[0][0] > WORKSTATION_LIMITS.moved_window_s:
                history.popleft()
            self._report(reader, replace(ready, joints=joints, moved=_moved([seen for _, seen in history])))
            reader.stop.wait(WORKSTATION_LIMITS.read_period_s)

    def _calibrate(self, reader: _Reader, bus: MotorBus, ready: ArmReading, attempt: _Attempt) -> None:
        def is_wanted() -> bool:
            return not attempt.cancelled.is_set() and not reader.stop.is_set()

        def may_save() -> bool:
            with self._lock:
                if not is_wanted():
                    return False
                attempt.saving.set()
                attempt.made_record = calibration.made_record
                attempt.state = replace(calibration.state, step="saving")
                return True

        calibration = Calibration(bus, arm=reader.board.id, attempt=attempt.id, folder=self._calibrations)
        try:
            calibration.release(is_wanted)
            while is_wanted():
                action = _next(attempt.actions)
                if action == "set_middle":
                    calibration.set_middle()
                elif action == "save":
                    calibration.save(may_start=may_save)
                with self._lock:
                    attempt.state = calibration.state
                if calibration.state.step in ENDED:
                    return
                joints = calibration.follow()
                self._report(reader, replace(ready, joints=joints, gripper_range=None))
                reader.stop.wait(WORKSTATION_LIMITS.read_period_s)
        finally:
            self._end_attempt(reader)


def _next(actions: SimpleQueue[CalibrationAction]) -> CalibrationAction | None:
    try:
        return actions.get_nowait()
    except Empty:
        return None


class _Piper:
    def __init__(self, arm: PiperArm, waiting: ArmReading) -> None:
        self._arm = arm
        self._waiting = waiting
        self._was_heard = False
        self._history: deque[tuple[float, dict[str, float]]] = deque()

    def reading(self, now: float) -> ArmReading | None:
        joints = self._arm.joints(now)
        if joints is None:
            self._history.clear()
            return self._waiting if self._was_heard else None
        self._was_heard = True
        self._history.append((now, joints))
        while now - self._history[0][0] > WORKSTATION_LIMITS.moved_window_s:
            self._history.popleft()
        first = self._history[0][1]
        moved = any(
            abs(seen[name] - first[name]) > WORKSTATION_LIMITS.moved_degrees
            for _, seen in self._history
            for name in first
        )
        return replace(self._waiting, status="ready", joints=joints, moved=moved)


def _moved(readings: list[dict[str, int]]) -> bool:
    half = TICKS_PER_TURN // 2
    first = readings[0]
    return any(
        abs((joints[name] - first[name] + half) % TICKS_PER_TURN - half) > WORKSTATION_LIMITS.moved_ticks
        for joints in readings
        for name in first
    )
