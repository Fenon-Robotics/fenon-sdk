"""The motor packets: exact bytes, damaged and missing replies, and that nothing but READ is ever sent."""

import pytest

from fenon._workstation.motors import SO101_JOINTS, MotorBus, MotorSilentError
from fenon._workstation.pretend import PretendArm


class Script:
    def __init__(self, *replies: bytes) -> None:
        self.replies = list(replies)
        self.sent: list[bytes] = []

    def write(self, data: bytes, /) -> int:
        self.sent.append(data)
        return len(data)

    def read(self, size: int = 1, /) -> bytes:
        return self.replies.pop(0) if self.replies else b""

    def reset_input_buffer(self) -> None:
        pass

    def close(self) -> None:
        pass


def test_position_uses_the_documented_packets():
    link = Script(bytes.fromhex("ffff0104001805dd"))
    assert MotorBus(link).position(1) == 0x0518
    assert link.sent == [bytes.fromhex("ffff0104023802be")]


def test_bit_15_is_the_sign_of_a_position():
    assert MotorBus(Script(bytes.fromhex("ffff0104000a8070"))).position(1) == -10


@pytest.mark.parametrize(
    "damaged",
    [
        b"",
        bytes.fromhex("ffff0104001805"),
        bytes.fromhex("ffff0104001805de"),
        bytes.fromhex("ffff0204001805dc"),
    ],
    ids=["nothing", "cut short", "wrong checksum", "another motor"],
)
def test_a_damaged_reply_is_read_again(damaged: bytes):
    link = Script(damaged, bytes.fromhex("ffff0104001805dd"))
    assert MotorBus(link).position(1) == 0x0518
    assert len(link.sent) == 2


def test_a_motor_that_never_answers_is_silent():
    link = Script()
    with pytest.raises(MotorSilentError):
        MotorBus(link).position(3)
    assert len(link.sent) == 3


def test_a_measured_range_is_read_from_the_motors_own_limits():
    link = Script(bytes.fromhex("ffff0604007206" + "7d"), bytes.fromhex("ffff060400ea09" + "02"))
    assert MotorBus(link).measured_range(6) == (1650, 2538)
    assert link.sent == [bytes.fromhex("ffff0604020902e8"), bytes.fromhex("ffff0604020b02e6")]


@pytest.mark.parametrize(
    "limits",
    [(0, 4095), (0, 0), (2500, 1500), (0, 65535)],
    ids=["whole turn", "none", "reversed", "past a turn"],
)
def test_limits_calibration_did_not_write_are_no_range(limits: tuple[int, int]):
    arm = PretendArm()
    arm.gripper_range = limits
    assert MotorBus(arm).measured_range(6) is None


def test_every_packet_reaching_an_arm_is_a_read():
    arm = PretendArm()
    bus = MotorBus(arm)
    for motor in SO101_JOINTS.values():
        assert bus.model_number(motor) == 777
        bus.position(motor)
        bus.measured_range(motor)
    with pytest.raises(ValueError, match="Only READ"):
        arm.write(bytes.fromhex("ffff0104032800cf"))
