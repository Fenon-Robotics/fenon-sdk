"""Makes one robot arm copy the arm a person holds, and is the only code here that moves a motor.

The rules are the lab's (SO101-Studio), made stricter. The robot arm's motors stay off until every joint of
the two arms agrees within ``line_up_ticks`` (about 18 degrees) and the robot arm is inside its calibrated
range. Each motor is told to stay where it is. Just before it switches on it is read again and has to pass
the same checks, with the arm in hand and the page still answering. If one doesn't, the motors this attempt
switched on go off again, and an arm that was already holding itself up goes on holding. ``left_on`` names
the ones that couldn't be confirmed. Only joints this program switched on (``ours``) may have power before:
any other one ends the attempt with ``AlreadyOnError``. Every round of lining up looks, and so does each
motor's turn, every try of it. All of them must have power before the arm joins. A joint found off is no
longer ours, so one that comes back on by other means isn't either. Whether the page, the camera and the
person still allow it is asked last, right before a motor is told anything.

From there its goal walks towards the arm in hand at a limited speed, slowly for the first ``join_s``. The
motors get the same limit themselves (``Pace``), and a goal never gets further than ``furthest_lead_ticks``
ahead of the joint, so an arm that was blocked doesn't snap free. Each joint is read, then told its next
goal, and has to confirm it without a fault before the next joint's turn; a round that takes too long ends
the copying, and so does a joint found without power (``PowerLostError``): the others keep their last goal.
A goal never leaves the calibrated range. Power and position come from one read, used while lining up too, so
a motor that can't answer it is never switched on.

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
    MotorFaultError,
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


class AlreadyOnError(Exception):
    pass


class PowerLostError(MotorSilentError):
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
    ranges = {name: ends or _ROLL_RANGE for name, ends in found.items()}
    low, high = ranges[_FREE_JOINT]
    ranges[_FREE_JOINT] = max(low, _ROLL_RANGE[0]), min(high, _ROLL_RANGE[1])
    if low >= high or ranges[_FREE_JOINT][0] >= ranges[_FREE_JOINT][1]:
        raise NotCalibratedError
    return ranges


def read_pace(bus: MotorBus) -> Pace:
    return {
        motor: (bus.number(motor, _ACCELERATION, 1), bus.number(motor, _GOAL_SPEED))
        for motor in SO101_JOINTS.values()
    }


def put_pace(bus: MotorBus, pace: Pace, may_write: Callable[[], bool] = lambda: True) -> bool:
    return all(
        set_register(bus, motor, _ACCELERATION, 1, acceleration, may_write)
        and set_register(bus, motor, _GOAL_SPEED, 2, speed, may_write)
        for motor, (acceleration, speed) in pace.items()
    )


def switch_off(
    bus: MotorBus,
    motors: Iterable[int] = tuple(SO101_JOINTS.values()),
    may_write: Callable[[], bool] = lambda: True,
    on_off: Callable[[int], None] = lambda _: None,
) -> set[int]:
    left: set[int] = set()
    for motor in tuple(motors):
        if _is_switched_off(bus, motor, may_write):
            on_off(motor)
        else:
            left.add(motor)
    return left


def _is_switched_off(bus: MotorBus, motor: int, may_write: Callable[[], bool]) -> bool:
    for _ in range(WORKSTATION_LIMITS.read_attempts):
        if not may_write():
            return False
        bus.exchange(packet(motor, WRITE, TORQUE, b"\0"), 6)
        with suppress(MotorSilentError):
            if bus.number(motor, TORQUE, 1) == 0:
                return True
    return False


def _nearest_turn(before: int, after: int) -> int:
    half = TICKS_PER_TURN // 2
    return (after - before + half) % TICKS_PER_TURN - half


class Follower:
    def __init__(
        self,
        bus: MotorBus,
        *,
        monotonic: Callable[[], float],
        before_pace: Callable[[], None],
        before_enable: Callable[[int], None],
        ours: Iterable[int] = (),
    ) -> None:
        self._plain = bus
        self._bus = bus.strictly()
        self._monotonic = monotonic
        self._before_pace = before_pace
        self._before_enable = before_enable
        self.ours = set(ours)
        self._ranges = calibrated_ranges(self._bus)
        if any(self._bus.number(motor, _MODE, 1) != _POSITION_MODE for motor in SO101_JOINTS.values()):
            raise NotCalibratedError
        self._goals: dict[str, int] = {}
        self._roll = 0
        self._lead: LeaderSample | None = None
        self._try_again_at = 0.0
        self.joints: dict[str, int] = {}
        self.left_on: set[int] = set()
        self._joined_at = 0.0
        self._stepped_at = 0.0
        self._round_began = 0.0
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
        else:
            self._walk(leader, may_move)

    def _fresh(self, leader: Callable[[], LeaderSample | None]) -> LeaderSample | None:
        lead = leader()
        is_fresh = lead is not None and self._monotonic() - lead.at <= WORKSTATION_LIMITS.leader_max_age_s
        return lead if is_fresh else None

    def _line_up(self, leader: Callable[[], LeaderSample | None], may_move: Callable[[], bool]) -> None:
        self._powered()
        self.joints = {name: self._bus.power_and_position(motor)[1] for name, motor in SO101_JOINTS.items()}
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

    def _powered(self) -> set[int]:
        powered: set[int] = set()
        for motor in SO101_JOINTS.values():
            if self._bus.number(motor, TORQUE, 1):
                if motor not in self.ours:
                    raise AlreadyOnError
                powered.add(motor)
            else:
                self.ours.discard(motor)
        return powered

    def _is_as_before(self, motor: int, was_on: set[int]) -> bool:
        has_power = self._bus.number(motor, TORQUE, 1) != 0
        if has_power and motor not in was_on:
            raise AlreadyOnError
        if not has_power:
            self.ours.discard(motor)
        return has_power == (motor in was_on)

    def _is_near(self, name: str, at: int, leader: LeaderSample) -> bool:
        is_inside = abs(self._inside(name, at) - at) <= WORKSTATION_LIMITS.still_ticks
        return is_inside and abs(self._copied(leader)[name] - at) <= WORKSTATION_LIMITS.line_up_ticks

    def _switch_on(self, leader: Callable[[], LeaderSample | None], may_move: Callable[[], bool]) -> bool:
        pace = WORKSTATION_LIMITS.motor_acceleration, WORKSTATION_LIMITS.motor_ticks_per_s
        was_on = self._powered()
        tried: set[int] = set()

        def is_ready(name: str) -> bool:
            at = self.joints[name] = self._bus.position(SO101_JOINTS[name])
            lead = self._fresh(leader)
            return lead is not None and self._is_near(name, at, lead) and may_move()

        def is_ready_at_goal(name: str) -> bool:
            goal = self._goals[name] = self._bus.number(SO101_JOINTS[name], _GOAL_POSITION)
            return is_ready(name) and abs(self.joints[name] - goal) <= 2 * WORKSTATION_LIMITS.still_ticks

        def may_aim(name: str, motor: int) -> bool:
            return self._is_as_before(motor, was_on) and is_ready(name)

        def may_enable(name: str, motor: int) -> bool:
            tried.discard(motor)
            if not self._is_as_before(motor, was_on) or not is_ready_at_goal(name):
                return False
            tried.add(motor)
            self._before_enable(motor)
            return True

        def has_power(motor: int) -> bool:
            is_on = self._is_as_before(motor, was_on | tried)
            if not is_on:
                tried.discard(motor)
            return is_on

        self._before_pace()
        is_done = False
        try:
            if not put_pace(self._bus, dict.fromkeys(SO101_JOINTS.values(), pace), may_move):
                return False
            for name, motor in SO101_JOINTS.items():
                if not self._aim(name, motor, lambda name=name, motor=motor: may_aim(name, motor)):
                    return False
            for name, motor in SO101_JOINTS.items():
                if motor in was_on:
                    continue
                if not set_register(
                    self._bus, motor, TORQUE, 1, 1, lambda name=name, motor=motor: may_enable(name, motor)
                ):
                    return False
            is_done = all(has_power(motor) and is_ready_at_goal(name) for name, motor in SO101_JOINTS.items())
            if is_done:
                self.ours |= tried
            return is_done
        finally:
            if not is_done and tried:
                self.left_on = set(tried)
                switch_off(self._plain, tried, on_off=self.left_on.discard)

    def _aim(self, name: str, motor: int, is_ready: Callable[[], bool]) -> bool:
        for _ in range(WORKSTATION_LIMITS.read_attempts):
            if not is_ready():
                return False
            at = self._inside(name, self.joints[name])
            self._send_goal(motor, at)
            goal = self._bus.number(motor, _GOAL_POSITION)
            if abs(goal - at) <= WORKSTATION_LIMITS.still_ticks:
                self._goals[name] = goal
                return True
        raise MotorSilentError(f"Motor {motor} didn't take its own position as its goal.")

    def _send_goal(self, motor: int, goal: int) -> bool:
        reply = self._bus.exchange(packet(motor, WRITE, _GOAL_POSITION, goal.to_bytes(2, "little")), 6)
        if reply_data(reply, motor, 0) is None:
            return False
        if reply_data(reply, motor, 0, sound=True) is None:
            raise MotorFaultError(f"Motor {motor} reported a fault.")
        return True

    def _walk(self, leader: Callable[[], LeaderSample | None], may_move: Callable[[], bool]) -> None:
        now = self._monotonic()
        share = min(1.0, (now - self._joined_at) / WORKSTATION_LIMITS.join_s)
        slow, fast = WORKSTATION_LIMITS.join_ticks_per_s, WORKSTATION_LIMITS.follow_ticks_per_s
        since = min(now - self._stepped_at, WORKSTATION_LIMITS.longest_step_s)
        reach = round((slow + share * (fast - slow)) * since)
        self._stepped_at = self._round_began = now
        for name, motor in SO101_JOINTS.items():
            for _ in range(WORKSTATION_LIMITS.read_attempts):
                if not self._may_go_on(name, motor, leader, may_move):
                    return
                goal = self._next_goal(name, reach)
                if self._send_goal(motor, goal):
                    self._goals[name] = goal
                    self._keep_pace()
                    break
            else:
                raise MotorSilentError(f"Motor {motor} didn't confirm its goal.")
        if share == 1.0:
            self.state = FollowState("following")

    def _may_go_on(
        self, name: str, motor: int, leader: Callable[[], LeaderSample | None], may_move: Callable[[], bool]
    ) -> bool:
        if not may_move():
            self.state = FollowState("holding", "page_gone")
            return False
        has_power, at = self._bus.power_and_position(motor)
        if not has_power:
            self.ours.discard(motor)
            raise PowerLostError(f"Motor {motor} lost its power.")
        self.joints[name] = at
        ahead = WORKSTATION_LIMITS.furthest_lead_ticks
        self._keep_pace()
        if not may_move():
            self.state = FollowState("holding", "page_gone")
            return False
        self._lead = self._fresh(leader)
        if self._lead is None:
            self.state = FollowState("holding", "leader_lost")
            return False
        if name == _FREE_JOINT and abs(at - self._goals[name]) > TICKS_PER_TURN // 2:
            self._stay_here(name, motor, leader, may_move)
            return False
        if abs(self._inside(name, at) - at) > ahead:
            self.state = FollowState("holding", "forced")
            return False
        return True

    def _keep_pace(self) -> None:
        if self._monotonic() - self._round_began > WORKSTATION_LIMITS.longest_round_s:
            raise MotorSilentError("The motors answer too slowly to be moved.")

    def _stay_here(
        self, name: str, motor: int, leader: Callable[[], LeaderSample | None], may_move: Callable[[], bool]
    ) -> None:
        for _ in range(WORKSTATION_LIMITS.read_attempts):
            at = self.joints[name] = self._bus.position(motor)
            self._keep_pace()
            if not may_move():
                self.state = FollowState("holding", "page_gone")
                return
            if self._fresh(leader) is None:
                self.state = FollowState("holding", "leader_lost")
                return
            self._send_goal(motor, at % TICKS_PER_TURN)
            goal = self._bus.number(motor, _GOAL_POSITION)
            if abs(goal - at % TICKS_PER_TURN) <= WORKSTATION_LIMITS.still_ticks:
                self._goals[name] = goal
                self.state = FollowState("holding", "forced")
                return
        raise MotorSilentError(f"Motor {motor} didn't take its own position as its goal.")

    def _next_goal(self, name: str, reach: int) -> int:
        lead = self._lead
        if lead is None:
            return self._goals[name]
        if name == _FREE_JOINT:
            self._roll += _nearest_turn(self._roll % TICKS_PER_TURN, lead.joints[name])
        wanted = self._copied(replace(lead, joints={**lead.joints, _FREE_JOINT: self._roll}))[name]
        goal, at, ahead = self._goals[name], self.joints[name], WORKSTATION_LIMITS.furthest_lead_ticks
        stepped = goal + max(-reach, min(reach, self._inside(name, wanted) - goal))
        return self._inside(name, max(at - ahead, min(at + ahead, stepped)))

    def _inside(self, name: str, at: int) -> int:
        low, high = self._ranges[name]
        return max(low, min(high, at))

    def _copied(self, leader: LeaderSample) -> dict[str, int]:
        closed, opened = leader.gripper
        shut, wide = self._ranges["gripper"]
        share = (leader.joints["gripper"] - closed) / (opened - closed)
        return {**leader.joints, "gripper": round(shut + share * (wide - shut))}
