"""The USB-CAN adapters an arm can be behind, on macOS and Linux: finding, opening and listening.

Nothing here can send a CAN message: a link only listens. The adapter does acknowledge what it hears, as every
node on a CAN bus must, or an arm alone with it would never get a message through.

``receive`` returns everything that has arrived, each message with the moment it came (``time.monotonic``),
so a reader that fell behind is up to date after one call. Linux says when each message came. A USB adapter
doesn't, but holds only a few; when nobody has read it for a while, or a read itself got stuck, what it holds
is thrown away.

On Linux the kernel owns the adapter as a network interface that only an administrator can switch on, so one
that is off is a ``BoardDownError`` naming it. On macOS there is no driver, so this speaks to the adapter over
USB: the ``gs_usb`` protocol of candleLight firmware, as the Linux kernel's ``gs_usb.c`` has it. Every failure
of an opened adapter is an ``OSError``.
"""

from __future__ import annotations

import errno
import math
import socket
import struct
import sys
import time
from collections import Counter
from collections.abc import Iterable
from contextlib import suppress
from importlib import import_module
from pathlib import Path
from threading import Lock, Thread
from typing import Any, NamedTuple, Protocol

from .config import WORKSTATION_LIMITS
from .piper import PIPER_FRAMES
from .ports import Board, BoardBusyError


class CanMessage(NamedTuple):
    frame: int
    data: bytes
    at: float


class CanLink(Protocol):
    def receive(self, timeout_s: float) -> list[CanMessage]: ...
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


class _Names:
    def __init__(self) -> None:
        self._shared: set[str] = set()

    def boards(self, found: Iterable[tuple[str | None, str]]) -> list[Board]:
        found = list(found)
        counts = Counter(serial for serial, _ in found if serial)
        self._shared.update(serial for serial, count in counts.items() if count > 1)
        return [
            Board(
                f"piper-{serial if serial and serial not in self._shared else device}",
                device,
                serial,
                kind="piper",
            )
            for serial, device in found
        ]


_CAN_INTERFACE = "280"
_INTERFACE_IS_UP = 1
_FRAME = struct.Struct("=IB3x8s")
_SPECIAL_FRAME = 0xE0000000
_MOST_AT_ONCE = 4096
_SO_TIMESTAMPNS = 35
_TIMESPEC = struct.Struct("@ll")
_NOTE_SPACE = 64


class KernelCanBoards:
    def __init__(self, interfaces: Path = Path("/sys/class/net")) -> None:
        self._interfaces = interfaces
        self._names = _Names()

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
        return self._names.boards(found)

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
            self._socket.setsockopt(can.SOL_SOCKET, _SO_TIMESTAMPNS, 1)
            self._socket.bind((interface,))
        except OSError:
            self._socket.close()
            raise

    def receive(self, timeout_s: float) -> list[CanMessage]:
        heard: list[CanMessage] = []
        wait: float = timeout_s
        with suppress(TimeoutError, BlockingIOError):
            while len(heard) < _MOST_AT_ONCE:
                self._socket.settimeout(wait)
                raw, notes, _, _ = self._socket.recvmsg(_FRAME.size, _NOTE_SPACE)
                frame, length, data = _FRAME.unpack(raw)
                heard.append(CanMessage(frame, data[:length], _came_at(notes)))
                wait = 0
        return heard

    def close(self) -> None:
        self._socket.close()


def _came_at(notes: Iterable[tuple[int, int, bytes]]) -> float:
    now, clock = time.monotonic(), time.time()
    for _, kind, value in notes:
        if kind == _SO_TIMESTAMPNS and len(value) >= _TIMESPEC.size:
            seconds, nanoseconds = _TIMESPEC.unpack_from(value)
            return now - max(0.0, clock - seconds - nanoseconds / 1e9)
    return -math.inf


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
_NOTHING_MS = 1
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
        self._names = _Names()
        self._serials: dict[str, str | None] = {}
        self._asked: set[str] = set()
        self._lock = Lock()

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
        with self._lock:
            self._asked &= adapters.keys()
            self._serials = {place: serial for place, serial in self._serials.items() if place in adapters}
            new = adapters.keys() - self._asked
            self._asked |= new
        for place in new:
            Thread(target=self._ask, args=(place, adapters[place]), daemon=True).start()
        with self._lock:
            return self._names.boards((serial, place) for place, serial in sorted(self._serials.items()))

    def _ask(self, place: str, adapter: Any) -> None:
        serial = _serial(adapter)
        with self._lock:
            if place in self._asked:
                self._serials[place] = serial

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
        self._read_at = time.monotonic()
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
            self._read_at = time.monotonic()
        except (OSError, struct.error) as error:
            self._let_go()
            if isinstance(error, OSError) and error.errno in (errno.EBUSY, errno.EACCES):
                raise BoardBusyError(None) from None
            raise OSError(*error.args) from None

    def _set_mode(self, mode: int) -> None:
        self._adapter.ctrl_transfer(_TO_ADAPTER, _MODE, 0, 0, struct.pack("<II", mode, 0))

    def _packet(self, timeout_ms: int) -> bytes | None:
        try:
            return bytes(self._adapter.read(self._input, self._packet_size, timeout_ms))
        except OSError as error:
            if error.errno in _TIMED_OUT:
                return None
            raise OSError(*error.args) from None

    def receive(self, timeout_s: float) -> list[CanMessage]:
        started = time.monotonic()
        if started - self._read_at > WORKSTATION_LIMITS.can_stall_s:
            self._throw_away(started)
        heard: list[CanMessage] = []
        timeout_ms = max(_NOTHING_MS, int(timeout_s * 1000))
        until = started + timeout_s + WORKSTATION_LIMITS.can_catch_up_s
        while True:
            before = time.monotonic()
            packet = self._packet(timeout_ms)
            now = time.monotonic()
            if now - before > timeout_ms / 1000 + WORKSTATION_LIMITS.can_stall_s:
                heard.clear()
                self._throw_away(now)
                break
            if packet is None:
                break
            whole = len(packet) - len(packet) % _HOST_FRAME.size
            for echo, frame, length, _, _, _, data in _HOST_FRAME.iter_unpack(packet[:whole]):
                if echo == _RECEIVED and not frame & _SPECIAL_FRAME:
                    heard.append(CanMessage(frame, data[:length], before))
            if now > until:
                break
            timeout_ms = _NOTHING_MS
        self._read_at = time.monotonic()
        return heard

    def _throw_away(self, started: float) -> None:
        while self._packet(_NOTHING_MS) is not None:
            if time.monotonic() - started > WORKSTATION_LIMITS.can_stall_s:
                return

    def _let_go(self) -> None:
        util: Any = import_module("usb.util")
        with suppress(OSError):
            util.dispose_resources(self._adapter)

    def close(self) -> None:
        with suppress(OSError):
            self._set_mode(_RESET)
        self._let_go()
