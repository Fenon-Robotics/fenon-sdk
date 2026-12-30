"""The arms plugged into this computer, found and read continuously.

One thread looks for boards; each board has its own thread, so a slow or unplugged one never holds up the
others. A board is an SO-101 when motors 1 to 6 all answer with the model number we know. Joints are only
ever the latest complete reading: they are ``None`` from the moment a motor stops answering, so an old pose
is never passed on as live. A silent board stays open between tries, because reopening one can restart
whatever is behind it.

A calibration runs on the arm's own thread, so nothing else talks to its motors meanwhile. Each has the ID
its page chose, and only that ID can steer or cancel it. Cancelling takes effect at once, before anything
still queued, until saving has begun; then the save runs to its end, and ``close`` waits for it. How it ended
is kept apart from the readings, so it's there even if the arm has gone, until its page is done with it. A
save that an earlier run never finished is shown the same way.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event, Lock, Thread
from typing import Literal

from .calibration import ENDED, Calibration, CalibrationState, is_unfinished
from .config import WORKSTATION_LIMITS
from .motors import SO101_JOINTS, SO101_MODEL_NUMBER, TICKS_PER_TURN, MotorBus, MotorSilentError
from .ports import Board, BoardBusyError, BoardForbiddenError, Boards

CalibrationAction = Literal["start", "set_middle", "save", "cancel"]
EARLIER_ATTEMPT = "earlier-run"
ArmStatus = Literal["looking", "ready", "silent", "busy", "forbidden", "unsupported"]


@dataclass(frozen=True)
class ArmReading:
    id: str
    device: str
    status: ArmStatus
    used_by: str | None = None
    joints: dict[str, int] | None = None
    gripper_range: tuple[int, int] | None = None
    moved: bool = False
    motor_models: tuple[int, ...] = ()
    calibration: CalibrationState | None = None


@dataclass
class _Attempt:
    id: str
    actions: SimpleQueue[CalibrationAction] = field(default_factory=lambda: SimpleQueue[CalibrationAction]())
    cancelled: Event = field(default_factory=Event)
    saving: Event = field(default_factory=Event)


@dataclass
class _Reader:
    board: Board
    reading: ArmReading
    stop: Event = field(default_factory=Event)
    thread: Thread | None = None
    attempt: _Attempt | None = None


class Rig:
    def __init__(
        self, boards: Boards, *, calibrations: Path, monotonic: Callable[[], float] = time.monotonic
    ) -> None:
        self._boards = boards
        self._calibrations = calibrations
        self._monotonic = monotonic
        self._readers: dict[str, _Reader] = {}
        self._ended: dict[str, CalibrationState] = {}
        self._lock = Lock()
        self._stop = Event()
        self._search: Thread | None = None

    def start(self) -> None:
        self._search = Thread(target=self._search_loop, name="fenon-arm-search", daemon=True)
        self._search.start()

    def close(self) -> None:
        self._stop.set()
        if self._search is not None:
            self._search.join(WORKSTATION_LIMITS.stop_timeout_s)
        with self._lock:
            readers = list(self._readers.values())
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
            readings = {reader.board.id: reader.reading for reader in self._readers.values()}
            for arm, ended in self._ended.items():
                readings[arm] = replace(readings.get(arm) or ArmReading(arm, "", "silent"), calibration=ended)
            return sorted(readings.values(), key=lambda arm: arm.id)

    def calibrate(self, arm: str, attempt: str, action: CalibrationAction) -> None:
        with self._lock:
            ended = self._ended.get(arm)
            if ended is not None and (action == "start" or (action == "cancel" and ended.attempt == attempt)):
                del self._ended[arm]
            reader = next((reader for reader in self._readers.values() if reader.board.id == arm), None)
            if reader is None:
                return
            if action == "start":
                if reader.attempt is None and reader.reading.status == "ready":
                    reader.attempt = _Attempt(attempt)
            elif reader.attempt is not None and reader.attempt.id == attempt:
                if action == "cancel":
                    reader.attempt.cancelled.set()
                else:
                    reader.attempt.actions.put(action)

    def _search_loop(self) -> None:
        while not self._stop.is_set():
            self._follow({board.device: board for board in self._boards.present()})
            self._stop.wait(WORKSTATION_LIMITS.search_period_s)

    def _follow(self, present: dict[str, Board]) -> None:
        with self._lock:
            for device, reader in list(self._readers.items()):
                if present.get(device) != reader.board:
                    reader.stop.set()
                    del self._readers[device]
            for device, board in present.items():
                if device not in self._readers:
                    reader = _Reader(board, ArmReading(board.id, device, "looking"))
                    reader.thread = Thread(
                        target=self._read_loop, args=(reader,), name=f"fenon-arm-{board.id}", daemon=True
                    )
                    self._readers[device] = reader
                    reader.thread.start()

    def _read_loop(self, reader: _Reader) -> None:
        try:
            while not reader.stop.is_set():
                self._read_board(reader)
                reader.stop.wait(WORKSTATION_LIMITS.search_period_s)
        finally:
            self._report(reader, ArmReading(reader.board.id, reader.board.device, "silent"))

    def _report(self, reader: _Reader, reading: ArmReading) -> None:
        with self._lock:
            reader.reading = reading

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
        ready = replace(ready, gripper_range=self._gripper_range(reader, bus))
        if is_unfinished(self._calibrations, reader.board.id):
            self._end(reader, CalibrationState(EARLIER_ATTEMPT, "unfinished", {}))
        history: deque[tuple[float, dict[str, int]]] = deque()
        while not reader.stop.is_set():
            if reader.attempt is not None:
                self._calibrate(reader, bus, ready, reader.attempt)
                ready = replace(ready, gripper_range=self._gripper_range(reader, bus))
                history.clear()
            joints = {name: bus.position(motor) for name, motor in SO101_JOINTS.items()}
            now = self._monotonic()
            history.append((now, joints))
            while now - history[0][0] > WORKSTATION_LIMITS.moved_window_s:
                history.popleft()
            self._report(reader, replace(ready, joints=joints, moved=_moved([seen for _, seen in history])))
            reader.stop.wait(WORKSTATION_LIMITS.read_period_s)

    def _end(self, reader: _Reader, state: CalibrationState) -> None:
        with self._lock:
            self._ended[reader.board.id] = state

    def _gripper_range(self, reader: _Reader, bus: MotorBus) -> tuple[int, int] | None:
        if is_unfinished(self._calibrations, reader.board.id):
            return None
        return bus.measured_range(SO101_JOINTS["gripper"])

    def _calibrate(self, reader: _Reader, bus: MotorBus, ready: ArmReading, attempt: _Attempt) -> None:
        def may_start() -> bool:
            with self._lock:
                if attempt.cancelled.is_set() or reader.stop.is_set():
                    return False
                attempt.saving.set()
                return True

        try:
            calibration = Calibration(bus, arm=reader.board.id, attempt=attempt.id, folder=self._calibrations)
            while not reader.stop.is_set() and not attempt.cancelled.is_set():
                action = _next(attempt.actions)
                if action == "set_middle":
                    calibration.set_middle()
                elif action == "save":
                    calibration.save(may_start=may_start)
                if calibration.state.step in ENDED:
                    if calibration.state.step == "unfinished" or not attempt.cancelled.is_set():
                        self._end(reader, calibration.state)
                    return
                joints = calibration.follow()
                now = replace(ready, joints=joints, gripper_range=None, calibration=calibration.state)
                self._report(reader, now)
                reader.stop.wait(WORKSTATION_LIMITS.read_period_s)
        finally:
            with self._lock:
                reader.attempt = None


def _next(actions: SimpleQueue[CalibrationAction]) -> CalibrationAction | None:
    try:
        return actions.get_nowait()
    except Empty:
        return None


def _moved(readings: list[dict[str, int]]) -> bool:
    half = TICKS_PER_TURN // 2
    first = readings[0]
    return any(
        abs((joints[name] - first[name] + half) % TICKS_PER_TURN - half) > WORKSTATION_LIMITS.moved_ticks
        for joints in readings
        for name in first
    )
