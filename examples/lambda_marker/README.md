# RoboColosseum marker policy on Lambda

Run the Fenon SDK on the lab workstation and forward its localhost port 8000 to the policy server on the GPU host. The released marker checkpoint expects two 640 × 360 RGB views, an eight-value Franka state, and a six-value Cartesian pose. It returns 50 rows of seven absolute joint targets and one gripper target. Its training task is putting a marker pen away. Connector insertion would require separate validation. [Checkpoint](https://huggingface.co/RoboColosseum/droid-put-marker-pen-pi0.5/tree/78e69b7ee560bf82b69cba7e098d44a0f3ab54f7)

## Connect a lab workstation

Install Git, OpenSSH and uv. Clone the SDK and open its repository root.

```sh
git clone https://github.com/Fenon-Robotics/fenon-sdk.git
cd fenon-sdk
```

Ask the instance administrator for the SSH destination (login name and hostname) and access using your own SSH key. The SSH account needs forwarding enabled. The SDK's local policy client uses the tunnel directly and requires no Fenon login or Lambda provisioning key. Set `LAMBDA_SSH_HOST` to the supplied SSH destination, then leave this command running on the workstation.

```sh
ssh -o ExitOnForwardFailure=yes -NT \
  -L 127.0.0.1:8000:127.0.0.1:8000 "${LAMBDA_SSH_HOST:?Set the GPU SSH destination}"
```

In a second terminal on the same workstation, open the SDK checkout and check the model server.

```sh
curl --fail --silent --show-error http://localhost:8000/health
```

The response includes `model`, `revision`, `device`, and `runtime`. The accelerated service reports `RoboColosseum/droid-put-marker-pen-pi0.5` and `cuda-graph`.

## Replay a recorded observation

From the SDK repository root, run the first frame of episode 0 through localhost. This command installs the SDK from your checkout and the LeRobot 0.6.1 dataset reader into a uv environment. The workstation can use CPU.

```sh
uv run --no-project --python 3.12 --with-editable '.[policy]' --with 'lerobot[dataset]==0.6.1' python examples/lambda_marker/lerobot_replay.py
```

The script prints the episode and frame indices, the first action, the action shape `[50, 8]`, and the elapsed time for the SDK request. Its first run downloads the pinned dataset from Hugging Face and may fetch video files shared across episodes. Append `--dataset-root PATH` to reuse a local copy. [Source dataset](https://huggingface.co/datasets/RoboColosseum/droid-put-marker-pen/tree/0eb762aaf8b3ec844b4bd148043e52b260dad9f3)

To replay your own observation, place `left_image.png`, `wrist.png`, and `sample.json` together in a directory. The JSON object must contain `observation.state` (eight numbers) and `observation.cartesian_position` (six numbers) from the same observation as the camera frames. Set `SAMPLE_DIR` to that directory. This example prints all 50 rows.

```sh
uv run --no-project --python 3.12 --with-editable . python examples/lambda_marker/replay.py --sample-dir "${SAMPLE_DIR:?Set the observation directory}"
```

For live observations, open the tunnel on the Franka camera workstation and follow the [DROID station guide](franka.md).

## Start the server on a fresh GPU host

The tested configuration uses a Linux Lambda A100-SXM4-40GB host with an NVIDIA driver supporting CUDA 12.8, Python 3.12, and uv. The server requires CUDA in both eager and graph modes. The initial install and model load need network access to the package indexes and Hugging Face, plus storage for the model weights and dependencies. Clone the same SDK revision on the GPU host. From its repository root, run as the account that will own the service.

```sh
cd examples/lambda_marker
nvidia-smi
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python --torch-backend cu128 \
  'lerobot[pi]==0.6.1' fastapi python-multipart uvicorn pillow
.venv/bin/python -c 'import torch; print(torch.cuda.get_device_name(0))'
MARKER_RUNTIME=cuda-graph OMP_NUM_THREADS=4 MKL_NUM_THREADS=4 \
  .venv/bin/uvicorn server:app --host 127.0.0.1 --port 8000
```

Keep one worker per service. The first startup downloads the pinned checkpoint and tokenizer into the service account's Hugging Face cache. Wait for `/health` on the host to return successfully. The first prediction captures the CUDA graph.

## Install or restart the system service

For an existing deployment, an authorized administrator can restart the service on the GPU host and inspect its logs.

```sh
sudo systemctl restart fenon-marker.service
sudo journalctl -u fenon-marker.service -n 50 --no-pager
curl --retry 60 --retry-connrefused --retry-delay 2 --fail http://127.0.0.1:8000/health
```

For a new installation, stop the foreground server with Ctrl-C after its successful first startup. From the same example directory, adapt the supplied unit to the checkout path and service account. These commands assume a standard Linux checkout path without spaces and the account's default Hugging Face cache. Keep the checkout and virtual environment in place while the unit is installed.

```sh
sed -e "s|^User=.*|User=$(id -un)|" \
    -e "s|/home/ubuntu/fenon-marker|$(pwd -P)|g" fenon-marker.service | \
  sudo tee /etc/systemd/system/fenon-marker.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now fenon-marker.service
sudo systemctl status fenon-marker.service --no-pager
```

The unit uses the populated cache offline. If startup fails, check the journal and confirm the unit's user can read the checkout and its own cache. Repeat the localhost health check and dataset replay after restart.

## A100 measurements

On the A100-SXM4-40GB, 12 paired warm samples gave median inference and action decoding of 313.74 ms in eager mode and 114.80 ms with the Fenon CUDA graph. All 6,000 action values matched across 15 paired comparisons on six recorded observations with identical noise per pair. The local SDK median was 224.1 ms across five warm requests through SSH, including both camera uploads. These offline measurements cover the marker policy. [Paired measurements](results/a100-cuda-graph.json)
