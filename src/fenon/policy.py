"""Local client for a forwarded Fenon action-policy endpoint.

The marker policy returns 50 rows of seven joint targets and one gripper target.
Install fenon[policy] to pass unbatched LeRobot observations with CHW floating-point
RGB in [0, 1] or HWC uint8 RGB, including PyTorch tensors.
"""

import json
from collections.abc import Mapping, Sequence
from io import BytesIO
from pathlib import Path
from types import TracebackType
from typing import IO, Any, Self

import httpx2


class PolicyClient:
    def __init__(self, base_url: str = "http://localhost:8000", *, timeout: float = 120.0) -> None:
        self._http = httpx2.Client(base_url=base_url, timeout=timeout, trust_env=False)

    def predict(
        self,
        *,
        left_image: Path,
        wrist_image: Path,
        state: Sequence[float],
        cartesian_position: Sequence[float],
    ) -> list[list[float]]:
        with left_image.open("rb") as left, wrist_image.open("rb") as wrist:
            return self._predict(left, wrist, state, cartesian_position)

    def predict_observation(self, observation: Mapping[str, Any]) -> list[list[float]]:
        try:
            import numpy as np
            from PIL import Image
        except ImportError as exc:
            raise ImportError("Install fenon[policy] to use predict_observation") from exc

        def array(key: str):
            value = observation[key]
            if hasattr(value, "detach"):
                value = value.detach().cpu()
                if value.is_floating_point():
                    value = value.float()
                value = value.numpy()
            return np.asarray(value)

        def camera(key: str) -> bytes:
            pixels = array(key)
            if pixels.shape == (3, 360, 640) and np.issubdtype(pixels.dtype, np.floating):
                if not np.isfinite(pixels).all() or pixels.min() < 0 or pixels.max() > 1:
                    raise ValueError(f"{key} floating-point RGB values must be finite and within [0, 1]")
                pixels = np.rint(pixels.transpose(1, 2, 0) * 255).astype(np.uint8)
            elif pixels.shape != (360, 640, 3) or pixels.dtype != np.uint8:
                raise ValueError(f"{key} must be CHW float RGB or HWC uint8 RGB at 640 x 360")
            with BytesIO() as buffer:
                Image.fromarray(pixels).save(buffer, format="PNG", compress_level=1)
                return buffer.getvalue()

        def vector(key: str, size: int) -> list[float]:
            values = array(key)
            if values.shape != (size,) or values.dtype.kind not in "fiu" or not np.isfinite(values).all():
                raise ValueError(f"{key} must contain {size} finite numbers")
            return values.astype(float).tolist()

        return self._predict(
            camera("observation.images.left_image"),
            camera("observation.images.wrist"),
            vector("observation.state", 8),
            vector("observation.cartesian_position", 6),
        )

    def _predict(
        self,
        left: IO[bytes] | bytes,
        wrist: IO[bytes] | bytes,
        state: Sequence[float],
        cartesian_position: Sequence[float],
    ) -> list[list[float]]:
        response = self._http.post(
            "/predict",
            files={"left": ("left", left), "wrist": ("wrist", wrist)},
            data={"state": json.dumps(list(state)), "cartesian": json.dumps(list(cartesian_position))},
        )
        response.raise_for_status()
        return response.json()["actions"]

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()
