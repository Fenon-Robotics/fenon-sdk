"""Calibrating a pretend arm: LeRobot's values, nothing stored before saving, old values back on failure."""

import json
from pathlib import Path

import pytest

from fenon._workstation.calibration import Calibration, arm_named, file_name, unfinished_arms
from fenon._workstation.motors import SO101_JOINTS, MotorBus
from fenon._workstation.pretend import PretendArm

MOTORS = SO101_JOINTS.values()
MIDDLE = {1: 2100, 2: 900, 3: 3000, 4: 2700, 5: 1000, 6: 4000}
TRAVEL = {1: 1200, 2: 1100, 3: 1050, 4: 1000, 6: 700}
TORQUE, LOCK, OFFSET = 40, 55, 31


@pytest.fixture
def arm() -> PretendArm:
    arm = PretendArm()
    arm.positions = dict(MIDDLE)
    for motor in MOTORS:
        arm.registers[motor].update({9: 500 + motor, 11: 3500 + motor, 31: 0x800 | 200 if motor % 2 else 150})
    return arm


def begin(arm: PretendArm, folder: Path) -> Calibration:
    calibration = Calibration(MotorBus(arm), arm="5CE/51", attempt="attempt-1", folder=folder)
    calibration.release()
    return calibration


def turn(arm: PretendArm, calibration: Calibration, motor: int, *stops: int) -> None:
    at = 0
    for stop in stops:
        while at != stop:
            at += max(-400, min(400, stop - at))
            arm.positions = {**MIDDLE, motor: (MIDDLE[motor] + at) % 4096}
            calibration.follow()


def measured(arm: PretendArm, folder: Path) -> Calibration:
    calibration = begin(arm, folder)
    calibration.set_middle()
    for motor, travel in TRAVEL.items():
        turn(arm, calibration, motor, -travel, travel, 0)
    return calibration


def stored(arm: PretendArm) -> dict[int, tuple[int, ...]]:
    return {motor: tuple(arm.registers[motor][at] for at in (9, 11, OFFSET, LOCK)) for motor in MOTORS}


def test_saving_writes_what_lerobot_would(arm: PretendArm, tmp_path: Path):
    calibration = measured(arm, tmp_path)
    calibration.save()
    assert calibration.state.step == "saved"
    file = json.loads((tmp_path / "5CE%2F51.json").read_text())
    for name, motor in SO101_JOINTS.items():
        offset = MIDDLE[motor] - 2047
        travel = TRAVEL.get(motor)
        low, high = (2047 - travel, 2047 + travel) if travel else (0, 4095)
        assert file[name] == {
            "id": motor,
            "drive_mode": 0,
            "homing_offset": offset,
            "range_min": low,
            "range_max": high,
        }
        assert stored(arm)[motor] == (low, high, 0x800 | -offset if offset < 0 else offset, 1)
        assert MotorBus(arm).position(motor) == 2047
    assert unfinished_arms(tmp_path) == set()


def test_before_saving_the_motors_are_only_switched_off(arm: PretendArm, tmp_path: Path):
    before = stored(arm)
    measured(arm, tmp_path)
    assert stored(arm) == before
    assert {(address, value) for _, address, value in arm.written} == {(TORQUE, 0)}
    assert list(tmp_path.iterdir()) == []


def test_torque_is_never_switched_on(arm: PretendArm, tmp_path: Path):
    measured(arm, tmp_path).save()
    assert {value for _, address, value in arm.written if address == TORQUE} == {0}


def test_the_pose_on_screen_reads_as_it_will_after_saving(arm: PretendArm, tmp_path: Path):
    calibration = begin(arm, tmp_path)
    assert calibration.follow()["shoulder_pan"] == MIDDLE[1] + 200
    calibration.set_middle()
    assert set(calibration.follow().values()) == {2047}


def test_the_old_values_are_kept_in_a_file(arm: PretendArm, tmp_path: Path):
    measured(arm, tmp_path).save()
    [file] = (tmp_path / "previous").iterdir()
    assert json.loads(file.read_text())["shoulder_pan"] == {
        "id": 1,
        "drive_mode": 0,
        "homing_offset": -200,
        "range_min": 501,
        "range_max": 3501,
    }


def test_a_joint_that_hardly_moved_is_named_until_it_does(arm: PretendArm, tmp_path: Path):
    before = stored(arm)
    calibration = begin(arm, tmp_path)
    calibration.set_middle()
    turn(arm, calibration, 1, 299)
    assert set(calibration.state.short) == set(SO101_JOINTS) - {"wrist_roll"}
    calibration.save()
    assert calibration.state.step == "range"
    assert stored(arm) == before
    turn(arm, calibration, 1, 300)
    assert "shoulder_pan" not in calibration.state.short


def test_a_joint_turned_past_what_the_motor_can_hold_is_refused(arm: PretendArm, tmp_path: Path):
    calibration = measured(arm, tmp_path)
    turn(arm, calibration, 2, 2100, 0)
    assert calibration.state.ranges["shoulder_lift"] == (947, 4147)
    assert calibration.state.past_turn == ("shoulder_lift",)
    before = stored(arm)
    calibration.save()
    assert calibration.state.step == "range"
    assert stored(arm) == before


@pytest.mark.parametrize("lost", range(1, 40))
def test_a_lost_reply_changes_nothing(arm: PretendArm, tmp_path: Path, lost: int):
    calibration = measured(arm, tmp_path)
    count = 0

    def lose(motor: int, address: int) -> None:
        nonlocal count
        count += 1
        if count == lost:
            arm.lose_replies = 1

    arm.before_write = lose
    calibration.save()
    assert calibration.state.step == "saved"
    assert {arm.registers[motor][LOCK] for motor in MOTORS} == {1}


def test_an_offset_used_the_other_way_is_caught_however_small(arm: PretendArm, tmp_path: Path):
    global_middle = dict.fromkeys(MOTORS, 2087)
    arm.positions = dict(global_middle)
    for motor in MOTORS:
        arm.registers[motor][OFFSET] = 0
    before = stored(arm)
    arm.offset_works = False
    calibration = begin(arm, tmp_path)
    calibration.set_middle()
    for motor in TRAVEL:
        for ticks in (300, 600, 300, 0):
            arm.positions = {**global_middle, motor: 2087 + ticks}
            calibration.follow()
    calibration.save()
    assert calibration.state.step == "restored"
    assert stored(arm) == before
    assert not (tmp_path / "5CE%2F51.json").exists()
    assert unfinished_arms(tmp_path) == set()


@pytest.mark.parametrize(("sign", "middle"), [(-1, 2007), (1, 2087)])
def test_an_offset_wrong_for_one_sign_only_is_caught(arm: PretendArm, tmp_path: Path, sign: int, middle: int):
    still = dict.fromkeys(MOTORS, middle)
    for motor in MOTORS:
        arm.registers[motor][OFFSET] = 0
    arm.positions = dict(still)
    calibration = begin(arm, tmp_path)
    calibration.set_middle()
    for motor in TRAVEL:
        for ticks in (300, 600, 300, 0):
            arm.positions = {**still, motor: middle + ticks}
            calibration.follow()
    arm.broken_sign = sign
    calibration.save()
    assert calibration.state.step == "restored"


def test_a_motor_reporting_a_fault_is_never_called_saved(arm: PretendArm, tmp_path: Path):
    calibration = measured(arm, tmp_path)
    arm.fault = 0x20
    calibration.save()
    assert calibration.state.step == "unfinished"


def test_a_fault_in_a_write_reply_is_never_called_saved(arm: PretendArm, tmp_path: Path):
    calibration = measured(arm, tmp_path)
    arm.write_fault = 0x20
    before = stored(arm)
    calibration.save()
    assert calibration.state.step == "restored"
    assert stored(arm) == before


def test_a_nudge_while_saving_is_tried_again(arm: PretendArm, tmp_path: Path):
    calibration = measured(arm, tmp_path)
    nudged = False

    def nudge(motor: int, address: int) -> None:
        nonlocal nudged
        if motor == 3 and address == OFFSET and not nudged:
            nudged = True
            arm.positions = {**MIDDLE, 3: MIDDLE[3] + 150}

    arm.before_write = nudge
    calibration.save()
    assert nudged
    assert calibration.state.step == "saved"


def test_a_record_that_will_not_go_never_undoes_a_whole_save(
    arm: PretendArm, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    calibration = measured(arm, tmp_path)

    def refuse(self: Path, missing_ok: bool = False) -> None:
        raise PermissionError

    monkeypatch.setattr(Path, "unlink", refuse)
    calibration.save()
    assert calibration.state.step == "saved"
    file = json.loads((tmp_path / "5CE%2F51.json").read_text())
    assert file["gripper"]["range_min"] == arm.registers[6][9]


@pytest.mark.parametrize("at", range(1, 40, 3))
def test_an_arm_lost_while_saving_is_unfinished_until_it_is_whole_again(
    arm: PretendArm, tmp_path: Path, at: int
):
    calibration = measured(arm, tmp_path)
    original = json.dumps(stored(arm))
    count = 0

    def lose(motor: int, address: int) -> None:
        nonlocal count
        count += 1
        if count == at:
            arm.silent = set(MOTORS)

    arm.before_write = lose
    calibration.save()
    assert calibration.state.step == "unfinished"
    assert unfinished_arms(tmp_path) == {"5CE%2F51"}
    kept = (tmp_path / "pending" / "5CE%2F51.json").read_text()

    arm.before_write, arm.silent, arm.offset_works = None, set(), False
    again = measured(arm, tmp_path)
    again.save()
    assert again.state.step == "unfinished"
    assert (tmp_path / "pending" / "5CE%2F51.json").read_text() == kept

    arm.offset_works = True
    last = measured(arm, tmp_path)
    last.save()
    assert last.state.step == "saved"
    assert unfinished_arms(tmp_path) == set()
    assert json.dumps(stored(arm)) != original


def test_without_a_place_for_the_old_values_nothing_is_stored(arm: PretendArm, tmp_path: Path):
    before = stored(arm)
    (tmp_path / "file").write_text("")
    calibration = measured(arm, tmp_path / "file")
    calibration.save()
    assert calibration.state.step == "unwritten"
    assert stored(arm) == before


def test_a_save_that_may_not_start_stores_nothing(arm: PretendArm, tmp_path: Path):
    before = stored(arm)
    calibration = measured(arm, tmp_path)
    calibration.save(may_start=lambda: False)
    assert calibration.state.step == "unwritten"
    assert stored(arm) == before
    assert unfinished_arms(tmp_path) == set()


def test_saving_needs_the_middle_pose_first(arm: PretendArm, tmp_path: Path):
    before = stored(arm)
    calibration = begin(arm, tmp_path)
    calibration.save()
    assert calibration.state.step == "middle"
    assert stored(arm) == before


def test_arms_with_much_the_same_serial_keep_their_own_records():
    names = ["LEFT-A", "LEFT_A", "LEFT A", "LEFT/A", "../A", "LEFT%2FA"]
    assert len({file_name(name) for name in names}) == len(names)
    assert [arm_named(file_name(name)) for name in names] == names
    assert not any("/" in file_name(name) for name in names)
