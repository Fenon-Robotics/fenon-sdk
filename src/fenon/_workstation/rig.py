"""The arms plugged into this computer, found and read continuously.

One thread looks for boards; each board has its own thread, so a slow or unplugged one never holds up the
others. A board is an SO-101 when motors 1 to 6 all answer with the model number we know. Joints are only
ever the latest complete reading: they are ``None`` from the moment a motor stops answering, so an old pose
is never passed on as live. A silent board stays open between tries, because reopening one can restart
whatever is behind it.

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

from .calibration import ENDED, Calibration, CalibrationState, file_name, unfinished_arms
from .config import WORKSTATION_LIMITS
from .motors import SO101_JOINTS, SO101_MODEL_NUMBER, TICKS_PER_TURN, MotorBus, MotorSilentError
from .ports import Board, BoardBusyError, BoardForbiddenError, Boards

CalibrationAction = Literal["start", "set_middle", "save", "cancel"]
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
    can_calibrate: bool = False
    unfinished: bool = False


@dataclass
class _Attempt:
    id: str
    was_unfinished: bool
    actions: SimpleQueue[CalibrationAction] = field(default_factory=lambda: SimpleQueue[CalibrationAction]())
    cancelled: Event = field(default_factory=Event)
    saving: Event = field(default_factory=Event)
    state: CalibrationState | None = None
    ended: bool = False

    @property
    def explains_record(self) -> bool:
        return not self.was_unfinished and not self.ended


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
            readings = {reader.board.id: reader.reading for reader in self._readers.values()}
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
                if reader.board.is_known_again and file_name(reader.board.id) == name
            ]
            found.add(fits[0] if len(fits) == 1 else name)
        return {arm for arm in found if arm not in self._attempts or not self._attempts[arm].explains_record}

    def calibrate(self, arm: str, attempt: str, action: CalibrationAction) -> None:
        with self._lock:
            current = self._attempts.get(arm)
            if action == "start":
                fits = [reader for reader in self._readers.values() if reader.board.id == arm]
                if current is None and len(fits) == 1 and fits[0].reading.can_calibrate:
                    self._attempts[arm] = fits[0].attempt = _Attempt(
                        attempt, file_name(arm) in self._unfinished
                    )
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
            self._follow({board.device: board for board in self._boards.present()})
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
                self._end_attempt(reader)
                reader.stop.wait(WORKSTATION_LIMITS.search_period_s)
        finally:
            self._report(reader, ArmReading(reader.board.id, reader.board.device, "silent"))
            self._end_attempt(reader)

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


def _moved(readings: list[dict[str, int]]) -> bool:
    half = TICKS_PER_TURN // 2
    first = readings[0]
    return any(
        abs((joints[name] - first[name] + half) % TICKS_PER_TURN - half) > WORKSTATION_LIMITS.moved_ticks
        for joints in readings
        for name in first
    )
