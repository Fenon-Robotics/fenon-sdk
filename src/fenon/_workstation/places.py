"""Which arm stands where, as the person said, kept in a private file on this computer between runs.

An arm has one place and a place has one arm: giving a taken place to another arm leaves the first one
without. An unreadable file counts as empty, and one that can't be written only means the person says it
again next time. Nobody asking where an arm stands waits for the disk.
"""

from __future__ import annotations

import os
import tempfile
from contextlib import suppress
from pathlib import Path
from threading import Lock
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError


class Place(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    side: Literal["left", "middle", "right"]
    role: Literal["leader", "follower"]


class _Saved(BaseModel):
    arms: dict[str, Place] = {}


class Places:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = Lock()
        self._saving = Lock()
        try:
            self._arms = _Saved.model_validate_json(path.read_bytes()).arms
        except (OSError, ValidationError):
            self._arms = {}

    def of(self, arm: str) -> Place | None:
        with self._lock:
            return self._arms.get(arm)

    def put(self, arm: str, place: Place | None) -> None:
        self.change(arm, place)
        self.save()

    def change(self, arm: str, place: Place | None) -> None:
        with self._lock:
            arms = {other: kept for other, kept in self._arms.items() if other != arm and kept != place}
            if place is not None:
                arms[arm] = place
            self._arms = arms

    def save(self) -> None:
        with self._saving, suppress(OSError):
            with self._lock:
                arms = self._arms
            self._save(arms)

    def _save(self, arms: dict[str, Place]) -> None:
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self._path.parent, delete=False) as stream:
            stream.write(_Saved(arms=arms).model_dump_json().encode())
        try:
            os.replace(stream.name, self._path)
        except OSError:
            Path(stream.name).unlink(missing_ok=True)
            raise
