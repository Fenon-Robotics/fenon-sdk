"""Makes one robot arm copy the arm a person holds, and is the only code here that moves a motor.

The rules are the lab's (SO101-Studio), made stricter. The robot arm's motors stay off until every joint of
the two arms agrees within ``line_up_ticks`` (about 18 degrees) and the robot arm is inside its calibrated
range. Each motor is told to stay where it is. Just before it switches on it is read again and has to pass
the same checks, with the arm in hand and the page still answering. If one doesn't, the motors this attempt
switched on go off again, and an arm that was already holding itself up goes on holding. ``left_on`` says
that couldn't be confirmed.

From there its goal walks towards the arm in hand at a limited speed, slowly for the first ``join_s``. The
motors get the same limit themselves (``Pace``), and a goal never gets further than ``furthest_lead_ticks``
ahead of the joint, so an arm that was blocked doesn't snap free. Each joint is read, then told its next
goal, and its reply is checked for a fault before the next joint's turn. A goal never leaves the calibrated
range.

``step`` is called for every reading. It stops walking, and the arm holds its last goal, as soon as the page
goes quiet or the arm in hand stops answering. It never starts again by itself: a new ``Follower`` has to
line up first. Holding is the safe answer because a raised arm drops when its motors switch off.
``switch_off`` tries every motor even when others are silent or report a fault.

Body joints are copied tick for tick, since calibration gives both arms the same middle. The two grippers
open over different ranges, so theirs is copied as a share of each. The wrist roll can turn past its
encoder's zero, where a motor would go back the long way round: the arm in hand is followed reading by
reading, the robot arm's goals keep clear of zero by more than a goal can lead, and if it's forced across
anyway it is told to stay where it is.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from typing import Literal

from .config import WORKSTATION_LIMITS
from .motors import (
    SO101_JOINTS,
    TICKS_PER_TURN,
    MotorBus,
    MotorSilentError,
    packet,
    reply_data,
)
from .writes import TORQUE, WRITE, set_register

FollowStep = Literal["lining_up", "joining", "following", "holding"]
HoldReason = Literal["asked", "page_gone", "leader_lost", "forced"]
Ranges = Mapping[str, tuple[int, int]]
Pace = Mapping[int, tuple[int, int]]

_ACCELERATION = 41
_GOAL_POSITION = 42
_GOAL_SPEED = 46
_MODE = 33
_POSITION_MODE = 0
_ROLL_MARGIN = WORKSTATION_LIMITS.furthest_lead_ticks
_ROLL_RANGE = (_ROLL_MARGIN, TICKS_PER_TURN - 1 - _ROLL_MARGIN)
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
    return {name: ends or _ROLL_RANGE for name, ends in found.items()}


def read_pace(bus: MotorBus) -> Pace:
    return {
        motor: (bus.number(motor, _ACCELERATION, 1), bus.number(motor, _GOAL_SPEED))
        for motor in SO101_JOINTS.values()
    }


def put_pace(bus: MotorBus, pace: Pace) -> None:
    for motor, (acceleration, speed) in pace.items():
        set_register(bus, motor, _ACCELERATION, 1, acceleration)
        set_register(bus, motor, _GOAL_SPEED, 2, speed)


def switch_off(
    bus: MotorBus,
    motors: Iterable[int] = tuple(SO101_JOINTS.values()),
    may_write: Callable[[], bool] = lambda: True,
) -> bool:
    still_on = [motor for motor in motors if not _is_switched_off(bus, motor, may_write)]
    return not still_on


def _is_switched_off(bus: MotorBus, motor: int, may_write: Callable[[], bool]) -> bool:
    for _ in range(WORKSTATION_LIMITS.read_attempts):
        if not may_write():
            return False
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
        self._try_again_at = 0.0
        self.joints: dict[str, int] = {}
        self.left_on = False
        self._joined_at = 0.0
        self._stepped_at = 0.0
        self.state = FollowState("lining_up")

    @property
    def ranges(self) -> dict[str, tuple[int, int]]:
        return dict(self._ranges)

    @property
    def goals(self) -> Mapping[str, int]:
        return dict(self._goals)

    def step(self, leader: Callable[[], LeaderSample | None], may_move: Callable[[], bool]) -> None:
        if self.state.step == "holding":
            return
        if self.state.step == "lining_up":
            self._line_up(leader, may_move)
        elif not may_move():
            self.state = FollowState("holding", "page_gone")
        elif (lead := self._fresh(leader)) is None:
            self.state = FollowState("holding", "leader_lost")
        else:
            self._walk(lead)

    def _fresh(self, leader: Callable[[], LeaderSample | None]) -> LeaderSample | None:
        lead = leader()
        is_fresh = lead is not None and self._monotonic() - lead.at <= WORKSTATION_LIMITS.leader_max_age_s
        return lead if is_fresh else None

    def _line_up(self, leader: Callable[[], LeaderSample | None], may_move: Callable[[], bool]) -> None:
        self.joints = {name: self._bus.position(motor) for name, motor in SO101_JOINTS.items()}
        lead = self._fresh(leader)
        apart = (
            tuple(SO101_JOINTS)
            if lead is None
            else tuple(name for name, at in self.joints.items() if not self._is_near(name, at, lead))
        )
        self.state = FollowState("lining_up", apart=apart)
        if lead is None or apart or not may_move() or self._monotonic() < self._try_again_at:
            return
        if self._switch_on(leader, may_move):
            self._roll = lead.joints[_FREE_JOINT]
            self._joined_at = self._stepped_at = self._monotonic()
            self.state = FollowState("joining")
        else:
            self._try_again_at = self._monotonic() + WORKSTATION_LIMITS.switch_on_pause_s

    def _is_near(self, name: str, at: int, leader: LeaderSample) -> bool:
        is_inside = abs(self._inside(name, at) - at) <= WORKSTATION_LIMITS.still_ticks
        return is_inside and abs(self._copied(leader)[name] - at) <= WORKSTATION_LIMITS.line_up_ticks

    def _switch_on(self, leader: Callable[[], LeaderSample | None], may_move: Callable[[], bool]) -> bool:
        pace = WORKSTATION_LIMITS.motor_acceleration, WORKSTATION_LIMITS.motor_ticks_per_s
        was_on = {motor for motor in SO101_JOINTS.values() if self._bus.number(motor, TORQUE, 1)}
        tried: list[int] = []

        def may_switch_on() -> bool:
            return may_move() and self._fresh(leader) is not None

        self._before_power()
        is_done = False
        try:
            put_pace(self._bus, dict.fromkeys(SO101_JOINTS.values(), pace))
            self._goals = {
                name: self._aim(motor, self._inside(name, self.joints[name]))
                for name, motor in SO101_JOINTS.items()
            }
            for name, motor in SO101_JOINTS.items():
                at = self._bus.position(motor)
                lead = self._fresh(leader)
                is_still = abs(at - self._goals[name]) <= 2 * WORKSTATION_LIMITS.still_ticks
                if lead is None or not is_still or not self._is_near(name, at, lead) or not may_move():
                    return False
                if motor not in was_on:
                    tried.append(motor)
                    set_register(self._bus, motor, TORQUE, 1, 1, may_switch_on)
            is_done = may_switch_on()
            return is_done
        finally:
            if not is_done and tried:
                self.left_on = True
                self.left_on = not switch_off(self._plain, tried)

    def _aim(self, motor: int, at: int) -> int:
        for _ in range(WORKSTATION_LIMITS.read_attempts):
            self._send_goal(motor, at)
            goal = self._bus.number(motor, _GOAL_POSITION)
            if abs(goal - at) <= WORKSTATION_LIMITS.still_ticks:
                return goal
        raise MotorSilentError(f"Motor {motor} didn't take its own position as its goal.")

    def _send_goal(self, motor: int, goal: int) -> None:
        reply = self._bus.exchange(packet(motor, WRITE, _GOAL_POSITION, goal.to_bytes(2, "little")), 6)
        if reply_data(reply, motor, 0) is not None and reply_data(reply, motor, 0, sound=True) is None:
            raise MotorSilentError(f"Motor {motor} reported a fault.")

    def _walk(self, leader: LeaderSample) -> None:
        now = self._monotonic()
        self._roll += _nearest_turn(self._roll % TICKS_PER_TURN, leader.joints[_FREE_JOINT])
        wanted = self._copied(replace(leader, joints={**leader.joints, _FREE_JOINT: self._roll}))
        share = min(1.0, (now - self._joined_at) / WORKSTATION_LIMITS.join_s)
        slow, fast = WORKSTATION_LIMITS.join_ticks_per_s, WORKSTATION_LIMITS.follow_ticks_per_s
        since = min(now - self._stepped_at, WORKSTATION_LIMITS.longest_step_s)
        reach = round((slow + share * (fast - slow)) * since)
        self._stepped_at = now
        ahead = WORKSTATION_LIMITS.furthest_lead_ticks
        for name, motor in SO101_JOINTS.items():
            at, goal = self._bus.position(motor), self._goals[name]
            self.joints[name] = at
            if name == _FREE_JOINT and abs(at - goal) > TICKS_PER_TURN // 2:
                self._goals[name] = self._aim(motor, at % TICKS_PER_TURN)
                self.state = FollowState("holding", "forced")
                return
            stepped = goal + max(-reach, min(reach, self._inside(name, wanted[name]) - goal))
            held = self._inside(name, max(at - ahead, min(at + ahead, stepped)))
            self._send_goal(motor, held)
            self._goals[name] = held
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
