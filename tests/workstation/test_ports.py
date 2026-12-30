"""Which USB boards are opened, how they are named, and what is said when one can't be opened."""

import errno
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest
import serial
from serial.tools import list_ports

from fenon._workstation import ports
from fenon._workstation.ports import Board, BoardBusyError, BoardForbiddenError, UsbBoards


def usb(
    device: str, *, vid: int | None = 0x1A86, serial_number: str | None = None, location: str | None = None
):
    return SimpleNamespace(device=device, vid=vid, serial_number=serial_number, location=location)


def test_only_known_boards_are_used_unless_one_is_named(monkeypatch: pytest.MonkeyPatch):
    found = [
        usb("/dev/arm", serial_number="A1"),
        usb("/dev/other", vid=0x2341),
        usb("/dev/bluetooth", vid=None),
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
    assert [board.id for board in UsbBoards().present()] == ["1-1", "1-2"]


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
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/lsof")
    monkeypatch.setattr(subprocess, "run", lambda *_, **__: SimpleNamespace(stdout=listing))
    monkeypatch.setattr(serial, "Serial", lambda *_, **__: pytest.fail("opened a board in use"))
    with pytest.raises(BoardBusyError) as refused:
        UsbBoards().open(Board("A1", "/dev/arm"))
    assert refused.value.program == "python3.12"
