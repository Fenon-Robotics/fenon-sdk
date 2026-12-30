"""Calibrating a pretend arm: LeRobot's values, nothing stored before saving, old values back on failure."""

import json
from pathlib import Path

import pytest

from fenon._workstation.calibration import Calibration, CalibrationRefusedError
from fenon._workstation.motors import SO101_JOINTS, MotorBus
from fenon._workstation.pretend import PretendArm

MOTORS = SO101_JOINTS.values()
MIDDLE = {1: 2100, 2: 900, 3: 3000, 4: 2700, 5: 1000, 6: 4000}
TRAVEL = {1: 1200, 2: 1100, 3: 1050, 4: 1000, 6: 700}


@pytest.fixture
def arm() -> PretendArm:
    arm = PretendArm()
    arm.positions = dict(MIDDLE)
    for motor in MOTORS:
        arm.registers[motor].update({9: 500 + motor, 11: 3500 + motor, 31: 0x800 | 200 if motor % 2 else 150})
    return arm


def calibrated(arm: PretendArm, folder: Path) -> Calibration:
    calibration = Calibration(MotorBus(arm), arm="5CE/51", folder=folder)
    calibration.follow()
    calibration.set_middle()
    for motor, travel in TRAVEL.items():
        for ticks in (-travel, travel, 0):
            arm.positions = {**MIDDLE, motor: (MIDDLE[motor] + ticks) % 4096}
            calibration.follow()
    return calibration


def stored(arm: PretendArm) -> dict[int, tuple[int, ...]]:
    return {motor: tuple(arm.registers[motor][at] for at in (9, 11, 31)) for motor in MOTORS}


def test_saving_writes_what_lerobot_would(arm: PretendArm, tmp_path: Path):
    calibration = calibrated(arm, tmp_path)
    calibration.save()
    assert calibration.state.step == "saved"
    file = json.loads((tmp_path / "5CE_51.json").read_text())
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
        assert stored(arm)[motor] == (low, high, 0x800 | -offset if offset < 0 else offset)
        assert MotorBus(arm).position(motor) == 2047
        assert arm.registers[motor][55] == 1


def test_nothing_is_stored_before_saving(arm: PretendArm, tmp_path: Path):
    before = stored(arm)
    calibrated(arm, tmp_path)
    assert stored(arm) == before
    assert {address for _, address, _ in arm.written} == {40}
    assert list(tmp_path.iterdir()) == []


def test_the_pose_on_screen_reads_as_it_will_after_saving(arm: PretendArm, tmp_path: Path):
    calibration = Calibration(MotorBus(arm), arm="a", folder=tmp_path)
    assert calibration.follow()["shoulder_pan"] == MIDDLE[1] + 200
    calibration.set_middle()
    assert set(calibration.follow().values()) == {2047}


def test_the_old_values_are_kept_in_a_file(arm: PretendArm, tmp_path: Path):
    calibrated(arm, tmp_path).save()
    [file] = (tmp_path / "previous").iterdir()
    kept = json.loads(file.read_text())
    assert kept["shoulder_pan"] == {
        "id": 1,
        "drive_mode": 0,
        "homing_offset": -200,
        "range_min": 501,
        "range_max": 3501,
    }


def test_a_joint_that_hardly_moved_is_named_and_nothing_is_stored(arm: PretendArm, tmp_path: Path):
    before = stored(arm)
    calibration = Calibration(MotorBus(arm), arm="a", folder=tmp_path)
    calibration.follow()
    calibration.set_middle()
    calibration.save()
    assert calibration.state.step == "range"
    assert set(calibration.state.too_short) == set(SO101_JOINTS) - {"wrist_roll"}
    assert stored(arm) == before


def test_a_motor_that_uses_its_offset_another_way_gets_everything_back(arm: PretendArm, tmp_path: Path):
    for motor in MOTORS:
        arm.registers[motor][31] = 0
    before = stored(arm)
    calibration = calibrated(arm, tmp_path)
    arm.offset_works = False
    calibration.save()
    assert (calibration.state.step, calibration.state.restored) == ("failed", True)
    assert stored(arm) == before
    assert not (tmp_path / "5CE_51.json").exists()


def test_a_motor_lost_while_saving_is_never_called_restored(arm: PretendArm, tmp_path: Path):
    calibration = calibrated(arm, tmp_path)
    arm.silent = {4}
    calibration.save()
    assert (calibration.state.step, calibration.state.restored) == ("failed", False)


def test_without_a_place_for_the_old_values_nothing_is_stored(arm: PretendArm, tmp_path: Path):
    before = stored(arm)
    (tmp_path / "file").write_text("")
    calibration = calibrated(arm, tmp_path / "file")
    calibration.save()
    assert (calibration.state.step, calibration.state.restored) == ("failed", True)
    assert stored(arm) == before


def test_saving_needs_the_middle_pose_first(arm: PretendArm, tmp_path: Path):
    with pytest.raises(CalibrationRefusedError):
        Calibration(MotorBus(arm), arm="a", folder=tmp_path).save()
