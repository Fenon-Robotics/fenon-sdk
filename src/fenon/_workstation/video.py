"""Pictures from a USB camera, as small JPEGs for the page and as an MP4 with one picture per moment.

The only module here that uses PyAV. A computer's cameras come from its own system (AVFoundation or V4L2);
its screen isn't one of them, and on Linux neither are the extra nodes a camera has for its settings. A
camera is asked for 640x480 first, and pictures are made no wider than that.
"""

from __future__ import annotations

import struct
import sys
from collections.abc import Iterable, Iterator
from contextlib import suppress
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import Protocol, cast

import av
from av import CodecContext, VideoFrame
from av.device import enumerate_input_devices
from av.error import BlockingIOError as NoPictureYetError
from av.video.codeccontext import VideoCodecContext
from av.video.stream import VideoStream

from .config import WORKSTATION_LIMITS

Frame = VideoFrame

_SYSTEM = {"darwin": "avfoundation", "linux": "v4l2"}
_SCREEN = "Capture screen"
_SIZES = ("640x480", "1280x720", None)
_QUERY_CAPABILITY = 0x80685600
_CAPABILITY_BYTES = 104
_CAPABILITIES_AT = 84
_HAS_OWN_CAPABILITIES = 0x80000000
_VIDEO_CAPTURE = 0x00000001
_TICK = Fraction(1, WORKSTATION_LIMITS.take_hz)
_WARM_UP_SIZE = 64


class _Packet(Protocol):
    def __bytes__(self) -> bytes: ...


class _Encoder(Protocol):
    def encode(self, frame: VideoFrame | None = None) -> Iterable[_Packet]: ...


class _Container(Protocol):
    def add_stream(self, codec: str, rate: int) -> VideoStream: ...
    def mux(self, packets: _Packet) -> None: ...
    def close(self) -> None: ...


def cameras_here() -> list[tuple[str, str]]:
    system = _SYSTEM.get(sys.platform)
    if system is None:
        return []
    try:
        found = enumerate_input_devices(system)
    except (OSError, ValueError):
        return []
    return [
        (device.description, device.name)
        for device in found
        if ("video" in device.media_types or (system == "v4l2" and _takes_pictures(device.name)))
        and not device.description.startswith(_SCREEN)
    ]


def _takes_pictures(device: str) -> bool:
    if sys.platform != "linux":
        return False
    import fcntl

    answer = bytearray(_CAPABILITY_BYTES)
    try:
        with open(device, "rb", buffering=0) as node:
            fcntl.ioctl(node, _QUERY_CAPABILITY, answer)
    except OSError:
        return False
    return can_capture(bytes(answer))


def can_capture(answer: bytes) -> bool:
    whole, own = struct.unpack_from("<II", answer, _CAPABILITIES_AT)
    return bool((own if whole & _HAS_OWN_CAPABILITIES else whole) & _VIDEO_CAPTURE)


def watch(address: str, stop: Event) -> Iterator[Frame]:
    system = _SYSTEM[sys.platform]
    source, patience = None, WORKSTATION_LIMITS.camera_open_s
    for size in _SIZES:
        options = {"framerate": str(WORKSTATION_LIMITS.take_hz)}
        if size is not None:
            options["video_size"] = size
        try:
            source = av.open(address, format=system, options=options, timeout=patience)
            break
        except OSError:
            if size is None:
                raise
    if source is None:
        return
    with source:
        while not stop.is_set():
            try:
                yield from source.decode(video=0)
                return
            except NoPictureYetError:
                stop.wait(WORKSTATION_LIMITS.camera_pause_s)


def as_recorded(frame: Frame) -> Frame:
    width = min(frame.width, WORKSTATION_LIMITS.picture_width) // 2 * 2
    height = round(frame.height * width / frame.width / 2) * 2
    return frame.reformat(width, height, "yuv420p")


def jpeg(frame: Frame) -> bytes:
    width = min(frame.width, WORKSTATION_LIMITS.preview_width) // 2 * 2
    height = round(frame.height * width / frame.width / 2) * 2
    small = frame.reformat(width, height, "yuvj420p")
    small.pts, small.time_base = 0, _TICK
    context = cast(VideoCodecContext, CodecContext.create("mjpeg", "w"))
    context.width, context.height, context.pix_fmt, context.time_base = width, height, "yuvj420p", _TICK
    encoder = cast(_Encoder, context)
    return b"".join(bytes(packet) for packet in (*encoder.encode(small), *encoder.encode()))


class Movie:
    def __init__(self, path: Path, width: int, height: int) -> None:
        output = cast(_Container, av.open(str(path), "w", format="mp4"))
        stream = output.add_stream("libx264", WORKSTATION_LIMITS.take_hz)
        stream.width, stream.height, stream.pix_fmt = width, height, "yuv420p"
        stream.options = {"preset": "veryfast", "crf": "20"}
        self.size = width, height
        self._encoder = cast(_Encoder, stream)
        self._output = output

    def add(self, frame: Frame, index: int) -> None:
        if (frame.width, frame.height) != self.size:
            raise ValueError("The camera changed its picture size.")
        copy = VideoFrame(frame.width, frame.height, "yuv420p")
        for plane, seen in zip(copy.planes, frame.planes, strict=True):
            plane.update(bytes(seen))
        copy.pts, copy.time_base = index, _TICK
        self._mux(self._encoder.encode(copy))

    def close(self) -> None:
        try:
            self._mux(self._encoder.encode())
        finally:
            self._output.close()

    def _mux(self, packets: Iterable[_Packet]) -> None:
        for packet in packets:
            self._output.mux(packet)


def warm_up() -> None:
    with suppress(Exception), TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        movie = Movie(Path(folder) / "warm-up.mp4", _WARM_UP_SIZE, _WARM_UP_SIZE)
        movie.add(VideoFrame(_WARM_UP_SIZE, _WARM_UP_SIZE, "yuv420p"), 0)
        movie.close()
