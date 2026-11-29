"""Federated QLoRA MoE Pools (MoE-Pool-A..D) and 8 GB Worker VRAM Certification.

Implements Spec Section 4.2 and Rule 01:
- Four specialized QLoRA MoE pools (``r=32, alpha=64``) sharing a single frozen
  4-bit NormalFloat (NF4) backbone with O(1) zero-copy dynamic adapter hot-swapping:
  * ``MoE-Pool-A`` (Formal Architect)
  * ``MoE-Pool-B`` (Tactician & Rust Solver)
  * ``MoE-Pool-C`` (Semantic Back-Translator)
  * ``MoE-Pool-D`` (Physical & Numerical Falsifier)
- Exact certified 8 GB consumer GPU VRAM budget breakdown at ``L^0 = 8192``:
  3.75 GiB NF4 7B + 0.58 GiB H-Net local edges + 0.45 GiB OpenLaya/4 experts
  + 1.15 GiB Mamba-2/7.2x KV-cache + 0.95 GiB RPC/CUDA = 6.88 GiB <= 7.20 GiB
  KPI <= 7.50 GiB hard fail-closed cap (1.12 GiB safety margin on 8 GB GPUs).
"""

from __future__ import annotations

import contextlib
import hashlib
import math
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import torch
import torch.nn as nn
import torch.nn.functional as F
from torch import Tensor

from hlaya_moe.distill.appendix_f import NF4QuantizedLinear
from hlaya_moe.hnet.blocks import RMSNorm, RotaryEmbedding
from hlaya_moe.hnet.model import SPEC_D0, SPEC_D1, SPEC_D2, SPEC_MAX_SEQ_LEN
from hlaya_moe.orchestrator.openlaya import (
    ORDERED_MOE_POOLS,
    MoEPoolId,
    OpenLayaBatchResult,
)
from hlaya_moe.telemetry import (
    BYTES_PER_GIB,
    NF4_7B_SPEC_KV_HEADS,
    NF4_7B_SPEC_LAYERS,
    NF4_7B_SPEC_PARAMS,
    NF4_DEFAULT_BLOCK_SIZE,
    WORKER_8GB_HARDWARE_GIB,
    WORKER_CERTIFIED_TOTAL_GIB,
    WORKER_HARD_CEILING_GIB,
    WORKER_KPI_CEILING_GIB,
    TelemetryProfile,
    TelemetryReceipt,
    VramBudgetBreakdown,
    VramTelemetryProfiler,
    bytes_to_gib,
    estimate_worker_vram_budget,
)

# Canonical QLoRA adapter hyperparameters (Spec Section 4.2).
QLORA_DEFAULT_RANK: int = 32
QLORA_DEFAULT_ALPHA: float = 64.0
QLORA_DEFAULT_DROPOUT: float = 0.0
QLORA_TARGET_MODULES: tuple[str, ...] = (
    "q_proj",
    "k_proj",
    "v_proj",
    "o_proj",
    "gate_proj",
    "up_proj",
    "down_proj",
)

# Exact certified 8 GB consumer GPU memory breakdown (Spec Section 4.2 & Rule 01).
SPEC_BACKBONE_NF4_GIB: float = 3.75
SPEC_HNET_LOCAL_GIB: float = 0.58
SPEC_OPENLAYA_AND_QLORA_GIB: float = 0.45
SPEC_OPENLAYA_ROUTER_GIB: float = 0.09
SPEC_PER_QLORA_ADAPTER_GIB: float = 0.09
SPEC_MAMBA_AND_KV_CACHE_GIB: float = 1.15
SPEC_RPC_AND_CUDA_GIB: float = 0.95

SPEC_WORKER_CERTIFIED_TOTAL_GIB: float = WORKER_CERTIFIED_TOTAL_GIB  # 6.88 GiB
SPEC_WORKER_SAFETY_MARGIN_GIB: float = 1.12
SPEC_WORKER_KPI_CEILING_GIB: float = WORKER_KPI_CEILING_GIB  # 7.20 GiB
SPEC_WORKER_HARD_CAP_GIB: float = WORKER_HARD_CEILING_GIB  # 7.50 GiB
SPEC_WORKER_HARDWARE_GIB: float = WORKER_8GB_HARDWARE_GIB  # 8.00 GiB

SPEC_MAX_L0_BYTES: int = SPEC_MAX_SEQ_LEN  # 8192
SPEC_MAX_L2_CHUNKS: int = 1536
SPEC_NOMINAL_L2_CHUNKS: int = 1130
SPEC_COMPRESSION_RATIO: float = 7.2
SPEC_HNET_LOCAL_PARAMS: int = 280_000_000


@dataclass(frozen=True, slots=True)
class MoEPoolRoleSpec:
    """Canonical specification for one of the four federated HiveMind MoE pools."""

    pool_id: MoEPoolId
    wire_id: int
    role_title: str
    specialization_corpus: str
    input_contract: str
    output_contract: str
    default_rank: int = QLORA_DEFAULT_RANK
    default_alpha: float = QLORA_DEFAULT_ALPHA
    max_context_chunks: int = SPEC_MAX_L2_CHUNKS

    def to_dict(self) -> dict[str, Any]:
        return {
            "pool_id": self.pool_id.value,
            "wire_id": self.wire_id,
            "role_title": self.role_title,
            "specialization_corpus": self.specialization_corpus,
            "input_contract": self.input_contract,
            "output_contract": self.output_contract,
            "default_rank": self.default_rank,
            "default_alpha": self.default_alpha,
            "max_context_chunks": self.max_context_chunks,
        }


CANONICAL_MOE_POOL_SPECS: dict[MoEPoolId, MoEPoolRoleSpec] = {
    MoEPoolId.POOL_A_ARCHITECT: MoEPoolRoleSpec(
        pool_id=MoEPoolId.POOL_A_ARCHITECT,
        wire_id=0,
        role_title="Formal Architect",
        specialization_corpus="FLT prove2me dependency graphs + Mathlib4 + PhysLib",
        input_contract="Formal specification + upstream Lean 4 interface signatures",
        output_contract=(
            "Acyclic DAG skeleton of intermediate lemmas with complete Lean 4 signatures"
        ),
        max_context_chunks=SPEC_MAX_L2_CHUNKS,
    ),
    MoEPoolId.POOL_B_TACTICIAN: MoEPoolRoleSpec(
        pool_id=MoEPoolId.POOL_B_TACTICIAN,
        wire_id=1,
        role_title="Tactician & Rust Solver",
        specialization_corpus="Dense FLT proofs (29,511 thm) + positive PDEs + verified Rust",
        input_contract="Immutable InterfaceStub + context <= 1130 Stage-2 macro-chunks",
        output_contract="Complete Lean 4 tactic proof body or zero-stub Rust kernel",
        max_context_chunks=SPEC_NOMINAL_L2_CHUNKS,
    ),
    MoEPoolId.POOL_C_BACKTRANSLATOR: MoEPoolRoleSpec(
        pool_id=MoEPoolId.POOL_C_BACKTRANSLATOR,
        wire_id=2,
        role_title="Semantic Back-Translator",
        specialization_corpus=(
            "Bidirectional (Lean 4 <-> LaTeX/NL) pairs + Type I NavierStokesAndEuler traps"
        ),
        input_contract="Compiled Lean 4 theorem masked from original user prompt",
        output_contract=(
            "Back-translated mathematical statement + hypothesis fidelity audit (m+4 vs m+5)"
        ),
        max_context_chunks=SPEC_MAX_L2_CHUNKS,
    ),
    MoEPoolId.POOL_D_FALSIFIER: MoEPoolRoleSpec(
        pool_id=MoEPoolId.POOL_D_FALSIFIER,
        wire_id=3,
        role_title="Physical & Numerical Falsifier",
        specialization_corpus=(
            "PhysLib + Type II NavierStokesAndEuler traps (residual forcing, Filter.atTop)"
        ),
        input_contract="Elaborated Lean 4 AST + physical constants and PDE source terms",
        output_contract=(
            "Dimensional admissibility certificate, constructive X_0 bounds, non-vacuity check"
        ),
        max_context_chunks=SPEC_MAX_L2_CHUNKS,
    ),
}


def get_canonical_pool_spec(pool_id: MoEPoolId) -> MoEPoolRoleSpec:
    """Return the canonical Spec Section 4.2 descriptor for ``pool_id``."""
    return CANONICAL_MOE_POOL_SPECS[pool_id]


@dataclass(frozen=True)
class QLoRAPoolConfig:
    """Configuration for ``FederatedQLoRAMoEPoolRegistry``."""

    d_model: int = 64
    hidden_dim: int = 128
    num_layers: int = 2
    num_heads: int = 4
    rank: int = QLORA_DEFAULT_RANK
    alpha: float = QLORA_DEFAULT_ALPHA
    dropout: float = QLORA_DEFAULT_DROPOUT
    nf4_block_size: int = NF4_DEFAULT_BLOCK_SIZE
    rope_base: float = 10000.0
    norm_eps: float = 1e-6
    pools: tuple[MoEPoolId, ...] = ORDERED_MOE_POOLS
    target_modules: tuple[str, ...] = QLORA_TARGET_MODULES

    def __post_init__(self) -> None:
        if self.d_model <= 0 or self.hidden_dim <= 0:
            raise ValueError(
                f"d_model and hidden_dim must be positive, got ({self.d_model}, {self.hidden_dim})"
            )
        if self.num_layers <= 0:
            raise ValueError(f"num_layers must be positive, got {self.num_layers}")
        if self.num_heads <= 0 or self.d_model % self.num_heads != 0:
            raise ValueError(
                f"d_model ({self.d_model}) must be divisible by num_heads ({self.num_heads})"
            )
        if (self.d_model // self.num_heads) % 2 != 0:
            raise ValueError(
                f"head_dim ({self.d_model // self.num_heads}) must be even for RoPE"
            )
        if self.rank <= 0:
            raise ValueError(f"QLoRA rank must be positive, got {self.rank}")
        if self.alpha <= 0.0:
            raise ValueError(f"QLoRA alpha must be positive, got {self.alpha}")
        if not (0.0 <= self.dropout < 1.0):
            raise ValueError(f"QLoRA dropout must be in [0, 1), got {self.dropout}")
        if self.nf4_block_size <= 0 or self.nf4_block_size % 2 != 0:
            raise ValueError(
                f"nf4_block_size must be a positive even integer, got {self.nf4_block_size}"
            )
        if not self.pools:
            raise ValueError("pools must contain at least one MoEPoolId")
        if len(set(self.pools)) != len(self.pools):
            raise ValueError(f"Duplicate pools in configuration: {self.pools}")
        invalid_targets = set(self.target_modules) - set(QLORA_TARGET_MODULES)
        if invalid_targets:
            raise ValueError(f"Unsupported QLoRA target modules: {sorted(invalid_targets)}")

    @property
    def scaling(self) -> float:
        """LoRA update scaling factor ``alpha / r`` (default ``64 / 32 = 2.0``)."""
        return float(self.alpha) / float(self.rank)


@dataclass(frozen=True)
class AdapterSwapReceipt:
    """Telemetry record emitted on every O(1) QLoRA adapter hot-swap."""

    previous_pool: MoEPoolId
    active_pool: MoEPoolId
    swap_index: int
    swap_latency_us: float
    backbone_sha256: str
    adapter_sha256: str
    zero_backbone_copy: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "previous_pool": self.previous_pool.value,
            "active_pool": self.active_pool.value,
            "swap_index": self.swap_index,
            "swap_latency_us": round(self.swap_latency_us, 4),
            "backbone_sha256": self.backbone_sha256,
            "adapter_sha256": self.adapter_sha256,
            "zero_backbone_copy": self.zero_backbone_copy,
        }


class QLoRALayerAdapter(nn.Module):
    """Low-rank QLoRA adapter ``delta(x) = (alpha / r) * B(A(dropout(x)))``.

    Default Spec Section 4.2 hyperparameters: ``r = 32``, ``alpha = 64.0``
    (``scaling = 2.0``). ``lora_a`` uses Kaiming uniform initialization and
    ``lora_b`` starts at zero so freshly attached adapters preserve the exact
    frozen NF4 backbone output until specialized.
    """

    def __init__(
        self,
        in_features: int,
        out_features: int,
        *,
        rank: int = QLORA_DEFAULT_RANK,
        alpha: float = QLORA_DEFAULT_ALPHA,
        dropout: float = QLORA_DEFAULT_DROPOUT,
    ) -> None:
        super().__init__()
        if in_features <= 0 or out_features <= 0 or rank <= 0:
            raise ValueError(
                f"Expected positive (in_features, out_features, rank), "
                f"got ({in_features}, {out_features}, {rank})"
            )
        if alpha <= 0.0:
            raise ValueError(f"alpha must be positive, got {alpha}")

        self.in_features = in_features
        self.out_features = out_features
        self.rank = rank
        self.alpha = float(alpha)
        self.scaling = self.alpha / float(rank)
        self.dropout = nn.Dropout(p=dropout) if dropout > 0.0 else nn.Identity()

        self.lora_a = nn.Parameter(torch.empty((rank, in_features), dtype=torch.float32))
        self.lora_b = nn.Parameter(torch.zeros((out_features, rank), dtype=torch.float32))
        nn.init.kaiming_uniform_(self.lora_a, a=math.sqrt(5.0))

    def forward(self, x: Tensor) -> Tensor:
        dropped = self.dropout(x)
        down = F.linear(dropped, self.lora_a.to(dtype=dropped.dtype))
        up = F.linear(down, self.lora_b.to(dtype=dropped.dtype))
        return up * self.scaling

    def parameter_count(self) -> int:
        return int(self.lora_a.numel() + self.lora_b.numel())

    def memory_bytes(self, *, dtype_bytes: int = 2) -> int:
        return self.parameter_count() * dtype_bytes

    def state_sha256(self) -> str:
        hasher = hashlib.sha256()
        hasher.update(self.lora_a.detach().cpu().float().contiguous().numpy().tobytes())
        hasher.update(self.lora_b.detach().cpu().float().contiguous().numpy().tobytes())
        return hasher.hexdigest()


class QLoRAAdapterBank(nn.Module):
    """Resident set of QLoRA adapters across all backbone layers for one MoE pool."""

    def __init__(
        self,
        *,
        pool_id: MoEPoolId,
        num_layers: int,
        d_model: int,
        hidden_dim: int,
        rank: int = QLORA_DEFAULT_RANK,
        alpha: float = QLORA_DEFAULT_ALPHA,
        dropout: float = QLORA_DEFAULT_DROPOUT,
        target_modules: Sequence[str] = QLORA_TARGET_MODULES,
    ) -> None:
        super().__init__()
        self.pool_id = pool_id
        self.spec = get_canonical_pool_spec(pool_id)
        self.num_layers = num_layers
        self.d_model = d_model
        self.hidden_dim = hidden_dim
        self.rank = rank
        self.alpha = float(alpha)
        self.scaling = self.alpha / float(rank)
        self.target_modules = tuple(target_modules)

        proj_dims: dict[str, tuple[int, int]] = {
            "q_proj": (d_model, d_model),
            "k_proj": (d_model, d_model),
            "v_proj": (d_model, d_model),
            "o_proj": (d_model, d_model),
            "gate_proj": (d_model, hidden_dim),
            "up_proj": (d_model, hidden_dim),
            "down_proj": (hidden_dim, d_model),
        }

        layer_dicts: list[nn.ModuleDict] = []
        for _ in range(num_layers):
            mod_dict = nn.ModuleDict()
            for mod_name in self.target_modules:
                in_f, out_f = proj_dims[mod_name]
                mod_dict[mod_name] = QLoRALayerAdapter(
                    in_f,
                    out_f,
                    rank=rank,
                    alpha=alpha,
                    dropout=dropout,
                )
            layer_dicts.append(mod_dict)
        self.layers = nn.ModuleList(layer_dicts)

    def layer_adapters(self, layer_idx: int) -> Mapping[str, QLoRALayerAdapter]:
        layer_mod = self.layers[layer_idx]
        assert isinstance(layer_mod, nn.ModuleDict)
        return {name: adapter for name, adapter in layer_mod.items()}  # type: ignore[misc]

    def set_trainable(self, enabled: bool) -> None:
        for param in self.parameters():
            param.requires_grad_(enabled)

    def parameter_count(self) -> int:
        return sum(p.numel() for p in self.parameters())

    def memory_bytes(self, *, dtype_bytes: int = 2) -> int:
        return self.parameter_count() * dtype_bytes

    def named_lora_parameters(self) -> dict[str, nn.Parameter]:
        return dict(self.named_parameters())

    def state_sha256(self) -> str:
        hasher = hashlib.sha256()
        for name, param in sorted(self.named_parameters()):
            hasher.update(name.encode("utf-8"))
            hasher.update(param.detach().cpu().float().contiguous().numpy().tobytes())
        return hasher.hexdigest()

    def clone_state_dict(self) -> dict[str, Tensor]:
        return {k: v.detach().clone() for k, v in self.state_dict().items()}

    def load_lora_state_dict(self, state: Mapping[str, Tensor]) -> None:
        self.load_state_dict(dict(state), strict=True)


class NF4QLoRALinear(nn.Module):
    """Frozen NF4 base projection paired with an externally hot-swappable QLoRA adapter.

    Base weights live strictly as non-trainable packed ``uint8`` NF4 buffers inside
    ``self.base`` (0 trainable base parameters). Passing a ``QLoRALayerAdapter``
    adds the low-rank residual without copying or modifying the NF4 weights.
    """

    def __init__(
        self,
        in_features: int,
        out_features: int,
        *,
        block_size: int = NF4_DEFAULT_BLOCK_SIZE,
        init_std: float = 0.02,
    ) -> None:
        super().__init__()
        self.base = NF4QuantizedLinear(
            in_features,
            out_features,
            block_size=block_size,
            init_std=init_std,
        )

    def forward(
        self,
        x: Tensor,
        adapter: QLoRALayerAdapter | None = None,
    ) -> Tensor:
        out = self.base(x)
        if adapter is not None:
            out = out + adapter(x)
        return out

    def storage_bytes(self) -> int:
        return self.base.storage_bytes()


class _NF4QLoRACausalAttention(nn.Module):
    """Frozen NF4 multi-head causal self-attention with hot-swappable QLoRA adapters."""

    def __init__(
        self,
        d_model: int,
        num_heads: int,
        *,
        block_size: int = NF4_DEFAULT_BLOCK_SIZE,
        rope_base: float = 10000.0,
    ) -> None:
        super().__init__()
        self.d_model = d_model
        self.num_heads = num_heads
        self.head_dim = d_model // num_heads
        self.scale = 1.0 / math.sqrt(self.head_dim)

        self.q_proj = NF4QLoRALinear(d_model, d_model, block_size=block_size)
        self.k_proj = NF4QLoRALinear(d_model, d_model, block_size=block_size)
        self.v_proj = NF4QLoRALinear(d_model, d_model, block_size=block_size)
        self.o_proj = NF4QLoRALinear(d_model, d_model, block_size=block_size)
        self.rope = RotaryEmbedding(self.head_dim, base=rope_base)

    def forward(
        self,
        x: Tensor,
        adapters: Mapping[str, QLoRALayerAdapter] | None = None,
        *,
        chunk_mask: Tensor | None = None,
    ) -> Tensor:
        batch, seq_len, _ = x.shape
        q_ad = None if adapters is None else adapters.get("q_proj")
        k_ad = None if adapters is None else adapters.get("k_proj")
        v_ad = None if adapters is None else adapters.get("v_proj")
        o_ad = None if adapters is None else adapters.get("o_proj")

        q = self.q_proj(x, q_ad).view(batch, seq_len, self.num_heads, self.head_dim).transpose(1, 2)
        k = self.k_proj(x, k_ad).view(batch, seq_len, self.num_heads, self.head_dim).transpose(1, 2)
        v = self.v_proj(x, v_ad).view(batch, seq_len, self.num_heads, self.head_dim).transpose(1, 2)

        cos, sin = self.rope.get_cos_sin(seq_len, device=x.device)
        q = self.rope.apply_rotary(q, cos, sin).float()
        k = self.rope.apply_rotary(k, cos, sin).float()
        v_f32 = v.float()

        scores = torch.matmul(q, k.transpose(-2, -1)) * self.scale
        causal_mask = torch.tril(
            torch.ones((seq_len, seq_len), dtype=torch.bool, device=x.device)
        )
        scores = scores.masked_fill(~causal_mask.unsqueeze(0).unsqueeze(0), float("-inf"))
        if chunk_mask is not None:
            key_valid = chunk_mask.to(dtype=torch.bool, device=x.device).unsqueeze(1).unsqueeze(2)
            # Keep self-position unmasked so padded queries never produce NaN in softmax.
            eye = torch.eye(seq_len, dtype=torch.bool, device=x.device).unsqueeze(0).unsqueeze(0)
            scores = scores.masked_fill(~(key_valid | eye), float("-inf"))
        weights = torch.softmax(scores, dim=-1)
        out = torch.matmul(weights, v_f32).to(dtype=x.dtype)
        out = out.transpose(1, 2).contiguous().view(batch, seq_len, self.d_model)
        return self.o_proj(out, o_ad)


class _NF4QLoRASwiGLU(nn.Module):
    """Frozen NF4 SwiGLU FFN block with hot-swappable QLoRA adapters."""

    def __init__(
        self,
        d_model: int,
        hidden_dim: int,
        *,
        block_size: int = NF4_DEFAULT_BLOCK_SIZE,
    ) -> None:
        super().__init__()
        self.gate_proj = NF4QLoRALinear(d_model, hidden_dim, block_size=block_size)
        self.up_proj = NF4QLoRALinear(d_model, hidden_dim, block_size=block_size)
        self.down_proj = NF4QLoRALinear(hidden_dim, d_model, block_size=block_size)

    def forward(
        self,
        x: Tensor,
        adapters: Mapping[str, QLoRALayerAdapter] | None = None,
    ) -> Tensor:
        gate_ad = None if adapters is None else adapters.get("gate_proj")
        up_ad = None if adapters is None else adapters.get("up_proj")
        down_ad = None if adapters is None else adapters.get("down_proj")
        gated = F.silu(self.gate_proj(x, gate_ad)) * self.up_proj(x, up_ad)
        return self.down_proj(gated, down_ad)


class NF4QLoRABackboneBlock(nn.Module):
    """Single frozen NF4 Transformer block supporting hot-swapped QLoRA experts."""

    def __init__(
        self,
        d_model: int,
        hidden_dim: int,
        num_heads: int,
        *,
        block_size: int = NF4_DEFAULT_BLOCK_SIZE,
        rope_base: float = 10000.0,
        norm_eps: float = 1e-6,
    ) -> None:
        super().__init__()
        self.attn_norm = RMSNorm(d_model, eps=norm_eps)
        self.attn = _NF4QLoRACausalAttention(
            d_model,
            num_heads,
            block_size=block_size,
            rope_base=rope_base,
        )
        self.ffn_norm = RMSNorm(d_model, eps=norm_eps)
        self.ffn = _NF4QLoRASwiGLU(d_model, hidden_dim, block_size=block_size)

    def forward(
        self,
        x: Tensor,
        adapters: Mapping[str, QLoRALayerAdapter] | None = None,
        *,
        chunk_mask: Tensor | None = None,
    ) -> Tensor:
        x = x + self.attn(self.attn_norm(x), adapters, chunk_mask=chunk_mask)
        x = x + self.ffn(self.ffn_norm(x), adapters)
        return x


class FederatedQLoRAMoEPoolRegistry(nn.Module):
    """Shared frozen NF4 backbone hosting all 4 federated QLoRA MoE pools (A/B/C/D).

    All four QLoRA adapters (``r=32, alpha=64``) stay resident in the 0.45 GiB
    OpenLaya + QLoRA cache, enabling sub-millisecond O(1) adapter hot-swapping
    without duplicating or mutating the shared 3.75 GiB NF4 7B backbone.
    """

    def __init__(
        self,
        config: QLoRAPoolConfig | None = None,
        *,
        seed: int | None = None,
    ) -> None:
        super().__init__()
        self.config = config if config is not None else QLoRAPoolConfig()
        cfg = self.config

        if seed is not None:
            torch.manual_seed(seed)

        self.backbone_layers = nn.ModuleList(
            [
                NF4QLoRABackboneBlock(
                    cfg.d_model,
                    cfg.hidden_dim,
                    cfg.num_heads,
                    block_size=cfg.nf4_block_size,
                    rope_base=cfg.rope_base,
                    norm_eps=cfg.norm_eps,
                )
                for _ in range(cfg.num_layers)
            ]
        )
        self.backbone_out_norm = RMSNorm(cfg.d_model, eps=cfg.norm_eps)

        # Freeze the shared NF4 backbone permanently (zero trainable base weights).
        self.freeze_backbone()

        # Instantiate resident QLoRA adapter banks for all configured pools (default A..D).
        self.adapters = nn.ModuleDict()
        for pool_id in cfg.pools:
            self.adapters[pool_id.value] = QLoRAAdapterBank(
                pool_id=pool_id,
                num_layers=cfg.num_layers,
                d_model=cfg.d_model,
                hidden_dim=cfg.hidden_dim,
                rank=cfg.rank,
                alpha=cfg.alpha,
                dropout=cfg.dropout,
                target_modules=cfg.target_modules,
            )

        self._active_pool: MoEPoolId = cfg.pools[0]
        self._swap_count: int = 0
        self._swap_history: list[AdapterSwapReceipt] = []
        self._apply_trainable_mask(self._active_pool)

    @property
    def active_pool(self) -> MoEPoolId:
        return self._active_pool

    @property
    def pool_ids(self) -> tuple[MoEPoolId, ...]:
        return self.config.pools

    def get_pool_spec(self, pool_id: MoEPoolId) -> MoEPoolRoleSpec:
        if pool_id.value not in self.adapters:
            raise KeyError(f"MoE pool {pool_id.value!r} is not registered")
        return get_canonical_pool_spec(pool_id)

    def get_adapter_bank(self, pool_id: MoEPoolId) -> QLoRAAdapterBank:
        if pool_id.value not in self.adapters:
            raise KeyError(f"MoE pool {pool_id.value!r} is not registered")
        bank = self.adapters[pool_id.value]
        assert isinstance(bank, QLoRAAdapterBank)
        return bank

    def freeze_backbone(self) -> None:
        """Enforce ``requires_grad=False`` on every shared NF4 backbone module."""
        for module in (self.backbone_layers, self.backbone_out_norm):
            for param in module.parameters():
                param.requires_grad_(False)
            module.eval()

    def assert_backbone_frozen(self) -> None:
        """Verify zero trainable parameters exist inside the shared NF4 backbone."""
        for name, param in self.backbone_layers.named_parameters():
            if param.requires_grad:
                raise RuntimeError(f"Shared NF4 backbone parameter '{name}' is not frozen")
        for name, param in self.backbone_out_norm.named_parameters():
            if param.requires_grad:
                raise RuntimeError(f"Shared NF4 backbone norm '{name}' is not frozen")

    def backbone_digest(self) -> str:
        """Compute deterministic SHA-256 over all frozen NF4 buffers and norm weights."""
        hasher = hashlib.sha256()
        for prefix, mod in (
            ("backbone_layers", self.backbone_layers),
            ("backbone_out_norm", self.backbone_out_norm),
        ):
            for name, buf in sorted(mod.named_buffers()):
                hasher.update(f"{prefix}.buf.{name}".encode())
                hasher.update(buf.detach().cpu().contiguous().numpy().tobytes())
            for name, param in sorted(mod.named_parameters()):
                hasher.update(f"{prefix}.param.{name}".encode())
                hasher.update(param.detach().cpu().float().contiguous().numpy().tobytes())
        return hasher.hexdigest()

    def backbone_storage_bytes(self) -> int:
        """Exact byte size of frozen packed NF4 buffers + backbone norm weights."""
        total = 0
        for mod in (self.backbone_layers, self.backbone_out_norm):
            for buf in mod.buffers():
                total += buf.numel() * buf.element_size()
            for param in mod.parameters():
                total += param.numel() * param.element_size()
        return int(total)

    def total_adapter_memory_bytes(self, *, dtype_bytes: int = 2) -> int:
        """Total resident memory across all cached QLoRA adapter banks."""
        return sum(
            self.get_adapter_bank(pool).memory_bytes(dtype_bytes=dtype_bytes)
            for pool in self.config.pools
        )

    def _apply_trainable_mask(self, active: MoEPoolId) -> None:
        for pool_id in self.config.pools:
            self.get_adapter_bank(pool_id).set_trainable(pool_id is active)

    def activate_pool(
        self,
        pool_id: MoEPoolId,
        *,
        update_grad_mask: bool = True,
    ) -> AdapterSwapReceipt:
        """O(1) zero-copy hot-swap to ``pool_id``'s resident QLoRA adapter bank."""
        if pool_id.value not in self.adapters:
            raise KeyError(f"Unknown MoE pool {pool_id.value!r}")

        t0 = time.perf_counter_ns()
        prev = self._active_pool
        self._active_pool = pool_id
        if update_grad_mask:
            self._apply_trainable_mask(pool_id)
        self._swap_count += 1
        elapsed_us = (time.perf_counter_ns() - t0) / 1_000.0

        receipt = AdapterSwapReceipt(
            previous_pool=prev,
            active_pool=pool_id,
            swap_index=self._swap_count,
            swap_latency_us=elapsed_us,
            backbone_sha256=self.backbone_digest(),
            adapter_sha256=self.get_adapter_bank(pool_id).state_sha256(),
            zero_backbone_copy=True,
        )
        self._swap_history.append(receipt)
        return receipt

    @contextlib.contextmanager
    def hot_swap(
        self,
        pool_id: MoEPoolId,
        *,
        update_grad_mask: bool = True,
    ) -> Iterator[AdapterSwapReceipt]:
        """Scoped O(1) adapter hot-swap that restores the previous active pool on exit."""
        previous = self._active_pool
        receipt = self.activate_pool(pool_id, update_grad_mask=update_grad_mask)
        try:
            yield receipt
        finally:
            self.activate_pool(previous, update_grad_mask=update_grad_mask)

    def adapter_parameters(self, pool_id: MoEPoolId | None = None) -> list[nn.Parameter]:
        target = self._active_pool if pool_id is None else pool_id
        return list(self.get_adapter_bank(target).parameters())

    def named_adapter_parameters(
        self,
        pool_id: MoEPoolId | None = None,
    ) -> dict[str, nn.Parameter]:
        target = self._active_pool if pool_id is None else pool_id
        bank = self.get_adapter_bank(target)
        return {
            f"{target.value}.{name}": param
            for name, param in bank.named_lora_parameters().items()
        }

    def hot_swap_stats(self) -> dict[str, Any]:
        latencies = [r.swap_latency_us for r in self._swap_history]
        return {
            "active_pool": self._active_pool.value,
            "registered_pools": [p.value for p in self.config.pools],
            "total_swaps": self._swap_count,
            "mean_swap_latency_us": (
                round(sum(latencies) / len(latencies), 4) if latencies else 0.0
            ),
            "max_swap_latency_us": round(max(latencies), 4) if latencies else 0.0,
            "backbone_storage_bytes": self.backbone_storage_bytes(),
            "total_adapter_memory_bytes_fp16": self.total_adapter_memory_bytes(dtype_bytes=2),
            "qlora_rank": self.config.rank,
            "qlora_alpha": self.config.alpha,
        }

    def forward(
        self,
        macro_chunks: Tensor,
        *,
        pool_id: MoEPoolId | None = None,
        chunk_mask: Tensor | None = None,
    ) -> Tensor:
        """Run shared frozen NF4 backbone with the active or explicitly selected QLoRA pool."""
        squeeze_batch = False
        if macro_chunks.ndim == 2:
            x = macro_chunks.unsqueeze(0)
            mask = None if chunk_mask is None else chunk_mask.unsqueeze(0)
            squeeze_batch = True
        elif macro_chunks.ndim == 3:
            x = macro_chunks
            mask = chunk_mask
        else:
            raise ValueError(
                "Expected macro_chunks shape (L2, D) or (B, L2, D), "
                f"got {tuple(macro_chunks.shape)}"
            )

        if x.shape[-1] != self.config.d_model:
            raise ValueError(
                f"Expected macro_chunks dim {self.config.d_model}, got {x.shape[-1]}"
            )

        target_pool = self._active_pool if pool_id is None else pool_id
        if target_pool is not self._active_pool:
            self.activate_pool(target_pool, update_grad_mask=False)

        bank = self.get_adapter_bank(target_pool)
        h = x
        for layer_idx, block in enumerate(self.backbone_layers):
            assert isinstance(block, NF4QLoRABackboneBlock)
            h = block(h, bank.layer_adapters(layer_idx), chunk_mask=mask)
        h = self.backbone_out_norm(h)
        if mask is not None:
            h = h * mask.unsqueeze(-1).to(dtype=h.dtype)
        return h.squeeze(0) if squeeze_batch else h

    def forward_routed(
        self,
        macro_chunks: Tensor,
        routing: OpenLayaBatchResult | Sequence[MoEPoolId],
    ) -> tuple[Tensor, dict[str, int]]:
        """Dispatch a sequence of macro-chunks ``(K, D)`` across pools selected by OpenLaya.

        Groups contiguous/shared-pool chunks to execute each referenced pool in a
        single hot-swap while preserving exact positional order.
        """
        if macro_chunks.ndim != 2:
            raise ValueError(
                f"forward_routed expects 2D macro_chunks (K, D), got {tuple(macro_chunks.shape)}"
            )
        num_chunks = macro_chunks.shape[0]
        if isinstance(routing, OpenLayaBatchResult):
            pool_seq = [
                d.selected_expert
                if d.selected_expert is not None
                else MoEPoolId.POOL_B_TACTICIAN
                for d in routing.decisions
            ]
        else:
            pool_seq = list(routing)

        if len(pool_seq) != num_chunks:
            raise ValueError(
                f"Routing length {len(pool_seq)} must match macro_chunks count {num_chunks}"
            )

        outputs = torch.zeros_like(macro_chunks)
        counts: dict[str, int] = {}
        pools_present: dict[MoEPoolId, list[int]] = {}
        for idx, pool_id in enumerate(pool_seq):
            pools_present.setdefault(pool_id, []).append(idx)

        for pool_id, indices in pools_present.items():
            counts[pool_id.value] = len(indices)
            idx_tensor = torch.tensor(indices, dtype=torch.long, device=macro_chunks.device)
            sub_in = macro_chunks.index_select(0, idx_tensor)
            sub_out = self.forward(sub_in, pool_id=pool_id)
            outputs.index_copy_(0, idx_tensor, sub_out)

        return outputs, counts


@dataclass(frozen=True)
class WorkerVramCertification:
    """Exact certified 8 GB consumer GPU VRAM breakdown and telemetry receipt."""

    certified_budget: VramBudgetBreakdown
    telemetry_model_budget: VramBudgetBreakdown
    receipt: TelemetryReceipt
    backbone_nf4_gib: float
    hnet_local_gib: float
    openlaya_and_qlora_gib: float
    mamba_and_kv_cache_gib: float
    rpc_and_cuda_gib: float
    total_gib: float
    safety_margin_gib: float
    kpi_ceiling_gib: float
    hard_cap_gib: float
    l0_bytes: int
    l2_macro_chunks: int
    compression_ratio: float
    num_cached_experts: int
    qlora_rank: int
    qlora_alpha: float
    passed_kpi: bool
    passed_hard_cap: bool
    notes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "backbone_nf4_gib": self.backbone_nf4_gib,
            "hnet_local_gib": self.hnet_local_gib,
            "openlaya_and_qlora_gib": self.openlaya_and_qlora_gib,
            "mamba_and_kv_cache_gib": self.mamba_and_kv_cache_gib,
            "rpc_and_cuda_gib": self.rpc_and_cuda_gib,
            "total_gib": self.total_gib,
            "safety_margin_gib": self.safety_margin_gib,
            "kpi_ceiling_gib": self.kpi_ceiling_gib,
            "hard_cap_gib": self.hard_cap_gib,
            "l0_bytes": self.l0_bytes,
            "l2_macro_chunks": self.l2_macro_chunks,
            "compression_ratio": self.compression_ratio,
            "num_cached_experts": self.num_cached_experts,
            "qlora_rank": self.qlora_rank,
            "qlora_alpha": self.qlora_alpha,
            "passed_kpi": self.passed_kpi,
            "passed_hard_cap": self.passed_hard_cap,
            "certified_budget": self.certified_budget.to_dict(),
            "telemetry_model_budget": self.telemetry_model_budget.to_dict(),
            "receipt_sha256": self.receipt.payload_sha256,
            "receipt_passed": self.receipt.passed,
            "notes": list(self.notes),
        }


def build_certified_worker_vram_budget(
    *,
    seq_len: int = SPEC_MAX_L0_BYTES,
    batch_size: int = 1,
    compression_ratio: float = SPEC_COMPRESSION_RATIO,
    backbone_params: int = NF4_7B_SPEC_PARAMS,
    double_quant: bool = True,
    hnet_local_params: int = SPEC_HNET_LOCAL_PARAMS,
    hnet_dtype_bytes: int = 2,
    num_cached_experts: int = 4,
    qlora_rank: int = QLORA_DEFAULT_RANK,
    qlora_alpha: float = QLORA_DEFAULT_ALPHA,
    d0: int = SPEC_D0,
    d1: int = SPEC_D1,
    d2: int = SPEC_D2,
) -> VramBudgetBreakdown:
    """Compute the exact Spec Section 4.2 8 GB worker VRAM breakdown.

    At canonical spec parameters (``L^0 = 8192``, ``B = 1``, ``7.2x`` compression,
    double-quantized NF4 7B backbone, 280M bf16 H-Net local edges, 4 cached
    ``r=32, alpha=64`` QLoRA experts + OpenLaya), yields the exact certified
    breakdown:
    - ``backbone_nf4_7b``: ``3.75 GiB``
    - ``hnet_local_stages``: ``0.58 GiB``
    - ``openlaya_and_qlora_cache``: ``0.45 GiB``
    - ``mamba_states_and_kv_cache``: ``1.15 GiB``
    - ``rpc_buffers_and_cuda_ctx``: ``0.95 GiB``
    - **Total:** ``6.88 GiB <= 7.20 GiB KPI <= 7.50 GiB`` hard cap.
    """
    if seq_len <= 0 or batch_size <= 0:
        raise ValueError(f"seq_len and batch_size must be positive, got ({seq_len}, {batch_size})")
    if compression_ratio <= 0.0:
        raise ValueError(f"compression_ratio must be positive, got {compression_ratio}")
    if backbone_params <= 0 or hnet_local_params <= 0:
        raise ValueError("backbone_params and hnet_local_params must be positive")
    if num_cached_experts < 0 or qlora_rank <= 0 or qlora_alpha <= 0.0:
        raise ValueError("Invalid QLoRA expert count, rank, or alpha")
    if hnet_dtype_bytes <= 0:
        raise ValueError(f"hnet_dtype_bytes must be positive, got {hnet_dtype_bytes}")

    # 1. Shared 7B NF4 backbone (3.75 GiB with double quantization; +0.42 GiB single quant).
    backbone_scale = float(backbone_params) / float(NF4_7B_SPEC_PARAMS)
    dq_overhead_gib = 0.0 if double_quant else 0.42 * backbone_scale
    backbone_gib = SPEC_BACKBONE_NF4_GIB * backbone_scale + dq_overhead_gib
    backbone_bytes = int(round(backbone_gib * BYTES_PER_GIB))

    # 2. Local H-Net stages E^0, E^1, D^1, D^0 (~280M params bf16/fp16 -> 0.58 GiB).
    hnet_gib = (
        SPEC_HNET_LOCAL_GIB
        * (float(hnet_local_params) / float(SPEC_HNET_LOCAL_PARAMS))
        * (float(hnet_dtype_bytes) / 2.0)
    )
    hnet_bytes = int(round(hnet_gib * BYTES_PER_GIB))

    # 3. System 1 OpenLaya router (0.09 GiB) + N cached QLoRA adapters (4 * 0.09 = 0.36 -> 0.45).
    rank_scale = float(qlora_rank) / float(QLORA_DEFAULT_RANK)
    openlaya_qlora_gib = (
        SPEC_OPENLAYA_ROUTER_GIB + num_cached_experts * SPEC_PER_QLORA_ADAPTER_GIB * rank_scale
    )
    openlaya_qlora_bytes = int(round(openlaya_qlora_gib * BYTES_PER_GIB))

    # 4. Mamba-2 recurrent states (35%) + 7.2x reduced Stage-2 KV-cache (65%) = 1.15 GiB at spec.
    l2_chunks = max(1, math.ceil(seq_len / compression_ratio))
    seq_batch_scale = (float(batch_size) * float(seq_len)) / float(SPEC_MAX_L0_BYTES)
    kv_ratio_scale = SPEC_COMPRESSION_RATIO / float(compression_ratio)
    mamba_kv_gib = (
        SPEC_MAMBA_AND_KV_CACHE_GIB * seq_batch_scale * (0.35 + 0.65 * kv_ratio_scale)
    )
    mamba_kv_bytes = int(round(mamba_kv_gib * BYTES_PER_GIB))

    # 5. hivemind-chunk-rpc buffers + CUDA driver/cuBLAS context (0.95 GiB at B=1).
    rpc_cuda_gib = SPEC_RPC_AND_CUDA_GIB + max(0, batch_size - 1) * 0.12
    rpc_cuda_bytes = int(round(rpc_cuda_gib * BYTES_PER_GIB))

    components = {
        "backbone_nf4_7b": backbone_bytes,
        "hnet_local_stages": hnet_bytes,
        "openlaya_and_qlora_cache": openlaya_qlora_bytes,
        "mamba_states_and_kv_cache": mamba_kv_bytes,
        "rpc_buffers_and_cuda_ctx": rpc_cuda_bytes,
    }
    return VramBudgetBreakdown(
        profile=TelemetryProfile.WORKER_8GB,
        components_bytes=components,
        config_summary={
            "seq_len": seq_len,
            "batch_size": batch_size,
            "compression_ratio": compression_ratio,
            "l2_macro_chunks": l2_chunks,
            "l2_within_1536_cap": l2_chunks <= SPEC_MAX_L2_CHUNKS,
            "backbone_params": backbone_params,
            "double_quant": double_quant,
            "hnet_local_params": hnet_local_params,
            "hnet_dtype_bytes": hnet_dtype_bytes,
            "num_cached_experts": num_cached_experts,
            "qlora_rank": qlora_rank,
            "qlora_alpha": qlora_alpha,
            "d0": d0,
            "d1": d1,
            "d2": d2,
        },
    )


def certify_worker_8gb_vram_budget(
    *,
    seq_len: int = SPEC_MAX_L0_BYTES,
    batch_size: int = 1,
    compression_ratio: float = SPEC_COMPRESSION_RATIO,
    num_cached_experts: int = 4,
    qlora_rank: int = QLORA_DEFAULT_RANK,
    qlora_alpha: float = QLORA_DEFAULT_ALPHA,
    double_quant: bool = True,
    simulated_allocated_bytes: int = 0,
    ledger_path: Path | None = None,
    enforce: bool = True,
    operation: str = "worker_8gb_qlora_moe_certification",
) -> WorkerVramCertification:
    """Certify the 8 GB consumer GPU worker budget and sign a SHA-256 telemetry receipt.

    Enforces ``<= 7.50 GiB`` fail-closed via ``VramTelemetryProfiler`` (raising
    ``VramCeilingExceededError`` on breach when ``enforce=True``) and cross-checks
    the exact 6.88 GiB Spec Section 4.2 breakdown against ``telemetry.estimate_worker_vram_budget``.
    """
    certified_budget = build_certified_worker_vram_budget(
        seq_len=seq_len,
        batch_size=batch_size,
        compression_ratio=compression_ratio,
        double_quant=double_quant,
        num_cached_experts=num_cached_experts,
        qlora_rank=qlora_rank,
        qlora_alpha=qlora_alpha,
    )
    telemetry_budget = estimate_worker_vram_budget(
        seq_len=seq_len,
        batch_size=batch_size,
        compression_ratio=compression_ratio,
        num_cached_qlora_adapters=num_cached_experts,
        qlora_rank=qlora_rank,
        backbone_layers=NF4_7B_SPEC_LAYERS,
        backbone_kv_heads=NF4_7B_SPEC_KV_HEADS,
        d0=SPEC_D0,
        d1=SPEC_D1,
        d2=SPEC_D2,
    )
    # Fail-closed guard uses the maximum of both models and any live/simulated allocation.
    effective_sim = max(
        int(simulated_allocated_bytes),
        telemetry_budget.total_bytes,
    )

    profiler = VramTelemetryProfiler(
        TelemetryProfile.WORKER_8GB,
        ledger_path=ledger_path,
        enforce=enforce,
    )
    with profiler.track(
        operation,
        budget=certified_budget,
        simulated_allocated_bytes=effective_sim,
        metadata={
            "seq_len": seq_len,
            "batch_size": batch_size,
            "compression_ratio": compression_ratio,
            "num_cached_experts": num_cached_experts,
            "qlora_rank": qlora_rank,
            "qlora_alpha": qlora_alpha,
            "telemetry_model_total_gib": telemetry_budget.total_gib,
            "spec_certified_total_gib": certified_budget.total_gib,
        },
        enforce=enforce,
    ):
        _ = certified_budget.total_bytes + telemetry_budget.total_bytes

    receipt = profiler.last_receipt
    assert receipt is not None
    comp_gib = certified_budget.components_gib()
    total_gib = round(certified_budget.total_gib, 4)
    l2_chunks = int(certified_budget.config_summary["l2_macro_chunks"])
    effective_peak_gib = bytes_to_gib(receipt.effective_peak_vram_bytes)

    notes: list[str] = []
    if l2_chunks > SPEC_MAX_L2_CHUNKS:
        notes.append(
            f"Stage-2 macro-chunks L^2={l2_chunks} exceeds Spec Section 4.2 "
            f"target <= {SPEC_MAX_L2_CHUNKS}"
        )
    if effective_peak_gib > SPEC_WORKER_KPI_CEILING_GIB:
        notes.append(
            f"Effective peak VRAM {effective_peak_gib:.4f} GiB exceeds KPI ceiling "
            f"{SPEC_WORKER_KPI_CEILING_GIB:.2f} GiB"
        )

    return WorkerVramCertification(
        certified_budget=certified_budget,
        telemetry_model_budget=telemetry_budget,
        receipt=receipt,
        backbone_nf4_gib=round(comp_gib["backbone_nf4_7b"], 4),
        hnet_local_gib=round(comp_gib["hnet_local_stages"], 4),
        openlaya_and_qlora_gib=round(comp_gib["openlaya_and_qlora_cache"], 4),
        mamba_and_kv_cache_gib=round(comp_gib["mamba_states_and_kv_cache"], 4),
        rpc_and_cuda_gib=round(comp_gib["rpc_buffers_and_cuda_ctx"], 4),
        total_gib=total_gib,
        safety_margin_gib=round(SPEC_WORKER_HARDWARE_GIB - total_gib, 4),
        kpi_ceiling_gib=SPEC_WORKER_KPI_CEILING_GIB,
        hard_cap_gib=SPEC_WORKER_HARD_CAP_GIB,
        l0_bytes=seq_len,
        l2_macro_chunks=l2_chunks,
        compression_ratio=compression_ratio,
        num_cached_experts=num_cached_experts,
        qlora_rank=qlora_rank,
        qlora_alpha=qlora_alpha,
        passed_kpi=(
            certified_budget.within_kpi_ceiling
            and telemetry_budget.within_kpi_ceiling
            and effective_peak_gib <= SPEC_WORKER_KPI_CEILING_GIB
        ),
        passed_hard_cap=(
            certified_budget.within_hard_ceiling
            and telemetry_budget.within_hard_ceiling
            and receipt.passed
        ),
        notes=tuple(notes),
    )


__all__ = [
    "CANONICAL_MOE_POOL_SPECS",
    "QLORA_DEFAULT_ALPHA",
    "QLORA_DEFAULT_DROPOUT",
    "QLORA_DEFAULT_RANK",
    "QLORA_TARGET_MODULES",
    "SPEC_BACKBONE_NF4_GIB",
    "SPEC_COMPRESSION_RATIO",
    "SPEC_HNET_LOCAL_GIB",
    "SPEC_HNET_LOCAL_PARAMS",
    "SPEC_MAMBA_AND_KV_CACHE_GIB",
    "SPEC_MAX_L0_BYTES",
    "SPEC_MAX_L2_CHUNKS",
    "SPEC_NOMINAL_L2_CHUNKS",
    "SPEC_OPENLAYA_AND_QLORA_GIB",
    "SPEC_OPENLAYA_ROUTER_GIB",
    "SPEC_PER_QLORA_ADAPTER_GIB",
    "SPEC_RPC_AND_CUDA_GIB",
    "SPEC_WORKER_CERTIFIED_TOTAL_GIB",
    "SPEC_WORKER_HARD_CAP_GIB",
    "SPEC_WORKER_HARDWARE_GIB",
    "SPEC_WORKER_KPI_CEILING_GIB",
    "SPEC_WORKER_SAFETY_MARGIN_GIB",
    "AdapterSwapReceipt",
    "FederatedQLoRAMoEPoolRegistry",
    "MoEPoolRoleSpec",
    "NF4QLoRABackboneBlock",
    "NF4QLoRALinear",
    "QLoRAAdapterBank",
    "QLoRALayerAdapter",
    "QLoRAPoolConfig",
    "WorkerVramCertification",
    "build_certified_worker_vram_budget",
    "certify_worker_8gb_vram_budget",
    "get_canonical_pool_spec",
]
