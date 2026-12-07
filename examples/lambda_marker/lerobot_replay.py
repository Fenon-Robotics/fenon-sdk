"""Run a real LeRobot dataset frame through the localhost Fenon policy client."""

import argparse
import json
import math
from pathlib import Path
from time import perf_counter

from lerobot.datasets.lerobot_dataset import LeRobotDataset

from fenon import Fenon

DATASET = "RoboColosseum/droid-put-marker-pen"
REVISION = "0eb762aaf8b3ec844b4bd148043e52b260dad9f3"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--dataset-root", type=Path, help="Use a local copy of the dataset")
    args = parser.parse_args()

    dataset = LeRobotDataset(
        DATASET, root=args.dataset_root, episodes=[0], revision=REVISION, video_backend="pyav"
    )
    observation = dataset[0]
    with Fenon.policy_client(base_url=args.url) as client:
        started = perf_counter()
        actions = client.predict_observation(observation)
        elapsed = perf_counter() - started

    if len(actions) != 50 or any(len(row) != 8 or not all(map(math.isfinite, row)) for row in actions):
        raise ValueError("Expected a finite 50 x 8 marker-policy action chunk")
    print(
        json.dumps(
            {
                "dataset": DATASET,
                "episode_index": int(observation["episode_index"]),
                "frame_index": int(observation["frame_index"]),
                "action_shape": [len(actions), len(actions[0])],
                "first_action": actions[0],
                "round_trip_ms": round(1000 * elapsed, 1),
            }
        )
    )


if __name__ == "__main__":
    main()
