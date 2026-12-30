"""Which USB boards are opened, how they are named, and what is said when one can't be opened."""

import errno
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import serial
from serial.tools import list_ports

from fenon._workstation import ports
from fenon._workstation.ports import Board, BoardBusyError, BoardForbiddenError, UsbBoards


def usb(
    device: str,
    *,
    chip: tuple[int, int] | tuple[None, None] = (0x1A86, 0x55D3),
    serial_number: str | None = None,
    location: str | None = None,
):
    vid, pid = chip
    return SimpleNamespace(device=device, vid=vid, pid=pid, serial_number=serial_number, location=location)


def test_only_known_boards_are_used_unless_one_is_named(monkeypatch: pytest.MonkeyPatch):
    found = [
        usb("/dev/arm", serial_number="A1"),
        usb("/dev/other", chip=(0x1A86, 0x7523)),
        usb("/dev/bluetooth", chip=(None, None)),
    ]
    monkeypatch.setattr(list_ports, "comports", lambda: found)
    assert UsbBoards().present() == [Board("A1", "/dev/arm")]
    assert UsbBoards(["/dev/other"]).present() == [Board("/dev/other", "/dev/other")]


def test_boards_sharing_a_serial_number_are_told_apart_by_socket(monkeypatch: pytest.MonkeyPatch):
    found = [
        usb("/dev/a", serial_number="0", location="1-1"),
        usb("/dev/b", serial_number="0", location="1-2"),
    ]
    monkeypatch.setattr(list_ports, "comports", lambda: found)
    boards = UsbBoards()
    assert [board.id for board in boards.present()] == ["1-1", "1-2"]
    del found[0]
    assert [board.id for board in boards.present()] == ["1-2"]


def test_a_search_cut_short_by_an_unplug_keeps_the_boards(monkeypatch: pytest.MonkeyPatch):
    def cut_short():
        raise TypeError("int() argument must be a string, not 'NoneType'")

    boards = UsbBoards()
    monkeypatch.setattr(list_ports, "comports", lambda: [usb("/dev/arm", serial_number="A1")])
    found = boards.present()
    monkeypatch.setattr(list_ports, "comports", cut_short)
    assert boards.present() == found == [Board("A1", "/dev/arm")]


@pytest.mark.parametrize(
    ("number", "expected"),
    [(errno.EBUSY, BoardBusyError), (errno.EAGAIN, BoardBusyError), (errno.EACCES, BoardForbiddenError)],
)
def test_a_refused_board_says_why(monkeypatch: pytest.MonkeyPatch, number: int, expected: type[OSError]):
    def refuse(*_: object, **__: object):
        raise serial.SerialException(number, "refused")

    monkeypatch.setattr(ports, "_program_using", lambda device: None)
    monkeypatch.setattr(serial, "Serial", refuse)
    with pytest.raises(expected):
        UsbBoards().open(Board("A1", "/dev/arm"))


def test_a_board_another_program_uses_is_never_opened(monkeypatch: pytest.MonkeyPatch):
    listing = f"p{os.getpid()}\ncfenon\np42\ncpython3.12\n"
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(subprocess, "run", lambda *_, **__: SimpleNamespace(stdout=listing))
    monkeypatch.setattr(serial, "Serial", lambda *_, **__: pytest.fail("opened a board in use"))
    with pytest.raises(BoardBusyError) as refused:
        UsbBoards().open(Board("A1", "/dev/arm"))
    assert refused.value.program == "python3.12"


def test_a_board_is_left_alone_when_its_user_is_unknown(monkeypatch: pytest.MonkeyPatch):
    def too_slow(*_: object, **__: object):
        raise subprocess.TimeoutExpired("lsof", 3)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(subprocess, "run", too_slow)
    monkeypatch.setattr(serial, "Serial", lambda *_, **__: pytest.fail("opened a board of unknown use"))
    with pytest.raises(OSError, match="another program"):
        UsbBoards().open(Board("A1", "/dev/arm"))


@pytest.mark.skipif(sys.platform == "win32", reason="Windows needs rights to make symlinks")
@pytest.mark.parametrize(
    ("name", "says"), [(b"python3.12\n", "python3.12"), (b"caf\xc3\n", "caf\ufffd"), (None, "")]
)
def test_linux_finds_the_program_in_proc(tmp_path: Path, name: bytes | None, says: str):
    device = tmp_path / "ttyACM0"
    device.touch()
    for process, comm in ((os.getpid(), b"fenon\n"), (42, name)):
        files = tmp_path / "proc" / str(process) / "fd"
        files.mkdir(parents=True)
        (files / "3").symlink_to(device)
        if comm is not None:
            (files.parent / "comm").write_bytes(comm)
    program = ports._program_in_proc
    assert program(str(device), str(tmp_path / "proc")) == says
    assert program(str(tmp_path / "ttyACM1"), str(tmp_path / "proc")) is None


def test_an_unplugged_board_fails_as_an_os_error(monkeypatch: pytest.MonkeyPatch):
    termios = pytest.importorskip("termios")

    def unplugged():
        raise termios.error(6, "Device not configured")

    port = SimpleNamespace(reset_input_buffer=unplugged)
    monkeypatch.setattr(ports, "_program_using", lambda device: None)
    monkeypatch.setattr(serial, "Serial", lambda *_, **__: port)
    with pytest.raises(OSError, match="not configured"):
        UsbBoards().open(Board("A1", "/dev/arm")).reset_input_buffer()
