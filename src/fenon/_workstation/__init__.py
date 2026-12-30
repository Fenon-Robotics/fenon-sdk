"""The program behind ``fenon workstation connect``: this computer's arms, offered to the Console page.

This version only reads the arms (``motors.py``). ``fenon.__main__`` imports this package only when the
command runs, so ``import fenon`` loads neither pyserial nor websockets. Nothing outside the package imports
its modules.
"""

from .ports import UsbBoards
from .pretend import PretendBoards
from .session import run_workstation

__all__ = ["PretendBoards", "UsbBoards", "run_workstation"]
