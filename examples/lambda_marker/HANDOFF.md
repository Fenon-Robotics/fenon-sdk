# Fenon VLA lab handoff

**7 December 2026.** A lab workstation can run a recorded LeRobot observation through the local Fenon SDK and receive an action chunk from a Lambda GPU. The longer-term goal is plugging a wire or connector into GPU hardware. The deployed checkpoint was trained to put away a marker pen. The marker replay verifies the inference path. Connector insertion and closed-loop robot performance still need their own trials.

## What shipped

- **Checkpoint.** We considered FAVLA, ForceVLA, OpenPI and Flash-based runtimes for connector manipulation. For the working deployment we chose the released RoboColosseum DROID π₀.₅ marker checkpoint, which has corresponding robot observations available for replay. Its revision is `78e69b7ee560bf82b69cba7e098d44a0f3ab54f7`. We have no measured comparison of task success against GR00T. [Model](https://huggingface.co/RoboColosseum/droid-put-marker-pen-pi0.5) · [Pinned dataset](https://huggingface.co/datasets/RoboColosseum/droid-put-marker-pen/tree/0eb762aaf8b3ec844b4bd148043e52b260dad9f3)
- **GPU service.** A single-worker inference server runs on a Lambda A100-SXM4-40GB under `fenon-marker.service`. It listens on remote loopback port 8000. SSH forwards the lab workstation's loopback port 8000 to it. The instance was left running for lab access at the deployment rate of $1.99/hour. Get the current SSH destination and access from the instance owner. [Service and setup](README.md)
- **Inference optimization.** We adapted Fenon's CUDA Graph inference approach to the marker policy and compared it with eager inference using paired inputs and identical noise. The deployed runtime reports `cuda-graph`. [Runtime implementation](fenon_runtime.py) · [GR00T runtime background](https://www.fenon.ai/blogs/gr00t-n1-7-fenon-runtime)
- **SDK and LeRobot.** The SDK accepts a LeRobot observation and returns decoded actions. The replay script downloads a pinned dataset or accepts a local copy. A second example reads observations from a DROID/Franka station and prints predictions without commanding motion. Use the GitHub checkout for these features. [Merged SDK PR #6](https://github.com/Fenon-Robotics/fenon-sdk/pull/6) · [Franka station guide](franka.md)

## What crosses the tunnel

The workstation supplies synchronized left and wrist RGB images (640 × 360 each), eight state values and six Cartesian pose values. The server returns 50 time steps, each containing seven absolute Franka joint targets and one gripper target. For an observation loaded by the pinned LeRobot reader, the SDK call is:

```python
from fenon import Fenon

with Fenon.policy_client(base_url="http://localhost:8000") as client:
    actions = client.predict_observation(observation)
```

## Reproduce the lab smoke test

1. Install Git, OpenSSH and uv on the workstation. Set `LAMBDA_SSH_HOST` to the SSH destination supplied by the instance owner. Use an authorized SSH identity. The client uses the tunnel directly and needs no cloud provisioning credentials.
2. Open the tunnel and leave this terminal running.

   ```sh
   ssh -NT -o ExitOnForwardFailure=yes \
     -L 127.0.0.1:8000:127.0.0.1:8000 "${LAMBDA_SSH_HOST:?Set the GPU SSH destination}"
   ```

3. In a second terminal, check the server and replay episode 0, frame 0. This pins the SDK to the verified merge and uses LeRobot 0.6.1. The first replay downloads data from Hugging Face.

   ```sh
   curl -fsS http://localhost:8000/health
   git clone https://github.com/Fenon-Robotics/fenon-sdk.git
   cd fenon-sdk
   git switch --detach fe4314dd45967026c41bfb4d6361491be179f198
   uv run --no-project --python 3.12 --with-editable '.[policy]' \
     --with 'lerobot[dataset]==0.6.1' python examples/lambda_marker/lerobot_replay.py
   ```

The health response identifies the checkpoint, revision, GPU and runtime. The replay checks that all 400 values are finite and prints the first action, shape `[50, 8]` and round-trip time. For an existing dataset cache, append `--dataset-root PATH`. For a replacement GPU host or a service restart, use the [deployment instructions](README.md).

## Verification record

| Check | Observed result |
| --- | --- |
| Warm A100 inference and action decoding | Median 313.74 ms eager and 114.80 ms with CUDA Graph across 12 paired samples. |
| Numerical agreement | All 6,000 action values matched over 15 paired comparisons spanning six recorded observations. |
| Local SDK through SSH | Median 224.1 ms across five warm requests, including both camera uploads. |
| Fresh GitHub checkout on macOS | Episode 0, frame 0 returned a finite 50 × 8 chunk in a single 526.1 ms round trip. |
| Repository checks | All seven checks passed on merged commit `fe4314d`. |

The server timings exclude workstation transport. The fresh-checkout result is one request and gives no latency distribution. [Benchmark results](results/a100-cuda-graph.json) · [Merged CI run](https://github.com/Fenon-Robotics/fenon-sdk/actions/runs/47861760679)

## Where the next lab session starts

First reproduce the recorded frame. Then follow the [live Franka guide](franka.md) to inspect predictions from the station's own cameras and state while the arm stays stationary. That physical-station check is still outstanding. Before trying the original connector task, identify a checkpoint trained for the target connector and embodiment, or collect demonstrations and fine-tune one. Record insertion success separately from inference latency.
