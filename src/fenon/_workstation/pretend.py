"""Pretend SO-101 arms for trying the workstation program without hardware (``--pretend``).

They answer the motors' own packets, byte for byte, so everything above the serial port runs as it does on a
real arm. Each arm sways one joint at a time. They keep what a calibration writes, as the motors do, and note
it in ``written``; a write anywhere else, or to a locked motor's stored values, is an error.
"""

from __future__ import annotations

import math
import struct
import time
from collections.abc import Callable, Iterator
from threading import Event
from typing import ClassVar

from .cameras import CameraDevice, named
from .can import CanLink, CanMessage
from .motors import SO101_JOINTS, SO101_MODEL_NUMBER, TICKS_PER_TURN, BoardLink, checksum
from .piper import PIPER_JOINTS
from .ports import Board
from .video import Frame

_SWAY_TICKS = 300
_SWAY_S = 4.0


class PretendArm:
    _STORED: ClassVar[dict[int, int]] = {9: 2, 11: 2, 31: 2}
    _LIVE: ClassVar[dict[int, int]] = {40: 1, 41: 1, 42: 2, 46: 2, 55: 1}

    def __init__(
        self, *, model: int = SO101_MODEL_NUMBER, monotonic: Callable[[], float] = time.monotonic
    ) -> None:
        self.model = model
        factory = {9: 0, 11: TICKS_PER_TURN - 1, 31: 0, 33: 0, 40: 0, 41: 0, 42: 0, 46: 0, 55: 1}
        self.registers = {motor: dict(factory) for motor in SO101_JOINTS.values()}
        middle = TICKS_PER_TURN // 2
        self.gripper_range = (middle - _SWAY_TICKS, middle + _SWAY_TICKS)
        self.positions: dict[int, int] | None = None
        self.offset_works = True
        self.before_write: Callable[[int, int], None] | None = None
        self.before_read: Callable[[], object] | None = None
        self.lose_replies = 0
        self.ignore_next_write = False
        self.fault_once = False
        self.stuck: dict[int, int] = {}
        self.fault = 0
        self.write_fault = 0
        self.broken_sign: int | None = None
        self.written: list[tuple[int, int, int]] = []
        self.silent: set[int] = set()
        self.unplugged = False
        self.closed = False
        self._monotonic = monotonic
        self._reply = b""

    @property
    def gripper_range(self) -> tuple[int, int]:
        stored = self.registers[SO101_JOINTS["gripper"]]
        return stored[9], stored[11]

    @gripper_range.setter
    def gripper_range(self, ends: tuple[int, int]) -> None:
        self.registers[SO101_JOINTS["gripper"]].update({9: ends[0], 11: ends[1]})

    def keep_as_calibrated(self) -> None:
        for name, motor in SO101_JOINTS.items():
            if name not in ("wrist_roll", "gripper"):
                self.registers[motor].update({9: 800, 11: 3300})

    def _reported(self, motor: int) -> int:
        stored = self.registers[motor][31]
        offset = -(stored & 0x7FF) if stored & 0x800 else stored
        if self.broken_sign is not None and offset * self.broken_sign > 0:
            offset = -offset
        return (self._position(motor) - (offset if self.offset_works else -offset)) % TICKS_PER_TURN

    def _position(self, motor: int) -> int:
        if motor in self.stuck:
            return self.stuck[motor]
        if self.registers[motor][40]:
            return self.registers[motor][42]
        if self.positions is not None:
            return self.positions[motor]
        turn, phase = divmod(self._monotonic() / _SWAY_S, 1)
        swaying = int(turn) % len(SO101_JOINTS) + 1 == motor
        return TICKS_PER_TURN // 2 + (round(_SWAY_TICKS * math.sin(2 * math.pi * phase)) if swaying else 0)

    def write(self, data: bytes, /) -> int:
        if self.unplugged:
            raise OSError("The board was unplugged.")
        header, body, received = data[:2], data[2:-1], data[-1]
        motor, length, instruction, address, *values = body
        if header != b"\xff\xff" or length != len(values) + 3 or received != checksum(body):
            raise ValueError("A damaged packet.")
        if instruction not in (0x02, 0x03):
            raise ValueError("Only READ and WRITE packets may reach an arm.")
        if motor in SO101_JOINTS.values() and motor not in self.silent:
            if instruction == 0x02:
                [size] = values
                if address <= 56 < address + size and self.before_read is not None:
                    self.before_read()
                fault, self.fault_once = self.fault or (32 if self.fault_once else 0), False
                answer = bytes((motor, size + 2, fault)) + self._answer(motor, address, size)
            else:
                if self.before_write is not None:
                    self.before_write(motor, address)
                    if self.unplugged:
                        raise OSError("The board was unplugged.")
                    if motor in self.silent:
                        return len(data)
                if self.ignore_next_write:
                    self.ignore_next_write = False
                    return len(data)
                self._keep(motor, address, bytes(values))
                if self.lose_replies:
                    self.lose_replies -= 1
                    return len(data)
                answer = bytes((motor, 2, self.fault or self.write_fault))
            self._reply = b"\xff\xff" + answer + bytes((checksum(answer),))
        return len(data)

    def _answer(self, motor: int, address: int, size: int) -> bytes:
        if address == 3:
            return self.model.to_bytes(size, "little")
        if address <= 56 < address + size:
            known = {
                56: self._reported(motor) & 0xFF,
                57: self._reported(motor) >> 8,
                40: self.registers[motor][40],
            }
            return bytes(known.get(at, 0) for at in range(address, address + size))
        return self.registers[motor][address].to_bytes(size, "little")

    def _keep(self, motor: int, address: int, values: bytes) -> None:
        if {**self._STORED, **self._LIVE}.get(address) != len(values):
            raise ValueError(f"Nothing may write to {address}.")
        if address in self._STORED and self.registers[motor][55]:
            raise ValueError(f"Motor {motor} is locked.")
        value = int.from_bytes(values, "little")
        self.registers[motor][address] = value
        self.written.append((motor, address, value))

    def read(self, size: int = 1, /) -> bytes:
        reply, self._reply = self._reply[:size], self._reply[size:]
        return reply

    def reset_input_buffer(self) -> None:
        self._reply = b""

    def close(self) -> None:
        self.closed = True


class PretendBoards:
    def __init__(self) -> None:
        self.boards = [Board(f"PRETEND-{n}", f"pretend-{n}", f"PRETEND-{n}") for n in (1, 2)]

    def present(self) -> list[Board]:
        return self.boards

    def open(self, board: Board) -> BoardLink:
        arm = PretendArm()
        arm.keep_as_calibrated()
        return arm


class PretendCameras:
    def __init__(self, count: int = 2) -> None:
        self.cameras = named([("Pretend camera", f"pretend-{n}") for n in range(1, count + 1)])
        self.opened: list[str] = []
        self.frozen: set[str] = set()

    def present(self) -> list[CameraDevice]:
        return list(self.cameras)

    def pictures(self, camera: CameraDevice, stop: Event) -> Iterator[Frame]:
        self.opened.append(camera.id)
        colour = 90 + 60 * (len(self.opened) % 3)
        while not stop.is_set():
            if camera.id not in self.frozen:
                yield _moving_bar(time.monotonic(), colour)
            stop.wait(1 / 60)


def _moving_bar(now: float, colour: int) -> Frame:
    frame = Frame(320, 240, "yuv420p")
    at = int(now / _SWAY_S % 1 * 280)
    row = bytes(60 for _ in range(at)) + bytes(220 for _ in range(40)) + bytes(60 for _ in range(280 - at))
    light, *tints = frame.planes
    light.update(row.ljust(light.line_size, b"\0") * 240)
    for tint in tints:
        tint.update(bytes((colour,)) * tint.buffer_size)
    return frame


class PretendPiperPair:
    def __init__(self, *, monotonic: Callable[[], float] = time.monotonic) -> None:
        self.unplugged = False
        self.closed = False
        self.speaks = {"robot", "held"}
        self.before_receive: Callable[[], object] | None = None
        self.angles: dict[str, float] | None = None
        self._monotonic = monotonic

    def _angles(self, who: str) -> dict[str, float]:
        if self.angles is not None:
            return self.angles
        now = self._monotonic() - (0.15 if who == "robot" else 0)
        turn, phase = divmod(now / _SWAY_S, 1)
        swaying = PIPER_JOINTS[int(turn) % len(PIPER_JOINTS)]
        rest = dict(zip(PIPER_JOINTS, (0.0, 60.0, -60.0, 0.0, 20.0, 0.0, 30.0), strict=True))
        return {**rest, swaying: rest[swaying] + 25 * math.sin(2 * math.pi * phase)}

    def _messages(self, who: str) -> list[CanMessage]:
        values = [round(value * 1000) for value in self._angles(who).values()]
        now = time.monotonic()
        joints, gripper = (0x2A5, 0x2A8) if who == "robot" else (0x155, 0x159)
        pairs = [struct.pack(">ii", *values[at : at + 2]) for at in (0, 2, 4)]
        moves = [CanMessage(joints + part, data, now) for part, data in enumerate(pairs)]
        return [*moves, CanMessage(gripper, struct.pack(">ihBB", values[6], 0, 0, 0), now)]

    def receive(self, timeout_s: float) -> list[CanMessage]:
        if self.before_receive is not None:
            self.before_receive()
        if self.unplugged:
            raise OSError("The adapter was unplugged.")
        time.sleep(min(timeout_s, 0.005))
        return [message for who in sorted(self.speaks) for message in self._messages(who)]

    def close(self) -> None:
        self.closed = True


class PretendPipers:
    def present(self) -> list[Board]:
        return [Board("piper-PRETEND", "pretend-can", "PRETEND", kind="piper")]

    def open(self, board: Board) -> CanLink:
        return PretendPiperPair()
