"""Calibrates one SO-101 arm in LeRobot's steps, and is the only code here that writes to a motor.

The person holds the arm in its middle pose, then moves each joint from end to end. Everything is worked out
from readings, so nothing the motors store changes before ``save``; until then they are only switched off,
which lets the arm drop. A motor reports ``encoder - homing offset``. Travel is followed from the middle pose,
reading by reading, so a joint may pass the encoder's zero.

``save`` first writes the old values to a file and to a pending record, which stays until the arm holds one
whole calibration again: a save cut short by a cable, a crash or a second Ctrl-C is found the next time the
arm is seen. Every write is read back, because its reply can be lost, and a motor that reports a fault isn't
trusted. Before a motor gets its new offset it gets a trial one of each sign, and its position has to move by
exactly that, so a make that uses the register another way is caught. If anything differs, every motor gets
its old values back.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import quote, unquote

from .config import WORKSTATION_LIMITS
from .motors import SO101_JOINTS, TICKS_PER_TURN, MotorBus, MotorSilentError, packet, reply_data

FULL_TURN_JOINT = "wrist_roll"
_MIDDLE = TICKS_PER_TURN // 2 - 1
_LAST = TICKS_PER_TURN - 1

_WRITE = 0x03
_MIN_POSITION = 9
_MAX_POSITION = 11
_HOMING_OFFSET = 31
_TORQUE = 40
_LOCK = 55
_OFFSET_SIGN = 1 << 11
_FURTHEST_OFFSET = _OFFSET_SIGN - 1

Step = Literal["middle", "range", "saving", "saved", "unwritten", "restored", "unfinished"]
ENDED: tuple[Step, ...] = ("saved", "unwritten", "restored", "unfinished")


@dataclass(frozen=True)
class JointCalibration:
    id: int
    drive_mode: int
    homing_offset: int
    range_min: int
    range_max: int


@dataclass(frozen=True)
class CalibrationState:
    attempt: str
    step: Step
    ranges: dict[str, tuple[int, int]]
    short: tuple[str, ...] = ()
    past_turn: tuple[str, ...] = ()


class CalibrationBus:
    def __init__(self, bus: MotorBus) -> None:
        self._bus = bus.strictly()

    def _set(
        self, motor: int, address: int, size: int, value: int, may_write: Callable[[], bool] = lambda: True
    ) -> None:
        for _ in range(WORKSTATION_LIMITS.read_attempts):
            if not may_write():
                return
            reply = self._bus.exchange(packet(motor, _WRITE, address, value.to_bytes(size, "little")), 6)
            if reply_data(reply, motor, 0) is not None and reply_data(reply, motor, 0, sound=True) is None:
                raise MotorSilentError(f"Motor {motor} reported a fault.")
            if self._bus.number(motor, address, size) == value:
                return
        raise MotorSilentError(f"Motor {motor} didn't keep {value} at {address}.")

    def release(self, motor: int, may_write: Callable[[], bool] = lambda: True) -> None:
        self._set(motor, _TORQUE, 1, 0, may_write)

    def read(self, motor: int) -> JointCalibration:
        offset = self._bus.number(motor, _HOMING_OFFSET)
        return JointCalibration(
            id=motor,
            drive_mode=0,
            homing_offset=-(offset & ~_OFFSET_SIGN) if offset & _OFFSET_SIGN else offset,
            range_min=self._bus.number(motor, _MIN_POSITION),
            range_max=self._bus.number(motor, _MAX_POSITION),
        )

    def store(self, joint: JointCalibration, *, moves_from: int | None = None) -> None:
        self.release(joint.id)
        try:
            self._set(joint.id, _LOCK, 1, 0)
            if moves_from is not None:
                trial = WORKSTATION_LIMITS.trial_offset_ticks
                self._move_offset(joint.id, moves_from, trial)
                self._move_offset(joint.id, trial, -trial)
                self._move_offset(joint.id, -trial, joint.homing_offset)
            else:
                self._set_offset(joint.id, joint.homing_offset)
            self._set(joint.id, _MIN_POSITION, 2, joint.range_min)
            self._set(joint.id, _MAX_POSITION, 2, joint.range_max)
        finally:
            self._set(joint.id, _LOCK, 1, 1)

    def _set_offset(self, motor: int, offset: int) -> None:
        self._set(motor, _HOMING_OFFSET, 2, -offset | _OFFSET_SIGN if offset < 0 else offset)

    def _move_offset(self, motor: int, now: int, then: int) -> None:
        for _ in range(WORKSTATION_LIMITS.offset_attempts):
            expected = self._bus.position(motor) + now - then
            self._set_offset(motor, then)
            if abs(_turned(expected, self._bus.position(motor))) <= WORKSTATION_LIMITS.nudge_ticks:
                return
            self._set_offset(motor, now)
        raise MotorSilentError(f"Motor {motor} doesn't use its offset as expected.")

    def position(self, motor: int) -> int:
        return self._bus.position(motor)

    def is_locked(self, motor: int) -> bool:
        return self._bus.number(motor, _LOCK, 1) == 1


def _turned(before: int, after: int) -> int:
    half = TICKS_PER_TURN // 2
    return (after - before + half) % TICKS_PER_TURN - half


def _write_private(path: Path, joints: dict[str, JointCalibration]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    with part.open("w") as stream:
        json.dump({name: asdict(joint) for name, joint in joints.items()}, stream, indent=4)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(part, path)


def file_name(arm: str) -> str:
    return quote(arm, safe="")


def arm_named(name: str) -> str:
    return unquote(name)


def unfinished_arms(folder: Path) -> set[str]:
    pending = folder / "pending"
    try:
        return {name.removesuffix(".json") for name in os.listdir(pending) if name.endswith(".json")}
    except FileNotFoundError:
        return set()


class Calibration:
    def __init__(self, bus: MotorBus, *, arm: str, attempt: str, folder: Path) -> None:
        self._bus = CalibrationBus(bus)
        self._attempt = attempt
        self._folder = folder
        self._name = file_name(arm)
        self._pending = folder / "pending" / f"{self._name}.json"
        self._before = {name: self._bus.read(motor) for name, motor in SO101_JOINTS.items()}
        self._offsets = {name: joint.homing_offset for name, joint in self._before.items()}
        self._encoders: dict[str, int] = {}
        self._at: dict[str, int] = {}
        self._ranges: dict[str, tuple[int, int]] = {}
        self._step: Step = "middle"
        self.made_record = False

    def release(self, may_write: Callable[[], bool] = lambda: True) -> None:
        for motor in SO101_JOINTS.values():
            self._bus.release(motor, may_write)

    @property
    def state(self) -> CalibrationState:
        shortest = WORKSTATION_LIMITS.shortest_range_ticks
        return CalibrationState(
            attempt=self._attempt,
            step=self._step,
            ranges=dict(self._ranges),
            short=tuple(name for name, (low, high) in self._ranges.items() if high - low < shortest),
            past_turn=tuple(name for name, (low, high) in self._ranges.items() if low < 0 or high > _LAST),
        )

    def follow(self) -> dict[str, int]:
        encoders = {
            name: (self._bus.position(motor) + self._before[name].homing_offset) % TICKS_PER_TURN
            for name, motor in SO101_JOINTS.items()
        }
        if self._step == "range":
            for name, encoder in encoders.items():
                self._at[name] += _turned(self._encoders[name], encoder)
            for name, (low, high) in self._ranges.items():
                self._ranges[name] = (min(low, self._at[name]), max(high, self._at[name]))
        self._encoders = encoders
        return {name: (encoder - self._offsets[name]) % TICKS_PER_TURN for name, encoder in encoders.items()}

    def set_middle(self) -> None:
        if self._step not in ("middle", "range"):
            return
        self._step = "middle"
        self.follow()
        self._offsets = {
            name: max(-_FURTHEST_OFFSET, min(_FURTHEST_OFFSET, encoder - _MIDDLE))
            for name, encoder in self._encoders.items()
        }
        self._at = {name: encoder - self._offsets[name] for name, encoder in self._encoders.items()}
        self._ranges = {name: (at, at) for name, at in self._at.items() if name != FULL_TURN_JOINT}
        self._step = "range"

    def save(self, *, may_start: Callable[[], bool] = lambda: True) -> None:
        if self._step != "range" or self.state.short or self.state.past_turn:
            return
        after = {
            name: JointCalibration(motor, 0, self._offsets[name], *self._ranges.get(name, (0, _LAST)))
            for name, motor in SO101_JOINTS.items()
        }
        previous = self._folder / "previous" / f"{self._name}-{time.time_ns()}.json"
        was_pending = True
        try:
            was_pending = self._name in unfinished_arms(self._folder)
            _write_private(previous, self._before)
            if not was_pending:
                _write_private(self._pending, self._before)
                self.made_record = True
        except OSError:
            self._step = "unwritten"
            return
        if not may_start():
            if not was_pending:
                with suppress(OSError):
                    self._pending.unlink(missing_ok=True)
            self._step = "unwritten"
            return
        try:
            for name, joint in after.items():
                self._bus.store(joint, moves_from=self._before[name].homing_offset)
            if not self._holds(after):
                raise MotorSilentError("The motors kept other values.")
            _write_private(self._folder / f"{self._name}.json", after)
        except (MotorSilentError, OSError):
            is_back = self._put_back()
            if is_back and not was_pending:
                with suppress(OSError):
                    self._pending.unlink(missing_ok=True)
            self._step = "restored" if is_back and not was_pending else "unfinished"
            return
        with suppress(OSError):
            self._pending.unlink(missing_ok=True)
        self._step = "saved"

    def _holds(self, joints: dict[str, JointCalibration]) -> bool:
        return all(
            self._bus.read(joint.id) == joint and self._bus.is_locked(joint.id) for joint in joints.values()
        )

    def _put_back(self) -> bool:
        for joint in self._before.values():
            with suppress(MotorSilentError, OSError):
                self._bus.store(joint)
        with suppress(MotorSilentError, OSError):
            return self._holds(self._before)
        return False
