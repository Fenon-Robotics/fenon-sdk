"""Makes one robot arm copy the arm a person holds, and is the only code here that moves a motor.

The rules are the lab's (SO101-Studio), made stricter. The robot arm's motors stay off until every joint of
the two arms agrees within ``line_up_ticks`` (about 18 degrees) and the robot arm is inside its calibrated
range. Each motor is told to stay where it is, and just before it switches on it is checked again: still
there, no fault, and the arm in hand and the page still answering. If anything differs, every motor goes off
again.

From there its goal walks towards the arm in hand at a limited speed, slowly for the first ``join_s``. The
motors get the same limit themselves (``Pace``), and a goal never gets further than ``furthest_lead_ticks``
ahead of the joint, so an arm that was blocked doesn't snap free. A goal never leaves the calibrated range.

``step`` is called for every reading. It stops walking, and the arm holds its last goal, as soon as the page
goes quiet or the arm in hand stops answering. It never starts again by itself: a new ``Follower`` has to
line up first. Holding is the safe answer because a raised arm drops when its motors switch off.
``switch_off`` tries every motor even when others are silent or report a fault.

Body joints are copied tick for tick, since calibration gives both arms the same middle. The two grippers
open over different ranges, so theirs is copied as a share of each. The wrist roll turns past its encoder's
zero, so the arm in hand is followed reading by reading, and the robot arm waits at its end instead of
turning all the way back.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from typing import Literal

from .config import WORKSTATION_LIMITS
from .motors import (
    SO101_JOINTS,
    TICKS_PER_TURN,
    MotorBus,
    MotorSilentError,
    broadcast,
    packet,
    reply_data,
)
from .writes import TORQUE, WRITE, set_register

FollowStep = Literal["lining_up", "joining", "following", "holding"]
HoldReason = Literal["asked", "page_gone", "leader_lost"]
Ranges = Mapping[str, tuple[int, int]]
Pace = Mapping[int, tuple[int, int]]

_SYNC_WRITE = 0x83
_ACCELERATION = 41
_GOAL_POSITION = 42
_GOAL_SPEED = 46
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


def read_pace(bus: MotorBus) -> Pace:
    return {
        motor: (bus.number(motor, _ACCELERATION, 1), bus.number(motor, _GOAL_SPEED))
        for motor in SO101_JOINTS.values()
    }


def put_pace(bus: MotorBus, pace: Pace) -> None:
    for motor, (acceleration, speed) in pace.items():
        set_register(bus, motor, _ACCELERATION, 1, acceleration)
        set_register(bus, motor, _GOAL_SPEED, 2, speed)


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
    def __init__(
        self, bus: MotorBus, *, monotonic: Callable[[], float], before_power: Callable[[], None]
    ) -> None:
        self._plain = bus
        self._bus = bus.strictly()
        self._monotonic = monotonic
        self._before_power = before_power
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

    def positions(self) -> dict[str, int]:
        return {name: self._bus.position(motor) for name, motor in SO101_JOINTS.items()}

    def step(
        self,
        joints: Mapping[str, int],
        leader: Callable[[], LeaderSample | None],
        may_move: Callable[[], bool],
    ) -> None:
        if self.state.step == "holding":
            return
        if self.state.step == "lining_up":
            self._line_up(joints, leader, may_move)
        elif not may_move():
            self.state = FollowState("holding", "page_gone")
        elif (lead := self._fresh(leader)) is None:
            self.state = FollowState("holding", "leader_lost")
        else:
            self._walk(joints, lead)

    def let_go(self) -> bool:
        return switch_off(self._plain)

    def _fresh(self, leader: Callable[[], LeaderSample | None]) -> LeaderSample | None:
        lead = leader()
        is_fresh = lead is not None and self._monotonic() - lead.at <= WORKSTATION_LIMITS.leader_max_age_s
        return lead if is_fresh else None

    def _line_up(
        self,
        joints: Mapping[str, int],
        leader: Callable[[], LeaderSample | None],
        may_move: Callable[[], bool],
    ) -> None:
        lead = self._fresh(leader)
        apart = tuple(SO101_JOINTS) if lead is None else self._apart(joints, lead)
        self.state = FollowState("lining_up", apart=apart)
        if lead is None or apart or not may_move():
            return
        if self._switch_on(joints, leader, may_move):
            self._roll = lead.joints[_FREE_JOINT]
            self._joined_at = self._stepped_at = self._monotonic()
            self.state = FollowState("joining")

    def _apart(self, joints: Mapping[str, int], leader: LeaderSample) -> tuple[str, ...]:
        wanted, near = self._copied(leader), WORKSTATION_LIMITS.line_up_ticks
        return tuple(
            name
            for name, at in joints.items()
            if abs(wanted[name] - at) > near
            or abs(self._inside(name, at) - at) > WORKSTATION_LIMITS.still_ticks
        )

    def _switch_on(
        self,
        joints: Mapping[str, int],
        leader: Callable[[], LeaderSample | None],
        may_move: Callable[[], bool],
    ) -> bool:
        pace = WORKSTATION_LIMITS.motor_acceleration, WORKSTATION_LIMITS.motor_ticks_per_s
        self._before_power()
        try:
            put_pace(self._bus, dict.fromkeys(SO101_JOINTS.values(), pace))
            self._goals = {
                name: self._aim(motor, self._inside(name, joints[name]))
                for name, motor in SO101_JOINTS.items()
            }
            for name, motor in SO101_JOINTS.items():
                lead = self._fresh(leader)
                is_near = abs(self._bus.position(motor) - self._goals[name]) <= WORKSTATION_LIMITS.nudge_ticks
                if lead is None or self._apart(joints, lead) or not is_near or not may_move():
                    self.let_go()
                    return False
                set_register(self._bus, motor, TORQUE, 1, 1, may_move)
        except (MotorSilentError, OSError):
            with suppress(OSError):
                self.let_go()
            raise
        if may_move():
            return True
        self.let_go()
        return False

    def _aim(self, motor: int, at: int) -> int:
        for _ in range(WORKSTATION_LIMITS.read_attempts):
            reply = self._bus.exchange(packet(motor, WRITE, _GOAL_POSITION, at.to_bytes(2, "little")), 6)
            if reply_data(reply, motor, 0) is not None and reply_data(reply, motor, 0, sound=True) is None:
                raise MotorSilentError(f"Motor {motor} reported a fault.")
            goal = self._bus.number(motor, _GOAL_POSITION)
            if abs(goal - at) <= WORKSTATION_LIMITS.still_ticks:
                return goal
        raise MotorSilentError(f"Motor {motor} didn't take its own position as its goal.")

    def _walk(self, joints: Mapping[str, int], leader: LeaderSample) -> None:
        now = self._monotonic()
        self._roll += _nearest_turn(self._roll % TICKS_PER_TURN, leader.joints[_FREE_JOINT])
        wanted = self._copied(replace(leader, joints={**leader.joints, _FREE_JOINT: self._roll}))
        share = min(1.0, (now - self._joined_at) / WORKSTATION_LIMITS.join_s)
        slow, fast = WORKSTATION_LIMITS.join_ticks_per_s, WORKSTATION_LIMITS.follow_ticks_per_s
        since = min(now - self._stepped_at, WORKSTATION_LIMITS.longest_step_s)
        reach = round((slow + share * (fast - slow)) * since)
        self._stepped_at = now
        ahead = WORKSTATION_LIMITS.furthest_lead_ticks
        for name, goal in self._goals.items():
            target = self._inside(name, wanted[name])
            stepped = goal + max(-reach, min(reach, target - goal))
            held = max(joints[name] - ahead, min(joints[name] + ahead, stepped))
            self._goals[name] = self._inside(name, held)
        moves = b"".join(
            bytes((motor,)) + self._goals[name].to_bytes(2, "little") for name, motor in SO101_JOINTS.items()
        )
        self._bus.send(broadcast(_SYNC_WRITE, bytes((_GOAL_POSITION, 2)) + moves))
        if share == 1.0:
            self.state = FollowState("following")

    def _inside(self, name: str, at: int) -> int:
        low, high = self._ranges[name]
        return max(low, min(high, at))

    def _copied(self, leader: LeaderSample) -> dict[str, int]:
        closed, opened = leader.gripper
        shut, wide = self._ranges["gripper"]
        share = (leader.joints["gripper"] - closed) / (opened - closed)
        return {**leader.joints, "gripper": round(shut + share * (wide - shut))}
