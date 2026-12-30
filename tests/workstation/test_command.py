"""``fenon workstation connect``: signing in, choosing the project, and a whole run on the pretend arms."""

import asyncio
import json
import socket
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import pytest
from websockets.asyncio.client import connect
from websockets.typing import Origin

import fenon._workstation as workstation
from fenon import __main__ as cli
from fenon._core import AuthError, DeviceCredentials, FenonError, save_credentials
from fenon._workstation import PretendBoards, run_workstation, session
from fenon._workstation.config import WorkstationLimits
from fenon._workstation.rig import ArmReading, ArmStatus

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
    from fenon._workstation.link import ConsoleLink
    from fenon._workstation.places import Places
    from fenon._workstation.rig import Rig

    monkeypatch.setattr(session, "WORKSTATION_LIMITS", WorkstationLimits(page_wait_s=0.05))
    opened: list[None] = []

    async def run() -> None:
        link = ConsoleLink(
            Rig(PretendBoards(), calibrations=tmp_path),
            Places(tmp_path / "w.json"),
            computer="b",
            project=PROJECT,
            console=CONSOLE,
        )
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
                places=tmp_path / "workstation.json",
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
    assert lines[1] == "Arm PRETEND-1: SO-101 connected"


def test_the_console_follows_a_running_workstation(tmp_path: Path):
    from fenon._workstation.link import ConsoleLink
    from fenon._workstation.places import Places
    from fenon._workstation.rig import Rig

    rig = Rig(PretendBoards(), calibrations=tmp_path)
    link = ConsoleLink(
        rig, Places(tmp_path / "workstation.json"), computer="bench", project=PROJECT, console=CONSOLE
    )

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


def test_a_second_workstation_says_one_is_running_and_touches_no_arm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        searches: list[None] = []
        boards = PretendBoards()
        monkeypatch.setattr(boards, "present", lambda: searches.append(None) or [])
        with pytest.raises(FenonError, match="already running"):
            run_workstation(
                boards,
                places=tmp_path / "workstation.json",
                computer="bench",
                project=PROJECT,
                console=CONSOLE,
                say=lambda line: None,
                open_page=lambda: None,
                port=taken.getsockname()[1],
            )
        assert searches == []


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
