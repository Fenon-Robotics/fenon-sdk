"""Makes one robot arm copy the arm a person holds, and is the only code here that moves a motor.

The rules are the lab's (SO101-Studio). The robot arm's motors stay off until every joint of the two arms
agrees within ``line_up_ticks`` (about 18 degrees) and the robot arm is inside its calibrated range, because
a motor told to hold a place outside it would jump back in. It is then told to stay where it is before its
motors switch on, so switching on moves nothing. From there its goal walks towards the arm in hand at a
limited speed, slowly for the first ``join_s``. A goal never leaves the range that calibration stored in the
motor.

``step`` is called for every reading. It stops walking, and the arm holds its last goal, as soon as the page
goes quiet or the arm in hand stops answering. It never starts again by itself: a new ``Follower`` has to
line up first. Holding is the safe answer because a raised arm drops when its motors switch off; ``let_go``
switches them off, and only the person or the end of the program asks for that. A motor that reports a fault
can still be switched off.

Body joints are copied tick for tick, since calibration gives both arms the same middle. The two grippers
open over different ranges, so theirs is copied as a share of each. The wrist roll turns past its encoder's
zero, so the arm in hand is followed reading by reading, and the robot arm waits at its end instead of
turning all the way back round.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from typing import Literal

from .config import WORKSTATION_LIMITS
from .motors import SO101_JOINTS, TICKS_PER_TURN, MotorBus, MotorSilentError, broadcast, packet
from .writes import TORQUE, WRITE, set_register

FollowStep = Literal["lining_up", "joining", "following", "holding"]
HoldReason = Literal["asked", "page_gone", "leader_lost"]
Ranges = Mapping[str, tuple[int, int]]

_SYNC_WRITE = 0x83
_GOAL_POSITION = 42
_MODE = 33
_POSITION_MODE = 0
_WHOLE_TURN = (0, TICKS_PER_TURN - 1)
_FREE_JOINT = "wrist_roll"


class NotCalibratedError(Exception):
    pass


@dataclass(frozen=True)
class LeaderSample:
    at: float
    joints: Mapping[str, int]
    gripper: tuple[int, int]


@dataclass(frozen=True)
class FollowState:
    step: FollowStep
    reason: HoldReason | None = None
    apart: tuple[str, ...] = ()


def calibrated_ranges(bus: MotorBus) -> Ranges:
    found = {name: bus.measured_range(motor) for name, motor in SO101_JOINTS.items()}
    if any(ends is None for name, ends in found.items() if name != _FREE_JOINT):
        raise NotCalibratedError
    return {name: ends or _WHOLE_TURN for name, ends in found.items()}


def switch_off(bus: MotorBus) -> bool:
    still_on = [motor for motor in SO101_JOINTS.values() if not _is_switched_off(bus, motor)]
    return not still_on


def _is_switched_off(bus: MotorBus, motor: int) -> bool:
    for _ in range(WORKSTATION_LIMITS.read_attempts):
        bus.exchange(packet(motor, WRITE, TORQUE, b"\0"), 6)
        with suppress(MotorSilentError):
            if bus.number(motor, TORQUE, 1) == 0:
                return True
    return False


def is_on(bus: MotorBus) -> bool:
    return any(bus.number(motor, TORQUE, 1) for motor in SO101_JOINTS.values())


def _nearest_turn(before: int, after: int) -> int:
    half = TICKS_PER_TURN // 2
    return (after - before + half) % TICKS_PER_TURN - half


class Follower:
    def __init__(self, bus: MotorBus) -> None:
        self._plain = bus
        self._bus = bus.strictly()
        self._ranges = calibrated_ranges(self._bus)
        if any(self._bus.number(motor, _MODE, 1) != _POSITION_MODE for motor in SO101_JOINTS.values()):
            raise NotCalibratedError
        self._goals: dict[str, int] = {}
        self._roll = 0
        self._joined_at = 0.0
        self._stepped_at = 0.0
        self.state = FollowState("lining_up")

    @property
    def ranges(self) -> dict[str, tuple[int, int]]:
        return dict(self._ranges)

    @property
    def goals(self) -> Mapping[str, int]:
        return dict(self._goals)

    def step(
        self, now: float, joints: Mapping[str, int], leader: LeaderSample | None, may_move: Callable[[], bool]
    ) -> None:
        if self.state.step == "holding":
            return
        fresh = leader if leader and now - leader.at <= WORKSTATION_LIMITS.leader_max_age_s else None
        if self.state.step == "lining_up":
            self._line_up(now, joints, fresh, may_move)
        elif not may_move():
            self.state = FollowState("holding", "page_gone")
        elif fresh is None:
            self.state = FollowState("holding", "leader_lost")
        else:
            self._walk(now, fresh)

    def let_go(self) -> bool:
        return switch_off(self._plain)

    def _line_up(
        self, now: float, joints: Mapping[str, int], leader: LeaderSample | None, may_move: Callable[[], bool]
    ) -> None:
        if leader is None:
            self.state = FollowState("lining_up", apart=tuple(SO101_JOINTS))
            return
        self._roll = leader.joints[_FREE_JOINT]
        wanted = self._wanted(leader)
        near = WORKSTATION_LIMITS.line_up_ticks
        apart = tuple(
            name
            for name in SO101_JOINTS
            if abs(wanted[name] - joints[name]) > near or not self._is_inside(name, joints[name])
        )
        self.state = FollowState("lining_up", apart=apart)
        if not apart and may_move() and self._switch_on(joints, may_move):
            self._joined_at = self._stepped_at = now
            self.state = FollowState("joining")

    def _switch_on(self, joints: Mapping[str, int], may_move: Callable[[], bool]) -> bool:
        try:
            self._goals = {name: self._aim(motor, joints[name]) for name, motor in SO101_JOINTS.items()}
            for motor in SO101_JOINTS.values():
                set_register(self._bus, motor, TORQUE, 1, 1, may_move)
        except (MotorSilentError, OSError):
            self.let_go()
            raise
        if may_move():
            return True
        self.let_go()
        return False

    def _aim(self, motor: int, at: int) -> int:
        for _ in range(WORKSTATION_LIMITS.read_attempts):
            self._bus.exchange(packet(motor, WRITE, _GOAL_POSITION, at.to_bytes(2, "little")), 6)
            goal = self._bus.number(motor, _GOAL_POSITION)
            if abs(goal - at) <= WORKSTATION_LIMITS.still_ticks:
                return goal
        raise MotorSilentError(f"Motor {motor} didn't take its own position as its goal.")

    def _walk(self, now: float, leader: LeaderSample) -> None:
        self._roll += _nearest_turn(self._roll % TICKS_PER_TURN, leader.joints[_FREE_JOINT])
        wanted = self._wanted(replace(leader, joints={**leader.joints, _FREE_JOINT: self._roll}))
        share = min(1.0, (now - self._joined_at) / WORKSTATION_LIMITS.join_s)
        slow, fast = WORKSTATION_LIMITS.join_ticks_per_s, WORKSTATION_LIMITS.follow_ticks_per_s
        since = min(now - self._stepped_at, WORKSTATION_LIMITS.longest_step_s)
        reach = round((slow + share * (fast - slow)) * since)
        self._stepped_at = now
        self._goals = {
            name: goal + max(-reach, min(reach, wanted[name] - goal)) for name, goal in self._goals.items()
        }
        self._bus.send(
            broadcast(
                _SYNC_WRITE,
                bytes((_GOAL_POSITION, 2))
                + b"".join(
                    bytes((motor,)) + self._goals[name].to_bytes(2, "little")
                    for name, motor in SO101_JOINTS.items()
                ),
            )
        )
        if share == 1.0:
            self.state = FollowState("following")

    def _is_inside(self, name: str, at: int) -> bool:
        (low, high), spare = self._ranges[name], WORKSTATION_LIMITS.still_ticks
        return low - spare <= at <= high + spare and 0 <= at < TICKS_PER_TURN

    def _wanted(self, leader: LeaderSample) -> dict[str, int]:
        closed, opened = leader.gripper
        shut, wide = self._ranges["gripper"]
        share = (leader.joints["gripper"] - closed) / (opened - closed)
        copied = {**leader.joints, "gripper": round(shut + share * (wide - shut))}
        return {name: max(low, min(high, copied[name])) for name, (low, high) in self._ranges.items()}
