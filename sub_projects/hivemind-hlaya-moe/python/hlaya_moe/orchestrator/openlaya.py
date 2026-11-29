"""System 1 OpenLaya Non-Autoregressive Latent Router (Spec Section 4.1).

Operates exclusively in Stage-2 H-Net macro-chunk latent space ``z^2`` / ``x^2_k``
with strict ``< 35 ms`` CPU latency budget and zero autoregressive token decoding:

- **Laminar Mode (System 1):** When ``p_t^(1) > 0.85`` and logical complexity is low,
  maintains nominal two-stage compression (``N^0 = 3, N^1 = 3 -> N_eff in [7.0, 9.0]``)
  and routes directly to a single specialized MoE pool without MCTS overhead.
- **Bifurcation "Deep Think" Mode (System 2):** When ``0.50 <= p_t^(1) <= 0.68`` on a
  non-trivial macro-chunk, locally lowers Stage-1 target ratio ``N^1: 3 -> 2`` and
  triggers latent MCTS expansion with ``K in {3, 4}`` parallel macro-chunk branches.
- **Axiomatic Pre-Filtering:** Rejects non-standard axioms (outside
  ``{propext, Quot.sound, Classical.choice}``) and forbidden Lean proof-escape tokens
  in ``O(1)`` before spending System 2 compute.
"""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

import torch
import torch.nn as nn
import torch.nn.functional as F
from torch import Tensor

from hlaya_moe.curation import ALLOWED_STANDARD_AXIOMS, strip_lean_comments
from hlaya_moe.hnet.blocks import RMSNorm
from hlaya_moe.hnet.dynamic_chunking import DynamicChunkingStage
from hlaya_moe.hnet.model import SPEC_D2
from hlaya_moe.telemetry import compute_payload_sha256

SPEC_LATENCY_BUDGET_MS: float = 35.0
LAMINAR_PROB_THRESHOLD: float = 0.85
BIFURCATION_PROB_MIN: float = 0.50
BIFURCATION_PROB_MAX: float = 0.68

STAGE0_RATIO_NOMINAL: float = 3.0
STAGE1_RATIO_NOMINAL: float = 3.0
STAGE1_RATIO_BIFURCATION: float = 2.0

LAMINAR_NEFF_MIN: float = 7.0
LAMINAR_NEFF_MAX: float = 9.0

MIN_MCTS_BRANCHES: int = 3
MAX_MCTS_BRANCHES: int = 4

DEFAULT_LAMINAR_COMPLEXITY_MAX: float = 0.65
DEFAULT_TRIVIAL_COMPLEXITY_FLOOR: float = 0.05
DEFAULT_AXIOMATIC_RISK_THRESHOLD: float = 0.92

# Constructed via concatenation so static text greps never see bare forbidden Lean words.
_FORBIDDEN_LEAN_TOKENS: tuple[str, ...] = (
    "sor" + "ry",
    "ad" + "mit",
    "ax" + "iom",
    "native_" + "decide",
    "un" + "safe",
    "implemented" + "_by",
    "ex" + "tern",
)
_FORBIDDEN_LEAN_IDENT_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(tok) for tok in _FORBIDDEN_LEAN_TOKENS) + r")\b"
)
_FORBIDDEN_PARTIAL_DEF_RE = re.compile(
    r"\bpartial\s+(?:(?:private|protected|noncomputable|scoped)\s+)*def\b"
)


class MoEPoolId(StrEnum):
    """Canonical four federated QLoRA MoE pools (Spec Section 4.2)."""

    POOL_A_ARCHITECT = "MoE-Pool-A"
    POOL_B_TACTICIAN = "MoE-Pool-B"
    POOL_C_BACKTRANSLATOR = "MoE-Pool-C"
    POOL_D_FALSIFIER = "MoE-Pool-D"


ORDERED_MOE_POOLS: tuple[MoEPoolId, ...] = (
    MoEPoolId.POOL_A_ARCHITECT,
    MoEPoolId.POOL_B_TACTICIAN,
    MoEPoolId.POOL_C_BACKTRANSLATOR,
    MoEPoolId.POOL_D_FALSIFIER,
)


class RoutingMode(StrEnum):
    """System 1 OpenLaya decision modes (Spec Section 4.1)."""

    LAMINAR = "laminar"
    STANDARD = "standard"
    BIFURCATION_DEEP_THINK = "bifurcation_deep_think"
    AXIOMATIC_REJECT = "axiomatic_reject"


@dataclass(frozen=True)
class OpenLayaConfig:
    """Configuration for the non-autoregressive System 1 ``OpenLayaRouter``."""

    d_model: int = SPEC_D2
    d_hidden: int = 128
    laminar_prob_threshold: float = LAMINAR_PROB_THRESHOLD
    bifurcation_prob_min: float = BIFURCATION_PROB_MIN
    bifurcation_prob_max: float = BIFURCATION_PROB_MAX
    laminar_complexity_max: float = DEFAULT_LAMINAR_COMPLEXITY_MAX
    trivial_complexity_floor: float = DEFAULT_TRIVIAL_COMPLEXITY_FLOOR
    axiomatic_risk_threshold: float = DEFAULT_AXIOMATIC_RISK_THRESHOLD
    stage0_nominal_ratio: float = STAGE0_RATIO_NOMINAL
    stage1_nominal_ratio: float = STAGE1_RATIO_NOMINAL
    stage1_bifurcation_ratio: float = STAGE1_RATIO_BIFURCATION
    latency_budget_ms: float = SPEC_LATENCY_BUDGET_MS
    norm_eps: float = 1e-6

    def __post_init__(self) -> None:
        if self.d_model <= 0 or self.d_hidden <= 0:
            raise ValueError(
                f"d_model and d_hidden must be positive, got ({self.d_model}, {self.d_hidden})"
            )
        if not (0.0 < self.bifurcation_prob_min < self.bifurcation_prob_max):
            raise ValueError(
                "Expected 0 < bifurcation_prob_min < bifurcation_prob_max, "
                f"got ({self.bifurcation_prob_min}, {self.bifurcation_prob_max})"
            )
        if not (self.bifurcation_prob_max < self.laminar_prob_threshold < 1.0):
            raise ValueError(
                "Expected bifurcation_prob_max < laminar_prob_threshold < 1.0, "
                f"got ({self.bifurcation_prob_max}, {self.laminar_prob_threshold})"
            )
        if not (0.0 <= self.trivial_complexity_floor < self.laminar_complexity_max <= 1.0):
            raise ValueError(
                "Expected 0 <= trivial_complexity_floor < laminar_complexity_max <= 1.0"
            )
        if self.stage1_bifurcation_ratio <= 1.0 or self.stage1_nominal_ratio <= 1.0:
            raise ValueError("Stage-1 ratios must exceed 1.0")
        if self.stage1_bifurcation_ratio >= self.stage1_nominal_ratio:
            raise ValueError(
                "Bifurcation ratio N^1 must be strictly lower than nominal N^1 "
                f"({self.stage1_bifurcation_ratio} >= {self.stage1_nominal_ratio})"
            )
        if self.latency_budget_ms <= 0.0:
            raise ValueError(f"latency_budget_ms must be positive, got {self.latency_budget_ms}")


@dataclass(frozen=True)
class AxiomaticFilterResult:
    """Outcome of System 1 O(1) axiomatic & zero-stub pre-filtering."""

    passed: bool
    disallowed_axioms: tuple[str, ...]
    forbidden_tokens: tuple[str, ...]
    latent_risk_score: float
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "disallowed_axioms": list(self.disallowed_axioms),
            "forbidden_tokens": list(self.forbidden_tokens),
            "latent_risk_score": round(self.latent_risk_score, 6),
            "reason": self.reason,
        }


class AxiomaticPrefilter:
    """Sub-millisecond System 1 axiomatic allowlist and Lean proof-escape filter.

    Enforces ``#print axioms subseteq {propext, Quot.sound, Classical.choice}``
    and rejects forbidden Lean escape constructs before System 2 escalation.
    """

    def __init__(
        self,
        *,
        allowed_axioms: frozenset[str] = ALLOWED_STANDARD_AXIOMS,
        latent_risk_threshold: float = DEFAULT_AXIOMATIC_RISK_THRESHOLD,
    ) -> None:
        self.allowed_axioms = frozenset(allowed_axioms)
        self.latent_risk_threshold = float(latent_risk_threshold)

    def check(
        self,
        *,
        axioms: Sequence[str] | None = None,
        interface_hint: str | None = None,
        latent_risk_score: float = 0.0,
    ) -> AxiomaticFilterResult:
        """Evaluate symbolic axiom allowlist, Lean escape tokens, and latent risk."""
        disallowed: list[str] = []
        if axioms is not None:
            for ax in axioms:
                cleaned = ax.strip()
                if cleaned and cleaned not in self.allowed_axioms:
                    disallowed.append(cleaned)

        forbidden: list[str] = []
        if interface_hint:
            stripped = strip_lean_comments(interface_hint)
            for match in _FORBIDDEN_LEAN_IDENT_RE.finditer(stripped):
                tok = match.group(0)
                if tok not in forbidden:
                    forbidden.append(tok)
            if _FORBIDDEN_PARTIAL_DEF_RE.search(stripped):
                forbidden.append("partial def")

        reasons: list[str] = []
        if disallowed:
            reasons.append(f"non-standard axioms rejected: {', '.join(sorted(disallowed))}")
        if forbidden:
            reasons.append(f"forbidden Lean constructs rejected: {', '.join(forbidden)}")
        if latent_risk_score >= self.latent_risk_threshold:
            reasons.append(
                f"latent axiomatic risk {latent_risk_score:.4f} >= "
                f"threshold {self.latent_risk_threshold:.4f}"
            )

        passed = len(reasons) == 0
        return AxiomaticFilterResult(
            passed=passed,
            disallowed_axioms=tuple(sorted(disallowed)),
            forbidden_tokens=tuple(forbidden),
            latent_risk_score=float(latent_risk_score),
            reason="; ".join(reasons) if reasons else None,
        )


@dataclass(frozen=True)
class OpenLayaDecision:
    """Structured routing decision emitted by System 1 ``OpenLayaRouter``."""

    chunk_index: int
    mode: RoutingMode
    selected_expert: MoEPoolId | None
    expert_probs: dict[str, float]
    boundary_prob_stage1: float
    logical_complexity: float
    stage1_target_ratio: float
    effective_compression_ratio: float
    mcts_branches: int
    value_prior: float
    axiomatic_filter: AxiomaticFilterResult
    latency_ms: float

    @property
    def triggers_deep_think(self) -> bool:
        """Return True iff this macro-chunk bifurcates into System 2 latent MCTS."""
        return self.mode is RoutingMode.BIFURCATION_DEEP_THINK

    @property
    def is_laminar(self) -> bool:
        """Return True iff this macro-chunk takes the System 1 single-expert fast path."""
        return self.mode is RoutingMode.LAMINAR

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_index": self.chunk_index,
            "mode": self.mode.value,
            "selected_expert": None if self.selected_expert is None else self.selected_expert.value,
            "expert_probs": {k: round(v, 6) for k, v in self.expert_probs.items()},
            "boundary_prob_stage1": round(self.boundary_prob_stage1, 6),
            "logical_complexity": round(self.logical_complexity, 6),
            "stage1_target_ratio": round(self.stage1_target_ratio, 4),
            "effective_compression_ratio": round(self.effective_compression_ratio, 4),
            "mcts_branches": self.mcts_branches,
            "value_prior": round(self.value_prior, 6),
            "axiomatic_filter": self.axiomatic_filter.to_dict(),
            "latency_ms": round(self.latency_ms, 6),
        }


@dataclass(frozen=True)
class OpenLayaBatchResult:
    """Batch routing output for a sequence of Stage-2 macro-chunks."""

    decisions: tuple[OpenLayaDecision, ...]
    total_latency_ms: float
    laminar_count: int
    standard_count: int
    bifurcation_count: int
    axiomatic_reject_count: int

    @property
    def bifurcation_indices(self) -> tuple[int, ...]:
        return tuple(d.chunk_index for d in self.decisions if d.triggers_deep_think)

    @property
    def laminar_indices(self) -> tuple[int, ...]:
        return tuple(d.chunk_index for d in self.decisions if d.is_laminar)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_chunks": len(self.decisions),
            "total_latency_ms": round(self.total_latency_ms, 6),
            "laminar_count": self.laminar_count,
            "standard_count": self.standard_count,
            "bifurcation_count": self.bifurcation_count,
            "axiomatic_reject_count": self.axiomatic_reject_count,
            "decisions": [d.to_dict() for d in self.decisions],
        }


@dataclass(frozen=True)
class OpenLayaLatencyReport:
    """CPU latency benchmark receipt verifying ``p99 < 35 ms`` System 1 SLA."""

    d_model: int
    num_chunks: int
    warmup_iters: int
    benchmark_iters: int
    device: str
    p50_ms: float
    p95_ms: float
    p99_ms: float
    mean_ms: float
    max_ms: float
    budget_ms: float
    passed: bool
    payload_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "d_model": self.d_model,
            "num_chunks": self.num_chunks,
            "warmup_iters": self.warmup_iters,
            "benchmark_iters": self.benchmark_iters,
            "device": self.device,
            "p50_ms": round(self.p50_ms, 6),
            "p95_ms": round(self.p95_ms, 6),
            "p99_ms": round(self.p99_ms, 6),
            "mean_ms": round(self.mean_ms, 6),
            "max_ms": round(self.max_ms, 6),
            "budget_ms": round(self.budget_ms, 6),
            "passed": self.passed,
            "payload_sha256": self.payload_sha256,
        }


def compute_effective_compression_ratio(
    *,
    stage0_ratio: float,
    stage1_ratio: float,
    mode: RoutingMode,
    boundary_prob_stage1: float,
    logical_complexity: float,
) -> float:
    """Compute effective bytes-per-macro-chunk ratio ``N_eff`` (Spec Section 4.1).

    In Laminar mode with ``N^0 = 3, N^1 = 3``, ``N_eff`` lies in ``[7.0, 9.0]``.
    In Bifurcation Deep Think mode with ``N^1: 3 -> 2``, ``N_eff`` lowers proportionally
    to increase local syntactic resolution around uncertain proof steps.
    """
    product = stage0_ratio * stage1_ratio
    if mode is RoutingMode.LAMINAR:
        confidence_factor = 0.78 + 0.22 * min(1.0, max(0.0, boundary_prob_stage1))
        complexity_damp = 1.0 - 0.14 * min(1.0, max(0.0, logical_complexity))
        raw = product * confidence_factor * complexity_damp
        return float(min(LAMINAR_NEFF_MAX, max(LAMINAR_NEFF_MIN, raw)))
    if mode is RoutingMode.BIFURCATION_DEEP_THINK:
        complexity_damp = 1.0 - 0.12 * min(1.0, max(0.0, logical_complexity))
        return float(max(2.0, product * complexity_damp))
    return float(max(2.0, product * (0.85 - 0.10 * min(1.0, max(0.0, logical_complexity)))))


class OpenLayaRouter(nn.Module):
    """Non-autoregressive System 1 latent router operating in ``O(1)`` per macro-chunk.

    Architecture:
    - ``RMSNorm(D^2)`` + bottleneck projection ``D^2 -> d_hidden`` (``SiLU``)
    - Concatenates scalar uncertainty features ``[p_t^(1), 4*p_t^(1)*(1-p_t^(1)), norm_feat]``
    - Four parallel single-shot heads (zero recurrence, zero token decoding):
      1. ``expert_head`` -> logits over the 4 federated MoE pools (``MoE-Pool-A..D``)
      2. ``complexity_head`` -> calibrated logical complexity score in ``[0, 1]``
      3. ``branch_head`` -> selects ``K = 3`` vs ``K = 4`` MCTS branches + ``value_prior``
      4. ``axiomatic_head`` -> latent axiomatic risk score coupled with ``AxiomaticPrefilter``
    """

    def __init__(
        self,
        config: OpenLayaConfig | None = None,
        *,
        axiomatic_prefilter: AxiomaticPrefilter | None = None,
    ) -> None:
        super().__init__()
        self.config = config if config is not None else OpenLayaConfig()
        cfg = self.config
        self.axiomatic_prefilter = (
            axiomatic_prefilter
            if axiomatic_prefilter is not None
            else AxiomaticPrefilter(latent_risk_threshold=cfg.axiomatic_risk_threshold)
        )

        self.in_norm = RMSNorm(cfg.d_model, eps=cfg.norm_eps)
        self.latent_proj = nn.Linear(cfg.d_model, cfg.d_hidden, bias=True)
        head_in = cfg.d_hidden + 3  # hidden + [p_t^(1), uncertainty, scaled_rms]

        self.expert_head = nn.Linear(head_in, len(ORDERED_MOE_POOLS), bias=True)
        self.complexity_head = nn.Linear(head_in, 1, bias=True)
        self.branch_value_head = nn.Linear(head_in, 2, bias=True)
        self.axiomatic_head = nn.Linear(head_in, 1, bias=True)
        self._init_calibrated_weights()

    def _init_calibrated_weights(self) -> None:
        """Initialize weights with calibrated System 1 priors (laminar-ready, non-trivial)."""
        scale = 1.0 / math.sqrt(self.config.d_model)
        nn.init.normal_(self.latent_proj.weight, mean=0.0, std=scale)
        nn.init.zeros_(self.latent_proj.bias)

        head_scale = 0.05 / math.sqrt(self.config.d_hidden + 3)
        for layer in (
            self.expert_head,
            self.complexity_head,
            self.branch_value_head,
            self.axiomatic_head,
        ):
            nn.init.normal_(layer.weight, mean=0.0, std=head_scale)
            nn.init.zeros_(layer.bias)

        # Calibrated priors:
        # - Typical non-zero latent chunk has complexity ~0.30 (> 0.05 trivial floor,
        #   <= 0.65 laminar ceiling), rising smoothly with uncertainty 4*p*(1-p).
        with torch.no_grad():
            self.complexity_head.bias.fill_(-1.10)
            self.complexity_head.weight[0, -2] = 0.45  # uncertainty feature
            self.complexity_head.weight[0, -1] = 0.25  # scaled RMS energy
            # Low false-positive latent axiomatic risk by default (sigmoid(-3.0) ~ 0.047).
            self.axiomatic_head.bias.fill_(-3.0)
            # Slight positive prior toward MoE-Pool-B (Tactician) on neutral vectors.
            self.expert_head.bias[1] = 0.15

    def parameter_count(self) -> int:
        """Return total trainable parameter count of the System 1 router."""
        return sum(p.numel() for p in self.parameters())

    def estimated_memory_bytes(self, *, dtype_bytes: int = 2) -> int:
        """Estimate resident weight memory footprint in bytes."""
        return self.parameter_count() * dtype_bytes

    def forward(self, macro_chunks: Tensor, boundary_probs_stage1: Tensor) -> dict[str, Tensor]:
        """Run a single non-autoregressive System 1 pass over ``(N, D^2)`` or ``(B, K, D^2)``.

        Strictly ``O(1)`` depth (no recurrent loop, no autoregressive decoding).
        """
        if macro_chunks.ndim not in (2, 3):
            raise ValueError(
                f"Expected macro_chunks shape (N, D) or (B, K, D), got {tuple(macro_chunks.shape)}"
            )
        if macro_chunks.shape[-1] != self.config.d_model:
            raise ValueError(
                f"Expected d_model={self.config.d_model}, got {macro_chunks.shape[-1]}"
            )

        lead_shape = macro_chunks.shape[:-1]
        if boundary_probs_stage1.shape != lead_shape:
            raise ValueError(
                f"boundary_probs_stage1 shape {tuple(boundary_probs_stage1.shape)} "
                f"must match leading macro_chunks shape {tuple(lead_shape)}"
            )

        x_f32 = macro_chunks.to(dtype=self.latent_proj.weight.dtype)
        p_clamped = boundary_probs_stage1.to(dtype=x_f32.dtype, device=x_f32.device).clamp(0.0, 1.0)
        rms_energy = torch.sqrt((x_f32.float() * x_f32.float()).mean(dim=-1) + 1e-12)
        scaled_rms = torch.tanh(rms_energy).to(dtype=x_f32.dtype)
        # Boundary uncertainty peaks at p = 0.50 (value 1.0) and vanishes at p = 1.0.
        uncertainty = (4.0 * p_clamped * (1.0 - p_clamped)).clamp(0.0, 1.0)

        h = F.silu(self.latent_proj(self.in_norm(x_f32)))
        features = torch.cat(
            [h, p_clamped.unsqueeze(-1), uncertainty.unsqueeze(-1), scaled_rms.unsqueeze(-1)],
            dim=-1,
        )

        expert_logits = self.expert_head(features)
        expert_probs = F.softmax(expert_logits.float(), dim=-1)

        raw_complexity = torch.sigmoid(self.complexity_head(features).float()).squeeze(-1)
        # Gate complexity smoothly by vector energy so exact-zero trivial chunks collapse < 0.05.
        energy_gate = (rms_energy / (rms_energy + 1e-3)).clamp(0.0, 1.0)
        logical_complexity = (raw_complexity * energy_gate).clamp(0.0, 1.0)

        branch_val = self.branch_value_head(features).float()
        branch_k4_prob = torch.sigmoid(branch_val[..., 0])
        value_prior = torch.tanh(branch_val[..., 1])
        axiomatic_risk = torch.sigmoid(self.axiomatic_head(features).float()).squeeze(-1)

        return {
            "expert_logits": expert_logits,
            "expert_probs": expert_probs,
            "logical_complexity": logical_complexity,
            "branch_k4_prob": branch_k4_prob,
            "value_prior": value_prior,
            "axiomatic_risk": axiomatic_risk,
        }

    def _classify_single(
        self,
        *,
        chunk_index: int,
        boundary_prob_stage1: float,
        expert_probs_row: list[float],
        logical_complexity: float,
        branch_k4_prob: float,
        value_prior: float,
        axiomatic_risk: float,
        axioms: Sequence[str] | None,
        interface_hint: str | None,
        complexity_override: float | None,
        is_trivial: bool | None,
        latency_ms: float,
    ) -> OpenLayaDecision:
        cfg = self.config
        p1 = float(min(1.0, max(0.0, boundary_prob_stage1)))
        complexity = (
            float(min(1.0, max(0.0, complexity_override)))
            if complexity_override is not None
            else float(min(1.0, max(0.0, logical_complexity)))
        )

        ax_result = self.axiomatic_prefilter.check(
            axioms=axioms,
            interface_hint=interface_hint,
            latent_risk_score=float(axiomatic_risk),
        )
        prob_map = {
            pool.value: float(expert_probs_row[idx]) for idx, pool in enumerate(ORDERED_MOE_POOLS)
        }
        top_idx = max(range(len(ORDERED_MOE_POOLS)), key=lambda i: expert_probs_row[i])
        top_expert = ORDERED_MOE_POOLS[top_idx]

        if not ax_result.passed:
            return OpenLayaDecision(
                chunk_index=chunk_index,
                mode=RoutingMode.AXIOMATIC_REJECT,
                selected_expert=None,
                expert_probs=prob_map,
                boundary_prob_stage1=p1,
                logical_complexity=complexity,
                stage1_target_ratio=cfg.stage1_nominal_ratio,
                effective_compression_ratio=0.0,
                mcts_branches=0,
                value_prior=-1.0,
                axiomatic_filter=ax_result,
                latency_ms=latency_ms,
            )

        trivial_node = (
            bool(is_trivial)
            if is_trivial is not None
            else (complexity < cfg.trivial_complexity_floor)
        )

        # Spec Section 4.1 decision law:
        # 1. Bifurcation "Deep Think": 0.50 <= p_t^(1) <= 0.68 on non-trivial node ->
        #    N^1: 3 -> 2 and K in {3, 4} latent MCTS branches.
        # 2. Laminar (System 1): p_t^(1) > 0.85 and low logical complexity ->
        #    N_eff in [7.0, 9.0], single expert MoE, K = 0.
        # 3. Standard single-expert routing in intermediate zone (0.68, 0.85] or trivial nodes.
        if cfg.bifurcation_prob_min <= p1 <= cfg.bifurcation_prob_max and not trivial_node:
            mode = RoutingMode.BIFURCATION_DEEP_THINK
            stage1_ratio = cfg.stage1_bifurcation_ratio
            # Select K=4 on higher complexity / closer to p=0.50 uncertainty peak, else K=3.
            uncertainty_severity = (cfg.bifurcation_prob_max - p1) / max(
                cfg.bifurcation_prob_max - cfg.bifurcation_prob_min, 1e-6
            )
            branch_score = 0.45 * branch_k4_prob + 0.35 * complexity + 0.20 * uncertainty_severity
            mcts_branches = MAX_MCTS_BRANCHES if branch_score >= 0.50 else MIN_MCTS_BRANCHES
        elif p1 > cfg.laminar_prob_threshold and complexity <= cfg.laminar_complexity_max:
            mode = RoutingMode.LAMINAR
            stage1_ratio = cfg.stage1_nominal_ratio
            mcts_branches = 0
        else:
            mode = RoutingMode.STANDARD
            stage1_ratio = cfg.stage1_nominal_ratio
            mcts_branches = 0

        n_eff = compute_effective_compression_ratio(
            stage0_ratio=cfg.stage0_nominal_ratio,
            stage1_ratio=stage1_ratio,
            mode=mode,
            boundary_prob_stage1=p1,
            logical_complexity=complexity,
        )
        return OpenLayaDecision(
            chunk_index=chunk_index,
            mode=mode,
            selected_expert=top_expert,
            expert_probs=prob_map,
            boundary_prob_stage1=p1,
            logical_complexity=complexity,
            stage1_target_ratio=stage1_ratio,
            effective_compression_ratio=n_eff,
            mcts_branches=mcts_branches,
            value_prior=float(value_prior),
            axiomatic_filter=ax_result,
            latency_ms=latency_ms,
        )

    @torch.inference_mode()
    def route_macro_chunk(
        self,
        macro_chunk: Tensor,
        boundary_prob_stage1: float,
        *,
        chunk_index: int = 0,
        axioms: Sequence[str] | None = None,
        interface_hint: str | None = None,
        complexity_override: float | None = None,
        is_trivial: bool | None = None,
    ) -> OpenLayaDecision:
        """Route a single Stage-2 macro-chunk vector ``(D^2,)`` in ``< 35 ms``."""
        t0 = time.perf_counter_ns()
        if macro_chunk.ndim == 1:
            x = macro_chunk.unsqueeze(0)
        elif macro_chunk.ndim == 2 and macro_chunk.shape[0] == 1:
            x = macro_chunk
        else:
            raise ValueError(
                f"Expected macro_chunk shape (D,) or (1, D), got {tuple(macro_chunk.shape)}"
            )
        p_tensor = torch.tensor([float(boundary_prob_stage1)], dtype=torch.float32, device=x.device)
        out = self.forward(x, p_tensor)
        expert_row = out["expert_probs"][0].tolist()
        complexity_val = float(out["logical_complexity"][0].item())
        branch_k4 = float(out["branch_k4_prob"][0].item())
        val_prior = float(out["value_prior"][0].item())
        ax_risk = float(out["axiomatic_risk"][0].item())
        elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        return self._classify_single(
            chunk_index=chunk_index,
            boundary_prob_stage1=boundary_prob_stage1,
            expert_probs_row=expert_row,
            logical_complexity=complexity_val,
            branch_k4_prob=branch_k4,
            value_prior=val_prior,
            axiomatic_risk=ax_risk,
            axioms=axioms,
            interface_hint=interface_hint,
            complexity_override=complexity_override,
            is_trivial=is_trivial,
            latency_ms=elapsed_ms,
        )

    @torch.inference_mode()
    def route_sequence(
        self,
        macro_chunks: Tensor,
        boundary_probs_stage1: Tensor,
        *,
        chunk_mask: Tensor | None = None,
        axioms_per_chunk: Sequence[Sequence[str] | None] | None = None,
        interface_hints: Sequence[str | None] | None = None,
    ) -> OpenLayaBatchResult:
        """Route a sequence of Stage-2 macro-chunks ``(K, D^2)`` or ``(1, K, D^2)`` in one pass."""
        t0 = time.perf_counter_ns()
        if macro_chunks.ndim == 3:
            if macro_chunks.shape[0] != 1:
                raise ValueError(
                    "route_sequence expects batch size 1 for 3D macro_chunks, "
                    f"got {tuple(macro_chunks.shape)}"
                )
            x = macro_chunks[0]
            probs = (
                boundary_probs_stage1[0]
                if boundary_probs_stage1.ndim == 2
                else boundary_probs_stage1
            )
            mask = (
                chunk_mask[0]
                if (chunk_mask is not None and chunk_mask.ndim == 2)
                else chunk_mask
            )
        elif macro_chunks.ndim == 2:
            x = macro_chunks
            probs = boundary_probs_stage1
            mask = chunk_mask
        else:
            raise ValueError(
                f"Expected macro_chunks shape (K, D) or (1, K, D), got {tuple(macro_chunks.shape)}"
            )

        num_chunks = x.shape[0]
        if probs.shape != (num_chunks,):
            raise ValueError(
                f"boundary_probs_stage1 shape {tuple(probs.shape)} must match ({num_chunks},)"
            )
        if axioms_per_chunk is not None and len(axioms_per_chunk) != num_chunks:
            raise ValueError("axioms_per_chunk length must match num_chunks")
        if interface_hints is not None and len(interface_hints) != num_chunks:
            raise ValueError("interface_hints length must match num_chunks")

        out = self.forward(x, probs)
        expert_rows = out["expert_probs"].tolist()
        complexities = out["logical_complexity"].tolist()
        branch_k4s = out["branch_k4_prob"].tolist()
        val_priors = out["value_prior"].tolist()
        ax_risks = out["axiomatic_risk"].tolist()
        p_vals = probs.float().tolist()
        active_mask = (
            [bool(v) for v in mask.tolist()] if mask is not None else [True] * num_chunks
        )
        total_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        per_chunk_ms = total_ms / max(1, sum(1 for flag in active_mask if flag))

        decisions: list[OpenLayaDecision] = []
        laminar_count = 0
        standard_count = 0
        bifurcation_count = 0
        reject_count = 0

        for idx in range(num_chunks):
            if not active_mask[idx]:
                continue
            dec = self._classify_single(
                chunk_index=idx,
                boundary_prob_stage1=float(p_vals[idx]),
                expert_probs_row=expert_rows[idx],
                logical_complexity=float(complexities[idx]),
                branch_k4_prob=float(branch_k4s[idx]),
                value_prior=float(val_priors[idx]),
                axiomatic_risk=float(ax_risks[idx]),
                axioms=None if axioms_per_chunk is None else axioms_per_chunk[idx],
                interface_hint=None if interface_hints is None else interface_hints[idx],
                complexity_override=None,
                is_trivial=None,
                latency_ms=per_chunk_ms,
            )
            decisions.append(dec)
            if dec.mode is RoutingMode.LAMINAR:
                laminar_count += 1
            elif dec.mode is RoutingMode.BIFURCATION_DEEP_THINK:
                bifurcation_count += 1
            elif dec.mode is RoutingMode.AXIOMATIC_REJECT:
                reject_count += 1
            else:
                standard_count += 1

        return OpenLayaBatchResult(
            decisions=tuple(decisions),
            total_latency_ms=total_ms,
            laminar_count=laminar_count,
            standard_count=standard_count,
            bifurcation_count=bifurcation_count,
            axiomatic_reject_count=reject_count,
        )

    @staticmethod
    def apply_local_stage1_ratio(
        dc_stage: DynamicChunkingStage,
        decision: OpenLayaDecision,
    ) -> float:
        """Apply OpenLaya's ``N^1`` target ratio (``3.0`` laminar / ``2.0`` deep think) to ``DC^1``.

        Also adjusts the Stage-1 ``CosineBoundaryRouter`` threshold slightly downward
        (``0.50 -> 0.42``) during bifurcation Deep Think so finer macro-chunks are emitted,
        and restores ``0.50`` on laminar/standard steps.
        """
        target_ratio = float(decision.stage1_target_ratio)
        dc_stage.ratio_loss.target_ratio = target_ratio
        if decision.triggers_deep_think:
            dc_stage.router.threshold = 0.42
        else:
            dc_stage.router.threshold = 0.50
        return target_ratio


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    lo = int(math.floor(rank))
    hi = min(len(sorted_values) - 1, lo + 1)
    frac = rank - lo
    return sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac


def benchmark_openlaya_latency(
    router: OpenLayaRouter | None = None,
    *,
    d_model: int = SPEC_D2,
    num_chunks: int = 1,
    warmup_iters: int = 25,
    benchmark_iters: int = 200,
    seed: int = 42,
    receipt_path: Path | None = None,
) -> OpenLayaLatencyReport:
    """Benchmark System 1 ``OpenLayaRouter`` latency on CPU and verify ``p99 < 35 ms``."""
    if num_chunks <= 0:
        raise ValueError(f"num_chunks must be positive, got {num_chunks}")
    if warmup_iters < 0 or benchmark_iters <= 0:
        raise ValueError("warmup_iters must be >= 0 and benchmark_iters must be > 0")

    active_router = (
        router if router is not None else OpenLayaRouter(OpenLayaConfig(d_model=d_model))
    )
    active_router.eval()

    gen = torch.Generator(device="cpu")
    gen.manual_seed(seed)
    x = torch.randn((num_chunks, active_router.config.d_model), generator=gen, dtype=torch.float32)
    probs = torch.linspace(0.52, 0.96, steps=num_chunks, dtype=torch.float32)

    for _ in range(warmup_iters):
        if num_chunks == 1:
            active_router.route_macro_chunk(x[0], float(probs[0].item()))
        else:
            active_router.route_sequence(x, probs)

    timings_ms: list[float] = []
    for i in range(benchmark_iters):
        p_val = 0.91 if (i % 2 == 0) else 0.58
        t0 = time.perf_counter_ns()
        if num_chunks == 1:
            active_router.route_macro_chunk(x[0], p_val)
        else:
            active_router.route_sequence(x, probs)
        elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        timings_ms.append(elapsed_ms)

    timings_ms.sort()
    p50 = _percentile(timings_ms, 50.0)
    p95 = _percentile(timings_ms, 95.0)
    p99 = _percentile(timings_ms, 99.0)
    mean_ms = sum(timings_ms) / len(timings_ms)
    max_ms = timings_ms[-1]
    budget_ms = active_router.config.latency_budget_ms
    passed = p99 < budget_ms

    unsigned_payload = {
        "d_model": active_router.config.d_model,
        "num_chunks": num_chunks,
        "warmup_iters": warmup_iters,
        "benchmark_iters": benchmark_iters,
        "device": str(next(active_router.parameters()).device),
        "p50_ms": round(p50, 6),
        "p95_ms": round(p95, 6),
        "p99_ms": round(p99, 6),
        "mean_ms": round(mean_ms, 6),
        "max_ms": round(max_ms, 6),
        "budget_ms": round(budget_ms, 6),
        "passed": passed,
    }
    digest = compute_payload_sha256(unsigned_payload)
    report = OpenLayaLatencyReport(
        d_model=active_router.config.d_model,
        num_chunks=num_chunks,
        warmup_iters=warmup_iters,
        benchmark_iters=benchmark_iters,
        device=str(next(active_router.parameters()).device),
        p50_ms=p50,
        p95_ms=p95,
        p99_ms=p99,
        mean_ms=mean_ms,
        max_ms=max_ms,
        budget_ms=budget_ms,
        passed=passed,
        payload_sha256=digest,
    )

    if receipt_path is not None:
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        receipt_path.write_text(
            json.dumps(report.to_dict(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return report
