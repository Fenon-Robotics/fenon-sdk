"""Read one observation from an active DROID station and print the marker policy's actions."""

import argparse
import json

import numpy as np
from PIL import Image

from fenon import Fenon


def marker_observation(state, images, *, left_serial, wrist_serial):
    """Translate DROID robot_state and ZED frames to the trained LeRobot feature layout."""
    if left_serial == wrist_serial:
        raise ValueError("The exterior and wrist cameras must have distinct serial numbers")

    def rgb(serial):
        pixels = np.asarray(images[f"{serial}_left"])
        if pixels.ndim != 3 or pixels.shape[2] not in (3, 4) or pixels.dtype != np.uint8:
            raise ValueError(f"Expected a BGR or BGRA uint8 ZED frame from {serial}")
        frame = Image.fromarray(np.ascontiguousarray(pixels[..., :3][..., ::-1]))
        return np.asarray(frame.resize((640, 360), Image.Resampling.LANCZOS))

    joints = np.asarray(state["joint_positions"], dtype=np.float32).reshape(7)
    gripper = np.asarray(state["gripper_position"], dtype=np.float32).reshape(1)
    return {
        "observation.images.left_image": rgb(left_serial),
        "observation.images.wrist": rgb(wrist_serial),
        "observation.state": np.concatenate((joints, gripper)),
        "observation.cartesian_position": np.asarray(state["cartesian_position"], dtype=np.float32).reshape(
            6
        ),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nuc-ip", required=True, help="IP of the already-running DROID robot RPC server")
    parser.add_argument("--left-serial", required=True, help="Serial number of the left exterior ZED")
    parser.add_argument("--wrist-serial", required=True, help="Serial number of the wrist ZED")
    parser.add_argument("--base-url", default="http://localhost:8000")
    args = parser.parse_args()

    from droid.camera_utils.wrappers.multi_camera_wrapper import MultiCameraWrapper
    from droid.misc.server_interface import ServerInterface

    rpc = ServerInterface(ip_address=args.nuc_ip, launch=False)
    try:
        cameras = MultiCameraWrapper()
        try:
            state, _ = rpc.get_robot_state()
            views, _ = cameras.read_cameras()
            observation = marker_observation(
                state, views["image"], left_serial=args.left_serial, wrist_serial=args.wrist_serial
            )
        finally:
            cameras.disable_cameras()
    finally:
        rpc.server.close()
    with Fenon.policy_client(base_url=args.base_url) as client:
        actions = client.predict_observation(observation)
    print(json.dumps(actions))


if __name__ == "__main__":
    main()
