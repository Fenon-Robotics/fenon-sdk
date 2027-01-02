"""Cameras and takes: one picture and one reading per moment, no gap ever filled, and nothing kept unasked."""

import json
import struct
import time
from collections.abc import Callable, Iterator
from io import BytesIO
from pathlib import Path
from threading import Event
from threading import enumerate as enumerate_threads
from typing import ClassVar

import av
import pytest

from fenon._workstation import cameras as cameras_module
from fenon._workstation.cameras import CameraDevice, CameraReading, Cameras, Previews
from fenon._workstation.config import WorkstationLimits
from fenon._workstation.motors import SO101_JOINTS
from fenon._workstation.pretend import PretendCameras
from fenon._workstation.rig import PairSample
from fenon._workstation.takes import Recorder, TakeArm
from fenon._workstation.video import Frame, Movie, can_capture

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


def taken_id(recorder: Recorder) -> str:
    taken = recorder.state.taken or recorder.takes[1][-1]
    return taken.id


def names(recorder: Recorder, take_id: str) -> list[str]:
    files = recorder.files(take_id)
    for file in files.values():
        file.close()
    return sorted(files)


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
    recorder.answer(taken_id(recorder), True)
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
    recorder.answer(taken_id(recorder), True)
    assert recorder.takes[1][0].worked is False
    old = cameras.pictures()["wrist"].at
    feeds.frozen.clear()
    until(lambda: cameras.pictures()["wrist"].at > old)
    record(recorder, cameras, 0.2)
    bench.is_answering = False
    until(lambda: recorder.state.step == "check")
    assert (recorder.state.number, recorder.state.problem) == (2, "arm")


def test_another_camera_in_the_same_place_ends_the_take(recorder: Recorder, cameras: Cameras):
    cameras.put(FIRST, "scene")
    cameras.put(SECOND, "side")
    until(lambda: len(cameras.pictures()) == 2)
    recorder.record("Move the cube", [ARM], ["scene"])
    until(lambda: recorder.state.seconds >= 0.2)
    cameras.put(SECOND, "scene")
    until(lambda: recorder.state.step == "check")
    assert recorder.state.problem == "camera"


def test_a_frozen_picture_is_used_five_times_at_most(
    feeds: PretendCameras, recorder: Recorder, cameras: Cameras, tmp_path: Path
):
    record(recorder, cameras, 0.2)
    feeds.frozen.add(FIRST)
    until(lambda: recorder.state.step == "check")
    recorder.answer(taken_id(recorder), False)
    with av.open(str(tmp_path / "takes" / "take-001" / "scene.mp4")) as movie:
        pictures = [bytes(frame.planes[0]) for frame in movie.decode(video=0)]
    repeats = 0
    while repeats + 1 < len(pictures) and pictures[-1] == pictures[-2 - repeats]:
        repeats += 1
    assert repeats <= 5


def test_a_kept_take_can_be_marked_again(recorder: Recorder, cameras: Cameras, tmp_path: Path):
    record(recorder, cameras, 0.1)
    recorder.stop()
    until(lambda: recorder.state.step == "check")
    recorder.answer(taken_id(recorder), True)
    recorder.answer(taken_id(recorder), False)
    assert recorder.takes[1][0].worked is False
    recorder.answer(taken_id(recorder), None)
    assert len(recorder.takes[1]) == 1
    saved = json.loads((tmp_path / "takes" / "take-001" / "take.json").read_text())
    assert saved["worked"] is False


def test_asking_how_a_take_is_doing_never_waits_for_the_disk(recorder: Recorder, cameras: Cameras):
    record(recorder, cameras, 0.1)
    with recorder._disk:
        began = time.monotonic()
        assert recorder.state.step == "recording"
        assert recorder.takes[1] == []
        assert time.monotonic() - began < 0.1


class StuckCameras(PretendCameras):
    def __init__(self) -> None:
        super().__init__()
        self.release = Event()

    def pictures(self, camera: CameraDevice, stop: Event) -> Iterator[Frame]:
        self.opened.append(camera.id)
        self.release.wait(5)
        yield from ()


def test_a_camera_that_is_stuck_is_never_opened_twice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(cameras_module, "WORKSTATION_LIMITS", WorkstationLimits(camera_retry_s=0.02))
    feeds = StuckCameras()
    cameras = Cameras(feeds, tmp_path / "cameras.json")
    cameras.start()
    until(lambda: len(cameras.readings()) == 2)
    for view in ("scene", None, "scene", None, "scene"):
        cameras.put(FIRST, view)
        time.sleep(0.03)
    assert feeds.opened == [FIRST]
    feeds.release.set()
    until(lambda: len(feeds.opened) == 2)
    cameras.close()
    assert not [thread for thread in enumerate_threads() if thread.name.startswith("fenon-camera")]


def test_a_stuck_camera_renamed_by_another_one_leaving_is_not_opened_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(cameras_module, "WORKSTATION_LIMITS", WorkstationLimits(camera_retry_s=0.02))
    feeds = StuckCameras()
    cameras = Cameras(feeds, tmp_path / "cameras.json")
    cameras.start()
    until(lambda: len(cameras.readings()) == 2)
    cameras.put(SECOND, "scene")
    until(lambda: feeds.opened == [SECOND])
    cameras.put(FIRST, "above")
    feeds.cameras = [CameraDevice(FIRST, "Pretend camera", "pretend-2")]
    time.sleep(0.15)
    assert feeds.opened.count(FIRST) <= 1
    feeds.release.set()
    cameras.close()


def test_nothing_is_recorded_after_closing(recorder: Recorder, cameras: Cameras, tmp_path: Path):
    cameras.put(FIRST, "scene")
    until(lambda: bool(cameras.pictures()))
    recorder.close()
    recorder.record("Move the cube", [ARM], ["scene"])
    assert recorder.state.step == "idle"
    assert not (tmp_path / "takes" / "unanswered").exists()


@pytest.mark.parametrize(
    ("whole", "own", "is_camera"),
    [(0x84A00001, 0x04200001, True), (0x84A00001, 0x04A00000, False), (0x00000001, 0, True)],
)
def test_on_linux_only_nodes_that_take_pictures_count(whole: int, own: int, is_camera: bool):
    answer = bytes(84) + struct.pack("<II", whole, own) + bytes(12)
    assert can_capture(answer) is is_camera


def test_a_take_thrown_away_leaves_nothing(recorder: Recorder, cameras: Cameras, tmp_path: Path):
    record(recorder, cameras, 0.1)
    recorder.stop()
    until(lambda: recorder.state.step == "check")
    recorder.answer(taken_id(recorder), None)
    assert recorder.state.step == "idle"
    assert recorder.takes[1] == []
    assert list((tmp_path / "takes").iterdir()) == []


def test_takes_are_found_again_and_an_unanswered_one_is_not(
    bench: Bench, recorder: Recorder, cameras: Cameras, tmp_path: Path
):
    record(recorder, cameras, 0.1)
    recorder.stop()
    until(lambda: recorder.state.step == "check")
    recorder.answer(taken_id(recorder), False)
    record(recorder, cameras, 0.1)
    recorder.stop()
    until(lambda: recorder.state.step == "check")
    again = Recorder(bench, cameras.pictures, tmp_path / "takes")
    assert names(recorder, taken_id(recorder))
    again.start()
    assert [(take.number, take.worked) for take in again.takes[1]] == [(1, False)]
    kept = again.takes[1][0].id
    assert names(again, kept) == ["scene.mp4", "signals.jsonl", "wrist.mp4"]
    again.delete(again.takes[1][0].id)
    assert again.takes[1] == []
    assert names(again, kept) == []


def test_a_take_that_could_not_be_deleted_stays_in_the_list(
    recorder: Recorder, cameras: Cameras, monkeypatch: pytest.MonkeyPatch
):
    record(recorder, cameras, 0.1)
    recorder.stop()
    until(lambda: recorder.state.step == "check")
    taken = recorder.state.taken
    assert taken is not None
    assert taken.cameras == ["scene", "wrist"]
    recorder.answer(taken_id(recorder), True)

    def refuse(*_: object) -> None:
        raise PermissionError

    monkeypatch.setattr("os.replace", refuse)
    with pytest.raises(PermissionError):
        recorder.delete(recorder.takes[1][0].id)
    assert [take.number for take in recorder.takes[1]] == [1]
    assert names(recorder, taken_id(recorder))


def test_only_the_very_take_a_page_means_is_answered_or_deleted(recorder: Recorder, cameras: Cameras):
    record(recorder, cameras, 0.1)
    recorder.stop()
    until(lambda: recorder.state.step == "check")
    recorder.answer("another", True)
    assert recorder.state.step == "check"
    first = taken_id(recorder)
    recorder.answer(first, True)
    recorder.delete(first)
    record(recorder, cameras, 0.1)
    recorder.stop()
    until(lambda: recorder.state.step == "check")
    second = taken_id(recorder)
    recorder.answer(second, True)
    recorder.delete(first)
    assert [(take.number, take.id) for take in recorder.takes[1]] == [(1, second)]


def test_a_full_project_says_so(recorder: Recorder, cameras: Cameras, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("fenon._workstation.takes.WORKSTATION_LIMITS", WorkstationLimits(takes_per_project=1))
    assert not recorder.state.is_full
    record(recorder, cameras, 0.1)
    recorder.stop()
    until(lambda: recorder.state.step == "check")
    recorder.answer(taken_id(recorder), True)
    assert recorder.state.is_full


def test_a_folder_we_cannot_read_never_gets_in_the_way(recorder: Recorder, cameras: Cameras, tmp_path: Path):
    stranger = tmp_path / "takes" / "take-001"
    stranger.mkdir(parents=True)
    (stranger / "take.json").write_text("{}")
    record(recorder, cameras, 0.1)
    recorder.stop()
    until(lambda: recorder.state.step == "check")
    recorder.answer(taken_id(recorder), True)
    assert [take.number for take in recorder.takes[1]] == [2]
    assert (stranger / "take.json").read_text() == "{}"


def test_every_opening_of_a_camera_is_its_own(feeds: PretendCameras, cameras: Cameras):
    sources: set[int] = set()
    for _ in range(3):
        cameras.put(FIRST, "scene")
        until(lambda: bool(cameras.pictures()))
        sources.add(cameras.pictures()["scene"].source)
        cameras.put(FIRST, None)
        until(lambda: not cameras.pictures())
        time.sleep(0.05)
    assert len(sources) == 3


@pytest.mark.parametrize("error", [None, OSError, ValueError, RuntimeError])
def test_a_camera_that_ended_is_silent_at_once(tmp_path: Path, error: type[Exception] | None):
    class OneFrame(PretendCameras):
        def pictures(self, camera: CameraDevice, stop: Event) -> Iterator[Frame]:
            yield next(super().pictures(camera, stop))
            if error is not None:
                raise error

    cameras = Cameras(OneFrame(1), tmp_path / "cameras.json", monotonic=lambda: 0.0)
    cameras.start()
    try:
        ends = time.monotonic() + 5
        while not cameras.readings() and time.monotonic() < ends:
            time.sleep(0.002)
        cameras.put(cameras.readings()[0].id, "scene")
        while cameras.readings()[0].status != "silent" and time.monotonic() < ends:
            time.sleep(0.002)
        assert cameras.readings()[0].status == "silent"
        assert not cameras.are_live()
    finally:
        cameras.close()


class ColdMovie(Movie):
    slow: ClassVar[set[str]] = set()
    fails: ClassVar[bool] = False

    def __init__(self, place: Path | BytesIO, width: int, height: int) -> None:
        self._is_warm_up = isinstance(place, BytesIO)
        self._start("open")
        super().__init__(place, width, height)

    def add(self, frame: Frame, index: int) -> None:
        self._start("encode")
        if self._is_warm_up and self.fails:
            raise MemoryError
        super().add(frame, index)

    def _start(self, part: str) -> None:
        if part in self.slow:
            self.slow.remove(part)
            time.sleep(0.3)


@pytest.fixture
def cold(monkeypatch: pytest.MonkeyPatch) -> type[ColdMovie]:
    for module in ("takes", "video"):
        monkeypatch.setattr(f"fenon._workstation.{module}.Movie", ColdMovie)
    monkeypatch.setattr(ColdMovie, "slow", set())
    monkeypatch.setattr(ColdMovie, "fails", False)
    return ColdMovie


@pytest.mark.parametrize("part", ["open", "encode"])
def test_the_video_encoder_starts_before_any_take(
    bench: Bench, cameras: Cameras, tmp_path: Path, cold: type[ColdMovie], part: str
):
    cold.slow.add(part)
    recorder = Recorder(bench, cameras.pictures, tmp_path / "takes")
    recorder.start()
    assert cold.slow == set()
    record(recorder, cameras)
    recorder.stop()
    until(lambda: recorder.state.step == "check")
    assert recorder.state.problem is None
    assert recorder.state.seconds >= 0.3
    assert names(recorder, taken_id(recorder)) == ["scene.mp4", "signals.jsonl", "wrist.mp4"]
    recorder.close()


def test_a_warm_up_that_fails_changes_nothing(
    bench: Bench, cameras: Cameras, tmp_path: Path, cold: type[ColdMovie]
):
    cold.fails = True
    recorder = Recorder(bench, cameras.pictures, tmp_path / "takes")
    recorder.start()
    record(recorder, cameras)
    recorder.stop()
    until(lambda: recorder.state.step == "check")
    assert recorder.state.problem is None
    recorder.close()


def test_a_take_that_ends_before_its_first_picture_says_why(
    bench: Bench, recorder: Recorder, cameras: Cameras
):
    bench.is_answering = False
    time.sleep(WorkstationLimits().sample_max_age_s + 0.05)
    record(recorder, cameras)
    until(lambda: recorder.state.step == "check")
    assert (recorder.state.problem, recorder.state.seconds) == ("arm", 0)
