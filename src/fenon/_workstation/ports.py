"""The USB boards an arm can be behind: finding, opening, and naming the program that has one open.

Only boards with a known maker are opened, because opening a serial port can restart an unrelated device. A
board the person names with ``--port`` is trusted, whoever made it. A board's ID is its serial number, so it
stays the same in another socket; a board without a serial number of its own is known by its socket.
"""

from __future__ import annotations

import errno
import os
import shutil
import subprocess
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from .config import WORKSTATION_LIMITS
from .motors import BoardLink


@dataclass(frozen=True)
class Board:
    id: str
    device: str


class BoardBusyError(OSError):
    def __init__(self, program: str | None) -> None:
        super().__init__("Another program is using this board.")
        self.program = program


class BoardForbiddenError(OSError):
    pass


class Boards(Protocol):
    def present(self) -> list[Board]: ...
    def open(self, board: Board) -> BoardLink: ...


class UsbBoards:
    def __init__(self, named: Sequence[str] = ()) -> None:
        self._named = tuple(named)

    def present(self) -> list[Board]:
        from serial.tools import list_ports

        ports = [
            port
            for port in list_ports.comports()
            if (
                port.device in self._named if self._named else port.vid in WORKSTATION_LIMITS.board_vendor_ids
            )
        ]
        serials = Counter(port.serial_number for port in ports)
        return [
            Board(
                port.serial_number
                if port.serial_number and serials[port.serial_number] == 1
                else port.location or port.device,
                port.device,
            )
            for port in ports
        ]

    def open(self, board: Board) -> BoardLink:
        import serial

        program = _program_using(board.device)
        if program is not None:
            raise BoardBusyError(program)
        try:
            return serial.Serial(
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


def _program_using(device: str) -> str | None:
    lsof = shutil.which("lsof")
    if lsof is None:
        return None
    try:
        listing = subprocess.run(
            [lsof, "-F", "pc", "--", device],
            capture_output=True,
            text=True,
            timeout=WORKSTATION_LIMITS.port_users_timeout_s,
            check=False,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    process = ""
    for line in listing.splitlines():
        if line.startswith("p"):
            process = line[1:]
        elif line.startswith("c") and process != str(os.getpid()):
            return line[1:]
    return None
