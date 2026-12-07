"""Load exact-tag LeRobot Pi05 weights, optionally compiling the sampler on CUDA.

Use MARKER_COMPILE_MODE=off for the reference. Restart with reduce-overhead
to test compilation. Warm both runtimes on the same real inputs before timing
them. Compare action chunks with an identical explicit diffusion noise tensor.
"""

import os
from pathlib import Path

from lerobot.policies.pi05.configuration_pi05 import PI05Config
from lerobot.policies.pi05.modeling_pi05 import PI05Policy
from safetensors.torch import load_file


def load_policy(path: str | Path) -> PI05Policy:
    """Load a complete snapshot and fail at startup on missing or incompatible weights."""
    mode = os.environ.get("MARKER_COMPILE_MODE", "off")
    if mode not in {"off", "reduce-overhead", "max-autotune-no-cudagraphs"}:
        raise ValueError(f"Unsupported MARKER_COMPILE_MODE={mode!r}")

    config = PI05Config.from_pretrained(path)
    config.device = "cuda"
    config.compile_model = False

    policy = PI05Policy(config)
    # This snapshot was saved by LeRobot and already has native 'model.' parameter names.
    # Strict loading propagates failures that the upstream remote checkpoint loader catches.
    weights = load_file(str(Path(path) / "model.safetensors"), device="cpu")
    policy.load_state_dict(weights, strict=True)
    if mode != "off":
        import torch

        compiled_sampler = torch.compile(policy.model.sample_actions, mode=mode)

        def sample_actions(images, img_masks, tokens, masks, noise=None, **kwargs):
            if noise is None:
                shape = (tokens.shape[0], config.chunk_size, config.max_action_dim)
                noise = policy.model.sample_noise(shape, tokens.device)
            return compiled_sampler(images, img_masks, tokens, masks, noise=noise, **kwargs)

        policy.model.sample_actions = sample_actions
    return policy.eval()


def benchmark_sampler(
    policy: PI05Policy, batch: dict, *, mode: str = "reduce-overhead", runs: int = 12
) -> dict:
    """Benchmark eager and compiled samplers using the same inputs and diffusion noise.

    Run offline with an eager policy. Output units for the errors are normalized
    action units, before the checkpoint's action postprocessor.
    """
    import statistics
    import time

    import torch

    if runs < 2 or os.environ.get("MARKER_COMPILE_MODE", "off") != "off":
        raise ValueError("The comparison needs an eager policy and at least two runs")
    generator = torch.Generator(device="cuda").manual_seed(17)
    noise = torch.randn(
        (1, policy.config.chunk_size, policy.config.max_action_dim),
        generator=generator,
        device="cuda",
        dtype=torch.float32,
    )

    @torch.inference_mode()
    def measure():
        result = policy.predict_action_chunk(batch, noise=noise).detach().clone()
        torch.cuda.synchronize()
        durations = []
        for _ in range(runs):
            start = time.perf_counter()
            policy.predict_action_chunk(batch, noise=noise)
            torch.cuda.synchronize()
            durations.append(1000 * (time.perf_counter() - start))
        return result, statistics.median(durations)

    eager_sampler = policy.model.sample_actions
    eager_result, eager_ms = measure()
    try:
        policy.model.sample_actions = torch.compile(eager_sampler, mode=mode)
        compiled_result, compiled_ms = measure()
    finally:
        policy.model.sample_actions = eager_sampler
    error = (compiled_result.float() - eager_result.float()).abs()
    return {
        "eager_median_ms": eager_ms,
        "compiled_median_ms": compiled_ms,
        "max_abs_action_error": error.max().item(),
        "mean_abs_action_error": error.mean().item(),
        "finite": bool(torch.isfinite(error).all()),
        "measured_iterations": runs,
    }


if __name__ == "__main__":
    import argparse
    import json

    from server import image, load_processors, vector

    parser = argparse.ArgumentParser(
        description="Compare Pi05 eager and compiled action sampling on recorded inputs."
    )
    parser.add_argument("snapshot", type=Path)
    parser.add_argument(
        "sample_dir", type=Path, help="Directory with sample.json, left_image.png, and wrist.png"
    )
    parser.add_argument(
        "--mode", default="reduce-overhead", choices=["reduce-overhead", "max-autotune-no-cudagraphs"]
    )
    parser.add_argument("--runs", default=12, type=int)
    args = parser.parse_args()

    metadata = json.loads((args.sample_dir / "sample.json").read_text())
    sample = {
        "observation.state": vector(json.dumps(metadata["observation.state"]), 8),
        "observation.cartesian_position": vector(json.dumps(metadata["observation.cartesian_position"]), 6),
        "observation.images.left_image": image((args.sample_dir / "left_image.png").read_bytes()),
        "observation.images.wrist": image((args.sample_dir / "wrist.png").read_bytes()),
        "task": "Put the marker into the pen holder",
    }
    model = load_policy(args.snapshot)
    preprocessor, _ = load_processors(model, args.snapshot)
    print(json.dumps(benchmark_sampler(model, preprocessor(sample), mode=args.mode, runs=args.runs)))
