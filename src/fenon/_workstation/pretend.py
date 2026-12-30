"""Pretend SO-101 arms for trying the workstation program without hardware (``--pretend``).

They answer the motors' own packets, byte for byte, so everything above the serial port runs as it does on a
real arm. Each arm sways one joint at a time. Any packet but READ is an error, because this program must
never send one.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable

from .motors import SO101_JOINTS, SO101_MODEL_NUMBER, TICKS_PER_TURN, BoardLink, checksum
from .ports import Board

_SWAY_TICKS = 300
_SWAY_S = 4.0


class PretendArm:
    def __init__(
        self, *, model: int = SO101_MODEL_NUMBER, monotonic: Callable[[], float] = time.monotonic
    ) -> None:
        self.model = model
        middle = TICKS_PER_TURN // 2
        self.gripper_range: tuple[int, int] = (middle - _SWAY_TICKS, middle + _SWAY_TICKS)
        self.positions: dict[int, int] | None = None
        self.silent: set[int] = set()
        self.unplugged = False
        self.closed = False
        self._monotonic = monotonic
        self._reply = b""

    def _position(self, motor: int) -> int:
        if self.positions is not None:
            return self.positions[motor]
        turn, phase = divmod(self._monotonic() / _SWAY_S, 1)
        swaying = int(turn) % len(SO101_JOINTS) + 1 == motor
        return TICKS_PER_TURN // 2 + (round(_SWAY_TICKS * math.sin(2 * math.pi * phase)) if swaying else 0)

    def write(self, data: bytes, /) -> int:
        if self.unplugged:
            raise OSError("The board was unplugged.")
        header, body, received = data[:2], data[2:-1], data[-1]
        motor, length, instruction, address, size = body
        if header != b"\xff\xff" or length != 4 or instruction != 0x02 or received != checksum(body):
            raise ValueError("Only READ packets may reach an arm.")
        if motor in SO101_JOINTS.values() and motor not in self.silent:
            low, high = self.gripper_range if motor == SO101_JOINTS["gripper"] else (0, TICKS_PER_TURN - 1)
            value = {3: self.model, 9: low, 11: high, 56: self._position(motor)}[address]
            answer = bytes((motor, size + 2, 0)) + value.to_bytes(size, "little")
            self._reply = b"\xff\xff" + answer + bytes((checksum(answer),))
        return len(data)

    def read(self, size: int = 1, /) -> bytes:
        reply, self._reply = self._reply[:size], self._reply[size:]
        return reply

    def reset_input_buffer(self) -> None:
        self._reply = b""

    def close(self) -> None:
        self.closed = True


class PretendBoards:
    def __init__(self) -> None:
        self.boards = [Board("PRETEND-1", "pretend-1"), Board("PRETEND-2", "pretend-2")]

    def present(self) -> list[Board]:
        return self.boards

    def open(self, board: Board) -> BoardLink:
        return PretendArm()
