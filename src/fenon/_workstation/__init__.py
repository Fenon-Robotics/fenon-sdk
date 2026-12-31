"""The program behind ``fenon workstation connect``: this computer's arms, offered to the Console page.

It reads SO-101 arms over USB (``motors.py``), calibrates them when the person asks (``calibration.py``) and
listens to Piper arms over CAN (``can.py``, ``piper.py``). A robot arm copies the arm in hand
(``follow.py``), and what they do is recorded with the cameras (``cameras.py``, ``video.py``, ``takes.py``).
``fenon.__main__`` imports this package only when the command runs, so ``import fenon`` loads neither
pyserial, pyusb nor websockets. Nothing outside the package imports its modules.
"""

from .cameras import UsbCameras
from .can import NoCanBoards, can_boards
from .ports import NoBoards, UsbBoards
from .pretend import PretendBoards, PretendCameras, PretendPipers
from .session import run_workstation

__all__ = [
    "NoBoards",
    "NoCanBoards",
    "PretendBoards",
    "PretendCameras",
    "PretendPipers",
    "UsbBoards",
    "UsbCameras",
    "can_boards",
    "run_workstation",
]
