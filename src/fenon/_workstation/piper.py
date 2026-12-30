"""What an AgileX Piper says on its CAN bus, turned into joint angles. Nothing here can send.

A Piper repeats its own angles many times a second without being asked, so listening is enough. In AgileX's
usual pair both arms share one bus. The robot arm reports in ``0x2A5`` to ``0x2A8``. An arm set up to be held
moves its own reports up by ``0x10`` or ``0x20``, and sends the same values as commands for the robot arm
(``0x155`` to ``0x157`` and ``0x159``, or those moved up). Each of these streams is kept apart, and a pose
needs all three joint messages within a twentieth of a second, in any order, because AgileX doesn't say which
comes first. A program that commands an arm on this bus looks like an arm being held.

Angles are thousandths of a degree, big-endian. The gripper's opening is thousandths of a millimetre, unless
it's set to report an angle; then, or when it has gone quiet, the pose has no ``gripper``.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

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


@dataclass(frozen=True)
class PiperPose:
    joints: dict[str, float]
    good_until: float


class _Stream:
    def __init__(self, *, reports: bool) -> None:
        self._reports = reports
        self._coming: dict[int, tuple[float, tuple[float, float]]] = {}
        self._pose: tuple[float, dict[str, float]] | None = None
        self._gripper: tuple[float, float] | None = None

    def take(self, part: int, data: bytes, at: float) -> None:
        if part == _GRIPPER:
            is_angle = data[7] == _REPORTS_AN_ANGLE if self._reports else data[6] & _COMMANDS_AN_ANGLE
            self._gripper = None if is_angle else (at, struct.unpack_from(">i", data)[0] / 1000)
            return
        if part in self._coming:
            self._coming.clear()
        first, second = struct.unpack(">ii", data)
        self._coming[part] = at, (first / 1000, second / 1000)
        if len(self._coming) == _GRIPPER:
            times = [heard for heard, _ in self._coming.values()]
            angles = [angle for part in range(_GRIPPER) for angle in self._coming[part][1]]
            if max(times) - min(times) <= WORKSTATION_LIMITS.can_pose_window_s:
                self._pose = min(times), dict(zip(PIPER_JOINTS[:-1], angles, strict=True))
            self._coming.clear()

    def pose(self, now: float) -> PiperPose | None:
        oldest = now - WORKSTATION_LIMITS.can_silence_s
        if self._pose is None or self._pose[0] < oldest:
            return None
        at, joints = self._pose
        if self._gripper is None or self._gripper[0] < oldest:
            return PiperPose(joints, at + WORKSTATION_LIMITS.can_silence_s)
        opened_at, opening = self._gripper
        until = min(at, opened_at) + WORKSTATION_LIMITS.can_silence_s
        return PiperPose({**joints, "gripper": opening}, until)


class PiperBus:
    def __init__(self) -> None:
        self._streams = {
            first + up: _Stream(reports=first == _REPORTS[0])
            for first in (_REPORTS[0], _COMMANDS[0])
            for up in (0, *_MOVED_UP)
        }

    def take(self, frame: int, data: bytes, at: float) -> None:
        if frame in _PARTS and len(data) == 8:
            stream, part = _PARTS[frame]
            self._streams[stream].take(part, data, at)

    def robot(self, now: float) -> PiperPose | None:
        return self._streams[_ROBOT].pose(now)

    def held(self, now: float) -> PiperPose | None:
        poses = (self._streams[stream].pose(now) for stream in _HELD)
        return next((pose for pose in poses if pose is not None), None)
