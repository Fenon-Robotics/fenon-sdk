"""Runs a workstation in the terminal until Ctrl-C: reads the arms, opens the link, says what it finds.

A Console page left open on these arms from last time joins by itself within a moment, so ``open_page`` is
called only when none has.
"""

from __future__ import annotations

import asyncio
import errno
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .._core import FenonError
from .cameras import CameraFeeds, Cameras
from .can import CanBoards
from .config import WORKSTATION_LIMITS
from .link import ConsoleLink
from .places import Places
from .ports import Boards
from .rig import ArmReading, Rig
from .takes import Recorder

_NO_ARMS = (
    "No arms found yet. Check the USB cable and the arm's power, and a Piper's CAN adapter. "
    "If its board isn't recognised, name its USB port with --port."
)


_MAKES = {"so101": "SO-101", "piper": "Piper"}


def describe(arm: ArmReading) -> str:
    name = f"Arm {arm.id}"
    match arm.status:
        case "looking":
            return f"{name}: looking"
        case "ready":
            return f"{name}: {_MAKES[arm.kind]} connected"
        case "silent":
            return f"{name}: not answering. Check its power."
        case "busy":
            return f"{name}: in use by {arm.used_by or 'another program'}. Close it, and this will carry on."
        case "forbidden":
            return (
                f"{name}: this user can't open {arm.device}. On Linux, run "
                "`sudo usermod -aG dialout $USER`, then sign out and in."
            )
        case "down":
            return (
                f"{name}: its CAN adapter is off. Run "
                f"`sudo ip link set {arm.device} up type can bitrate {WORKSTATION_LIMITS.can_bit_rate}`."
            )
        case "unsupported":
            models = ", ".join(str(model) for model in arm.motor_models)
            return f"{name}: this arm isn't supported (motor models {models})."


def _holding(arm: ArmReading) -> str:
    if arm.stays_on:
        return (
            f"Arm {arm.id}: its motors were on already, and Ctrl-C leaves them on. "
            "To switch them off, hold the arm and press Stop arms in the Console."
        )
    return f"Arm {arm.id}: its motors are on. Hold it before pressing Ctrl-C, which switches them off."


async def _open_unless_shown(link: ConsoleLink, open_page: Callable[[], None]) -> None:
    try:
        await asyncio.wait_for(link.arms_shown.wait(), WORKSTATION_LIMITS.page_wait_s)
    except TimeoutError:
        await asyncio.to_thread(open_page)


def run_workstation(
    boards: Boards,
    *,
    can: CanBoards | None = None,
    feeds: CameraFeeds,
    places: Path,
    takes: Path,
    computer: str,
    project: str,
    console: str,
    say: Callable[[str], None],
    open_page: Callable[[], None],
    port: int = WORKSTATION_LIMITS.link_port,
) -> None:
    rig = Rig(boards, calibrations=places.with_name("calibration"), can=can)
    cameras = Cameras(feeds, places.with_name(f"{places.stem}-cameras.json"))
    recorder = Recorder(rig, cameras.pictures, takes / project)
    link = ConsoleLink(
        rig, Places(places), cameras, recorder, computer=computer, project=project, console=console
    )

    def switch_everything_off() -> None:
        rig.close()
        for arm in rig.maybe_on():
            if arm not in named:
                named.add(arm)
                say(f"Arm {arm} may still be switched on. Hold it, then switch its power off.")

    named: set[str] = set()
    last = ThreadPoolExecutor(1, "fenon-last")

    async def run() -> None:
        async with link.open(port):
            rig.start()
            cameras.start()
            recorder.start()
            say("Ready for the Console. Keep this window open while you use the arms. Press Ctrl-C to stop.")
            opening = asyncio.create_task(_open_unless_shown(link, open_page))
            said: set[str] | None = None
            try:
                while True:
                    await asyncio.sleep(WORKSTATION_LIMITS.search_period_s)
                    arms = rig.arms()
                    lines = {describe(arm) for arm in arms if arm.status != "looking"} or {_NO_ARMS}
                    lines |= {_holding(arm) for arm in arms if arm.motors_on}
                    for line in sorted(lines - (said or set())):
                        say(line)
                    said = lines
            finally:
                opening.cancel()
                await asyncio.get_running_loop().run_in_executor(last, switch_everything_off)
                await asyncio.to_thread(recorder.close)

    try:
        asyncio.run(run())
    except OSError as error:
        if error.errno == errno.EADDRINUSE:
            raise FenonError(
                "A workstation is already running on this computer. Use that window, or stop it first.",
                code="workstation_running",
            ) from None
        raise
    finally:
        switch_everything_off()
        recorder.close()
        cameras.close()
