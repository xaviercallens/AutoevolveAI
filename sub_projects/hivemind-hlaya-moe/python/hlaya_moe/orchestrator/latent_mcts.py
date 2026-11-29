"""Latent-Space MCTS Engine over Stage-2 Macro-Chunks (Spec Section 4.1 & 5).

Operates strictly in Stage-2 H-Net macro-chunk latent space ``z_hat^2``:
- Expands ``K in {3, 4}`` parallel macro-chunk branches during OpenLaya Deep Think
  bifurcation (``0.50 <= p_t^(1) <= 0.68``, ``N^1: 3 -> 2``).
- Scores and selects branches via exact PUCT:
  ``PUCT(s, a) = Q(s, a) + c_puct * P(s, a) * sqrt(max(1, N(s))) / (1 + N(s, a))``.
- Evaluates candidate macro-chunk trajectories with StrongGravity tri-axial verifier
  rewards, immediately pruning hard-rejected (unsound / semantic-drift / physically-vacuous)
  and value-dominated branches.
- Enforces **zero raw-token decoding** throughout the entire MCTS expansion/pruning loop;
  raw token decoding is only permitted via ``DeferredTokenDecoderGuard`` AFTER a branch
  achieves StrongGravity acceptance and passes through ``CausalEMASmoother``.
"""

from __future__ import annotations

import hashlib
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import torch
import torch.nn as nn
import torch.nn.functional as F
from torch import Tensor

from hlaya_moe.hnet.blocks import RMSNorm
from hlaya_moe.hnet.dynamic_chunking import CausalEMASmoother
from hlaya_moe.orchestrator.deepseek_dag import (
    DeepSeekDAGPlanner,
    GoalSpecification,
    TypedGoalDAG,
)
from hlaya_moe.orchestrator.openlaya import (
    MAX_MCTS_BRANCHES,
    MIN_MCTS_BRANCHES,
    STAGE1_RATIO_BIFURCATION,
    MoEPoolId,
    OpenLayaDecision,
    OpenLayaRouter,
    RoutingMode,
)

DEFAULT_C_PUCT: float = math.sqrt(2.0)

VERDICT_ACCEPT: str = "ACCEPT"
VERDICT_REJECT_GATE1: str = "[REJECT_GATE1_SOUNDNESS]"
VERDICT_REJECT_SEMANTIC_DRIFT: str = "[REJECT_SEMANTIC_DRIFT]"
VERDICT_REJECT_PHYSICAL_VACUITY: str = "[REJECT_PHYSICAL_VACUITY]"


class UnverifiedBranchDecodeError(RuntimeError):
    """Raised if caller attempts to decode tokens from an unverified/rejected MCTS result."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class LatentSearchError(ValueError):
    """Raised on invalid latent macro-chunk state or MCTS configuration."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def _latent_tensor_digest(chunks: Tensor, selected_probs: Tensor) -> str:
    """Compute a deterministic compact SHA-256 fingerprint of a latent macro-chunk trajectory."""
    hasher = hashlib.sha256()
    hasher.update(chunks.detach().cpu().float().contiguous().numpy().tobytes())
    hasher.update(selected_probs.detach().cpu().float().contiguous().numpy().tobytes())
    return hasher.hexdigest()[:16]


@dataclass(frozen=True)
class LatentMacroState:
    """Pure Stage-2 latent macro-chunk trajectory (zero raw tokens or byte strings)."""

    z2_chunks: Tensor
    selected_probs: Tensor
    stage1_target_ratio: float
    expert_id: MoEPoolId
    branch_path: tuple[int, ...] = ()
    latent_digest: str = ""

    def __post_init__(self) -> None:
        if self.z2_chunks.ndim != 2:
            raise LatentSearchError(
                f"z2_chunks must have shape (L2, D2), got {tuple(self.z2_chunks.shape)}"
            )
        l2 = self.z2_chunks.shape[0]
        if l2 == 0:
            raise LatentSearchError("z2_chunks must contain at least 1 macro-chunk")
        if self.selected_probs.shape != (l2,):
            raise LatentSearchError(
                f"selected_probs shape {tuple(self.selected_probs.shape)} must match ({l2},)"
            )
        if self.stage1_target_ratio <= 1.0:
            raise LatentSearchError(
                f"stage1_target_ratio must be > 1.0, got {self.stage1_target_ratio}"
            )
        if not self.latent_digest:
            object.__setattr__(
                self,
                "latent_digest",
                _latent_tensor_digest(self.z2_chunks, self.selected_probs),
            )

    @property
    def num_chunks(self) -> int:
        return int(self.z2_chunks.shape[0])

    @property
    def d_model(self) -> int:
        return int(self.z2_chunks.shape[1])


@dataclass(frozen=True)
class StrongGravityEvaluation:
    """Tri-axial StrongGravity verifier reward for a latent macro-chunk branch."""

    gate1_syntactic_kernel_passed: bool
    gate2_semantic_fidelity_score: float
    gate3_physical_admissibility_score: float
    hard_rejected: bool
    verdict: str
    reward: float
    reason: str | None = None

    def __post_init__(self) -> None:
        if not (0.0 <= self.gate2_semantic_fidelity_score <= 1.0):
            raise LatentSearchError(
                f"gate2_semantic_fidelity_score must be in [0, 1], "
                f"got {self.gate2_semantic_fidelity_score}"
            )
        if not (0.0 <= self.gate3_physical_admissibility_score <= 1.0):
            raise LatentSearchError(
                f"gate3_physical_admissibility_score must be in [0, 1], "
                f"got {self.gate3_physical_admissibility_score}"
            )
        if not (-1.0 <= self.reward <= 1.0):
            raise LatentSearchError(f"reward must be in [-1, 1], got {self.reward}")

    @property
    def all_gates_passed(self) -> bool:
        """True iff all three StrongGravity gates pass without hard rejection."""
        return (
            not self.hard_rejected
            and self.gate1_syntactic_kernel_passed
            and self.verdict == VERDICT_ACCEPT
        )

    @classmethod
    def from_gate_scores(
        cls,
        *,
        gate1_passed: bool,
        gate2_fidelity: float,
        gate3_admissibility: float,
        gate2_min: float = 0.70,
        gate3_min: float = 0.70,
        reason: str | None = None,
    ) -> StrongGravityEvaluation:
        """Build a standardized tri-axial StrongGravity reward evaluation."""
        g2 = float(min(1.0, max(0.0, gate2_fidelity)))
        g3 = float(min(1.0, max(0.0, gate3_admissibility)))
        if not gate1_passed:
            return cls(
                gate1_syntactic_kernel_passed=False,
                gate2_semantic_fidelity_score=g2,
                gate3_physical_admissibility_score=g3,
                hard_rejected=True,
                verdict=VERDICT_REJECT_GATE1,
                reward=-1.0,
                reason=reason or "Gate 1 syntactic/kernel soundness check failed",
            )
        if g2 < gate2_min:
            return cls(
                gate1_syntactic_kernel_passed=True,
                gate2_semantic_fidelity_score=g2,
                gate3_physical_admissibility_score=g3,
                hard_rejected=True,
                verdict=VERDICT_REJECT_SEMANTIC_DRIFT,
                reward=float(max(-1.0, -0.5 - 0.5 * (1.0 - g2))),
                reason=reason or f"Gate 2 semantic fidelity {g2:.3f} < {gate2_min:.3f}",
            )
        if g3 < gate3_min:
            return cls(
                gate1_syntactic_kernel_passed=True,
                gate2_semantic_fidelity_score=g2,
                gate3_physical_admissibility_score=g3,
                hard_rejected=True,
                verdict=VERDICT_REJECT_PHYSICAL_VACUITY,
                reward=float(max(-1.0, -0.5 - 0.5 * (1.0 - g3))),
                reason=reason or f"Gate 3 physical admissibility {g3:.3f} < {gate3_min:.3f}",
            )

        # Positive reward in (0, 1] scaled smoothly by tri-axial confidence.
        composite = 0.30 + 0.35 * g2 + 0.35 * g3
        reward = float(min(1.0, max(-1.0, 2.0 * composite - 1.0)))
        return cls(
            gate1_syntactic_kernel_passed=True,
            gate2_semantic_fidelity_score=g2,
            gate3_physical_admissibility_score=g3,
            hard_rejected=False,
            verdict=VERDICT_ACCEPT,
            reward=reward,
            reason=reason,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate1_syntactic_kernel_passed": self.gate1_syntactic_kernel_passed,
            "gate2_semantic_fidelity_score": round(self.gate2_semantic_fidelity_score, 6),
            "gate3_physical_admissibility_score": round(self.gate3_physical_admissibility_score, 6),
            "hard_rejected": self.hard_rejected,
            "verdict": self.verdict,
            "reward": round(self.reward, 6),
            "all_gates_passed": self.all_gates_passed,
            "reason": self.reason,
        }


StrongGravityVerifierFn = Callable[[LatentMacroState], StrongGravityEvaluation]
LatentTransitionFn = Callable[
    [LatentMacroState, int], list[tuple[LatentMacroState, float]]
]


def compute_puct_score(
    *,
    q_value: float,
    prior: float,
    parent_visits: int,
    child_visits: int,
    c_puct: float = DEFAULT_C_PUCT,
) -> float:
    """Compute exact PUCT score ``Q(s,a) + c_puct * P(s,a) * sqrt(max(1, N(s))) / (1 + N(s,a))``."""
    if prior < 0.0:
        raise LatentSearchError(f"prior must be non-negative, got {prior}")
    if parent_visits < 0 or child_visits < 0:
        raise LatentSearchError("visit counts must be non-negative")
    if c_puct < 0.0:
        raise LatentSearchError(f"c_puct must be non-negative, got {c_puct}")
    exploration = c_puct * prior * math.sqrt(float(max(1, parent_visits))) / float(1 + child_visits)
    return float(q_value + exploration)


@dataclass(frozen=True)
class LatentMCTSConfig:
    """Configuration for ``LatentMCTSEngine``."""

    c_puct: float = DEFAULT_C_PUCT
    num_simulations: int = 24
    max_depth: int = 3
    default_branching_factor: int = MIN_MCTS_BRANCHES
    fpu_value: float = 0.0
    prune_value_threshold: float = -0.35
    min_visits_before_prune: int = 2
    enable_dominance_pruning: bool = True
    dominance_margin: float = 0.45

    def __post_init__(self) -> None:
        if self.c_puct <= 0.0:
            raise LatentSearchError(f"c_puct must be positive, got {self.c_puct}")
        if self.num_simulations <= 0:
            raise LatentSearchError(
                f"num_simulations must be positive, got {self.num_simulations}"
            )
        if self.max_depth <= 0:
            raise LatentSearchError(f"max_depth must be positive, got {self.max_depth}")
        if self.default_branching_factor not in (MIN_MCTS_BRANCHES, MAX_MCTS_BRANCHES):
            raise LatentSearchError(
                f"default_branching_factor must be in {{{MIN_MCTS_BRANCHES}, {MAX_MCTS_BRANCHES}}}"
                f", got {self.default_branching_factor}"
            )
        if self.min_visits_before_prune <= 0:
            raise LatentSearchError("min_visits_before_prune must be >= 1")


@dataclass
class LatentMCTSNode:
    """Mutable tree node storing latent macro-chunk state and PUCT statistics."""

    node_id: str
    state: LatentMacroState
    prior: float
    parent_id: str | None
    depth: int
    branch_index: int
    visits: int = 0
    value_sum: float = 0.0
    pruned: bool = False
    prune_reason: str | None = None
    evaluation: StrongGravityEvaluation | None = None
    children: list[LatentMCTSNode] = field(default_factory=list)

    @property
    def mean_value(self) -> float:
        return self.value_sum / self.visits if self.visits > 0 else 0.0

    @property
    def is_expanded(self) -> bool:
        return len(self.children) > 0

    def active_children(self) -> list[LatentMCTSNode]:
        return [child for child in self.children if not child.pruned]

    def summary_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "depth": self.depth,
            "branch_index": self.branch_index,
            "branch_path": list(self.state.branch_path),
            "prior": round(self.prior, 6),
            "visits": self.visits,
            "mean_value": round(self.mean_value, 6),
            "pruned": self.pruned,
            "prune_reason": self.prune_reason,
            "num_chunks": self.state.num_chunks,
            "latent_digest": self.state.latent_digest,
            "evaluation": None if self.evaluation is None else self.evaluation.to_dict(),
        }


class LatentBranchTransition(nn.Module):
    """Pure Stage-2 latent macro-chunk expander generating ``K in {3, 4}`` distinct branches.

    Never touches any byte vocabulary, tokenizer, or H-Net decoder; appends one new
    Stage-2 latent macro-chunk ``z^2_{L+1}`` per branch directly in ``R^{D^2}``.
    """

    def __init__(
        self,
        d_model: int,
        *,
        max_branches: int = MAX_MCTS_BRANCHES,
        norm_eps: float = 1e-6,
    ) -> None:
        super().__init__()
        if d_model <= 0:
            raise LatentSearchError(f"d_model must be positive, got {d_model}")
        if max_branches < MAX_MCTS_BRANCHES:
            raise LatentSearchError(
                f"max_branches must be >= {MAX_MCTS_BRANCHES}, got {max_branches}"
            )
        self.d_model = d_model
        self.max_branches = max_branches
        self.norm = RMSNorm(d_model, eps=norm_eps)
        self.branch_projs = nn.ModuleList(
            [nn.Linear(d_model, d_model, bias=True) for _ in range(max_branches)]
        )
        self.prior_head = nn.Linear(d_model, max_branches, bias=True)
        self._init_diverse_branches()

    def _init_diverse_branches(self) -> None:
        """Initialize distinct residual branch projections so proposals diverge cleanly."""
        with torch.no_grad():
            for idx, proj in enumerate(self.branch_projs):
                gen = torch.Generator(device="cpu")
                gen.manual_seed(10_007 + idx * 997)
                w = torch.randn((self.d_model, self.d_model), generator=gen) * (
                    0.35 / math.sqrt(self.d_model)
                )
                # Preserve residual anchor + branch-distinct rotational perturbation.
                proj.weight.copy_(0.80 * torch.eye(self.d_model) + w)
                bias_dir = torch.randn((self.d_model,), generator=gen) * 0.05
                proj.bias.copy_(bias_dir)
            nn.init.normal_(self.prior_head.weight, mean=0.0, std=0.05 / math.sqrt(self.d_model))
            self.prior_head.bias.copy_(
                torch.tensor([0.20, 0.10, 0.0, -0.05][: self.max_branches], dtype=torch.float32)
            )

    @torch.inference_mode()
    def expand(
        self,
        parent: LatentMacroState,
        branching_factor: int,
    ) -> list[tuple[LatentMacroState, float]]:
        """Propose ``branching_factor`` (3 or 4) child latent states and normalized priors."""
        if branching_factor not in (MIN_MCTS_BRANCHES, MAX_MCTS_BRANCHES):
            raise LatentSearchError(
                f"branching_factor must be in {{{MIN_MCTS_BRANCHES}, {MAX_MCTS_BRANCHES}}}, "
                f"got {branching_factor}"
            )
        if parent.d_model != self.d_model:
            raise LatentSearchError(
                f"Expected parent d_model={self.d_model}, got {parent.d_model}"
            )

        last_chunk = self.norm(parent.z2_chunks[-1:].float())  # (1, D^2)
        prior_logits = self.prior_head(last_chunk)[0, :branching_factor]
        priors = F.softmax(prior_logits, dim=-1).tolist()

        # Under bifurcation N^1: 3 -> 2, appended macro-chunks carry P_k in [0.50, 0.68].
        children: list[tuple[LatentMacroState, float]] = []
        for idx in range(branching_factor):
            next_chunk = self.norm(self.branch_projs[idx](last_chunk)).to(
                dtype=parent.z2_chunks.dtype
            )
            child_chunks = torch.cat([parent.z2_chunks, next_chunk], dim=0)
            p_new = float(min(0.68, max(0.50, 0.54 + 0.04 * idx)))
            next_prob = torch.tensor(
                [p_new],
                dtype=parent.selected_probs.dtype,
                device=parent.selected_probs.device,
            )
            child_probs = torch.cat([parent.selected_probs, next_prob], dim=0)
            child_state = LatentMacroState(
                z2_chunks=child_chunks,
                selected_probs=child_probs,
                stage1_target_ratio=STAGE1_RATIO_BIFURCATION,
                expert_id=parent.expert_id,
                branch_path=(*parent.branch_path, idx),
            )
            children.append((child_state, float(priors[idx])))
        return children


class LatentStrongGravityVerifier:
    """Default deterministic tri-axial latent verifier for Stage-2 macro-chunk trajectories.

    Measures:
    - Gate 1 (finite, bounded norm, causal non-degenerate trajectory -> syntactic kernel proxy)
    - Gate 2 (cosine semantic alignment against a frozen reference interface embedding)
    - Gate 3 (bounded latent energy & smooth step norm -> physical admissibility proxy)
    """

    def __init__(
        self,
        *,
        target_latent: Tensor | None = None,
        max_chunk_norm: float = 250.0,
        gate2_min_fidelity: float = 0.60,
        gate3_min_admissibility: float = 0.60,
    ) -> None:
        self.target_latent = (
            target_latent.detach().float().clone() if target_latent is not None else None
        )
        self.max_chunk_norm = float(max_chunk_norm)
        self.gate2_min_fidelity = float(gate2_min_fidelity)
        self.gate3_min_admissibility = float(gate3_min_admissibility)

    def __call__(self, state: LatentMacroState) -> StrongGravityEvaluation:
        z = state.z2_chunks.detach().float()
        finite_ok = bool(torch.isfinite(z).all().item())
        max_norm = float(z.norm(dim=-1).max().item()) if finite_ok else float("inf")
        gate1_passed = finite_ok and (0.0 < max_norm <= self.max_chunk_norm)

        if not gate1_passed:
            return StrongGravityEvaluation.from_gate_scores(
                gate1_passed=False,
                gate2_fidelity=0.0,
                gate3_admissibility=0.0,
                gate2_min=self.gate2_min_fidelity,
                gate3_min=self.gate3_min_admissibility,
                reason=f"Non-finite or unbounded latent norm ({max_norm:.3f})",
            )

        # Gate 2: semantic fidelity via cosine coherence with frozen anchor/root state.
        anchor = (
            self.target_latent.to(device=z.device)
            if self.target_latent is not None
            else z[0]
        )
        cos_sim = float(F.cosine_similarity(z[-1].unsqueeze(0), anchor.unsqueeze(0)).item())
        gate2_fidelity = 0.5 * (cos_sim + 1.0)

        # Gate 3: physical/numerical stability via bounded latent drift between final chunks.
        if z.shape[0] >= 2:
            step_delta = float((z[-1] - z[-2]).norm().item())
            base_norm = max(float(z[-2].norm().item()), 1e-6)
            rel_drift = step_delta / base_norm
            gate3_admissibility = float(math.exp(-0.25 * rel_drift))
        else:
            gate3_admissibility = 0.95

        return StrongGravityEvaluation.from_gate_scores(
            gate1_passed=True,
            gate2_fidelity=gate2_fidelity,
            gate3_admissibility=gate3_admissibility,
            gate2_min=self.gate2_min_fidelity,
            gate3_min=self.gate3_min_admissibility,
        )


class DeferredTokenDecoderGuard:
    """Tracks and enforces zero raw-token decoding until final StrongGravity acceptance.

    Any attempt to call ``decode()`` while ``search_active`` is ``True`` or on an
    unaccepted ``MCTSSearchResult`` fails closed with ``UnverifiedBranchDecodeError``.
    """

    def __init__(self, decode_fn: Callable[[Tensor, Tensor], bytes | str]) -> None:
        self._decode_fn = decode_fn
        self._decode_calls: int = 0
        self._search_active: bool = False

    @property
    def decode_calls(self) -> int:
        return self._decode_calls

    @property
    def search_active(self) -> bool:
        return self._search_active

    def enter_search(self) -> None:
        self._search_active = True

    def exit_search(self) -> None:
        self._search_active = False

    def decode(self, result: MCTSSearchResult) -> bytes | str:
        """Decode accepted smoothed latent macro-chunks into raw tokens/bytes."""
        if self._search_active:
            raise UnverifiedBranchDecodeError(
                "Forbidden raw-token decoding attempted while LatentMCTSEngine search is active"
            )
        if not result.accepted or result.smoothed_latent_chunks is None:
            raise UnverifiedBranchDecodeError(
                "Cannot decode raw tokens: MCTS search did not produce a StrongGravity-accepted "
                "branch"
            )
        if result.best_evaluation is None or not result.best_evaluation.all_gates_passed:
            raise UnverifiedBranchDecodeError(
                "Cannot decode raw tokens: winning branch failed StrongGravity tri-axial gate"
            )
        self._decode_calls += 1
        return self._decode_fn(result.smoothed_latent_chunks, result.best_state.selected_probs)


@dataclass(frozen=True)
class MCTSSearchResult:
    """Final verified output of ``LatentMCTSEngine.search``."""

    accepted: bool
    best_node_id: str | None
    best_state: LatentMacroState
    best_evaluation: StrongGravityEvaluation | None
    smoothed_latent_chunks: Tensor | None
    total_simulations: int
    expanded_nodes: int
    pruned_nodes: int
    pruned_node_ids: tuple[str, ...]
    root_branching_factor: int
    stage1_target_ratio: float
    token_decode_calls_during_search: int
    decoded_during_search: bool
    root_children_stats: tuple[dict[str, Any], ...]
    latency_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "best_node_id": self.best_node_id,
            "best_branch_path": list(self.best_state.branch_path),
            "best_latent_digest": self.best_state.latent_digest,
            "best_evaluation": (
                None if self.best_evaluation is None else self.best_evaluation.to_dict()
            ),
            "has_smoothed_latent_chunks": self.smoothed_latent_chunks is not None,
            "total_simulations": self.total_simulations,
            "expanded_nodes": self.expanded_nodes,
            "pruned_nodes": self.pruned_nodes,
            "pruned_node_ids": list(self.pruned_node_ids),
            "root_branching_factor": self.root_branching_factor,
            "stage1_target_ratio": self.stage1_target_ratio,
            "token_decode_calls_during_search": self.token_decode_calls_during_search,
            "decoded_during_search": self.decoded_during_search,
            "root_children_stats": list(self.root_children_stats),
            "latency_ms": round(self.latency_ms, 6),
        }


class LatentMCTSEngine:
    """PUCT + StrongGravity Latent MCTS Engine operating strictly on Stage-2 macro-chunks.

    Spec Section 4.1 & 5 invariants:
    - Tree search operates exclusively on ``z_hat^2`` macro-chunks with ``K in {3, 4}``.
    - Branches are selected by PUCT and pruned on hard StrongGravity rejections or
      value dominance without decoding any raw tokens during search.
    - Only an accepted branch passing all 3 StrongGravity gates is merged through
      H-Net's ``CausalEMASmoother`` for final downstream decoding.
    """

    def __init__(
        self,
        d_model: int,
        *,
        config: LatentMCTSConfig | None = None,
        transition: LatentBranchTransition | None = None,
        default_verifier: StrongGravityVerifierFn | None = None,
    ) -> None:
        self.d_model = d_model
        self.config = config if config is not None else LatentMCTSConfig()
        self.transition = (
            transition if transition is not None else LatentBranchTransition(d_model)
        )
        self.default_verifier: StrongGravityVerifierFn = (
            default_verifier if default_verifier is not None else LatentStrongGravityVerifier()
        )
        self.smoother = CausalEMASmoother()

    def _select_child_puct(self, node: LatentMCTSNode) -> LatentMCTSNode | None:
        candidates = node.active_children()
        if not candidates:
            return None
        cfg = self.config
        best_child: LatentMCTSNode | None = None
        best_score = float("-inf")
        for child in candidates:
            q_val = child.mean_value if child.visits > 0 else cfg.fpu_value
            score = compute_puct_score(
                q_value=q_val,
                prior=child.prior,
                parent_visits=node.visits,
                child_visits=child.visits,
                c_puct=cfg.c_puct,
            )
            if score > best_score:
                best_score = score
                best_child = child
        return best_child

    def _prune_siblings(self, parent: LatentMCTSNode, pruned_ids: list[str]) -> None:
        """Prune clearly dominated or sub-threshold children after sufficient visits."""
        cfg = self.config
        active = parent.active_children()
        if len(active) <= 1:
            return

        visited_active = [c for c in active if c.visits >= cfg.min_visits_before_prune]
        best_q = max((c.mean_value for c in visited_active), default=None)

        for child in list(active):
            if child.visits < cfg.min_visits_before_prune:
                continue
            if child.mean_value < cfg.prune_value_threshold:
                child.pruned = True
                child.prune_reason = (
                    f"mean_value {child.mean_value:.3f} < threshold "
                    f"{cfg.prune_value_threshold:.3f}"
                )
                pruned_ids.append(child.node_id)
                continue
            if (
                cfg.enable_dominance_pruning
                and best_q is not None
                and len(parent.active_children()) > 1
                and (best_q - child.mean_value) > cfg.dominance_margin
            ):
                child.pruned = True
                child.prune_reason = (
                    f"dominated by sibling (best_q={best_q:.3f}, q={child.mean_value:.3f})"
                )
                pruned_ids.append(child.node_id)

    def search(
        self,
        root_chunks: Tensor,
        root_selected_probs: Tensor,
        *,
        decision: OpenLayaDecision | None = None,
        branching_factor: int | None = None,
        verifier: StrongGravityVerifierFn | None = None,
        transition_fn: LatentTransitionFn | None = None,
        decoder_guard: DeferredTokenDecoderGuard | None = None,
    ) -> MCTSSearchResult:
        """Run latent-space PUCT MCTS over Stage-2 macro-chunks with zero token decoding."""
        t0 = time.perf_counter_ns()
        cfg = self.config
        active_verifier = verifier if verifier is not None else self.default_verifier

        if decision is not None:
            resolved_k = (
                decision.mcts_branches
                if decision.mcts_branches in (MIN_MCTS_BRANCHES, MAX_MCTS_BRANCHES)
                else cfg.default_branching_factor
            )
            stage1_ratio = (
                decision.stage1_target_ratio
                if decision.triggers_deep_think
                else STAGE1_RATIO_BIFURCATION
            )
            expert_id = (
                decision.selected_expert
                if decision.selected_expert is not None
                else MoEPoolId.POOL_B_TACTICIAN
            )
        else:
            resolved_k = (
                branching_factor if branching_factor is not None else cfg.default_branching_factor
            )
            stage1_ratio = STAGE1_RATIO_BIFURCATION
            expert_id = MoEPoolId.POOL_B_TACTICIAN

        if branching_factor is not None:
            resolved_k = branching_factor
        if resolved_k not in (MIN_MCTS_BRANCHES, MAX_MCTS_BRANCHES):
            raise LatentSearchError(
                f"Latent MCTS branching factor K must be in "
                f"{{{MIN_MCTS_BRANCHES}, {MAX_MCTS_BRANCHES}}}, got {resolved_k}"
            )

        if root_chunks.ndim == 3:
            if root_chunks.shape[0] != 1:
                raise LatentSearchError(
                    f"Expected batch size 1 for 3D root_chunks, got {tuple(root_chunks.shape)}"
                )
            chunks_2d = root_chunks[0].detach()
            probs_1d = (
                root_selected_probs[0].detach()
                if root_selected_probs.ndim == 2
                else root_selected_probs.detach()
            )
        elif root_chunks.ndim == 2:
            chunks_2d = root_chunks.detach()
            probs_1d = root_selected_probs.detach()
        else:
            raise LatentSearchError(
                f"Expected root_chunks shape (L2, D2) or (1, L2, D2), "
                f"got {tuple(root_chunks.shape)}"
            )

        root_state = LatentMacroState(
            z2_chunks=chunks_2d,
            selected_probs=probs_1d,
            stage1_target_ratio=stage1_ratio,
            expert_id=expert_id,
            branch_path=(),
        )
        root = LatentMCTSNode(
            node_id="root",
            state=root_state,
            prior=1.0,
            parent_id=None,
            depth=0,
            branch_index=0,
        )

        decode_calls_before = decoder_guard.decode_calls if decoder_guard is not None else 0
        if decoder_guard is not None:
            decoder_guard.enter_search()

        all_nodes: list[LatentMCTSNode] = [root]
        pruned_ids: list[str] = []
        expanded_nodes = 0
        simulations_run = 0
        node_counter = 0

        try:
            for _ in range(cfg.num_simulations):
                simulations_run += 1
                path: list[LatentMCTSNode] = [root]
                curr = root

                # 1. Selection via PUCT over non-pruned latent children.
                while curr.is_expanded and curr.depth < cfg.max_depth:
                    next_node = self._select_child_puct(curr)
                    if next_node is None:
                        if curr is not root and not curr.pruned:
                            curr.pruned = True
                            curr.prune_reason = "all child branches pruned"
                            pruned_ids.append(curr.node_id)
                        break
                    curr = next_node
                    path.append(curr)

                if curr.pruned:
                    for parent in path[:-1]:
                        if (
                            parent is not root
                            and parent.is_expanded
                            and not parent.active_children()
                            and not parent.pruned
                        ):
                            parent.pruned = True
                            parent.prune_reason = "all child branches pruned"
                            pruned_ids.append(parent.node_id)
                    if root.is_expanded and not root.active_children():
                        break
                    continue

                # 2. Expansion in Stage-2 latent macro-chunk space (zero token decoding).
                # Evaluate a freshly visited non-root leaf BEFORE expanding it so hard-rejected
                # branches (Gate 1/2/3) are pruned immediately without wasting child expansions.
                leaf = curr
                should_expand = (
                    not leaf.pruned
                    and not leaf.is_expanded
                    and leaf.depth < cfg.max_depth
                    and (leaf is root or leaf.visits > 0)
                )
                if should_expand:
                    if transition_fn is not None:
                        proposals = transition_fn(leaf.state, resolved_k)
                    else:
                        proposals = self.transition.expand(leaf.state, resolved_k)

                    if len(proposals) != resolved_k:
                        raise LatentSearchError(
                            f"Transition produced {len(proposals)} branches, expected {resolved_k}"
                        )
                    prior_sum = sum(max(0.0, float(p)) for _, p in proposals)
                    norm_denom = prior_sum if prior_sum > 0.0 else float(resolved_k)

                    for b_idx, (child_state, raw_prior) in enumerate(proposals):
                        node_counter += 1
                        norm_prior = (
                            max(0.0, float(raw_prior)) / norm_denom
                            if prior_sum > 0.0
                            else 1.0 / float(resolved_k)
                        )
                        child = LatentMCTSNode(
                            node_id=f"n{node_counter}_d{leaf.depth + 1}_b{b_idx}",
                            state=child_state,
                            prior=norm_prior,
                            parent_id=leaf.node_id,
                            depth=leaf.depth + 1,
                            branch_index=b_idx,
                        )
                        leaf.children.append(child)
                        all_nodes.append(child)
                        expanded_nodes += 1

                    # Pick first unvisited child with highest PUCT for evaluation.
                    selected_child = self._select_child_puct(leaf)
                    if selected_child is not None:
                        leaf = selected_child
                        path.append(leaf)

                # 3. StrongGravity tri-axial evaluation & hard epistemic pruning.
                evaluation = active_verifier(leaf.state)
                leaf.evaluation = evaluation
                reward = evaluation.reward

                if evaluation.hard_rejected and not leaf.pruned:
                    leaf.pruned = True
                    leaf.prune_reason = evaluation.verdict
                    pruned_ids.append(leaf.node_id)

                # 4. Backpropagation up to root.
                for node in path:
                    node.visits += 1
                    node.value_sum += reward

                # 5. Value-threshold & sibling dominance pruning along traversed parents.
                for parent in path[:-1]:
                    self._prune_siblings(parent, pruned_ids)

                # Early halt if all root branches have been pruned.
                if root.is_expanded and not root.active_children():
                    break
        finally:
            if decoder_guard is not None:
                decoder_guard.exit_search()

        decode_calls_during = (
            (decoder_guard.decode_calls - decode_calls_before)
            if decoder_guard is not None
            else 0
        )

        # Select winning non-pruned evaluated descendant passing all 3 StrongGravity gates.
        accepted_candidates = [
            n
            for n in all_nodes
            if n is not root
            and not n.pruned
            and n.evaluation is not None
            and n.evaluation.all_gates_passed
        ]
        elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        root_stats = tuple(c.summary_dict() for c in root.children)

        if accepted_candidates:
            best_node = max(
                accepted_candidates,
                key=lambda n: (
                    n.evaluation.reward if n.evaluation is not None else -1.0,
                    n.mean_value,
                    n.visits,
                    n.depth,
                ),
            )
            # Spec Section 5: merge ONLY StrongGravity-accepted branch into CausalEMASmoother.
            smoothed = self.smoother(
                best_node.state.z2_chunks.unsqueeze(0),
                best_node.state.selected_probs.unsqueeze(0),
            )[0]
            return MCTSSearchResult(
                accepted=True,
                best_node_id=best_node.node_id,
                best_state=best_node.state,
                best_evaluation=best_node.evaluation,
                smoothed_latent_chunks=smoothed,
                total_simulations=simulations_run,
                expanded_nodes=expanded_nodes,
                pruned_nodes=len(pruned_ids),
                pruned_node_ids=tuple(pruned_ids),
                root_branching_factor=resolved_k,
                stage1_target_ratio=stage1_ratio,
                token_decode_calls_during_search=decode_calls_during,
                decoded_during_search=decode_calls_during > 0,
                root_children_stats=root_stats,
                latency_ms=elapsed_ms,
            )

        # No branch passed StrongGravity: do NOT smooth or accept.
        fallback_eval = (
            root.children[0].evaluation
            if root.children and root.children[0].evaluation is not None
            else active_verifier(root.state)
        )
        return MCTSSearchResult(
            accepted=False,
            best_node_id=None,
            best_state=root.state,
            best_evaluation=fallback_eval,
            smoothed_latent_chunks=None,
            total_simulations=simulations_run,
            expanded_nodes=expanded_nodes,
            pruned_nodes=len(pruned_ids),
            pruned_node_ids=tuple(pruned_ids),
            root_branching_factor=resolved_k,
            stage1_target_ratio=stage1_ratio,
            token_decode_calls_during_search=decode_calls_during,
            decoded_during_search=decode_calls_during > 0,
            root_children_stats=root_stats,
            latency_ms=elapsed_ms,
        )

    @staticmethod
    def decode_accepted_result(
        result: MCTSSearchResult,
        decoder_guard: DeferredTokenDecoderGuard,
    ) -> bytes | str:
        """Decode raw tokens/bytes strictly AFTER MCTS acceptance & StrongGravity approval."""
        return decoder_guard.decode(result)


@dataclass(frozen=True)
class OrchestrationResult:
    """Coupled System 1 (OpenLaya) + System 2 (DeepSeek DAG + Latent MCTS) execution receipt."""

    decision: OpenLayaDecision
    dag: TypedGoalDAG | None
    mcts_result: MCTSSearchResult | None
    dispatched_expert: MoEPoolId | None
    decoded_output: bytes | str | None


class System1System2Coordinator:
    """End-to-end orchestrator coupling OpenLaya (S1), DeepSeek DAG (S2), and Latent MCTS."""

    def __init__(
        self,
        *,
        openlaya_router: OpenLayaRouter,
        dag_planner: DeepSeekDAGPlanner,
        mcts_engine: LatentMCTSEngine,
    ) -> None:
        self.openlaya_router = openlaya_router
        self.dag_planner = dag_planner
        self.mcts_engine = mcts_engine

    def orchestrate(
        self,
        *,
        goal_spec: GoalSpecification,
        macro_chunks: Tensor,
        boundary_probs_stage1: Tensor,
        focus_chunk_index: int = 0,
        axioms: list[str] | None = None,
        interface_hint: str | None = None,
        verifier: StrongGravityVerifierFn | None = None,
        transition_fn: LatentTransitionFn | None = None,
        decoder_guard: DeferredTokenDecoderGuard | None = None,
    ) -> OrchestrationResult:
        """Execute System 1 routing and escalate to System 2 DAG + Latent MCTS on bifurcation."""
        if macro_chunks.ndim != 2:
            raise LatentSearchError(
                f"Expected 2D macro_chunks (K, D2), got {tuple(macro_chunks.shape)}"
            )
        if not (0 <= focus_chunk_index < macro_chunks.shape[0]):
            raise LatentSearchError(
                f"focus_chunk_index {focus_chunk_index} out of range [0, {macro_chunks.shape[0]})"
            )

        decision = self.openlaya_router.route_macro_chunk(
            macro_chunks[focus_chunk_index],
            float(boundary_probs_stage1[focus_chunk_index].item()),
            chunk_index=focus_chunk_index,
            axioms=axioms,
            interface_hint=interface_hint,
        )

        if decision.mode is RoutingMode.AXIOMATIC_REJECT:
            return OrchestrationResult(
                decision=decision,
                dag=None,
                mcts_result=None,
                dispatched_expert=None,
                decoded_output=None,
            )

        if not decision.triggers_deep_think:
            return OrchestrationResult(
                decision=decision,
                dag=None,
                mcts_result=None,
                dispatched_expert=decision.selected_expert,
                decoded_output=None,
            )

        # Bifurcation Deep Think: plan acyclic typed DAG and run latent MCTS without decoding.
        dag = self.dag_planner.plan_from_macro_chunks(
            goal_spec,
            macro_chunks,
            boundary_probs_stage1,
            openlaya_router=self.openlaya_router,
        )
        mcts_result = self.mcts_engine.search(
            macro_chunks,
            boundary_probs_stage1,
            decision=decision,
            verifier=verifier,
            transition_fn=transition_fn,
            decoder_guard=decoder_guard,
        )
        decoded: bytes | str | None = None
        if decoder_guard is not None and mcts_result.accepted:
            decoded = self.mcts_engine.decode_accepted_result(mcts_result, decoder_guard)

        return OrchestrationResult(
            decision=decision,
            dag=dag,
            mcts_result=mcts_result,
            dispatched_expert=decision.selected_expert,
            decoded_output=decoded,
        )
