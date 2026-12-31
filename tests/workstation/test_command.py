"""``fenon workstation connect``: signing in, choosing the project, and a whole run on the pretend arms."""

import asyncio
import json
import socket
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from typing import Any

import pytest
from websockets.asyncio.client import connect
from websockets.typing import Origin

import fenon._workstation as workstation
from fenon import __main__ as cli
from fenon._core import AuthError, DeviceCredentials, FenonError, save_credentials
from fenon._workstation import PretendBoards, PretendCameras, run_workstation, session
from fenon._workstation.cameras import Cameras
from fenon._workstation.config import WorkstationLimits
from fenon._workstation.link import ConsoleLink
from fenon._workstation.places import Places
from fenon._workstation.rig import ArmReading, ArmStatus, Rig
from fenon._workstation.takes import Recorder

CONSOLE = "https://console.fenon.ai"
PROJECT = "proj_0123456789ab"
WORKSPACE = "ws_0123456789ab"
OTHER = "proj_zyxwvtsrqpnm"


class Started:
    def __init__(self) -> None:
        self.values: dict[str, object] = {}

    def __call__(self, boards: object, **values: object) -> None:
        self.values = values


@pytest.fixture
def started(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Started:
    run = Started()
    monkeypatch.delenv("FENON_CONSOLE_URL", raising=False)
    monkeypatch.setattr(cli, "credential_path", lambda: tmp_path / "credentials")
    monkeypatch.setattr(workstation, "run_workstation", run)
    return run


def signed_in(tmp_path: Path, console: str = CONSOLE) -> DeviceCredentials:
    credentials = DeviceCredentials("secret", console, "https://api.fenon.ai/v1", PROJECT)
    save_credentials(tmp_path / "credentials", credentials)
    return credentials


def account(_: str) -> SimpleNamespace:
    projects = [SimpleNamespace(id=PROJECT, name="One"), SimpleNamespace(id=OTHER, name="Two")]
    catalog = SimpleNamespace(
        user=SimpleNamespace(email="sam@example.com"),
        workspaces=[SimpleNamespace(id=WORKSPACE, name="Acme", projects=projects)],
    )
    return SimpleNamespace(projects=lambda token: catalog)


@pytest.mark.parametrize(("arguments", "project"), [([], PROJECT), (["--project", OTHER], OTHER)])
def test_a_signed_in_person_goes_straight_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: Started, arguments: list[str], project: str
):
    signed_in(tmp_path)
    monkeypatch.setattr(cli, "ConsoleSession", account)
    monkeypatch.setattr(cli, "_login", lambda args: pytest.fail("asked to sign in again"))
    assert cli.main(["workstation", "connect", *arguments]) == 0
    assert started.values["project"] == project
    assert started.values["console"] == CONSOLE
    assert started.values["places"] == tmp_path / "workstation.json"


@pytest.mark.parametrize("before", ["nothing", "another console", "expired"])
def test_everyone_else_signs_in_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: Started, before: str
):
    if before != "nothing":
        signed_in(tmp_path, "https://preview.example" if before == "another console" else CONSOLE)

    def expired(token: str) -> None:
        raise AuthError("Run `fenon login` again.", code="invalid_credentials")

    def sign_in(args: object, *, purpose: str) -> cli._Choice:
        assert purpose == "workstation"
        return cli._Choice(WORKSPACE, PROJECT, "Acme / One", "sam@example.com")

    monkeypatch.setattr(cli, "ConsoleSession", lambda origin: SimpleNamespace(projects=expired))
    monkeypatch.setattr(cli, "_login", sign_in)
    assert cli.main(["workstation", "connect"]) == 0
    assert started.values["console"] == CONSOLE
    assert started.values["project"] == PROJECT


@pytest.mark.parametrize("arguments", [[], ["--no-browser"]])
def test_the_page_is_this_computer_in_the_chosen_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    started: Started,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
):
    opened: list[str] = []
    signed_in(tmp_path)
    monkeypatch.setattr(cli, "ConsoleSession", account)
    monkeypatch.setattr("webbrowser.open", opened.append)
    assert cli.main(["workstation", "connect", "--project", OTHER, *arguments]) == 0
    open_page = started.values["open_page"]
    assert callable(open_page)
    open_page()
    page = f"{CONSOLE}/{WORKSPACE}/{OTHER}/workstations/this-computer"
    assert opened == ([] if arguments else [page])
    assert page in capsys.readouterr().out


@pytest.mark.parametrize("shown", [True, False])
def test_the_page_opens_only_when_none_shows_the_arms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shown: bool
):
    monkeypatch.setattr(session, "WORKSTATION_LIMITS", WorkstationLimits(page_wait_s=0.05))
    opened: list[None] = []

    async def run() -> None:
        link = linked(Rig(PretendBoards(), calibrations=tmp_path), tmp_path)
        if shown:
            link.arms_shown.set()
        await session._open_unless_shown(link, lambda: opened.append(None))

    asyncio.run(run())
    assert len(opened) == (0 if shown else 1)


def test_a_project_the_person_cannot_open_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: Started, capsys: pytest.CaptureFixture[str]
):
    signed_in(tmp_path)
    monkeypatch.setattr(cli, "ConsoleSession", account)
    assert cli.main(["workstation", "connect", "--project", "proj_000000000000"]) == 1
    assert "unavailable" in capsys.readouterr().err
    assert started.values == {}


def linked(rig: Rig, folder: Path) -> ConsoleLink:
    cameras = Cameras(PretendCameras(), folder / "cameras.json")
    recorder = Recorder(rig, cameras.pictures, folder / "takes")
    return ConsoleLink(
        rig, Places(folder / "w.json"), cameras, recorder, computer="b", project=PROJECT, console=CONSOLE
    )


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_a_whole_run_on_the_pretend_arms(tmp_path: Path):
    class StopError(Exception):
        pass

    port, ready, stop = free_port(), Event(), Event()
    lines: list[str] = []

    def say(line: str) -> None:
        lines.append(line)
        if line.endswith("SO-101 connected"):
            ready.set()
            assert stop.wait(10)
            raise StopError

    def run() -> None:
        with pytest.raises(StopError):
            run_workstation(
                PretendBoards(),
                feeds=PretendCameras(),
                places=tmp_path / "workstation.json",
                takes=tmp_path / "takes",
                computer="bench",
                project=PROJECT,
                console=CONSOLE,
                say=say,
                open_page=lambda: None,
                port=port,
            )

    thread = Thread(target=run)
    thread.start()
    assert ready.wait(10)
    stop.set()
    thread.join(10)
    assert not thread.is_alive()
    assert lines[0].startswith("Ready for the Console")
    assert lines[1] in {"Arm PRETEND-1: SO-101 connected", "Arm PRETEND-2: SO-101 connected"}


def test_the_console_follows_a_running_workstation(tmp_path: Path):
    rig = Rig(PretendBoards(), calibrations=tmp_path)
    link = linked(rig, tmp_path)

    async def page() -> None:
        async with (
            link.open(0) as port,
            connect(f"ws://127.0.0.1:{port}", origin=Origin(CONSOLE), proxy=None) as page,
        ):
            poses: set[str] = set()
            while len(poses) < 3:
                for arm in json.loads(await page.recv())["arms"]:
                    if arm["joints"]:
                        poses.add(json.dumps(arm["joints"]))

    rig.start()
    try:
        asyncio.run(asyncio.wait_for(page(), 10))
    finally:
        rig.close()


def test_a_take_from_placing_the_arms_to_opening_its_files(tmp_path: Path):
    class StopError(Exception):
        pass

    port, ready, stop, boards = free_port(), Event(), Event(), PretendBoards()

    def say(line: str) -> None:
        if stop.is_set():
            raise StopError
        if line.startswith("Ready"):
            ready.set()

    def run() -> None:
        with pytest.raises(StopError):
            run_workstation(
                boards,
                feeds=PretendCameras(),
                places=tmp_path / "workstation.json",
                takes=tmp_path / "takes",
                computer="bench",
                project=PROJECT,
                console=CONSOLE,
                say=say,
                open_page=lambda: None,
                port=port,
            )

    async def page() -> dict[str, bytes]:
        async with connect(
            f"ws://127.0.0.1:{port}", origin=Origin(CONSOLE), proxy=None, max_size=None
        ) as page:
            seen: set[str] = set()
            files: dict[str, bytes] = {}
            takes: list[dict[str, object]] = []

            async def tell(kind: str, **values: object) -> None:
                await page.send(json.dumps({"type": kind, **values}))

            async def until(wanted: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
                while True:
                    message = await page.recv()
                    if isinstance(message, bytes):
                        header, _, data = message.partition(b"\n")
                        about = json.loads(header)
                        seen.add(about["type"])
                        if about["type"] == "take_file":
                            files[about["name"]] = data
                        continue
                    state = json.loads(message)
                    if state["type"] == "takes":
                        takes[:] = state["takes"]
                        continue
                    await tell("follow_arm", **pair, action="stay")
                    if wanted(state):
                        return state

            pair = {"leader": "PRETEND-1", "follower": "PRETEND-2", "session": "session-1"}
            await until(lambda state: [arm["status"] for arm in state["arms"]] == ["ready"] * 2)
            for arm, role in (("PRETEND-1", "leader"), ("PRETEND-2", "follower")):
                await tell("place_arm", arm=arm, place={"side": "middle", "role": role})
            await tell("watch_bench", on=True)
            await until(lambda state: len(state["cameras"]) == 2)
            await tell("place_camera", camera="Pretend camera#1", view="scene")
            await until(lambda state: state["cameras"][0]["status"] == "live")
            await tell("follow_arm", **pair, action="start")
            await until(lambda state: [found["step"] for found in state["pairs"]] == ["following"])
            await tell("start_take", task="Move the cube")
            await until(lambda state: state["recorder"]["seconds"] >= 0.3)
            await tell("finish_take")
            state = await until(lambda state: state["recorder"]["step"] == "check")
            assert state["recorder"]["problem"] is None
            await tell("answer_take", take=state["recorder"]["taken"]["id"], worked=True)
            await until(lambda state: bool(takes))
            assert takes[0]["worked"] is True
            await tell("open_take", take=takes[0]["id"], request="request-1")
            await until(lambda state: len(files) == 2)
            await tell("stop_arms")
            await until(lambda state: not state["pairs"] and not state["arms"][1]["motors_on"])
            assert "picture" in seen
            return files

    thread = Thread(target=run)
    thread.start()
    assert ready.wait(10)
    try:
        files = asyncio.run(asyncio.wait_for(page(), 60))
    finally:
        stop.set()
        boards.boards = []
        thread.join(10)
        assert not thread.is_alive()
    assert files["scene.mp4"][4:8] == b"ftyp"
    assert json.loads(files["signals.jsonl"].splitlines()[0])["arms"]["middle"]["state"]


def test_ending_switches_the_arms_off_before_anything_that_can_get_stuck(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    order: list[str] = []
    close_rig, close_recorder, close_cameras = Rig.close, Recorder.close, Cameras.close
    monkeypatch.setattr(Rig, "close", lambda self: (order.append("arms"), close_rig(self)))
    monkeypatch.setattr(Recorder, "close", lambda self: (order.append("takes"), close_recorder(self)))
    monkeypatch.setattr(Cameras, "close", lambda self: (order.append("cameras"), close_cameras(self)))
    monkeypatch.setattr(Rig, "maybe_on", lambda self: ["PRETEND-2"])
    lines: list[str] = []

    class StopError(Exception):
        pass

    def say(line: str) -> None:
        lines.append(line)
        if line.endswith("SO-101 connected"):
            raise StopError

    with pytest.raises(StopError):
        run_workstation(
            PretendBoards(),
            feeds=PretendCameras(),
            places=tmp_path / "workstation.json",
            takes=tmp_path / "takes",
            computer="bench",
            project=PROJECT,
            console=CONSOLE,
            say=say,
            open_page=lambda: None,
            port=free_port(),
        )
    assert order[0] == "arms"
    assert {"takes", "cameras"} <= set(order)
    assert [line for line in lines if "may still be switched on" in line] == [
        "Arm PRETEND-2 may still be switched on. Hold it, then switch its power off."
    ]


def test_a_second_workstation_says_one_is_running_and_touches_no_arm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        searches: list[None] = []
        running = tmp_path / "takes" / PROJECT / "unanswered"
        running.mkdir(parents=True)
        boards = PretendBoards()
        monkeypatch.setattr(boards, "present", lambda: searches.append(None) or [])
        with pytest.raises(FenonError, match="already running"):
            run_workstation(
                boards,
                feeds=PretendCameras(),
                places=tmp_path / "workstation.json",
                takes=tmp_path / "takes",
                computer="bench",
                project=PROJECT,
                console=CONSOLE,
                say=lambda line: None,
                open_page=lambda: None,
                port=taken.getsockname()[1],
            )
        assert searches == []
        assert running.exists()


@pytest.mark.parametrize(
    ("status", "says"),
    [
        ("ready", "SO-101 connected"),
        ("silent", "Check its power"),
        ("busy", "in use by python3.12"),
        ("forbidden", "dialout"),
        ("unsupported", "isn't supported"),
    ],
)
def test_the_terminal_says_what_to_do(status: ArmStatus, says: str):
    assert says in session.describe(ArmReading("A1", "/dev/ttyACM0", status, used_by="python3.12"))


def test_the_terminal_says_whether_ctrl_c_switches_an_arm_off():
    arm = ArmReading("A1", "/dev/ttyACM0", "ready", motors_on=True)
    assert "which switches them off" in session._holding(arm)
    assert "Ctrl-C leaves them on" in session._holding(replace(arm, stays_on=True))
