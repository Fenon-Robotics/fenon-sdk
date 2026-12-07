"""Send a recorded Franka observation and print its returned action chunk."""

import argparse
import json
import time
from pathlib import Path

from fenon import Fenon


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument(
        "--sample-dir", required=True, type=Path, help="Folder with left_image.png, wrist.png and sample.json"
    )
    args = parser.parse_args()
    sample = args.sample_dir
    observation = json.loads((sample / "sample.json").read_text())
    with Fenon.policy_client(base_url=args.url) as client:
        start = time.perf_counter()
        actions = client.predict(
            left_image=sample / "left_image.png",
            wrist_image=sample / "wrist.png",
            state=observation["observation.state"],
            cartesian_position=observation["observation.cartesian_position"],
        )
        elapsed_ms = (time.perf_counter() - start) * 1000
    print(json.dumps({"round_trip_ms": round(elapsed_ms, 1), "actions": actions}, allow_nan=False))


if __name__ == "__main__":
    main()
