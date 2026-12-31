"""Writes to a motor and makes sure it took: the one way a register is changed and then trusted.

A motor's reply to a write can be lost, so the register is read back and the write repeated until it agrees.
A motor that reports a fault isn't trusted. ``may_write`` is asked before every try, so a person's Cancel or
Stop takes effect between two of them. ``calibration.py`` and ``follow.py`` are the only callers.
"""

from __future__ import annotations

from collections.abc import Callable

from .config import WORKSTATION_LIMITS
from .motors import MotorBus, MotorSilentError, packet, reply_data

TORQUE = 40
WRITE = 0x03


def set_register(
    bus: MotorBus,
    motor: int,
    address: int,
    size: int,
    value: int,
    may_write: Callable[[], bool] = lambda: True,
) -> None:
    for _ in range(WORKSTATION_LIMITS.read_attempts):
        if not may_write():
            return
        reply = bus.exchange(packet(motor, WRITE, address, value.to_bytes(size, "little")), 6)
        if reply_data(reply, motor, 0) is not None and reply_data(reply, motor, 0, sound=True) is None:
            raise MotorSilentError(f"Motor {motor} reported a fault.")
        if bus.number(motor, address, size) == value:
            return
    raise MotorSilentError(f"Motor {motor} didn't keep {value} at {address}.")
