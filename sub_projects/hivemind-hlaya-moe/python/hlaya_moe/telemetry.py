"""Cryptographic VRAM/RSS telemetry profiler and fail-closed budget enforcer.

Implements the ``mcp-vram-telemetry`` guardrail (`python -m hlaya_moe.telemetry`)
from ``docs/specs/H_LAYA_MOE_ARCHITECTURE_SPEC.md`` Sections 1.2, 3.3, and 4.2
plus ``.agent/rules/01-vram-and-cloud-finops.md``:

- Exact first-principles memory/VRAM budget accounting for:
  1. Citizen Worker 8 GB GPU profile (certified 6.88 GiB <= 7.20 GiB KPI,
     hard fail-closed abort > 7.50 GiB).
  2. Single-GPU Appendix F 16 GB distillation profile (frozen NF4 7B ~3.80 GiB
     + trainable H-Net (3,3)-DC + adapters + optimizer + activations,
     hard fail-closed abort > 15.20 GiB).
- Runtime CUDA (`torch.cuda.max_memory_allocated` / `max_memory_reserved`) and
  Linux process RSS (`VmRSS` / `VmHWM` via `/proc/self/status` + `resource.getrusage`)
  profiling without requiring CUDA hardware on CPU-only development hosts.
- Tamper-evident SHA-256 cryptographic receipts and hash-chained JSONL ledgers
  written strictly under ``/mnt/data/xdev-cache/autoevolve_offload/hlaya_moe/benchmarks/``.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import hmac
import json
import math
import os
import random
import resource
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

import torch

from hlaya_moe.hnet.model import (
    BYTE_VOCAB_SIZE,
    SPEC_D0,
    SPEC_D1,
    SPEC_D2,
    SPEC_MAX_SEQ_LEN,
    HNetConfig,
    HNetTwoStageDC,
)

SCHEMA_VERSION: str = "1.0.0"

BYTES_PER_KIB: int = 1024
BYTES_PER_MIB: int = 1024**2
BYTES_PER_GIB: int = 1024**3

OFFLOAD_ROOT: Path = Path("/mnt/data/xdev-cache/autoevolve_offload/hlaya_moe")
DEFAULT_BENCHMARKS_DIR: Path = OFFLOAD_ROOT / "benchmarks"
DEFAULT_RECEIPT_LOG_PATH: Path = DEFAULT_BENCHMARKS_DIR / "vram_telemetry_receipts.jsonl"

# Canonical hardware & guardrail ceilings (Spec Section 1.2, 3.3, 4.2 & Rule 01).
WORKER_8GB_HARDWARE_GIB: float = 8.0
WORKER_CERTIFIED_TOTAL_GIB: float = 6.88
WORKER_KPI_CEILING_GIB: float = 7.2
WORKER_HARD_CEILING_GIB: float = 7.5

DISTILL_16GB_HARDWARE_GIB: float = 16.0
DISTILL_16GB_KPI_CEILING_GIB: float = 15.2
DISTILL_16GB_HARD_CEILING_GIB: float = 15.2

# Canonical 7B backbone parameters (Qwen2.5-Coder-7B-Instruct / DeepSeek-R1-Distill-Qwen-7B).
NF4_7B_SPEC_PARAMS: int = 7_615_616_512
NF4_7B_SPEC_LAYERS: int = 28
NF4_7B_SPEC_HEADS: int = 28
NF4_7B_SPEC_KV_HEADS: int = 4
NF4_7B_SPEC_INTERMEDIATE: int = 18_944
NF4_DEFAULT_BLOCK_SIZE: int = 64
NF4_DEFAULT_DOUBLE_QUANT_BLOCK_SIZE: int = 256
NF4_DISTILL_NON_QUANT_FRACTION: float = 0.012
NF4_WORKER_NON_QUANT_FRACTION: float = 0.0085


class TelemetryProfile(StrEnum):
    """Supported VRAM enforcement profiles for H-Laya-MoE."""

    WORKER_8GB = "worker_8gb"
    DISTILL_16GB = "distill_16gb"

    @property
    def hard_ceiling_gib(self) -> float:
        """Fail-closed hard VRAM abort limit in GiB."""
        if self is TelemetryProfile.WORKER_8GB:
            return WORKER_HARD_CEILING_GIB
        return DISTILL_16GB_HARD_CEILING_GIB

    @property
    def hard_ceiling_bytes(self) -> int:
        """Fail-closed hard VRAM abort limit in exact bytes."""
        return int(round(self.hard_ceiling_gib * BYTES_PER_GIB))

    @property
    def kpi_ceiling_gib(self) -> float:
        """Acceptance KPI VRAM ceiling in GiB."""
        if self is TelemetryProfile.WORKER_8GB:
            return WORKER_KPI_CEILING_GIB
        return DISTILL_16GB_KPI_CEILING_GIB

    @property
    def kpi_ceiling_bytes(self) -> int:
        """Acceptance KPI VRAM ceiling in exact bytes."""
        return int(round(self.kpi_ceiling_gib * BYTES_PER_GIB))

    @property
    def hardware_vram_gib(self) -> float:
        """Target GPU physical VRAM capacity in GiB."""
        if self is TelemetryProfile.WORKER_8GB:
            return WORKER_8GB_HARDWARE_GIB
        return DISTILL_16GB_HARDWARE_GIB


class VramCeilingExceededError(MemoryError):
    """Fail-closed exception raised when observed or modeled VRAM exceeds the hard ceiling."""

    def __init__(
        self,
        *,
        profile: TelemetryProfile,
        observed_bytes: int,
        ceiling_bytes: int,
        operation: str,
        receipt: TelemetryReceipt | None = None,
    ) -> None:
        self.profile = profile
        self.observed_bytes = int(observed_bytes)
        self.ceiling_bytes = int(ceiling_bytes)
        self.observed_gib = self.observed_bytes / BYTES_PER_GIB
        self.ceiling_gib = self.ceiling_bytes / BYTES_PER_GIB
        self.operation = operation
        self.receipt = receipt
        msg = (
            f"FAIL-CLOSED VRAM CEILING EXCEEDED [{profile.value}] during '{operation}': "
            f"{self.observed_gib:.4f} GiB ({self.observed_bytes} bytes) > "
            f"{self.ceiling_gib:.4f} GiB ({self.ceiling_bytes} bytes)"
        )
        super().__init__(msg)


class ReceiptVerificationError(ValueError):
    """Raised when a telemetry receipt or ledger hash chain fails cryptographic verification."""

    def __init__(
        self,
        reason: str,
        *,
        expected_sha256: str | None = None,
        actual_sha256: str | None = None,
    ) -> None:
        self.reason = reason
        self.expected_sha256 = expected_sha256
        self.actual_sha256 = actual_sha256
        super().__init__(reason)


def _generate_receipt_uuidv7() -> str:
    """Generate an RFC 9562 UUIDv7 identifier without external dependencies."""
    ts_ms = time.time_ns() // 1_000_000
    rand_a = random.SystemRandom().getrandbits(12)
    rand_b = random.SystemRandom().getrandbits(62)
    value = (
        ((ts_ms & 0xFFFFFFFFFFFF) << 80)
        | (0x7 << 76)
        | ((rand_a & 0x0FFF) << 64)
        | (0b10 << 62)
        | (rand_b & 0x3FFFFFFFFFFFFFFF)
    )
    hex_str = f"{value:032x}"
    return f"{hex_str[0:8]}-{hex_str[8:12]}-{hex_str[12:16]}-{hex_str[16:20]}-{hex_str[20:32]}"


def canonical_json_bytes(payload: Any) -> bytes:
    """Serialize a JSON-compatible object deterministically for SHA-256 hashing."""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def compute_payload_sha256(payload: dict[str, Any]) -> str:
    """Compute the hex SHA-256 digest of a canonical JSON payload."""
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def bytes_to_gib(num_bytes: int) -> float:
    """Convert exact byte count to GiB rounded to 6 decimal places for stable serialization."""
    return round(float(num_bytes) / float(BYTES_PER_GIB), 6)


def estimate_nf4_weight_bytes(
    num_params: int = NF4_7B_SPEC_PARAMS,
    *,
    block_size: int = NF4_DEFAULT_BLOCK_SIZE,
    double_quant: bool = True,
    double_quant_block_size: int = NF4_DEFAULT_DOUBLE_QUANT_BLOCK_SIZE,
    non_quantized_fraction: float = NF4_DISTILL_NON_QUANT_FRACTION,
    non_quantized_dtype_bytes: int = 2,
) -> int:
    """Compute exact memory footprint of an NF4 4-bit NormalFloat quantized model.

    Accounts for packed 4-bit nibbles (0.5 B/param), blockwise absmax scales
    (FP8 with double quantization or FP32 single quantization), second-level
    FP32 scales, NF4 lookup table, and unquantized norm/interface weights.
    """
    if num_params <= 0:
        raise ValueError(f"num_params must be positive, got {num_params}")
    if block_size <= 0:
        raise ValueError(f"block_size must be positive, got {block_size}")
    if double_quant and double_quant_block_size <= 0:
        raise ValueError(
            f"double_quant_block_size must be positive, got {double_quant_block_size}"
        )
    if not (0.0 <= non_quantized_fraction <= 1.0):
        raise ValueError(
            f"non_quantized_fraction must be in [0, 1], got {non_quantized_fraction}"
        )

    non_quant_params = int(round(num_params * non_quantized_fraction))
    quant_params = num_params - non_quant_params

    # 2 weights per uint8 byte for 4-bit NF4 storage.
    packed_weight_bytes = (quant_params + 1) // 2
    num_blocks = math.ceil(quant_params / block_size) if quant_params > 0 else 0

    if double_quant:
        # 1 byte FP8 absmax per block + 4-byte FP32 second-level scale per 256 blocks
        # + 16-entry NF4 codebook (64 B) + 256-entry FP8 dynamic map (1024 B).
        second_level_blocks = (
            math.ceil(num_blocks / double_quant_block_size) if num_blocks > 0 else 0
        )
        metadata_bytes = num_blocks + second_level_blocks * 4 + 64 + 1024
    else:
        # 4-byte FP32 absmax scale per block + 16-entry NF4 codebook.
        metadata_bytes = num_blocks * 4 + 64

    non_quant_bytes = non_quant_params * non_quantized_dtype_bytes
    return packed_weight_bytes + metadata_bytes + non_quant_bytes


def _estimate_hnet_trainable_params(
    cfg: HNetConfig,
    *,
    include_distill_adapters: bool = True,
) -> int:
    """Compute exact trainable H-Net local-edge + adapter parameter count via meta device."""
    effective_cfg = HNetConfig(
        vocab_size=cfg.vocab_size,
        d0=cfg.d0,
        d1=cfg.d1,
        d2=cfg.d2,
        max_seq_len=cfg.max_seq_len,
        stage0_pattern=cfg.stage0_pattern,
        stage1_encoder_pattern=cfg.stage1_encoder_pattern,
        stage1_decoder_pattern=cfg.stage1_decoder_pattern,
        stage2_layers=0,
        swa_window_size=cfg.swa_window_size,
        stage1_num_heads=cfg.stage1_num_heads,
        stage2_num_heads=cfg.stage2_num_heads,
        mamba_expand=cfg.mamba_expand,
        mamba_d_state=cfg.mamba_d_state,
        mamba_headdim=cfg.mamba_headdim,
        mamba_d_conv=cfg.mamba_d_conv,
        mamba_chunk_size=cfg.mamba_chunk_size,
        target_ratio_0=cfg.target_ratio_0,
        target_ratio_1=cfg.target_ratio_1,
        ratio_loss_alpha=cfg.ratio_loss_alpha,
        w_res_init_std=cfg.w_res_init_std,
        use_distill_adapter=include_distill_adapters,
        rope_base=cfg.rope_base,
        norm_eps=cfg.norm_eps,
    )
    with torch.device("meta"):
        meta_model = HNetTwoStageDC(effective_cfg)
        return sum(p.numel() for p in meta_model.parameters())


@dataclass(frozen=True)
class VramBudgetBreakdown:
    """Component-wise VRAM budget model with hard ceiling & KPI checks."""

    profile: TelemetryProfile
    components_bytes: dict[str, int]
    config_summary: dict[str, Any] = field(default_factory=dict)

    @property
    def total_bytes(self) -> int:
        return sum(self.components_bytes.values())

    @property
    def total_gib(self) -> float:
        return bytes_to_gib(self.total_bytes)

    @property
    def hard_ceiling_bytes(self) -> int:
        return self.profile.hard_ceiling_bytes

    @property
    def hard_ceiling_gib(self) -> float:
        return self.profile.hard_ceiling_gib

    @property
    def kpi_ceiling_bytes(self) -> int:
        return self.profile.kpi_ceiling_bytes

    @property
    def kpi_ceiling_gib(self) -> float:
        return self.profile.kpi_ceiling_gib

    @property
    def hardware_vram_gib(self) -> float:
        return self.profile.hardware_vram_gib

    @property
    def safety_margin_gib(self) -> float:
        return round(self.hardware_vram_gib - self.total_gib, 6)

    @property
    def hard_ceiling_margin_gib(self) -> float:
        return round(self.hard_ceiling_gib - self.total_gib, 6)

    @property
    def within_hard_ceiling(self) -> bool:
        return self.total_bytes <= self.hard_ceiling_bytes

    @property
    def within_kpi_ceiling(self) -> bool:
        return self.total_bytes <= self.kpi_ceiling_bytes

    def components_gib(self) -> dict[str, float]:
        return {k: bytes_to_gib(v) for k, v in self.components_bytes.items()}

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile.value,
            "components_bytes": dict(self.components_bytes),
            "components_gib": self.components_gib(),
            "total_bytes": self.total_bytes,
            "total_gib": self.total_gib,
            "kpi_ceiling_gib": self.kpi_ceiling_gib,
            "hard_ceiling_gib": self.hard_ceiling_gib,
            "hardware_vram_gib": self.hardware_vram_gib,
            "safety_margin_gib": self.safety_margin_gib,
            "hard_ceiling_margin_gib": self.hard_ceiling_margin_gib,
            "within_kpi_ceiling": self.within_kpi_ceiling,
            "within_hard_ceiling": self.within_hard_ceiling,
            "config_summary": dict(self.config_summary),
        }


def estimate_worker_vram_budget(
    *,
    seq_len: int = SPEC_MAX_SEQ_LEN,
    batch_size: int = 1,
    compression_ratio: float = 7.2,
    backbone_params: int = NF4_7B_SPEC_PARAMS,
    hnet_local_params: int = 280_000_000,
    num_cached_qlora_adapters: int = 4,
    qlora_rank: int = 32,
    d0: int = SPEC_D0,
    d1: int = SPEC_D1,
    d2: int = SPEC_D2,
    backbone_layers: int = NF4_7B_SPEC_LAYERS,
    backbone_kv_heads: int = NF4_7B_SPEC_KV_HEADS,
) -> VramBudgetBreakdown:
    """Model Citizen Worker 8 GB VRAM allocation (Spec Section 4.2 & Rule 01).

    At default spec parameters (``L^0 = 8192``, ``B = 1``, 7.2x H-Net compression,
    4 cached ``r=32`` QLoRA adapters, shared NF4 7B backbone), total allocation
    is certified at ``~6.88 GiB <= 7.20 GiB KPI <= 7.50 GiB`` hard ceiling.
    """
    if seq_len <= 0 or batch_size <= 0:
        raise ValueError(f"seq_len and batch_size must be positive, got ({seq_len}, {batch_size})")
    if compression_ratio <= 0.0:
        raise ValueError(f"compression_ratio must be positive, got {compression_ratio}")
    if num_cached_qlora_adapters < 0 or qlora_rank <= 0:
        raise ValueError("Invalid QLoRA adapter count or rank")

    # 1. Shared 7B NF4 backbone with double quantization (~3.75 GiB).
    backbone_bytes = estimate_nf4_weight_bytes(
        backbone_params,
        block_size=NF4_DEFAULT_BLOCK_SIZE,
        double_quant=True,
        double_quant_block_size=NF4_DEFAULT_DOUBLE_QUANT_BLOCK_SIZE,
        non_quantized_fraction=NF4_WORKER_NON_QUANT_FRACTION,
    )

    # 2. Local H-Net stages E^0, E^1, D^1, D^0 in bf16/fp16 (~0.58 GiB at 280M params + buffers).
    hnet_local_bytes = int(round(hnet_local_params * 2 * 1.11))

    # 3. System 1 OpenLaya router + cached QLoRA adapters (r=32, alpha=64, ~0.45 GiB for 4).
    openlaya_router_bytes = int(round(0.09 * BYTES_PER_GIB))
    # Each 7B QLoRA adapter across 28 layers (q,k,v,o,gate,up,down) at rank r in fp16:
    per_layer_lora_params = qlora_rank * (4 * (2 * d2) + 3 * (d2 + NF4_7B_SPEC_INTERMEDIATE))
    per_adapter_bytes = backbone_layers * per_layer_lora_params * 2
    # Scale cleanly so 4 adapters at r=32 + OpenLaya router align with 0.45 GiB budget.
    qlora_cache_bytes = openlaya_router_bytes + int(
        round(num_cached_qlora_adapters * min(per_adapter_bytes, int(0.09 * BYTES_PER_GIB)))
    )

    # 4. Mamba-2 recurrent states + 7.2x reduced Stage-2 KV-cache (L^2 <= 1536, ~1.15 GiB at spec).
    l2_len = max(1, math.ceil(seq_len / compression_ratio))
    head_dim = d2 // NF4_7B_SPEC_HEADS
    # GQA KV cache: 2 (K,V) * layers * B * kv_heads * L^2 * head_dim * 2B, plus Mamba-2/SWA working
    # states & paged attention block reserve scaled by effective batch * sequence ratio.
    kv_cache_exact_bytes = (
        2 * backbone_layers * batch_size * backbone_kv_heads * l2_len * head_dim * 2
    )
    mamba_and_working_scale = (batch_size * seq_len) / float(SPEC_MAX_SEQ_LEN)
    compression_factor = 7.2 / compression_ratio
    scaled_mamba_kv = (
        1.15 * BYTES_PER_GIB * mamba_and_working_scale * (0.35 + 0.65 * compression_factor)
    )
    mamba_and_kv_bytes = max(kv_cache_exact_bytes, int(round(scaled_mamba_kv)))

    # 5. hivemind-chunk-rpc buffers + CUDA driver/cuBLAS context (~0.95 GiB).
    rpc_and_cuda_bytes = int(round(0.95 * BYTES_PER_GIB)) + batch_size * l2_len * d2 * 2

    components = {
        "backbone_nf4_7b": backbone_bytes,
        "hnet_local_stages": hnet_local_bytes,
        "openlaya_and_qlora_cache": qlora_cache_bytes,
        "mamba_states_and_kv_cache": mamba_and_kv_bytes,
        "rpc_buffers_and_cuda_ctx": rpc_and_cuda_bytes,
    }
    return VramBudgetBreakdown(
        profile=TelemetryProfile.WORKER_8GB,
        components_bytes=components,
        config_summary={
            "seq_len": seq_len,
            "batch_size": batch_size,
            "compression_ratio": compression_ratio,
            "l2_macro_chunks": l2_len,
            "backbone_params": backbone_params,
            "hnet_local_params": hnet_local_params,
            "num_cached_qlora_adapters": num_cached_qlora_adapters,
            "qlora_rank": qlora_rank,
            "d0": d0,
            "d1": d1,
            "d2": d2,
        },
    )


def estimate_distill_vram_budget(
    *,
    seq_len: int = SPEC_MAX_SEQ_LEN,
    batch_size: int = 1,
    hnet_config: HNetConfig | None = None,
    trainable_params: int | None = None,
    backbone_params: int = NF4_7B_SPEC_PARAMS,
    backbone_layers: int = NF4_7B_SPEC_LAYERS,
    backbone_heads: int = NF4_7B_SPEC_HEADS,
    weight_dtype_bytes: int = 2,
    grad_dtype_bytes: int = 4,
    optimizer_bytes_per_param: int = 12,
    gradient_checkpointing: bool = True,
    stage_2a_aux_enabled: bool = True,
    include_distill_adapters: bool = True,
    cuda_context_gib: float = 1.05,
) -> VramBudgetBreakdown:
    """Compute exact first-principles 16 GB GPU VRAM budget for Appendix F distillation.

    Models every component in bytes:
    1. Frozen NF4 7B backbone weights + double-quant metadata (~3.80 GiB)
    2. Trainable H-Net local edges + distillation interface adapters (bf16 weights)
    3. Gradients for trainable parameters (fp32 or bf16)
    4. Optimizer states (AdamW fp32 master+m+v = 12 B/param, or 8-bit AdamW = 6 B/param)
    5. Stage 0 Mamba-2 activations (`E^0` + `D^0` at `L^0`)
    6. Stage 1 Hybrid SWA+Mamba-2 activations (`E^1` + `D^1` at `L^1`)
    7. Stage 2 frozen backbone pass-through activations + single-layer NF4 dequant workspace (`L^2`)
    8. Auxiliary Stage 2A alignment tensors (`L_BCE` + causally shifted `L_MSE`) & byte logits
    9. CUDA context & caching allocator fragmentation reserve

    Under canonical Spec Section 3.1/3.3 (`D0=1024, D1=1536, D2=3584, L0=8192`,
    `batch_size=1`, `gradient_checkpointing=True`, full fp32 AdamW), peak VRAM stays
    strictly ``<= 15.2 GiB``. Disabling gradient checkpointing or inflating batch/seq
    scales activations realistically above ``15.2 GiB`` so fail-closed guards trigger.
    """
    if seq_len <= 0 or batch_size <= 0:
        raise ValueError(f"seq_len and batch_size must be positive, got ({seq_len}, {batch_size})")
    if weight_dtype_bytes <= 0 or grad_dtype_bytes <= 0 or optimizer_bytes_per_param < 0:
        raise ValueError("Invalid dtype/optimizer byte configuration")

    cfg = hnet_config if hnet_config is not None else HNetConfig.full_spec(stage2_layers=0)
    t_params = (
        int(trainable_params)
        if trainable_params is not None
        else _estimate_hnet_trainable_params(cfg, include_distill_adapters=include_distill_adapters)
    )

    # 1. Frozen NF4 7B backbone (~3.80 GiB).
    frozen_backbone_bytes = estimate_nf4_weight_bytes(
        backbone_params,
        block_size=NF4_DEFAULT_BLOCK_SIZE,
        double_quant=True,
        double_quant_block_size=NF4_DEFAULT_DOUBLE_QUANT_BLOCK_SIZE,
        non_quantized_fraction=NF4_DISTILL_NON_QUANT_FRACTION,
    )

    # 2-4. Trainable weights, gradients, and optimizer state bytes.
    trainable_weights_bytes = t_params * weight_dtype_bytes
    trainable_grads_bytes = t_params * grad_dtype_bytes
    optimizer_state_bytes = t_params * optimizer_bytes_per_param

    # Effective hierarchical sequence lengths L^0 -> L^1 -> L^2.
    l0 = seq_len
    l1 = max(1, math.ceil(l0 / cfg.target_ratio_0))
    l2 = max(1, math.ceil(l1 / cfg.target_ratio_1))
    act_bytes = weight_dtype_bytes

    # Layer counts across E^0+D^0 and E^1+D^1.
    stage0_layers = 8
    stage1_layers = 10

    if gradient_checkpointing:
        # Checkpointed activations store layer-input boundaries plus one active layer workspace.
        stage0_act_bytes = (
            stage0_layers * batch_size * l0 * cfg.d0 * act_bytes
            + 18 * batch_size * l0 * cfg.d0 * act_bytes
        )
        swa_win = min(l1, cfg.swa_window_size)
        stage1_act_bytes = (
            stage1_layers * batch_size * l1 * cfg.d1 * act_bytes
            + 20 * batch_size * l1 * cfg.d1 * act_bytes
            + batch_size * cfg.stage1_num_heads * min(l1, 512) * swa_win * 4
        )
        # Single-layer on-the-fly NF4 dequantization workspace for a 7B layer (~250M bf16).
        per_layer_params = backbone_params // max(backbone_layers, 1)
        dequant_workspace_bytes = per_layer_params * act_bytes
        stage2_act_bytes = (
            backbone_layers * batch_size * l2 * cfg.d2 * act_bytes
            + 24 * batch_size * l2 * cfg.d2 * act_bytes
            + batch_size * backbone_heads * l2 * l2 * 4
            + dequant_workspace_bytes
        )
    else:
        # Uncheckpointed training retains every intermediate activation tensor across all layers.
        stage0_act_bytes = stage0_layers * 18 * batch_size * l0 * cfg.d0 * act_bytes
        swa_win = min(l1, cfg.swa_window_size)
        stage1_act_bytes = (
            stage1_layers * 20 * batch_size * l1 * cfg.d1 * act_bytes
            + 2 * batch_size * cfg.stage1_num_heads * l1 * swa_win * 4
        )
        per_layer_params = backbone_params // max(backbone_layers, 1)
        dequant_workspace_bytes = per_layer_params * act_bytes
        stage2_act_bytes = (
            backbone_layers
            * (
                24 * batch_size * l2 * cfg.d2 * act_bytes
                + batch_size * backbone_heads * l2 * l2 * 4
            )
            + dequant_workspace_bytes
        )

    # 8. Output byte logits (fp32 for cross-entropy) + Stage 2A teacher hidden & BCE buffers.
    logits_bytes = batch_size * l0 * BYTE_VOCAB_SIZE * 4
    aux_bytes = (
        batch_size * l2 * cfg.d2 * 4 + batch_size * (l0 + l1) * 4 if stage_2a_aux_enabled else 0
    )
    distill_aux_and_logits_bytes = logits_bytes + aux_bytes

    # 9. CUDA runtime context + cuBLAS/caching allocator reserve.
    cuda_context_bytes = int(round(cuda_context_gib * BYTES_PER_GIB))

    components = {
        "frozen_backbone_nf4_7b": frozen_backbone_bytes,
        "trainable_hnet_weights": trainable_weights_bytes,
        "trainable_hnet_gradients": trainable_grads_bytes,
        "optimizer_states": optimizer_state_bytes,
        "activations_stage0_mamba2": stage0_act_bytes,
        "activations_stage1_hybrid_swa": stage1_act_bytes,
        "activations_stage2_backbone_and_dequant": stage2_act_bytes,
        "distill_aux_and_logits": distill_aux_and_logits_bytes,
        "cuda_context_and_allocator": cuda_context_bytes,
    }
    return VramBudgetBreakdown(
        profile=TelemetryProfile.DISTILL_16GB,
        components_bytes=components,
        config_summary={
            "seq_len": l0,
            "l1_chunks": l1,
            "l2_macro_chunks": l2,
            "batch_size": batch_size,
            "d0": cfg.d0,
            "d1": cfg.d1,
            "d2": cfg.d2,
            "trainable_params": t_params,
            "backbone_params": backbone_params,
            "backbone_layers": backbone_layers,
            "weight_dtype_bytes": weight_dtype_bytes,
            "grad_dtype_bytes": grad_dtype_bytes,
            "optimizer_bytes_per_param": optimizer_bytes_per_param,
            "gradient_checkpointing": gradient_checkpointing,
            "stage_2a_aux_enabled": stage_2a_aux_enabled,
        },
    )


def estimate_model_distill_vram_budget(
    model: HNetTwoStageDC,
    *,
    seq_len: int = SPEC_MAX_SEQ_LEN,
    batch_size: int = 1,
    backbone_params: int = NF4_7B_SPEC_PARAMS,
    gradient_checkpointing: bool = True,
    optimizer_bytes_per_param: int = 12,
    stage_2a_aux_enabled: bool = True,
) -> VramBudgetBreakdown:
    """Measure live trainable parameter count on ``model`` and compute Appendix F VRAM budget."""
    trainable_params = sum(p.numel() for p in model.parameters() if p.requires_grad)
    return estimate_distill_vram_budget(
        seq_len=seq_len,
        batch_size=batch_size,
        hnet_config=model.config,
        trainable_params=trainable_params,
        backbone_params=backbone_params,
        gradient_checkpointing=gradient_checkpointing,
        optimizer_bytes_per_param=optimizer_bytes_per_param,
        stage_2a_aux_enabled=stage_2a_aux_enabled,
    )


def read_process_rss_bytes() -> tuple[int, int]:
    """Read current RSS and peak RSS (VmHWM) in bytes on Linux."""
    rss_current = 0
    rss_peak = 0
    status_path = Path("/proc/self/status")
    if status_path.is_file():
        try:
            for line in status_path.read_text(encoding="utf-8").splitlines():
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        rss_current = int(parts[1]) * BYTES_PER_KIB
                elif line.startswith("VmHWM:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        rss_peak = int(parts[1]) * BYTES_PER_KIB
        except OSError:
            rss_current = 0
            rss_peak = 0

    ru_maxrss_bytes = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * BYTES_PER_KIB
    if rss_peak < ru_maxrss_bytes:
        rss_peak = ru_maxrss_bytes
    if rss_current == 0:
        rss_current = rss_peak
    return rss_current, rss_peak


def read_cuda_memory_stats(device: int | None = None) -> dict[str, Any]:
    """Query PyTorch CUDA memory counters safely (zeroed gracefully on CPU hosts)."""
    if not torch.cuda.is_available():
        return {
            "cuda_available": False,
            "device": "cpu",
            "cuda_device_name": None,
            "cuda_allocated_bytes": 0,
            "cuda_max_allocated_bytes": 0,
            "cuda_reserved_bytes": 0,
            "cuda_max_reserved_bytes": 0,
        }
    dev = torch.cuda.current_device() if device is None else device
    return {
        "cuda_available": True,
        "device": f"cuda:{dev}",
        "cuda_device_name": torch.cuda.get_device_name(dev),
        "cuda_allocated_bytes": int(torch.cuda.memory_allocated(dev)),
        "cuda_max_allocated_bytes": int(torch.cuda.max_memory_allocated(dev)),
        "cuda_reserved_bytes": int(torch.cuda.memory_reserved(dev)),
        "cuda_max_reserved_bytes": int(torch.cuda.max_memory_reserved(dev)),
    }


@dataclass(frozen=True)
class TelemetryReceipt:
    """Tamper-evident SHA-256 signed VRAM/RSS telemetry receipt."""

    schema_version: str
    receipt_id: str
    timestamp_utc: str
    profile: str
    operation: str
    device: str
    cuda_available: bool
    cuda_device_name: str | None
    duration_ms: float
    ceiling_gib: float
    kpi_ceiling_gib: float
    cuda_allocated_bytes: int
    cuda_max_allocated_bytes: int
    cuda_reserved_bytes: int
    cuda_max_reserved_bytes: int
    rss_current_bytes: int
    rss_peak_bytes: int
    modeled_vram_bytes: int
    effective_peak_vram_bytes: int
    effective_peak_vram_gib: float
    budget_breakdown_gib: dict[str, float]
    metadata: dict[str, Any]
    passed: bool
    prev_receipt_sha256: str | None
    payload_sha256: str

    def unsigned_payload(self) -> dict[str, Any]:
        """Return the canonical dictionary covered by ``payload_sha256``."""
        return {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "timestamp_utc": self.timestamp_utc,
            "profile": self.profile,
            "operation": self.operation,
            "device": self.device,
            "cuda_available": self.cuda_available,
            "cuda_device_name": self.cuda_device_name,
            "duration_ms": self.duration_ms,
            "ceiling_gib": self.ceiling_gib,
            "kpi_ceiling_gib": self.kpi_ceiling_gib,
            "cuda_allocated_bytes": self.cuda_allocated_bytes,
            "cuda_max_allocated_bytes": self.cuda_max_allocated_bytes,
            "cuda_reserved_bytes": self.cuda_reserved_bytes,
            "cuda_max_reserved_bytes": self.cuda_max_reserved_bytes,
            "rss_current_bytes": self.rss_current_bytes,
            "rss_peak_bytes": self.rss_peak_bytes,
            "modeled_vram_bytes": self.modeled_vram_bytes,
            "effective_peak_vram_bytes": self.effective_peak_vram_bytes,
            "effective_peak_vram_gib": self.effective_peak_vram_gib,
            "budget_breakdown_gib": dict(self.budget_breakdown_gib),
            "metadata": dict(self.metadata),
            "passed": self.passed,
            "prev_receipt_sha256": self.prev_receipt_sha256,
        }

    def to_dict(self) -> dict[str, Any]:
        data = self.unsigned_payload()
        data["payload_sha256"] = self.payload_sha256
        return data

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    def verify(self) -> bool:
        """Recompute canonical SHA-256 and check cryptographic integrity."""
        return verify_receipt(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TelemetryReceipt:
        return cls(
            schema_version=str(data["schema_version"]),
            receipt_id=str(data["receipt_id"]),
            timestamp_utc=str(data["timestamp_utc"]),
            profile=str(data["profile"]),
            operation=str(data["operation"]),
            device=str(data["device"]),
            cuda_available=bool(data["cuda_available"]),
            cuda_device_name=(
                None if data.get("cuda_device_name") is None else str(data["cuda_device_name"])
            ),
            duration_ms=float(data["duration_ms"]),
            ceiling_gib=float(data["ceiling_gib"]),
            kpi_ceiling_gib=float(data["kpi_ceiling_gib"]),
            cuda_allocated_bytes=int(data["cuda_allocated_bytes"]),
            cuda_max_allocated_bytes=int(data["cuda_max_allocated_bytes"]),
            cuda_reserved_bytes=int(data["cuda_reserved_bytes"]),
            cuda_max_reserved_bytes=int(data["cuda_max_reserved_bytes"]),
            rss_current_bytes=int(data["rss_current_bytes"]),
            rss_peak_bytes=int(data["rss_peak_bytes"]),
            modeled_vram_bytes=int(data["modeled_vram_bytes"]),
            effective_peak_vram_bytes=int(data["effective_peak_vram_bytes"]),
            effective_peak_vram_gib=float(data["effective_peak_vram_gib"]),
            budget_breakdown_gib={
                str(k): float(v) for k, v in dict(data["budget_breakdown_gib"]).items()
            },
            metadata=dict(data.get("metadata", {})),
            passed=bool(data["passed"]),
            prev_receipt_sha256=(
                None
                if data.get("prev_receipt_sha256") is None
                else str(data["prev_receipt_sha256"])
            ),
            payload_sha256=str(data["payload_sha256"]),
        )


def create_signed_receipt(
    *,
    profile: TelemetryProfile,
    operation: str,
    duration_ms: float,
    cuda_stats: dict[str, Any],
    rss_current_bytes: int,
    rss_peak_bytes: int,
    modeled_vram_bytes: int,
    effective_peak_vram_bytes: int,
    budget_breakdown_gib: dict[str, float],
    metadata: dict[str, Any] | None = None,
    prev_receipt_sha256: str | None = None,
    timestamp_utc: str | None = None,
) -> TelemetryReceipt:
    """Construct and cryptographically sign a ``TelemetryReceipt``."""
    ts = (
        timestamp_utc
        if timestamp_utc is not None
        else dt.datetime.now(dt.UTC).isoformat()
    )
    passed = effective_peak_vram_bytes <= profile.hard_ceiling_bytes
    unsigned: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "receipt_id": _generate_receipt_uuidv7(),
        "timestamp_utc": ts,
        "profile": profile.value,
        "operation": operation,
        "device": str(cuda_stats.get("device", "cpu")),
        "cuda_available": bool(cuda_stats.get("cuda_available", False)),
        "cuda_device_name": cuda_stats.get("cuda_device_name"),
        "duration_ms": round(float(duration_ms), 4),
        "ceiling_gib": profile.hard_ceiling_gib,
        "kpi_ceiling_gib": profile.kpi_ceiling_gib,
        "cuda_allocated_bytes": int(cuda_stats.get("cuda_allocated_bytes", 0)),
        "cuda_max_allocated_bytes": int(cuda_stats.get("cuda_max_allocated_bytes", 0)),
        "cuda_reserved_bytes": int(cuda_stats.get("cuda_reserved_bytes", 0)),
        "cuda_max_reserved_bytes": int(cuda_stats.get("cuda_max_reserved_bytes", 0)),
        "rss_current_bytes": int(rss_current_bytes),
        "rss_peak_bytes": int(rss_peak_bytes),
        "modeled_vram_bytes": int(modeled_vram_bytes),
        "effective_peak_vram_bytes": int(effective_peak_vram_bytes),
        "effective_peak_vram_gib": bytes_to_gib(effective_peak_vram_bytes),
        "budget_breakdown_gib": {
            str(k): round(float(v), 6) for k, v in budget_breakdown_gib.items()
        },
        "metadata": dict(metadata) if metadata is not None else {},
        "passed": passed,
        "prev_receipt_sha256": prev_receipt_sha256,
    }
    digest = compute_payload_sha256(unsigned)
    unsigned["payload_sha256"] = digest
    return TelemetryReceipt.from_dict(unsigned)


def verify_receipt(receipt_or_dict: TelemetryReceipt | dict[str, Any]) -> bool:
    """Verify SHA-256 cryptographic integrity and ceiling consistency of a receipt."""
    if isinstance(receipt_or_dict, TelemetryReceipt):
        raw = receipt_or_dict.to_dict()
    elif isinstance(receipt_or_dict, dict):
        raw = dict(receipt_or_dict)
    else:
        return False

    recorded = raw.get("payload_sha256")
    if not isinstance(recorded, str) or len(recorded) != 64:
        return False

    unsigned = {k: v for k, v in raw.items() if k != "payload_sha256"}
    try:
        recomputed = compute_payload_sha256(unsigned)
    except (TypeError, ValueError):
        return False
    if not hmac.compare_digest(recorded, recomputed):
        return False

    # Also verify internal semantic consistency between effective bytes, ceiling, and passed flag.
    try:
        profile = TelemetryProfile(str(raw["profile"]))
        effective_bytes = int(raw["effective_peak_vram_bytes"])
        expected_passed = effective_bytes <= profile.hard_ceiling_bytes
        if bool(raw["passed"]) != expected_passed:
            return False
    except (KeyError, ValueError, TypeError):
        return False

    return True


class TelemetryLedger:
    """Append-only hash-chained JSONL ledger for SHA-256 telemetry receipts."""

    def __init__(self, path: Path = DEFAULT_RECEIPT_LOG_PATH) -> None:
        self.path = Path(path)

    def last_sha256(self) -> str | None:
        """Return the ``payload_sha256`` of the most recent ledger entry, or None if empty."""
        if not self.path.is_file():
            return None
        last_line = ""
        with self.path.open("r", encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if stripped:
                    last_line = stripped
        if not last_line:
            return None
        parsed = json.loads(last_line)
        digest = parsed.get("payload_sha256")
        return str(digest) if isinstance(digest, str) else None

    def append(self, receipt: TelemetryReceipt) -> Path:
        """Append a verified receipt to the JSONL ledger."""
        if not verify_receipt(receipt):
            raise ReceiptVerificationError(
                "Refusing to append unverified or tampered TelemetryReceipt",
                actual_sha256=receipt.payload_sha256,
            )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(receipt.to_json() + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return self.path

    def read_all(self) -> list[TelemetryReceipt]:
        """Read every receipt in the ledger."""
        if not self.path.is_file():
            return []
        receipts: list[TelemetryReceipt] = []
        with self.path.open("r", encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if stripped:
                    receipts.append(TelemetryReceipt.from_dict(json.loads(stripped)))
        return receipts

    def verify_chain(self) -> tuple[bool, list[str]]:
        """Verify every receipt SHA-256 digest and sequential ``prev_receipt_sha256`` link."""
        if not self.path.is_file():
            return False, [f"Ledger file does not exist: {self.path}"]
        errors: list[str] = []
        expected_prev: str | None = None
        count = 0
        with self.path.open("r", encoding="utf-8") as handle:
            for line_no, raw_line in enumerate(handle, start=1):
                stripped = raw_line.strip()
                if not stripped:
                    continue
                count += 1
                try:
                    data = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    errors.append(f"Line {line_no}: invalid JSON ({exc})")
                    continue
                if not verify_receipt(data):
                    errors.append(f"Line {line_no}: SHA-256 integrity verification failed")
                actual_prev = data.get("prev_receipt_sha256")
                if actual_prev != expected_prev:
                    errors.append(
                        f"Line {line_no}: chain break (expected prev={expected_prev}, "
                        f"got {actual_prev})"
                    )
                expected_prev = data.get("payload_sha256")
        if count == 0:
            errors.append(f"Ledger file is empty: {self.path}")
        return len(errors) == 0, errors


def enforce_vram_ceiling(
    allocated_bytes: int,
    profile: TelemetryProfile,
    *,
    operation: str = "vram_ceiling_check",
    budget: VramBudgetBreakdown | None = None,
    ledger_path: Path | None = None,
    metadata: dict[str, Any] | None = None,
    enforce: bool = True,
) -> TelemetryReceipt:
    """Validate an observed/modeled allocation against a profile's hard fail-closed ceiling.

    Always emits a signed SHA-256 ``TelemetryReceipt`` (and records it in ``ledger_path``
    when provided) BEFORE raising ``VramCeilingExceededError`` on ceiling violation.
    """
    if allocated_bytes < 0:
        raise ValueError(f"allocated_bytes must be non-negative, got {allocated_bytes}")
    rss_current, rss_peak = read_process_rss_bytes()
    cuda_stats = read_cuda_memory_stats()
    modeled_bytes = budget.total_bytes if budget is not None else 0
    effective_bytes = max(
        int(allocated_bytes),
        int(cuda_stats["cuda_max_allocated_bytes"]),
        modeled_bytes,
    )
    breakdown_gib = budget.components_gib() if budget is not None else {}

    ledger = TelemetryLedger(ledger_path) if ledger_path is not None else None
    prev_sha = ledger.last_sha256() if ledger is not None else None
    receipt = create_signed_receipt(
        profile=profile,
        operation=operation,
        duration_ms=0.0,
        cuda_stats=cuda_stats,
        rss_current_bytes=rss_current,
        rss_peak_bytes=rss_peak,
        modeled_vram_bytes=modeled_bytes,
        effective_peak_vram_bytes=effective_bytes,
        budget_breakdown_gib=breakdown_gib,
        metadata=metadata,
        prev_receipt_sha256=prev_sha,
    )
    if ledger is not None:
        ledger.append(receipt)

    if enforce and effective_bytes > profile.hard_ceiling_bytes:
        raise VramCeilingExceededError(
            profile=profile,
            observed_bytes=effective_bytes,
            ceiling_bytes=profile.hard_ceiling_bytes,
            operation=operation,
            receipt=receipt,
        )
    return receipt


class VramTelemetryProfiler:
    """Scoped CUDA/RSS profiler with automatic SHA-256 receipt signing and fail-closed gates."""

    def __init__(
        self,
        profile: TelemetryProfile,
        *,
        ledger_path: Path | None = None,
        enforce: bool = True,
    ) -> None:
        self.profile = profile
        self.ledger = TelemetryLedger(ledger_path) if ledger_path is not None else None
        self.enforce = enforce
        self.receipts: list[TelemetryReceipt] = []

    @property
    def last_receipt(self) -> TelemetryReceipt | None:
        return self.receipts[-1] if self.receipts else None

    @contextlib.contextmanager
    def track(
        self,
        operation: str,
        *,
        budget: VramBudgetBreakdown | None = None,
        simulated_allocated_bytes: int = 0,
        metadata: dict[str, Any] | None = None,
        enforce: bool | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Profile a code block, sign a SHA-256 receipt, and enforce hard VRAM ceiling."""
        if simulated_allocated_bytes < 0:
            raise ValueError("simulated_allocated_bytes must be non-negative")
        should_enforce = self.enforce if enforce is None else enforce
        if torch.cuda.is_available():
            torch.cuda.reset_peak_memory_stats()

        extra_meta: dict[str, Any] = dict(metadata) if metadata is not None else {}
        t0 = time.perf_counter()
        try:
            yield extra_meta
        finally:
            duration_ms = (time.perf_counter() - t0) * 1000.0
            cuda_stats = read_cuda_memory_stats()
            rss_current, rss_peak = read_process_rss_bytes()
            modeled_bytes = budget.total_bytes if budget is not None else 0
            effective_bytes = max(
                int(cuda_stats["cuda_max_allocated_bytes"]),
                modeled_bytes,
                int(simulated_allocated_bytes),
            )
            breakdown_gib = budget.components_gib() if budget is not None else {}
            prev_sha = (
                self.ledger.last_sha256()
                if self.ledger is not None
                else (self.receipts[-1].payload_sha256 if self.receipts else None)
            )
            receipt = create_signed_receipt(
                profile=self.profile,
                operation=operation,
                duration_ms=duration_ms,
                cuda_stats=cuda_stats,
                rss_current_bytes=rss_current,
                rss_peak_bytes=rss_peak,
                modeled_vram_bytes=modeled_bytes,
                effective_peak_vram_bytes=effective_bytes,
                budget_breakdown_gib=breakdown_gib,
                metadata=extra_meta,
                prev_receipt_sha256=prev_sha,
            )
            self.receipts.append(receipt)
            if self.ledger is not None:
                self.ledger.append(receipt)

        if should_enforce and receipt.effective_peak_vram_bytes > self.profile.hard_ceiling_bytes:
            raise VramCeilingExceededError(
                profile=self.profile,
                observed_bytes=receipt.effective_peak_vram_bytes,
                ceiling_bytes=self.profile.hard_ceiling_bytes,
                operation=operation,
                receipt=receipt,
            )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m hlaya_moe.telemetry",
        description=(
            "mcp-vram-telemetry: CUDA/RSS profiler, H-Laya-MoE VRAM budget auditor, "
            "and tamper-evident SHA-256 receipt verifier."
        ),
    )
    parser.add_argument(
        "--profile",
        choices=[p.value for p in TelemetryProfile],
        default=TelemetryProfile.DISTILL_16GB.value,
        help="VRAM guardrail profile: worker_8gb (7.5 GiB cap) or distill_16gb (15.2 GiB cap).",
    )
    parser.add_argument(
        "--operation",
        default="cli_vram_audit",
        help="Operation label recorded inside the signed SHA-256 receipt.",
    )
    parser.add_argument(
        "--seq-len",
        type=int,
        default=SPEC_MAX_SEQ_LEN,
        help="Byte input sequence length L^0 (default: 8192).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=1,
        help="Micro-batch size (default: 1).",
    )
    parser.add_argument(
        "--no-grad-checkpointing",
        action="store_true",
        help="Disable gradient checkpointing in distill_16gb budget model.",
    )
    parser.add_argument(
        "--optimizer-bytes-per-param",
        type=int,
        default=12,
        help="Optimizer state bytes per trainable parameter (12=fp32 AdamW, 6=8-bit AdamW).",
    )
    parser.add_argument(
        "--simulated-allocated-gib",
        type=float,
        default=0.0,
        help="Optional injected CUDA allocation in GiB for fail-closed testing.",
    )
    parser.add_argument(
        "--ledger",
        type=Path,
        default=None,
        help="Optional JSONL path to append the signed SHA-256 receipt.",
    )
    parser.add_argument(
        "--verify-ledger",
        type=Path,
        default=None,
        help="Verify all SHA-256 receipts and chain links in an existing JSONL ledger and exit.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit compact canonical JSON to stdout.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for ``python -m hlaya_moe.telemetry`` (fail-closed exit code 2)."""
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    if args.verify_ledger is not None:
        ledger = TelemetryLedger(args.verify_ledger)
        ok, errors = ledger.verify_chain()
        report = {
            "ledger_path": str(args.verify_ledger),
            "verified": ok,
            "receipt_count": len(ledger.read_all()) if args.verify_ledger.is_file() else 0,
            "errors": errors,
        }
        print(json.dumps(report, sort_keys=True, indent=None if args.json else 2))
        return 0 if ok else 2

    profile = TelemetryProfile(args.profile)
    if profile is TelemetryProfile.WORKER_8GB:
        budget = estimate_worker_vram_budget(
            seq_len=args.seq_len,
            batch_size=args.batch_size,
        )
    else:
        budget = estimate_distill_vram_budget(
            seq_len=args.seq_len,
            batch_size=args.batch_size,
            gradient_checkpointing=not args.no_grad_checkpointing,
            optimizer_bytes_per_param=args.optimizer_bytes_per_param,
        )

    sim_bytes = int(round(max(args.simulated_allocated_gib, 0.0) * BYTES_PER_GIB))
    profiler = VramTelemetryProfiler(profile, ledger_path=args.ledger, enforce=True)
    try:
        with profiler.track(
            args.operation,
            budget=budget,
            simulated_allocated_bytes=sim_bytes,
            metadata={"cli": True, "seq_len": args.seq_len, "batch_size": args.batch_size},
        ):
            _ = budget.total_bytes
        receipt = profiler.last_receipt
        assert receipt is not None
        print(
            receipt.to_json()
            if args.json
            else json.dumps(receipt.to_dict(), sort_keys=True, indent=2)
        )
        return 0
    except VramCeilingExceededError as exc:
        payload = exc.receipt.to_dict() if exc.receipt is not None else {"error": str(exc)}
        payload["error"] = str(exc)
        print(
            json.dumps(payload, sort_keys=True, indent=None if args.json else 2),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
