"""Calibrates one SO-101 arm in LeRobot's steps, and is the only code here that writes to a motor.

The person holds the arm in its middle pose, then moves each joint from end to end. Everything is worked out
from readings, so nothing about the arm's calibration changes before ``save``; until then the motors are only
switched off, which lets the arm drop. A motor reports ``encoder - homing offset``, so positions are followed
as encoder ticks and shown as they will read afterwards: 2047 in the middle pose.

``save`` first keeps the old values in a file. It then checks each motor's new offset against the position the
motor reports, reads every value back, and puts all the old ones back if any differs. That check also covers a
motor make whose offset register behaves differently from Feetech's.
"""

from __future__ import annotations

import json
import os
import time
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from .config import WORKSTATION_LIMITS
from .motors import SO101_JOINTS, TICKS_PER_TURN, MotorBus, MotorSilentError, packet, reply_data

FULL_TURN_JOINT = "wrist_roll"
_MIDDLE = TICKS_PER_TURN // 2 - 1
_LAST = TICKS_PER_TURN - 1

_WRITE = 0x03
_MIN_POSITION = 9
_MAX_POSITION = 11
_HOMING_OFFSET = 31
_OPERATING_MODE = 33
_TORQUE = 40
_LOCK = 55
_OFFSET_SIGN = 1 << 11
_POSITION_MODE = 0

Step = Literal["middle", "range", "saved", "failed"]


class CalibrationRefusedError(Exception):
    pass


@dataclass(frozen=True)
class JointCalibration:
    id: int
    drive_mode: int
    homing_offset: int
    range_min: int
    range_max: int


@dataclass(frozen=True)
class CalibrationState:
    step: Step
    ranges: dict[str, tuple[int, int]]
    too_short: tuple[str, ...] = ()
    restored: bool | None = None


class CalibrationBus:
    def __init__(self, bus: MotorBus) -> None:
        self._bus = bus

    def _write(self, motor: int, address: int, size: int, value: int) -> None:
        for _ in range(WORKSTATION_LIMITS.read_attempts):
            reply = self._bus.exchange(packet(motor, _WRITE, address, value.to_bytes(size, "little")), 6)
            if reply_data(reply, motor, 0) is not None:
                return
        raise MotorSilentError(f"Motor {motor} didn't answer.")

    def release(self) -> None:
        for motor in SO101_JOINTS.values():
            self._write(motor, _TORQUE, 1, 0)

    def read(self, motor: int) -> JointCalibration:
        offset = self._bus.word(motor, _HOMING_OFFSET)
        return JointCalibration(
            id=motor,
            drive_mode=0,
            homing_offset=-(offset & ~_OFFSET_SIGN) if offset & _OFFSET_SIGN else offset,
            range_min=self._bus.word(motor, _MIN_POSITION),
            range_max=self._bus.word(motor, _MAX_POSITION),
        )

    def store(self, joint: JointCalibration) -> None:
        offset = joint.homing_offset
        self._write(joint.id, _TORQUE, 1, 0)
        self._write(joint.id, _LOCK, 1, 0)
        try:
            self._write(joint.id, _OPERATING_MODE, 1, _POSITION_MODE)
            self._write(joint.id, _HOMING_OFFSET, 2, -offset | _OFFSET_SIGN if offset < 0 else offset)
            self._write(joint.id, _MIN_POSITION, 2, joint.range_min)
            self._write(joint.id, _MAX_POSITION, 2, joint.range_max)
        finally:
            self._write(joint.id, _LOCK, 1, 1)

    def position(self, motor: int) -> int:
        return self._bus.position(motor)


def _apart(one: int, other: int) -> int:
    half = TICKS_PER_TURN // 2
    return abs((one - other + half) % TICKS_PER_TURN - half)


def _write_private(path: Path, joints: dict[str, JointCalibration]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.write_text(json.dumps({name: asdict(joint) for name, joint in joints.items()}, indent=4))
    os.replace(part, path)


class Calibration:
    def __init__(self, bus: MotorBus, *, arm: str, folder: Path) -> None:
        self._bus = CalibrationBus(bus)
        self._arm = "".join(letter if letter.isalnum() else "_" for letter in arm)
        self._folder = folder
        self._before = {name: self._bus.read(motor) for name, motor in SO101_JOINTS.items()}
        self._offsets = {name: joint.homing_offset for name, joint in self._before.items()}
        self._encoders: dict[str, int] = {}
        self._ranges: dict[str, tuple[int, int]] = {}
        self._too_short: tuple[str, ...] = ()
        self._step: Step = "middle"
        self._restored: bool | None = None
        self._bus.release()

    @property
    def state(self) -> CalibrationState:
        return CalibrationState(self._step, dict(self._ranges), self._too_short, self._restored)

    def follow(self) -> dict[str, int]:
        self._encoders = {
            name: (self._bus.position(motor) + self._before[name].homing_offset) % TICKS_PER_TURN
            for name, motor in SO101_JOINTS.items()
        }
        joints = {
            name: (encoder - self._offsets[name]) % TICKS_PER_TURN for name, encoder in self._encoders.items()
        }
        if self._step == "range":
            for name, (low, high) in self._ranges.items():
                self._ranges[name] = (min(low, joints[name]), max(high, joints[name]))
        return joints

    def set_middle(self) -> None:
        if self._step not in ("middle", "range"):
            raise CalibrationRefusedError("This calibration has ended.")
        self.follow()
        furthest = _OFFSET_SIGN - 1
        self._offsets = {
            name: max(-furthest, min(furthest, encoder - _MIDDLE)) for name, encoder in self._encoders.items()
        }
        here = {name: (at - self._offsets[name]) % TICKS_PER_TURN for name, at in self._encoders.items()}
        self._ranges = {name: (at, at) for name, at in here.items() if name != FULL_TURN_JOINT}
        self._too_short = ()
        self._step = "range"

    def measured(self) -> dict[str, JointCalibration]:
        return {
            name: JointCalibration(motor, 0, self._offsets[name], *self._ranges.get(name, (0, _LAST)))
            for name, motor in SO101_JOINTS.items()
        }

    def save(self) -> None:
        if self._step != "range":
            raise CalibrationRefusedError("Set the middle pose first.")
        self._too_short = tuple(
            name
            for name, (low, high) in self._ranges.items()
            if high - low < WORKSTATION_LIMITS.shortest_range_ticks
        )
        if self._too_short:
            return
        after = self.measured()
        stamp = time.strftime("%Y%m%d-%H%M%S")
        try:
            _write_private(self._folder / "previous" / f"{self._arm}-{stamp}.json", self._before)
        except OSError:
            self._step, self._restored = "failed", True
            return
        try:
            for name, joint in after.items():
                self._store_and_check(self._before[name], joint)
            if {name: self._bus.read(joint.id) for name, joint in after.items()} != after:
                raise MotorSilentError("The motors kept other values.")
            _write_private(self._folder / f"{self._arm}.json", after)
        except (MotorSilentError, OSError):
            self._step, self._restored = "failed", self._put_back()
            return
        self._step = "saved"

    def _store_and_check(self, before: JointCalibration, after: JointCalibration) -> None:
        reported = self._bus.position(before.id)
        self._bus.store(after)
        expected = reported + before.homing_offset - after.homing_offset
        if _apart(self._bus.position(after.id), expected) > WORKSTATION_LIMITS.offset_check_ticks:
            raise MotorSilentError(f"Motor {after.id} doesn't use its offset as expected.")

    def _put_back(self) -> bool:
        for joint in self._before.values():
            with suppress(MotorSilentError, OSError):
                self._bus.store(joint)
        with suppress(MotorSilentError, OSError):
            return all(self._bus.read(joint.id) == joint for joint in self._before.values())
        return False
