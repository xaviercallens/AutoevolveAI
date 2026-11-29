"""DiLoCo-QLoRA Federated Trainer with INT8 Pseudo-Gradients & BOINC Receipts.

Implements Spec Section 4.3 and Workflow 3:
- Local inner loop ``H = 500`` configurable AdamW steps over trainable QLoRA
  adapters (and optional H-Net Dynamic Chunking routers) while keeping the
  shared NF4 7B backbone strictly frozen.
- Symmetric ``INT8`` pseudo-gradient quantization (``q in [-127, 127]``,
  zero-point 0, per-tensor ``absmax / 127.0`` scale) with SHA-256 payload
  integrity verification.
- Outer Nesterov momentum optimizer (``mu = 0.9``, ``lr_outer = 0.7``):
  ``v_{t+1} = mu * v_t + g_bar``, ``g_nesterov = g_bar + mu * v_{t+1}``,
  ``theta_{t+1} = theta_t - lr_outer * g_nesterov``.
- Tamper-evident SHA-256 BOINC-compatible compute receipts (RFC 9562 UUIDv7,
  Cobblestone credit accounting, XML export, and hash-chained JSONL ledger
  strictly under ``/mnt/data/xdev-cache/autoevolve_offload/hlaya_moe/benchmarks/``).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import math
import os
import struct
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import numpy as np
import torch
import torch.nn as nn
from torch import Tensor

from hlaya_moe.curation import generate_uuidv7, is_valid_uuidv7
from hlaya_moe.hnet.dynamic_chunking import DynamicChunkingStage
from hlaya_moe.moe_pools.qlora_pools import (
    SPEC_WORKER_CERTIFIED_TOTAL_GIB,
    SPEC_WORKER_HARD_CAP_GIB,
    FederatedQLoRAMoEPoolRegistry,
)
from hlaya_moe.orchestrator.openlaya import MoEPoolId
from hlaya_moe.telemetry import (
    DEFAULT_BENCHMARKS_DIR,
    TelemetryProfile,
    VramCeilingExceededError,
    compute_payload_sha256,
    read_cuda_memory_stats,
)

# Canonical DiLoCo-QLoRA hyperparameters (Spec Section 4.3).
SPEC_DILOCO_INNER_STEPS: int = 500
SPEC_DILOCO_OUTER_LR: float = 0.7
SPEC_DILOCO_OUTER_MOMENTUM: float = 0.9
INT8_QMAX: int = 127

# BOINC Cobblestone definition: 1 Cobblestone = 8.64e11 FLOPs (1/200 day at 1 GFLOP/s).
BOINC_COBBLESTONE_FLOPS: float = 8.64e11
BOINC_PROJECT_URL: str = "https://hivemind.autoevolve.ai/hlaya-moe"
BOINC_RECEIPT_SCHEMA_VERSION: str = "1.0.0"
DEFAULT_BOINC_LEDGER_PATH: Path = DEFAULT_BENCHMARKS_DIR / "diloco_boinc_receipts.jsonl"


class DiLoCoError(ValueError):
    """Raised on invalid DiLoCo configuration, quantization integrity failure, or shape mismatch."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class BoincReceiptVerificationError(ValueError):
    """Raised when a BOINC compute receipt or hash chain fails SHA-256 verification."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class Int8QuantStats:
    """Error and bandwidth statistics for symmetric INT8 pseudo-gradient quantization."""

    max_abs_error: float
    theoretical_max_error: float
    rmse: float
    nrmse: float
    cosine_similarity: float
    quantized_bytes: int
    fp32_bytes: int
    compression_ratio: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_abs_error": round(self.max_abs_error, 8),
            "theoretical_max_error": round(self.theoretical_max_error, 8),
            "rmse": round(self.rmse, 8),
            "nrmse": round(self.nrmse, 8),
            "cosine_similarity": round(self.cosine_similarity, 8),
            "quantized_bytes": self.quantized_bytes,
            "fp32_bytes": self.fp32_bytes,
            "compression_ratio": round(self.compression_ratio, 4),
        }


@dataclass(frozen=True)
class QuantizedInt8Tensor:
    """Symmetric INT8 quantized tensor (``q in [-127, 127]``, zero-point 0, fp32 scale)."""

    name: str
    shape: tuple[int, ...]
    scale: float
    quantized: Tensor  # dtype=torch.int8 on CPU
    sha256_digest: str

    def __post_init__(self) -> None:
        if self.quantized.dtype is not torch.int8:
            raise DiLoCoError(
                f"QuantizedInt8Tensor '{self.name}' must have dtype int8, "
                f"got {self.quantized.dtype}"
            )
        if tuple(self.quantized.shape) != self.shape:
            raise DiLoCoError(
                f"QuantizedInt8Tensor '{self.name}' shape {tuple(self.quantized.shape)} "
                f"!= declared {self.shape}"
            )
        if not math.isfinite(self.scale) or self.scale <= 0.0:
            raise DiLoCoError(
                f"QuantizedInt8Tensor '{self.name}' scale must be finite and positive, "
                f"got {self.scale}"
            )
        min_val = int(self.quantized.min().item()) if self.quantized.numel() > 0 else 0
        if min_val < -INT8_QMAX:
            raise DiLoCoError(
                f"Symmetric INT8 requires values in [-127, 127], found {min_val} in '{self.name}'"
            )

    @property
    def numel(self) -> int:
        return int(self.quantized.numel())

    @property
    def quantized_bytes(self) -> int:
        # 1 byte per element + 4-byte float32 scale.
        return self.numel + 4

    @property
    def fp32_bytes(self) -> int:
        return self.numel * 4

    def to_bytes(self) -> bytes:
        """Deterministic binary serialization: name, shape, float32 BE scale, raw int8 payload."""
        name_bytes = self.name.encode("utf-8")
        parts: list[bytes] = [
            struct.pack(">HH", len(name_bytes), len(self.shape)),
            name_bytes,
            struct.pack(f">{len(self.shape)}I", *self.shape),
            struct.pack(">f", float(self.scale)),
            self.quantized.detach().cpu().contiguous().numpy().tobytes(),
        ]
        return b"".join(parts)

    def verify_integrity(self) -> bool:
        expected = hashlib.sha256(self.to_bytes()).hexdigest()
        return hmac.compare_digest(self.sha256_digest, expected)

    def dequantize(
        self,
        *,
        dtype: torch.dtype = torch.float32,
        device: torch.device | str | None = None,
    ) -> Tensor:
        return dequantize_tensor_int8_symmetric(self, dtype=dtype, device=device)

    @classmethod
    def from_bytes(cls, raw: bytes) -> QuantizedInt8Tensor:
        if len(raw) < 4:
            raise DiLoCoError("Truncated QuantizedInt8Tensor payload")
        name_len, ndim = struct.unpack(">HH", raw[:4])
        cursor = 4
        if len(raw) < cursor + name_len + ndim * 4 + 4:
            raise DiLoCoError("Truncated QuantizedInt8Tensor header")
        name = raw[cursor : cursor + name_len].decode("utf-8")
        cursor += name_len
        shape = struct.unpack(f">{ndim}I", raw[cursor : cursor + ndim * 4])
        cursor += ndim * 4
        (scale,) = struct.unpack(">f", raw[cursor : cursor + 4])
        cursor += 4
        numel = 1
        for dim in shape:
            numel *= dim
        payload = raw[cursor : cursor + numel]
        if len(payload) != numel or cursor + numel != len(raw):
            raise DiLoCoError(
                f"QuantizedInt8Tensor '{name}' payload length mismatch: "
                f"expected {numel}, got {len(raw) - cursor}"
            )
        arr = np.frombuffer(payload, dtype=np.int8).copy().reshape(shape)
        tensor = torch.from_numpy(arr)
        digest = hashlib.sha256(raw).hexdigest()
        return cls(
            name=name,
            shape=shape,
            scale=float(scale),
            quantized=tensor,
            sha256_digest=digest,
        )


def quantize_tensor_int8_symmetric(
    name: str,
    tensor: Tensor,
) -> tuple[QuantizedInt8Tensor, Int8QuantStats]:
    """Quantize a float pseudo-gradient tensor symmetrically to ``int8`` in ``[-127, 127]``."""
    src = tensor.detach().cpu().float().contiguous()
    if not torch.isfinite(src).all():
        raise DiLoCoError(f"Non-finite values in pseudo-gradient tensor '{name}'")

    absmax = float(src.abs().max().item()) if src.numel() > 0 else 0.0
    scale = 1.0 if absmax == 0.0 else absmax / float(INT8_QMAX)
    # Round half-to-even in float32 and clamp strictly to symmetric [-127, +127].
    if absmax == 0.0:
        q = torch.zeros(src.shape, dtype=torch.int8)
    else:
        q = torch.clamp(torch.round(src / scale), -INT8_QMAX, INT8_QMAX).to(dtype=torch.int8)

    # Canonical float32 round-trip for scale so serialization matches exact dequantization.
    scale_f32 = float(struct.unpack(">f", struct.pack(">f", scale))[0])
    if scale_f32 <= 0.0:
        scale_f32 = 1e-30

    temp_obj = QuantizedInt8Tensor(
        name=name,
        shape=tuple(int(d) for d in src.shape),
        scale=scale_f32,
        quantized=q,
        sha256_digest="0" * 64,
    )
    digest = hashlib.sha256(temp_obj.to_bytes()).hexdigest()
    q_tensor = QuantizedInt8Tensor(
        name=temp_obj.name,
        shape=temp_obj.shape,
        scale=temp_obj.scale,
        quantized=temp_obj.quantized,
        sha256_digest=digest,
    )

    recon = q.float() * scale_f32
    diff = src - recon
    max_abs_err = float(diff.abs().max().item()) if src.numel() > 0 else 0.0
    sq_err = float((diff * diff).sum().item())
    sq_src = float((src * src).sum().item())
    sq_rec = float((recon * recon).sum().item())
    rmse = math.sqrt(sq_err / max(src.numel(), 1))
    nrmse = math.sqrt(sq_err / sq_src) if sq_src > 0.0 else 0.0
    if sq_src > 0.0 and sq_rec > 0.0:
        dot = float((src * recon).sum().item())
        cos_sim = dot / math.sqrt(sq_src * sq_rec)
    else:
        cos_sim = 1.0

    stats = Int8QuantStats(
        max_abs_error=max_abs_err,
        theoretical_max_error=(0.5 * scale_f32) if absmax > 0.0 else 0.0,
        rmse=rmse,
        nrmse=nrmse,
        cosine_similarity=cos_sim,
        quantized_bytes=q_tensor.quantized_bytes,
        fp32_bytes=q_tensor.fp32_bytes,
        compression_ratio=(
            float(q_tensor.fp32_bytes) / float(max(q_tensor.quantized_bytes, 1))
        ),
    )
    return q_tensor, stats


def dequantize_tensor_int8_symmetric(
    q_tensor: QuantizedInt8Tensor,
    *,
    dtype: torch.dtype = torch.float32,
    device: torch.device | str | None = None,
) -> Tensor:
    """Reconstruct float pseudo-gradient tensor from a symmetric INT8 payload."""
    out = q_tensor.quantized.to(dtype=torch.float32) * float(q_tensor.scale)
    if device is not None:
        out = out.to(device=device)
    return out.to(dtype=dtype)


def compute_named_params_sha256(named_params: Mapping[str, Tensor]) -> str:
    """Compute a deterministic SHA-256 fingerprint over sorted named tensors."""
    hasher = hashlib.sha256()
    for name in sorted(named_params):
        tensor = named_params[name].detach().cpu().float().contiguous()
        hasher.update(name.encode("utf-8"))
        hasher.update(struct.pack(f">{tensor.ndim}I", *tensor.shape))
        hasher.update(tensor.numpy().tobytes())
    return hasher.hexdigest()


@dataclass(frozen=True)
class QuantizedPseudoGradient:
    """Worker-emitted INT8 symmetric pseudo-gradient packet for DiLoCo outer sync."""

    worker_id: str
    pool_id: MoEPoolId
    outer_round: int
    inner_steps_completed: int
    tensors: dict[str, QuantizedInt8Tensor]
    quant_stats: dict[str, Int8QuantStats]
    mean_inner_loss: float
    final_inner_loss: float
    total_quantized_bytes: int
    total_fp32_bytes: int
    payload_sha256: str

    @property
    def compression_ratio(self) -> float:
        return float(self.total_fp32_bytes) / float(max(self.total_quantized_bytes, 1))

    @property
    def mean_cosine_similarity(self) -> float:
        if not self.quant_stats:
            return 1.0
        return sum(s.cosine_similarity for s in self.quant_stats.values()) / len(self.quant_stats)

    def compute_canonical_sha256(self) -> str:
        hasher = hashlib.sha256()
        meta = {
            "worker_id": self.worker_id,
            "pool_id": self.pool_id.value,
            "outer_round": self.outer_round,
            "inner_steps_completed": self.inner_steps_completed,
            "tensor_names": sorted(self.tensors.keys()),
        }
        hasher.update(json.dumps(meta, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        for name in sorted(self.tensors):
            hasher.update(self.tensors[name].to_bytes())
        return hasher.hexdigest()

    def verify_integrity(self) -> bool:
        if not all(t.verify_integrity() for t in self.tensors.values()):
            return False
        return hmac.compare_digest(self.payload_sha256, self.compute_canonical_sha256())

    def dequantize_all(
        self,
        *,
        dtype: torch.dtype = torch.float32,
        device: torch.device | str | None = None,
    ) -> dict[str, Tensor]:
        return {
            name: qt.dequantize(dtype=dtype, device=device)
            for name, qt in self.tensors.items()
        }

    @classmethod
    def from_pseudo_gradients(
        cls,
        *,
        worker_id: str,
        pool_id: MoEPoolId,
        outer_round: int,
        inner_steps_completed: int,
        pseudo_grads: Mapping[str, Tensor],
        mean_inner_loss: float,
        final_inner_loss: float,
    ) -> QuantizedPseudoGradient:
        if not pseudo_grads:
            raise DiLoCoError("pseudo_grads must contain at least one parameter tensor")
        q_map: dict[str, QuantizedInt8Tensor] = {}
        stats_map: dict[str, Int8QuantStats] = {}
        q_bytes = 0
        f_bytes = 0
        for name in sorted(pseudo_grads):
            qt, st = quantize_tensor_int8_symmetric(name, pseudo_grads[name])
            q_map[name] = qt
            stats_map[name] = st
            q_bytes += qt.quantized_bytes
            f_bytes += qt.fp32_bytes

        draft = cls(
            worker_id=worker_id,
            pool_id=pool_id,
            outer_round=outer_round,
            inner_steps_completed=inner_steps_completed,
            tensors=q_map,
            quant_stats=stats_map,
            mean_inner_loss=float(mean_inner_loss),
            final_inner_loss=float(final_inner_loss),
            total_quantized_bytes=q_bytes,
            total_fp32_bytes=f_bytes,
            payload_sha256="0" * 64,
        )
        digest = draft.compute_canonical_sha256()
        return cls(
            worker_id=draft.worker_id,
            pool_id=draft.pool_id,
            outer_round=draft.outer_round,
            inner_steps_completed=draft.inner_steps_completed,
            tensors=draft.tensors,
            quant_stats=draft.quant_stats,
            mean_inner_loss=draft.mean_inner_loss,
            final_inner_loss=draft.final_inner_loss,
            total_quantized_bytes=draft.total_quantized_bytes,
            total_fp32_bytes=draft.total_fp32_bytes,
            payload_sha256=digest,
        )


@dataclass(frozen=True)
class BoincComputeReceipt:
    """SHA-256 signed BOINC-compatible compute receipt for verifiable worker credits."""

    schema_version: str
    receipt_id: str
    timestamp_utc: str
    project_url: str
    workunit_name: str
    result_name: str
    worker_id: str
    pool_id: str
    outer_round: int
    inner_steps: int
    samples_processed: int
    bytes_processed: int
    estimated_fpops: float
    cobblestone_credits: float
    wall_time_sec: float
    peak_vram_gib: float
    base_weights_sha256: str
    pseudo_gradient_sha256: str
    mean_inner_loss: float
    final_inner_loss: float
    quantization_compression_ratio: float
    prev_receipt_sha256: str | None
    payload_sha256: str

    def unsigned_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "timestamp_utc": self.timestamp_utc,
            "project_url": self.project_url,
            "workunit_name": self.workunit_name,
            "result_name": self.result_name,
            "worker_id": self.worker_id,
            "pool_id": self.pool_id,
            "outer_round": self.outer_round,
            "inner_steps": self.inner_steps,
            "samples_processed": self.samples_processed,
            "bytes_processed": self.bytes_processed,
            "estimated_fpops": self.estimated_fpops,
            "cobblestone_credits": self.cobblestone_credits,
            "wall_time_sec": self.wall_time_sec,
            "peak_vram_gib": self.peak_vram_gib,
            "base_weights_sha256": self.base_weights_sha256,
            "pseudo_gradient_sha256": self.pseudo_gradient_sha256,
            "mean_inner_loss": self.mean_inner_loss,
            "final_inner_loss": self.final_inner_loss,
            "quantization_compression_ratio": self.quantization_compression_ratio,
            "prev_receipt_sha256": self.prev_receipt_sha256,
        }

    def to_dict(self) -> dict[str, Any]:
        data = self.unsigned_payload()
        data["payload_sha256"] = self.payload_sha256
        return data

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    def verify(self) -> bool:
        return verify_boinc_receipt(self)

    def to_boinc_xml(self) -> str:
        """Render a BOINC-compatible ``<workunit_receipt>`` XML credit attestation."""
        return (
            "<workunit_receipt>\n"
            f"  <project_url>{xml_escape(self.project_url)}</project_url>\n"
            f"  <receipt_id>{xml_escape(self.receipt_id)}</receipt_id>\n"
            f"  <wu_name>{xml_escape(self.workunit_name)}</wu_name>\n"
            f"  <result_name>{xml_escape(self.result_name)}</result_name>\n"
            f"  <worker_id>{xml_escape(self.worker_id)}</worker_id>\n"
            f"  <moe_pool>{xml_escape(self.pool_id)}</moe_pool>\n"
            f"  <outer_round>{self.outer_round}</outer_round>\n"
            f"  <inner_steps>{self.inner_steps}</inner_steps>\n"
            f"  <fpops_cumulative>{self.estimated_fpops:.6e}</fpops_cumulative>\n"
            f"  <claimed_credit>{self.cobblestone_credits:.9f}</claimed_credit>\n"
            f"  <elapsed_time>{self.wall_time_sec:.6f}</elapsed_time>\n"
            f"  <peak_vram_gib>{self.peak_vram_gib:.4f}</peak_vram_gib>\n"
            f"  <base_weights_sha256>{self.base_weights_sha256}</base_weights_sha256>\n"
            f"  <pseudo_grad_sha256>{self.pseudo_gradient_sha256}</pseudo_grad_sha256>\n"
            f"  <sha256_signature>{self.payload_sha256}</sha256_signature>\n"
            "</workunit_receipt>"
        )

    @classmethod
    def create_signed(
        cls,
        *,
        worker_id: str,
        pool_id: MoEPoolId,
        outer_round: int,
        inner_steps: int,
        samples_processed: int,
        bytes_processed: int,
        estimated_fpops: float,
        wall_time_sec: float,
        peak_vram_gib: float,
        base_weights_sha256: str,
        pseudo_gradient_sha256: str,
        mean_inner_loss: float,
        final_inner_loss: float,
        quantization_compression_ratio: float,
        prev_receipt_sha256: str | None = None,
        timestamp_utc: str | None = None,
    ) -> BoincComputeReceipt:
        receipt_id = generate_uuidv7()
        ts = timestamp_utc if timestamp_utc is not None else dt.datetime.now(dt.UTC).isoformat()
        fpops_rounded = round(float(max(estimated_fpops, 1.0)), 4)
        credits = round(fpops_rounded / BOINC_COBBLESTONE_FLOPS, 9)
        pool_slug = pool_id.value.lower().replace("-", "_")
        wu_name = f"hlaya_{pool_slug}_r{outer_round:04d}_h{inner_steps}"
        res_name = f"{wu_name}_{worker_id}_{receipt_id[:8]}"

        unsigned: dict[str, Any] = {
            "schema_version": BOINC_RECEIPT_SCHEMA_VERSION,
            "receipt_id": receipt_id,
            "timestamp_utc": ts,
            "project_url": BOINC_PROJECT_URL,
            "workunit_name": wu_name,
            "result_name": res_name,
            "worker_id": worker_id,
            "pool_id": pool_id.value,
            "outer_round": int(outer_round),
            "inner_steps": int(inner_steps),
            "samples_processed": int(samples_processed),
            "bytes_processed": int(bytes_processed),
            "estimated_fpops": fpops_rounded,
            "cobblestone_credits": credits,
            "wall_time_sec": round(float(max(wall_time_sec, 0.0)), 6),
            "peak_vram_gib": round(float(peak_vram_gib), 6),
            "base_weights_sha256": base_weights_sha256,
            "pseudo_gradient_sha256": pseudo_gradient_sha256,
            "mean_inner_loss": round(float(mean_inner_loss), 8),
            "final_inner_loss": round(float(final_inner_loss), 8),
            "quantization_compression_ratio": round(float(quantization_compression_ratio), 4),
            "prev_receipt_sha256": prev_receipt_sha256,
        }
        digest = compute_payload_sha256(unsigned)
        unsigned["payload_sha256"] = digest
        return cls.from_dict(unsigned)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BoincComputeReceipt:
        return cls(
            schema_version=str(data["schema_version"]),
            receipt_id=str(data["receipt_id"]),
            timestamp_utc=str(data["timestamp_utc"]),
            project_url=str(data["project_url"]),
            workunit_name=str(data["workunit_name"]),
            result_name=str(data["result_name"]),
            worker_id=str(data["worker_id"]),
            pool_id=str(data["pool_id"]),
            outer_round=int(data["outer_round"]),
            inner_steps=int(data["inner_steps"]),
            samples_processed=int(data["samples_processed"]),
            bytes_processed=int(data["bytes_processed"]),
            estimated_fpops=float(data["estimated_fpops"]),
            cobblestone_credits=float(data["cobblestone_credits"]),
            wall_time_sec=float(data["wall_time_sec"]),
            peak_vram_gib=float(data["peak_vram_gib"]),
            base_weights_sha256=str(data["base_weights_sha256"]),
            pseudo_gradient_sha256=str(data["pseudo_gradient_sha256"]),
            mean_inner_loss=float(data["mean_inner_loss"]),
            final_inner_loss=float(data["final_inner_loss"]),
            quantization_compression_ratio=float(data["quantization_compression_ratio"]),
            prev_receipt_sha256=(
                None
                if data.get("prev_receipt_sha256") is None
                else str(data["prev_receipt_sha256"])
            ),
            payload_sha256=str(data["payload_sha256"]),
        )


def verify_boinc_receipt(receipt_or_dict: BoincComputeReceipt | Mapping[str, Any]) -> bool:
    """Verify SHA-256 signature, UUIDv7 ID, and BOINC Cobblestone accounting."""
    if isinstance(receipt_or_dict, BoincComputeReceipt):
        raw = receipt_or_dict.to_dict()
    elif isinstance(receipt_or_dict, Mapping):
        raw = dict(receipt_or_dict)
    else:
        return False

    recorded = raw.get("payload_sha256")
    if not isinstance(recorded, str) or len(recorded) != 64:
        return False
    if not is_valid_uuidv7(str(raw.get("receipt_id", ""))):
        return False

    for sha_key in ("base_weights_sha256", "pseudo_gradient_sha256"):
        val = raw.get(sha_key)
        if not isinstance(val, str) or len(val) != 64:
            return False

    unsigned = {k: v for k, v in raw.items() if k != "payload_sha256"}
    try:
        recomputed = compute_payload_sha256(unsigned)
    except (TypeError, ValueError):
        return False
    if not hmac.compare_digest(recorded, recomputed):
        return False

    try:
        fpops = float(raw["estimated_fpops"])
        credits = float(raw["cobblestone_credits"])
        expected_credits = round(fpops / BOINC_COBBLESTONE_FLOPS, 9)
        if fpops <= 0.0 or abs(credits - expected_credits) > 1e-8:
            return False
        if int(raw["inner_steps"]) <= 0:
            return False
        if float(raw["peak_vram_gib"]) > SPEC_WORKER_HARD_CAP_GIB:
            return False
    except (KeyError, TypeError, ValueError):
        return False

    return True


class BoincReceiptLedger:
    """Append-only hash-chained JSONL ledger for BOINC-compatible DiLoCo receipts."""

    def __init__(self, path: Path = DEFAULT_BOINC_LEDGER_PATH) -> None:
        self.path = Path(path)

    def last_sha256(self) -> str | None:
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

    def append(self, receipt: BoincComputeReceipt) -> Path:
        if not verify_boinc_receipt(receipt):
            raise BoincReceiptVerificationError(
                "Refusing to append unverified or tampered BoincComputeReceipt"
            )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(receipt.to_json() + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return self.path

    def read_all(self) -> list[BoincComputeReceipt]:
        if not self.path.is_file():
            return []
        receipts: list[BoincComputeReceipt] = []
        with self.path.open("r", encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if stripped:
                    receipts.append(BoincComputeReceipt.from_dict(json.loads(stripped)))
        return receipts

    def verify_chain(self) -> tuple[bool, list[str]]:
        if not self.path.is_file():
            return False, [f"BOINC ledger file does not exist: {self.path}"]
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
                if not verify_boinc_receipt(data):
                    errors.append(f"Line {line_no}: BOINC receipt SHA-256 verification failed")
                actual_prev = data.get("prev_receipt_sha256")
                if actual_prev != expected_prev:
                    errors.append(
                        f"Line {line_no}: hash chain break "
                        f"(expected prev={expected_prev}, got {actual_prev})"
                    )
                expected_prev = data.get("payload_sha256")
        if count == 0:
            errors.append(f"BOINC ledger file is empty: {self.path}")
        return len(errors) == 0, errors

    def total_cobblestones(self) -> float:
        return round(sum(r.cobblestone_credits for r in self.read_all()), 9)


@dataclass(frozen=True)
class DiLoCoConfig:
    """Configuration for the DiLoCo-QLoRA federated trainer (Spec Section 4.3)."""

    inner_steps: int = SPEC_DILOCO_INNER_STEPS  # H = 500
    inner_lr: float = 1e-3
    inner_weight_decay: float = 0.01
    inner_grad_clip: float = 1.0
    outer_lr: float = SPEC_DILOCO_OUTER_LR  # lr_outer = 0.7
    outer_momentum: float = SPEC_DILOCO_OUTER_MOMENTUM  # mu = 0.9
    outer_nesterov: bool = True
    quantize_pseudo_grad_int8: bool = True
    include_dc_router_params: bool = True
    vram_enforce: bool = True
    modeled_worker_vram_gib: float = SPEC_WORKER_CERTIFIED_TOTAL_GIB
    receipt_ledger_path: Path | None = None

    def __post_init__(self) -> None:
        if self.inner_steps <= 0:
            raise DiLoCoError(f"inner_steps H must be positive, got {self.inner_steps}")
        if self.inner_lr <= 0.0:
            raise DiLoCoError(f"inner_lr must be positive, got {self.inner_lr}")
        if self.inner_weight_decay < 0.0:
            raise DiLoCoError(f"inner_weight_decay must be >= 0, got {self.inner_weight_decay}")
        if self.inner_grad_clip <= 0.0:
            raise DiLoCoError(f"inner_grad_clip must be positive, got {self.inner_grad_clip}")
        if self.outer_lr <= 0.0:
            raise DiLoCoError(f"outer_lr must be positive, got {self.outer_lr}")
        if not (0.0 <= self.outer_momentum < 1.0):
            raise DiLoCoError(
                f"outer_momentum mu must be in [0, 1), got {self.outer_momentum}"
            )
        if self.outer_nesterov and self.outer_momentum == 0.0:
            raise DiLoCoError("Nesterov outer momentum requires outer_momentum > 0")
        if self.modeled_worker_vram_gib <= 0.0:
            raise DiLoCoError(
                f"modeled_worker_vram_gib must be positive, got {self.modeled_worker_vram_gib}"
            )


@dataclass(frozen=True)
class OuterStepMetrics:
    """Telemetry returned after one DiLoCo Nesterov outer synchronization step."""

    outer_step: int
    num_workers: int
    outer_lr: float
    outer_momentum: float
    nesterov: bool
    pseudo_grad_l2_norm: float
    update_l2_norm: float
    total_quantized_bytes: int
    total_fp32_bytes: int
    mean_compression_ratio: float
    global_weights_sha256: str


@dataclass(frozen=True)
class DiLoCoRoundResult:
    """Complete record of one federated DiLoCo-QLoRA round across workers."""

    outer_round: int
    pool_id: MoEPoolId
    inner_steps: int
    worker_pseudo_grads: tuple[QuantizedPseudoGradient, ...]
    worker_receipts: tuple[BoincComputeReceipt, ...]
    outer_metrics: OuterStepMetrics
    backbone_digest_before: str
    backbone_digest_after: str
    backbone_remains_frozen: bool
    mean_worker_loss: float
    total_cobblestones_awarded: float
    metadata: dict[str, Any] = field(default_factory=dict)


class DiLoCoOuterOptimizer:
    """Outer Nesterov SGD optimizer consuming INT8 quantized worker pseudo-gradients.

    Exact update matching PyTorch ``SGD(lr=0.7, momentum=0.9, nesterov=True)``:
    - ``v_{t+1} = mu * v_t + g_bar``
    - ``d_p = g_bar + mu * v_{t+1}`` (when ``nesterov=True``) else ``v_{t+1}``
    - ``theta_{t+1} = theta_t - lr_outer * d_p``
    """

    def __init__(
        self,
        *,
        lr_outer: float = SPEC_DILOCO_OUTER_LR,
        momentum: float = SPEC_DILOCO_OUTER_MOMENTUM,
        nesterov: bool = True,
    ) -> None:
        if lr_outer <= 0.0:
            raise DiLoCoError(f"lr_outer must be positive, got {lr_outer}")
        if not (0.0 <= momentum < 1.0):
            raise DiLoCoError(f"momentum must be in [0, 1), got {momentum}")
        if nesterov and momentum == 0.0:
            raise DiLoCoError("nesterov=True requires momentum > 0")

        self.lr_outer = float(lr_outer)
        self.momentum = float(momentum)
        self.nesterov = bool(nesterov)
        self.velocity: dict[str, Tensor] = {}
        self.step_count: int = 0

    def aggregate_pseudo_gradients(
        self,
        worker_grads: Sequence[QuantizedPseudoGradient],
        *,
        worker_weights: Sequence[float] | None = None,
    ) -> dict[str, Tensor]:
        """Verify SHA-256 integrity of every INT8 packet and compute weighted mean gradient."""
        if not worker_grads:
            raise DiLoCoError("worker_grads must be non-empty")

        for wg in worker_grads:
            if not wg.verify_integrity():
                raise DiLoCoError(
                    f"INT8 pseudo-gradient SHA-256 verification failed for worker '{wg.worker_id}'"
                )

        if worker_weights is None:
            norm_weights = [1.0 / len(worker_grads)] * len(worker_grads)
        else:
            if len(worker_weights) != len(worker_grads):
                raise DiLoCoError("worker_weights length must match worker_grads")
            total_w = float(sum(worker_weights))
            if total_w <= 0.0 or any(w < 0.0 for w in worker_weights):
                raise DiLoCoError("worker_weights must be non-negative with positive sum")
            norm_weights = [float(w) / total_w for w in worker_weights]

        expected_keys = set(worker_grads[0].tensors.keys())
        for wg in worker_grads[1:]:
            if set(wg.tensors.keys()) != expected_keys:
                raise DiLoCoError(
                    f"Worker '{wg.worker_id}' parameter key set mismatch with worker 0"
                )

        aggregated: dict[str, Tensor] = {}
        for name in sorted(expected_keys):
            acc: Tensor | None = None
            for weight, wg in zip(norm_weights, worker_grads, strict=True):
                dequant = wg.tensors[name].dequantize(dtype=torch.float32)
                acc = dequant * weight if acc is None else acc + dequant * weight
            assert acc is not None
            aggregated[name] = acc
        return aggregated

    def step(
        self,
        named_params: Mapping[str, nn.Parameter],
        worker_grads: Sequence[QuantizedPseudoGradient],
        *,
        worker_weights: Sequence[float] | None = None,
    ) -> OuterStepMetrics:
        """Apply one outer Nesterov momentum update to ``named_params`` in-place."""
        mean_pseudo_grads = self.aggregate_pseudo_gradients(
            worker_grads,
            worker_weights=worker_weights,
        )
        missing = set(mean_pseudo_grads.keys()) - set(named_params.keys())
        if missing:
            raise DiLoCoError(f"Unknown parameter names in outer step: {sorted(missing)}")

        pg_sq_norm = 0.0
        upd_sq_norm = 0.0
        with torch.no_grad():
            for name in sorted(mean_pseudo_grads):
                param = named_params[name]
                g = mean_pseudo_grads[name].to(device=param.device, dtype=torch.float32)
                pg_sq_norm += float((g * g).sum().item())

                if name not in self.velocity:
                    v = g.clone()
                else:
                    v = self.velocity[name].to(device=param.device, dtype=torch.float32)
                    v = v * self.momentum + g
                self.velocity[name] = v.detach().clone()

                d_p = (g + self.momentum * v) if self.nesterov else v
                delta_theta = self.lr_outer * d_p
                upd_sq_norm += float((delta_theta * delta_theta).sum().item())
                param.data.sub_(delta_theta.to(dtype=param.dtype))

        self.step_count += 1
        total_q_bytes = sum(wg.total_quantized_bytes for wg in worker_grads)
        total_f_bytes = sum(wg.total_fp32_bytes for wg in worker_grads)
        mean_comp = float(total_f_bytes) / float(max(total_q_bytes, 1))
        global_sha = compute_named_params_sha256(named_params)

        return OuterStepMetrics(
            outer_step=self.step_count,
            num_workers=len(worker_grads),
            outer_lr=self.lr_outer,
            outer_momentum=self.momentum,
            nesterov=self.nesterov,
            pseudo_grad_l2_norm=math.sqrt(pg_sq_norm),
            update_l2_norm=math.sqrt(upd_sq_norm),
            total_quantized_bytes=total_q_bytes,
            total_fp32_bytes=total_f_bytes,
            mean_compression_ratio=mean_comp,
            global_weights_sha256=global_sha,
        )


BatchLossFn = Callable[[FederatedQLoRAMoEPoolRegistry, MoEPoolId, Any], Tensor]


class DiLoCoQLoRATrainer:
    """Federated DiLoCo-QLoRA trainer over ``FederatedQLoRAMoEPoolRegistry`` + DC routers.

    Each federated round executes:
    1. Independent local worker inner loops (``H`` AdamW steps, Spec ``H = 500``)
       over the active MoE pool's QLoRA adapters + optional H-Net DC routers.
    2. Symmetric INT8 quantization of local pseudo-gradients ``theta_t - theta_{t,H}``.
    3. Tamper-evident SHA-256 BOINC compute receipt issuance per worker.
    4. Outer Nesterov momentum synchronization (``mu = 0.9``, ``lr_outer = 0.7``).
    """

    def __init__(
        self,
        registry: FederatedQLoRAMoEPoolRegistry,
        config: DiLoCoConfig | None = None,
        *,
        dc_routers: Sequence[DynamicChunkingStage] = (),
    ) -> None:
        self.registry = registry
        self.config = config if config is not None else DiLoCoConfig()
        self.dc_routers = tuple(dc_routers)
        self.outer_optimizers: dict[MoEPoolId, DiLoCoOuterOptimizer] = {
            pool_id: DiLoCoOuterOptimizer(
                lr_outer=self.config.outer_lr,
                momentum=self.config.outer_momentum,
                nesterov=self.config.outer_nesterov,
            )
            for pool_id in registry.pool_ids
        }
        self.ledger: BoincReceiptLedger | None = (
            BoincReceiptLedger(self.config.receipt_ledger_path)
            if self.config.receipt_ledger_path is not None
            else None
        )
        self.round_counter: int = 0
        self.issued_receipts: list[BoincComputeReceipt] = []

    def _collect_trainable_named_params(self, pool_id: MoEPoolId) -> dict[str, nn.Parameter]:
        named: dict[str, nn.Parameter] = dict(self.registry.named_adapter_parameters(pool_id))
        if self.config.include_dc_router_params:
            for idx, dc_stage in enumerate(self.dc_routers):
                for p_name, param in dc_stage.router.named_parameters():
                    named[f"dc_router_{idx}.{p_name}"] = param
        return named

    def _check_worker_vram_guard(self, operation: str) -> float:
        cuda_stats = read_cuda_memory_stats()
        cuda_gib = float(cuda_stats["cuda_max_allocated_bytes"]) / float(1024**3)
        peak_gib = max(self.config.modeled_worker_vram_gib, cuda_gib)
        if self.config.vram_enforce and peak_gib > SPEC_WORKER_HARD_CAP_GIB:
            raise VramCeilingExceededError(
                profile=TelemetryProfile.WORKER_8GB,
                observed_bytes=int(round(peak_gib * (1024**3))),
                ceiling_bytes=TelemetryProfile.WORKER_8GB.hard_ceiling_bytes,
                operation=operation,
            )
        return peak_gib

    def run_worker_inner_loop(
        self,
        pool_id: MoEPoolId,
        batches: Iterable[Any],
        loss_fn: BatchLossFn,
        *,
        worker_id: str,
        inner_steps: int | None = None,
        outer_round: int = 0,
        bytes_per_batch: int = 8192,
    ) -> tuple[QuantizedPseudoGradient, BoincComputeReceipt]:
        """Run ``H`` local inner AdamW steps for one worker and emit INT8 grad + BOINC receipt."""
        steps = self.config.inner_steps if inner_steps is None else int(inner_steps)
        if steps <= 0:
            raise DiLoCoError(f"inner_steps must be positive, got {steps}")

        peak_vram_gib = self._check_worker_vram_guard(f"diloco_inner_{worker_id}")
        self.registry.assert_backbone_frozen()
        self.registry.activate_pool(pool_id, update_grad_mask=True)

        named_params = self._collect_trainable_named_params(pool_id)
        for p in named_params.values():
            p.requires_grad_(True)

        snapshot = {name: param.detach().clone() for name, param in named_params.items()}
        base_sha = compute_named_params_sha256(snapshot)
        total_trainable_params = sum(p.numel() for p in named_params.values())

        inner_opt = torch.optim.AdamW(
            list(named_params.values()),
            lr=self.config.inner_lr,
            weight_decay=self.config.inner_weight_decay,
        )

        batch_list = list(batches)
        if not batch_list:
            raise DiLoCoError(f"Worker '{worker_id}' received an empty batch iterable")

        losses: list[float] = []
        samples_processed = 0
        t0 = time.perf_counter()

        try:
            for step_idx in range(steps):
                batch = batch_list[step_idx % len(batch_list)]
                inner_opt.zero_grad(set_to_none=True)
                loss = loss_fn(self.registry, pool_id, batch)
                if not torch.isfinite(loss):
                    raise DiLoCoError(
                        f"Non-finite inner loss at step {step_idx} for worker '{worker_id}'"
                    )
                loss.backward()
                torch.nn.utils.clip_grad_norm_(
                    list(named_params.values()),
                    max_norm=self.config.inner_grad_clip,
                )
                inner_opt.step()
                losses.append(float(loss.detach().item()))
                if isinstance(batch, Tensor) and batch.ndim >= 1:
                    samples_processed += int(batch.shape[0])
                elif isinstance(batch, tuple) and batch and isinstance(batch[0], Tensor):
                    samples_processed += int(batch[0].shape[0])
                else:
                    samples_processed += 1

            # DiLoCo pseudo-gradient: Delta_i = theta^(t) - theta^(t, H)_i
            pseudo_grads = {
                name: (snapshot[name] - named_params[name].detach()).float()
                for name in sorted(named_params)
            }
        finally:
            # Restore global weights cleanly so sibling workers start from identical theta^(t).
            with torch.no_grad():
                for name, orig in snapshot.items():
                    named_params[name].data.copy_(orig)

        wall_sec = time.perf_counter() - t0
        mean_loss = sum(losses) / len(losses)
        final_loss = losses[-1]

        q_grad = QuantizedPseudoGradient.from_pseudo_gradients(
            worker_id=worker_id,
            pool_id=pool_id,
            outer_round=outer_round,
            inner_steps_completed=steps,
            pseudo_grads=pseudo_grads,
            mean_inner_loss=mean_loss,
            final_inner_loss=final_loss,
        )

        # Conservative FLOPs estimate: ~6 * params * tokens/samples per step (fwd+bwd).
        est_fpops = float(max(1, 6 * total_trainable_params * max(samples_processed, steps)))
        prev_sha = (
            self.ledger.last_sha256()
            if self.ledger is not None
            else (self.issued_receipts[-1].payload_sha256 if self.issued_receipts else None)
        )
        receipt = BoincComputeReceipt.create_signed(
            worker_id=worker_id,
            pool_id=pool_id,
            outer_round=outer_round,
            inner_steps=steps,
            samples_processed=samples_processed,
            bytes_processed=steps * bytes_per_batch,
            estimated_fpops=est_fpops,
            wall_time_sec=wall_sec,
            peak_vram_gib=peak_vram_gib,
            base_weights_sha256=base_sha,
            pseudo_gradient_sha256=q_grad.payload_sha256,
            mean_inner_loss=mean_loss,
            final_inner_loss=final_loss,
            quantization_compression_ratio=q_grad.compression_ratio,
            prev_receipt_sha256=prev_sha,
        )
        self.issued_receipts.append(receipt)
        if self.ledger is not None:
            self.ledger.append(receipt)

        return q_grad, receipt

    def run_federated_round(
        self,
        pool_id: MoEPoolId,
        worker_batches: Mapping[str, Iterable[Any]],
        loss_fn: BatchLossFn,
        *,
        inner_steps: int | None = None,
        worker_weights: Sequence[float] | None = None,
        bytes_per_batch: int = 8192,
    ) -> DiLoCoRoundResult:
        """Execute one complete federated DiLoCo-QLoRA round across multiple workers."""
        if not worker_batches:
            raise DiLoCoError("worker_batches must contain at least one worker")

        steps = self.config.inner_steps if inner_steps is None else int(inner_steps)
        round_idx = self.round_counter + 1
        backbone_before = self.registry.backbone_digest()

        worker_q_grads: list[QuantizedPseudoGradient] = []
        worker_receipts: list[BoincComputeReceipt] = []
        for worker_id in sorted(worker_batches):
            q_grad, receipt = self.run_worker_inner_loop(
                pool_id,
                worker_batches[worker_id],
                loss_fn,
                worker_id=worker_id,
                inner_steps=steps,
                outer_round=round_idx,
                bytes_per_batch=bytes_per_batch,
            )
            worker_q_grads.append(q_grad)
            worker_receipts.append(receipt)

        named_params = self._collect_trainable_named_params(pool_id)
        outer_opt = self.outer_optimizers[pool_id]
        outer_metrics = outer_opt.step(
            named_params,
            worker_q_grads,
            worker_weights=worker_weights,
        )

        self.round_counter = round_idx
        backbone_after = self.registry.backbone_digest()
        mean_worker_loss = sum(g.final_inner_loss for g in worker_q_grads) / len(worker_q_grads)
        total_credits = round(sum(r.cobblestone_credits for r in worker_receipts), 9)

        return DiLoCoRoundResult(
            outer_round=round_idx,
            pool_id=pool_id,
            inner_steps=steps,
            worker_pseudo_grads=tuple(worker_q_grads),
            worker_receipts=tuple(worker_receipts),
            outer_metrics=outer_metrics,
            backbone_digest_before=backbone_before,
            backbone_digest_after=backbone_after,
            backbone_remains_frozen=hmac.compare_digest(backbone_before, backbone_after),
            mean_worker_loss=mean_worker_loss,
            total_cobblestones_awarded=total_credits,
            metadata={
                "num_workers": len(worker_q_grads),
                "include_dc_router_params": self.config.include_dc_router_params,
                "num_dc_routers": len(self.dc_routers),
            },
        )


__all__ = [
    "BOINC_COBBLESTONE_FLOPS",
    "BOINC_PROJECT_URL",
    "BOINC_RECEIPT_SCHEMA_VERSION",
    "DEFAULT_BOINC_LEDGER_PATH",
    "INT8_QMAX",
    "SPEC_DILOCO_INNER_STEPS",
    "SPEC_DILOCO_OUTER_LR",
    "SPEC_DILOCO_OUTER_MOMENTUM",
    "BatchLossFn",
    "BoincComputeReceipt",
    "BoincReceiptLedger",
    "BoincReceiptVerificationError",
    "DiLoCoConfig",
    "DiLoCoError",
    "DiLoCoOuterOptimizer",
    "DiLoCoQLoRATrainer",
    "DiLoCoRoundResult",
    "Int8QuantStats",
    "OuterStepMetrics",
    "QuantizedInt8Tensor",
    "QuantizedPseudoGradient",
    "compute_named_params_sha256",
    "dequantize_tensor_int8_symmetric",
    "quantize_tensor_int8_symmetric",
    "verify_boinc_receipt",
]
