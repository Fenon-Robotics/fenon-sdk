"""The local link over real sockets: who may connect, what they see, and the one thing they may say."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from threading import Event

import pytest
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import InvalidStatus
from websockets.typing import Origin

from fenon._workstation.cameras import Cameras
from fenon._workstation.link import ConsoleLink
from fenon._workstation.places import Place, Places
from fenon._workstation.pretend import PretendCameras
from fenon._workstation.rig import ArmReading, PairReading, Rig
from fenon._workstation.takes import Recorder

CONSOLE = "https://console.fenon.ai"
JOINTS: dict[str, float] = {"shoulder_pan": 2048}
LEFT_LEADER = Place(side="left", role="leader")


class StillRig(Rig):
    def __init__(self) -> None:
        pass

    def arms(self) -> list[ArmReading]:
        return [
            ArmReading("A1", "/dev/a", "ready", joints=JOINTS, gripper_range=(2020, 3520), moved=True),
            ArmReading("B2", "/dev/b", "busy", used_by="python3.12"),
        ]

    def pairs(self) -> list[PairReading]:
        return []


def linked(rig: Rig, places: Path, project: str = "p") -> ConsoleLink:
    cameras = Cameras(PretendCameras(), places.with_name("cameras.json"))
    recorder = Recorder(rig, cameras.pictures, places.with_name("takes"))
    return ConsoleLink(
        rig, Places(places), cameras, recorder, computer="bench", project=project, console=CONSOLE
    )


def talk(places: Path, page: Callable[[int], Awaitable[None]]) -> None:
    async def run() -> None:
        link = linked(StillRig(), places, "proj_0123456789ab")
        async with link.open(0) as port:
            await asyncio.wait_for(page(port), 5)

    asyncio.run(run())


def console(port: int) -> connect:
    return connect(f"ws://127.0.0.1:{port}", origin=Origin(CONSOLE), proxy=None)


async def placed(page: ClientConnection, arm: str) -> object:
    state = json.loads(await page.recv())
    return next(found["place"] for found in state["arms"] if found["id"] == arm)


def test_the_console_sees_every_arm(tmp_path: Path):
    async def page(port: int) -> None:
        async with console(port) as socket:
            state = json.loads(await socket.recv())
        assert state == {
            "type": "state",
            "version": 1,
            "computer": "bench",
            "project": "proj_0123456789ab",
            "arms": [
                {
                    "id": "A1",
                    "device": "/dev/a",
                    "status": "ready",
                    "kind": "so101",
                    "used_by": None,
                    "place": None,
                    "joints": JOINTS,
                    "gripper_range": [2020, 3520],
                    "moved": True,
                    "calibration": None,
                    "can_calibrate": False,
                    "unfinished": False,
                    "motors_on": False,
                    "stays_on": False,
                },
                {
                    "id": "B2",
                    "device": "/dev/b",
                    "status": "busy",
                    "kind": "so101",
                    "used_by": "python3.12",
                    "place": None,
                    "joints": None,
                    "gripper_range": None,
                    "moved": False,
                    "calibration": None,
                    "can_calibrate": False,
                    "unfinished": False,
                    "motors_on": False,
                    "stays_on": False,
                },
            ],
            "pairs": [],
            "cameras": [],
            "recorder": {
                "step": "idle",
                "number": None,
                "seconds": 0.0,
                "problem": None,
                "taken": None,
                "is_full": False,
            },
        }

    talk(tmp_path / "workstation.json", page)


@pytest.mark.parametrize(
    "origin",
    [
        None,
        "null",
        "http://console.fenon.ai",
        "https://console.fenon.ai.evil.example",
        "https://evil.example",
        "https://console.fenon.ai:8443",
        "http://localhost:3000",
    ],
)
def test_every_other_page_is_refused(tmp_path: Path, origin: str | None):
    async def page(port: int) -> None:
        with pytest.raises(InvalidStatus) as refused:
            async with connect(
                f"ws://127.0.0.1:{port}", origin=Origin(origin) if origin else None, proxy=None
            ):
                pass
        assert refused.value.response.status_code == 403

    talk(tmp_path / "workstation.json", page)


def test_a_place_is_shown_saved_and_moved_to_another_arm(tmp_path: Path):
    path = tmp_path / "workstation.json"

    async def page(port: int) -> None:
        async with console(port) as socket:
            for arm, other in (("A1", "B2"), ("B2", "A1")):
                await socket.send(
                    json.dumps({"type": "place_arm", "arm": arm, "place": LEFT_LEADER.model_dump()})
                )
                while await placed(socket, arm) is None:
                    pass
                assert await placed(socket, other) is None

    talk(path, page)
    assert Places(path).of("B2") == LEFT_LEADER
    assert Places(path).of("A1") is None


def test_an_arm_that_is_not_here_is_never_saved(tmp_path: Path):
    path = tmp_path / "workstation.json"

    async def page(port: int) -> None:
        async with console(port) as socket:
            await socket.send(
                json.dumps({"type": "place_arm", "arm": "Z9", "place": LEFT_LEADER.model_dump()})
            )
            await socket.send(
                json.dumps({"type": "place_arm", "arm": "A1", "place": LEFT_LEADER.model_dump()})
            )
            while await placed(socket, "A1") is None:
                pass

    talk(path, page)
    assert Places(path).of("Z9") is None


def test_a_missing_arm_can_lose_its_place(tmp_path: Path):
    path = tmp_path / "workstation.json"
    Places(path).put("Z9", LEFT_LEADER)

    async def page(port: int) -> None:
        async with console(port) as socket:
            await socket.send(json.dumps({"type": "place_arm", "arm": "Z9", "place": None}))
            while Places(path).of("Z9") is not None:
                await socket.recv()

    talk(path, page)


def test_only_a_page_showing_this_projects_arms_counts_as_open(tmp_path: Path):
    async def run() -> None:
        link = linked(StillRig(), tmp_path / "w.json", "proj_a")
        async with link.open(0) as port, console(port) as socket:
            await socket.send(json.dumps({"type": "showing_arms", "project": "proj_b"}))
            await placed(socket, "A1")
            await asyncio.sleep(0.1)
            assert not link.arms_shown.is_set()
            await socket.send(json.dumps({"type": "showing_arms", "project": "proj_a"}))
            await asyncio.wait_for(link.arms_shown.wait(), 5)

    asyncio.run(run())


@pytest.mark.parametrize("message", ["{", '{"type":"write","motor":1}', '{"type":"place_arm","arm":"A1"}'])
def test_any_other_message_ends_the_link(tmp_path: Path, message: str):
    async def page(port: int) -> None:
        async with console(port) as socket:
            await socket.send(message)
            await socket.wait_closed()
        assert socket.close_code == 1008

    talk(tmp_path / "workstation.json", page)


def test_an_unreadable_file_counts_as_empty(tmp_path: Path):
    path = tmp_path / "workstation.json"
    path.write_text("not json")
    places = Places(path)
    assert places.of("A1") is None
    places.put("A1", LEFT_LEADER)
    assert Places(path).of("A1") == LEFT_LEADER


@pytest.fixture
def filmed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Cameras, "are_live", lambda _: True)


class FollowingRig(StillRig):
    def __init__(self) -> None:
        self.asked: list[tuple[str, ...]] = []

    def follow(
        self,
        leader: str,
        follower: str,
        session: str,
        action: str,
        may_switch_on: Callable[[], bool] = lambda: True,
    ) -> None:
        self.asked.append((leader, follower, session, action))

    def stop_all(self) -> None:
        self.asked.append(("stop",))


@pytest.mark.usefixtures("filmed")
def test_only_the_page_that_started_a_session_keeps_it_going_but_any_page_can_let_go(tmp_path: Path):
    rig = FollowingRig()
    Places(tmp_path / "w.json").put("A1", LEFT_LEADER)
    Places(tmp_path / "w.json").put("B2", Place(side="left", role="follower"))

    async def ask(page: ClientConnection, session: str, action: str) -> None:
        request = {"type": "follow_arm", "leader": "A1", "follower": "B2", "session": session}
        await page.send(json.dumps({**request, "action": action}))
        await asyncio.sleep(0.05)

    async def run() -> None:
        link = linked(rig, tmp_path / "w.json")
        async with link.open(0) as port, console(port) as other:
            async with console(port) as page:
                await ask(page, "session-mine", "start")
                await ask(other, "session-mine", "stay")
                await ask(page, "session-mine", "stay")
            await asyncio.sleep(0.1)
            await other.send(json.dumps({"type": "stop_arms"}))
            await asyncio.sleep(0.05)
            assert rig.asked == [
                ("A1", "B2", "session-mine", "start"),
                ("A1", "B2", "session-mine", "stay"),
                ("A1", "B2", "session-mine", "leave"),
                ("stop",),
            ]

    asyncio.run(run())


def test_arms_keep_their_places_while_one_copies_the_other(tmp_path: Path):
    path = tmp_path / "w.json"
    Places(path).put("A1", LEFT_LEADER)

    class CopyingRig(StillRig):
        def pairs(self) -> list[PairReading]:
            return [PairReading("A1", "Z9", "session-1", None)]

    async def run() -> None:
        link = linked(CopyingRig(), path)
        async with link.open(0) as port, console(port) as page:
            leader = LEFT_LEADER.model_dump()
            await page.send(json.dumps({"type": "place_arm", "arm": "B2", "place": leader}))
            await page.send(json.dumps({"type": "place_arm", "arm": "A1", "place": None}))
            follower = {"side": "right", "role": "follower"}
            await page.send(json.dumps({"type": "place_arm", "arm": "B2", "place": follower}))
            while await placed(page, "B2") is None:
                pass
            assert await placed(page, "B2") == follower
            assert await placed(page, "A1") == leader

    asyncio.run(asyncio.wait_for(run(), 5))


def test_copying_starts_only_with_a_picture_from_every_placed_camera(tmp_path: Path):
    path, cameras = tmp_path / "w.json", Cameras(PretendCameras(), tmp_path / "cameras.json")
    Places(path).put("A1", LEFT_LEADER)
    Places(path).put("B2", Place(side="left", role="follower"))
    rig = FollowingRig()
    recorder = Recorder(rig, cameras.pictures, tmp_path / "takes")
    link = ConsoleLink(rig, Places(path), cameras, recorder, computer="bench", project="p", console=CONSOLE)

    async def run() -> None:
        async with link.open(0) as port, console(port) as page:
            start = {"type": "follow_arm", "leader": "A1", "follower": "B2", "action": "start"}
            await page.send(json.dumps({**start, "session": "session-early"}))
            camera = next(iter(json.loads(await page.recv())["cameras"]))["id"]
            await page.send(json.dumps({"type": "place_camera", "camera": camera, "view": "scene"}))
            while json.loads(await page.recv())["cameras"][0]["status"] != "live":
                pass
            await page.send(json.dumps({**start, "session": "session-ready"}))
            while not rig.asked:
                await page.recv()
        assert rig.asked[0] == ("A1", "B2", "session-ready", "start")

    cameras.start()
    try:
        while not cameras.readings():
            Event().wait(0.01)
        asyncio.run(asyncio.wait_for(run(), 5))
    finally:
        cameras.close()


@pytest.mark.usefixtures("filmed")
def test_copying_starts_only_between_arms_placed_as_a_pair(tmp_path: Path):
    rig, path = FollowingRig(), tmp_path / "w.json"
    Places(path).put("A1", Place(side="left", role="follower"))
    Places(path).put("B2", LEFT_LEADER)

    async def run() -> None:
        async with linked(rig, path).open(0) as port, console(port) as page:
            pair = {"type": "follow_arm", "leader": "A1", "follower": "B2", "session": "session-1"}
            for action in ("start", "stay"):
                await page.send(json.dumps({**pair, "action": action}))
            await page.send(json.dumps({"type": "stop_arms"}))
            while not rig.asked:
                await page.recv()
        assert rig.asked == [("stop",)]

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.usefixtures("filmed")
def test_a_session_cannot_be_started_again_for_arms_placed_otherwise(tmp_path: Path):
    rig, path = FollowingRig(), tmp_path / "w.json"
    Places(path).put("A1", LEFT_LEADER)
    Places(path).put("B2", Place(side="left", role="follower"))

    async def run() -> None:
        async with linked(rig, path).open(0) as port, console(port) as page:
            start = {"type": "follow_arm", "leader": "A1", "follower": "B2", "session": "session-1"}
            await page.send(json.dumps({**start, "action": "start"}))
            right = {"side": "right", "role": "follower"}
            await page.send(json.dumps({"type": "place_arm", "arm": "B2", "place": right}))
            await page.send(json.dumps({**start, "action": "start"}))
            await page.send(json.dumps({"type": "stop_arms"}))
            while ("stop",) not in rig.asked:
                await page.recv()
        assert rig.asked[:2] == [("A1", "B2", "session-1", "start"), ("stop",)]

    asyncio.run(asyncio.wait_for(run(), 5))


def test_places_are_saved_when_the_program_is_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path, busy = tmp_path / "w.json", Event()
    save = Places._save
    monkeypatch.setattr(Places, "_save", lambda self, arms: (busy.wait(2.5), save(self, arms)))

    async def run() -> None:
        async with linked(StillRig(), path).open(0) as port, console(port) as page:
            for arm, role in (("A1", "leader"), ("B2", "follower")):
                place = {"side": "left", "role": role}
                await page.send(json.dumps({"type": "place_arm", "arm": arm, "place": place}))
            while await placed(page, "B2") is None:
                pass
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        asyncio.run(run())
    assert Places(path).of("B2") == Place(side="left", role="follower")


def test_a_take_that_cannot_be_opened_says_so(tmp_path: Path):
    async def page(port: int) -> None:
        async with console(port) as socket:
            await socket.send(json.dumps({"type": "open_take", "take": "gone", "request": "request-1"}))
            while json.loads(await socket.recv()) != {"type": "take_failed", "request": "request-1"}:
                pass

    talk(tmp_path / "w.json", page)


def test_letting_go_never_waits_for_the_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    rig, busy = FollowingRig(), Event()
    monkeypatch.setattr(Recorder, "answer", lambda *_: busy.wait(5))
    monkeypatch.setattr(Places, "_save", lambda *_: busy.wait(5))

    async def run() -> None:
        link = linked(rig, tmp_path / "w.json")
        async with link.open(0) as port, console(port) as page, console(port) as other:
            await page.send(json.dumps({"type": "answer_take", "take": "take-1", "worked": True}))
            place = {"side": "middle", "role": "leader"}
            await other.send(json.dumps({"type": "place_arm", "arm": "A1", "place": place}))
            await page.send(json.dumps({"type": "stop_arms"}))
            async with asyncio.timeout(1):
                while ("stop",) not in rig.asked:
                    await page.recv()
                while await placed(page, "A1") is None:
                    pass
            busy.set()

    asyncio.run(run())


def test_finishing_a_take_never_waits_and_survives_leaving(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    busy, finished = Event(), Event()
    monkeypatch.setattr(Places, "_save", lambda *_: busy.wait(5))
    monkeypatch.setattr(Recorder, "stop", lambda _: finished.set())

    async def page(port: int) -> None:
        async with console(port) as socket:
            place = {"side": "middle", "role": "leader"}
            await socket.send(json.dumps({"type": "place_arm", "arm": "A1", "place": place}))
            await socket.send(json.dumps({"type": "finish_take"}))
        async with asyncio.timeout(1):
            while not finished.is_set():
                await asyncio.sleep(0.01)
        busy.set()

    talk(tmp_path / "w.json", page)


def test_a_place_is_saved_even_if_the_page_leaves_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path, busy = tmp_path / "w.json", Event()
    save = Places.save
    monkeypatch.setattr(Places, "save", lambda self: (busy.wait(5), save(self)))

    async def page(port: int) -> None:
        async with console(port) as socket:
            for arm, role in (("A1", "leader"), ("B2", "follower")):
                place = {"side": "left", "role": role}
                await socket.send(json.dumps({"type": "place_arm", "arm": arm, "place": place}))
            while await placed(socket, "B2") is None:
                pass
        busy.set()
        while Places(path).of("B2") is None:
            await asyncio.sleep(0.01)

    talk(path, page)


def test_a_long_video_is_sent_in_parts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    film = bytes(range(256)) * 10_000
    path = tmp_path / "scene.mp4"
    path.write_bytes(film)
    monkeypatch.setattr(Recorder, "files", lambda *_: {"scene.mp4": path.open("rb")})

    async def page(port: int) -> None:
        async with connect(
            f"ws://127.0.0.1:{port}", origin=Origin(CONSOLE), proxy=None, max_size=None
        ) as socket:
            await socket.send(json.dumps({"type": "open_take", "take": "take-1", "request": "request-1"}))
            parts: list[bytes] = []
            more = True
            while more:
                message = await socket.recv()
                if isinstance(message, bytes):
                    header, _, data = message.partition(b"\n")
                    more = json.loads(header)["more"]
                    assert json.loads(header)["request"] == "request-1"
                    parts.append(data)
                    path.unlink(missing_ok=True)
        assert len(parts) == 3
        assert b"".join(parts) == film

    talk(tmp_path / "w.json", page)


class CalibratingRig(StillRig):
    def __init__(self) -> None:
        self.asked: list[tuple[str, str, str]] = []

    def calibrate(self, arm: str, attempt: str, action: str) -> None:
        self.asked.append((arm, attempt, action))


def test_leaving_cancels_only_that_pages_attempts(tmp_path: Path):
    rig = CalibratingRig()

    async def ask(page: ClientConnection, attempt: str, action: str) -> None:
        request = {"type": "calibrate_arm", "arm": "A1", "attempt": attempt, "action": action}
        await page.send(json.dumps(request))
        await asyncio.sleep(0.05)

    async def run() -> None:
        link = linked(rig, tmp_path / "w.json")
        async with link.open(0) as port, console(port) as other:
            await ask(other, "attempt-other", "start")
            async with console(port) as page:
                await ask(page, "attempt-mine", "start")
                await ask(page, "attempt-other", "start")
                await ask(page, "attempt-other", "save")
            await asyncio.sleep(0.1)
            assert rig.asked == [
                ("A1", "attempt-other", "start"),
                ("A1", "attempt-mine", "start"),
                ("A1", "attempt-mine", "cancel"),
            ]

    asyncio.run(run())
