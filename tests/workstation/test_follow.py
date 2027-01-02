"""A robot arm copying the arm in hand: lining up, its speed, what stops it, and that it never jumps."""

from collections.abc import Callable
from typing import ClassVar

import pytest

from fenon._workstation.config import WORKSTATION_LIMITS
from fenon._workstation.follow import (
    AlreadyOnError,
    Follower,
    LeaderSample,
    NotCalibratedError,
    PowerLostError,
    calibrated_ranges,
    switch_off,
)
from fenon._workstation.motors import SO101_JOINTS, MotorBus, MotorFaultError, MotorSilentError
from fenon._workstation.pretend import PretendArm

MIDDLE = dict.fromkeys(SO101_JOINTS, 2048)
PERIOD = 1 / 30


def arm_at(**joints: int) -> PretendArm:
    arm = PretendArm()
    for motor in SO101_JOINTS.values():
        arm.registers[motor].update({9: 800, 11: 3300})
    arm.registers[SO101_JOINTS["wrist_roll"]].update({9: 0, 11: 4095})
    arm.gripper_range = (2000, 3000)
    arm.positions = {
        motor: {**MIDDLE, "gripper": 2500, **joints}[name] for name, motor in SO101_JOINTS.items()
    }
    return arm


def goals(arm: PretendArm) -> dict[str, int]:
    return {name: arm.registers[motor][42] for name, motor in SO101_JOINTS.items()}


def powered(arm: PretendArm) -> set[int]:
    return {motor for motor in SO101_JOINTS.values() if arm.registers[motor][40]}


class Pair:
    def __init__(self, arm: PretendArm, *, ours: tuple[int, ...] = ()) -> None:
        self.arm = arm
        self.now = 100.0
        self.powered_up = 0
        self.tried: set[int] = set()
        self.follower = Follower(
            MotorBus(arm),
            monotonic=lambda: self.now,
            before_pace=self.note,
            before_enable=self.tried.add,
            ours=ours,
        )
        self.may_move: Callable[[], bool] = lambda: True

    @classmethod
    def over(cls, arm: PretendArm) -> "Pair":
        return cls(arm, ours=tuple(SO101_JOINTS.values()))

    def note(self) -> None:
        self.powered_up += 1

    def step(self, *, age: float = 0.0, **hand: int) -> None:
        self.now += PERIOD
        lead = LeaderSample(self.now - age, {**MIDDLE, **hand}, (1000, 3096))
        self.follower.step(lambda: lead, self.may_move)

    def join(self) -> None:
        self.step()
        assert self.follower.state.step == "joining"
        for _ in range(60):
            self.step()
        assert self.follower.state.step == "following"


def test_nothing_is_written_until_every_joint_is_lined_up():
    pair = Pair(arm_at(elbow_flex=2048 + 201))
    pair.step()
    assert pair.follower.state.step == "lining_up"
    assert pair.follower.state.apart == ("elbow_flex",)
    assert pair.arm.written == []
    pair.step(elbow_flex=2100)
    assert pair.follower.state.step == "joining"


def test_switching_on_holds_the_pose_it_was_in():
    pair = Pair(arm_at(elbow_flex=2200, shoulder_pan=1900))
    pair.step()
    assert goals(pair.arm) == {**MIDDLE, "gripper": 2500, "elbow_flex": 2200, "shoulder_pan": 1900}
    assert powered(pair.arm) == set(SO101_JOINTS.values())
    first_power = next(at for at, (_, address, _) in enumerate(pair.arm.written) if address == 40)
    assert {motor for motor, address, _ in pair.arm.written[:first_power] if address == 42} == powered(
        pair.arm
    )


def test_it_joins_slowly_and_never_faster_than_the_limit():
    pair = Pair(arm_at())
    pair.join()
    slowest = WORKSTATION_LIMITS.join_ticks_per_s * PERIOD
    fastest = WORKSTATION_LIMITS.follow_ticks_per_s * PERIOD
    before = goals(pair.arm)["shoulder_pan"]
    pair.step(shoulder_pan=3000)
    assert goals(pair.arm)["shoulder_pan"] - before == round(fastest)
    fresh = Pair(arm_at(shoulder_pan=2200))
    fresh.step()
    assert fresh.powered_up == 1
    fresh.step()
    assert 0 < 2200 - goals(fresh.arm)["shoulder_pan"] <= round(slowest) + 2


def test_a_late_step_moves_no_further_than_the_longest_one():
    pair = Pair(arm_at())
    pair.join()
    pair.now += 3
    pair.step(shoulder_pan=3000)
    longest = WORKSTATION_LIMITS.follow_ticks_per_s * WORKSTATION_LIMITS.longest_step_s
    assert goals(pair.arm)["shoulder_pan"] == 2048 + round(longest)


def test_goals_stay_inside_the_calibrated_range():
    pair = Pair(arm_at())
    pair.join()
    for _ in range(80):
        pair.step(shoulder_pan=4000, elbow_flex=100)
    assert (goals(pair.arm)["shoulder_pan"], goals(pair.arm)["elbow_flex"]) == (3300, 800)


def test_the_grippers_are_matched_by_how_far_each_is_open():
    pair = Pair(arm_at())
    pair.join()
    for _ in range(80):
        pair.step(gripper=3096)
    assert goals(pair.arm)["gripper"] == 3000
    for _ in range(80):
        pair.step(gripper=1000)
    assert goals(pair.arm)["gripper"] == 2000


def test_a_wrist_turned_past_zero_waits_clear_of_it():
    margin = WORKSTATION_LIMITS.furthest_lead_ticks
    pair = Pair(arm_at(wrist_roll=3700))
    for _ in range(60):
        pair.step(wrist_roll=3700)
    for at in (3950, 4080, 60, 300):
        pair.step(wrist_roll=at)
    for _ in range(80):
        pair.step(wrist_roll=300)
    assert goals(pair.arm)["wrist_roll"] == 4095 - margin
    for at in (60, 4080, 3700):
        pair.step(wrist_roll=at)
    for _ in range(80):
        pair.step(wrist_roll=3700)
    assert goals(pair.arm)["wrist_roll"] == 3700


@pytest.mark.parametrize("reason", ["page_gone", "leader_lost"])
def test_it_stops_and_holds_and_never_starts_again_by_itself(reason: str):
    pair = Pair(arm_at())
    pair.join()
    held = goals(pair.arm)
    if reason == "page_gone":
        pair.may_move = lambda: False
        pair.step(shoulder_pan=2600)
        pair.may_move = lambda: True
    else:
        pair.step(shoulder_pan=2600, age=WORKSTATION_LIMITS.leader_max_age_s + 0.01)
    assert (pair.follower.state.step, pair.follower.state.reason) == ("holding", reason)
    pair.step(shoulder_pan=2600)
    assert goals(pair.arm) == held
    assert powered(pair.arm) == set(SO101_JOINTS.values())
    assert switch_off(MotorBus(pair.arm)) == set()
    assert powered(pair.arm) == set()


def test_an_arm_outside_its_range_is_not_switched_on():
    pair = Pair(arm_at(shoulder_lift=770))
    pair.step(shoulder_lift=800)
    assert pair.follower.state.apart == ("shoulder_lift",)
    assert pair.arm.written == []


def test_an_arm_just_outside_its_range_is_told_to_stay_at_its_end():
    pair = Pair(arm_at(shoulder_lift=785))
    pair.step(shoulder_lift=800)
    assert pair.follower.state.step == "joining"
    assert goals(pair.arm)["shoulder_lift"] == 800


def test_a_hand_past_the_robots_range_does_not_count_as_lined_up():
    pair = Pair(arm_at(shoulder_pan=3200))
    pair.step(shoulder_pan=3500)
    assert pair.follower.state.apart == ("shoulder_pan",)
    assert pair.arm.written == []


def test_the_motors_get_the_speed_limit_before_they_are_switched_on():
    pair = Pair(arm_at())
    pair.step()
    limit = (WORKSTATION_LIMITS.motor_acceleration, WORKSTATION_LIMITS.motor_ticks_per_s)
    kept = [(pair.arm.registers[motor][41], pair.arm.registers[motor][46]) for motor in SO101_JOINTS.values()]
    assert kept == [limit] * 6
    order = [address for _, address, _ in pair.arm.written]
    assert max(at for at, address in enumerate(order) if address in (41, 46)) < order.index(40)


def test_an_arm_moved_while_it_is_being_switched_on_goes_off_again():
    pair = Pair(arm_at())

    def nudge(motor: int, address: int) -> None:
        if (motor, address) == (6, 42) and pair.arm.positions is not None:
            pair.arm.positions = {**pair.arm.positions, 1: 2500}

    pair.arm.before_write = nudge
    pair.step()
    assert pair.follower.state.step == "lining_up"
    assert powered(pair.arm) == set()


def test_a_hand_that_goes_quiet_while_it_is_being_switched_on_leaves_it_off():
    pair = Pair(arm_at())

    def wait(motor: int, address: int) -> None:
        if (motor, address) == (6, 42):
            pair.now += 0.25

    pair.arm.before_write = wait
    pair.step()
    assert pair.follower.state.step == "lining_up"
    assert powered(pair.arm) == set()


def test_a_blocked_joint_is_never_told_to_go_far_from_where_it_is():
    pair = Pair(arm_at())
    pair.join()
    pair.arm.stuck = {1: 2048}
    for _ in range(60):
        pair.step(shoulder_pan=3200)
    assert goals(pair.arm)["shoulder_pan"] == 2048 + WORKSTATION_LIMITS.furthest_lead_ticks


def test_a_wrist_forced_past_zero_holds_where_it_is():
    pair = Pair(arm_at(wrist_roll=3700))
    for _ in range(60):
        pair.step(wrist_roll=3790)
    pair.arm.stuck = {5: 2}
    pair.step(wrist_roll=3790)
    assert (pair.follower.state.step, pair.follower.state.reason) == ("holding", "forced")
    assert goals(pair.arm)["wrist_roll"] == 2


def test_a_joint_that_drifts_while_the_others_are_prepared_is_checked_again():
    for start, hand, drifted in ((800, 800, 750), (2048, 2240, 2010)):
        pair = Pair(arm_at(shoulder_pan=start))

        def drift(motor: int, address: int, pair: Pair = pair, drifted: int = drifted) -> None:
            if (motor, address) == (6, 42) and pair.arm.positions is not None:
                pair.arm.positions = {**pair.arm.positions, 1: drifted}

        pair.arm.before_write = drift
        pair.step(shoulder_pan=hand)
        assert pair.follower.state.step == "lining_up"
        assert powered(pair.arm) == set()


def test_a_failed_new_start_does_not_drop_an_arm_that_holds_itself_up():
    arm = arm_at()
    first = Pair(arm)
    first.join()
    first.may_move = lambda: False
    first.step()
    assert first.follower.state.step == "holding"
    again = Pair.over(arm)

    def wait(motor: int, address: int) -> None:
        if (motor, address) == (6, 42):
            again.now += 0.25

    arm.before_write = wait
    again.step()
    assert again.follower.state.step == "lining_up"
    assert powered(arm) == set(SO101_JOINTS.values())


def test_a_motor_that_goes_silent_right_after_switching_on_is_reported():
    pair = Pair(arm_at())

    def lose(motor: int, address: int) -> None:
        if (motor, address) == (3, 40) and pair.arm.registers[1][40]:
            pair.arm.silent = {1, 3}

    pair.arm.before_write = lose
    with pytest.raises(MotorSilentError):
        pair.step()
    assert pair.follower.left_on == {1, 3}


def test_a_failed_attempt_waits_before_the_next():
    pair = Pair(arm_at())
    pair.may_move = lambda: len(powered(pair.arm)) < 3
    pair.step()
    tries = pair.powered_up
    pair.step()
    assert pair.powered_up == tries
    pair.now += 1
    pair.step()
    assert pair.powered_up == tries + 1


def test_a_joint_with_a_fault_ends_the_round_before_the_next_one():
    pair = Pair(arm_at())
    pair.join()
    before = goals(pair.arm)

    def fail(motor: int, address: int) -> None:
        pair.arm.write_fault = 32 if (motor, address) == (1, 42) else 0

    pair.arm.before_write = fail
    with pytest.raises(MotorSilentError):
        pair.step(shoulder_lift=2300)
    assert goals(pair.arm)["shoulder_lift"] == before["shoulder_lift"]


def test_a_fault_while_it_moves_stops_it():
    pair = Pair(arm_at())
    pair.join()
    pair.arm.fault = 32
    with pytest.raises(MotorSilentError):
        pair.step()


def test_a_stop_halfway_through_switching_on_leaves_every_motor_off():
    pair = Pair(arm_at())
    pair.may_move = lambda: len(powered(pair.arm)) < 3
    pair.step()
    assert pair.follower.state.step == "lining_up"
    assert powered(pair.arm) == set()


def test_a_motor_lost_while_switching_on_leaves_the_others_off():
    pair = Pair(arm_at())

    def lose(motor: int, address: int) -> None:
        if motor == 4 and address == 40 and not pair.arm.silent:
            pair.arm.silent = {4}

    pair.arm.before_write = lose
    with pytest.raises(MotorSilentError):
        pair.step()
    assert powered(pair.arm) == set()


def test_a_motor_with_a_fault_is_never_switched_on_but_can_be_switched_off():
    arm = arm_at()
    pair = Pair(arm)
    arm.write_fault = 32
    with pytest.raises(MotorSilentError):
        pair.step()
    assert powered(arm) == set()
    arm.write_fault = 0

    def fail_goals(motor: int, address: int) -> None:
        arm.write_fault = 32 if address == 42 else 0

    arm.before_write = fail_goals
    with pytest.raises(MotorSilentError):
        pair.step()
    assert powered(arm) == set()
    arm.before_write, arm.write_fault = None, 0
    arm.registers[2][40] = 1
    arm.fault = 32
    assert switch_off(MotorBus(arm)) == set()
    assert powered(arm) == set()


def test_an_arm_that_was_never_calibrated_cannot_follow():
    arm = arm_at()
    arm.registers[3].update({9: 0, 11: 4095})
    with pytest.raises(NotCalibratedError):
        Follower(MotorBus(arm), monotonic=lambda: 0.0, before_pace=lambda: None, before_enable=lambda _: None)


def test_a_motor_in_another_mode_cannot_follow():
    arm = arm_at()
    arm.registers[1][33] = 1
    with pytest.raises(NotCalibratedError):
        Follower(MotorBus(arm), monotonic=lambda: 0.0, before_pace=lambda: None, before_enable=lambda _: None)


def test_a_retry_of_switching_on_checks_the_joint_again():
    pair = Pair(arm_at())
    refused: list[int] = []

    def refuse(motor: int, address: int) -> None:
        if (motor, address) == (1, 40) and not refused:
            refused.append(motor)
            pair.arm.ignore_next_write = True
            assert pair.arm.positions is not None
            pair.arm.positions = {**pair.arm.positions, 1: 2600}

    pair.arm.before_write = refuse
    pair.step()
    assert refused
    assert pair.follower.state.step == "lining_up"
    assert powered(pair.arm) == set()


def test_a_joint_already_on_never_gets_a_goal_away_from_where_it_is():
    arm = arm_at()
    first = Pair(arm)
    first.join()
    arm.stuck = {1: 2100}
    again = Pair.over(arm)
    arm.written.clear()

    def shove(motor: int, address: int) -> None:
        if (motor, address) == (6, 46):
            arm.stuck = {1: 2600}

    arm.before_write = shove
    again.step(shoulder_pan=2100)
    assert again.follower.state.step == "lining_up"
    assert [value for motor, address, value in arm.written if (motor, address) == (1, 42)] == []


@pytest.mark.parametrize(("stops", "reason"), [("page", "page_gone"), ("hand", "leader_lost")])
def test_the_rest_of_a_round_stops_with_the_page_or_the_hand(stops: str, reason: str):
    pair = Pair(arm_at())
    pair.join()
    before = goals(pair.arm)
    hand: list[LeaderSample] = []

    def stop(motor: int, address: int) -> None:
        if (motor, address) == (1, 42):
            if stops == "page":
                pair.may_move = lambda: False
            else:
                hand.clear()

    pair.arm.before_write = stop
    pair.now += PERIOD
    lead = LeaderSample(pair.now, {**MIDDLE, "shoulder_pan": 2300, "shoulder_lift": 2300}, (1000, 3096))
    hand.append(lead)
    pair.follower.step(lambda: hand[0] if hand else None, lambda: pair.may_move())
    after = goals(pair.arm)
    assert after["shoulder_pan"] > before["shoulder_pan"]
    assert after["shoulder_lift"] == before["shoulder_lift"]
    assert (pair.follower.state.step, pair.follower.state.reason) == ("holding", reason)


def test_a_goal_nobody_confirmed_is_not_taken_as_given():
    pair = Pair(arm_at())
    pair.join()
    pair.arm.lose_replies = 1
    pair.step(shoulder_pan=2300)
    assert pair.follower.state.step == "following"
    assert pair.follower.goals["shoulder_pan"] == goals(pair.arm)["shoulder_pan"]
    pair.arm.lose_replies = 99
    with pytest.raises(MotorSilentError):
        pair.step(shoulder_pan=2300)


def test_a_round_that_takes_too_long_ends_the_copying():
    pair = Pair(arm_at())
    pair.join()

    def dawdle(motor: int, address: int) -> None:
        pair.now += 0.03 if address == 42 else 0

    pair.arm.before_write = dawdle
    with pytest.raises(MotorSilentError, match="too slowly"):
        pair.step()


def test_one_fault_in_an_answer_is_enough():
    arm = arm_at()
    arm.fault_once = True
    with pytest.raises(MotorFaultError):
        MotorBus(arm).strictly().position(1)
    assert MotorBus(arm).strictly().position(1) == 2048


def test_a_measured_wrist_range_still_keeps_clear_of_zero():
    arm = arm_at()
    arm.registers[5].update({9: 1, 11: 4094})
    margin = WORKSTATION_LIMITS.furthest_lead_ticks
    assert calibrated_ranges(MotorBus(arm))["wrist_roll"] == (margin, 4095 - margin)


def test_a_joint_forced_far_out_of_its_range_holds():
    pair = Pair(arm_at(shoulder_pan=850))
    for _ in range(61):
        pair.step(shoulder_pan=850)
    before = goals(pair.arm)["shoulder_pan"]
    pair.arm.stuck = {1: 100}
    pair.step(shoulder_pan=850)
    assert (pair.follower.state.step, pair.follower.state.reason) == ("holding", "forced")
    assert goals(pair.arm)["shoulder_pan"] == before


def test_a_goal_that_changed_by_itself_is_found_before_a_second_try():
    pair = Pair(arm_at())
    refused: list[int] = []

    def refuse(motor: int, address: int) -> None:
        if (motor, address) == (1, 40) and not refused:
            refused.append(motor)
            pair.arm.ignore_next_write = True
            pair.arm.registers[1][42] = 2548

    pair.arm.before_write = refuse
    pair.step()
    assert (1, 40, 1) not in pair.arm.written
    assert pair.follower.state.step == "lining_up"


def test_no_goal_is_sent_once_a_round_has_taken_too_long():
    pair = Pair(arm_at())
    pair.join()
    pair.arm.written.clear()
    pair.arm.before_read = lambda: setattr(pair, "now", pair.now + 0.031)
    with pytest.raises(MotorSilentError, match="too slowly"):
        pair.step(wrist_roll=2300)
    assert [motor for motor, _, _ in pair.arm.written] == [1, 2, 3, 4]


def test_a_forced_wrist_is_only_said_to_hold_once_its_motor_agrees():
    pair = Pair(arm_at(wrist_roll=3700))
    for _ in range(60):
        pair.step(wrist_roll=3790)
    pair.arm.stuck = {5: 2}

    def drop(motor: int, address: int) -> None:
        pair.arm.ignore_next_write = (motor, address) == (5, 42)

    pair.arm.before_write = drop
    with pytest.raises(MotorSilentError):
        pair.step(wrist_roll=3790)
    assert pair.follower.state.step != "holding"


@pytest.mark.parametrize("stops", ["page", "time"])
def test_a_forced_wrist_gets_no_new_goal_once_the_page_or_the_time_is_gone(stops: str):
    pair = Pair(arm_at(wrist_roll=3700))
    for _ in range(60):
        pair.step(wrist_roll=3790)
    pair.arm.stuck = {5: 2}
    reads: list[None] = []

    def read() -> None:
        reads.append(None)
        if len(reads) == 6:
            if stops == "page":
                pair.may_move = lambda: False
            else:
                pair.now += 0.2

    pair.now += PERIOD
    lead = LeaderSample(pair.now, {**MIDDLE, "wrist_roll": 3790}, (1000, 3096))
    pair.arm.written.clear()
    pair.arm.before_read = read
    if stops == "page":
        pair.follower.step(lambda: lead, lambda: pair.may_move())
        assert pair.follower.state.step == "holding"
    else:
        with pytest.raises(MotorSilentError, match="too slowly"):
            pair.follower.step(lambda: lead, lambda: pair.may_move())
    assert 5 not in [motor for motor, _, _ in pair.arm.written]


def test_a_late_last_answer_ends_the_copying_too():
    pair = Pair(arm_at())
    pair.join()

    def late(motor: int, address: int) -> None:
        pair.now += 0.2 if (motor, address) == (6, 42) else 0

    pair.arm.before_write = late
    with pytest.raises(MotorSilentError, match="too slowly"):
        pair.step()


def test_a_start_whose_speed_limit_was_refused_goes_no_further():
    pair = Pair(arm_at())
    asked: list[None] = []

    def may_move() -> bool:
        asked.append(None)
        return not 3 <= len(asked) <= 5

    pair.may_move = may_move
    pair.step()
    assert pair.follower.state.step == "lining_up"
    assert not {address for _, address, _ in pair.arm.written} & {40, 42}
    assert pair.tried == set()


@pytest.mark.parametrize("others", [1, 3, 6])
def test_a_joint_something_else_switches_on_during_the_start_is_left_alone(others: int):
    arm = arm_at()
    pair = Pair(arm)

    def switch_on(motor: int, address: int) -> None:
        if (motor, address) == (max(1, others - 1), 42 if others == 1 else 40):
            arm.registers[others][40] = 1

    arm.before_write = switch_on
    with pytest.raises(AlreadyOnError):
        pair.step()
    assert powered(arm) == {others}
    assert pair.tried == set(range(1, others))
    assert pair.follower.left_on == set()


def test_an_arm_something_else_switched_on_gets_nothing_written():
    arm = arm_at()
    pair = Pair(arm)
    arm.registers[4].update({40: 1, 42: 2048})
    with pytest.raises(AlreadyOnError):
        pair.step()
    assert arm.written == []


def test_nothing_but_switching_off_follows_a_stop_seen_at_any_look_at_the_power():
    class Watched(PretendArm):
        looks, stop_at, written_before = 0, 0, -1

        def write(self, data: bytes, /) -> int:
            if (data[4], data[5]) == (0x02, 40):
                self.looks += 1
                if self.looks == self.stop_at:
                    self.written_before = len(self.written)
            return super().write(data)

    for stop_at in range(1, 60):
        arm = Watched()
        arm.registers, arm.positions, arm.stop_at = arm_at().registers, arm_at().positions, stop_at
        pair = Pair(arm)
        pair.may_move = lambda arm=arm: arm.written_before < 0
        pair.step()
        if arm.written_before < 0:
            assert pair.follower.state.step == "joining"
            return
        assert {write[1:] for write in arm.written[arm.written_before :]} <= {(40, 0)}
        assert powered(arm) == set()
    pytest.fail("It never joined.")


def test_a_joint_something_else_switches_on_keeps_its_goal():
    arm = arm_at()
    pair = Pair(arm)
    arm.registers[3][42] = 1234

    def switch_on(motor: int, address: int) -> None:
        if (motor, address) == (2, 42):
            arm.registers[3][40] = 1

    arm.before_write = switch_on
    with pytest.raises(AlreadyOnError):
        pair.step()
    assert (arm.registers[3][40], arm.registers[3][42]) == (1, 1234)


def test_a_joint_that_comes_on_between_two_tries_is_left_alone():
    class Meddled(PretendArm):
        refused = False

        def write(self, data: bytes, /) -> int:
            motor, instruction, address = data[2], data[4], data[5]
            if (motor, instruction, address) == (3, 0x03, 40) and not self.refused:
                self.refused = True
                return len(data)
            sent = super().write(data)
            if self.refused and (motor, instruction, address) == (3, 0x02, 40):
                self.registers[3][40] = 1
            return sent

    arm = Meddled()
    arm.registers, arm.positions = arm_at().registers, arm_at().positions
    pair = Pair(arm)
    with pytest.raises(AlreadyOnError):
        pair.step()
    assert powered(arm) == {3}
    assert pair.follower.left_on == set()


def test_an_arm_only_joins_with_power_on_every_joint():
    arm = arm_at()
    first = Pair(arm)
    first.join()
    again = Pair.over(arm)
    arm.written.clear()

    def lose_power(motor: int, address: int) -> None:
        if (motor, address) == (2, 46):
            arm.registers[1][40] = 0
            arm.positions = dict.fromkeys(SO101_JOINTS.values(), 2048) | {6: 2500}

    arm.before_write = lose_power
    again.step()
    assert again.follower.state.step == "lining_up"
    assert 1 not in again.follower.ours
    arm.before_write = None
    again.now += WORKSTATION_LIMITS.switch_on_pause_s
    again.step()
    assert again.follower.state.step == "joining"
    assert powered(arm) == set(SO101_JOINTS.values())


def test_a_rollback_cut_short_only_keeps_the_joints_not_confirmed_off():
    arm = arm_at()
    pair = Pair(arm)
    pair.may_move = lambda: len(powered(arm)) < 3

    def unplug(motor: int, address: int) -> None:
        if (motor, address) == (2, 40) and arm.registers[2][40]:
            arm.unplugged = True

    arm.before_write = unplug
    with pytest.raises(OSError, match="unplugged"):
        pair.step()
    assert pair.follower.left_on == {2, 3}


@pytest.mark.parametrize("motor", [1, 3, 6])
def test_a_joint_that_loses_its_power_while_copying_stops_the_others(motor: int):
    pair = Pair.over(arm_at())
    pair.join()
    pair.arm.registers[motor][40] = 0
    pair.arm.written.clear()
    with pytest.raises(PowerLostError):
        pair.step(**dict.fromkeys(SO101_JOINTS, 2300))
    assert [written for written, _, _ in pair.arm.written] == list(range(1, motor))
    assert motor not in pair.follower.ours
    assert powered(pair.arm) == set(SO101_JOINTS.values()) - {motor}


def test_a_joint_found_off_at_the_last_look_is_not_told_to_switch_off_again():
    arm = arm_at()
    pair = Pair(arm)

    class Dropping(PretendArm):
        def write(self, data: bytes, /) -> int:
            if (data[2], data[4], data[5]) == (1, 0x02, 40) and self.registers[6][40]:
                self.registers[1][40] = 0
            return super().write(data)

    arm.__class__ = Dropping
    pair.step()
    assert pair.follower.state.step == "lining_up"
    assert (1, 40, 0) not in arm.written
    assert {motor for motor, address, value in arm.written if (address, value) == (40, 0)} == {2, 3, 4, 5, 6}
    assert powered(arm) == set()
    assert pair.follower.left_on == set()


def test_looking_at_the_power_adds_nothing_to_a_round():
    class Counting(PretendArm):
        asked: ClassVar[list[tuple[int, int]]] = []

        def write(self, data: bytes, /) -> int:
            self.asked.append((data[2], data[4]))
            return super().write(data)

    pair = Pair(arm_at())
    pair.join()
    pair.arm.__class__ = Counting
    pair.step(shoulder_pan=2300)
    assert Counting.asked == [(motor, does) for motor in SO101_JOINTS.values() for does in (0x02, 0x03)]


def test_a_stop_is_seen_before_the_next_joint_is_read():
    class Counting(PretendArm):
        asked: ClassVar[list[int]] = []

        def write(self, data: bytes, /) -> int:
            self.asked.append(data[2])
            return super().write(data)

    pair = Pair(arm_at())
    pair.join()
    pair.arm.__class__ = Counting
    pair.may_move = lambda: len(Counting.asked) < 2
    pair.step(shoulder_pan=2300)
    assert pair.follower.state.step == "holding"
    assert Counting.asked == [1, 1]


@pytest.mark.parametrize("position", [0, 255, 256, 2048, 4095])
def test_power_and_position_come_from_one_answer(position: int):
    arm = arm_at(shoulder_pan=position)
    bus = MotorBus(arm)
    assert bus.power_and_position(1) == (False, position) == (False, bus.position(1))
    arm.registers[1].update({40: 1, 42: position})
    assert bus.power_and_position(1) == (True, position)


def test_a_motor_that_cannot_answer_for_power_and_position_together_is_never_switched_on():
    class Older(PretendArm):
        def write(self, data: bytes, /) -> int:
            if data[4] == 0x02 and data[2] == 6 and data[6] > 2:
                return len(data)
            return super().write(data)

    arm = arm_at()
    pair = Pair(arm)
    arm.__class__ = Older
    with pytest.raises(MotorSilentError):
        pair.step()
    assert arm.written == []
