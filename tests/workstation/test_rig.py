"""Finding and following arms: ready, unplugged, silent, busy, unsupported, and which one a person moves."""

import time
from collections.abc import Callable, Iterator
from pathlib import Path
from threading import Event, Thread

import pytest

from fenon._workstation import rig as rig_module
from fenon._workstation.calibration import unfinished_arms
from fenon._workstation.config import WorkstationLimits
from fenon._workstation.motors import SO101_JOINTS, BoardLink
from fenon._workstation.ports import Board, BoardBusyError, BoardForbiddenError
from fenon._workstation.pretend import PretendArm
from fenon._workstation.rig import ArmReading, Rig

LEFT = Board("LEFT", "/dev/left", "LEFT")
RIGHT = Board("RIGHT", "/dev/right", "RIGHT")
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


ONE, TWO = "attempt-one", "attempt-two"


def measure(arm: PretendArm, rig: Rig, attempt: str = ONE) -> None:
    until(rig, lambda arms: bool(arms) and arms[0].status == "ready")
    rig.calibrate("LEFT", attempt, "start")
    until(rig, lambda arms: step(arms) == "middle")
    rig.calibrate("LEFT", attempt, "set_middle")
    until(rig, lambda arms: step(arms) == "range")
    for end in (1700, 1000, 1700, 2400, 3000, 2400, 2048):
        arm.positions = {**dict.fromkeys(STILL, end), 5: 2048}
        until(rig, lambda arms, end=end: arms[0].joints is not None and arms[0].joints["gripper"] == end - 1)


def test_an_arm_is_calibrated_while_the_other_stays_live(bench: Bench, rig: Rig):
    arm = bench.add(LEFT)
    other = bench.add(RIGHT)
    rig.start()
    measure(arm, rig)
    rig.calibrate("LEFT", ONE, "save")
    until(rig, lambda arms: step(arms) == "saved")
    done, live = until(rig, lambda arms: arms[0].gripper_range is not None)
    assert done.gripper_range == (999, 2999)
    assert live.status == "ready"
    assert other.written == []
    rig.calibrate("LEFT", TWO, "cancel")
    assert step(rig.arms()) == "saved"
    rig.calibrate("LEFT", ONE, "cancel")
    until(rig, lambda arms: arms[0].calibration is None)


def test_a_cancelled_or_lost_calibration_stores_nothing(bench: Bench, rig: Rig):
    arm = bench.add(LEFT)
    rig.start()
    measure(arm, rig)
    rig.calibrate("LEFT", ONE, "cancel")
    until(rig, lambda arms: arms[0].calibration is None)
    measure(arm, rig, TWO)
    arm.silent = {3}
    until(rig, lambda arms: arms[0].status == "silent")
    arm.silent = set()
    until(rig, lambda arms: arms[0].status == "ready" and arms[0].calibration is None)
    assert {(address, value) for _, address, value in arm.written} == {(40, 0)}


def test_only_the_attempt_that_started_can_steer(bench: Bench, rig: Rig):
    arm = bench.add(LEFT)
    rig.start()
    measure(arm, rig)
    for action in ("start", "save", "cancel"):
        rig.calibrate("LEFT", TWO, action)
    time.sleep(0.05)
    [reading] = rig.arms()
    assert reading.calibration is not None
    assert (reading.calibration.attempt, reading.calibration.step) == (ONE, "range")
    assert {address for _, address, _ in arm.written} == {40}


def test_cancelling_beats_a_save_still_in_the_queue(bench: Bench, rig: Rig):
    arm = bench.add(LEFT)
    rig.start()
    for _ in range(20):
        measure(arm, rig)
        rig.calibrate("LEFT", ONE, "save")
        rig.calibrate("LEFT", ONE, "cancel")
        until(rig, lambda arms: arms[0].calibration is None)
    stored = arm.registers[6]
    assert (stored[9], stored[11]) in {(1748, 2348), (999, 2999)}
    assert {arm.registers[motor][55] for motor in arm.registers} == {1}


def test_closing_waits_for_a_save_to_end(bench: Bench, rig: Rig, monkeypatch: pytest.MonkeyPatch):
    arm = bench.add(LEFT)
    rig.start()
    measure(arm, rig)
    quick = WorkstationLimits(stop_timeout_s=0.01, search_period_s=0.01, read_period_s=0.002)
    monkeypatch.setattr(rig_module, "WORKSTATION_LIMITS", quick)
    writing = Event()

    def slowly(motor: int, address: int) -> None:
        if address == 31:
            writing.set()
            time.sleep(0.02)

    arm.before_write = slowly
    rig.calibrate("LEFT", ONE, "save")
    assert writing.wait(5)
    rig.close()
    assert [(arm.registers[m][9], arm.registers[m][55]) for m in (1, 6)] == [(999, 1), (999, 1)]


def test_an_unfinished_save_is_shown_until_the_arm_is_whole(bench: Bench, rig: Rig, tmp_path: Path):
    arm = bench.add(LEFT)
    rig.start()
    measure(arm, rig)

    def pull(motor: int, address: int) -> None:
        if motor == 4 and address == 11:
            arm.unplugged = True
            del bench.arms[LEFT]

    arm.before_write = pull
    rig.calibrate("LEFT", ONE, "save")
    until(rig, lambda arms: step(arms) == "unfinished")
    until(rig, lambda arms: arms[0].status == "silent")
    [gone] = rig.arms()
    assert (gone.unfinished, step([gone])) == (True, "unfinished")
    rig.calibrate("LEFT", ONE, "cancel")
    [gone] = rig.arms()
    assert (gone.unfinished, gone.calibration) == (True, None)
    rig.close()

    arm.before_write, arm.unplugged = None, False
    bench.arms[LEFT] = arm
    later = Rig(bench, calibrations=tmp_path)
    later.start()
    [found] = until(later, lambda arms: bool(arms) and arms[0].status == "ready")
    assert (found.unfinished, found.gripper_range) == (True, None)
    later.calibrate("LEFT", TWO, "start")
    until(later, lambda arms: step(arms) == "middle")
    later.calibrate("LEFT", TWO, "cancel")
    until(later, lambda arms: arms[0].calibration is None and arms[0].unfinished)
    measure(arm, later, "attempt-three")
    later.calibrate("LEFT", "attempt-three", "save")
    until(later, lambda arms: step(arms) == "saved" and not arms[0].unfinished)
    later.close()


def test_an_outcome_waits_for_its_page_before_another_attempt(bench: Bench, rig: Rig):
    arm = bench.add(LEFT)
    rig.start()
    measure(arm, rig)
    rig.calibrate("LEFT", ONE, "save")
    until(rig, lambda arms: step(arms) == "saved")
    rig.calibrate("LEFT", TWO, "start")
    time.sleep(0.05)
    assert step(rig.arms()) == "saved"
    rig.calibrate("LEFT", ONE, "cancel")
    until(rig, lambda arms: arms[0].calibration is None)
    rig.calibrate("LEFT", TWO, "start")
    until(rig, lambda arms: step(arms) == "middle")


def test_closing_waits_for_an_arm_that_left_while_saving(bench: Bench, rig: Rig):
    arm = bench.add(LEFT)
    rig.start()
    measure(arm, rig)
    writing = Event()

    def slowly(motor: int, address: int) -> None:
        if address == 31:
            bench.arms.pop(LEFT, None)
            writing.set()
            time.sleep(0.02)

    arm.before_write = slowly
    rig.calibrate("LEFT", ONE, "save")
    assert writing.wait(5)
    until(rig, lambda arms: arms[0].status == "silent" and step(arms) == "saving")
    rig.close()
    assert [(arm.registers[m][9], arm.registers[m][55]) for m in (1, 6)] == [(999, 1), (999, 1)]


def test_a_board_that_cannot_be_known_again_is_not_calibrated(bench: Bench, rig: Rig):
    bench.add(Board("1-1", "/dev/twin", "0"))
    rig.start()
    [twin] = until(rig, lambda arms: bool(arms) and arms[0].status == "ready")
    assert not twin.can_calibrate
    rig.calibrate("1-1", ONE, "start")
    time.sleep(0.05)
    assert rig.arms()[0].calibration is None


def test_saving_is_said_while_it_lasts(bench: Bench, rig: Rig):
    arm = bench.add(LEFT)
    rig.start()
    measure(arm, rig)
    arm.before_write = lambda motor, address: time.sleep(0.005)
    rig.calibrate("LEFT", ONE, "save")
    until(rig, lambda arms: step(arms) == "saving")
    until(rig, lambda arms: step(arms) == "saved")


def test_cancelling_before_the_arm_is_reached_leaves_its_motors_alone(bench: Bench, rig: Rig):
    arm = bench.add(LEFT)
    rig.start()
    until(rig, lambda arms: bool(arms) and arms[0].can_calibrate)
    for n in range(50):
        rig.calibrate("LEFT", f"attempt-{n}", "start")
        rig.calibrate("LEFT", f"attempt-{n}", "cancel")
        time.sleep(0.004)
    assert arm.written == []


def test_an_arm_pulled_while_saving_can_be_calibrated_when_it_is_back(bench: Bench, rig: Rig):
    arm = bench.add(LEFT)
    rig.start()
    measure(arm, rig)
    writing = Event()

    def slowly(motor: int, address: int) -> None:
        if address == 31:
            bench.arms.pop(LEFT, None)
            writing.set()
            time.sleep(0.02)

    arm.before_write = slowly
    rig.calibrate("LEFT", ONE, "save")
    assert writing.wait(5)
    until(rig, lambda arms: arms[0].status == "silent")
    rig.calibrate("LEFT", ONE, "cancel")
    time.sleep(0.6)
    arm.before_write = None
    bench.arms[LEFT] = arm
    until(rig, lambda arms: bool(arms) and arms[0].can_calibrate)
    rig.calibrate("LEFT", TWO, "start")
    until(rig, lambda arms: step(arms) == "middle")


def test_a_pending_save_shows_on_a_silent_arm_and_never_on_a_twin(bench: Bench, rig: Rig, tmp_path: Path):
    (tmp_path / "pending").mkdir()
    (tmp_path / "pending" / "LEFT.json").write_text("{}")
    arm = bench.add(LEFT)
    arm.silent = {3}
    rig.start()
    [silent] = until(rig, lambda arms: bool(arms) and arms[0].status == "silent")
    assert silent.unfinished
    bench.arms = {Board("1-1", "/dev/left-again", "LEFT"): arm}
    twin, record = until(rig, lambda arms: [reading.id for reading in arms] == ["1-1", "LEFT"])
    assert (twin.unfinished, record.unfinished) == (False, True)


@pytest.mark.parametrize("stopped_at", range(1, 7))
def test_cancelling_while_the_motors_go_off_stops_at_the_one_in_hand(bench: Bench, rig: Rig, stopped_at: int):
    arm = bench.add(LEFT)
    rig.start()
    until(rig, lambda arms: bool(arms) and arms[0].can_calibrate)

    def cancel(motor: int, address: int) -> None:
        if motor == stopped_at:
            rig.calibrate("LEFT", ONE, "cancel")

    arm.before_write = cancel
    rig.calibrate("LEFT", ONE, "start")
    until(rig, lambda arms: len(arm.written) == stopped_at)
    time.sleep(0.05)
    assert [motor for motor, _, _ in arm.written] == list(range(1, stopped_at + 1))
    assert rig.arms()[0].calibration is None


def test_an_arm_back_before_its_save_ends_still_has_one_attempt(bench: Bench, rig: Rig):
    arm = bench.add(LEFT)
    rig.start()
    measure(arm, rig)
    writing, go_on = Event(), Event()

    def hold(motor: int, address: int) -> None:
        if address == 31 and not writing.is_set():
            writing.set()
            go_on.wait(5)

    arm.before_write = hold
    rig.calibrate("LEFT", ONE, "save")
    assert writing.wait(5)
    twin = PretendArm()
    twin.positions = dict(STILL)
    bench.arms = {Board("LEFT", "/dev/left-again", "LEFT"): twin}
    until(rig, lambda arms: arms[0].device == "/dev/left-again")
    time.sleep(0.05)
    assert rig.arms()[0].status == "looking"
    assert step(rig.arms()) == "saving"
    rig.calibrate("LEFT", TWO, "start")
    go_on.set()
    until(rig, lambda arms: step(arms) == "saved")
    assert twin.written == []
    rig.calibrate("LEFT", ONE, "cancel")
    until(rig, lambda arms: arms[0].calibration is None and arms[0].status == "ready")
    rig.calibrate("LEFT", TWO, "start")
    until(rig, lambda arms: step(arms) == "middle")
    rig.calibrate("LEFT", TWO, "cancel")
    until(rig, lambda arms: arms[0].calibration is None)


def pending(folder: Path, name: str) -> None:
    (folder / "pending").mkdir()
    (folder / "pending" / f"{name}.json").write_text("{}")


def test_an_earlier_unfinished_save_shows_with_the_arm_unplugged(bench: Bench, rig: Rig, tmp_path: Path):
    pending(tmp_path, "LEFT")
    rig.start()
    [missing] = rig.arms()
    assert (missing.id, missing.status, missing.unfinished) == ("LEFT", "silent", True)
    bench.add(LEFT)
    [found] = until(rig, lambda arms: len(arms) == 1 and arms[0].status == "ready")
    assert found.unfinished


def test_a_record_that_fits_two_boards_is_shown_on_neither(bench: Bench, rig: Rig, tmp_path: Path):
    pending(tmp_path, "0")
    bench.add(Board("1-1", "/dev/a", "0"))
    bench.add(Board("1-2", "/dev/b", "0"))
    rig.start()
    arms = until(rig, lambda arms: [arm.id for arm in arms] == ["0", "1-1", "1-2"])
    assert [arm.unfinished for arm in arms] == [True, False, False]


def test_unreadable_records_stop_nothing_and_forget_nothing(
    bench: Bench, rig: Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    pending(tmp_path, "LEFT")
    rig.start()
    until(rig, lambda arms: bool(arms) and arms[0].unfinished)

    def refuse(folder: Path) -> set[str]:
        raise PermissionError

    monkeypatch.setattr(rig_module, "unfinished_arms", refuse)
    bench.add(LEFT)
    bench.add(RIGHT)
    left, right = until(rig, lambda arms: [arm.status for arm in arms] == ["ready", "ready"])
    assert (left.unfinished, right.unfinished) == (True, False)


def test_a_warning_stays_on_while_the_next_save_is_written(bench: Bench, rig: Rig, tmp_path: Path):
    pending(tmp_path, "LEFT")
    arm = bench.add(LEFT)
    rig.start()
    measure(arm, rig)
    warned: list[bool] = []
    arm.before_write = lambda motor, address: warned.append(rig.arms()[0].unfinished)
    rig.calibrate("LEFT", ONE, "save")
    until(rig, lambda arms: step(arms) == "saved" and not arms[0].unfinished)
    assert warned
    assert all(warned)


def test_a_first_save_is_no_warning_while_it_runs(bench: Bench, rig: Rig):
    arm = bench.add(LEFT)
    rig.start()
    measure(arm, rig)
    warned: list[bool] = []

    def look(motor: int, address: int) -> None:
        time.sleep(0.003)
        warned.append(rig.arms()[0].unfinished)

    arm.before_write = look
    rig.calibrate("LEFT", ONE, "save")
    until(rig, lambda arms: step(arms) == "saved")
    assert warned
    assert not any(warned)


def test_an_older_look_at_the_records_never_replaces_a_newer_one(
    rig: Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    looked, go_on = Event(), Event()

    def slow(folder: Path) -> set[str]:
        found = unfinished_arms(folder)
        if not looked.is_set():
            looked.set()
            go_on.wait(5)
        return found

    monkeypatch.setattr(rig_module, "unfinished_arms", slow)
    older = Thread(target=rig.start)
    older.start()
    assert looked.wait(5)
    pending(tmp_path, "LEFT")
    newer = Thread(target=rig._look_for_unfinished)
    newer.start()
    go_on.set()
    older.join(5)
    newer.join(5)
    assert [arm.unfinished for arm in rig.arms()] == [True]


def test_a_record_found_after_the_start_is_shown(bench: Bench, rig: Rig, tmp_path: Path):
    arm = bench.add(LEFT)
    rig.start()
    measure(arm, rig)
    assert not rig.arms()[0].unfinished
    pending(tmp_path, "LEFT")
    until(rig, lambda arms: step(arms) == "range" and arms[0].unfinished)
    warned: list[bool] = []
    arm.before_write = lambda motor, address: warned.append(rig.arms()[0].unfinished)
    rig.calibrate("LEFT", ONE, "save")
    until(rig, lambda arms: step(arms) == "saved" and not arms[0].unfinished)
    assert all(warned)
