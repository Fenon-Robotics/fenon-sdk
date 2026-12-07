# Read a live Franka observation

Run this example on the DROID camera workstation with the existing Franka RPC service running on its NUC, the ZED SDK and configured DROID station environment, and this checkout of the Fenon SDK installed with its `policy` extra. Forward port 8000 on that workstation to the Lambda server. Use the [workstation setup](README.md#connect-a-lab-workstation) for the checkout, SSH destination and health check. From the SDK repository root, install into the station's active Python environment (`python -m pip install -e '.[policy]'`, Python 3.11+). The station supplies DROID, the ZED bindings and camera access. Set `DROID_NUC_IP`, `LEFT_ZED_SERIAL` and `WRIST_ZED_SERIAL` to the station's RPC address and serial numbers.

```sh
python examples/lambda_marker/franka_observe.py \
  --nuc-ip "$DROID_NUC_IP" \
  --left-serial "$LEFT_ZED_SERIAL" \
  --wrist-serial "$WRIST_ZED_SERIAL" \
  --base-url http://localhost:8000
```

The program attaches to the active DROID RPC service with `launch=False`, opens the ZED cameras, reads the robot state and one camera frame per view, then releases the connections. It prints a predicted action chunk. An application already holding the cameras can instead call `marker_observation(raw["robot_state"], raw["image"], left_serial=..., wrist_serial=...)` with the result of its existing `RobotEnv.get_observation()`. DROID reads the state and camera views sequentially. The generic RoboColosseum `DroidRobot()` constructor creates a `RobotEnv` with its default reset behavior. [DROID environment](https://github.com/droid-dataset/droid/blob/33ae6a67274f36d2e29525b86f23a56616ef43a7/droid/robot_env.py) · [RPC client](https://github.com/droid-dataset/droid/blob/33ae6a67274f36d2e29525b86f23a56616ef43a7/droid/misc/server_interface.py)

| Field | Convention |
| --- | --- |
| Left and wrist cameras | Left eye of each ZED, converted from BGR/BGRA to RGB and resized to 640 × 360 with Lanczos, following RoboColosseum's camera conversion. |
| `observation.state` | Seven joint positions in radians, in DROID order, followed by gripper closure. DROID computes closure as one minus the current width divided by maximum width. Zero is open and one is closed. |
| `observation.cartesian_position` | DROID forward-kinematics position in metres followed by roll, pitch, yaw in radians, using SciPy's lower-case `xyz` Euler convention. |
| Returned actions | 50 rows of seven absolute joint-position targets in radians and a gripper-position target. For actuation the RoboColosseum DROID joint-position adapter thresholds the eighth value at `> 0.5`. The inference client preserves its raw value. |

The training recording uses 30 frames per second. The pinned DROID environment declares a 15 Hz control rate, so a controller must account for the station's actual scheduling before executing a chunk. This script performs observation and inference only. The model and feature mapping target the Franka/DROID embodiment; LeRobot provides the checkpoint format, and DROID provides the hardware connection. A physical closed-loop marker insertion remains unverified. [Dataset schema](https://huggingface.co/datasets/RoboColosseum/droid-put-marker-pen/blob/0eb762aaf8b3ec844b4bd148043e52b260dad9f3/meta/info.json) · [RoboColosseum Franka adapter](https://github.com/RoboColosseum/robocolosseum-client/blob/a06decff1a8fedb2b1c3435b048741b8be7ada03/src/colosseum_client/robots/franka.py) · [DROID state and commands](https://github.com/droid-dataset/droid/blob/33ae6a67274f36d2e29525b86f23a56616ef43a7/droid/franka/robot.py) · [Euler conversion](https://github.com/droid-dataset/droid/blob/33ae6a67274f36d2e29525b86f23a56616ef43a7/droid/misc/transformations.py)

## Use a chunk in an operator-controlled DROID loop

The hardware API is `DroidRobot.execute(row)` for an existing adapter configured with `action_space="joint_position"` and a matching underlying DROID environment. A single call submits one absolute joint target and the thresholded gripper command. The upstream default `RobotEnv.step` issues the command without blocking on arrival. The caller owns cadence, station limits, stopping, and replanning. [Franka command implementation](https://github.com/RoboColosseum/robocolosseum-client/blob/a06decff1a8fedb2b1c3435b048741b8be7ada03/src/colosseum_client/robots/franka.py) · [DROID action dispatch](https://github.com/droid-dataset/droid/blob/33ae6a67274f36d2e29525b86f23a56616ef43a7/droid/robot_env.py)

For a station configured at 15 Hz, successive on-time updates normally advance by two of the 30 Hz prediction rows. In an existing 15 Hz control callback, select the row by elapsed time from the observation that produced the chunk. This accounts for inference and transport latency. The following snippet **commands the real arm** when called. Supply a chunk already checked against the station’s motion constraints.

```python
import time

import numpy as np


def dispatch_current_target(robot, checked_actions, observed_at):
    # observed_at is time.monotonic() captured on this host at observation time.
    if robot.action_space_name != "joint_position":
        raise ValueError("Configure the DROID adapter for joint_position")
    chunk = np.asarray(checked_actions, dtype=np.float32)
    if chunk.shape != (50, 8) or not np.isfinite(chunk).all():
        raise ValueError("Expected 50 finite eight-value joint-position targets")
    age = time.monotonic() - observed_at
    if 0 <= age < len(chunk) / 30:
        robot.execute(chunk[int(age * 30)])
        return True
    return False  # The caller can request a fresh observation and action chunk.
```

The read-only example never calls this function. Timing and task success on a physical arm require station testing.
