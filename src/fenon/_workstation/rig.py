"""The arms plugged into this computer, found and read continuously.

One thread looks for boards; each board has its own thread, so a slow or unplugged one never holds up the
others. A board is an SO-101 when motors 1 to 6 all answer with the model number we know. Joints are only
ever the latest complete reading: they are ``None`` from the moment a motor stops answering, so an old pose
is never passed on as live. A silent board stays open between tries, because reopening one can restart
whatever is behind it.

A Piper is only listened to (``piper.py``). Two of them can share one adapter: the robot arm keeps the
board's ID, and the one a person holds is the same ID with ``-held``. A Piper's reading counts as live only
while it's fresh when someone asks, not just when it was made.

A calibration runs on the arm's own thread, so nothing else talks to its motors meanwhile. ``_attempts``
holds the one attempt an arm can have, from its start until its page is done with how it ended, whatever
happens to the board in between: it can leave, come back as another reader, or go silent. Only the attempt's
own ID can steer it. Cancelling takes effect at once, before the next motor is switched off and before
anything still queued, until saving has begun; then the save runs to its end, and ``close`` waits for it.

A robot arm copies the arm a person holds on its own thread too (``follow.py``), from the other arm's latest
reading. An arm whose motors something else switched on is refused, even while it's lining up, so ending
never drops what someone else held up. Until its motors are on, a page that goes quiet or a camera without a
picture ends the start for good: they never come on by themselves once that is over.
``_pairs`` holds each such pair from the page's ``start``. It has to hear ``stay`` often or the
robot arm stops and holds, and it belongs to one opening of the board: after an unplug only a new ``start``
moves the arm.

``_partly_on`` has the joints of a start from just before each is switched on, and ``_switched_on`` the ones
it left on, until each has been seen off: one that comes back on after that isn't ours. ``_releases`` names
the arms a person wants off, whoever switched them on, by the number of the last time they asked: only
switching off that began after it can settle it. All go by the arm's ID, so they outlive an unplug, and
move with it when a second board with the same serial number changes that ID. A silent motor doesn't stop the
others from being switched off, each one confirmed off is forgotten at once, and a person's Stop never waits
for a look at the power. When the program ends it switches off every joint in ``_switched_on``, opening its
board once more if need be; ``maybe_on`` names the ones that couldn't be. ``_last_seen_on`` names every arm
whose motors were on when it last answered, whoever switched them on, from the moment one motor says so, so
stopping reaches it after a silence too. The end of the program leaves what it didn't switch on as it is
(``stays_on``, ``_not_ours``), and ``maybe_on`` names it as well. Once a start is over, neither of its two
arms is written to for it. ``_paces`` keeps each motor's own speed settings until they're confirmed back,
which waits until the motors are off.

An arm whose save never finished, in this run or an earlier one, is ``unfinished`` until it's calibrated
again. That comes from the records on disk, so it shows with the arm unplugged too. A record whose board
can't be told for certain is shown on its own. The record a save has just made isn't a warning yet.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event, Lock, Thread
from typing import Literal

from .calibration import ENDED, Calibration, CalibrationState, arm_named, unfinished_arms
from .can import BoardDownError, CanBoards, NoCanBoards
from .config import WORKSTATION_LIMITS
from .follow import (
    AlreadyOnError,
    Follower,
    FollowState,
    LeaderSample,
    NotCalibratedError,
    Pace,
    calibrated_ranges,
    put_pace,
    read_pace,
    switch_off,
)
from .motors import SO101_JOINTS, SO101_MODEL_NUMBER, TICKS_PER_TURN, MotorBus, MotorSilentError
from .piper import PiperBus, PiperPose
from .ports import ArmKind, Board, BoardBusyError, BoardForbiddenError, Boards, PresentBoards
from .writes import TORQUE

CalibrationAction = Literal["start", "set_middle", "save", "cancel"]
FollowAction = Literal["start", "stay", "hold", "leave"]
ArmStatus = Literal["looking", "ready", "silent", "busy", "forbidden", "unsupported", "down"]


FollowProblem = Literal["not_calibrated", "arm_lost", "leader_stiff"]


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
    good_until: float | None = None
    motors_on: bool = False
    stays_on: bool = False


@dataclass(frozen=True)
class PairReading:
    leader: str
    follower: str
    session: str
    state: FollowState | None
    problem: FollowProblem | None = None
    ranges: dict[str, tuple[int, int]] = field(default_factory=dict[str, tuple[int, int]])


@dataclass(frozen=True)
class PairSample:
    at: float
    joints: dict[str, int]
    goals: dict[str, int]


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
class _Pair:
    session: str
    leader: str
    follower: str
    heard_at: float
    may_switch_on: Callable[[], bool]
    held: Event = field(default_factory=Event)
    left: Event = field(default_factory=Event)
    ended: Event = field(default_factory=Event)
    called_off: Event = field(default_factory=Event)
    reader: _Reader | None = None
    leader_reader: _Reader | None = None
    lost_leader: Event = field(default_factory=Event)
    leader_is_free: Event = field(default_factory=Event)
    leader_gripper: tuple[int, int] = (0, 1)
    ranges: dict[str, tuple[int, int]] = field(default_factory=dict[str, tuple[int, int]])
    lead: LeaderSample | None = None
    sample: PairSample | None = None
    state: FollowState | None = None
    problem: FollowProblem | None = None

    @property
    def is_over(self) -> bool:
        return self.problem is not None or (self.state is not None and self.state.step == "holding")


@dataclass
class _Reader:
    source: PresentBoards
    board: Board
    reading: ArmReading
    extra: tuple[ArmReading, ...] = ()
    pipers: tuple[_Piper, _Piper] | None = None

    def readings(self, now: float) -> list[ArmReading]:
        return [
            reading if reading.good_until is None or now <= reading.good_until else _quiet(reading, "silent")
            for reading in (self.reading, *self.extra)
        ]

    stop: Event = field(default_factory=Event)
    thread: Thread | None = None
    attempt: _Attempt | None = None
    before: tuple[_Reader, ...] = ()
    present: tuple[Board, ...] = ()
    closed: Event = field(default_factory=Event)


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
        self._pairs: list[_Pair] = []
        self._switched_on: dict[str, set[int]] = {}
        self._not_ours: set[str] = set()
        self._releases: dict[str, int] = {}
        self._asked = 0
        self._paces: dict[str, Pace] = {}
        self._partly_on: dict[str, set[int]] = {}
        self._seen: dict[str, Board] = {}
        self._known: set[str] = set()
        self._last_seen_on: set[str] = set()
        self._renamed: dict[str, str] = {}
        self._unfinished: set[str] = set()
        self._lock = Lock()
        self._scan = Lock()
        self._stop = Event()
        self._searches: list[Thread] = []

    def start(self) -> None:
        self._look_for_unfinished()
        Thread(target=self._records_loop, name="fenon-arm-records", daemon=True).start()
        for source in (self._boards, self._can):
            search = Thread(target=self._search_loop, args=(source,), name="fenon-arm-search", daemon=True)
            self._searches.append(search)
            search.start()

    def close(self) -> None:
        self._stop.set()
        with self._lock:
            readers = [*self._readers.values(), *self._leaving]
            self._readers.clear()
            for reader in readers:
                reader.stop.set()
        for search in self._searches:
            search.join(WORKSTATION_LIMITS.stop_timeout_s)
        for reader in readers:
            if reader.thread is not None:
                reader.thread.join(WORKSTATION_LIMITS.stop_timeout_s)
                if reader.attempt is not None and reader.attempt.saving.is_set():
                    reader.thread.join(WORKSTATION_LIMITS.longest_save_s)
        self._reopen_what_is_on()

    def _reopen_what_is_on(self) -> None:
        until = self._monotonic() + WORKSTATION_LIMITS.reopen_at_end_s
        while self._unsettled() and self._monotonic() < until:
            present = self._boards.present()
            for board in present:
                self._recognise(board, present)
                if board.id in self._unsettled():
                    with suppress(OSError):
                        bus = MotorBus(self._boards.open(board))
                        try:
                            self._release_at_end(board.id, bus)
                        finally:
                            bus.close()
            if self._unsettled():
                time.sleep(WORKSTATION_LIMITS.release_period_s)

    def _unsettled(self) -> set[str]:
        with self._lock:
            return self._tracked() | (set(self._paces) - self._last_seen_on)

    def arms(self) -> list[ArmReading]:
        now = self._monotonic()
        with self._lock:
            readings = {
                reading.id: reading for reader in self._readers.values() for reading in reader.readings(now)
            }
            tracked = self._tracked()
            for arm in tracked | self._last_seen_on:
                reading = readings.get(arm) or ArmReading(arm, "", "silent")
                stays_on = arm not in self._releases and (arm not in tracked or arm in self._not_ours)
                readings[arm] = replace(reading, motors_on=True, stays_on=stays_on)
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
                if reader.board.id == arm_named(name) and reader.board.can_be_calibrated
            ]
            found.add(fits[0] if len(fits) == 1 else arm_named(name))
        return {arm for arm in found if arm not in self._attempts or not self._attempts[arm].explains_record}

    def calibrate(self, arm: str, attempt: str, action: CalibrationAction) -> None:
        with self._lock:
            current = self._attempts.get(arm)
            if action == "start":
                fits = [reader for reader in self._readers.values() if reader.board.id == arm]
                is_free = not any(arm in (pair.leader, pair.follower) for pair in self._pairs)
                if current is None and is_free and len(fits) == 1 and fits[0].reading.can_calibrate:
                    self._attempts[arm] = fits[0].attempt = _Attempt(attempt)
            elif current is not None and current.id == attempt:
                if action != "cancel":
                    current.actions.put(action)
                elif current.ended:
                    del self._attempts[arm]
                else:
                    current.cancelled.set()

    def follow(
        self,
        leader: str,
        follower: str,
        session: str,
        action: FollowAction,
        may_switch_on: Callable[[], bool] = lambda: True,
    ) -> None:
        with self._lock:
            pair = next((pair for pair in self._pairs if pair.follower == follower), None)
            if action == "start":
                if pair is not None and pair.session != session and pair.is_over:
                    pair.ended.set()
                    self._pairs.remove(pair)
                    pair = None
                busy = {arm for other in self._pairs for arm in (other.leader, other.follower)}
                is_free = not (busy | set(self._attempts) | set(self._releases) | set(self._partly_on)) & {
                    leader,
                    follower,
                }
                here = {
                    reader.board.id
                    for reader in self._readers.values()
                    if reader.reading.status == "ready" and reader.board.kind == "so101"
                }
                was_on = follower in self._not_ours | (self._last_seen_on - set(self._switched_on))
                can_start = is_free and not was_on and {leader, follower} <= here
                if pair is None and leader != follower and can_start:
                    pair = _Pair(session, leader, follower, self._monotonic(), may_switch_on)
                    if self._unfinished_ids() & {leader, follower}:
                        pair.problem = "not_calibrated"
                    self._pairs.append(pair)
            elif pair is not None and pair.session == session:
                if action == "stay":
                    pair.heard_at = self._monotonic()
                elif action == "hold":
                    pair.held.set()
                else:
                    pair.left.set()

    def let_go(self, arm: str) -> None:
        with self._lock:
            if arm not in self._seen:
                arm = self._renamed.get(arm, arm)
            if arm in self._known | set(self._switched_on):
                self._asked += 1
                self._releases[arm] = self._asked
            for pair in [pair for pair in self._pairs if arm in (pair.leader, pair.follower)]:
                pair.ended.set()
                self._pairs.remove(pair)

    def stop_all(self) -> None:
        with self._lock:
            here = {reader.board.id for reader in self._readers.values()}
            followers = {pair.follower for pair in self._pairs}
            arms = self._tracked() | self._last_seen_on | followers | (here & self._known)
        for arm in arms:
            self.let_go(arm)

    def maybe_on(self) -> list[str]:
        with self._lock:
            return sorted(self._tracked() | self._last_seen_on)

    def _tracked(self) -> set[str]:
        return set(self._releases) | set(self._switched_on) | set(self._partly_on)

    def _has_power_to_drop(self, arm: str) -> bool:
        with self._lock:
            is_partly_on = arm in self._partly_on
        return is_partly_on or self._is_wanted_off(arm)

    def _is_wanted_off(self, arm: str) -> bool:
        with self._lock:
            return arm in self._releases or (self._stop.is_set() and arm in self._switched_on)

    def _release(self, arm: str, bus: MotorBus) -> None:
        def forget(motor: int) -> None:
            with self._lock:
                _take_away(self._partly_on, arm, {motor})
                _take_away(self._switched_on, arm, {motor})

        with self._lock:
            asked = self._releases.get(arm)
            some = set(self._partly_on.get(arm, ()))
            if self._stop.is_set():
                some |= self._switched_on.get(arm, set())
        if asked is not None:
            if _is_so101(bus) and not switch_off(bus, on_off=forget):
                self._note_off(arm, bus, released=asked)
        elif some and _is_so101(bus) and not switch_off(bus, some, on_off=forget):
            with suppress(MotorSilentError):
                self._look_at_power(arm, bus)

    def _note_off(self, arm: str, bus: MotorBus, *, released: int | None = None) -> None:
        with self._lock:
            if self._releases.get(arm) != released:
                return
            self._releases.pop(arm, None)
            self._switched_on.pop(arm, None)
            self._last_seen_on.discard(arm)
            self._not_ours.discard(arm)
            self._partly_on.pop(arm, None)
        self._give_pace_back(arm, bus)

    def _give_pace_back(self, arm: str, bus: MotorBus) -> None:
        with self._lock:
            pace = self._paces.get(arm)
            if pace is None or arm in self._last_seen_on | set(self._switched_on) | set(self._partly_on):
                return
        with suppress(MotorSilentError):
            if _is_so101(bus) and not _has_power(bus) and put_pace(bus, pace):
                with self._lock:
                    self._paces.pop(arm, None)

    def _take_over(self, reader: _Reader) -> None:
        for before in reader.before:
            before.closed.wait()
        if reader.board.kind == "so101":
            self._recognise(reader.board, reader.present)

    def _recognise(self, board: Board, present: Sequence[Board]) -> None:
        with self._lock:
            old = self._name_before(board, present)
            if old is not None:
                self._rename(old, board.id)
                del self._seen[old]
                for name, now in self._renamed.items():
                    if now == old:
                        self._renamed[name] = board.id
                self._renamed[old] = board.id
            self._renamed.pop(board.id, None)
            self._seen[board.id] = board

    def _name_before(self, board: Board, present: Sequence[Board]) -> str | None:
        if board.serial is None or board.id in self._seen:
            return None
        twins = {arm: seen for arm, seen in self._seen.items() if seen.serial == board.serial}
        for arm, seen in twins.items():
            if seen.device == board.device:
                return arm
        here = {(other.id, other.device) for other in present}
        gone = [arm for arm, seen in twins.items() if (seen.id, seen.device) not in here]
        new = [other for other in present if other.serial == board.serial and other.id not in self._seen]
        return gone[0] if len(gone) == len(new) == 1 else None

    def _rename(self, old: str, new: str) -> None:
        for arms in (self._not_ours, self._known, self._last_seen_on):
            if old in arms:
                arms.discard(old)
                arms.add(new)
        if old in self._releases:
            self._releases[new] = self._releases.pop(old)
        if old in self._paces:
            self._paces[new] = self._paces.pop(old)
        for joints in (self._partly_on, self._switched_on):
            if old in joints:
                joints[new] = joints.pop(old)

    def _lose(self, arm: str) -> None:
        with self._lock:
            for pair in self._pairs:
                if pair.leader == arm:
                    pair.lost_leader.set()
                elif pair.follower == arm and not pair.is_over:
                    pair.problem, pair.sample = "arm_lost", None

    def _note_pace(self, arm: str, bus: MotorBus) -> None:
        with self._lock:
            is_known = arm in self._paces
        if not is_known:
            pace = read_pace(bus)
            with self._lock:
                self._paces[arm] = pace

    def _note_enable(self, arm: str, motor: int) -> None:
        with self._lock:
            self._partly_on.setdefault(arm, set()).add(motor)

    def _see_power(self, arm: str, bus: MotorBus) -> bool:
        powered: set[int] = set()
        silent: MotorSilentError | None = None
        for motor in SO101_JOINTS.values():
            if self._is_wanted_off(arm):
                return True
            try:
                has_power = bus.number(motor, TORQUE, 1) != 0
            except MotorSilentError as error:
                silent = error
                continue
            with self._lock:
                if has_power:
                    powered.add(motor)
                    self._last_seen_on.add(arm)
                else:
                    _take_away(self._switched_on, arm, {motor})
        if silent is not None and not powered:
            raise silent
        with self._lock:
            ours = self._switched_on.get(arm, set()) | self._partly_on.get(arm, set())
            if powered - ours:
                self._not_ours.add(arm)
            elif silent is None:
                self._not_ours.discard(arm)
            if not powered:
                self._last_seen_on.discard(arm)
        return bool(powered)

    def _look_at_power(self, arm: str, bus: MotorBus) -> bool:
        if self._see_power(arm, bus):
            return True
        if not self._is_wanted_off(arm):
            self._note_off(arm, bus)
        return False

    def pairs(self) -> list[PairReading]:
        with self._lock:
            return [
                PairReading(pair.leader, pair.follower, pair.session, pair.state, pair.problem, pair.ranges)
                for pair in self._pairs
            ]

    def sample(self, follower: str) -> PairSample | None:
        with self._lock:
            return next((pair.sample for pair in self._pairs if pair.follower == follower), None)

    def _end_attempt(self, reader: _Reader) -> None:
        if reader.attempt is None:
            return
        self._look_for_unfinished()
        with self._lock:
            attempt, reader.attempt = reader.attempt, None
            attempt.ended = True
            is_over = attempt.state is not None and attempt.state.step in ENDED
            if attempt.cancelled.is_set() or not is_over:
                del self._attempts[reader.board.id]

    def _look_for_unfinished(self) -> None:
        with self._scan, suppress(OSError):
            found = unfinished_arms(self._calibrations)
            with self._lock:
                self._unfinished = found

    def _search_loop(self, source: PresentBoards) -> None:
        while not self._stop.is_set():
            self._follow(source, {board.device: board for board in source.present()})
            self._stop.wait(WORKSTATION_LIMITS.search_period_s)

    def _records_loop(self) -> None:
        while not self._stop.wait(WORKSTATION_LIMITS.search_period_s):
            self._look_for_unfinished()

    def _follow(self, source: PresentBoards, present: dict[str, Board]) -> None:
        with self._lock:
            if self._stop.is_set():
                return
            for device, reader in list(self._readers.items()):
                if reader.source is source and present.get(device) != reader.board:
                    reader.stop.set()
                    del self._readers[device]
                    self._leaving.append(reader)
                    for pair in self._pairs:
                        if pair.follower == reader.board.id:
                            pair.problem, pair.sample = "arm_lost", None
                        elif pair.leader == reader.board.id:
                            pair.lost_leader.set()
            self._leaving = [reader for reader in self._leaving if reader.thread and reader.thread.is_alive()]
            for device, board in present.items():
                if device not in self._readers:
                    reader = _Reader(source, board, ArmReading(board.id, device, "looking", board.kind))
                    reader.present = tuple(present.values())
                    reader.before = tuple(
                        gone
                        for gone in self._leaving
                        if gone.board.device == device
                        or gone.board.id == board.id
                        or (board.serial is not None and gone.board.serial == board.serial)
                    )
                    reader.thread = Thread(
                        target=self._read_loop, args=(reader,), name=f"fenon-arm-{board.id}", daemon=True
                    )
                    self._readers[device] = reader
                    reader.thread.start()

    def _read_loop(self, reader: _Reader) -> None:
        self._take_over(reader)
        try:
            while not reader.stop.is_set():
                if reader.board.kind == "piper":
                    self._listen(reader)
                else:
                    self._read_board(reader)
                self._end_attempt(reader)
                reader.stop.wait(WORKSTATION_LIMITS.search_period_s)
        finally:
            reader.closed.set()
            self._report_quiet(reader, "silent")
            self._end_attempt(reader)

    def _report(self, reader: _Reader, reading: ArmReading, *extra: ArmReading) -> None:
        with self._lock:
            reader.reading, reader.extra = reading, extra
            if reading.status == "ready" and reading.motors_on:
                self._last_seen_on.add(reading.id)
            elif reading.status == "ready":
                self._last_seen_on.discard(reading.id)

    def _report_quiet(self, reader: _Reader, status: ArmStatus) -> None:
        with self._lock:
            reader.reading = _quiet(reader.reading, status)
            reader.extra = tuple(_quiet(reading, status) for reading in reader.extra)

    def _listen(self, reader: _Reader) -> None:
        try:
            link = self._can.open(reader.board)
        except BoardBusyError:
            self._report_quiet(reader, "busy")
            return
        except BoardDownError:
            self._report_quiet(reader, "down")
            return
        except OSError:
            self._report_quiet(reader, "silent")
            return
        if reader.pipers is None:
            waiting = ArmReading(reader.board.id, reader.board.device, "silent", "piper")
            reader.pipers = _Piper(waiting), _Piper(replace(waiting, id=f"{waiting.id}-held"))
        robot, held = reader.pipers
        bus = PiperBus()
        started = self._monotonic()
        try:
            while not reader.stop.is_set():
                messages = link.receive(WORKSTATION_LIMITS.read_period_s)
                now = self._monotonic()
                for message in messages:
                    bus.take(*message)
                known = [robot.reading(bus.robot(now), now), held.reading(bus.held(now), now)]
                heard = [reading for reading in known if reading is not None]
                if heard:
                    self._report(reader, *heard)
                elif now - started > WORKSTATION_LIMITS.can_silence_s:
                    self._report_quiet(reader, "silent")
                if messages:
                    reader.stop.wait(WORKSTATION_LIMITS.read_period_s)
        except OSError:
            self._report_quiet(reader, "silent")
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
                self._release(reader.board.id, bus)
                try:
                    self._read_arm(reader, bus)
                except MotorSilentError:
                    self._lose(reader.board.id)
                    self._report(reader, waiting)
                    self._end_attempt(reader)
                self._wait_quietly(reader, bus)
        except OSError:
            self._lose(reader.board.id)
            self._report(reader, waiting)
        finally:
            if self._stop.is_set():
                self._release_at_end(reader.board.id, bus)
            bus.close()

    def _wait_quietly(self, reader: _Reader, bus: MotorBus) -> None:
        until = self._monotonic() + WORKSTATION_LIMITS.search_period_s
        while not reader.stop.is_set() and self._monotonic() < until:
            self._release(reader.board.id, bus)
            reader.stop.wait(min(WORKSTATION_LIMITS.release_period_s, WORKSTATION_LIMITS.search_period_s))

    def _release_at_end(self, arm: str, bus: MotorBus) -> None:
        until = self._monotonic() + WORKSTATION_LIMITS.release_at_end_s
        with suppress(OSError):
            while self._has_power_to_drop(arm) and self._monotonic() < until:
                self._release(arm, bus)
            self._give_pace_back(arm, bus)

    def _read_arm(self, reader: _Reader, bus: MotorBus) -> None:
        ready = ArmReading(reader.board.id, reader.board.device, "ready")
        models = tuple(bus.model_number(motor) for motor in SO101_JOINTS.values())
        if set(models) != {SO101_MODEL_NUMBER}:
            self._report(reader, replace(ready, status="unsupported", motor_models=models))
            return
        with self._lock:
            self._known.add(reader.board.id)
        ready = replace(ready, can_calibrate=reader.board.can_be_calibrated)
        ready = replace(
            ready,
            gripper_range=bus.measured_range(SO101_JOINTS["gripper"]),
            motors_on=self._look_at_power(reader.board.id, bus),
        )
        history: deque[tuple[float, dict[str, int]]] = deque()
        looked_at = self._monotonic()
        while not reader.stop.is_set():
            if reader.attempt is not None:
                self._calibrate(reader, bus, ready, reader.attempt)
                ready = replace(
                    ready,
                    gripper_range=bus.measured_range(SO101_JOINTS["gripper"]),
                    motors_on=self._look_at_power(reader.board.id, bus),
                )
                history.clear()
            was_wanted_off = self._is_wanted_off(reader.board.id)
            if self._has_power_to_drop(reader.board.id):
                self._release(reader.board.id, bus)
                ready = replace(ready, motors_on=self._see_power(reader.board.id, bus))
            pair = self._pair_with(reader.board.id)
            if pair is None:
                self._give_pace_back(reader.board.id, bus)
            is_looking_due = self._monotonic() - looked_at >= WORKSTATION_LIMITS.search_period_s
            if is_looking_due and (pair is None or pair.is_over):
                try:
                    has_power = self._look_at_power(reader.board.id, bus)
                except MotorSilentError:
                    has_power = self._look_at_power(reader.board.id, bus)
                ready = replace(ready, motors_on=has_power)
                looked_at = self._monotonic()
            if pair is not None and pair.follower == reader.board.id and not pair.is_over:
                self._copy(reader, bus, ready, pair)
                ready = replace(ready, motors_on=self._see_power(reader.board.id, bus))
                history.clear()
                continue
            began = self._monotonic()
            is_leading = pair is not None and pair.leader == reader.board.id and not pair.is_over
            source = bus.strictly() if is_leading else bus
            joints: dict[str, int] = {}
            for name, motor in SO101_JOINTS.items():
                if not was_wanted_off and self._is_wanted_off(reader.board.id):
                    break
                joints[name] = source.position(motor)
            if len(joints) < len(SO101_JOINTS):
                continue
            if pair is not None and is_leading and self._is_heard(pair):
                self._lead(reader, bus, pair, began, joints)
                if ready.motors_on and pair.leader_is_free.is_set():
                    ready = replace(ready, motors_on=self._look_at_power(reader.board.id, bus))
            now = self._monotonic()
            history.append((now, joints))
            while now - history[0][0] > WORKSTATION_LIMITS.moved_window_s:
                history.popleft()
            self._report(reader, replace(ready, joints=joints, moved=_moved([seen for _, seen in history])))
            if pair is None:
                reader.stop.wait(WORKSTATION_LIMITS.read_period_s)
            else:
                self._wait_for_next(reader, began)

    def _wait_for_next(self, reader: _Reader, began: float) -> None:
        reader.stop.wait(max(0.0, began + WORKSTATION_LIMITS.control_period_s - self._monotonic()))

    def _pair_with(self, arm: str) -> _Pair | None:
        with self._lock:
            return next((pair for pair in self._pairs if arm in (pair.leader, pair.follower)), None)

    def _lead(self, reader: _Reader, bus: MotorBus, pair: _Pair, at: float, joints: dict[str, int]) -> None:
        def may_write() -> bool:
            return self._is_heard(pair) and not pair.lost_leader.is_set() and not pair.is_over

        if pair.leader_reader is None:
            pair.leader_reader = reader
        if pair.leader_reader is not reader:
            pair.lost_leader.set()
        if not may_write():
            return
        if not pair.leader_is_free.is_set():
            try:
                pair.leader_gripper = calibrated_ranges(bus)["gripper"]
            except NotCalibratedError:
                pair.problem = "not_calibrated"
                return
            if switch_off(bus, may_write=may_write):
                if may_write():
                    pair.problem = "leader_stiff"
                return
            pair.leader_is_free.set()
        with self._lock:
            pair.lead = LeaderSample(at, joints, pair.leader_gripper)

    def _is_heard(self, pair: _Pair) -> bool:
        with self._lock:
            since = self._monotonic() - pair.heard_at
        has_ended = any(event.is_set() for event in (pair.left, pair.held, pair.called_off, pair.ended))
        return since <= WORKSTATION_LIMITS.page_word_s and not has_ended

    def _copy(self, reader: _Reader, bus: MotorBus, ready: ArmReading, pair: _Pair) -> None:
        arm = reader.board.id

        def is_wanted() -> bool:
            return not pair.ended.is_set() and not reader.stop.is_set() and not self._is_wanted_off(arm)

        def is_called_off() -> bool:
            if not self._is_heard(pair) or not pair.may_switch_on():
                pair.called_off.set()
            return pair.called_off.is_set()

        def may_move() -> bool:
            has_joined = pair.state is not None and pair.state.step != "lining_up"
            return is_wanted() and (self._is_heard(pair) if has_joined else not is_called_off())

        def leader() -> LeaderSample | None:
            with self._lock:
                return None if pair.lost_leader.is_set() else pair.lead

        with self._lock:
            is_left_on = arm in self._partly_on
        if pair.reader is not None or is_left_on:
            pair.problem = "arm_lost"
            return
        self._see_power(arm, bus)
        with self._lock:
            is_strange, ours = arm in self._not_ours, set(self._switched_on.get(arm, ()))
        if is_strange:
            self._drop(pair)
            return
        if not is_wanted():
            return
        pair.reader = reader
        follower: Follower | None = None
        try:
            follower = Follower(
                bus,
                monotonic=self._monotonic,
                before_pace=lambda: self._note_pace(arm, bus),
                before_enable=lambda motor: self._note_enable(arm, motor),
                ours=ours,
            )
            pair.ranges = follower.ranges
            while is_wanted():
                began = self._monotonic()
                follower.step(leader, may_move)
                joints = dict(follower.joints)
                state = follower.state
                if state.reason == "page_gone" and pair.held.is_set():
                    state = replace(state, reason="asked")
                is_moving = state.step in ("joining", "following")
                with self._lock:
                    self._keep(arm, follower.ours)
                    if is_moving or not follower.left_on:
                        self._partly_on.pop(arm, None)
                    pair.state = state
                    pair.sample = PairSample(began, joints, dict(follower.goals)) if is_moving else None
                has_power = bool(follower.ours or follower.left_on)
                self._report(reader, replace(ready, joints=joints, motors_on=has_power))
                if state.step == "holding" or follower.left_on:
                    return
                if state.step == "lining_up" and is_called_off():
                    self._drop(pair)
                    return
                self._wait_for_next(reader, began)
        except NotCalibratedError:
            pair.problem = "not_calibrated"
        except AlreadyOnError:
            with self._lock:
                self._last_seen_on.add(arm)
                self._not_ours.add(arm)
            self._drop(pair)
        finally:
            with self._lock:
                pair.sample = None
                if follower is not None:
                    self._keep(arm, follower.ours)
                if follower is not None and not follower.left_on:
                    self._partly_on.pop(arm, None)
                elif follower is not None:
                    self._partly_on[arm] = set(follower.left_on)
                if not pair.is_over:
                    pair.problem = "arm_lost"

    def _keep(self, arm: str, ours: set[int]) -> None:
        if ours:
            self._switched_on[arm] = set(ours)
        else:
            self._switched_on.pop(arm, None)

    def _drop(self, pair: _Pair) -> None:
        pair.ended.set()
        with self._lock:
            if pair in self._pairs:
                self._pairs.remove(pair)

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
                if self._is_wanted_off(reader.board.id):
                    self._release(reader.board.id, bus)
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


def _take_away(joints: dict[str, set[int]], arm: str, motors: set[int]) -> None:
    left = joints.get(arm, set()) - motors
    if left:
        joints[arm] = left
    else:
        joints.pop(arm, None)


def _has_power(bus: MotorBus) -> bool:
    return any(bus.number(motor, TORQUE, 1) for motor in SO101_JOINTS.values())


def _is_so101(bus: MotorBus) -> bool:
    models: set[int] = set()
    for motor in SO101_JOINTS.values():
        with suppress(MotorSilentError):
            models.add(bus.model_number(motor))
    return models == {SO101_MODEL_NUMBER}


def _next(actions: SimpleQueue[CalibrationAction]) -> CalibrationAction | None:
    try:
        return actions.get_nowait()
    except Empty:
        return None


def _quiet(reading: ArmReading, status: ArmStatus) -> ArmReading:
    return replace(reading, status=status, joints=None, moved=False, good_until=None)


class _Piper:
    def __init__(self, waiting: ArmReading) -> None:
        self._waiting = waiting
        self._was_heard = False
        self._history: deque[tuple[float, dict[str, float]]] = deque()

    def reading(self, pose: PiperPose | None, now: float) -> ArmReading | None:
        if pose is None:
            self._history.clear()
            return self._waiting if self._was_heard else None
        self._was_heard = True
        self._history.append((now, pose.joints))
        while now - self._history[0][0] > WORKSTATION_LIMITS.moved_window_s:
            self._history.popleft()
        first = self._history[0][1]
        moved = any(
            abs(seen[name] - first[name]) > WORKSTATION_LIMITS.moved_degrees
            for _, seen in self._history
            for name in first.keys() & seen.keys()
        )
        return replace(
            self._waiting, status="ready", joints=pose.joints, moved=moved, good_until=pose.good_until
        )


def _moved(readings: list[dict[str, int]]) -> bool:
    half = TICKS_PER_TURN // 2
    first = readings[0]
    return any(
        abs((joints[name] - first[name] + half) % TICKS_PER_TURN - half) > WORKSTATION_LIMITS.moved_ticks
        for joints in readings
        for name in first
    )
