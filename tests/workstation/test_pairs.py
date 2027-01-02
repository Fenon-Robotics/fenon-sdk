"""Two arms on their own threads: who may start a pair, what ends it, and that letting go always works."""

import time
from collections.abc import Callable, Iterator
from pathlib import Path
from threading import Event

import pytest

from fenon._workstation import follow as follow_module
from fenon._workstation import rig as rig_module
from fenon._workstation.config import WorkstationLimits
from fenon._workstation.motors import SO101_JOINTS, BoardLink, MotorBus
from fenon._workstation.ports import Board
from fenon._workstation.pretend import PretendArm
from fenon._workstation.rig import ArmReading, PairReading, Rig

HAND = Board("HAND", "/dev/hand", "HAND")
ROBOT = Board("ROBOT", "/dev/robot", "ROBOT")
STILL = dict.fromkeys(SO101_JOINTS.values(), 2048)


class Bench:
    def __init__(self) -> None:
        self.arms = {HAND: self.arm(), ROBOT: self.arm()}

    def arm(self) -> PretendArm:
        arm = PretendArm()
        for motor in SO101_JOINTS.values():
            arm.registers[motor].update({9: 800, 11: 3300})
        arm.positions = dict(STILL)
        return arm

    def present(self) -> list[Board]:
        return list(self.arms)

    def open(self, board: Board) -> BoardLink:
        if board not in self.arms:
            raise OSError("unplugged")
        return self.arms[board]

    @property
    def hand(self) -> PretendArm:
        return self.arms[HAND]

    @property
    def robot(self) -> PretendArm:
        return self.arms[ROBOT]


def is_on(arm: PretendArm) -> bool:
    return any(arm.registers[motor][40] for motor in SO101_JOINTS.values())


@pytest.fixture
def bench(monkeypatch: pytest.MonkeyPatch) -> Bench:
    quick = WorkstationLimits(
        search_period_s=0.01, read_period_s=0.002, control_period_s=0.004, join_s=0.05, page_word_s=0.4
    )
    monkeypatch.setattr(rig_module, "WORKSTATION_LIMITS", quick)
    monkeypatch.setattr(follow_module, "WORKSTATION_LIMITS", quick)
    return Bench()


@pytest.fixture
def rig(bench: Bench, tmp_path: Path) -> Iterator[Rig]:
    rig = Rig(bench, calibrations=tmp_path)
    rig.start()
    until(rig, lambda: [arm.status for arm in rig.arms()] == ["ready", "ready"])
    yield rig
    rig.close()


def until(rig: Rig, wanted: Callable[[], bool], *, stay: str | None = None) -> None:
    ends = time.monotonic() + 5
    while time.monotonic() < ends:
        if stay:
            rig.follow("HAND", "ROBOT", stay, "stay")
        if wanted():
            return
        time.sleep(0.002)
    pytest.fail(f"Never happened. Last seen: {rig.pairs()} {rig.arms()}")


def pair(rig: Rig) -> PairReading:
    [found] = rig.pairs()
    return found


def step(rig: Rig) -> str | None:
    return next((found.state.step for found in rig.pairs() if found.state), None)


def robot(rig: Rig) -> ArmReading:
    return next(arm for arm in rig.arms() if arm.id == "ROBOT")


def join(rig: Rig, session: str = "one") -> None:
    rig.follow("HAND", "ROBOT", session, "start")
    until(rig, lambda: step(rig) == "following", stay=session)


def test_the_robot_arm_copies_the_hand_and_reports_what_it_was_told(bench: Bench, rig: Rig):
    bench.hand.registers[2][40] = 1
    join(rig)
    assert not is_on(bench.hand)
    bench.hand.positions = {**STILL, 1: 2400}
    until(rig, lambda: bench.robot.registers[1][42] == 2400, stay="one")
    until(rig, lambda: (robot(rig).joints or {}).get("shoulder_pan") == 2400, stay="one")
    sample = rig.sample("ROBOT")
    assert sample is not None
    assert sample.goals["shoulder_pan"] == 2400
    assert robot(rig).motors_on


def test_a_quiet_page_makes_it_hold_and_a_new_session_joins_again(bench: Bench, rig: Rig):
    join(rig)
    until(rig, lambda: step(rig) == "holding")
    found = pair(rig)
    assert found.state is not None
    assert found.state.reason == "page_gone"
    assert is_on(bench.robot)
    rig.follow("HAND", "ROBOT", "one", "stay")
    time.sleep(0.05)
    assert step(rig) == "holding"
    join(rig, "two")


def test_a_page_that_leaves_or_asks_makes_it_hold_at_once(bench: Bench, rig: Rig):
    for session, action, reason in (("one", "leave", "page_gone"), ("two", "hold", "asked")):
        join(rig, session)
        rig.follow("HAND", "ROBOT", session, "hold" if action == "hold" else "leave")
        until(rig, lambda: step(rig) == "holding", stay=session)
        found = pair(rig)
        assert found.state is not None
        assert found.state.reason == reason
        assert is_on(bench.robot)


def test_leaving_before_it_joined_ends_the_session_with_the_motors_off(bench: Bench, rig: Rig):
    bench.hand.positions = {**STILL, 1: 2600}
    rig.follow("HAND", "ROBOT", "one", "start")
    until(rig, lambda: step(rig) == "lining_up", stay="one")
    rig.follow("HAND", "ROBOT", "one", "leave")
    until(rig, lambda: rig.pairs() == [])
    assert not is_on(bench.robot)


def test_an_unplugged_hand_makes_it_hold(bench: Bench, rig: Rig):
    join(rig)
    bench.hand.unplugged = True
    until(rig, lambda: step(rig) == "holding", stay="one")
    found = pair(rig)
    assert found.state is not None
    assert found.state.reason == "leader_lost"


def test_letting_go_works_at_any_moment(bench: Bench, rig: Rig):
    join(rig)
    rig.let_go("ROBOT")
    until(rig, lambda: not is_on(bench.robot) and not robot(rig).motors_on)
    assert rig.pairs() == []


def test_letting_go_of_an_arm_that_stopped_answering_happens_once_it_is_back(bench: Bench, rig: Rig):
    join(rig)
    bench.robot.silent = {3}
    until(rig, lambda: pair(rig).problem == "arm_lost", stay="one")
    rig.let_go("ROBOT")
    bench.robot.silent = set()
    until(rig, lambda: not is_on(bench.robot))


def test_an_arm_left_on_can_be_let_go_without_a_session(bench: Bench, rig: Rig):
    bench.robot.registers[4][40] = 1
    rig.let_go("ROBOT")
    until(rig, lambda: not is_on(bench.robot))


def test_an_uncalibrated_arm_never_starts(bench: Bench, rig: Rig):
    bench.robot.registers[2].update({9: 0, 11: 4095})
    rig.follow("HAND", "ROBOT", "one", "start")
    until(rig, lambda: bool(rig.pairs()) and pair(rig).problem == "not_calibrated", stay="one")
    assert not is_on(bench.robot)


def test_an_arm_cannot_be_calibrated_while_it_follows(bench: Bench, rig: Rig):
    join(rig)
    for arm in ("HAND", "ROBOT"):
        rig.calibrate(arm, "attempt", "start")
    until(rig, lambda: step(rig) == "following", stay="one")
    assert all(arm.calibration is None for arm in rig.arms())


def test_ending_the_program_switches_the_robot_arm_off(bench: Bench, rig: Rig):
    join(rig)
    rig.close()
    assert not is_on(bench.robot)


def test_an_arm_plugged_back_in_is_still_switched_off_at_the_end(bench: Bench, rig: Rig):
    join(rig)
    arm = bench.arms.pop(ROBOT)
    until(rig, lambda: robot(rig).status == "silent")
    bench.arms[ROBOT] = arm
    until(rig, lambda: robot(rig).status == "ready")
    rig.close()
    assert not is_on(arm)


def test_stop_reaches_the_other_motors_when_one_is_silent(bench: Bench, rig: Rig):
    join(rig)
    bench.robot.silent = {3}
    until(rig, lambda: pair(rig).problem == "arm_lost", stay="one")
    rig.let_go("ROBOT")
    others = {1, 2, 4, 5, 6}
    until(rig, lambda: not any(bench.robot.registers[motor][40] for motor in others))
    assert robot(rig).motors_on
    bench.robot.silent = set()
    until(rig, lambda: not is_on(bench.robot) and not robot(rig).motors_on)


def test_stop_pressed_while_unplugged_works_once_it_is_back(bench: Bench, rig: Rig):
    join(rig)
    arm = bench.arms.pop(ROBOT)
    until(rig, lambda: robot(rig).status == "silent" and pair(rig).problem == "arm_lost")
    assert robot(rig).motors_on
    rig.let_go("ROBOT")
    bench.arms[ROBOT] = arm
    until(rig, lambda: robot(rig).status == "ready" and not is_on(arm))
    assert not robot(rig).motors_on


def test_an_arm_plugged_back_in_never_moves_until_a_new_start(bench: Bench, rig: Rig):
    join(rig)
    arm = bench.arms.pop(ROBOT)
    until(rig, lambda: robot(rig).status == "silent", stay="one")
    bench.hand.positions = {**STILL, 1: 2150}
    arm.written.clear()
    bench.arms[ROBOT] = arm
    until(rig, lambda: robot(rig).status == "ready", stay="one")
    for _ in range(30):
        rig.follow("HAND", "ROBOT", "one", "stay")
        time.sleep(0.005)
    assert arm.written == []
    assert pair(rig).problem == "arm_lost"
    join(rig, "two")


def test_an_arm_lost_halfway_through_switching_on_is_switched_off_in_the_end(bench: Bench, rig: Rig):
    arm = bench.robot

    def unplug(motor: int, address: int) -> None:
        if (motor, address) == (2, 40):
            arm.unplugged = True

    arm.before_write = unplug
    rig.follow("HAND", "ROBOT", "one", "start")
    until(rig, lambda: arm.unplugged, stay="one")
    until(rig, lambda: pair(rig).problem == "arm_lost")
    assert is_on(arm)
    arm.before_write, arm.unplugged = None, False
    until(rig, lambda: robot(rig).status == "ready")
    rig.close()
    assert not is_on(arm)
    assert rig.maybe_on() == []


def test_an_arm_that_could_not_be_switched_off_is_named(bench: Bench, rig: Rig):
    join(rig)
    bench.robot.silent = {3}
    until(rig, lambda: pair(rig).problem == "arm_lost", stay="one")
    rig.close()
    assert rig.maybe_on() == ["ROBOT"]


def test_a_start_needs_both_arms_here(bench: Bench, rig: Rig):
    bench.hand.registers[1][40] = 1
    arm = bench.arms.pop(ROBOT)
    until(rig, lambda: [found.id for found in rig.arms()] == ["HAND"])
    rig.follow("HAND", "ROBOT", "one", "start")
    assert rig.pairs() == []
    bench.arms[ROBOT] = arm
    until(rig, lambda: [found.status for found in rig.arms()] == ["ready", "ready"])
    assert bench.hand.registers[1][40] == 1


def test_the_motors_get_their_own_speed_back(bench: Bench, rig: Rig):
    bench.robot.registers[1][46] = 777
    join(rig)
    assert bench.robot.registers[1][46] == WorkstationLimits().motor_ticks_per_s
    rig.let_go("ROBOT")
    until(rig, lambda: not is_on(bench.robot) and bench.robot.registers[1][46] == 777)


def test_a_hand_plugged_back_in_quickly_does_not_carry_on(bench: Bench, rig: Rig):
    join(rig)
    arm = bench.arms.pop(HAND)
    until(rig, lambda: [found.id for found in rig.arms()] == ["ROBOT"], stay="one")
    bench.arms[HAND] = arm
    arm.positions = {**STILL, 1: 2400}
    until(rig, lambda: step(rig) == "holding", stay="one")
    found = pair(rig)
    assert found.state is not None
    assert found.state.reason == "leader_lost"
    assert bench.robot.registers[1][42] == 2048


def test_the_hand_keeps_its_motors_when_the_session_ends_first(bench: Bench, rig: Rig):
    bench.hand.registers[1][40] = 1
    rig.follow("HAND", "ROBOT", "one", "start")
    rig.follow("HAND", "ROBOT", "one", "leave")
    until(rig, lambda: rig.pairs() == [])
    time.sleep(0.05)
    assert bench.hand.registers[1][40] == 1


def test_an_arm_of_another_make_is_never_written_to(bench: Bench, tmp_path: Path):
    bench.arms[ROBOT].model = 1200
    rig = Rig(bench, calibrations=tmp_path)
    rig.start()
    until(rig, lambda: [arm.status for arm in rig.arms()] == ["ready", "unsupported"])
    rig.let_go("ROBOT")
    rig.follow("HAND", "ROBOT", "one", "start")
    time.sleep(0.05)
    rig.close()
    assert bench.robot.written == []


def test_a_second_board_with_the_same_serial_does_not_lose_track_of_an_arm(bench: Bench, rig: Rig):
    join(rig)
    arm = bench.arms.pop(ROBOT)
    renamed = Board("20-1", ROBOT.device, ROBOT.serial)
    bench.arms[renamed] = arm
    until(rig, lambda: any(found.id == "20-1" and found.status == "ready" for found in rig.arms()))
    until(rig, lambda: [found.id for found in rig.arms()] == ["20-1", "HAND"])
    assert rig.maybe_on() == ["20-1"]
    rig.close()
    assert not is_on(arm)


def test_speeds_are_put_back_after_a_cable_failed_halfway(bench: Bench, rig: Rig):
    for motor in SO101_JOINTS.values():
        bench.robot.registers[motor][46] = 777
    join(rig)
    arm = bench.robot

    def unplug(motor: int, address: int) -> None:
        if (motor, address) == (2, 46):
            arm.unplugged = True

    arm.before_write = unplug
    rig.let_go("ROBOT")
    until(rig, lambda: arm.unplugged)
    assert not is_on(arm)
    arm.before_write, arm.unplugged = None, False
    until(rig, lambda: all(arm.registers[motor][46] == 777 for motor in SO101_JOINTS.values()))


def test_an_arm_that_comes_back_just_as_the_program_ends_is_switched_off(bench: Bench, rig: Rig):
    join(rig)
    arm = bench.robot
    arm.unplugged = True
    until(rig, lambda: pair(rig).problem == "arm_lost")
    arm.unplugged = False
    rig.close()
    assert not is_on(arm)
    assert rig.maybe_on() == []


def test_a_failed_start_is_undone_once_the_arm_answers(bench: Bench, rig: Rig):
    arm = bench.robot

    def lose(motor: int, address: int) -> None:
        if (motor, address) == (3, 40):
            arm.silent = {2, 3}

    arm.before_write = lose
    rig.follow("HAND", "ROBOT", "one", "start")
    until(rig, lambda: bool(rig.pairs()) and pair(rig).problem == "arm_lost", stay="one")
    assert arm.registers[2][40] == 1
    arm.before_write, arm.silent = None, set()
    until(rig, lambda: not is_on(arm))


def test_a_hand_whose_cable_flickers_does_not_carry_on(bench: Bench, rig: Rig):
    bench.hand.positions = {**STILL, 1: 2600}
    rig.follow("HAND", "ROBOT", "one", "start")
    until(rig, lambda: step(rig) == "lining_up", stay="one")
    bench.hand.unplugged = True
    until(rig, lambda: [arm.status for arm in rig.arms()] == ["silent", "ready"], stay="one")
    bench.hand.unplugged, bench.hand.positions = False, dict(STILL)
    until(rig, lambda: [arm.status for arm in rig.arms()] == ["ready", "ready"], stay="one")
    for _ in range(20):
        rig.follow("HAND", "ROBOT", "one", "stay")
        time.sleep(0.005)
    assert step(rig) == "lining_up"
    assert not is_on(bench.robot)


def test_an_arm_renamed_just_as_the_program_ends_is_switched_off(bench: Bench, rig: Rig):
    join(rig)
    arm = bench.robot
    arm.unplugged = True
    until(rig, lambda: pair(rig).problem == "arm_lost")
    rig._stop.set()
    del bench.arms[ROBOT]
    bench.arms[Board("20-1", ROBOT.device, ROBOT.serial)] = arm
    arm.unplugged = False
    rig.close()
    assert not is_on(arm)
    assert rig.maybe_on() == []


def test_another_make_behind_the_same_board_is_not_written_to_at_the_end(bench: Bench, rig: Rig):
    join(rig)
    bench.robot.unplugged = True
    until(rig, lambda: pair(rig).problem == "arm_lost")
    other = PretendArm(model=1200)
    other.positions = dict(STILL)
    bench.arms[ROBOT] = other
    rig.close()
    assert other.written == []
    assert rig.maybe_on() == ["ROBOT"]


def test_letting_go_does_not_wait_for_calibration_records(
    bench: Bench, rig: Rig, monkeypatch: pytest.MonkeyPatch
):
    join(rig)
    busy = Event()
    monkeypatch.setattr(rig_module, "unfinished_arms", lambda _: busy.wait(5) and set())
    time.sleep(0.05)
    bench.robot.silent = {3}
    until(rig, lambda: pair(rig).problem == "arm_lost", stay="one")
    rig.let_go("ROBOT")
    bench.robot.silent = set()
    until(rig, lambda: not is_on(bench.robot))
    assert not busy.is_set()
    busy.set()


def test_nothing_starts_while_a_failed_start_is_still_being_undone(bench: Bench, rig: Rig):
    arm = bench.robot

    def fail(motor: int, address: int) -> None:
        arm.write_fault = 32 if (motor, address) == (3, 40) and arm.registers[2][40] else 0
        arm.ignore_next_write = (motor, address) == (2, 40) and arm.registers[2][40] == 1

    arm.before_write = fail
    rig.follow("HAND", "ROBOT", "one", "start")
    until(rig, lambda: bool(rig.pairs()) and pair(rig).problem == "arm_lost", stay="one")
    assert arm.registers[2][40] == 1
    rig.follow("HAND", "ROBOT", "two", "start")
    time.sleep(0.05)
    assert "two" not in [found.session for found in rig.pairs()]
    arm.before_write, arm.write_fault, arm.ignore_next_write = None, 0, False
    until(rig, lambda: not is_on(arm))
    until(rig, lambda: robot(rig).status == "ready" and not robot(rig).motors_on)
    join(rig, "three")
    rig.follow("HAND", "ROBOT", "three", "hold")
    until(rig, lambda: step(rig) == "holding")
    time.sleep(0.05)
    assert all(arm.registers[motor][40] for motor in SO101_JOINTS.values())


def test_letting_go_reaches_an_arm_that_came_back_later_under_another_id(bench: Bench, rig: Rig):
    join(rig)
    arm = bench.arms.pop(ROBOT)
    until(rig, lambda: robot(rig).status == "silent")
    rig.let_go("ROBOT")
    time.sleep(0.1)
    bench.arms[Board("20-1", ROBOT.device, ROBOT.serial)] = arm
    until(rig, lambda: not is_on(arm))
    until(rig, lambda: rig.maybe_on() == [])


def test_an_arm_moved_to_another_socket_and_then_renamed_is_switched_off_at_the_end(bench: Bench, rig: Rig):
    join(rig)
    arm = bench.arms.pop(ROBOT)
    until(rig, lambda: robot(rig).status == "silent")
    moved = Board("ROBOT", "/dev/other", ROBOT.serial)
    bench.arms[moved] = arm
    until(rig, lambda: robot(rig).status == "ready")
    arm.unplugged = True
    until(rig, lambda: robot(rig).status == "silent")
    rig._stop.set()
    del bench.arms[moved]
    bench.arms[Board("20-1", "/dev/other", ROBOT.serial)] = arm
    arm.unplugged = False
    rig.close()
    assert not is_on(arm)


def test_a_slow_disk_never_delays_finding_an_arm_to_let_go(
    bench: Bench, rig: Rig, monkeypatch: pytest.MonkeyPatch
):
    join(rig)
    busy = Event()
    monkeypatch.setattr(rig_module, "unfinished_arms", lambda _: busy.wait(5) and set())
    time.sleep(0.05)
    arm = bench.arms.pop(ROBOT)
    until(rig, lambda: robot(rig).status == "silent")
    rig.let_go("ROBOT")
    bench.arms[Board("ROBOT", "/dev/other", ROBOT.serial)] = arm
    until(rig, lambda: not is_on(arm))
    assert not busy.is_set()
    busy.set()


def test_an_unanswered_let_go_is_named_even_for_an_arm_we_never_switched_on(bench: Bench, rig: Rig):
    bench.robot.registers[4][40] = 1
    bench.robot.silent = {4}
    rig.let_go("ROBOT")
    rig.close()
    assert rig.maybe_on() == ["ROBOT"]


def test_a_new_socket_waits_for_the_old_ones_unfinished_business(bench: Bench, rig: Rig):
    arm, stuck, going = bench.robot, Event(), Event()

    def fail(motor: int, address: int) -> None:
        if (motor, address) == (3, 40) and arm.registers[2][40]:
            stuck.set()
            going.wait(5)
            raise OSError("The board was unplugged.")

    arm.before_write = fail
    rig.follow("HAND", "ROBOT", "one", "start")
    until(rig, stuck.is_set, stay="one")
    del bench.arms[ROBOT]
    bench.arms[Board("ROBOT", "/dev/other", ROBOT.serial)] = arm
    time.sleep(0.1)
    rig.follow("HAND", "ROBOT", "two", "start")
    assert "two" not in [found.session for found in rig.pairs()]
    arm.before_write = None
    going.set()
    until(rig, lambda: not is_on(arm) and robot(rig).status == "ready")


def test_one_of_two_boards_with_the_same_serial_can_change_sockets(bench: Bench, tmp_path: Path):
    hand, arm = bench.hand, bench.robot
    first, second = Board("20-1", "/dev/a", "SAME"), Board("20-2", "/dev/b", "SAME")
    bench.arms = {first: hand, second: arm}
    rig = Rig(bench, calibrations=tmp_path)
    rig.start()
    until(rig, lambda: [found.status for found in rig.arms()] == ["ready", "ready"])
    rig.follow("20-1", "20-2", "one", "start")
    ends = time.monotonic() + 5
    while step(rig) != "following" and time.monotonic() < ends:
        rig.follow("20-1", "20-2", "one", "stay")
        time.sleep(0.002)
    assert step(rig) == "following"
    del bench.arms[second]
    until(rig, lambda: any(found.id == "20-2" and found.status == "silent" for found in rig.arms()))
    rig.let_go("20-2")
    bench.arms[Board("20-3", "/dev/c", "SAME")] = arm
    until(rig, lambda: not is_on(arm))
    until(rig, lambda: rig.maybe_on() == [])
    rig.close()


def test_letting_go_of_a_silent_arm_we_know_is_remembered(bench: Bench, rig: Rig):
    bench.robot.registers[4][40] = 1
    bench.robot.silent = {4}
    until(rig, lambda: robot(rig).status == "silent")
    rig.let_go("ROBOT")
    assert robot(rig).motors_on
    bench.robot.silent = set()
    until(rig, lambda: not is_on(bench.robot))
    until(rig, lambda: rig.maybe_on() == [])


def test_letting_go_by_the_name_an_arm_had_a_moment_ago(bench: Bench, rig: Rig):
    join(rig)
    arm = bench.arms.pop(ROBOT)
    bench.arms[Board("20-1", ROBOT.device, ROBOT.serial)] = arm
    until(rig, lambda: rig.maybe_on() == ["20-1"])
    rig.let_go("ROBOT")
    until(rig, lambda: not is_on(arm))


def test_stopping_reaches_an_arm_the_page_has_not_heard_of_yet(bench: Bench, rig: Rig):
    join(rig)
    rig.stop_all()
    until(rig, lambda: not is_on(bench.robot))
    assert rig.pairs() == []
    bench.hand.registers[2][40] = 1
    bench.hand.silent = {1}
    until(rig, lambda: [arm.status for arm in rig.arms()] == ["silent", "ready"])
    bench.hand.silent = set()
    until(rig, lambda: next(arm for arm in rig.arms() if arm.id == "HAND").motors_on)
    rig.stop_all()
    until(rig, lambda: not is_on(bench.hand))


def test_ending_during_a_start_gives_the_speeds_back(bench: Bench, rig: Rig):
    arm = bench.robot
    arm.registers[2][46] = 100
    waiting, going = Event(), Event()

    def pause(motor: int, address: int) -> None:
        if (motor, address) == (6, 46) and not waiting.is_set():
            waiting.set()
            going.wait(5)

    arm.before_write = pause
    rig.follow("HAND", "ROBOT", "one", "start")
    until(rig, waiting.is_set, stay="one")
    rig._stop.set()
    going.set()
    rig.close()
    assert not is_on(arm)
    assert [arm.registers[motor][46] for motor in SO101_JOINTS.values()] == [0, 100, 0, 0, 0, 0]


def test_an_old_name_never_leads_to_the_twin_that_took_its_socket(bench: Bench, tmp_path: Path):
    hand, arm = bench.hand, bench.robot
    bench.arms = {Board("SAME", "/dev/b", "SAME"): arm}
    rig = Rig(bench, calibrations=tmp_path)
    rig.start()

    def is_ready(*names: str) -> bool:
        return names == tuple(found.id for found in rig.arms() if found.status == "ready")

    until(rig, lambda: is_ready("SAME"))
    for board in (Board("20-1", "/dev/b", "SAME"), Board("20-3", "/dev/c", "SAME")):
        bench.arms = {board: arm}
        until(rig, lambda board=board: is_ready(board.id))
    bench.arms[Board("20-1", "/dev/b", "SAME")] = hand
    until(rig, lambda: is_ready("20-1", "20-3"))
    hand.registers[2][40] = arm.registers[2][40] = 1
    rig.let_go("SAME")
    until(rig, lambda: not is_on(arm))
    assert is_on(hand)
    rig.close()


@pytest.mark.parametrize("ending", ["stop", "exit"])
def test_a_joint_that_will_not_switch_off_keeps_its_speed_limit(bench: Bench, rig: Rig, ending: str):
    arm, limit = bench.robot, WorkstationLimits().motor_ticks_per_s

    def refuse(motor: int, address: int) -> None:
        tries_off = address == 40 and arm.registers[motor][40] == 1
        arm.ignore_next_write = motor == 1 and tries_off
        if (motor, address) == (3, 40):
            rig.follow("HAND", "ROBOT", "one", "hold")

    arm.before_write = refuse
    rig.follow("HAND", "ROBOT", "one", "start")
    until(rig, lambda: arm.registers[1][40] == 1, stay="one")
    until(rig, lambda: arm.registers[2][40] == 0 and bool(rig.maybe_on()))
    if ending == "exit":
        rig.close()
        assert rig.maybe_on() == ["ROBOT"]
    else:
        rig.stop_all()
        time.sleep(0.1)
    assert arm.registers[1][40] == 1
    assert arm.registers[1][46] == limit
    if ending == "stop":
        arm.before_write, arm.ignore_next_write = None, False
        until(rig, lambda: not is_on(arm) and arm.registers[1][46] == 0)


def test_stopping_reaches_an_arm_that_was_on_before_it_went_silent(bench: Bench, tmp_path: Path):
    bench.hand.registers[2][40] = 1
    rig = Rig(bench, calibrations=tmp_path)
    rig.start()
    until(rig, lambda: [arm.motors_on for arm in rig.arms()] == [True, False])
    bench.hand.silent = {5}
    until(rig, lambda: rig.arms()[0].status == "silent")
    assert rig.arms()[0].motors_on
    rig.stop_all()
    bench.hand.silent = set()
    until(rig, lambda: not is_on(bench.hand))
    until(rig, lambda: [arm.motors_on for arm in rig.arms()] == [False, False])
    rig.close()


def test_ending_leaves_an_arm_alone_that_was_on_before(bench: Bench, tmp_path: Path):
    bench.hand.registers[2][40] = 1
    rig = Rig(bench, calibrations=tmp_path)
    rig.start()
    until(rig, lambda: [arm.motors_on for arm in rig.arms()] == [True, False])
    rig.close()
    assert bench.hand.registers[2][40] == 1
    assert rig.maybe_on() == ["HAND"]


def test_an_arm_that_was_on_is_remembered_from_the_first_motor_that_says_so(bench: Bench, tmp_path: Path):
    was_seen = Event()

    class FlickeringArm(PretendArm):
        def write(self, data: bytes, /) -> int:
            motor, address = data[2], data[5]
            if (motor, address) == (4, 40):
                was_seen.set()
            is_lost = (motor, address) == (2, 40) or (was_seen.is_set() and address == 56)
            return len(data) if is_lost else super().write(data)

    bench.arms[HAND] = FlickeringArm()
    bench.hand.registers[4][40] = 1
    rig = Rig(bench, calibrations=tmp_path)
    rig.start()
    until(rig, lambda: [arm.status for arm in rig.arms()] == ["silent", "ready"])
    hand = rig.arms()[0]
    assert hand.motors_on
    assert hand.stays_on
    rig.close()
    assert rig.maybe_on() == ["HAND"]


def test_a_hand_let_go_for_a_session_no_longer_counts_as_on(bench: Bench, tmp_path: Path):
    bench.hand.registers[2].update({40: 1, 42: 2048})
    rig = Rig(bench, calibrations=tmp_path)
    rig.start()
    until(rig, lambda: [arm.status for arm in rig.arms()] == ["ready", "ready"])
    assert rig.arms()[0].motors_on
    join(rig)
    until(rig, lambda: not rig.arms()[0].motors_on, stay="one")
    rig.close()
    assert rig.maybe_on() == []


@pytest.mark.parametrize("is_known", [False, True])
def test_an_arm_that_was_on_before_is_never_started_or_written_to(
    bench: Bench, tmp_path: Path, is_known: bool
):
    arm = bench.robot
    if is_known:
        arm.registers[1].update({40: 1, 42: 2048})
    rig = Rig(bench, calibrations=tmp_path)
    rig.start()
    until(rig, lambda: [arm.status for arm in rig.arms()] == ["ready", "ready"])
    arm.registers[1].update({40: 1, 42: 2048})
    rig.follow("HAND", "ROBOT", "one", "start")
    until(rig, lambda: rig.pairs() == [] and robot(rig).stays_on, stay="one")
    time.sleep(0.05)
    rig.close()
    assert arm.written == []
    assert rig.maybe_on() == ["ROBOT"]


def test_an_arm_that_went_off_by_itself_no_longer_counts_as_on(bench: Bench, tmp_path: Path):
    bench.hand.registers[2][40] = 1
    rig = Rig(bench, calibrations=tmp_path)
    rig.start()
    until(rig, lambda: rig.arms() != [] and rig.arms()[0].motors_on)
    bench.hand.registers[2][40] = 0
    until(rig, lambda: not rig.arms()[0].motors_on)
    rig.close()
    assert rig.maybe_on() == []


@pytest.mark.parametrize("lost_while", ["apart", "switching on"])
def test_a_camera_lost_before_the_motors_are_on_ends_the_start_for_good(
    bench: Bench, rig: Rig, lost_while: str
):
    has_picture = Event()
    has_picture.set()
    arm = bench.robot

    def lose(motor: int, address: int) -> None:
        if (motor, address) == (3, 40) and lost_while == "switching on":
            has_picture.clear()

    arm.before_write = lose
    if lost_while == "apart":
        bench.hand.positions = {**STILL, 1: 2600}
    rig.follow("HAND", "ROBOT", "one", "start", has_picture.is_set)
    if lost_while == "apart":
        until(rig, lambda: step(rig) == "lining_up", stay="one")
        has_picture.clear()
    until(rig, lambda: rig.pairs() == [] and not has_picture.is_set() and not is_on(arm), stay="one")
    arm.before_write = None
    bench.hand.positions = dict(STILL)
    has_picture.set()
    until(rig, lambda: rig.maybe_on() == [], stay="one")
    written = [write for write in arm.written if write[1:] == (40, 1)]
    ends = time.monotonic() + 0.3
    while time.monotonic() < ends:
        rig.follow("HAND", "ROBOT", "one", "stay")
        time.sleep(0.002)
    assert [write for write in arm.written if write[1:] == (40, 1)] == written
    assert not is_on(arm)
    join(rig, "two")


def test_a_picture_lost_for_an_instant_while_switching_on_still_ends_the_start(bench: Bench, rig: Rig):
    answers: list[bool] = []
    arm = bench.robot

    def has_picture() -> bool:
        answers.append(not (arm.registers[2][40] and False not in answers))
        return answers[-1]

    rig.follow("HAND", "ROBOT", "one", "start", has_picture)
    until(rig, lambda: rig.pairs() == [], stay="one")
    assert False in answers
    time.sleep(0.1)
    assert not is_on(arm)


def test_a_camera_lost_once_it_copies_does_not_stop_it(bench: Bench, rig: Rig):
    has_picture = Event()
    has_picture.set()
    rig.follow("HAND", "ROBOT", "one", "start", has_picture.is_set)
    until(rig, lambda: step(rig) == "following", stay="one")
    has_picture.clear()
    time.sleep(0.05)
    assert step(rig) == "following"


def test_an_arm_something_else_switches_on_while_it_lines_up_is_not_taken_over(bench: Bench, rig: Rig):
    bench.hand.positions = {**STILL, 1: 2600}
    rig.follow("HAND", "ROBOT", "one", "start")
    until(rig, lambda: step(rig) == "lining_up", stay="one")
    bench.robot.registers[4].update({40: 1, 42: 2048})
    bench.hand.positions = dict(STILL)
    until(rig, lambda: rig.pairs() == [] and robot(rig).stays_on, stay="one")
    rig.close()
    assert bench.robot.registers[4][40] == 1
    assert bench.robot.written == []
    assert rig.maybe_on() == ["ROBOT"]


def test_only_our_own_joints_are_switched_off_at_the_end(bench: Bench, rig: Rig):
    join(rig)
    rig.follow("HAND", "ROBOT", "one", "hold")
    until(rig, lambda: step(rig) == "holding")
    bench.hand.positions = {**STILL, 1: 2600}
    rig.follow("HAND", "ROBOT", "two", "start")
    until(rig, lambda: step(rig) == "lining_up", stay="two")
    bench.robot.positions = dict(STILL)
    bench.robot.registers[4][40] = 0
    ends = time.monotonic() + 0.1
    until(rig, lambda: time.monotonic() > ends, stay="two")
    bench.robot.registers[4].update({40: 1, 42: 2000})
    until(rig, lambda: rig.pairs() == [] and robot(rig).stays_on, stay="two")
    rig.follow("HAND", "ROBOT", "three", "start")
    assert rig.pairs() == []
    rig.close()
    assert [motor for motor in STILL if bench.robot.registers[motor][40]] == [4]
    assert bench.robot.registers[4][42] == 2000
    assert rig.maybe_on() == ["ROBOT"]


def test_stop_arms_switches_off_joints_that_are_not_ours_too(bench: Bench, rig: Rig):
    join(rig)
    rig.follow("HAND", "ROBOT", "one", "hold")
    until(rig, lambda: step(rig) == "holding")
    bench.robot.registers[4][40] = 0
    time.sleep(0.1)
    bench.robot.registers[4][40] = 1
    until(rig, lambda: robot(rig).stays_on)
    rig.stop_all()
    until(rig, lambda: not is_on(bench.robot) and rig.maybe_on() == [])
    join(rig, "two")


def test_the_arm_in_hand_is_left_alone_once_the_start_is_called_off(bench: Bench, rig: Rig):
    has_picture = Event()
    has_picture.set()
    for motor in (2, 5):
        bench.hand.registers[motor][40] = 1

    def lose(motor: int, address: int) -> None:
        if (motor, address) == (2, 40):
            has_picture.clear()
            ends = time.monotonic() + 2
            while rig.pairs() and time.monotonic() < ends:
                time.sleep(0.002)

    bench.hand.before_write = lose
    rig.follow("HAND", "ROBOT", "one", "start", has_picture.is_set)
    until(rig, lambda: rig.pairs() == [], stay="one")
    time.sleep(0.05)
    assert bench.hand.registers[5][40] == 1


def test_a_joint_confirmed_off_before_the_cable_failed_is_not_switched_off_again(bench: Bench, rig: Rig):
    join(rig)
    arm, came_back = bench.robot, Event()

    def unplug(motor: int, address: int) -> None:
        if (motor, address) == (2, 40) and not came_back.is_set():
            came_back.set()
            arm.registers[1][40] = 1
            raise OSError("The board was unplugged.")

    arm.before_write = unplug
    rig.close()
    assert came_back.is_set()
    assert [motor for motor in STILL if arm.registers[motor][40]] == [1]
    assert rig.maybe_on() == ["ROBOT"]


def test_an_arm_that_lost_its_power_while_lining_up_is_not_called_someone_elses(bench: Bench, rig: Rig):
    join(rig)
    rig.follow("HAND", "ROBOT", "one", "hold")
    until(rig, lambda: step(rig) == "holding")
    bench.hand.positions = {**STILL, 1: 2600}
    rig.follow("HAND", "ROBOT", "two", "start")
    until(rig, lambda: step(rig) == "lining_up", stay="two")
    for motor in STILL:
        bench.robot.registers[motor][40] = 0
    until(rig, lambda: not robot(rig).motors_on, stay="two")
    assert not robot(rig).stays_on
    assert step(rig) == "lining_up"


def test_an_arm_switched_on_by_something_else_while_idle_is_noticed(bench: Bench, rig: Rig):
    bench.robot.registers[4][40] = 1
    until(rig, lambda: robot(rig).stays_on)


def test_stopping_does_not_wait_for_a_look_at_every_joint(bench: Bench, rig: Rig):
    join(rig)
    arm = bench.robot
    looks: list[int] = []

    class Counting(PretendArm):
        def write(self, data: bytes, /) -> int:
            if stopped.is_set() and (data[4], data[5]) == (0x02, 40):
                looks.append(data[2])
            elif stopped.is_set() and (data[4], data[5]) == (0x03, 40):
                looks.append(0)
            return super().write(data)

    stopped = Event()
    arm.__class__ = Counting
    stopped.set()
    rig.stop_all()
    until(rig, lambda: not is_on(arm))
    assert 0 in looks[:2]


def test_a_joint_without_power_ends_the_copying_and_can_be_let_go(bench: Bench, rig: Rig):
    join(rig)
    bench.robot.registers[3][40] = 0
    until(rig, lambda: pair(rig).problem == "arm_lost", stay="one")
    held = {motor: bench.robot.registers[motor][42] for motor in STILL}
    bench.hand.positions = {**STILL, 1: 2400}
    time.sleep(0.05)
    assert {motor: bench.robot.registers[motor][42] for motor in STILL} == held
    until(rig, lambda: robot(rig).status == "ready" and bool(robot(rig).motors_on))
    rig.let_go("ROBOT")
    until(rig, lambda: not is_on(bench.robot))


@pytest.mark.parametrize("misses", [1, 2])
def test_an_idle_arm_is_only_silent_once_its_power_is_missed_twice(bench: Bench, rig: Rig, misses: int):
    attempts = WorkstationLimits().read_attempts * misses
    seen: list[str] = []
    report = rig._report

    def watched(reader: rig_module._Reader, reading: ArmReading, *extra: ArmReading) -> None:
        if reading.id == "ROBOT":
            seen.append(reading.status)
        report(reader, reading, *extra)

    class Missing(PretendArm):
        left = attempts

        def write(self, data: bytes, /) -> int:
            if (data[2], data[4], data[5]) == (3, 0x02, 40) and self.left:
                self.left -= 1
                return len(data)
            return super().write(data)

    rig._report = watched
    bench.robot.__class__ = Missing
    until(rig, lambda: getattr(bench.robot, "left", 1) == 0)
    seen_by_now = len(seen)
    until(rig, lambda: len(seen) > seen_by_now + 3)
    assert ("silent" in seen) == (misses == 2)


def test_an_arm_switched_on_just_as_its_power_is_missed_is_never_said_to_be_off(bench: Bench, rig: Rig):
    arm = bench.robot
    said: list[bool] = []
    report = rig._report

    def watched(reader: rig_module._Reader, reading: ArmReading, *extra: ArmReading) -> None:
        report(reader, reading, *extra)
        if reading.id == "ROBOT" and reading.status == "ready" and arm.registers[3][40]:
            said.append(reading.motors_on)

    class Missing(PretendArm):
        left = WorkstationLimits().read_attempts

        def write(self, data: bytes, /) -> int:
            if (data[2], data[4], data[5]) == (3, 0x02, 40) and self.left:
                self.left -= 1
                self.registers[3][40] = 1
                return len(data)
            return super().write(data)

    rig._report = watched
    arm.__class__ = Missing
    until(rig, lambda: len(said) > 3)
    assert all(said)
    rig.stop_all()
    until(rig, lambda: not is_on(arm))


@pytest.mark.parametrize("at", ["first", "last"])
def test_a_stop_during_a_look_at_the_power_is_never_lost(bench: Bench, rig: Rig, at: str):
    arm = bench.robot
    last = 1 if at == "first" else 6

    class Meddled(PretendArm):
        is_done = False

        def read(self, size: int = 1, /) -> bytes:
            reply = super().read(size)
            if size == 7 and len(reply) == 7 and reply[2] == last and not self.is_done:
                self.is_done = True
                self.registers[1][40] = 1
                rig.stop_all()
            return reply

    arm.__class__ = Meddled
    until(rig, lambda: getattr(arm, "is_done", False))
    until(rig, lambda: not is_on(arm) and (1, 40, 0) in arm.written)


def test_stop_arms_reaches_an_arm_that_came_on_since_the_last_look(bench: Bench, rig: Rig):
    for arm in (bench.hand, bench.robot):
        arm.registers[2][40] = 1
    rig.stop_all()
    until(rig, lambda: not is_on(bench.hand) and not is_on(bench.robot))
    until(rig, lambda: rig.maybe_on() == [])


def test_a_stop_goes_before_the_rest_of_the_readings(bench: Bench, rig: Rig):
    arm = bench.robot
    after: list[tuple[int, int]] = []

    class Counting(PretendArm):
        is_stopped = False

        def write(self, data: bytes, /) -> int:
            if self.is_stopped:
                after.append((data[4], data[5]))
            sent = super().write(data)
            if (data[2], data[4], data[5]) == (1, 0x02, 56) and not self.is_stopped:
                self.is_stopped = True
                rig.stop_all()
            return sent

    arm.__class__ = Counting
    until(rig, lambda: (1, 40, 0) in arm.written)
    assert (0x02, 56) not in after[: after.index((0x03, 40))]


def test_a_moving_pretend_arm_answers_with_one_position():
    arm = PretendArm()
    seen = iter([255, 256])
    arm._reported = lambda motor: next(seen)
    assert MotorBus(arm).power_and_position(1) == (False, 255)


def test_a_stop_still_waiting_for_a_silent_motor_keeps_reporting_the_arm(bench: Bench, rig: Rig):
    join(rig)
    bench.robot.silent = {3}
    rig.stop_all()
    until(rig, lambda: robot(rig).status == "silent" and bool(robot(rig).motors_on))
    bench.robot.silent = set()
    until(rig, lambda: robot(rig).status == "ready" and not is_on(bench.robot) and rig.maybe_on() == [])


def test_a_second_stop_while_the_first_is_carried_out_is_carried_out_too(bench: Bench, rig: Rig):
    arm = bench.robot

    class Meddled(PretendArm):
        is_done = False

        def write(self, data: bytes, /) -> int:
            if (data[2], data[4], data[5]) == (4, 0x03, 40) and not self.is_done:
                self.is_done = True
                self.registers[1][40] = 1
                rig.stop_all()
            return super().write(data)

    arm.__class__ = Meddled
    rig.stop_all()
    until(rig, lambda: getattr(arm, "is_done", False))
    until(rig, lambda: not is_on(arm) and rig.maybe_on() == [])


def test_stop_arms_reaches_an_arm_that_is_not_answering_right_now(bench: Bench, rig: Rig):
    bench.robot.silent = set(SO101_JOINTS.values())
    until(rig, lambda: robot(rig).status == "silent")
    bench.robot.registers[2][40] = 1
    rig.stop_all()
    bench.robot.silent = set()
    until(rig, lambda: not is_on(bench.robot) and rig.maybe_on() == [])


def test_stop_arms_reaches_an_arm_that_is_being_calibrated(bench: Bench, rig: Rig):
    rig.calibrate("ROBOT", "attempt", "start")
    until(rig, lambda: (state := robot(rig).calibration) is not None and state.step == "middle")
    bench.robot.registers[2][40] = 1
    rig.stop_all()
    until(rig, lambda: not is_on(bench.robot))
    found = robot(rig).calibration
    assert found is not None
    assert found.step == "middle"


def test_a_stop_during_the_look_at_the_power_goes_before_the_positions(bench: Bench, rig: Rig):
    arm = bench.robot
    after: list[tuple[int, int]] = []

    class Counting(PretendArm):
        is_stopped = False

        def write(self, data: bytes, /) -> int:
            if self.is_stopped:
                after.append((data[4], data[5]))
            sent = super().write(data)
            if (data[2], data[4], data[5]) == (6, 0x02, 40) and not self.is_stopped:
                self.is_stopped = True
                rig.stop_all()
            return sent

    arm.__class__ = Counting
    until(rig, lambda: (1, 40, 0) in arm.written)
    assert (0x02, 56) not in after[: after.index((0x03, 40))]


def test_speeds_are_not_put_back_on_a_joint_that_has_power(bench: Bench, rig: Rig):
    for motor in STILL:
        bench.robot.registers[motor].update({41: 20, 46: 700})
    join(rig)
    arm = bench.robot

    class Meddled(PretendArm):
        is_done = False

        def write(self, data: bytes, /) -> int:
            if (data[2], data[4], data[5]) == (6, 0x03, 40) and not self.is_done:
                self.is_done = True
                self.registers[1][40] = 1
            return super().write(data)

    arm.__class__ = Meddled
    arm.written.clear()
    rig.let_go("ROBOT")
    until(rig, lambda: getattr(arm, "is_done", False) and robot(rig).stays_on)
    assert not [address for _, address, _ in arm.written if address in (41, 46)]
    rig.stop_all()
    until(rig, lambda: [arm.registers[motor][46] for motor in STILL] == [700] * 6)
    assert not is_on(arm)
