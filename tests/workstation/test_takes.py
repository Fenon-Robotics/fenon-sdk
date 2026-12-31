"""Cameras and takes: one picture and one reading per moment, no gap ever filled, and nothing kept unasked."""

import json
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import av
import pytest

from fenon._workstation import cameras as cameras_module
from fenon._workstation.cameras import CameraReading, Cameras, Previews
from fenon._workstation.config import WorkstationLimits
from fenon._workstation.motors import SO101_JOINTS
from fenon._workstation.pretend import PretendCameras
from fenon._workstation.rig import PairSample
from fenon._workstation.takes import Recorder, TakeArm

FIRST, SECOND = "Pretend camera#1", "Pretend camera#2"
ARM = TakeArm(side="middle", follower="ROBOT", leader="HAND", ranges={"gripper": (2000, 3000)})


class Bench:
    def __init__(self) -> None:
        self.is_answering = True
        self._last = time.monotonic()

    def sample(self, follower: str) -> PairSample | None:
        if self.is_answering:
            self._last = time.monotonic()
        goals = dict.fromkeys(SO101_JOINTS, 2100)
        return PairSample(self._last, dict.fromkeys(SO101_JOINTS, 2048), goals)


@pytest.fixture
def feeds() -> PretendCameras:
    return PretendCameras()


@pytest.fixture
def cameras(feeds: PretendCameras, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Cameras]:
    quick = WorkstationLimits(camera_retry_s=0.02, camera_silence_s=0.2)
    monkeypatch.setattr(cameras_module, "WORKSTATION_LIMITS", quick)
    cameras = Cameras(feeds, tmp_path / "cameras.json")
    cameras.start()
    until(lambda: len(cameras.readings()) == 2)
    yield cameras
    cameras.close()


@pytest.fixture
def bench() -> Bench:
    return Bench()


@pytest.fixture
def recorder(bench: Bench, cameras: Cameras, tmp_path: Path) -> Iterator[Recorder]:
    recorder = Recorder(bench, cameras.pictures, tmp_path / "takes")
    recorder.start()
    yield recorder
    recorder.close()


def until(wanted: Callable[[], bool]) -> None:
    ends = time.monotonic() + 8
    while time.monotonic() < ends:
        if wanted():
            return
        time.sleep(0.005)
    pytest.fail("Never happened.")


def reading(cameras: Cameras, camera: str) -> CameraReading:
    return next(found for found in cameras.readings() if found.id == camera)


def record(recorder: Recorder, cameras: Cameras, seconds: float = 0.4) -> None:
    cameras.put(FIRST, "scene")
    cameras.put(SECOND, "wrist")
    until(lambda: len(cameras.pictures()) == 2)
    recorder.record("Move the cube", [ARM], ["scene", "wrist"])
    until(lambda: recorder.state.seconds >= seconds or recorder.state.step == "check")


def test_no_camera_is_opened_until_the_person_says_where_it_stands(feeds: PretendCameras, cameras: Cameras):
    time.sleep(0.1)
    assert feeds.opened == []
    cameras.put(SECOND, "above")
    until(lambda: reading(cameras, SECOND).status == "live")
    assert feeds.opened == [SECOND]
    assert reading(cameras, FIRST).status == "found"
    cameras.put(SECOND, None)
    assert reading(cameras, SECOND).status == "found"
    assert cameras.pictures() == {}


def test_a_place_holds_one_camera_and_is_remembered(feeds: PretendCameras, cameras: Cameras, tmp_path: Path):
    cameras.put(FIRST, "scene")
    cameras.put(SECOND, "scene")
    assert (reading(cameras, FIRST).view, reading(cameras, SECOND).view) == (None, "scene")
    again = Cameras(feeds, tmp_path / "cameras.json")
    assert [(found.id, found.status) for found in again.readings()] == [(SECOND, "missing")]


def test_a_frozen_or_unplugged_camera_is_not_live(feeds: PretendCameras, cameras: Cameras):
    cameras.put(FIRST, "scene")
    until(lambda: reading(cameras, FIRST).status == "live")
    feeds.frozen.add(FIRST)
    until(lambda: reading(cameras, FIRST).status == "silent")
    feeds.cameras = feeds.cameras[1:]
    until(lambda: reading(cameras, FIRST).status == "missing")


def test_a_preview_is_sent_once_per_picture(cameras: Cameras):
    cameras.put(FIRST, "scene")
    until(lambda: bool(cameras.pictures()))
    previews, pictures = Previews(), cameras.pictures()
    [(view, picture)] = previews.fresh(pictures)
    assert view == "scene"
    assert picture.startswith(b"\xff\xd8\xff")
    assert previews.fresh(pictures) == []


def test_a_kept_take_has_one_picture_per_line(recorder: Recorder, cameras: Cameras, tmp_path: Path):
    record(recorder, cameras)
    recorder.stop()
    until(lambda: recorder.state.step == "check")
    assert recorder.takes[1] == []
    recorder.answer(1, True)
    [take] = recorder.takes[1]
    assert (take.number, take.worked, take.problem, take.task) == (1, True, None, "Move the cube")
    folder = tmp_path / "takes" / "take-001"
    lines = [json.loads(line) for line in (folder / "signals.jsonl").read_text().splitlines()]
    assert len(lines) == take.frames >= 12
    assert lines[3]["t"] == 0.1
    assert lines[0]["arms"]["middle"]["action"]["gripper"] == 2100
    for view in ("scene", "wrist"):
        with av.open(str(folder / f"{view}.mp4")) as movie:
            times = [frame.time for frame in movie.decode(video=0)]
        assert len(times) == take.frames
        assert all(abs((at or 0) - index / 30) < 0.005 for index, at in enumerate(times))


def test_a_camera_or_an_arm_that_stops_ends_the_take_and_says_why(
    feeds: PretendCameras, bench: Bench, recorder: Recorder, cameras: Cameras
):
    record(recorder, cameras, 0.2)
    feeds.frozen.add(SECOND)
    until(lambda: recorder.state.step == "check")
    assert recorder.state.problem == "camera"
    recorder.answer(1, True)
    assert recorder.takes[1][0].worked is False
    feeds.frozen.clear()
    until(lambda: reading(cameras, SECOND).status == "live")
    record(recorder, cameras, 0.2)
    bench.is_answering = False
    until(lambda: recorder.state.step == "check")
    assert (recorder.state.number, recorder.state.problem) == (2, "arm")


def test_a_take_thrown_away_leaves_nothing(recorder: Recorder, cameras: Cameras, tmp_path: Path):
    record(recorder, cameras, 0.1)
    recorder.stop()
    until(lambda: recorder.state.step == "check")
    recorder.answer(1, None)
    assert recorder.state.step == "idle"
    assert recorder.takes[1] == []
    assert list((tmp_path / "takes").iterdir()) == []


def test_takes_are_found_again_and_an_unanswered_one_is_not(
    bench: Bench, recorder: Recorder, cameras: Cameras, tmp_path: Path
):
    record(recorder, cameras, 0.1)
    recorder.stop()
    until(lambda: recorder.state.step == "check")
    recorder.answer(1, False)
    record(recorder, cameras, 0.1)
    recorder.stop()
    until(lambda: recorder.state.step == "check")
    again = Recorder(bench, cameras.pictures, tmp_path / "takes")
    assert recorder.files(2)
    again.start()
    assert [(take.number, take.worked) for take in again.takes[1]] == [(1, False)]
    assert sorted(again.files(1)) == ["scene.mp4", "signals.jsonl", "wrist.mp4"]
    again.delete(1)
    assert again.takes[1] == []
    assert again.files(1) == {}


def test_only_the_take_on_screen_can_be_answered(recorder: Recorder, cameras: Cameras):
    record(recorder, cameras, 0.1)
    recorder.answer(1, True)
    assert recorder.state.step == "recording"
    recorder.stop()
    until(lambda: recorder.state.step == "check")
    recorder.answer(7, True)
    assert recorder.state.step == "check"
