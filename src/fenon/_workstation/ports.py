"""The USB boards an arm can be behind: finding, opening, and naming the program that has one open.

Only the USB chip on SO-101 motor boards is opened (Waveshare and Hiwonder both use it), because opening a
serial port can restart an unrelated device. A board the person names with ``--port`` is trusted, whatever its
chip. A board is opened only once we know no other program has it open. A board's ID is its serial number, so
it stays the same in another socket; a board without a serial number of its own is known by its
socket, and can't be recognised after a restart. Every failure of an opened board is an ``OSError``.
"""

from __future__ import annotations

import errno
import glob
import os
import subprocess
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from .config import WORKSTATION_LIMITS
from .motors import BoardLink

if TYPE_CHECKING:
    from serial import Serial

if sys.platform == "win32":
    TerminalError = OSError
else:
    import termios

    TerminalError = termios.error


ArmKind = Literal["so101", "piper"]


@dataclass(frozen=True)
class Board:
    id: str
    device: str
    serial: str | None = field(default=None, compare=False)
    kind: ArmKind = field(default="so101", compare=False)

    @property
    def can_be_calibrated(self) -> bool:
        return self.kind == "so101" and self.serial is not None and self.id == self.serial


class BoardBusyError(OSError):
    def __init__(self, program: str | None) -> None:
        super().__init__("Another program is using this board.")
        self.program = program


class BoardForbiddenError(OSError):
    pass


class PresentBoards(Protocol):
    def present(self) -> list[Board]: ...


class Boards(Protocol):
    def present(self) -> list[Board]: ...
    def open(self, board: Board) -> BoardLink: ...


class NoBoards:
    def present(self) -> list[Board]:
        return []

    def open(self, board: Board) -> BoardLink:
        raise OSError(f"{board.device} isn't here.")


class _UsbLink:
    def __init__(self, port: Serial) -> None:
        self._port = port

    def write(self, data: bytes, /) -> int | None:
        return self._port.write(data)

    def read(self, size: int = 1, /) -> bytes:
        return self._port.read(size)

    def reset_input_buffer(self) -> None:
        try:
            self._port.reset_input_buffer()
        except TerminalError as error:
            raise OSError(*error.args) from None

    def close(self) -> None:
        self._port.close()


class UsbBoards:
    def __init__(self, named: Sequence[str] = ()) -> None:
        self._named = tuple(named)
        self._present: list[Board] = []
        self._shared_serials: set[str] = set()

    def present(self) -> list[Board]:
        from serial.tools import list_ports

        try:
            found = list(list_ports.comports())
        except (OSError, TypeError, ValueError):
            return self._present
        ports = [
            port
            for port in found
            if (
                port.device in self._named
                if self._named
                else (port.vid, port.pid) in WORKSTATION_LIMITS.board_usb_ids
            )
        ]
        serials = Counter(port.serial_number for port in ports if port.serial_number)
        self._shared_serials.update(serial for serial, count in serials.items() if count > 1)
        self._present = [
            Board(
                port.serial_number
                if port.serial_number and port.serial_number not in self._shared_serials
                else port.location or port.device,
                port.device,
                port.serial_number or None,
            )
            for port in ports
        ]
        return self._present

    def open(self, board: Board) -> BoardLink:
        import serial

        program = _program_using(board.device)
        if program is not None:
            raise BoardBusyError(program or None)
        try:
            port = serial.Serial(
                board.device,
                WORKSTATION_LIMITS.baud_rate,
                timeout=WORKSTATION_LIMITS.reply_timeout_s,
                write_timeout=WORKSTATION_LIMITS.reply_timeout_s,
                exclusive=True if os.name == "posix" else None,
            )
        except serial.SerialException as error:
            if error.errno in (errno.EBUSY, errno.EAGAIN):
                raise BoardBusyError(None) from None
            if error.errno in (errno.EACCES, errno.EPERM):
                raise BoardForbiddenError(board.device) from None
            raise
        except TerminalError as error:
            raise OSError(*error.args) from None
        return _UsbLink(port)


def _program_using(device: str) -> str | None:
    if sys.platform == "linux":
        return _program_in_proc(device, "/proc")
    if sys.platform == "darwin":
        return _program_in_lsof(device)
    return None


def _program_in_proc(device: str, proc: str) -> str | None:
    opened = os.path.realpath(device)
    for link in glob.iglob(f"{proc}/[0-9]*/fd/*"):
        process = Path(link).parents[1]
        try:
            if process.name == str(os.getpid()) or os.readlink(link) != opened:
                continue
        except OSError:
            continue
        try:
            return (process / "comm").read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return ""
    return None


def _program_in_lsof(device: str) -> str | None:
    try:
        listing = subprocess.run(
            ["/usr/sbin/lsof", "-F", "pc", "--", device, device.replace("/dev/cu.", "/dev/tty.")],
            capture_output=True,
            text=True,
            timeout=WORKSTATION_LIMITS.port_users_timeout_s,
            check=False,
        ).stdout
    except subprocess.TimeoutExpired:
        raise OSError("Couldn't tell whether another program is using this board.") from None
    process = ""
    for line in listing.splitlines():
        if line.startswith("p"):
            process = line[1:]
        elif line.startswith("c") and process != str(os.getpid()):
            return line[1:]
    return None
