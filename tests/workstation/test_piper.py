"""Piper arms: what their messages mean, one or two of them on an adapter, and arms that go quiet."""

import struct
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from fenon._workstation import rig as rig_module
from fenon._workstation.can import BoardDownError, CanLink
from fenon._workstation.config import WorkstationLimits
from fenon._workstation.piper import PIPER_JOINTS, PiperBus
from fenon._workstation.ports import Board, BoardBusyError, NoBoards
from fenon._workstation.pretend import PretendArm, PretendPiperPair
from fenon._workstation.rig import ArmReading, Rig
from fenon._workstation.session import describe

ADAPTER = Board("C1", "can0", "C1", kind="piper")
POSE: dict[str, float] = dict(zip(PIPER_JOINTS, (10.5, 90.0, -45.25, 0.0, -12.345, 170.0, 35.0), strict=True))


def test_the_documented_messages_become_degrees_and_millimetres():
    bus = PiperBus()
    bus.take(0x2A5, bytes.fromhex("00002904" + "00015f90"), 1.0)
    bus.take(0x2A6, bytes.fromhex("ffff4f3e" + "00000000"), 1.0)
    assert bus.robot(1.0) is None
    bus.take(0x2A7, struct.pack(">ii", -12345, 170000), 1.0)
    bus.take(0x2A8, struct.pack(">ihBB", 35000, 0, 0, 0), 1.0)
    assert bus.robot(1.0) == POSE
    assert bus.held(1.0) is None


def say(bus: PiperBus, first: int, value: int, now: float = 1.0) -> None:
    for part in range(3):
        bus.take(first + part, struct.pack(">ii", value, value), now)


@pytest.mark.parametrize("offset", [0x00, 0x10, 0x20])
def test_commands_come_from_the_held_arm_wherever_they_are(offset: int):
    bus = PiperBus()
    say(bus, 0x155 + offset, 7000)
    held = bus.held(1.0)
    assert held is not None
    assert set(held.values()) == {7}
    assert bus.robot(1.0) is None


@pytest.mark.parametrize("offset", [0x10, 0x20])
def test_reports_that_are_moved_up_are_the_held_arms_own(offset: int):
    bus = PiperBus()
    say(bus, 0x2A5, 1000)
    say(bus, 0x155, 2000)
    say(bus, 0x2A5 + offset, 3000)
    robot, held = bus.robot(1.0), bus.held(1.0)
    assert robot is not None
    assert held is not None
    assert (robot["joint_1"], held["joint_1"]) == (1, 3)


def test_a_pose_is_never_made_of_two_streams():
    bus = PiperBus()
    for part, offset in enumerate((0x00, 0x10, 0x20)):
        bus.take(0x2A5 + offset + part, bytes(8), 1.0)
        bus.take(0x155 + offset + part, bytes(8), 1.0)
    assert (bus.robot(1.0), bus.held(1.0)) == (None, None)


def test_a_gripper_that_went_quiet_or_reports_an_angle_is_left_out():
    bus = PiperBus()
    say(bus, 0x2A5, 0)
    bus.take(0x2A8, struct.pack(">ihBB", 35000, 0, 0, 0), 1.0)
    assert (bus.robot(1.0) or {}).get("gripper") == 35
    say(bus, 0x2A5, 0, 2.0)
    assert set(bus.robot(2.0) or {}) == set(PIPER_JOINTS) - {"gripper"}
    bus.take(0x2A8, struct.pack(">ihBB", 35000, 0, 0, 1), 2.0)
    assert "gripper" not in (bus.robot(2.0) or {})
    say(bus, 0x155, 0, 2.0)
    bus.take(0x159, struct.pack(">ihBB", 35000, 0, 5, 0), 2.0)
    assert "gripper" not in (bus.held(2.0) or {})
    bus.take(0x159, struct.pack(">ihBB", 35000, 0, 1, 0), 2.0)
    assert (bus.held(2.0) or {}).get("gripper") == 35


def test_other_and_damaged_messages_mean_nothing():
    bus = PiperBus()
    for frame in (0x2A1, 0x150, 0x158, 0x251, 0x7FF):
        bus.take(frame, bytes(8), 1.0)
    for part in range(3):
        bus.take(0x2A5 + part, bytes(4), 1.0)
    assert (bus.robot(1.0), bus.held(1.0)) == (None, None)


def test_one_joint_message_gone_quiet_is_enough_to_stop_believing_the_rest():
    bus = PiperBus()
    for part in range(3):
        bus.take(0x2A5 + part, bytes(8), 1.0)
    bus.take(0x2A5, bytes(8), 2.0)
    bus.take(0x2A6, bytes(8), 2.0)
    assert bus.robot(1.4) is not None
    assert bus.robot(2.0) is None


class Adapters:
    def __init__(self) -> None:
        self.links: dict[Board, CanLink | OSError] = {}

    def present(self) -> list[Board]:
        return list(self.links)

    def open(self, board: Board) -> CanLink:
        link = self.links.get(board, OSError("unplugged"))
        if isinstance(link, OSError):
            raise link
        return link


@pytest.fixture
def adapters(monkeypatch: pytest.MonkeyPatch) -> Adapters:
    quick = WorkstationLimits(
        search_period_s=0.01, read_period_s=0.002, moved_window_s=0.2, can_silence_s=0.1
    )
    monkeypatch.setattr(rig_module, "WORKSTATION_LIMITS", quick)
    monkeypatch.setattr("fenon._workstation.piper.WORKSTATION_LIMITS", quick)
    return Adapters()


@pytest.fixture
def rig(adapters: Adapters, tmp_path: Path) -> Iterator[Rig]:
    rig = Rig(NoBoards(), calibrations=tmp_path, can=adapters)
    rig.start()
    yield rig
    rig.close()


def until(rig: Rig, wanted: Callable[[list[ArmReading]], bool]) -> list[ArmReading]:
    ends = time.monotonic() + 5
    while time.monotonic() < ends:
        if wanted(arms := rig.arms()):
            return arms
        time.sleep(0.002)
    pytest.fail(f"Never happened. Last seen: {rig.arms()}")


def pair(adapters: Adapters, *speaks: str) -> PretendPiperPair:
    link = PretendPiperPair()
    link.angles = dict(POSE)
    link.speaks = set(speaks)
    adapters.links[ADAPTER] = link
    return link


def statuses(arms: list[ArmReading]) -> dict[str, str]:
    return {arm.id: arm.status for arm in arms}


def test_a_pair_on_one_adapter_is_two_arms(adapters: Adapters, rig: Rig):
    pair(adapters, "robot", "held")
    arms = until(rig, lambda arms: statuses(arms) == {"C1": "ready", "C1-held": "ready"})
    assert [arm.joints for arm in arms] == [POSE, POSE]
    assert {arm.kind for arm in arms} == {"piper"}
    assert not any(arm.can_calibrate or arm.moved for arm in arms)
    assert describe(arms[0]) == "Arm C1: Piper connected"


@pytest.mark.parametrize(("speaks", "arm"), [("robot", "C1"), ("held", "C1-held")])
def test_an_arm_alone_is_one_arm(adapters: Adapters, rig: Rig, speaks: str, arm: str):
    pair(adapters, speaks)
    until(rig, lambda arms: statuses(arms) == {arm: "ready"})


def test_moving_an_arm_by_hand_is_noticed_and_ends(adapters: Adapters, rig: Rig):
    link = pair(adapters, "robot")
    until(rig, lambda arms: statuses(arms) == {"C1": "ready"})
    link.angles = {**POSE, "joint_3": POSE["joint_3"] + 5}
    until(rig, lambda arms: arms[0].moved)
    until(rig, lambda arms: not arms[0].moved)


def test_a_quiet_arm_is_silent_and_the_other_stays_live(adapters: Adapters, rig: Rig):
    link = pair(adapters, "robot", "held")
    until(rig, lambda arms: statuses(arms) == {"C1": "ready", "C1-held": "ready"})
    link.speaks = {"held"}
    [robot, _] = until(rig, lambda arms: statuses(arms) == {"C1": "silent", "C1-held": "ready"})
    assert robot.joints is None
    link.speaks = {"robot", "held"}
    until(rig, lambda arms: statuses(arms) == {"C1": "ready", "C1-held": "ready"})


def test_an_adapter_nobody_speaks_on_is_silent(adapters: Adapters, rig: Rig):
    pair(adapters)
    until(rig, lambda arms: statuses(arms) == {"C1": "silent"})


def test_an_unplugged_adapter_is_closed_and_found_again(adapters: Adapters, rig: Rig):
    link = pair(adapters, "robot")
    until(rig, lambda arms: statuses(arms) == {"C1": "ready"})
    link.unplugged = True
    adapters.links.clear()
    until(rig, lambda arms: arms == [] and link.closed)
    pair(adapters, "robot")
    until(rig, lambda arms: statuses(arms) == {"C1": "ready"})


@pytest.mark.parametrize(
    ("refusal", "status"), [(BoardBusyError(None), "busy"), (BoardDownError("can0"), "down")]
)
def test_an_adapter_that_cannot_be_opened_says_why_and_recovers(
    adapters: Adapters, rig: Rig, refusal: OSError, status: str
):
    adapters.links[ADAPTER] = refusal
    [arm] = until(rig, lambda arms: statuses(arms) == {"C1": status})
    if status == "down":
        assert "sudo ip link set can0 up type can bitrate 1000000" in describe(arm)
    pair(adapters, "robot")
    until(rig, lambda arms: statuses(arms) == {"C1": "ready"})


def test_a_failing_adapter_keeps_the_arm_it_knew(adapters: Adapters, rig: Rig):
    link = pair(adapters, "held")
    until(rig, lambda arms: statuses(arms) == {"C1-held": "ready"})
    adapters.links[ADAPTER] = OSError("gone")
    link.unplugged = True
    until(rig, lambda arms: statuses(arms) == {"C1-held": "silent"})


class Backlog:
    def __init__(self) -> None:
        self.waiting = [frame for _ in range(500) for frame in self.moment()]
        self.stall = threading.Event()
        self.skipped = 0

    def moment(self) -> list[tuple[int, bytes]]:
        return [(0x2A5 + part, bytes(8)) for part in range(3)]

    def receive(self, timeout_s: float) -> tuple[int, bytes] | None:
        if len(self.waiting) == 1400:
            time.sleep(0.4)
            self.stall.set()
        if self.waiting:
            return self.waiting.pop(0)
        time.sleep(timeout_s)
        return None

    def skip(self) -> None:
        self.skipped += len(self.waiting)
        self.waiting.clear()

    def close(self) -> None:
        pass


def test_what_piled_up_during_a_stall_is_never_shown_as_live(adapters: Adapters, rig: Rig):
    link = Backlog()
    adapters.links[ADAPTER] = link
    assert link.stall.wait(5)
    time.sleep(0.15)
    assert link.skipped > 1000
    ends = time.monotonic() + 0.3
    while time.monotonic() < ends:
        assert set(statuses(rig.arms()).values()) <= {"silent"}
        time.sleep(0.002)


def test_a_reader_that_hangs_does_not_leave_its_pose_live(adapters: Adapters, rig: Rig):
    link = pair(adapters, "robot")
    until(rig, lambda arms: statuses(arms) == {"C1": "ready"})
    hang = threading.Event()
    link.before_receive = hang.wait
    until(rig, lambda arms: statuses(arms) == {"C1": "silent"})
    hang.set()
    until(rig, lambda arms: statuses(arms) == {"C1": "ready"})


class SlowAdapters(Adapters):
    def __init__(self) -> None:
        super().__init__()
        self.go_on = threading.Event()
        self.opened = 0

    def present(self) -> list[Board]:
        self.go_on.wait(5)
        return [ADAPTER]

    def open(self, board: Board) -> CanLink:
        self.opened += 1
        return PretendPiperPair()


class OneArm:
    def __init__(self) -> None:
        self.arm = PretendArm()

    def present(self) -> list[Board]:
        return [Board("SO", "/dev/so", "SO")]

    def open(self, board: Board) -> PretendArm:
        return self.arm


def test_a_slow_adapter_holds_up_no_other_arm_and_never_opens_after_closing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    quick = WorkstationLimits(search_period_s=0.01, read_period_s=0.002, stop_timeout_s=0.05)
    monkeypatch.setattr(rig_module, "WORKSTATION_LIMITS", quick)
    slow = SlowAdapters()
    rig = Rig(OneArm(), calibrations=tmp_path, can=slow)
    rig.start()
    until(rig, lambda arms: statuses(arms) == {"SO": "ready"})
    rig.close()
    slow.go_on.set()
    time.sleep(0.1)
    assert slow.opened == 0
    assert rig.arms() == []
