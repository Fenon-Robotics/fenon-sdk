"""Reads the bus motors of an SO-101 arm: Feetech STS3215 and Hiwonder HX-30HM.

Both makes share one packet format, register layout and model number (777), as Hiwonder's LeRobot fork
declares, so one reader serves both. ``MotorBus`` only reads: it can't move an arm, switch its motors on or
off, or change what they store. Only ``writes.py`` and ``follow.py`` build packets that write. Positions are
0 to 4095 ticks for a full turn, with bit 15 as the sign. LeRobot's calibration stores each joint's measured
ends as the motor's position limits; a whole turn there means it never ran.
"""

from __future__ import annotations

from typing import Protocol

from .config import WORKSTATION_LIMITS

SO101_JOINTS = {
    "shoulder_pan": 1,
    "shoulder_lift": 2,
    "elbow_flex": 3,
    "wrist_flex": 4,
    "wrist_roll": 5,
    "gripper": 6,
}
SO101_MODEL_NUMBER = 777
TICKS_PER_TURN = 4096

_HEADER = b"\xff\xff"
_READ = 0x02
_MODEL_NUMBER = 3
_MIN_POSITION = 9
_MAX_POSITION = 11
_TORQUE = 40
_PRESENT_POSITION = 56
_SIGN_BIT = 1 << 15


class BoardLink(Protocol):
    def write(self, data: bytes, /) -> int | None: ...
    def read(self, size: int = ..., /) -> bytes: ...
    def reset_input_buffer(self) -> None: ...
    def close(self) -> None: ...


class MotorSilentError(Exception):
    pass


class MotorFaultError(MotorSilentError):
    pass


def checksum(body: bytes) -> int:
    return ~sum(body) & 0xFF


def packet(motor: int, instruction: int, address: int, values: bytes) -> bytes:
    body = bytes((motor, len(values) + 3, instruction, address)) + values
    return _HEADER + body + bytes((checksum(body),))


def reply_data(reply: bytes, motor: int, size: int, *, sound: bool = False) -> bytes | None:
    if len(reply) != size + 6 or not reply.startswith(_HEADER):
        return None
    body, received = reply[2:-1], reply[-1]
    if body[0] != motor or body[1] != size + 2 or checksum(body) != received:
        return None
    if sound and body[2]:
        return None
    return body[3:]


def _signed(value: int) -> int:
    return -(value & ~_SIGN_BIT) if value & _SIGN_BIT else value


class MotorBus:
    def __init__(self, link: BoardLink, *, sound: bool = False) -> None:
        self._link = link
        self._sound = sound

    def strictly(self) -> MotorBus:
        return MotorBus(self._link, sound=True)

    def exchange(self, request: bytes, reply_size: int) -> bytes:
        self._link.reset_input_buffer()
        self._link.write(request)
        return self._link.read(reply_size)

    def number(self, motor: int, address: int, size: int = 2) -> int:
        return int.from_bytes(self._stored(motor, address, size), "little")

    def _stored(self, motor: int, address: int, size: int) -> bytes:
        for _ in range(WORKSTATION_LIMITS.read_attempts):
            reply = self.exchange(packet(motor, _READ, address, bytes((size,))), size + 6)
            data = reply_data(reply, motor, size, sound=self._sound)
            if data is not None:
                return data
            if reply_data(reply, motor, size) is not None:
                raise MotorFaultError(f"Motor {motor} reported a fault.")
        raise MotorSilentError(f"Motor {motor} didn't answer.")

    def model_number(self, motor: int) -> int:
        return self.number(motor, _MODEL_NUMBER)

    def position(self, motor: int) -> int:
        return _signed(self.number(motor, _PRESENT_POSITION))

    def power_and_position(self, motor: int) -> tuple[bool, int]:
        data = self._stored(motor, _TORQUE, _PRESENT_POSITION + 2 - _TORQUE)
        return data[0] != 0, _signed(int.from_bytes(data[-2:], "little"))

    def measured_range(self, motor: int) -> tuple[int, int] | None:
        low, high = self.number(motor, _MIN_POSITION), self.number(motor, _MAX_POSITION)
        last = TICKS_PER_TURN - 1
        return (low, high) if low < high <= last and (low, high) != (0, last) else None

    def close(self) -> None:
        self._link.close()
