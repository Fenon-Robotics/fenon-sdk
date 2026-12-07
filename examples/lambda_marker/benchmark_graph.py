"""Compare eager and raw CUDA graph sampling on recorded marker observations."""

import argparse
import json
import statistics
import time
from pathlib import Path

import torch
from fenon_runtime import MarkerCudaGraph
from huggingface_hub import snapshot_download
from policy_acceleration import load_policy
from server import MODEL, REVISION, image, load_processors, vector


def load_sample(directory):
    row = json.loads((directory / "sample.json").read_text())
    return {
        "observation.state": vector(json.dumps(row["observation.state"]), 8),
        "observation.cartesian_position": vector(json.dumps(row["observation.cartesian_position"]), 6),
        "observation.images.left_image": image((directory / "left_image.png").read_bytes()),
        "observation.images.wrist": image((directory / "wrist.png").read_bytes()),
        "task": "Put the marker into the pen holder",
    }


@torch.inference_mode()
def run(directory, runs, *, policy=None, processors=None):
    torch.set_num_threads(4)
    path = snapshot_download(MODEL, revision=REVISION, local_files_only=True)
    policy = load_policy(path) if policy is None else policy
    pre, post = load_processors(policy, path) if processors is None else processors
    manifest = directory / "manifest.json"
    paths = (
        [directory / row["directory"] for row in json.loads(manifest.read_text())]
        if manifest.exists()
        else [directory]
    )
    graph = MarkerCudaGraph(policy)
    methods = {"eager": policy, "graph": graph}
    inputs = [pre(load_sample(path)) for path in paths]
    print("loaded", len(inputs), "inputs", list(inputs[0]), flush=True)
    times = {name: [] for name in methods}
    targets = [json.loads((path / "sample.json").read_text()).get("action") for path in paths]
    squared_errors = {name: [] for name in methods}
    errors = []
    cosines = []
    flips = 0
    gen = torch.Generator(device="cuda").manual_seed(927)
    for i in range(runs + 3):
        batch = inputs[i % len(inputs)]
        noise = torch.randn((1, 50, 32), generator=gen, device="cuda")
        pair = {}
        for name in ["eager", "graph"] if i % 2 == 0 else ["graph", "eager"]:
            torch.cuda.synchronize()
            start = time.perf_counter()
            pair[name] = post(methods[name].predict_action_chunk(batch, noise=noise)).float().cpu()
            torch.cuda.synchronize()
            if i >= 3:
                times[name].append(1000 * (time.perf_counter() - start))
        target = targets[i % len(targets)]
        if target is not None:
            actual = torch.tensor(target, dtype=torch.float32)
            for name in methods:
                squared_errors[name].append((pair[name][0] - actual).square().mean(dim=0))
        errors.append((pair["eager"] - pair["graph"]).abs().amax(dim=(0, 1)))
        cosines.append(
            torch.nn.functional.cosine_similarity(
                pair["eager"].flatten(), pair["graph"].flatten(), dim=0
            ).item()
        )
        flips += ((pair["eager"][..., 7] >= 0.5) != (pair["graph"][..., 7] >= 0.5)).sum().item()
    print(
        json.dumps(
            {
                "observations": len(inputs),
                "timed_pairs": runs,
                "median_ms": {name: statistics.median(x) for name, x in times.items()},
                "milliseconds": times,
                "max_absolute_error_by_dimension": torch.stack(errors).amax(dim=0).tolist(),
                "mse_by_dimension": {
                    k: torch.stack(v).mean(dim=0).tolist() for k, v in squared_errors.items() if v
                },
                "min_cosine": min(cosines),
                "gripper_flips_at_half": flips,
            }
        ),
        flush=True,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--runs", type=int, default=12)
    args = parser.parse_args()
    run(args.directory, args.runs)
