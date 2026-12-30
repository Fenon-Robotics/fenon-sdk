"""Finding and following arms: ready, unplugged, silent, busy, unsupported, and which one a person moves."""

import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from fenon._workstation import rig as rig_module
from fenon._workstation.config import WorkstationLimits
from fenon._workstation.motors import SO101_JOINTS, BoardLink
from fenon._workstation.ports import Board, BoardBusyError, BoardForbiddenError
from fenon._workstation.pretend import PretendArm
from fenon._workstation.rig import ArmReading, Rig

LEFT = Board("LEFT", "/dev/left")
RIGHT = Board("RIGHT", "/dev/right")
STILL = dict.fromkeys(SO101_JOINTS.values(), 2048)


class Bench:
    def __init__(self) -> None:
        self.arms: dict[Board, PretendArm | OSError] = {}
        self.opened: list[str] = []

    def add(self, board: Board, *, model: int = 777) -> PretendArm:
        arm = PretendArm(model=model)
        arm.positions = dict(STILL)
        self.arms[board] = arm
        return arm

    def present(self) -> list[Board]:
        return list(self.arms)

    def open(self, board: Board) -> BoardLink:
        self.opened.append(board.id)
        arm = self.arms.get(board, OSError("unplugged"))
        if isinstance(arm, OSError):
            raise arm
        return arm


@pytest.fixture
def bench(monkeypatch: pytest.MonkeyPatch) -> Bench:
    quick = WorkstationLimits(search_period_s=0.01, read_period_s=0.002, moved_window_s=0.2)
    monkeypatch.setattr(rig_module, "WORKSTATION_LIMITS", quick)
    return Bench()


@pytest.fixture
def rig(bench: Bench, tmp_path: Path) -> Iterator[Rig]:
    rig = Rig(bench, calibrations=tmp_path)
    yield rig
    rig.close()


def until(rig: Rig, wanted: Callable[[list[ArmReading]], bool]) -> list[ArmReading]:
    ends = time.monotonic() + 5
    while time.monotonic() < ends:
        if wanted(arms := rig.arms()):
            return arms
        time.sleep(0.002)
    pytest.fail(f"Never happened. Last seen: {rig.arms()}")


def test_an_arm_is_found_and_followed(bench: Bench, rig: Rig):
    arm = bench.add(LEFT)
    arm.gripper_range = (2020, 3520)
    rig.start()
    [found] = until(rig, lambda arms: [a.status for a in arms] == ["ready"])
    assert found.joints == dict.fromkeys(SO101_JOINTS, 2048)
    assert found.gripper_range == (2020, 3520)
    arm.positions = {**STILL, 6: 2900}
    until(rig, lambda arms: arms[0].joints is not None and arms[0].joints["gripper"] == 2900)


def test_only_the_arm_a_person_moves_is_marked(bench: Bench, rig: Rig):
    bench.add(LEFT)
    moving = bench.add(RIGHT)
    rig.start()
    until(rig, lambda arms: [a.status for a in arms] == ["ready", "ready"])
    moving.positions = {**STILL, 1: 2200}
    left, right = until(rig, lambda arms: any(a.moved for a in arms))
    assert (left.moved, right.moved) == (False, True)
    until(rig, lambda arms: not any(a.moved for a in arms))


def test_passing_zero_is_a_small_move(bench: Bench, rig: Rig):
    arm = bench.add(LEFT)
    arm.positions = {**STILL, 5: 4094}
    rig.start()
    until(rig, lambda arms: bool(arms) and arms[0].status == "ready")
    arm.positions = {**STILL, 5: 3}
    [passed] = until(rig, lambda arms: arms[0].joints is not None and arms[0].joints["wrist_roll"] == 3)
    assert not passed.moved


def test_a_silent_motor_never_leaves_an_old_pose_and_the_board_stays_open(bench: Bench, rig: Rig):
    arm = bench.add(LEFT)
    rig.start()
    until(rig, lambda arms: bool(arms) and arms[0].status == "ready")
    arm.silent = {4}
    [lost] = until(rig, lambda arms: arms[0].status == "silent")
    assert lost.joints is None
    arm.silent = set()
    until(rig, lambda arms: arms[0].status == "ready")
    assert bench.opened == ["LEFT"]


def test_an_unplugged_arm_is_closed_and_found_again(bench: Bench, rig: Rig):
    arm = bench.add(LEFT)
    rig.start()
    until(rig, lambda arms: bool(arms) and arms[0].status == "ready")
    arm.unplugged = True
    del bench.arms[LEFT]
    until(rig, lambda arms: arms == [] and arm.closed)
    bench.add(LEFT)
    until(rig, lambda arms: bool(arms) and arms[0].status == "ready")


@pytest.mark.parametrize(
    ("refusal", "status", "used_by"),
    [
        (BoardBusyError("python3.12"), "busy", "python3.12"),
        (BoardForbiddenError("/dev/left"), "forbidden", None),
        (OSError("gone"), "silent", None),
    ],
)
def test_a_board_that_cannot_be_opened_says_why_and_recovers(
    bench: Bench, rig: Rig, refusal: OSError, status: str, used_by: str | None
):
    bench.arms[LEFT] = refusal
    rig.start()
    [refused] = until(rig, lambda arms: bool(arms) and arms[0].status == status)
    assert refused.used_by == used_by
    bench.add(LEFT)
    until(rig, lambda arms: arms[0].status == "ready")


def test_other_motors_are_unsupported(bench: Bench, rig: Rig):
    bench.add(LEFT, model=1284)
    rig.start()
    [arm] = until(rig, lambda arms: bool(arms) and arms[0].status == "unsupported")
    assert arm.joints is None
    assert arm.motor_models == (1284,) * 6


def test_closing_lets_go_of_every_board(bench: Bench, rig: Rig):
    arms = [bench.add(LEFT), bench.add(RIGHT)]
    rig.start()
    until(rig, lambda found: [a.status for a in found] == ["ready", "ready"])
    rig.close()
    assert all(arm.closed for arm in arms)


def step(arms: list[ArmReading]) -> str | None:
    return arms[0].calibration.step if arms and arms[0].calibration else None


def test_an_arm_is_calibrated_while_the_other_stays_live(bench: Bench, rig: Rig):
    arm = bench.add(LEFT)
    other = bench.add(RIGHT)
    rig.start()
    until(rig, lambda arms: [a.status for a in arms] == ["ready", "ready"])
    rig.calibrate("LEFT", "start")
    until(rig, lambda arms: step(arms) == "middle")
    rig.calibrate("LEFT", "set_middle")
    until(rig, lambda arms: step(arms) == "range")
    for end in (1000, 3000):
        arm.positions = {**dict.fromkeys(STILL, end), 5: 2048}
        until(rig, lambda arms, end=end: arms[0].joints is not None and arms[0].joints["gripper"] == end - 1)
    rig.calibrate("LEFT", "save")
    done, live = until(rig, lambda arms: step(arms) == "saved")
    assert done.gripper_range == (999, 2999)
    assert live.status == "ready"
    assert other.written == []
    rig.calibrate("LEFT", "cancel")
    until(rig, lambda arms: arms[0].calibration is None)


def test_a_cancelled_or_lost_calibration_stores_nothing(bench: Bench, rig: Rig):
    arm = bench.add(LEFT)
    rig.start()
    until(rig, lambda arms: bool(arms) and arms[0].status == "ready")
    for end in ("cancel", "silence"):
        rig.calibrate("LEFT", "start")
        rig.calibrate("LEFT", "set_middle")
        until(rig, lambda arms: step(arms) == "range")
        if end == "cancel":
            rig.calibrate("LEFT", "cancel")
        else:
            arm.silent = {3}
            until(rig, lambda arms: arms[0].status == "silent")
            arm.silent = set()
        until(rig, lambda arms: arms[0].status == "ready" and arms[0].calibration is None)
    assert {address for _, address, _ in arm.written} == {40}
