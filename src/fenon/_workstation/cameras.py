"""The cameras a person placed on the bench: which one stands where, and the latest picture from each.

A camera is opened only once the person has said where it stands, so its light never comes on by itself.
Each open camera has its own thread. A picture counts as live only while it's fresh when someone asks, and
not once its thread has ended, whatever ended it.
Computers know a USB camera only by its name, so two of the same model are told apart by the order they're
found in; the person sees each picture before recording.
"""

from __future__ import annotations

import itertools
import os
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Literal, Protocol

from pydantic import BaseModel, ValidationError

from .config import WORKSTATION_LIMITS
from .video import Frame, as_recorded, cameras_here, jpeg, watch

CameraView = Literal["scene", "above", "side", "wrist", "left-wrist"]
CameraStatus = Literal["found", "opening", "live", "silent", "missing"]


@dataclass(frozen=True)
class CameraDevice:
    id: str
    name: str
    address: str = field(compare=False, default="")


class CameraFeeds(Protocol):
    def present(self) -> list[CameraDevice]: ...
    def pictures(self, camera: CameraDevice, stop: Event) -> Iterator[Frame]: ...


@dataclass(frozen=True)
class CameraReading:
    id: str
    name: str
    view: CameraView | None
    status: CameraStatus
    width: int | None = None
    height: int | None = None


@dataclass(frozen=True)
class Picture:
    at: float
    frame: Frame
    source: int


class _Saved(BaseModel):
    cameras: dict[CameraView, str] = {}


def named(found: list[tuple[str, str]]) -> list[CameraDevice]:
    seen: Counter[str] = Counter()
    devices: list[CameraDevice] = []
    for name, address in found:
        seen[name] += 1
        devices.append(CameraDevice(f"{name}#{seen[name]}", name, address))
    return devices


class UsbCameras:
    def present(self) -> list[CameraDevice]:
        return named(cameras_here())

    def pictures(self, camera: CameraDevice, stop: Event) -> Iterator[Frame]:
        return watch(camera.address, stop)


@dataclass
class _Camera:
    device: CameraDevice
    stop: Event = field(default_factory=Event)
    thread: Thread | None = None
    picture: Picture | None = None
    failed: bool = False
    opening: int = field(default_factory=itertools.count().__next__)


class Cameras:
    def __init__(
        self, feeds: CameraFeeds, path: Path, *, monotonic: Callable[[], float] = time.monotonic
    ) -> None:
        self._feeds = feeds
        self._path = path
        self._monotonic = monotonic
        self._lock = Lock()
        self._found: list[CameraDevice] = []
        self._open: dict[str, _Camera] = {}
        self._leaving: list[_Camera] = []
        self._saving = Lock()
        self._stop = Event()
        self._search: Thread | None = None
        try:
            self._views = _Saved.model_validate_json(path.read_bytes()).cameras
        except (OSError, ValidationError):
            self._views: dict[CameraView, str] = {}

    def start(self) -> None:
        self._search = Thread(target=self._search_loop, name="fenon-camera-search", daemon=True)
        self._search.start()

    def close(self) -> None:
        self._stop.set()
        with self._lock:
            cameras = [*self._open.values(), *self._leaving]
            self._open.clear()
        for camera in cameras:
            camera.stop.set()
        for thread in (self._search, *(camera.thread for camera in cameras)):
            if thread is not None:
                thread.join(WORKSTATION_LIMITS.stop_timeout_s)

    def put(self, camera: str, view: CameraView | None) -> None:
        with self._lock:
            if view is not None and all(device.id != camera for device in self._found):
                return
            views = self._views.copy()
            for at, other in self._views.items():
                if other == camera or at == view:
                    del views[at]
            if view is not None:
                views[view] = camera
            self._views = views
        with self._saving, suppress(OSError):
            self._save(views)
        self._follow()

    def readings(self) -> list[CameraReading]:
        with self._lock:
            views: dict[str, CameraView] = {}
            for view, camera in self._views.items():
                views[camera] = view
            found = {device.id: device for device in self._found}
            missing = [
                CameraDevice(camera, camera.rpartition("#")[0]) for camera in views if camera not in found
            ]
            return [self._reading(device, views.get(device.id)) for device in (*self._found, *missing)]

    def are_live(self) -> bool:
        placed = [camera for camera in self.readings() if camera.view is not None]
        return bool(placed) and all(camera.status == "live" for camera in placed)

    def _reading(self, device: CameraDevice, view: CameraView | None) -> CameraReading:
        camera = self._open.get(device.id)
        if view is None:
            return CameraReading(device.id, device.name, None, "found")
        if device not in self._found:
            return CameraReading(device.id, device.name, view, "missing")
        picture = camera.picture if camera else None
        if picture is None:
            return CameraReading(
                device.id, device.name, view, "silent" if camera and camera.failed else "opening"
            )
        is_fresh = self._monotonic() - picture.at <= WORKSTATION_LIMITS.camera_silence_s
        is_live = is_fresh and camera is not None and not camera.failed
        size = picture.frame.width, picture.frame.height
        return CameraReading(device.id, device.name, view, "live" if is_live else "silent", *size)

    def pictures(self) -> dict[CameraView, Picture]:
        with self._lock:
            return {
                view: camera.picture
                for view, name in self._views.items()
                if (camera := self._open.get(name)) is not None and camera.picture is not None
            }

    def _save(self, views: dict[CameraView, str]) -> None:
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self._path.parent, delete=False) as stream:
            stream.write(_Saved(cameras=views).model_dump_json().encode())
        try:
            os.replace(stream.name, self._path)
        except OSError:
            Path(stream.name).unlink(missing_ok=True)
            raise

    def _search_loop(self) -> None:
        while not self._stop.is_set():
            found = self._feeds.present()
            with self._lock:
                self._found = found
            self._follow()
            self._stop.wait(WORKSTATION_LIMITS.camera_retry_s)

    def _follow(self) -> None:
        with self._lock:
            if self._stop.is_set():
                return
            wanted = {device.id: device for device in self._found if device.id in self._views.values()}
            for name, camera in list(self._open.items()):
                gone = name not in wanted or wanted[name].address != camera.device.address
                if gone or (camera.thread is not None and not camera.thread.is_alive()):
                    camera.stop.set()
                    self._leaving.append(self._open.pop(name))
            self._leaving = [camera for camera in self._leaving if camera.thread and camera.thread.is_alive()]
            still_open = {camera.device.address for camera in self._leaving}
            for name, device in wanted.items():
                if name not in self._open and device.address not in still_open:
                    camera = self._open[name] = _Camera(device)
                    camera.thread = Thread(
                        target=self._read, args=(camera,), name=f"fenon-camera-{name}", daemon=True
                    )
                    camera.thread.start()

    def _read(self, camera: _Camera) -> None:
        with suppress(Exception):
            for frame in self._feeds.pictures(camera.device, camera.stop):
                if camera.stop.is_set():
                    return
                picture = Picture(self._monotonic(), as_recorded(frame), camera.opening)
                with self._lock:
                    camera.picture = picture
        camera.failed = True
        camera.stop.wait(WORKSTATION_LIMITS.camera_retry_s)


class Previews:
    def __init__(self) -> None:
        self._sent: dict[CameraView, float] = {}

    def fresh(self, pictures: dict[CameraView, Picture]) -> list[tuple[CameraView, bytes]]:
        new: list[tuple[CameraView, bytes]] = []
        for view, picture in pictures.items():
            if self._sent.get(view) != picture.at:
                self._sent[view] = picture.at
                new.append((view, jpeg(picture.frame)))
        return new
