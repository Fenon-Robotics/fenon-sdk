"""CAN adapters: bytes to and from a USB one, a Linux interface, and that no message can be sent."""

import errno
import math
import struct
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from fenon._workstation import can
from fenon._workstation.can import BoardDownError, KernelCanBoards, UsbCanBoards, bit_timing
from fenon._workstation.ports import Board, BoardBusyError

F0_LIMITS = (0, 48_000_000, 1, 16, 1, 8, 4, 1, 1024, 1)
G4_LIMITS = (0, 170_000_000, 1, 256, 1, 128, 128, 1, 512, 1)
needs_symlinks = pytest.mark.skipif(sys.platform == "win32", reason="Windows needs rights to make symlinks")


@pytest.mark.parametrize("limits", [F0_LIMITS, G4_LIMITS, (0, 80_000_000, *F0_LIMITS[2:])])
def test_every_clock_gives_one_megabit(limits: tuple[int, ...]):
    propagation, first, second, _, scale = bit_timing(limits)
    quanta = 1 + propagation + first + second
    assert limits[1] / scale / quanta == 1_000_000
    assert 0.8 <= (1 + propagation + first) / quanta <= 0.9


def test_a_clock_that_cannot_is_an_error():
    with pytest.raises(OSError, match="1 Mbit/s"):
        bit_timing((0, 7_000_001, *F0_LIMITS[2:]))


class Adapter:
    def __init__(self) -> None:
        self.idVendor, self.idProduct = 0x1D50, 0x606F
        self.bus, self.address, self.serial_number = 1, 4, "ABC"
        self.sent: list[tuple[int, int, int, int, bytes]] = []
        self.arrives: list[bytes] = []
        self.refusal: OSError | None = None
        self.claimed = False
        self.packet = 64

    def get_active_configuration(self) -> dict[tuple[int, int], list[SimpleNamespace]]:
        out = SimpleNamespace(bEndpointAddress=0x02, bmAttributes=2, wMaxPacketSize=32)
        into = SimpleNamespace(bEndpointAddress=0x81, bmAttributes=2, wMaxPacketSize=self.packet)
        return {(0, 0): [into, out]}

    def ctrl_transfer(self, kind: int, request: int, value: int, index: int, data: bytes | int) -> bytes:
        assert self.claimed
        if isinstance(data, int):
            return struct.pack("<10I", *F0_LIMITS)[:data]
        self.sent.append((kind, request, value, index, data))
        return b""

    def read(self, endpoint: int, size: int, timeout: int) -> bytes:
        assert (endpoint, size) == (0x81, self.packet)
        if not self.arrives:
            raise OSError(errno.ETIMEDOUT, "Nothing yet")
        return self.arrives.pop(0)


@pytest.fixture
def adapter(monkeypatch: pytest.MonkeyPatch) -> Adapter:
    pytest.importorskip("usb.core")
    adapter = Adapter()
    monkeypatch.setattr(UsbCanBoards, "_adapters", lambda self: [adapter])
    monkeypatch.setattr("usb.util.dispose_resources", lambda device: None)

    def claim(device: Adapter, interface: int) -> None:
        if device.refusal is not None:
            raise device.refusal
        device.claimed = True

    monkeypatch.setattr("usb.util.claim_interface", claim)
    return adapter


def found(boards: UsbCanBoards, count: int = 1) -> list[Board]:
    ends = time.monotonic() + 5
    while len(present := boards.present()) != count and time.monotonic() < ends:
        time.sleep(0.002)
    return present


def test_a_usb_adapter_is_started_heard_and_stopped(adapter: Adapter):
    [board] = found(UsbCanBoards())
    assert (board, board.serial, board.kind) == (Board("piper-ABC", "usb-can:1:4"), "ABC", "piper")
    link = UsbCanBoards().open(board)
    assert adapter.sent == [
        (0x41, 0, 1, 0, bytes.fromhex("efbe0000")),
        (0x41, 2, 0, 0, bytes(8)),
        (0x41, 1, 0, 0, struct.pack("<5I", 1, 12, 2, 1, 3)),
        (0x41, 2, 0, 0, bytes.fromhex("0100000000000000")),
    ]
    heard = bytes.fromhex("ffffffff" + "a5020000" + "08000000" + "0102030405060708")
    echo = bytes.fromhex("00000000" + "a6020000" + "08000000" + "1111111111111111")
    fault = bytes.fromhex("ffffffff" + "04000020" + "08000000" + "0000000000000000")
    adapter.arrives = [echo + fault + heard + heard[:7]]
    assert [message[:2] for message in link.receive(0.01)] == [(0x2A5, bytes(range(1, 9)))]
    assert link.receive(0.01) == []
    link.close()
    assert adapter.sent[-1] == (0x41, 2, 0, 0, bytes(8))


def test_a_usb_adapter_in_use_is_busy(adapter: Adapter):
    [board] = found(UsbCanBoards())
    adapter.refusal = OSError(errno.EACCES, "Access denied")
    with pytest.raises(BoardBusyError):
        UsbCanBoards().open(board)
    assert adapter.sent == []


def packet(frame: int, value: int = 0) -> bytes:
    return struct.pack("<IIBBBB8s", 0xFFFFFFFF, frame, 8, 0, 0, 0, bytes([value] * 8))


def test_padded_packets_lose_nothing_and_all_arrive_at_once(adapter: Adapter):
    [board] = found(UsbCanBoards())
    link = UsbCanBoards().open(board)
    adapter.arrives = [packet(0x2A5 + n, n).ljust(64, b"\0") for n in range(8)]
    heard = [message[:2] for message in link.receive(0.01)]
    assert heard == [(0x2A5 + n, bytes([n] * 8)) for n in range(8)]


def test_what_a_usb_adapter_held_through_a_stall_is_thrown_away(
    adapter: Adapter, monkeypatch: pytest.MonkeyPatch
):
    clock = [100.0]
    monkeypatch.setattr(can, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    link = UsbCanBoards().open(Board("piper-ABC", "usb-can:1:4", kind="piper"))
    fault = bytes.fromhex("ffffffff" + "04000020" + "08000000" + "0000000000000000")
    adapter.arrives = [packet(0x2A5)]
    clock[0] += 0.05
    assert len(link.receive(0.01)) == 1
    adapter.arrives = [fault, packet(0x2A5), packet(0x2A6), packet(0x2A7)]
    clock[0] += 0.2
    assert link.receive(0.01) == []


def test_a_read_that_gets_stuck_brings_nothing_old(adapter: Adapter, monkeypatch: pytest.MonkeyPatch):
    clock = [100.0]
    monkeypatch.setattr(can, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    link = UsbCanBoards().open(Board("piper-ABC", "usb-can:1:4", kind="piper"))
    adapter.arrives = [packet(0x2A5 + part) for part in range(3)] * 4
    read, reads = adapter.read, 0

    def stuck(endpoint: int, size: int, timeout: int) -> bytes:
        nonlocal reads
        reads += 1
        if reads == 3:
            clock[0] += 1
        return read(endpoint, size, timeout)

    monkeypatch.setattr(adapter, "read", stuck)
    assert link.receive(0.01) == []
    assert adapter.arrives == []
    adapter.arrives = [packet(0x2A5)]
    assert [message.at for message in link.receive(0.01)] == [101.0]


def test_adapters_are_named_once_apart_and_one_that_hangs_waits_alone(monkeypatch: pytest.MonkeyPatch):
    pytest.importorskip("usb.core")
    good, slow, go_on = Adapter(), Adapter(), threading.Event()
    slow.address = 9
    adapters = [slow, good]
    monkeypatch.setattr(UsbCanBoards, "_adapters", lambda self: list(adapters))
    asked: list[Adapter] = []

    def serial(adapter: Adapter) -> str:
        asked.append(adapter)
        if adapter is slow:
            go_on.wait(5)
        return "ABC"

    monkeypatch.setattr(can, "_serial", serial)
    boards = UsbCanBoards()
    assert [board.id for board in found(boards)] == ["piper-ABC"]
    go_on.set()
    assert [board.id for board in found(boards, 2)] == ["piper-usb-can:1:4", "piper-usb-can:1:9"]
    adapters.remove(good)
    assert [board.id for board in found(boards)] == ["piper-usb-can:1:9"]
    assert len(asked) == 2

    def no_backend(self: UsbCanBoards) -> list[Adapter]:
        raise ValueError("No backend available")

    monkeypatch.setattr(UsbCanBoards, "_adapters", no_backend)
    assert boards.present() == []


def interface(
    root: Path, name: str, *, kind: str = "280", serial: str | None = None, up: bool = True
) -> None:
    usb = root / "usb" / name
    (usb / "1-1:1.0").mkdir(parents=True)
    if serial is not None:
        (usb / "serial").write_text(serial + "\n")
    folder = root / "net" / name
    folder.mkdir(parents=True)
    (folder / "type").write_text(kind + "\n")
    (folder / "flags").write_text("0x1\n" if up else "0x0\n")
    (folder / "device").symlink_to(usb / "1-1:1.0")


@needs_symlinks
def test_linux_interfaces_are_known_by_their_adapters_serial(tmp_path: Path):
    interface(tmp_path, "eth0", kind="1", serial="NET")
    interface(tmp_path, "can0", serial="AAA")
    interface(tmp_path, "can1", serial="TWIN")
    interface(tmp_path, "can2", serial="TWIN")
    interface(tmp_path, "can3")
    boards = KernelCanBoards(tmp_path / "net").present()
    assert [(board.id, board.device) for board in boards] == [
        ("piper-AAA", "can0"),
        ("piper-can1", "can1"),
        ("piper-can2", "can2"),
        ("piper-can3", "can3"),
    ]
    assert {board.kind for board in boards} == {"piper"}


@needs_symlinks
def test_a_linux_interface_that_is_off_says_so(tmp_path: Path):
    interface(tmp_path, "can0", serial="AAA", up=False)
    with pytest.raises(BoardDownError, match="can0"):
        KernelCanBoards(tmp_path / "net").open(Board("AAA", "can0", kind="piper"))


class KernelSocket:
    def __init__(self, *kind: object) -> None:
        self.kind = kind
        self.options: list[tuple[object, ...]] = []
        self.bound: object = None
        self.wait = 0.0
        self.arrives: list[tuple[int, float | None]] = []

    def setsockopt(self, *option: object) -> None:
        self.options.append(option)

    def bind(self, address: object) -> None:
        self.bound = address

    def settimeout(self, seconds: float) -> None:
        self.wait = seconds

    def recvmsg(self, size: int, notes: int) -> tuple[bytes, list[tuple[int, int, bytes]], int, None]:
        if not self.arrives:
            raise TimeoutError if self.wait else BlockingIOError
        frame, at = self.arrives.pop(0)
        note = [] if at is None else [(1, 35, struct.pack("@ll", int(at), round(at % 1 * 1e9)))]
        return struct.pack("=IB3x8s", frame, 8, bytes(range(8)))[:size], note, 0, None

    def close(self) -> None:
        pass


@needs_symlinks
def test_a_linux_interface_is_listened_to(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    made: list[KernelSocket] = []

    def make(*kind: object) -> KernelSocket:
        made.append(KernelSocket(*kind))
        return made[-1]

    numbers = {"AF_CAN": 29, "SOCK_RAW": 3, "CAN_RAW": 1, "SOL_CAN_RAW": 101, "CAN_RAW_FILTER": 1}
    masks = {"CAN_SFF_MASK": 0x7FF, "CAN_EFF_FLAG": 0x80000000, "CAN_RTR_FLAG": 0x40000000, "SOL_SOCKET": 1}
    monkeypatch.setattr(can, "socket", SimpleNamespace(socket=make, **numbers, **masks))
    monkeypatch.setattr(can, "time", SimpleNamespace(time=lambda: 1000.75, monotonic=lambda: 50.0))
    interface(tmp_path, "can0", serial="AAA")
    link = KernelCanBoards(tmp_path / "net").open(Board("AAA", "can0", kind="piper"))
    [opened] = made
    assert (opened.kind, opened.bound) == ((29, 3, 1), ("can0",))
    [(level, option, wanted), stamps] = opened.options
    assert (level, option, stamps) == (101, 1, (1, 35, 1))
    assert isinstance(wanted, bytes)
    assert struct.pack("=II", 0x2A5, 0xC00007FF) in wanted
    opened.arrives = [(0x2A5, 1000.25), (0x2A6, 1000.75), (0x2A7, None)]
    heard = link.receive(0.01)
    came = {message.frame: message.at for message in heard}
    assert came == {0x2A5: 49.5, 0x2A6: 50.0, 0x2A7: -math.inf}
    assert heard[0].data == bytes(range(8))
    assert link.receive(0.01) == []


def test_nothing_can_send_a_message():
    for link in (can._KernelLink, can._UsbCanLink):
        assert [name for name in vars(link) if not name.startswith("_")] == ["receive", "close"]
    source = Path(can.__file__).read_text(encoding="utf-8")
    assert ".send" not in source
    assert ".write(" not in source
