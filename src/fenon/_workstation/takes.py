"""Takes: what the robot arms did, what they were told and what every camera saw, 30 times a second.

A take is a folder on this computer: ``take.json``, ``signals.jsonl`` with one line per moment, and one MP4
per camera with exactly one picture per line. Every moment has a fresh reading from each robot arm and a
fresh picture from each camera, or the take ends there and says why; a gap is never filled with an old one.
Positions are motor ticks, and ``take.json`` keeps each arm's calibrated ranges, so they can be turned into
angles later. Until the person has said whether it worked, a take waits in ``unanswered``; one left there by
an earlier run is thrown away by ``start``, which runs only once no other workstation can be.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Literal, Protocol

from pydantic import BaseModel, ValidationError

from .cameras import CameraView, Picture
from .config import WORKSTATION_LIMITS
from .rig import PairSample
from .video import Movie

TakeProblem = Literal["arm", "camera", "disk", "too_long"]
RecorderStep = Literal["idle", "recording", "check"]
_UNANSWERED = "unanswered"


class TakeArm(BaseModel):
    side: Literal["left", "middle", "right"]
    follower: str
    leader: str
    ranges: dict[str, tuple[int, int]]


class Take(BaseModel):
    version: Literal[1] = 1
    number: int
    task: str
    recorded_at: datetime
    hz: int
    frames: int
    arms: list[TakeArm]
    cameras: list[CameraView]
    problem: TakeProblem | None = None
    worked: bool | None = None


@dataclass(frozen=True)
class RecorderState:
    step: RecorderStep = "idle"
    number: int | None = None
    seconds: float = 0.0
    problem: TakeProblem | None = None


class Bench(Protocol):
    def sample(self, follower: str) -> PairSample | None: ...


class Recorder:
    def __init__(
        self,
        bench: Bench,
        pictures: Callable[[], Mapping[CameraView, Picture]],
        folder: Path,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._bench = bench
        self._pictures = pictures
        self._folder = folder
        self._monotonic = monotonic
        self._lock = Lock()
        self._state = RecorderState()
        self._finish = Event()
        self._thread: Thread | None = None
        self._takes: dict[int, Take] = {}
        self._changes = 0

    def start(self) -> None:
        with self._lock:
            shutil.rmtree(self._folder / _UNANSWERED, ignore_errors=True)
            self._takes = {take.number: take for take in self._kept()}
            self._changes += 1

    @property
    def state(self) -> RecorderState:
        with self._lock:
            return self._state

    @property
    def takes(self) -> tuple[int, list[Take]]:
        with self._lock:
            return self._changes, sorted(self._takes.values(), key=lambda take: take.number)

    def record(self, task: str, arms: list[TakeArm], cameras: list[CameraView]) -> None:
        with self._lock:
            if self._state.step != "idle" or not arms or not cameras or not task.strip():
                return
            if len(self._takes) >= WORKSTATION_LIMITS.takes_per_project:
                return
            number = max(self._takes, default=0) + 1
            take = Take(
                number=number,
                task=task.strip(),
                recorded_at=datetime.now(UTC),
                hz=WORKSTATION_LIMITS.take_hz,
                frames=0,
                arms=arms,
                cameras=cameras,
            )
            self._state = RecorderState("recording", number)
            self._finish.clear()
            self._thread = Thread(target=self._record, args=(take,), name="fenon-take", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._finish.set()

    def answer(self, number: int, worked: bool | None) -> None:
        with self._lock:
            if self._state.step != "check" or self._state.number != number:
                return
            unanswered = self._folder / _UNANSWERED
            if worked is None or not self._state.seconds:
                shutil.rmtree(unanswered, ignore_errors=True)
            else:
                take = Take.model_validate_json((unanswered / "take.json").read_bytes())
                take.worked = worked and take.problem is None
                _write(unanswered / "take.json", take.model_dump_json(indent=2))
                os.replace(unanswered, self._place(number))
                self._takes[number] = take
                self._changes += 1
            self._state = RecorderState()

    def delete(self, number: int) -> None:
        with self._lock:
            if number in self._takes:
                shutil.rmtree(self._place(number), ignore_errors=True)
                del self._takes[number]
                self._changes += 1

    def files(self, number: int) -> dict[str, Path]:
        with self._lock:
            is_waiting = self._state.step == "check" and self._state.number == number
            if not is_waiting and number not in self._takes:
                return {}
            folder = self._folder / _UNANSWERED if is_waiting else self._place(number)
        return {path.name: path for path in sorted(folder.iterdir()) if path.suffix in (".mp4", ".jsonl")}

    def close(self) -> None:
        self._finish.set()
        if self._thread is not None:
            self._thread.join(WORKSTATION_LIMITS.stop_timeout_s)

    def _place(self, number: int) -> Path:
        return self._folder / f"take-{number:03}"

    def _kept(self) -> list[Take]:
        takes: list[Take] = []
        for path in self._folder.glob("take-*/take.json"):
            with suppress(OSError, ValidationError):
                takes.append(Take.model_validate_json(path.read_bytes()))
        return takes

    def _record(self, take: Take) -> None:
        folder = self._folder / _UNANSWERED
        try:
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir(mode=0o700, parents=True)
            take.frames, take.problem = self._write_moments(take, folder)
            _write(folder / "take.json", take.model_dump_json(indent=2))
        except (OSError, ValueError):
            take.frames, take.problem = 0, "disk"
        with self._lock:
            self._state = RecorderState("check", take.number, take.frames / take.hz, take.problem)

    def _write_moments(self, take: Take, folder: Path) -> tuple[int, TakeProblem | None]:
        videos: dict[CameraView, Movie] = {}
        began, index, problem = self._monotonic(), 0, None
        try:
            with (folder / "signals.jsonl").open("w") as signals:
                while not self._finish.is_set():
                    now = self._monotonic()
                    samples = {arm.follower: self._bench.sample(arm.follower) for arm in take.arms}
                    pictures = self._pictures()
                    problem = _missing(take, samples, pictures, now)
                    if problem is None and index >= WORKSTATION_LIMITS.longest_take_s * take.hz:
                        problem = "too_long"
                    if problem is not None:
                        break
                    for view in take.cameras:
                        frame = pictures[view].frame
                        if view not in videos:
                            videos[view] = Movie(folder / f"{view}.mp4", frame.width, frame.height)
                        videos[view].add(frame, index)
                    signals.write(_line(index, take, samples))
                    index += 1
                    with self._lock:
                        self._state = RecorderState("recording", take.number, index / take.hz)
                    self._finish.wait(max(0.0, began + index / take.hz - self._monotonic()))
        finally:
            for video in videos.values():
                video.close()
        return index, problem


def _missing(
    take: Take, samples: Mapping[str, PairSample | None], pictures: Mapping[CameraView, Picture], now: float
) -> TakeProblem | None:
    if any(
        sample is None or now - sample.at > WORKSTATION_LIMITS.sample_max_age_s for sample in samples.values()
    ):
        return "arm"
    for view in take.cameras:
        picture = pictures.get(view)
        if picture is None or now - picture.at > WORKSTATION_LIMITS.picture_max_age_s:
            return "camera"
    return None


def _line(index: int, take: Take, samples: Mapping[str, PairSample | None]) -> str:
    arms = {
        arm.side: {"state": sample.joints, "action": sample.goals}
        for arm in take.arms
        if (sample := samples[arm.follower]) is not None
    }
    return json.dumps({"t": round(index / take.hz, 4), "arms": arms}, separators=(",", ":")) + "\n"


def _write(path: Path, text: str) -> None:
    part = path.with_name(path.name + ".part")
    part.write_text(text)
    os.replace(part, path)
