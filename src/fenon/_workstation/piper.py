"""What an AgileX Piper says on its CAN bus, turned into joint angles. Nothing here can send.

A Piper repeats its own angles many times a second without being asked, so listening is enough. In AgileX's
usual pair both arms share one bus: the robot arm reports (``0x2A5`` to ``0x2A8``), and the arm a person holds
sends the same values as commands for it to follow (``0x155`` to ``0x157`` and ``0x159``). Either set can be
moved up by ``0x10`` or ``0x20`` in the arm's settings. Angles are thousandths of a degree and the gripper's
opening thousandths of a millimetre, big-endian. Any other program sending such commands on this bus looks
like an arm being held.
"""

from __future__ import annotations

import struct

from .config import WORKSTATION_LIMITS

PIPER_JOINTS = ("joint_1", "joint_2", "joint_3", "joint_4", "joint_5", "joint_6", "gripper")

_REPORTS = (0x2A5, 0x2A6, 0x2A7, 0x2A8)
_COMMANDS = (0x155, 0x156, 0x157, 0x159)
_OFFSETS = (0x00, 0x10, 0x20)
_GRIPPER = 3

_REPORT_PARTS = {first + offset: part for part, first in enumerate(_REPORTS) for offset in _OFFSETS}
_COMMAND_PARTS = {first + offset: part for part, first in enumerate(_COMMANDS) for offset in _OFFSETS}
PIPER_FRAMES = frozenset(_REPORT_PARTS) | frozenset(_COMMAND_PARTS)


class PiperArm:
    def __init__(self) -> None:
        self._values: dict[str, float] = {}
        self._heard: dict[int, float] = {}

    def take(self, part: int, data: bytes, now: float) -> None:
        if len(data) != 8:
            return
        if part == _GRIPPER:
            self._values["gripper"] = struct.unpack_from(">i", data)[0] / 1000
        else:
            first, second = struct.unpack(">ii", data)
            self._values[PIPER_JOINTS[2 * part]] = first / 1000
            self._values[PIPER_JOINTS[2 * part + 1]] = second / 1000
        self._heard[part] = now

    def joints(self, now: float) -> dict[str, float] | None:
        latest = [self._heard.get(part) for part in range(_GRIPPER)]
        if any(at is None or now - at > WORKSTATION_LIMITS.can_silence_s for at in latest):
            return None
        return {name: self._values.get(name, 0.0) for name in PIPER_JOINTS}


class PiperBus:
    def __init__(self) -> None:
        self.robot = PiperArm()
        self.held = PiperArm()

    def take(self, frame: int, data: bytes, now: float) -> None:
        if frame in _REPORT_PARTS:
            self.robot.take(_REPORT_PARTS[frame], data, now)
        elif frame in _COMMAND_PARTS:
            self.held.take(_COMMAND_PARTS[frame], data, now)
