"""The USB-CAN adapters an arm can be behind, on macOS and Linux: finding, opening and listening.

Nothing here can send a CAN message: a link only listens. What waits unread is kept small, and ``skip`` throws
it away after a stall, so an old position is never taken for a new one. The adapter does acknowledge what it
hears, as every node on a CAN bus must, or an arm alone with it would never get a message through.

On Linux the kernel owns the adapter as a network interface that only an administrator can switch on, so one
that is off is a ``BoardDownError`` naming it. On macOS there is no driver, so this speaks to the adapter over
USB: the ``gs_usb`` protocol of candleLight firmware, as the Linux kernel's ``gs_usb.c`` has it. Every failure
of an opened adapter is an ``OSError``.
"""

from __future__ import annotations

import errno
import socket
import struct
import sys
import time
from collections import Counter
from collections.abc import Iterable
from contextlib import suppress
from importlib import import_module
from pathlib import Path
from typing import Any, Protocol

from .config import WORKSTATION_LIMITS
from .piper import PIPER_FRAMES
from .ports import Board, BoardBusyError

CanFrame = tuple[int, bytes]


class CanLink(Protocol):
    def receive(self, timeout_s: float) -> CanFrame | None: ...
    def skip(self) -> None: ...
    def close(self) -> None: ...


class CanBoards(Protocol):
    def present(self) -> list[Board]: ...
    def open(self, board: Board) -> CanLink: ...


class BoardDownError(OSError):
    pass


class NoCanBoards:
    def present(self) -> list[Board]:
        return []

    def open(self, board: Board) -> CanLink:
        raise OSError(f"{board.device} isn't here.")


def can_boards() -> CanBoards:
    if sys.platform == "darwin":
        return UsbCanBoards()
    if sys.platform == "linux":
        return KernelCanBoards()
    return NoCanBoards()


def _boards(found: Iterable[tuple[str | None, str]]) -> list[Board]:
    found = list(found)
    counts = Counter(serial for serial, _ in found)
    return [
        Board(f"piper-{serial if serial and counts[serial] == 1 else device}", device, serial, kind="piper")
        for serial, device in found
    ]


_CAN_INTERFACE = "280"
_INTERFACE_IS_UP = 1
_FRAME = struct.Struct("=IB3x8s")
_SPECIAL_FRAME = 0xE0000000
_MOST_WAITING = 4096


class KernelCanBoards:
    def __init__(self, interfaces: Path = Path("/sys/class/net")) -> None:
        self._interfaces = interfaces

    def present(self) -> list[Board]:
        found: list[tuple[str | None, str]] = []
        for interface in sorted(self._interfaces.glob("*")):
            with suppress(OSError):
                if (interface / "type").read_text().strip() != _CAN_INTERFACE:
                    continue
                if not (interface / "device").exists():
                    continue
                serial = (interface / "device").resolve().parent / "serial"
                found.append((serial.read_text().strip() if serial.exists() else None, interface.name))
        return _boards(found)

    def open(self, board: Board) -> CanLink:
        flags = int((self._interfaces / board.device / "flags").read_text(), 16)
        if not flags & _INTERFACE_IS_UP:
            raise BoardDownError(board.device)
        return _KernelLink(board.device)


class _KernelLink:
    def __init__(self, interface: str) -> None:
        can: Any = socket
        self._socket = can.socket(can.AF_CAN, can.SOCK_RAW, can.CAN_RAW)
        try:
            exact = can.CAN_SFF_MASK | can.CAN_EFF_FLAG | can.CAN_RTR_FLAG
            wanted = b"".join(struct.pack("=II", frame, exact) for frame in sorted(PIPER_FRAMES))
            self._socket.setsockopt(can.SOL_CAN_RAW, can.CAN_RAW_FILTER, wanted)
            buffer = WORKSTATION_LIMITS.can_kernel_buffer
            self._socket.setsockopt(can.SOL_SOCKET, can.SO_RCVBUF, buffer)
            self._socket.bind((interface,))
        except OSError:
            self._socket.close()
            raise

    def receive(self, timeout_s: float) -> CanFrame | None:
        self._socket.settimeout(timeout_s)
        try:
            raw = self._socket.recv(_FRAME.size)
        except TimeoutError:
            return None
        frame, length, data = _FRAME.unpack(raw)
        return frame, data[:length]

    def skip(self) -> None:
        self._socket.setblocking(False)
        with suppress(BlockingIOError):
            for _ in range(_MOST_WAITING):
                self._socket.recv(_FRAME.size)

    def close(self) -> None:
        self._socket.close()


_ADAPTERS = frozenset({(0x1D50, 0x606F), (0x1209, 0x2323), (0x1209, 0xCA01), (0x16D0, 0x10B8)})
_TO_ADAPTER = 0x41
_FROM_ADAPTER = 0xC1
_HOST_FORMAT, _BIT_TIMING, _MODE, _TIMING_LIMITS = 0, 1, 2, 4
_RESET, _START = 0, 1
_LITTLE_ENDIAN = struct.pack("<I", 0x0000BEEF)
_LIMITS = struct.Struct("<10I")
_HOST_FRAME = struct.Struct("<IIBBBB8s")
_RECEIVED = 0xFFFFFFFF
_IS_INPUT = 0x80
_KIND, _BULK = 0x03, 0x02
_SKIP_S = 0.05
_TIMED_OUT = frozenset({errno.ETIMEDOUT, 60, 110})


def bit_timing(limits: tuple[int, ...]) -> tuple[int, int, int, int, int]:
    _, clock, *ranges = limits
    first_min, first_max, second_min, second_max, _, scale_min, scale_max, scale_step = ranges
    best: tuple[float, tuple[int, int, int, int, int]] | None = None
    for quanta in range(8, 26):
        scale, rest = divmod(clock, WORKSTATION_LIMITS.can_bit_rate * quanta)
        second = max(1, round(quanta / 8))
        first = quanta - 1 - second
        fits = (
            rest == 0
            and scale_min <= scale <= scale_max
            and (scale - scale_min) % max(1, scale_step) == 0
            and first_min <= first <= first_max
            and second_min <= second <= second_max
        )
        off = abs((1 + first) / quanta - 0.875)
        if fits and (best is None or off <= best[0]):
            best = off, (1, first - 1, second, 1, scale)
    if best is None:
        raise OSError(errno.ENOTSUP, "This CAN adapter can't run at 1 Mbit/s.")
    return best[1]


class UsbCanBoards:
    def __init__(self) -> None:
        self._serials: dict[str, str | None] = {}

    def _adapters(self) -> list[Any]:
        libusb: Any = import_module("libusb_package")
        core: Any = import_module("usb.core")
        found = core.find(find_all=True, backend=libusb.get_libusb1_backend())
        return [adapter for adapter in found or () if (adapter.idVendor, adapter.idProduct) in _ADAPTERS]

    def present(self) -> list[Board]:
        try:
            adapters = {_place(adapter): adapter for adapter in self._adapters()}
        except (OSError, ValueError):
            return []
        self._serials = {
            place: self._serials[place] if place in self._serials else _serial(adapter)
            for place, adapter in adapters.items()
        }
        return _boards((serial, place) for place, serial in self._serials.items())

    def open(self, board: Board) -> CanLink:
        for adapter in self._adapters():
            if _place(adapter) == board.device:
                return _UsbCanLink(adapter)
        raise OSError(errno.ENODEV, f"{board.device} isn't here.")


def _place(adapter: Any) -> str:
    return f"usb-can:{adapter.bus}:{adapter.address}"


def _serial(adapter: Any) -> str | None:
    try:
        return adapter.serial_number or None
    except (OSError, ValueError):
        return None


def _input(adapter: Any) -> tuple[int, int]:
    for endpoint in adapter.get_active_configuration()[(0, 0)]:
        if endpoint.bEndpointAddress & _IS_INPUT and endpoint.bmAttributes & _KIND == _BULK:
            return endpoint.bEndpointAddress, endpoint.wMaxPacketSize
    raise OSError(errno.ENODEV, "This CAN adapter has nothing to read from.")


class _UsbCanLink:
    def __init__(self, adapter: Any) -> None:
        self._adapter = adapter
        self._waiting: list[CanFrame] = []
        util: Any = import_module("usb.util")
        try:
            util.claim_interface(adapter, 0)
            self._input, self._packet_size = _input(adapter)
            adapter.ctrl_transfer(_TO_ADAPTER, _HOST_FORMAT, 1, 0, _LITTLE_ENDIAN)
            self._set_mode(_RESET)
            limits = adapter.ctrl_transfer(_FROM_ADAPTER, _TIMING_LIMITS, 0, 0, _LIMITS.size)
            timing = bit_timing(_LIMITS.unpack(bytes(limits)))
            adapter.ctrl_transfer(_TO_ADAPTER, _BIT_TIMING, 0, 0, struct.pack("<5I", *timing))
            self._set_mode(_START)
        except (OSError, struct.error) as error:
            self._let_go()
            if isinstance(error, OSError) and error.errno in (errno.EBUSY, errno.EACCES):
                raise BoardBusyError(None) from None
            raise OSError(*error.args) from None

    def _set_mode(self, mode: int) -> None:
        self._adapter.ctrl_transfer(_TO_ADAPTER, _MODE, 0, 0, struct.pack("<II", mode, 0))

    def receive(self, timeout_s: float) -> CanFrame | None:
        if not self._waiting:
            try:
                timeout_ms = max(1, int(timeout_s * 1000))
                raw = bytes(self._adapter.read(self._input, self._packet_size, timeout_ms))
            except OSError as error:
                if error.errno in _TIMED_OUT:
                    return None
                raise OSError(*error.args) from None
            whole = len(raw) - len(raw) % _HOST_FRAME.size
            for echo, frame, length, _, _, _, data in _HOST_FRAME.iter_unpack(raw[:whole]):
                if echo == _RECEIVED and not frame & _SPECIAL_FRAME:
                    self._waiting.append((frame, data[:length]))
        return self._waiting.pop(0) if self._waiting else None

    def skip(self) -> None:
        until = time.monotonic() + _SKIP_S
        while time.monotonic() < until and self.receive(0.001) is not None:
            self._waiting.clear()
        self._waiting.clear()

    def _let_go(self) -> None:
        util: Any = import_module("usb.util")
        with suppress(OSError):
            util.dispose_resources(self._adapter)

    def close(self) -> None:
        with suppress(OSError):
            self._set_mode(_RESET)
        self._let_go()
