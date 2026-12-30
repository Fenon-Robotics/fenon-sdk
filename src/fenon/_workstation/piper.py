"""What an AgileX Piper says on its CAN bus, turned into joint angles. Nothing here can send.

A Piper repeats its own angles many times a second without being asked, so listening is enough. In AgileX's
usual pair both arms share one bus. The robot arm reports in ``0x2A5`` to ``0x2A8``. An arm set up to be held
moves its own reports up by ``0x10`` or ``0x20``, and sends the same values as commands for the robot arm
(``0x155`` to ``0x157`` and ``0x159``, or those moved up). Each of these streams is kept apart, so a pose
never mixes two of them. A program that commands an arm on this bus looks like an arm being held.

Angles are thousandths of a degree, big-endian. The gripper's opening is thousandths of a millimetre, unless
it's set to report an angle; then, or when it has gone quiet, the pose has no ``gripper``.
"""

from __future__ import annotations

import struct

from .config import WORKSTATION_LIMITS

PIPER_JOINTS = ("joint_1", "joint_2", "joint_3", "joint_4", "joint_5", "joint_6", "gripper")

_REPORTS = (0x2A5, 0x2A6, 0x2A7, 0x2A8)
_COMMANDS = (0x155, 0x156, 0x157, 0x159)
_MOVED_UP = (0x10, 0x20)
_GRIPPER = 3
_REPORTS_AN_ANGLE = 0x01
_COMMANDS_AN_ANGLE = 0x04

_ROBOT = _REPORTS[0]
_HELD = (*(_REPORTS[0] + up for up in _MOVED_UP), *(_COMMANDS[0] + up for up in (0, *_MOVED_UP)))
_PARTS = {
    first + up: (stream[0] + up, part)
    for stream in (_REPORTS, _COMMANDS)
    for up in (0, *_MOVED_UP)
    for part, first in enumerate(stream)
}
PIPER_FRAMES = frozenset(_PARTS)


class _Stream:
    def __init__(self, *, reports: bool) -> None:
        self._reports = reports
        self._values: dict[str, float] = {}
        self._heard: dict[int, float] = {}

    def take(self, part: int, data: bytes, now: float) -> None:
        if part != _GRIPPER:
            first, second = struct.unpack(">ii", data)
            self._values[PIPER_JOINTS[2 * part]] = first / 1000
            self._values[PIPER_JOINTS[2 * part + 1]] = second / 1000
        elif data[7] == _REPORTS_AN_ANGLE if self._reports else data[6] & _COMMANDS_AN_ANGLE:
            return
        else:
            self._values["gripper"] = struct.unpack_from(">i", data)[0] / 1000
        self._heard[part] = now

    def _is_fresh(self, part: int, now: float) -> bool:
        at = self._heard.get(part)
        return at is not None and now - at <= WORKSTATION_LIMITS.can_silence_s

    def joints(self, now: float) -> dict[str, float] | None:
        if not all(self._is_fresh(part, now) for part in range(_GRIPPER)):
            return None
        names = PIPER_JOINTS if self._is_fresh(_GRIPPER, now) else PIPER_JOINTS[:-1]
        return {name: self._values[name] for name in names}


class PiperBus:
    def __init__(self) -> None:
        self._streams = {
            first + up: _Stream(reports=first == _REPORTS[0])
            for first in (_REPORTS[0], _COMMANDS[0])
            for up in (0, *_MOVED_UP)
        }

    def take(self, frame: int, data: bytes, now: float) -> None:
        if frame in _PARTS and len(data) == 8:
            stream, part = _PARTS[frame]
            self._streams[stream].take(part, data, now)

    def robot(self, now: float) -> dict[str, float] | None:
        return self._streams[_ROBOT].joints(now)

    def held(self, now: float) -> dict[str, float] | None:
        poses = (self._streams[stream].joints(now) for stream in _HELD)
        return next((pose for pose in poses if pose is not None), None)
