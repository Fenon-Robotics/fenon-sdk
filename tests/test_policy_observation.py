import json
from email import policy
from email.parser import BytesParser
from io import BytesIO
from pathlib import Path

import httpx2
import pytest

from fenon import Fenon

np = pytest.importorskip("numpy")
Image = pytest.importorskip("PIL.Image")


@pytest.fixture
def observation():
    colors = np.array([19, 100, 255], dtype=np.uint8)
    rgb = np.broadcast_to(colors, (360, 640, 3)).copy()
    return {
        "observation.images.left_image": rgb,
        "observation.images.wrist": rgb.transpose(2, 0, 1).astype("float32") / 255,
        "observation.state": np.arange(8, dtype=np.float32),
        "observation.cartesian_position": np.arange(6),
    }


@pytest.mark.parametrize("source", ["array", "tensor", "file"])
def test_observation_upload(monkeypatch, tmp_path: Path, observation, source):
    client = Fenon.policy_client()
    expected = observation["observation.images.left_image"].copy()

    def reply(request: httpx2.Request):
        assert request.url.path == "/predict"
        header = f"Content-Type: {request.headers['Content-Type']}\r\n\r\n".encode()
        message = BytesParser(policy=policy.default).parsebytes(header + request.read())
        parts: dict[str, bytes] = {}
        for part in message.iter_parts():
            field = part.get_param("name", header="content-disposition")
            payload = part.get_payload(decode=True)
            assert isinstance(field, str)
            assert isinstance(payload, bytes)
            parts[field] = payload
        for name in ("left", "wrist"):
            with Image.open(BytesIO(parts[name])) as image:
                np.testing.assert_array_equal(np.asarray(image), expected)
        assert json.loads(parts["state"]) == list(range(8))
        assert json.loads(parts["cartesian"]) == list(range(6))
        return httpx2.Response(200, json={"actions": [[0.0] * 8] * 50})

    client.close()
    monkeypatch.setattr(
        client,
        "_http",
        httpx2.Client(base_url="http://localhost:8000", transport=httpx2.MockTransport(reply)),
    )
    with client:
        if source == "file":
            path = tmp_path / "color.png"
            Image.fromarray(expected).save(path)
            result = client.predict(
                left_image=path, wrist_image=path, state=list(range(8)), cartesian_position=list(range(6))
            )
        else:
            if source == "tensor":
                torch = pytest.importorskip("torch")
                observation = {key: torch.from_numpy(value) for key, value in observation.items()}
            result = client.predict_observation(observation)
    assert result == [[0.0] * 8] * 50


@pytest.mark.parametrize(
    ("key", "value", "error"),
    [
        ("observation.images.wrist", np.full((3, 360, 640), 1.1), "within"),
        ("observation.images.left_image", np.zeros((1, 360, 640, 3), dtype=np.uint8), "CHW"),
        ("observation.state", np.ones(7), "8 finite numbers"),
        ("observation.cartesian_position", np.full(6, np.nan), "6 finite numbers"),
    ],
)
def test_invalid_observation(observation, key, value, error):
    observation[key] = value
    with Fenon.policy_client() as client, pytest.raises(ValueError, match=error):
        client.predict_observation(observation)
