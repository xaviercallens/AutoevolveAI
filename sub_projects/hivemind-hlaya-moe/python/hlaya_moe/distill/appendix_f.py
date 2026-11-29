"""H-Net Appendix F 16 GB VRAM Modular Distillation Pipeline (Spec Section 3.3).

Implements the complete Appendix F grafting & distillation protocol for attaching
byte-level two-stage H-Net ``(3,3)-DC`` local edges around a frozen NF4 7B LLM
backbone (`Qwen2.5-Coder-7B-Instruct` or `DeepSeek-R1-Distill-Qwen-7B`, ~3.8 GiB):

1. **Frozen Quantized Backbone Adapter Interface:**
   - Exact QLoRA 4-bit NormalFloat (NF4) lookup table (Dettmers et al. 2023) with
     blockwise ``absmax`` quantization and packed ``uint8`` nibble storage
     (`NF4QuantizedLinear`), zero trainable parameters, and exact differentiable
     pass-through to upstream H-Net encoders.
   - `NF4QuantizationSpec` modeling the canonical 7B NF4 backbone (~3.80 GiB VRAM).
   - `FrozenQuantizedBackboneAdapter` enforcing permanent ``eval()`` mode, strict
     ``requires_grad=False`` immutability, and causal teacher hidden state synthesis.
2. **Stage 2A Warmup (Alignment — Spec 20B bytes `HiveLean-2026`):**
   - Auxiliary boundary alignment ``L_BCE`` on Lean 4 token starts (Stage 0 & Stage 1).
   - ``0.02 * L_MSE`` causally 1-step shifted hidden state alignment: every student
     macro-chunk at byte ``t`` aligns strictly to teacher token ``token_id[t] - 1``
     (completed strictly at bytes ``< t``), eliminating tokenization bias and future
     leakage.
3. **Stage 2B End-to-End Release (Spec 30B bytes):**
   - Progressive cosine decay of ``L_BCE`` and ``0.02 * L_MSE`` down to ``0.0``,
     releasing the model onto pure ``L_AR + 0.03 * (L_ratio^0 + L_ratio^1)`` so
     the dynamic chunker discovers optimal Lean 4 / Rust / LaTeX macro-chunks.
4. **HiveLean-2026 Streamed Parquet Ingestion & Telemetry Enforcement:**
   - Streamed `pyarrow.parquet` loading with manifest SHA-256 integrity checks and
     explicit isolation of `NS_OPENAI_TRAP` negative records from distillation.
   - Integrated `mcp-vram-telemetry` profiling enforcing ``<= 15.2 GiB`` peak VRAM
     with tamper-evident SHA-256 receipts under ``/mnt/data/.../benchmarks/``.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import torch
import torch.nn as nn
import torch.nn.functional as F
from torch import Tensor

from hlaya_moe.hnet.blocks import RMSNorm, RotaryEmbedding
from hlaya_moe.hnet.dynamic_chunking import DEFAULT_RATIO_LOSS_ALPHA
from hlaya_moe.hnet.model import (
    BYTE_VOCAB_SIZE,
    SPEC_D2,
    SPEC_MAX_SEQ_LEN,
    HNetConfig,
    HNetForwardOutput,
    HNetTwoStageDC,
)
from hlaya_moe.telemetry import (
    BYTES_PER_GIB,
    DISTILL_16GB_HARD_CEILING_GIB,
    NF4_7B_SPEC_HEADS,
    NF4_7B_SPEC_INTERMEDIATE,
    NF4_7B_SPEC_KV_HEADS,
    NF4_7B_SPEC_LAYERS,
    NF4_7B_SPEC_PARAMS,
    NF4_DEFAULT_BLOCK_SIZE,
    NF4_DEFAULT_DOUBLE_QUANT_BLOCK_SIZE,
    NF4_DISTILL_NON_QUANT_FRACTION,
    TelemetryProfile,
    TelemetryReceipt,
    VramBudgetBreakdown,
    VramTelemetryProfiler,
    estimate_distill_vram_budget,
    estimate_nf4_weight_bytes,
)

# Canonical Appendix F distillation constants (Spec Section 3.3).
STAGE_2A_MSE_WEIGHT: float = 0.02
STAGE_2A_DEFAULT_BCE_WEIGHT: float = 1.0
STAGE_2A_DEFAULT_AR_WEIGHT: float = 1.0
STAGE_2B_RATIO_ALPHA: float = DEFAULT_RATIO_LOSS_ALPHA  # 0.03
SPEC_STAGE_2A_BUDGET_BYTES: int = 20_000_000_000  # 20B bytes HiveLean-2026
SPEC_STAGE_2B_BUDGET_BYTES: int = 30_000_000_000  # 30B bytes end-to-end release

# Exact QLoRA 4-bit NormalFloat (NF4) quantile codebook (Dettmers et al. 2023).
NF4_QUANT_LEVELS: tuple[float, ...] = (
    -1.0,
    -0.6961928009986877,
    -0.5250730514526367,
    -0.39491748809814453,
    -0.28444138169288635,
    -0.18477343022823334,
    -0.09105003625154495,
    0.0,
    0.07958029955625534,
    0.16093020141124725,
    0.24611230194568634,
    0.33791524171829224,
    0.44070982933044434,
    0.5626170039176941,
    0.7229568362236023,
    1.0,
)

_TRAP_CORPUS_NAME: str = "NS_OPENAI_TRAP"


class DistillationPhase(StrEnum):
    """Execution phases of the Appendix F modular distillation schedule."""

    STAGE_2A_WARMUP = "stage_2a_warmup"
    STAGE_2B_RELEASE = "stage_2b_release"


@dataclass(frozen=True)
class NF4QuantizationSpec:
    """Architecture and NF4 VRAM budget metadata for a frozen 7B teacher backbone."""

    model_name: str = "Qwen2.5-Coder-7B-Instruct"
    total_params: int = NF4_7B_SPEC_PARAMS
    hidden_size: int = SPEC_D2
    num_layers: int = NF4_7B_SPEC_LAYERS
    num_heads: int = NF4_7B_SPEC_HEADS
    num_kv_heads: int = NF4_7B_SPEC_KV_HEADS
    intermediate_size: int = NF4_7B_SPEC_INTERMEDIATE
    block_size: int = NF4_DEFAULT_BLOCK_SIZE
    double_quant: bool = True
    double_quant_block_size: int = NF4_DEFAULT_DOUBLE_QUANT_BLOCK_SIZE
    non_quantized_fraction: float = NF4_DISTILL_NON_QUANT_FRACTION

    def estimated_vram_bytes(self) -> int:
        """Exact NF4 weight + double-quantization metadata footprint in bytes."""
        return estimate_nf4_weight_bytes(
            self.total_params,
            block_size=self.block_size,
            double_quant=self.double_quant,
            double_quant_block_size=self.double_quant_block_size,
            non_quantized_fraction=self.non_quantized_fraction,
        )

    def estimated_vram_gib(self) -> float:
        """Exact NF4 footprint in GiB (~3.80 GiB for 7B backbones)."""
        return round(self.estimated_vram_bytes() / float(BYTES_PER_GIB), 6)

    @classmethod
    def qwen2_5_coder_7b(cls) -> NF4QuantizationSpec:
        """Canonical `Qwen2.5-Coder-7B-Instruct` NF4 specification (~3.80 GiB)."""
        return cls(model_name="Qwen2.5-Coder-7B-Instruct")

    @classmethod
    def deepseek_r1_distill_qwen_7b(cls) -> NF4QuantizationSpec:
        """Canonical `DeepSeek-R1-Distill-Qwen-7B` NF4 specification (~3.80 GiB)."""
        return cls(model_name="DeepSeek-R1-Distill-Qwen-7B")


class NF4QuantizedLinear(nn.Module):
    """Frozen 4-bit NormalFloat (NF4) packed linear layer with differentiable input flow.

    Stores quantized weights strictly as non-trainable packed ``uint8`` buffers
    (two 4-bit codebook indices per byte) plus per-block ``absmax`` scales.
    Dequantizes on-the-fly in ``forward`` so gradients propagate cleanly through
    the frozen layer to upstream trainable H-Net modules without allocating weight
    gradients or optimizer states.
    """

    packed_weight: Tensor
    absmax: Tensor
    codebook: Tensor
    bias_buf: Tensor | None

    def __init__(
        self,
        in_features: int,
        out_features: int,
        *,
        block_size: int = NF4_DEFAULT_BLOCK_SIZE,
        weight: Tensor | None = None,
        bias: Tensor | None = None,
        init_std: float = 0.02,
    ) -> None:
        super().__init__()
        if in_features <= 0 or out_features <= 0:
            raise ValueError(
                f"in_features and out_features must be positive, "
                f"got ({in_features}, {out_features})"
            )
        if block_size <= 0 or block_size % 2 != 0:
            raise ValueError(f"block_size must be a positive even integer, got {block_size}")

        self.in_features = in_features
        self.out_features = out_features
        self.block_size = block_size
        self.numel = in_features * out_features
        self.num_blocks = math.ceil(self.numel / block_size)
        self.padded_numel = self.num_blocks * block_size

        codebook = torch.tensor(NF4_QUANT_LEVELS, dtype=torch.float32)
        self.register_buffer("codebook", codebook)

        if weight is None:
            source_w = torch.empty((out_features, in_features), dtype=torch.float32)
            nn.init.normal_(source_w, mean=0.0, std=init_std)
        else:
            if tuple(weight.shape) != (out_features, in_features):
                raise ValueError(
                    f"Expected weight shape {(out_features, in_features)}, "
                    f"got {tuple(weight.shape)}"
                )
            source_w = weight.detach().to(dtype=torch.float32)

        packed, absmax = self._quantize_weight(source_w, codebook, block_size)
        self.register_buffer("packed_weight", packed)
        self.register_buffer("absmax", absmax)

        if bias is not None:
            if tuple(bias.shape) != (out_features,):
                raise ValueError(f"Expected bias shape {(out_features,)}, got {tuple(bias.shape)}")
            self.register_buffer("bias_buf", bias.detach().to(dtype=torch.float32))
        else:
            self.register_buffer("bias_buf", None)

    @staticmethod
    def _quantize_weight(
        weight: Tensor,
        codebook: Tensor,
        block_size: int,
    ) -> tuple[Tensor, Tensor]:
        flat = weight.reshape(-1)
        numel = flat.numel()
        num_blocks = math.ceil(numel / block_size)
        padded_numel = num_blocks * block_size
        if padded_numel > numel:
            flat = F.pad(flat, (0, padded_numel - numel))

        blocks = flat.view(num_blocks, block_size)
        absmax = blocks.abs().amax(dim=-1).clamp(min=1e-8)
        normalized = (blocks / absmax.unsqueeze(-1)).clamp(-1.0, 1.0)

        # Nearest NF4 codebook index in [0, 15].
        distances = (normalized.unsqueeze(-1) - codebook.view(1, 1, 16)).abs()
        indices = distances.argmin(dim=-1).to(dtype=torch.uint8)  # (num_blocks, block_size)

        even = indices[:, 0::2]
        odd = indices[:, 1::2]
        packed = (even << 4) | odd  # (num_blocks, block_size // 2) uint8
        return packed.contiguous(), absmax.to(dtype=torch.float16).contiguous()

    @classmethod
    def from_linear(
        cls,
        linear: nn.Linear,
        *,
        block_size: int = NF4_DEFAULT_BLOCK_SIZE,
    ) -> NF4QuantizedLinear:
        """Quantize an existing ``nn.Linear`` layer into a frozen NF4 module."""
        return cls(
            linear.in_features,
            linear.out_features,
            block_size=block_size,
            weight=linear.weight,
            bias=linear.bias,
        )

    def storage_bytes(self) -> int:
        """Exact buffer memory footprint (packed uint8 nibbles + block absmax scales)."""
        total = (
            self.packed_weight.numel() * self.packed_weight.element_size()
            + self.absmax.numel() * self.absmax.element_size()
        )
        if self.bias_buf is not None:
            total += self.bias_buf.numel() * self.bias_buf.element_size()
        return int(total)

    def dequantize(self, dtype: torch.dtype = torch.float32) -> Tensor:
        """Dequantize packed 4-bit nibbles back to a ``(out_features, in_features)`` matrix."""
        high = ((self.packed_weight >> 4) & 0x0F).to(dtype=torch.long)
        low = (self.packed_weight & 0x0F).to(dtype=torch.long)
        unpacked_idx = torch.stack([high, low], dim=-1).reshape(self.num_blocks, self.block_size)
        values = self.codebook[unpacked_idx] * self.absmax.float().unsqueeze(-1)
        flat = values.reshape(-1)[: self.numel]
        return flat.view(self.out_features, self.in_features).to(dtype=dtype)

    def forward(self, x: Tensor) -> Tensor:
        weight = self.dequantize(dtype=x.dtype)
        bias = None if self.bias_buf is None else self.bias_buf.to(dtype=x.dtype)
        return F.linear(x, weight, bias)


class _NF4CausalAttention(nn.Module):
    """Frozen NF4 causal multi-head self-attention with RoPE."""

    def __init__(
        self,
        d_model: int,
        num_heads: int,
        *,
        block_size: int = NF4_DEFAULT_BLOCK_SIZE,
        rope_base: float = 10000.0,
    ) -> None:
        super().__init__()
        if d_model <= 0 or num_heads <= 0 or d_model % num_heads != 0:
            raise ValueError(f"d_model ({d_model}) must be divisible by num_heads ({num_heads})")
        head_dim = d_model // num_heads
        if head_dim % 2 != 0:
            raise ValueError(f"head_dim ({head_dim}) must be even for RoPE")

        self.d_model = d_model
        self.num_heads = num_heads
        self.head_dim = head_dim
        self.scale = 1.0 / math.sqrt(head_dim)

        self.q_proj = NF4QuantizedLinear(d_model, d_model, block_size=block_size)
        self.k_proj = NF4QuantizedLinear(d_model, d_model, block_size=block_size)
        self.v_proj = NF4QuantizedLinear(d_model, d_model, block_size=block_size)
        self.o_proj = NF4QuantizedLinear(d_model, d_model, block_size=block_size)
        self.rope = RotaryEmbedding(head_dim, base=rope_base)

    def forward(self, x: Tensor) -> Tensor:
        batch, seq_len, _ = x.shape
        q = self.q_proj(x).view(batch, seq_len, self.num_heads, self.head_dim).transpose(1, 2)
        k = self.k_proj(x).view(batch, seq_len, self.num_heads, self.head_dim).transpose(1, 2)
        v = self.v_proj(x).view(batch, seq_len, self.num_heads, self.head_dim).transpose(1, 2)

        cos, sin = self.rope.get_cos_sin(seq_len, device=x.device)
        q = self.rope.apply_rotary(q, cos, sin).float()
        k = self.rope.apply_rotary(k, cos, sin).float()
        v_f32 = v.float()

        scores = torch.matmul(q, k.transpose(-2, -1)) * self.scale
        causal_mask = torch.tril(
            torch.ones((seq_len, seq_len), dtype=torch.bool, device=x.device)
        )
        scores = scores.masked_fill(~causal_mask.unsqueeze(0).unsqueeze(0), float("-inf"))
        weights = torch.softmax(scores, dim=-1)
        out = torch.matmul(weights, v_f32).to(dtype=x.dtype)
        out = out.transpose(1, 2).contiguous().view(batch, seq_len, self.d_model)
        return self.o_proj(out)


class _NF4SwiGLU(nn.Module):
    """Frozen NF4 SwiGLU feed-forward block."""

    def __init__(
        self,
        d_model: int,
        hidden_dim: int | None = None,
        *,
        block_size: int = NF4_DEFAULT_BLOCK_SIZE,
    ) -> None:
        super().__init__()
        if hidden_dim is None:
            raw = int(round(d_model * 8.0 / 3.0))
            hidden_dim = max(8, ((raw + 7) // 8) * 8)
        self.gate_proj = NF4QuantizedLinear(d_model, hidden_dim, block_size=block_size)
        self.up_proj = NF4QuantizedLinear(d_model, hidden_dim, block_size=block_size)
        self.down_proj = NF4QuantizedLinear(hidden_dim, d_model, block_size=block_size)

    def forward(self, x: Tensor) -> Tensor:
        return self.down_proj(F.silu(self.gate_proj(x)) * self.up_proj(x))


class NF4QuantizedTransformerBlock(nn.Module):
    """Single frozen NF4 Pre-RMSNorm causal Transformer layer."""

    def __init__(
        self,
        d_model: int,
        num_heads: int,
        *,
        ffn_hidden_dim: int | None = None,
        block_size: int = NF4_DEFAULT_BLOCK_SIZE,
        rope_base: float = 10000.0,
        norm_eps: float = 1e-6,
    ) -> None:
        super().__init__()
        self.attn_norm = RMSNorm(d_model, eps=norm_eps)
        self.attn = _NF4CausalAttention(
            d_model,
            num_heads,
            block_size=block_size,
            rope_base=rope_base,
        )
        self.ffn_norm = RMSNorm(d_model, eps=norm_eps)
        self.ffn = _NF4SwiGLU(d_model, hidden_dim=ffn_hidden_dim, block_size=block_size)
        for param in self.parameters():
            param.requires_grad_(False)

    def forward(self, x: Tensor) -> Tensor:
        x = x + self.attn(self.attn_norm(x))
        x = x + self.ffn(self.ffn_norm(x))
        return x


class _NF4BackboneCore(nn.Module):
    """Stack of frozen NF4 causal Transformer layers ending in frozen RMSNorm."""

    def __init__(
        self,
        d_model: int,
        num_layers: int,
        num_heads: int,
        *,
        block_size: int = NF4_DEFAULT_BLOCK_SIZE,
        rope_base: float = 10000.0,
        norm_eps: float = 1e-6,
    ) -> None:
        super().__init__()
        self.layers = nn.ModuleList(
            [
                NF4QuantizedTransformerBlock(
                    d_model,
                    num_heads,
                    block_size=block_size,
                    rope_base=rope_base,
                    norm_eps=norm_eps,
                )
                for _ in range(num_layers)
            ]
        )
        self.final_norm = RMSNorm(d_model, eps=norm_eps)
        for param in self.parameters():
            param.requires_grad_(False)

    def forward(self, x: Tensor) -> Tensor:
        h = x
        for layer in self.layers:
            h = layer(h)
        return self.final_norm(h)


class FrozenQuantizedBackboneAdapter(nn.Module):
    """Frozen NF4 backbone interface for H-Net Appendix F modular distillation.

    Guarantees:
    - All wrapped backbone weights and teacher token embedder buffers are strictly
      frozen (``requires_grad=False``) and locked in ``eval()`` mode even when the
      outer ``HNetTwoStageDC`` toggles ``.train()``.
    - Forward passes propagate gradients cleanly through inputs ``x2`` into H-Net's
      trainable local encoders, routers, and interface adapters.
    - Computes causally valid teacher hidden states over reference token spans for
      Stage 2A ``0.02 * L_MSE`` causally 1-step shifted hidden alignment.
    """

    teacher_byte_table: Tensor
    teacher_pos_weights: Tensor

    def __init__(
        self,
        backbone: nn.Module,
        d_model: int,
        *,
        spec: NF4QuantizationSpec | None = None,
        teacher_seed: int = 202607,
    ) -> None:
        super().__init__()
        if d_model <= 0:
            raise ValueError(f"d_model must be positive, got {d_model}")
        self.d_model = d_model
        self.spec = spec if spec is not None else NF4QuantizationSpec.qwen2_5_coder_7b()
        self.backbone = backbone

        # Freeze every parameter of the backbone unconditionally.
        for param in self.backbone.parameters():
            param.requires_grad_(False)
        self.backbone.eval()

        # Frozen deterministic byte-span embedding table for teacher hidden synthesis.
        gen = torch.Generator().manual_seed(teacher_seed)
        byte_table = torch.randn((BYTE_VOCAB_SIZE, d_model), generator=gen, dtype=torch.float32)
        byte_table = byte_table / math.sqrt(d_model)
        self.register_buffer("teacher_byte_table", byte_table)

        # Frozen decaying within-span positional weights (length up to 32 bytes/token).
        pos_w = torch.exp(-0.15 * torch.arange(32, dtype=torch.float32))
        self.register_buffer("teacher_pos_weights", pos_w)

        # Frozen output RMSNorm matching HNetTwoStageDC.main_out_norm scale.
        self.teacher_out_norm = RMSNorm(d_model)
        for param in self.teacher_out_norm.parameters():
            param.requires_grad_(False)
        super().train(False)

    @classmethod
    def build_nf4_transformer(
        cls,
        d_model: int,
        *,
        num_layers: int = 2,
        num_heads: int = 4,
        spec: NF4QuantizationSpec | None = None,
        block_size: int = NF4_DEFAULT_BLOCK_SIZE,
        seed: int = 2026,
    ) -> FrozenQuantizedBackboneAdapter:
        """Build a genuine packed-4-bit NF4 causal Transformer backbone adapter."""
        prev_state = torch.random.get_rng_state()
        torch.manual_seed(seed)
        try:
            core = _NF4BackboneCore(
                d_model=d_model,
                num_layers=num_layers,
                num_heads=num_heads,
                block_size=block_size,
            )
        finally:
            torch.random.set_rng_state(prev_state)
        return cls(core, d_model=d_model, spec=spec, teacher_seed=seed + 101)

    @classmethod
    def from_pretrained_module(
        cls,
        module: nn.Module,
        d_model: int,
        *,
        spec: NF4QuantizationSpec | None = None,
    ) -> FrozenQuantizedBackboneAdapter:
        """Wrap an externally loaded pretrained backbone and freeze all weights."""
        return cls(module, d_model=d_model, spec=spec)

    def train(self, mode: bool = True) -> FrozenQuantizedBackboneAdapter:
        """Lock the frozen backbone permanently in ``eval()`` mode."""
        _ = mode
        return super().train(False)

    @property
    def nf4_vram_budget_gib(self) -> float:
        """Declared 7B NF4 backbone VRAM budget in GiB (~3.80 GiB)."""
        return self.spec.estimated_vram_gib()

    def quantized_buffer_bytes(self) -> int:
        """Actual packed NF4 buffer bytes held by live ``NF4QuantizedLinear`` submodules."""
        return sum(
            mod.storage_bytes()
            for mod in self.backbone.modules()
            if isinstance(mod, NF4QuantizedLinear)
        )

    def assert_frozen(self) -> None:
        """Verify that zero parameters inside the backbone adapter require gradients."""
        trainable = [name for name, p in self.named_parameters() if p.requires_grad]
        if trainable:
            raise RuntimeError(
                f"FrozenQuantizedBackboneAdapter violation: trainable parameters found: {trainable}"
            )

    def snapshot_state_digest(self) -> str:
        """Compute a SHA-256 digest of every backbone parameter and buffer for freeze audits."""
        hasher = hashlib.sha256()
        for name, tensor in sorted(
            [*self.named_parameters(), *self.named_buffers()],
            key=lambda item: item[0],
        ):
            hasher.update(name.encode("utf-8"))
            hasher.update(tensor.detach().cpu().contiguous().numpy().tobytes())
        return hasher.hexdigest()

    def forward(self, x: Tensor) -> Tensor:
        """Run frozen backbone forward pass while preserving input autograd graph."""
        return self.backbone(x)

    @torch.no_grad()
    def compute_teacher_hidden_states(
        self,
        input_bytes: Tensor,
        token_spans: Sequence[Sequence[tuple[int, int]]],
    ) -> tuple[Tensor, Tensor]:
        """Compute frozen causal teacher hidden states for each tokenized byte sequence.

        Args:
            input_bytes: ``(B, L)`` UTF-8 byte indices in ``[0, 255]``.
            token_spans: Per-batch list of contiguous ``(start, end_exclusive)`` byte spans.

        Returns:
            Tuple ``(teacher_hidden, teacher_mask)`` where ``teacher_hidden`` has shape
            ``(B, K_max, D)`` and ``teacher_mask`` has shape ``(B, K_max)`` boolean.
            Because the backbone is strictly causal, ``teacher_hidden[b, k]`` depends
            exclusively on bytes in spans ``0..k`` (strictly ``< token_spans[b][k+1][0]``).
        """
        batch = input_bytes.shape[0]
        if len(token_spans) != batch:
            raise ValueError(
                f"token_spans batch size ({len(token_spans)}) != input_bytes batch ({batch})"
            )
        device = input_bytes.device
        max_k = max((len(spans) for spans in token_spans), default=1)
        table = self.teacher_byte_table.to(device=device)
        pos_w = self.teacher_pos_weights.to(device=device)

        teacher_embeds = torch.zeros((batch, max_k, self.d_model), dtype=table.dtype, device=device)
        teacher_mask = torch.zeros((batch, max_k), dtype=torch.bool, device=device)

        for b_idx, spans in enumerate(token_spans):
            seq_bytes = input_bytes[b_idx].to(dtype=torch.long)
            for k_idx, (start, end) in enumerate(spans):
                span_bytes = seq_bytes[start:end]
                span_len = span_bytes.shape[0]
                if span_len == 0:
                    continue
                embs = table[span_bytes]  # (span_len, D)
                if span_len <= pos_w.shape[0]:
                    w = pos_w[:span_len]
                else:
                    w = torch.exp(-0.15 * torch.arange(span_len, dtype=table.dtype, device=device))
                w_norm = w / w.sum().clamp(min=1e-8)
                teacher_embeds[b_idx, k_idx] = (embs * w_norm.unsqueeze(-1)).sum(dim=0)
                teacher_mask[b_idx, k_idx] = True

        # Pass teacher token embeddings through the exact same frozen causal backbone.
        raw_hidden = self.backbone(teacher_embeds)
        normed_hidden = self.teacher_out_norm(raw_hidden)
        normed_hidden = normed_hidden * teacher_mask.unsqueeze(-1).to(dtype=normed_hidden.dtype)
        return normed_hidden.detach(), teacher_mask


@dataclass(frozen=True)
class TokenizedByteBatch:
    """Strictly causal reference tokenization targets for Stage 2A warmup."""

    stage0_boundary_targets: Tensor  # (B, L0) float32 in {0.0, 1.0}
    macro_boundary_targets: Tensor  # (B, L0) float32 in {0.0, 1.0}
    macro_token_ids: Tensor  # (B, L0) long: index k of macro token covering byte t
    macro_spans: list[list[tuple[int, int]]]


def _classify_utf8_byte(b: int) -> int:
    """Classify a single UTF-8 byte causally without lookahead."""
    if b in (0x20, 0x09, 0x0D):  # space, tab, CR
        return 0
    if b == 0x0A:  # newline
        return 1
    if (0x41 <= b <= 0x5A) or (0x61 <= b <= 0x7A) or (0x30 <= b <= 0x39) or b in (0x5F, 0x27):
        return 2  # ASCII identifier/alphanumeric/underscore/prime
    if b < 0x80:
        return 3  # ASCII punctuation/operators (:=, ->, (, ), [, ], {, }, +, -, etc.)
    if (b & 0xC0) == 0x80:
        return 4  # UTF-8 continuation byte (never split mid-codepoint!)
    return 5  # UTF-8 multibyte lead byte (e.g. ∀, ∃, →, ≤, ≥, ⟨, ⟩)


class ReferenceLeanTokenizer:
    """Strictly causal offline Lean 4 / Rust / LaTeX byte-span tokenizer.

    Decides whether byte ``t`` opens a new sub-token (Stage 0, ``~3 bytes/chunk``)
    or macro-token (Stage 1, ``~6-8 bytes/chunk``) using ONLY bytes ``<= t`` so
    that every completed token ``k - 1`` before byte ``t`` has ZERO lookahead
    dependency on bytes ``> t``.
    """

    def __init__(
        self,
        *,
        max_micro_bytes: int = 3,
        max_macro_bytes: int = 8,
    ) -> None:
        if max_micro_bytes < 1 or max_macro_bytes < max_micro_bytes:
            raise ValueError(
                f"Expected 1 <= max_micro_bytes <= max_macro_bytes, "
                f"got ({max_micro_bytes}, {max_macro_bytes})"
            )
        self.max_micro_bytes = max_micro_bytes
        self.max_macro_bytes = max_macro_bytes

    def tokenize_sequence(
        self,
        raw_bytes: Sequence[int],
    ) -> tuple[list[float], list[float], list[int], list[tuple[int, int]]]:
        """Causally segment a single byte sequence into micro and macro token boundaries."""
        seq_len = len(raw_bytes)
        if seq_len == 0:
            raise ValueError("Cannot tokenize an empty byte sequence")

        micro_bounds = [0.0] * seq_len
        macro_bounds = [0.0] * seq_len
        macro_ids = [0] * seq_len
        macro_spans: list[tuple[int, int]] = []

        micro_bounds[0] = 1.0
        macro_bounds[0] = 1.0
        cur_macro_start = 0
        cur_macro_id = 0
        micro_len = 1
        macro_len = 1
        prev_cls = _classify_utf8_byte(int(raw_bytes[0]))

        for t in range(1, seq_len):
            b = int(raw_bytes[t])
            cls = _classify_utf8_byte(b)

            # Never split inside a multibyte UTF-8 codepoint (continuation bytes 0x80..0xBF).
            if cls == 4:
                macro_ids[t] = cur_macro_id
                micro_len += 1
                macro_len += 1
                continue

            # Macro-token boundary: newline, UTF-8 math symbol start, whitespace->code transition,
            # code/punctuation class switch (when span >= 2), or max_macro_bytes cap.
            start_macro = (
                cls == 1
                or prev_cls == 1
                or cls == 5
                or (prev_cls == 5 and cls != 4)
                or (prev_cls == 0 and cls != 0)
                or (cls != prev_cls and cls != 0 and macro_len >= 2)
                or macro_len >= self.max_macro_bytes
            )

            # Micro-token boundary is a causal refinement of macro boundaries (~3 bytes).
            start_micro = start_macro or (cls != prev_cls) or (micro_len >= self.max_micro_bytes)

            if start_macro:
                macro_spans.append((cur_macro_start, t))
                cur_macro_start = t
                cur_macro_id += 1
                macro_bounds[t] = 1.0
                macro_len = 1
            else:
                macro_len += 1

            if start_micro:
                micro_bounds[t] = 1.0
                micro_len = 1
            else:
                micro_len += 1

            macro_ids[t] = cur_macro_id
            prev_cls = cls

        macro_spans.append((cur_macro_start, seq_len))
        return micro_bounds, macro_bounds, macro_ids, macro_spans

    def tokenize_batch(self, input_bytes: Tensor) -> TokenizedByteBatch:
        """Tokenize a ``(B, L)`` byte tensor into strictly causal Stage 2A alignment targets."""
        if input_bytes.ndim != 2:
            raise ValueError(f"Expected 2D input_bytes (B, L), got {tuple(input_bytes.shape)}")
        batch, seq_len = input_bytes.shape
        device = input_bytes.device
        cpu_rows = input_bytes.detach().cpu().tolist()

        stage0_rows: list[list[float]] = []
        macro_rows: list[list[float]] = []
        id_rows: list[list[int]] = []
        all_spans: list[list[tuple[int, int]]] = []

        for row in cpu_rows:
            micro_b, macro_b, m_ids, spans = self.tokenize_sequence(row)
            stage0_rows.append(micro_b)
            macro_rows.append(macro_b)
            id_rows.append(m_ids)
            all_spans.append(spans)

        return TokenizedByteBatch(
            stage0_boundary_targets=torch.tensor(stage0_rows, dtype=torch.float32, device=device),
            macro_boundary_targets=torch.tensor(macro_rows, dtype=torch.float32, device=device),
            macro_token_ids=torch.tensor(id_rows, dtype=torch.long, device=device),
            macro_spans=all_spans,
        )


def extract_selected_byte_indices(
    boundaries: Tensor,
    max_chunks: int,
    valid_mask: Tensor | None = None,
) -> Tensor:
    """Recover exact selected positions matching ``DirectDownsampler`` stable argsort."""
    b_int = boundaries.to(dtype=torch.int8)
    sorted_indices = torch.argsort(b_int, dim=1, descending=True, stable=True)[:, :max_chunks]
    if valid_mask is not None:
        sorted_indices = torch.where(valid_mask, sorted_indices, torch.zeros_like(sorted_indices))
    return sorted_indices


def project_macro_targets_to_stage1(
    macro_boundary_targets: Tensor,
    stage0_boundaries: Tensor,
    stage1_mask: Tensor,
) -> tuple[Tensor, Tensor]:
    """Causally project byte-level macro-token starts onto Stage-1 selected positions.

    For Stage-1 chunk ``m`` located at byte index ``t_m`` (with predecessor at ``t_{m-1}``),
    assigns target ``1.0`` iff at least one macro-token boundary fell in ``(t_{m-1}, t_m]``.
    Depends strictly on bytes ``<= t_m`` (zero future leakage).
    """
    l1 = stage1_mask.shape[1]
    stage0_indices = extract_selected_byte_indices(
        stage0_boundaries,
        max_chunks=l1,
        valid_mask=stage1_mask,
    )
    macro_cum = macro_boundary_targets.to(dtype=torch.long).cumsum(dim=1)
    gathered_cum = torch.gather(macro_cum, dim=1, index=stage0_indices)

    stage1_targets = torch.zeros_like(stage1_mask, dtype=torch.float32)
    stage1_targets[:, 0] = 1.0
    if l1 > 1:
        crossed = (gathered_cum[:, 1:] > gathered_cum[:, :-1]) & stage1_mask[:, 1:]
        stage1_targets[:, 1:] = crossed.to(dtype=torch.float32)
    return stage1_targets, stage0_indices


def compute_boundary_bce_loss(
    stage0_probs: Tensor,
    stage0_targets: Tensor,
    *,
    stage1_probs: Tensor | None = None,
    stage1_targets: Tensor | None = None,
    stage1_mask: Tensor | None = None,
    eps: float = 1e-5,
) -> Tensor:
    """Compute Stage 2A auxiliary binary cross-entropy loss ``L_BCE`` on token starts.

    Excludes position ``0`` (where ``p_1 = 1.0`` is structurally fixed per Spec 3.2 Eq. 1)
    and computes in ``float32`` with safe probability clamping to prevent ``log(0)``.
    """
    if stage0_probs.shape != stage0_targets.shape:
        raise ValueError(
            f"Stage 0 shape mismatch: probs={tuple(stage0_probs.shape)}, "
            f"targets={tuple(stage0_targets.shape)}"
        )
    if stage0_probs.shape[1] <= 1:
        bce_0 = stage0_probs.float().sum() * 0.0
    else:
        p0 = stage0_probs[:, 1:].float().clamp(min=eps, max=1.0 - eps)
        t0 = stage0_targets[:, 1:].float()
        bce_0 = F.binary_cross_entropy(p0, t0)

    if stage1_probs is None or stage1_targets is None:
        return bce_0

    if stage1_probs.shape[1] <= 1:
        return bce_0

    p1 = stage1_probs[:, 1:].float().clamp(min=eps, max=1.0 - eps)
    t1 = stage1_targets[:, 1:].float()
    if stage1_mask is not None:
        mask = stage1_mask[:, 1:].to(dtype=torch.float32)
        denom = mask.sum()
        if float(denom.item()) == 0.0:
            return bce_0
        raw_bce_1 = F.binary_cross_entropy(p1, t1, reduction="none")
        bce_1 = (raw_bce_1 * mask).sum() / denom
    else:
        bce_1 = F.binary_cross_entropy(p1, t1)

    return 0.5 * (bce_0 + bce_1)


def compute_causally_shifted_mse_loss(
    student_states: Tensor,
    teacher_states: Tensor,
    *,
    student_byte_indices: Tensor | None = None,
    teacher_token_ids: Tensor | None = None,
    student_mask: Tensor | None = None,
    teacher_mask: Tensor | None = None,
) -> tuple[Tensor, int]:
    """Compute Stage 2A causally 1-step shifted hidden alignment loss ``L_MSE``.

    Eliminates BPE tokenization bias by aligning each student macro-chunk against
    the *previous* completed teacher token hidden state (1-step causal shift):
    - **Direct sequence mode** (``student_byte_indices is None``): aligns
      ``student_states[:, 1:K_c]`` with ``teacher_states[:, :K_c - 1].detach()``.
    - **Dynamic byte-indexed mode** (``student_byte_indices`` & ``teacher_token_ids``):
      for each valid student macro-chunk ``j`` at byte ``t = student_byte_indices[b, j]``,
      aligns ``student_states[b, j]`` with ``teacher_states[b, teacher_token_ids[b, t] - 1]``
      whenever ``teacher_token_ids[b, t] >= 1``. When student chunks fall on exact teacher
      token starts, this reduces identically to ``MSE(student[:, 1:], teacher[:, :-1])``
      while remaining 100% causal across dynamic chunk counts!

    Returns:
        Tuple ``(mse_loss, aligned_positions_count)``.
    """
    if student_states.ndim != 3 or teacher_states.ndim != 3:
        raise ValueError(
            f"Expected 3D tensors (B, K, D), got student={tuple(student_states.shape)}, "
            f"teacher={tuple(teacher_states.shape)}"
        )
    if (
        student_states.shape[0] != teacher_states.shape[0]
        or student_states.shape[2] != teacher_states.shape[2]
    ):
        raise ValueError(
            f"Batch or hidden dimension mismatch: student={tuple(student_states.shape)}, "
            f"teacher={tuple(teacher_states.shape)}"
        )

    s_f32 = student_states.float()
    t_f32 = teacher_states.detach().float()

    if student_byte_indices is None or teacher_token_ids is None:
        k_common = min(s_f32.shape[1], t_f32.shape[1])
        if k_common <= 1:
            return s_f32.sum() * 0.0, 0
        s_shifted = s_f32[:, 1:k_common, :]
        t_shifted = t_f32[:, : k_common - 1, :]
        valid = torch.ones((s_f32.shape[0], k_common - 1), dtype=torch.bool, device=s_f32.device)
        if student_mask is not None:
            valid = valid & student_mask[:, 1:k_common]
        if teacher_mask is not None:
            valid = valid & teacher_mask[:, : k_common - 1]
        count = int(valid.sum().item())
        if count == 0:
            return s_f32.sum() * 0.0, 0
        sq_err = (s_shifted - t_shifted).pow(2).mean(dim=-1)
        mse = (sq_err * valid.to(dtype=torch.float32)).sum() / float(count)
        return mse, count

    # Dynamic byte-indexed strictly causal 1-step shift.
    token_id_at_chunk = torch.gather(teacher_token_ids, dim=1, index=student_byte_indices)
    shifted_teacher_idx = token_id_at_chunk - 1  # Strictly previous completed token!
    valid = shifted_teacher_idx >= 0
    if student_mask is not None:
        valid = valid & student_mask

    safe_teacher_idx = shifted_teacher_idx.clamp(min=0, max=t_f32.shape[1] - 1)
    if teacher_mask is not None:
        valid = valid & torch.gather(teacher_mask, dim=1, index=safe_teacher_idx)

    count = int(valid.sum().item())
    if count == 0:
        return s_f32.sum() * 0.0, 0

    gather_idx = safe_teacher_idx.unsqueeze(-1).expand(-1, -1, t_f32.shape[-1])
    target_h = torch.gather(t_f32, dim=1, index=gather_idx)
    sq_err = (s_f32 - target_h).pow(2).mean(dim=-1)
    mse = (sq_err * valid.to(dtype=torch.float32)).sum() / float(count)
    return mse, count


@dataclass(frozen=True)
class LossWeights:
    """Active objective weights at a specific Appendix F training step."""

    phase: DistillationPhase
    step: int
    ar_weight: float
    bce_weight: float
    mse_weight: float
    ratio_alpha: float


@dataclass(frozen=True)
class AppendixFDistillationConfig:
    """Configuration for the two-phase Appendix F modular distillation pipeline."""

    lr_base: float = 3e-3
    weight_decay: float = 0.01
    grad_clip_norm: float = 1.0

    stage_2a_steps: int = 25
    stage_2b_steps: int = 25
    stage_2a_ar_weight: float = STAGE_2A_DEFAULT_AR_WEIGHT
    stage_2a_bce_weight: float = STAGE_2A_DEFAULT_BCE_WEIGHT
    stage_2a_mse_weight: float = STAGE_2A_MSE_WEIGHT  # 0.02
    stage_2b_ratio_alpha: float = STAGE_2B_RATIO_ALPHA  # 0.03
    stage_2b_decay_fraction: float = 0.5

    # Reference corpus budgets from Spec Section 3.3.
    spec_stage_2a_bytes: int = SPEC_STAGE_2A_BUDGET_BYTES
    spec_stage_2b_bytes: int = SPEC_STAGE_2B_BUDGET_BYTES

    # 16 GB GPU VRAM modeling & enforcement settings.
    spec_seq_len: int = SPEC_MAX_SEQ_LEN
    spec_micro_batch_size: int = 1
    gradient_checkpointing: bool = True
    optimizer_bytes_per_param: int = 12
    vram_ceiling_gib: float = DISTILL_16GB_HARD_CEILING_GIB
    telemetry_ledger_path: Path | None = None

    def __post_init__(self) -> None:
        if self.lr_base <= 0.0:
            raise ValueError(f"lr_base must be positive, got {self.lr_base}")
        if self.stage_2a_steps < 1 or self.stage_2b_steps < 1:
            raise ValueError("stage_2a_steps and stage_2b_steps must each be >= 1")
        if self.stage_2a_mse_weight < 0.0 or self.stage_2a_bce_weight < 0.0:
            raise ValueError("Stage 2A auxiliary weights must be non-negative")
        if self.stage_2b_ratio_alpha < 0.0:
            raise ValueError("stage_2b_ratio_alpha must be non-negative")
        if not (0.0 < self.stage_2b_decay_fraction <= 1.0):
            raise ValueError(
                f"stage_2b_decay_fraction must be in (0, 1], got {self.stage_2b_decay_fraction}"
            )

    @property
    def total_steps(self) -> int:
        return self.stage_2a_steps + self.stage_2b_steps

    def weights_for_step(self, global_step: int) -> LossWeights:
        """Compute exact loss weights for Stage 2A warmup or Stage 2B release."""
        if global_step < 0:
            raise ValueError(f"global_step must be >= 0, got {global_step}")

        if global_step < self.stage_2a_steps:
            return LossWeights(
                phase=DistillationPhase.STAGE_2A_WARMUP,
                step=global_step,
                ar_weight=self.stage_2a_ar_weight,
                bce_weight=self.stage_2a_bce_weight,
                mse_weight=self.stage_2a_mse_weight,
                ratio_alpha=0.0,
            )

        s2b_step = global_step - self.stage_2a_steps
        decay_steps = max(1, int(round(self.stage_2b_steps * self.stage_2b_decay_fraction)))
        if s2b_step >= decay_steps:
            decay = 0.0
        else:
            progress = float(s2b_step) / float(decay_steps)
            decay = 0.5 * (1.0 + math.cos(math.pi * progress))

        return LossWeights(
            phase=DistillationPhase.STAGE_2B_RELEASE,
            step=global_step,
            ar_weight=1.0,
            bce_weight=self.stage_2a_bce_weight * decay,
            mse_weight=self.stage_2a_mse_weight * decay,
            ratio_alpha=self.stage_2b_ratio_alpha,
        )


@dataclass(frozen=True)
class DistillationStepMetrics:
    """Per-step optimization telemetry for Stage 2A and Stage 2B."""

    global_step: int
    phase: DistillationPhase
    total_loss: float
    ar_loss: float
    bce_loss: float
    mse_loss: float
    ratio_loss_0: float
    ratio_loss_1: float
    weighted_ratio_loss: float
    aux_alignment_loss: float
    bce_weight: float
    mse_weight: float
    ratio_alpha: float
    aligned_chunk_positions: int
    effective_compression_ratio: float
    stage0_compression_ratio: float
    stage1_compression_ratio: float


@dataclass(frozen=True)
class DistillationRunResult:
    """Complete verified outcome of an Appendix F Stage 2A -> Stage 2B run."""

    stage_2a_history: list[DistillationStepMetrics]
    stage_2b_history: list[DistillationStepMetrics]
    vram_budget: VramBudgetBreakdown
    receipts: list[TelemetryReceipt]
    backbone_digest_before: str
    backbone_digest_after: str
    backbone_remains_frozen: bool
    trainable_param_count: int
    frozen_backbone_spec: NF4QuantizationSpec
    dataset_metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def stage_2a_initial_loss(self) -> float:
        return self.stage_2a_history[0].total_loss

    @property
    def stage_2a_final_loss(self) -> float:
        return self.stage_2a_history[-1].total_loss

    @property
    def stage_2b_initial_ar_loss(self) -> float:
        return self.stage_2b_history[0].ar_loss

    @property
    def stage_2b_final_ar_loss(self) -> float:
        return self.stage_2b_history[-1].ar_loss

    @property
    def stage_2b_final_total_loss(self) -> float:
        return self.stage_2b_history[-1].total_loss


class LeanByteBatchLoader:
    """Offline Lean 4 byte-stream batch loader with HiveLean-2026 trap isolation.

    Supports both:
    - Streamed zero-bloat reading of ``hivelean_2026_v1.parquet`` (verifying
      ``parquet_sha256`` against its companion manifest JSON and strictly filtering
      out ``NS_OPENAI_TRAP`` epistemic traps per Carbon Sprint 1 audit guidance).
    - Direct loading of local Lean 4 ``.lean`` source files.
    """

    def __init__(
        self,
        sequences: list[list[int]],
        *,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        if not sequences:
            raise ValueError("LeanByteBatchLoader requires at least one byte window")
        seq_len = len(sequences[0])
        if seq_len < 4 or any(len(s) != seq_len for s in sequences):
            raise ValueError("All byte windows must share uniform length >= 4")
        self.dataset = torch.tensor(sequences, dtype=torch.long)
        self.seq_len = seq_len
        self.metadata: dict[str, Any] = dict(metadata) if metadata is not None else {}

    def __len__(self) -> int:
        return int(self.dataset.shape[0])

    def sample_batch(
        self,
        batch_size: int,
        *,
        generator: torch.Generator | None = None,
        device: torch.device | str | None = None,
    ) -> Tensor:
        """Draw a ``(batch_size, seq_len)`` batch of Lean 4 UTF-8 byte windows."""
        if batch_size <= 0:
            raise ValueError(f"batch_size must be positive, got {batch_size}")
        indices = torch.randint(0, len(self), (batch_size,), generator=generator)
        batch = self.dataset[indices]
        return batch.to(device=device) if device is not None else batch

    def iter_batches(
        self,
        num_steps: int,
        batch_size: int,
        *,
        seed: int = 42,
        device: torch.device | str | None = None,
    ) -> list[Tensor]:
        """Materialize a deterministic list of ``num_steps`` Lean 4 byte batches."""
        gen = torch.Generator().manual_seed(seed)
        return [
            self.sample_batch(batch_size, generator=gen, device=device)
            for _ in range(num_steps)
        ]

    @classmethod
    def from_lean_files(
        cls,
        paths: Sequence[Path],
        *,
        seq_len: int = 128,
        stride: int = 32,
    ) -> LeanByteBatchLoader:
        """Build sliding UTF-8 byte windows from one or more local Lean 4 files."""
        texts = [Path(p).read_text(encoding="utf-8") for p in paths]
        corpus = "\n\n".join(texts).encode("utf-8")
        if len(corpus) < seq_len:
            raise ValueError(
                f"Lean corpus ({len(corpus)} bytes) is shorter than seq_len={seq_len}"
            )
        windows = [
            list(corpus[start : start + seq_len])
            for start in range(0, len(corpus) - seq_len + 1, stride)
        ]
        return cls(
            windows,
            metadata={
                "source": "lean_files",
                "paths": [str(p) for p in paths],
                "corpus_bytes": len(corpus),
                "num_windows": len(windows),
            },
        )

    @classmethod
    def from_hivelean_parquet(
        cls,
        parquet_path: Path,
        *,
        manifest_path: Path | None = None,
        seq_len: int = 128,
        max_positive_records: int = 512,
        exclude_traps: bool = True,
    ) -> LeanByteBatchLoader:
        """Stream positive Lean 4 records from ``hivelean_2026_v1.parquet``.

        Verifies ``parquet_sha256`` against ``manifest_path`` when supplied and
        explicitly separates out ``NS_OPENAI_TRAP`` negative records so epistemic
        traps are never mixed into positive H-Net byte distillation.
        """
        parquet_path = Path(parquet_path)
        if not parquet_path.is_file():
            raise FileNotFoundError(f"HiveLean Parquet dataset not found: {parquet_path}")

        verified_sha256: str | None = None
        if manifest_path is not None:
            manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
            expected_sha = str(manifest["parquet_sha256"])
            hasher = hashlib.sha256()
            with parquet_path.open("rb") as handle:
                while chunk := handle.read(1 << 20):
                    hasher.update(chunk)
            actual_sha = hasher.hexdigest()
            if actual_sha != expected_sha:
                raise ValueError(
                    f"HiveLean Parquet SHA-256 mismatch: expected {expected_sha}, got {actual_sha}"
                )
            verified_sha256 = actual_sha

        pf = pq.ParquetFile(parquet_path)
        windows: list[list[int]] = []
        positive_loaded = 0
        traps_excluded = 0

        for rb in pf.iter_batches(
            batch_size=256,
            columns=["source_corpus", "raw_utf8_bytes"],
        ):
            corpora = rb.column("source_corpus").to_pylist()
            payloads = rb.column("raw_utf8_bytes").to_pylist()
            for corpus_label, raw in zip(corpora, payloads, strict=True):
                if exclude_traps and corpus_label == _TRAP_CORPUS_NAME:
                    traps_excluded += 1
                    continue
                if positive_loaded >= max_positive_records:
                    continue
                if isinstance(raw, (bytes, bytearray)) and len(raw) >= seq_len:
                    windows.append(list(raw[:seq_len]))
                    positive_loaded += 1

        if not windows:
            raise ValueError(
                f"No positive Lean 4 records of length >= {seq_len} found in {parquet_path}"
            )

        return cls(
            windows,
            metadata={
                "source": "hivelean_2026_parquet",
                "parquet_path": str(parquet_path),
                "parquet_sha256": verified_sha256,
                "positive_records_loaded": positive_loaded,
                "trap_records_excluded": traps_excluded,
                "num_windows": len(windows),
            },
        )


class AppendixFDistiller:
    """Two-phase Appendix F modular distiller for H-Net ``(3,3)-DC`` + frozen NF4 7B backbone."""

    def __init__(
        self,
        model: HNetTwoStageDC,
        frozen_backbone: FrozenQuantizedBackboneAdapter,
        config: AppendixFDistillationConfig | None = None,
        *,
        tokenizer: ReferenceLeanTokenizer | None = None,
    ) -> None:
        if model.main_backbone is not frozen_backbone:
            raise ValueError(
                "HNetTwoStageDC must be constructed with `external_backbone=frozen_backbone`"
            )
        frozen_backbone.assert_frozen()
        if model.config.d2 != frozen_backbone.d_model:
            raise ValueError(
                f"HNet d2 ({model.config.d2}) must match backbone d_model "
                f"({frozen_backbone.d_model})"
            )

        self.model = model
        self.frozen_backbone = frozen_backbone
        self.config = config if config is not None else AppendixFDistillationConfig()
        self.tokenizer = tokenizer if tokenizer is not None else ReferenceLeanTokenizer()

        # muP optimizer groups exclude frozen backbone weights automatically (requires_grad=False).
        self.param_groups = self.model.mup_param_groups(
            lr_base=self.config.lr_base,
            weight_decay=self.config.weight_decay,
        )
        frozen_ids = {id(p) for p in self.frozen_backbone.parameters()}
        for group in self.param_groups:
            overlap = [id(p) for p in group["params"] if id(p) in frozen_ids]
            if overlap:
                raise RuntimeError("Frozen backbone parameter leaked into trainable optimizer")

        self.optimizer = torch.optim.AdamW(self.param_groups)
        self.profiler = VramTelemetryProfiler(
            TelemetryProfile.DISTILL_16GB,
            ledger_path=self.config.telemetry_ledger_path,
            enforce=True,
        )

    @classmethod
    def build(
        cls,
        hnet_config: HNetConfig,
        *,
        backbone_spec: NF4QuantizationSpec | None = None,
        backbone_layers: int = 2,
        backbone_heads: int | None = None,
        distill_config: AppendixFDistillationConfig | None = None,
        block_size: int = NF4_DEFAULT_BLOCK_SIZE,
        seed: int = 2026,
    ) -> AppendixFDistiller:
        """Construct a ready-to-train ``HNetTwoStageDC`` grafted onto a frozen NF4 backbone."""
        spec = (
            backbone_spec
            if backbone_spec is not None
            else NF4QuantizationSpec.qwen2_5_coder_7b()
        )
        heads = backbone_heads if backbone_heads is not None else hnet_config.stage2_num_heads
        # Ensure distillation interface adapters are enabled around the frozen backbone.
        adapted_cfg = HNetConfig(
            vocab_size=hnet_config.vocab_size,
            d0=hnet_config.d0,
            d1=hnet_config.d1,
            d2=hnet_config.d2,
            max_seq_len=hnet_config.max_seq_len,
            stage0_pattern=hnet_config.stage0_pattern,
            stage1_encoder_pattern=hnet_config.stage1_encoder_pattern,
            stage1_decoder_pattern=hnet_config.stage1_decoder_pattern,
            stage2_layers=0,
            swa_window_size=hnet_config.swa_window_size,
            stage1_num_heads=hnet_config.stage1_num_heads,
            stage2_num_heads=hnet_config.stage2_num_heads,
            mamba_expand=hnet_config.mamba_expand,
            mamba_d_state=hnet_config.mamba_d_state,
            mamba_headdim=hnet_config.mamba_headdim,
            mamba_d_conv=hnet_config.mamba_d_conv,
            mamba_chunk_size=hnet_config.mamba_chunk_size,
            target_ratio_0=hnet_config.target_ratio_0,
            target_ratio_1=hnet_config.target_ratio_1,
            ratio_loss_alpha=hnet_config.ratio_loss_alpha,
            w_res_init_std=hnet_config.w_res_init_std,
            use_distill_adapter=True,
            rope_base=hnet_config.rope_base,
            norm_eps=hnet_config.norm_eps,
        )
        frozen_backbone = FrozenQuantizedBackboneAdapter.build_nf4_transformer(
            d_model=adapted_cfg.d2,
            num_layers=backbone_layers,
            num_heads=heads,
            spec=spec,
            block_size=block_size,
            seed=seed,
        )
        model = HNetTwoStageDC(adapted_cfg, external_backbone=frozen_backbone)
        return cls(model, frozen_backbone, config=distill_config)

    def estimate_spec_vram_budget(
        self,
        *,
        stage_2a_aux_enabled: bool = True,
    ) -> VramBudgetBreakdown:
        """Compute canonical full-spec 16 GB GPU VRAM budget for this distillation setup."""
        spec = self.frozen_backbone.spec
        full_cfg = HNetConfig.full_spec(stage2_layers=0)
        return estimate_distill_vram_budget(
            seq_len=self.config.spec_seq_len,
            batch_size=self.config.spec_micro_batch_size,
            hnet_config=full_cfg,
            backbone_params=spec.total_params,
            backbone_layers=spec.num_layers,
            backbone_heads=spec.num_heads,
            gradient_checkpointing=self.config.gradient_checkpointing,
            optimizer_bytes_per_param=self.config.optimizer_bytes_per_param,
            stage_2a_aux_enabled=stage_2a_aux_enabled,
            include_distill_adapters=True,
        )

    def compute_step_objectives(
        self,
        input_bytes: Tensor,
        weights: LossWeights,
    ) -> tuple[Tensor, HNetForwardOutput, dict[str, float | int]]:
        """Run one causal forward pass and evaluate Stage 2A or Stage 2B Appendix F losses."""
        out = self.model(input_bytes, compute_loss=True)
        assert out.ar_loss is not None

        need_aux = weights.bce_weight > 0.0 or weights.mse_weight > 0.0
        if need_aux:
            tok = self.tokenizer.tokenize_batch(input_bytes)
            stage1_targets, stage0_byte_indices = project_macro_targets_to_stage1(
                tok.macro_boundary_targets,
                out.stage0_boundaries,
                out.stage1_mask,
            )
            bce_loss = compute_boundary_bce_loss(
                out.stage0_probs,
                tok.stage0_boundary_targets,
                stage1_probs=out.stage1_probs,
                stage1_targets=stage1_targets,
                stage1_mask=out.stage1_mask,
            )

            # Recover exact byte index of every Stage-2 macro-chunk for causal 1-step MSE.
            l2 = out.stage2_mask.shape[1]
            stage1_chunk_indices = extract_selected_byte_indices(
                out.stage1_boundaries,
                max_chunks=l2,
                valid_mask=out.stage2_mask,
            )
            stage2_byte_indices = torch.gather(
                stage0_byte_indices,
                dim=1,
                index=stage1_chunk_indices,
            )
            teacher_hidden, teacher_mask = self.frozen_backbone.compute_teacher_hidden_states(
                input_bytes,
                tok.macro_spans,
            )
            mse_loss, aligned_count = compute_causally_shifted_mse_loss(
                out.stage2_macro_chunks,
                teacher_hidden,
                student_byte_indices=stage2_byte_indices,
                teacher_token_ids=tok.macro_token_ids,
                student_mask=out.stage2_mask,
                teacher_mask=teacher_mask,
            )
        else:
            bce_loss = out.ar_loss.new_zeros(())
            mse_loss = out.ar_loss.new_zeros(())
            aligned_count = 0

        weighted_ratio_loss = weights.ratio_alpha * (out.ratio_loss_0 + out.ratio_loss_1)
        aux_alignment_loss = weights.bce_weight * bce_loss + weights.mse_weight * mse_loss
        total_loss = weights.ar_weight * out.ar_loss + aux_alignment_loss + weighted_ratio_loss

        scalars: dict[str, float | int] = {
            "total_loss": float(total_loss.detach().item()),
            "ar_loss": float(out.ar_loss.detach().item()),
            "bce_loss": float(bce_loss.detach().item()),
            "mse_loss": float(mse_loss.detach().item()),
            "ratio_loss_0": float(out.ratio_loss_0.detach().item()),
            "ratio_loss_1": float(out.ratio_loss_1.detach().item()),
            "weighted_ratio_loss": float(weighted_ratio_loss.detach().item()),
            "aux_alignment_loss": float(aux_alignment_loss.detach().item()),
            "aligned_chunk_positions": aligned_count,
        }
        return total_loss, out, scalars

    def train_step(self, input_bytes: Tensor, *, global_step: int) -> DistillationStepMetrics:
        """Execute one Appendix F optimization step while keeping the NF4 backbone frozen."""
        self.model.train()
        # FrozenQuantizedBackboneAdapter.train() guarantees eval() invariance.
        weights = self.config.weights_for_step(global_step)

        self.optimizer.zero_grad(set_to_none=True)
        total_loss, out, scalars = self.compute_step_objectives(input_bytes, weights)
        total_loss.backward()

        trainable_params = [p for p in self.model.parameters() if p.requires_grad]
        torch.nn.utils.clip_grad_norm_(trainable_params, self.config.grad_clip_norm)
        self.optimizer.step()

        return DistillationStepMetrics(
            global_step=global_step,
            phase=weights.phase,
            total_loss=float(scalars["total_loss"]),
            ar_loss=float(scalars["ar_loss"]),
            bce_loss=float(scalars["bce_loss"]),
            mse_loss=float(scalars["mse_loss"]),
            ratio_loss_0=float(scalars["ratio_loss_0"]),
            ratio_loss_1=float(scalars["ratio_loss_1"]),
            weighted_ratio_loss=float(scalars["weighted_ratio_loss"]),
            aux_alignment_loss=float(scalars["aux_alignment_loss"]),
            bce_weight=weights.bce_weight,
            mse_weight=weights.mse_weight,
            ratio_alpha=weights.ratio_alpha,
            aligned_chunk_positions=int(scalars["aligned_chunk_positions"]),
            effective_compression_ratio=out.effective_compression_ratio,
            stage0_compression_ratio=out.stage0_compression_ratio,
            stage1_compression_ratio=out.stage1_compression_ratio,
        )

    def run_distillation(
        self,
        stage_2a_batches: Sequence[Tensor],
        stage_2b_batches: Sequence[Tensor],
        *,
        dataset_metadata: dict[str, Any] | None = None,
    ) -> DistillationRunResult:
        """Execute full Stage 2A -> Stage 2B Appendix F distillation with VRAM telemetry."""
        if len(stage_2a_batches) < self.config.stage_2a_steps:
            raise ValueError(
                f"Need >= {self.config.stage_2a_steps} Stage 2A batches, "
                f"got {len(stage_2a_batches)}"
            )
        if len(stage_2b_batches) < self.config.stage_2b_steps:
            raise ValueError(
                f"Need >= {self.config.stage_2b_steps} Stage 2B batches, "
                f"got {len(stage_2b_batches)}"
            )

        digest_before = self.frozen_backbone.snapshot_state_digest()
        budget_2a = self.estimate_spec_vram_budget(stage_2a_aux_enabled=True)
        budget_2b = self.estimate_spec_vram_budget(stage_2a_aux_enabled=False)

        stage_2a_history: list[DistillationStepMetrics] = []
        stage_2b_history: list[DistillationStepMetrics] = []

        # Stage 2A Warmup (L_BCE + 0.02 * L_MSE causally 1-step shifted + L_AR).
        with self.profiler.track(
            "appendix_f_stage_2a_warmup",
            budget=budget_2a,
            metadata={
                "phase": DistillationPhase.STAGE_2A_WARMUP.value,
                "steps": self.config.stage_2a_steps,
                "mse_weight": self.config.stage_2a_mse_weight,
                "bce_weight": self.config.stage_2a_bce_weight,
                "backbone": self.frozen_backbone.spec.model_name,
            },
        ) as meta_2a:
            for step in range(self.config.stage_2a_steps):
                metrics = self.train_step(stage_2a_batches[step], global_step=step)
                stage_2a_history.append(metrics)
            meta_2a["initial_loss"] = round(stage_2a_history[0].total_loss, 6)
            meta_2a["final_loss"] = round(stage_2a_history[-1].total_loss, 6)
            meta_2a["final_bce_loss"] = round(stage_2a_history[-1].bce_loss, 6)
            meta_2a["final_mse_loss"] = round(stage_2a_history[-1].mse_loss, 6)

        # Stage 2B End-to-End Release (decay L_BCE/L_MSE -> L_AR + 0.03 * (L_ratio^0 + L_ratio^1)).
        with self.profiler.track(
            "appendix_f_stage_2b_release",
            budget=budget_2b,
            metadata={
                "phase": DistillationPhase.STAGE_2B_RELEASE.value,
                "steps": self.config.stage_2b_steps,
                "ratio_alpha": self.config.stage_2b_ratio_alpha,
                "backbone": self.frozen_backbone.spec.model_name,
            },
        ) as meta_2b:
            for offset in range(self.config.stage_2b_steps):
                g_step = self.config.stage_2a_steps + offset
                metrics = self.train_step(stage_2b_batches[offset], global_step=g_step)
                stage_2b_history.append(metrics)
            meta_2b["initial_ar_loss"] = round(stage_2b_history[0].ar_loss, 6)
            meta_2b["final_ar_loss"] = round(stage_2b_history[-1].ar_loss, 6)
            meta_2b["final_total_loss"] = round(stage_2b_history[-1].total_loss, 6)
            meta_2b["final_compression_ratio"] = round(
                stage_2b_history[-1].effective_compression_ratio, 4
            )

        digest_after = self.frozen_backbone.snapshot_state_digest()
        self.frozen_backbone.assert_frozen()
        trainable_count = sum(p.numel() for p in self.model.parameters() if p.requires_grad)

        return DistillationRunResult(
            stage_2a_history=stage_2a_history,
            stage_2b_history=stage_2b_history,
            vram_budget=budget_2a,
            receipts=list(self.profiler.receipts),
            backbone_digest_before=digest_before,
            backbone_digest_after=digest_after,
            backbone_remains_frozen=(digest_before == digest_after),
            trainable_param_count=trainable_count,
            frozen_backbone_spec=self.frozen_backbone.spec,
            dataset_metadata=dict(dataset_metadata) if dataset_metadata is not None else {},
        )
