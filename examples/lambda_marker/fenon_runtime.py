"""Replay a fixed-shape LeRobot π0.5 action chunk as a single CUDA graph."""

from copy import copy

import torch
from lerobot.policies.common.vla_utils import prepare_attention_masks_4d
from lerobot.utils.constants import OBS_LANGUAGE_ATTENTION_MASK, OBS_LANGUAGE_TOKENS
from transformers.cache_utils import DynamicLayer


class MarkerCudaGraph:
    """Refresh all observation tensors and diffusion noise before each replay.

    The server serializes calls to this object. The output is cloned so later
    replays cannot change an action chunk that is still in use.
    """

    def __init__(self, policy):
        self.policy = policy
        self.graph = None

    def _prepare_constants(self):
        policy = self.policy
        core = policy.model
        self.dt = -1.0 / core.config.num_inference_steps
        images, _ = policy._preprocess_images(self.inputs)
        camera_keys = {key for key in self.inputs if key.startswith("observation.images.")}
        if len(images) != 3 or camera_keys != {"observation.images.left_image", "observation.images.wrist"}:
            raise ValueError("Expected two live views and one masked placeholder")
        # The third image is a constant -1 placeholder created by LeRobot.
        self.empty_embedding = core.paligemma_with_expert.embed_image(images[-1])
        self.time_conditions = []
        for step in range(core.config.num_inference_steps):
            t = torch.tensor([1.0 + step * self.dt], device=self.noise.device, dtype=torch.float32)
            _, _, _, condition = core.embed_suffix(self.noise, t)
            self.time_conditions.append(condition)
        self.action_positions = torch.arange(core.config.chunk_size, device=self.noise.device)[None, :]
        core.paligemma_with_expert.paligemma.model.language_model.config._attn_implementation = "eager"
        core.paligemma_with_expert.gemma_expert.model.config._attn_implementation = "eager"

    def _sample(self):
        core = self.policy.model
        expert = core.paligemma_with_expert
        images, image_masks = self.policy._preprocess_images(self.inputs)
        embeddings = [expert.embed_image(image) for image in images[:-1]] + [self.empty_embedding]
        pad_parts = [
            mask[:, None].expand(-1, embedding.shape[1])
            for mask, embedding in zip(image_masks, embeddings, strict=True)
        ]
        embeddings.append(expert.embed_language_tokens(self.inputs[OBS_LANGUAGE_TOKENS]))
        pad_parts.append(self.inputs[OBS_LANGUAGE_ATTENTION_MASK])
        pad = torch.cat(pad_parts, dim=1)
        # All prefix tokens are bidirectional; all action tokens can see every valid prefix token.
        prefix_mask = prepare_attention_masks_4d(pad[:, :, None] & pad[:, None, :])
        _, prefix = expert.forward(
            attention_mask=prefix_mask,
            position_ids=pad.cumsum(1) - 1,
            inputs_embeds=[torch.cat(embeddings, dim=1), None],
            use_cache=True,
        )
        prefix_positions = pad.sum(dim=1, keepdim=True)
        positions = prefix_positions + self.action_positions
        length = core.config.chunk_size
        suffix_mask = prepare_attention_masks_4d(
            torch.cat((pad, torch.ones_like(self.action_positions, dtype=torch.bool)), dim=1)
            .unsqueeze(1)
            .expand(-1, length, -1)
        )
        # DynamicLayer.update concatenates new K/V and rebinds the two attributes.
        # Fork only the layer containers so each step sees the fresh call's original prefix.
        if any(type(layer) is not DynamicLayer for layer in prefix.layers):
            raise TypeError("This runtime requires DynamicLayer's out-of-place cache update")
        x = self.noise
        for condition in self.time_conditions:
            cache = copy(prefix)
            cache.layers = [copy(layer) for layer in prefix.layers]
            outputs, _ = expert.forward(
                attention_mask=suffix_mask,
                position_ids=positions,
                past_key_values=cache,
                inputs_embeds=[None, core.action_in_proj(x)],
                use_cache=False,
                adarms_cond=[None, condition],
            )
            velocity = core.action_out_proj(outputs[1].float())
            x = x + self.dt * velocity
        return x[:, :, : self.policy.config.output_features["action"].shape[0]]

    @torch.inference_mode()
    def predict_action_chunk(self, batch, *, noise=None):
        inputs = {
            key: value
            for key, value in batch.items()
            if torch.is_tensor(value) and (key.startswith(("observation.images.", "observation.language.")))
        }
        if noise is None:
            shape = (1, self.policy.config.chunk_size, self.policy.config.max_action_dim)
            noise = self.policy.model.sample_noise(shape, next(self.policy.parameters()).device)
        if self.graph is None:
            self.inputs = {key: tensor.contiguous().clone() for key, tensor in inputs.items()}
            self.noise = noise.contiguous().clone()
            self._prepare_constants()
            stream = torch.cuda.Stream()
            stream.wait_stream(torch.cuda.current_stream())
            with torch.cuda.stream(stream):
                for _ in range(3):
                    self._sample()
            torch.cuda.current_stream().wait_stream(stream)
            graph = torch.cuda.CUDAGraph()
            with torch.cuda.graph(graph, stream=stream):
                self.output = self._sample()
            self.graph = graph
        if inputs.keys() != self.inputs.keys():
            raise ValueError("Observation camera or token keys changed after graph capture")
        for key, tensor in inputs.items():
            target = self.inputs[key]
            if (tensor.shape, tensor.dtype, tensor.device) != (target.shape, target.dtype, target.device):
                raise ValueError(f"Unexpected tensor signature for {key}")
            target.copy_(tensor)
        self.noise.copy_(noise)
        self.graph.replay()
        return self.output.clone()
