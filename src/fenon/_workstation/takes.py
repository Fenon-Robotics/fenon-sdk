"""Takes: what the robot arms did, what they were told and what every camera saw, 30 times a second.

A take is a folder on this computer: ``take.json``, ``signals.jsonl`` with one line per moment, and one MP4
per camera with exactly one picture per line. A camera and an arm run on their own clocks, so a moment takes
the latest reading of each: at most a fifth of a second old, and never the same one more than five times
running. When one can't keep that up, or this computer falls behind, the take ends there and says why. The
films are opened before the first moment: the first one after an install takes longer than a take may lag.

Positions are motor ticks, and ``take.json`` keeps each arm's calibrated ranges, so they can be turned into
angles later. Until the person has said whether it worked, a take waits in ``unanswered``; one left there by
an earlier run is thrown away by ``start``, which runs only once no other workstation can be. Disk work has
its own lock, so nobody asking for ``state`` or ``takes`` waits for it.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Lock, Thread
from typing import BinaryIO, Literal, Protocol
from uuid import uuid4

from pydantic import BaseModel, ValidationError

from .cameras import CameraView, Picture
from .config import WORKSTATION_LIMITS
from .rig import PairSample
from .video import Movie

TakeProblem = Literal["arm", "camera", "computer", "disk", "too_long"]
RecorderStep = Literal["idle", "recording", "check"]
_UNANSWERED = "unanswered"
_DELETED = "deleted-"


class TakeArm(BaseModel):
    side: Literal["left", "middle", "right"]
    follower: str
    leader: str
    ranges: dict[str, tuple[int, int]]


class Take(BaseModel):
    version: Literal[1] = 1
    id: str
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
    taken: Take | None = None
    is_full: bool = False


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
        self._disk = Lock()
        self._state = RecorderState()
        self._finish = Event()
        self._thread: Thread | None = None
        self._takes: dict[int, Take] = {}
        self._changes = 0
        self._is_closed = False

    def start(self) -> None:
        with self._disk:
            for left in (self._folder / _UNANSWERED, *self._folder.glob(f"{_DELETED}*")):
                shutil.rmtree(left, ignore_errors=True)
            takes = {take.number: take for take in self._kept()}
        with self._lock:
            self._takes = takes
            self._changes += 1

    @property
    def state(self) -> RecorderState:
        with self._lock:
            return replace(self._state, is_full=len(self._takes) >= WORKSTATION_LIMITS.takes_per_project)

    @property
    def takes(self) -> tuple[int, list[Take]]:
        with self._lock:
            return self._changes, sorted(self._takes.values(), key=lambda take: take.number)

    def record(self, task: str, arms: list[TakeArm], cameras: list[CameraView]) -> None:
        with self._lock:
            if self._is_closed or self._state.step != "idle" or not arms or not cameras or not task.strip():
                return
            if len(self._takes) >= WORKSTATION_LIMITS.takes_per_project:
                return
            number = max((*self._takes, *self._taken_numbers()), default=0) + 1
            take = Take(
                id=uuid4().hex,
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

    def answer(self, take_id: str, worked: bool | None) -> None:
        with self._disk:
            with self._lock:
                taken = self._state.taken if self._state.step == "check" else None
                is_waiting = taken is not None and taken.id == take_id
                is_empty = not self._state.seconds
                kept = self._find(take_id)
            if is_waiting and (worked is None or is_empty):
                shutil.rmtree(self._folder / _UNANSWERED, ignore_errors=True)
                take = None
            elif is_waiting and taken is not None and worked is not None:
                take = self._keep(taken.number, worked)
            elif kept is not None and worked is not None:
                take = kept.model_copy(update={"worked": worked and kept.problem is None})
                _write(self._place(kept.number) / "take.json", take.model_dump_json(indent=2))
            else:
                return
            with self._lock:
                if is_waiting:
                    self._state = RecorderState()
                if take is not None:
                    self._takes = {**self._takes, take.number: take}
                    self._changes += 1

    def _find(self, take_id: str) -> Take | None:
        return next((take for take in self._takes.values() if take.id == take_id), None)

    def _keep(self, number: int, worked: bool) -> Take:
        unanswered = self._folder / _UNANSWERED
        take = Take.model_validate_json((unanswered / "take.json").read_bytes())
        take.worked = worked and take.problem is None
        _write(unanswered / "take.json", take.model_dump_json(indent=2))
        os.replace(unanswered, self._place(number))
        return take

    def delete(self, take_id: str) -> None:
        with self._disk:
            with self._lock:
                take = self._find(take_id)
            if take is None:
                return
            leaving = self._folder / f"{_DELETED}{take.number:03}"
            shutil.rmtree(leaving, ignore_errors=True)
            os.replace(self._place(take.number), leaving)
            shutil.rmtree(leaving, ignore_errors=True)
            with self._lock:
                self._takes = {at: other for at, other in self._takes.items() if at != take.number}
                self._changes += 1

    def files(self, take_id: str) -> dict[str, BinaryIO]:
        with self._disk:
            with self._lock:
                taken = self._state.taken if self._state.step == "check" else None
                kept = self._find(take_id)
            if taken is not None and taken.id == take_id:
                folder = self._folder / _UNANSWERED
            elif kept is not None:
                folder = self._place(kept.number)
            else:
                return {}
            paths = [path for path in sorted(folder.iterdir()) if path.suffix in (".mp4", ".jsonl")]
            return {path.name: path.open("rb") for path in paths}

    def close(self) -> None:
        with self._lock:
            self._is_closed = True
        self._finish.set()
        if self._thread is not None:
            self._thread.join(WORKSTATION_LIMITS.longest_save_take_s)

    def _taken_numbers(self) -> list[int]:
        names = [path.name.removeprefix("take-") for path in self._folder.glob("take-*")]
        return [int(name) for name in names if name.isdecimal()]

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
            self._state = RecorderState("check", take.number, take.frames / take.hz, take.problem, take)

    def _write_moments(self, take: Take, folder: Path) -> tuple[int, TakeProblem | None]:
        videos: dict[CameraView, Movie] = {}
        sources = _Sources()
        index, problem = 0, None
        try:
            for view, picture in self._pictures().items():
                if view in take.cameras:
                    videos[view] = Movie(folder / f"{view}.mp4", picture.frame.width, picture.frame.height)
            began = self._monotonic()
            with (folder / "signals.jsonl").open("w") as signals:
                while not self._finish.is_set():
                    now = self._monotonic()
                    samples = {arm.follower: self._bench.sample(arm.follower) for arm in take.arms}
                    pictures = self._pictures()
                    if index >= WORKSTATION_LIMITS.longest_take_s * take.hz:
                        problem = "too_long"
                    elif (now - began) * take.hz - index > WORKSTATION_LIMITS.late_moments:
                        problem = "computer"
                    elif not sources.has_fresh_arms(samples, now):
                        problem = "arm"
                    elif not sources.has_fresh_pictures(take.cameras, pictures, now):
                        problem = "camera"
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


class _Sources:
    def __init__(self) -> None:
        self._last: dict[str, tuple[float, int]] = {}
        self._cameras: dict[CameraView, Picture] = {}

    def has_fresh_arms(self, samples: Mapping[str, PairSample | None], now: float) -> bool:
        oldest, uses = WORKSTATION_LIMITS.sample_max_age_s, WORKSTATION_LIMITS.sample_uses
        return all(
            sample is not None and self._is_fresh(f"arm {arm}", sample.at, now, oldest, uses)
            for arm, sample in samples.items()
        )

    def has_fresh_pictures(
        self, views: list[CameraView], pictures: Mapping[CameraView, Picture], now: float
    ) -> bool:
        oldest, uses = WORKSTATION_LIMITS.picture_max_age_s, WORKSTATION_LIMITS.picture_uses
        return all(
            view in pictures
            and self._cameras.setdefault(view, pictures[view]).source == pictures[view].source
            and self._is_fresh(view, pictures[view].at, now, oldest, uses)
            for view in views
        )

    def _is_fresh(self, source: str, at: float, now: float, oldest: float, uses: int) -> bool:
        last, used = self._last.get(source, (-1.0, 0))
        used = used + 1 if last == at else 1
        self._last[source] = at, used
        return now - at <= oldest and used <= uses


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
