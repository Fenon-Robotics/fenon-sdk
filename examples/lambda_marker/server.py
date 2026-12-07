"""Serve the RoboColosseum marker policy with its published LeRobot processors."""

import json
import os
from contextlib import asynccontextmanager
from io import BytesIO
from threading import Lock
from time import perf_counter

import numpy as np
import torch
from fastapi import FastAPI, File, Form, HTTPException, Response
from huggingface_hub import snapshot_download
from lerobot.policies.factory import make_pre_post_processors
from PIL import Image
from policy_acceleration import load_policy

MODEL = "RoboColosseum/droid-put-marker-pen-pi0.5"
REVISION = "78e69b7ee560bf82b69cba7e098d44a0f3ab54f7"


def load_processors(policy, path):
    # These five tokenizer files have the same blob IDs as Google's PaliGemma release.
    tokenizer_path = snapshot_download(
        "leo009/paligemma-3b-pt-224",
        revision="39996beb6fb17c5d16a50d3ef8f7a96ad9d03986",
        allow_patterns=[
            "added_tokens.json",
            "special_tokens_map.json",
            "tokenizer.*",
            "tokenizer_config.json",
        ],
    )
    return make_pre_post_processors(
        policy.config,
        pretrained_path=path,
        preprocessor_overrides={"tokenizer_processor": {"tokenizer_name": tokenizer_path}},
    )


@asynccontextmanager
async def lifespan(app):
    path = snapshot_download(MODEL, revision=REVISION)
    policy = load_policy(path)
    app.state.pre, app.state.post = load_processors(policy, path)
    runtime = os.environ.get("MARKER_RUNTIME", "eager")
    if runtime == "cuda-graph":
        from fenon_runtime import MarkerCudaGraph

        app.state.policy = MarkerCudaGraph(policy)
    elif runtime == "eager":
        app.state.policy = policy
    else:
        raise ValueError(f"Unsupported marker runtime: {runtime}")
    app.state.runtime = runtime
    yield


app = FastAPI(lifespan=lifespan)
lock = Lock()


def vector(value, size):
    array = np.asarray(json.loads(value), dtype=np.float32)
    if array.shape != (size,) or not np.isfinite(array).all():
        raise ValueError(f"Expected {size} finite values")
    return torch.from_numpy(array)


def image(data):
    with Image.open(BytesIO(data)) as frame:
        if frame.size != (640, 360):
            raise ValueError("Camera frames must be 640 by 360 pixels")
        pixels = np.array(frame.convert("RGB"))
    return torch.from_numpy(pixels).permute(2, 0, 1).float().div_(255)


@app.get("/health")
def health():
    return {
        "model": MODEL,
        "revision": REVISION,
        "device": torch.cuda.get_device_name(),
        "runtime": app.state.runtime,
    }


@app.post("/predict")
def predict(
    response: Response,
    left: bytes = File(),
    wrist: bytes = File(),
    state: str = Form(),
    cartesian: str = Form(),
):
    started = perf_counter()
    try:
        sample = {
            "observation.state": vector(state, 8),
            "observation.cartesian_position": vector(cartesian, 6),
            "observation.images.left_image": image(left),
            "observation.images.wrist": image(wrist),
            "task": "Put the marker into the pen holder",
        }
    except (OSError, ValueError, TypeError) as exc:
        raise HTTPException(422, str(exc)) from exc
    with lock, torch.inference_mode():
        inputs = app.state.pre(sample)
        chunk = app.state.policy.predict_action_chunk(inputs)
        actions = app.state.post(chunk)[0].detach().cpu()
    if actions.shape != (50, 8) or not torch.isfinite(actions).all():
        raise RuntimeError("Policy returned an invalid action chunk")
    response.headers["Server-Timing"] = f"policy;dur={(perf_counter() - started) * 1000:.2f}"
    return {"actions": actions.tolist()}
