"""HiveChunkPacket Binary Codec & Rust ``hivemind-chunk-rpc`` Bridge (Spec Section 4.3).

Implements bit-exact wire compatibility with ``crates/hivemind-chunk-rpc``:
- Big-endian ``HCHK`` v1 frame header (32 bytes), ``u16`` boundary positions,
  IEEE 754 ``FP16`` routing probabilities ``P_k``, per-chunk ``f32`` absmax scales,
  OCP MX ``FP8 (E4M3FN)`` macro-chunk activations, and trailing 32-byte FIPS 180-4
  SHA-256 integrity digest.
- Dual-boundary extraction (``b_t^(0) == 1 && b_t^(1) == 1``) directly from live
  ``HNetTwoStageDC`` outputs for WAN routing into ``FederatedQLoRAMoEPoolRegistry``.
- Live subprocess bridge to the compiled Rust ``hivemind-chunk-rpc`` binary proving
  ``>= 80%`` WAN byte reduction vs token-level serialization at ``L^0 = 8192``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import struct
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import torch
from torch import Tensor

from hlaya_moe.curation import DEFAULT_CARGO_TARGET_DIR
from hlaya_moe.hnet.model import HNetForwardOutput
from hlaya_moe.moe_pools.qlora_pools import FederatedQLoRAMoEPoolRegistry
from hlaya_moe.orchestrator.openlaya import MoEPoolId

# Wire constants matching crates/hivemind-chunk-rpc/src/{packet.rs, quant.rs} bit-for-bit.
PACKET_MAGIC: bytes = b"HCHK"
PACKET_VERSION: int = 1
PACKET_HEADER_BYTES: int = 32
PACKET_SHA256_BYTES: int = 32

FLAG_DUAL_BOUNDARY_SELECTED: int = 0x01
FLAG_DEEP_THINK_BIFURCATION: int = 0x02

FP8_E4M3_MAX_FINITE: float = 448.0
FP8_E4M3_MIN_NORMAL: float = 0.015625
FP8_E4M3_MAX_NORMAL_REL_ERR: float = 0.0625

WAN_REDUCTION_KPI_PCT: float = 80.0

POOL_TO_WIRE_ID: dict[MoEPoolId, int] = {
    MoEPoolId.POOL_A_ARCHITECT: 0,
    MoEPoolId.POOL_B_TACTICIAN: 1,
    MoEPoolId.POOL_C_BACKTRANSLATOR: 2,
    MoEPoolId.POOL_D_FALSIFIER: 3,
}
WIRE_ID_TO_POOL: dict[int, MoEPoolId] = {v: k for k, v in POOL_TO_WIRE_ID.items()}

REPO_ROOT: Path = Path(__file__).resolve().parents[3]


class ChunkPacketError(ValueError):
    """Raised when HiveChunkPacket encoding, decoding, or SHA-256 verification fails."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class ChunkRpcBinaryError(RuntimeError):
    """Raised when the compiled Rust ``hivemind-chunk-rpc`` binary fails or is missing."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def _build_fp8_e4m3_decode_lut() -> np.ndarray:
    """Build exact 256-entry OCP FP8 E4M3FN -> float32 table matching Rust quant.rs."""
    lut = np.empty(256, dtype=np.float32)
    for byte in range(256):
        neg = (byte & 0x80) != 0
        exp = (byte >> 3) & 0x0F
        mant = byte & 0x07
        if exp == 15 and mant == 7:
            lut[byte] = np.float32(math.nan)
            continue
        if exp == 0:
            mag = float(mant) * (1.0 / 512.0)
        else:
            mag = (1.0 + float(mant) * 0.125) * math.ldexp(1.0, exp - 7)
        lut[byte] = np.float32(-mag if neg else mag)
    return lut


_FP8_E4M3_DECODE_LUT: np.ndarray = _build_fp8_e4m3_decode_lut()


def fp8_e4m3_to_f32_array(payload: np.ndarray) -> np.ndarray:
    """Vectorized OCP FP8 E4M3FN byte array -> ``float32`` decoder matching Rust quant.rs."""
    arr = np.asarray(payload, dtype=np.uint8)
    return _FP8_E4M3_DECODE_LUT[arr].astype(np.float32, copy=False)


def f32_to_fp8_e4m3_array(values: np.ndarray) -> np.ndarray:
    """Vectorized ``float32`` -> OCP FP8 E4M3FN encoder with exact round-to-nearest-even.

    Matches ``crates/hivemind-chunk-rpc/src/quant.rs::f32_to_fp8_e4m3`` across all
    finite normal, subnormal, zero, saturation, and NaN cases.
    """
    arr = np.asarray(values, dtype=np.float32)
    flat = arr.reshape(-1)
    bits = flat.view(np.uint32)
    sign = ((bits >> np.uint32(24)) & np.uint32(0x80)).astype(np.uint8)
    ax = np.abs(flat)

    out = sign.copy()
    is_nan = np.isnan(flat)
    is_sat = (~is_nan) & (ax >= np.float32(FP8_E4M3_MAX_FINITE))
    is_sub = (~is_nan) & (~is_sat) & (ax > np.float32(0.0)) & (ax < np.float32(FP8_E4M3_MIN_NORMAL))
    is_norm = (~is_nan) & (~is_sat) & (ax >= np.float32(FP8_E4M3_MIN_NORMAL))

    out[is_nan] = np.uint8(0x7F)
    out[is_sat] = sign[is_sat] | np.uint8(0x7E)

    if np.any(is_sub):
        scaled = ax[is_sub] * np.float32(512.0)
        floor_v = np.floor(scaled)
        frac = scaled - floor_v
        base = floor_v.astype(np.uint32)
        round_up = (frac > np.float32(0.5)) | ((frac == np.float32(0.5)) & ((base & 1) == 1))
        m = base + round_up.astype(np.uint32)
        sub_codes = sign[is_sub].copy()
        ge8 = m >= 8
        in_range = (m > 0) & (~ge8)
        sub_codes[ge8] = sign[is_sub][ge8] | np.uint8(0x08)
        sub_codes[in_range] = sign[is_sub][in_range] | m[in_range].astype(np.uint8)
        out[is_sub] = sub_codes

    if np.any(is_norm):
        norm_bits = ax[is_norm].view(np.uint32)
        f_exp = ((norm_bits >> np.uint32(23)) & np.uint32(0xFF)).astype(np.int32) - 127
        f_mant = norm_bits & np.uint32(0x7F_FFFF)
        e4 = f_exp + 7
        m3 = (f_mant >> np.uint32(20)).astype(np.int32)
        rem = f_mant & np.uint32(0xF_FFFF)
        round_up = (rem > np.uint32(0x8_0000)) | (
            (rem == np.uint32(0x8_0000)) & ((m3 & 1) == 1)
        )
        m3 = m3 + round_up.astype(np.int32)
        carry = m3 == 8
        m3 = np.where(carry, 0, m3)
        e4 = np.where(carry, e4 + 1, e4)
        overflow = (e4 > 15) | ((e4 == 15) & (m3 >= 7))
        norm_codes = sign[is_norm] | ((e4.astype(np.uint8) << np.uint8(3)) | m3.astype(np.uint8))
        norm_codes = np.where(overflow, sign[is_norm] | np.uint8(0x7E), norm_codes)
        out[is_norm] = norm_codes

    return out.reshape(arr.shape)


def f32_to_fp16_bits_array(values: np.ndarray) -> np.ndarray:
    """Encode ``float32`` probabilities into IEEE 754 binary16 ``uint16`` bit patterns."""
    arr = np.asarray(values, dtype=np.float32)
    return arr.astype(np.float16).view(np.uint16)


def fp16_bits_to_f32_array(bits: np.ndarray) -> np.ndarray:
    """Decode IEEE 754 binary16 ``uint16`` bit patterns back to ``float32``."""
    arr = np.asarray(bits, dtype=np.uint16)
    return arr.view(np.float16).astype(np.float32)


def quantize_chunks_fp8(chunks: np.ndarray | Tensor) -> tuple[np.ndarray, np.ndarray]:
    """Quantize ``(K, D)`` macro-chunks to per-chunk ``f32`` absmax scales and ``uint8`` FP8."""
    arr = (
        chunks.detach().cpu().float().contiguous().numpy()
        if isinstance(chunks, Tensor)
        else np.asarray(chunks, dtype=np.float32)
    )
    if arr.ndim != 2 or arr.shape[0] == 0 or arr.shape[1] == 0:
        raise ChunkPacketError(f"Expected non-empty 2D chunks (K, D), got {arr.shape}")
    if not np.isfinite(arr).all():
        raise ChunkPacketError("Non-finite activation detected while quantizing chunks to FP8")

    absmax = np.max(np.abs(arr), axis=1).astype(np.float32)
    scales = np.where(
        absmax == np.float32(0.0),
        np.float32(1.0),
        absmax / np.float32(FP8_E4M3_MAX_FINITE),
    ).astype(np.float32)
    inv_scales = (np.float32(1.0) / scales)[:, None]
    payload = f32_to_fp8_e4m3_array((arr * inv_scales).astype(np.float32))
    return scales, payload


def dequantize_chunks_fp8(scales_f32: np.ndarray, payload_fp8: np.ndarray) -> np.ndarray:
    """Dequantize ``(K, D)`` FP8 E4M3FN macro-chunks back to ``float32``."""
    scales = np.asarray(scales_f32, dtype=np.float32)
    decoded = fp8_e4m3_to_f32_array(payload_fp8)
    return (decoded * scales[:, None]).astype(np.float32)


@dataclass(frozen=True)
class Fp8QuantErrorStats:
    """Bounded FP8 E4M3 quantization distortion report matching Rust ``quant.rs``."""

    max_abs_error: float
    max_rel_error_normal: float
    rmse: float
    nrmse: float
    cosine_similarity: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_abs_error": round(self.max_abs_error, 6),
            "max_rel_error_normal": round(self.max_rel_error_normal, 6),
            "rmse": round(self.rmse, 6),
            "nrmse": round(self.nrmse, 6),
            "cosine_similarity": round(self.cosine_similarity, 6),
        }


def measure_fp8_quantization_error(
    original: np.ndarray,
    reconstructed: np.ndarray,
    scale: float,
) -> Fp8QuantErrorStats:
    """Compute exact FP8 distortion statistics matching Rust ``measure_quantization_error``."""
    orig = np.asarray(original, dtype=np.float32).reshape(-1)
    rec = np.asarray(reconstructed, dtype=np.float32).reshape(-1)
    if orig.shape != rec.shape:
        raise ChunkPacketError(f"Shape mismatch: {orig.shape} != {rec.shape}")

    err = np.abs(orig - rec)
    max_abs = float(np.max(err)) if orig.size > 0 else 0.0
    normal_floor = np.float32(FP8_E4M3_MIN_NORMAL) * np.float32(scale)
    normal_mask = np.abs(orig) >= normal_floor
    max_rel_normal = (
        float(np.max(err[normal_mask] / np.abs(orig[normal_mask])))
        if np.any(normal_mask)
        else 0.0
    )

    da = orig.astype(np.float64)
    db = rec.astype(np.float64)
    de = da - db
    sq_err = float(np.dot(de, de))
    sq_a = float(np.dot(da, da))
    sq_b = float(np.dot(db, db))
    rmse = math.sqrt(sq_err / max(orig.size, 1))
    nrmse = math.sqrt(sq_err / sq_a) if sq_a > 0.0 else 0.0
    cos_sim = float(np.dot(da, db)) / math.sqrt(sq_a * sq_b) if (sq_a > 0.0 and sq_b > 0.0) else 1.0

    return Fp8QuantErrorStats(
        max_abs_error=max_abs,
        max_rel_error_normal=max_rel_normal,
        rmse=rmse,
        nrmse=nrmse,
        cosine_similarity=cos_sim,
    )


@dataclass(frozen=True)
class WanReductionReport:
    """WAN byte savings comparison matching Rust ``WanReductionReport`` bit-for-bit."""

    packet_bytes: int
    token_level_fp16_bytes: int
    token_level_fp32_bytes: int
    byte_level_fp16_bytes: int
    reduction_vs_token_fp16_pct: float
    reduction_vs_token_fp32_pct: float
    reduction_vs_byte_fp16_pct: float
    effective_compression_factor: float

    @property
    def meets_wan_kpi(self) -> bool:
        return (
            self.reduction_vs_token_fp16_pct >= WAN_REDUCTION_KPI_PCT
            and self.reduction_vs_token_fp32_pct >= WAN_REDUCTION_KPI_PCT
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "packet_bytes": self.packet_bytes,
            "token_level_fp16_bytes": self.token_level_fp16_bytes,
            "token_level_fp32_bytes": self.token_level_fp32_bytes,
            "byte_level_fp16_bytes": self.byte_level_fp16_bytes,
            "reduction_vs_token_fp16_pct": round(self.reduction_vs_token_fp16_pct, 2),
            "reduction_vs_token_fp32_pct": round(self.reduction_vs_token_fp32_pct, 2),
            "reduction_vs_byte_fp16_pct": round(self.reduction_vs_byte_fp16_pct, 2),
            "effective_compression_factor": round(self.effective_compression_factor, 3),
        }

    @classmethod
    def compute(
        cls,
        packet: HiveChunkPacket,
        lean4_bpe_tokens: int,
        token_fp32_tokens: int,
    ) -> WanReductionReport:
        k = packet.num_chunks
        d = packet.chunk_dim
        packet_bytes = packet.wire_byte_len()
        framing = 64
        token_level_fp16_bytes = framing + lean4_bpe_tokens * d * 2
        token_level_fp32_bytes = framing + token_fp32_tokens * d * 4
        byte_level_fp16_bytes = framing + packet.original_byte_len * d * 2
        red_tok_fp16 = (1.0 - float(packet_bytes) / float(token_level_fp16_bytes)) * 100.0
        red_tok_fp32 = (1.0 - float(packet_bytes) / float(token_level_fp32_bytes)) * 100.0
        red_byte_fp16 = (1.0 - float(packet_bytes) / float(byte_level_fp16_bytes)) * 100.0
        eff_comp = float(packet.original_byte_len) / float(max(k, 1))
        return cls(
            packet_bytes=packet_bytes,
            token_level_fp16_bytes=token_level_fp16_bytes,
            token_level_fp32_bytes=token_level_fp32_bytes,
            byte_level_fp16_bytes=byte_level_fp16_bytes,
            reduction_vs_token_fp16_pct=red_tok_fp16,
            reduction_vs_token_fp32_pct=red_tok_fp32,
            reduction_vs_byte_fp16_pct=red_byte_fp16,
            effective_compression_factor=eff_comp,
        )


@dataclass(frozen=True)
class HiveChunkPacket:
    """Wire-identical Python representation of Rust ``hivemind_chunk_rpc::HiveChunkPacket``."""

    version: int
    flags: int
    stage_id: int
    target_pool: MoEPoolId
    session_id: int
    sequence_id: int
    original_byte_len: int
    chunk_dim: int
    boundary_positions: tuple[int, ...]
    p_k_fp16: tuple[int, ...]
    chunk_scales_f32: tuple[float, ...]
    chunk_payload_fp8: bytes

    @property
    def num_chunks(self) -> int:
        return len(self.p_k_fp16)

    def wire_byte_len(self) -> int:
        k = self.num_chunks
        d = self.chunk_dim
        return PACKET_HEADER_BYTES + k * 2 + k * 2 + k * 4 + k * d + PACKET_SHA256_BYTES

    def encode(self) -> bytes:
        """Encode to big-endian binary wire frame with trailing 32-byte SHA-256 trailer."""
        k = self.num_chunks
        header = struct.pack(
            ">4sBBBBQIIII",
            PACKET_MAGIC,
            self.version,
            self.flags,
            self.stage_id,
            POOL_TO_WIRE_ID[self.target_pool],
            self.session_id,
            self.sequence_id,
            self.original_byte_len,
            k,
            self.chunk_dim,
        )
        pos_bytes = np.asarray(self.boundary_positions, dtype=">u2").tobytes()
        pk_bytes = np.asarray(self.p_k_fp16, dtype=">u2").tobytes()
        scale_bytes = np.asarray(self.chunk_scales_f32, dtype=">f4").tobytes()
        body = header + pos_bytes + pk_bytes + scale_bytes + self.chunk_payload_fp8
        digest = hashlib.sha256(body).digest()
        return body + digest

    @classmethod
    def decode(cls, data: bytes | bytearray | memoryview) -> HiveChunkPacket:
        """Verify trailing SHA-256 digest first and decode a binary ``HiveChunkPacket``."""
        raw = bytes(data)
        min_len = PACKET_HEADER_BYTES + PACKET_SHA256_BYTES
        if len(raw) < min_len:
            raise ChunkPacketError(f"Truncated packet: {len(raw)} bytes < minimum {min_len}")

        body_len = len(raw) - PACKET_SHA256_BYTES
        body = raw[:body_len]
        expected_digest = raw[body_len:]
        computed_digest = hashlib.sha256(body).digest()
        if not hmac.compare_digest(expected_digest, computed_digest):
            raise ChunkPacketError(
                f"SHA-256 integrity failure: expected {expected_digest.hex()} "
                f"!= computed {computed_digest.hex()}"
            )

        (
            magic,
            version,
            flags,
            stage_id,
            pool_wire,
            session_id,
            sequence_id,
            original_byte_len,
            num_chunks,
            chunk_dim,
        ) = struct.unpack(">4sBBBBQIIII", body[:PACKET_HEADER_BYTES])

        if magic != PACKET_MAGIC:
            raise ChunkPacketError(f"Invalid packet magic: {magic!r}")
        if version != PACKET_VERSION:
            raise ChunkPacketError(f"Unsupported packet version: {version}")
        if pool_wire not in WIRE_ID_TO_POOL:
            raise ChunkPacketError(f"Invalid target MoE pool id: {pool_wire}")

        payload_len = num_chunks * chunk_dim
        expected_body = PACKET_HEADER_BYTES + num_chunks * 8 + payload_len
        if body_len != expected_body:
            raise ChunkPacketError(
                f"Packet length mismatch: expected {expected_body + PACKET_SHA256_BYTES} "
                f"!= actual {len(raw)}"
            )

        cursor = PACKET_HEADER_BYTES
        positions = tuple(
            int(v) for v in np.frombuffer(body, dtype=">u2", count=num_chunks, offset=cursor)
        )
        cursor += num_chunks * 2
        p_k_fp16 = tuple(
            int(v) for v in np.frombuffer(body, dtype=">u2", count=num_chunks, offset=cursor)
        )
        cursor += num_chunks * 2
        scales = tuple(
            float(v) for v in np.frombuffer(body, dtype=">f4", count=num_chunks, offset=cursor)
        )
        cursor += num_chunks * 4
        payload = body[cursor : cursor + payload_len]

        return cls(
            version=version,
            flags=flags,
            stage_id=stage_id,
            target_pool=WIRE_ID_TO_POOL[pool_wire],
            session_id=session_id,
            sequence_id=sequence_id,
            original_byte_len=original_byte_len,
            chunk_dim=chunk_dim,
            boundary_positions=positions,
            p_k_fp16=p_k_fp16,
            chunk_scales_f32=scales,
            chunk_payload_fp8=payload,
        )

    @classmethod
    def from_tensors(
        cls,
        *,
        session_id: int,
        sequence_id: int,
        original_byte_len: int,
        target_pool: MoEPoolId,
        boundary_positions: Sequence[int],
        p_k: Tensor | np.ndarray | Sequence[float],
        chunks: Tensor | np.ndarray,
        stage_id: int = 2,
        flags: int = FLAG_DUAL_BOUNDARY_SELECTED,
    ) -> HiveChunkPacket:
        """Quantize Stage-2 ``f32`` macro-chunks to FP8 E4M3 and ``P_k`` to FP16."""
        chunks_np = (
            chunks.detach().cpu().float().contiguous().numpy()
            if isinstance(chunks, Tensor)
            else np.asarray(chunks, dtype=np.float32)
        )
        p_k_np = (
            p_k.detach().cpu().float().contiguous().numpy()
            if isinstance(p_k, Tensor)
            else np.asarray(p_k, dtype=np.float32)
        )
        if chunks_np.ndim != 2 or chunks_np.shape[0] == 0 or chunks_np.shape[1] == 0:
            raise ChunkPacketError(
                f"Expected non-empty 2D chunks (K, D), got {chunks_np.shape}"
            )
        num_chunks, chunk_dim = chunks_np.shape
        if len(boundary_positions) != num_chunks:
            raise ChunkPacketError(
                f"boundary_positions len {len(boundary_positions)} != chunks len {num_chunks}"
            )
        if p_k_np.shape != (num_chunks,):
            raise ChunkPacketError(f"p_k shape {p_k_np.shape} != ({num_chunks},)")
        if not np.isfinite(p_k_np).all() or np.any((p_k_np < 0.0) | (p_k_np > 1.0)):
            raise ChunkPacketError("All routing probabilities P_k must be finite and in [0, 1]")

        scales_np, fp8_np = quantize_chunks_fp8(chunks_np)
        pk_bits_np = f32_to_fp16_bits_array(p_k_np)
        return cls(
            version=PACKET_VERSION,
            flags=int(flags) & 0xFF,
            stage_id=int(stage_id) & 0xFF,
            target_pool=target_pool,
            session_id=int(session_id),
            sequence_id=int(sequence_id),
            original_byte_len=int(original_byte_len),
            chunk_dim=int(chunk_dim),
            boundary_positions=tuple(int(pos) & 0xFFFF for pos in boundary_positions),
            p_k_fp16=tuple(int(v) for v in pk_bits_np.tolist()),
            chunk_scales_f32=tuple(float(v) for v in scales_np.tolist()),
            chunk_payload_fp8=fp8_np.tobytes(),
        )

    @classmethod
    def from_hnet_output(
        cls,
        hnet_output: HNetForwardOutput,
        *,
        target_pool: MoEPoolId,
        session_id: int = 1,
        sequence_id: int = 1,
        batch_index: int = 0,
        deep_think: bool = False,
    ) -> HiveChunkPacket:
        """Extract dual-boundary macro-chunks (``b_t^(0)=1 && b_t^(1)=1``) from H-Net output."""
        valid_l2 = int(hnet_output.stage1_lengths[batch_index].item())
        if valid_l2 <= 0:
            raise ChunkPacketError("HNetForwardOutput produced zero Stage-2 macro-chunks")

        original_byte_len = int(hnet_output.logits.shape[1])
        s0_bounds = hnet_output.stage0_boundaries[batch_index].detach().cpu().bool()
        s0_byte_positions = torch.nonzero(s0_bounds, as_tuple=False).squeeze(-1)

        s1_valid_len = int(hnet_output.stage0_lengths[batch_index].item())
        s1_bounds = (
            hnet_output.stage1_boundaries[batch_index, :s1_valid_len].detach().cpu().bool()
        )
        s1_indices = torch.nonzero(s1_bounds, as_tuple=False).squeeze(-1)

        dual_byte_positions = [
            min(int(s0_byte_positions[int(idx)].item()), max(0, original_byte_len - 1))
            for idx in s1_indices[:valid_l2].tolist()
        ]
        while len(dual_byte_positions) < valid_l2:
            dual_byte_positions.append(max(0, original_byte_len - 1))

        macro_chunks = hnet_output.stage2_macro_chunks[batch_index, :valid_l2, :]
        p_k = hnet_output.stage2_boundary_probs[batch_index, :valid_l2].clamp(0.0, 1.0)
        flags = FLAG_DUAL_BOUNDARY_SELECTED | (
            FLAG_DEEP_THINK_BIFURCATION if deep_think else 0
        )
        return cls.from_tensors(
            session_id=session_id,
            sequence_id=sequence_id,
            original_byte_len=original_byte_len,
            target_pool=target_pool,
            boundary_positions=dual_byte_positions,
            p_k=p_k,
            chunks=macro_chunks,
            stage_id=2,
            flags=flags,
        )

    def dequantize_chunks_numpy(self) -> np.ndarray:
        payload = np.frombuffer(self.chunk_payload_fp8, dtype=np.uint8).reshape(
            self.num_chunks, self.chunk_dim
        )
        scales = np.asarray(self.chunk_scales_f32, dtype=np.float32)
        return dequantize_chunks_fp8(scales, payload)

    def dequantize_chunks_tensor(
        self,
        *,
        device: torch.device | str | None = None,
        dtype: torch.dtype = torch.float32,
    ) -> Tensor:
        arr = self.dequantize_chunks_numpy().copy()
        tensor = torch.from_numpy(arr).to(dtype=dtype)
        return tensor.to(device=device) if device is not None else tensor

    def dequantize_p_k_numpy(self) -> np.ndarray:
        return fp16_bits_to_f32_array(np.asarray(self.p_k_fp16, dtype=np.uint16))

    def dequantize_p_k_tensor(
        self,
        *,
        device: torch.device | str | None = None,
    ) -> Tensor:
        arr = self.dequantize_p_k_numpy().copy()
        tensor = torch.from_numpy(arr)
        return tensor.to(device=device) if device is not None else tensor

    def compute_wan_reduction(
        self,
        *,
        lean4_bpe_tokens: int | None = None,
        token_fp32_tokens: int | None = None,
    ) -> WanReductionReport:
        bpe_toks = (
            max(1, self.original_byte_len // 2)
            if lean4_bpe_tokens is None
            else int(lean4_bpe_tokens)
        )
        fp32_toks = (
            max(1, self.original_byte_len // 3)
            if token_fp32_tokens is None
            else int(token_fp32_tokens)
        )
        return WanReductionReport.compute(self, bpe_toks, fp32_toks)


@dataclass(frozen=True)
class RustChunkRpcBenchmarkResult:
    """Structured output returned by the compiled Rust ``hivemind-chunk-rpc`` binary."""

    wan: WanReductionReport
    sample_chunk_nrmse: float
    sample_chunk_max_rel_error: float
    sample_chunk_cosine: float
    sha256_verified: bool
    elapsed_ms: float
    binary_path: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "wan": self.wan.to_dict(),
            "sample_chunk_nrmse": self.sample_chunk_nrmse,
            "sample_chunk_max_rel_error": self.sample_chunk_max_rel_error,
            "sample_chunk_cosine": self.sample_chunk_cosine,
            "sha256_verified": self.sha256_verified,
            "elapsed_ms": round(self.elapsed_ms, 4),
            "binary_path": self.binary_path,
        }


def resolve_chunk_rpc_binary(
    *,
    cargo_target_dir: Path = DEFAULT_CARGO_TARGET_DIR,
    auto_build: bool = True,
) -> Path:
    """Locate the compiled Rust ``hivemind-chunk-rpc`` binary (building offline if missing)."""
    for profile in ("release", "debug"):
        candidate = cargo_target_dir / profile / "hivemind-chunk-rpc"
        if candidate.is_file():
            return candidate

    if not auto_build:
        raise ChunkRpcBinaryError(
            f"hivemind-chunk-rpc binary not found under {cargo_target_dir}"
        )

    proc = subprocess.run(
        ["cargo", "build", "--release", "--offline", "-p", "hivemind-chunk-rpc"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise ChunkRpcBinaryError(
            f"Offline cargo build for hivemind-chunk-rpc failed: {proc.stderr.strip()}"
        )

    built = cargo_target_dir / "release" / "hivemind-chunk-rpc"
    if not built.is_file():
        raise ChunkRpcBinaryError(f"Expected built binary at {built}, but file was not found")
    return built


def run_rust_chunk_rpc_benchmark(
    *,
    original_bytes: int = 8192,
    num_chunks: int = 1130,
    dim: int = 3584,
    lean_tokens: int = 4096,
    binary_path: Path | None = None,
) -> RustChunkRpcBenchmarkResult:
    """Execute the compiled Rust ``hivemind-chunk-rpc benchmark --json`` codec."""
    bin_path = binary_path if binary_path is not None else resolve_chunk_rpc_binary()
    t0 = time.perf_counter()
    proc = subprocess.run(
        [
            str(bin_path),
            "benchmark",
            "--bytes",
            str(original_bytes),
            "--chunks",
            str(num_chunks),
            "--dim",
            str(dim),
            "--lean-tokens",
            str(lean_tokens),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if proc.returncode != 0:
        raise ChunkRpcBinaryError(
            f"hivemind-chunk-rpc benchmark failed (rc={proc.returncode}): {proc.stderr.strip()}"
        )
    parsed = json.loads(proc.stdout)
    wan_raw = parsed["wan"]
    wan = WanReductionReport(
        packet_bytes=int(wan_raw["packet_bytes"]),
        token_level_fp16_bytes=int(wan_raw["token_level_fp16_bytes"]),
        token_level_fp32_bytes=int(wan_raw["token_level_fp32_bytes"]),
        byte_level_fp16_bytes=int(wan_raw["byte_level_fp16_bytes"]),
        reduction_vs_token_fp16_pct=float(wan_raw["reduction_vs_token_fp16_pct"]),
        reduction_vs_token_fp32_pct=float(wan_raw["reduction_vs_token_fp32_pct"]),
        reduction_vs_byte_fp16_pct=float(wan_raw["reduction_vs_byte_fp16_pct"]),
        effective_compression_factor=float(wan_raw["effective_compression_factor"]),
    )
    return RustChunkRpcBenchmarkResult(
        wan=wan,
        sample_chunk_nrmse=float(parsed["sample_chunk_nrmse"]),
        sample_chunk_max_rel_error=float(parsed["sample_chunk_max_rel_error"]),
        sample_chunk_cosine=float(parsed["sample_chunk_cosine"]),
        sha256_verified=bool(parsed["sha256_verified"]),
        elapsed_ms=elapsed_ms,
        binary_path=str(bin_path),
    )


def generate_rust_reference_chunks(
    *,
    num_chunks: int = 1130,
    dim: int = 3584,
    original_bytes: int = 8192,
) -> tuple[np.ndarray, np.ndarray, list[int]]:
    """Reproduce exact xorshift64 benchmark input of ``hivemind-chunk-rpc/src/main.rs``."""
    mask64 = 0xFFFF_FFFF_FFFF_FFFF
    stride = max(1, original_bytes // max(num_chunks, 1))
    chunks = np.empty((num_chunks, dim), dtype=np.float32)
    p_k = np.empty(num_chunks, dtype=np.float32)
    positions: list[int] = []

    for k in range(num_chunks):
        x = ((k + 1) ^ 0x9E37_79B9_7F4A_7C15) & mask64
        row = np.empty(dim, dtype=np.float32)
        for j in range(dim):
            x = (x ^ ((x << 13) & mask64)) & mask64
            x = (x ^ (x >> 7)) & mask64
            x = (x ^ ((x << 17) & mask64)) & mask64
            u = np.float32(x & 0x00FF_FFFF) / np.float32(0x0100_0000)
            row[j] = np.float32((u * np.float32(2.0) - np.float32(1.0)) * np.float32(3.0))
        chunks[k] = row
        p_k[k] = np.float32(1.0 if k == 0 else 0.8)
        positions.append(min(k * stride, max(0, original_bytes - 1)))

    return chunks, p_k, positions


@dataclass(frozen=True)
class PacketDispatchResult:
    """Result of decoding a binary ``HiveChunkPacket`` and executing its target MoE pool."""

    packet: HiveChunkPacket
    target_pool: MoEPoolId
    output_chunks: Tensor
    wan_report: WanReductionReport
    wire_bytes_len: int


class HiveChunkRpcBridge:
    """End-to-end WAN transport bridge between H-Net macro-chunks and QLoRA MoE pools."""

    def __init__(self, *, binary_path: Path | None = None) -> None:
        self._binary_path = binary_path

    def pack_hnet_macro_chunks(
        self,
        hnet_output: HNetForwardOutput,
        *,
        target_pool: MoEPoolId,
        session_id: int = 1,
        sequence_id: int = 1,
        batch_index: int = 0,
        deep_think: bool = False,
    ) -> tuple[HiveChunkPacket, bytes]:
        """Serialize dual-boundary H-Net macro-chunks into an FP8 SHA-256 wire packet."""
        packet = HiveChunkPacket.from_hnet_output(
            hnet_output,
            target_pool=target_pool,
            session_id=session_id,
            sequence_id=sequence_id,
            batch_index=batch_index,
            deep_think=deep_think,
        )
        return packet, packet.encode()

    def dispatch_packet_to_pool(
        self,
        wire_bytes: bytes,
        registry: FederatedQLoRAMoEPoolRegistry,
    ) -> PacketDispatchResult:
        """Verify SHA-256 wire packet, hot-swap to ``target_pool``, and run forward inference."""
        packet = HiveChunkPacket.decode(wire_bytes)
        chunks_tensor = packet.dequantize_chunks_tensor()
        with registry.hot_swap(packet.target_pool, update_grad_mask=False):
            output = registry(chunks_tensor, pool_id=packet.target_pool)
        wan = packet.compute_wan_reduction()
        return PacketDispatchResult(
            packet=packet,
            target_pool=packet.target_pool,
            output_chunks=output,
            wan_report=wan,
            wire_bytes_len=len(wire_bytes),
        )

    def benchmark_rust_wan_reduction(
        self,
        *,
        original_bytes: int = 8192,
        num_chunks: int = 1130,
        dim: int = 3584,
        lean_tokens: int = 4096,
    ) -> RustChunkRpcBenchmarkResult:
        """Run the compiled Rust ``hivemind-chunk-rpc`` WAN reduction benchmark."""
        return run_rust_chunk_rpc_benchmark(
            original_bytes=original_bytes,
            num_chunks=num_chunks,
            dim=dim,
            lean_tokens=lean_tokens,
            binary_path=self._binary_path,
        )


__all__ = [
    "FLAG_DEEP_THINK_BIFURCATION",
    "FLAG_DUAL_BOUNDARY_SELECTED",
    "FP8_E4M3_MAX_FINITE",
    "FP8_E4M3_MAX_NORMAL_REL_ERR",
    "FP8_E4M3_MIN_NORMAL",
    "PACKET_HEADER_BYTES",
    "PACKET_MAGIC",
    "PACKET_SHA256_BYTES",
    "PACKET_VERSION",
    "POOL_TO_WIRE_ID",
    "WAN_REDUCTION_KPI_PCT",
    "WIRE_ID_TO_POOL",
    "ChunkPacketError",
    "ChunkRpcBinaryError",
    "Fp8QuantErrorStats",
    "HiveChunkPacket",
    "HiveChunkRpcBridge",
    "PacketDispatchResult",
    "RustChunkRpcBenchmarkResult",
    "WanReductionReport",
    "dequantize_chunks_fp8",
    "f32_to_fp16_bits_array",
    "f32_to_fp8_e4m3_array",
    "fp16_bits_to_f32_array",
    "fp8_e4m3_to_f32_array",
    "generate_rust_reference_chunks",
    "measure_fp8_quantization_error",
    "quantize_chunks_fp8",
    "resolve_chunk_rpc_binary",
    "run_rust_chunk_rpc_benchmark",
]
