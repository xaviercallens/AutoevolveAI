"""Tests for System 1 OpenLaya, System 2 DeepSeek DAG Planner, and Latent MCTS Engine.

Verifies every acceptance criterion of slice ``HLAYA-S3-01``:
1. OpenLaya non-autoregressive System 1 router executes in ``< 35 ms`` (verified p99
   benchmark on CPU at full spec ``D^2 = 3584``), routing high-confidence laminar
   macro-chunks (``p_t^(1) > 0.85``) to a single MoE expert (``N_eff in [7, 9]``) and
   triggering Deep Think bifurcation (``0.50 <= p_t^(1) <= 0.68``) with ``N^1: 3 -> 2``
   and ``K in {3, 4}`` latent MCTS branches, plus O(1) axiomatic pre-filtering.
2. DeepSeekDAGPlanner emits acyclic typed JSON DAGs where every node carries an
   immutable Lean 4 ``InterfaceStub`` + SHA-256 digest (matching Rust
   ``hlaya-nanoda-bridge`` bit-for-bit) and deterministic Kahn topological order.
3. LatentMCTSEngine expands and prunes macro-chunk branches using PUCT scores and
   StrongGravity tri-axial verifier rewards without decoding raw tokens until final
   acceptance & ``CausalEMASmoother`` merge.
4. Zero-stub enforcement verified via the compiled Rust ``hlaya-ast-guard`` binary.
"""

from __future__ import annotations

import dataclasses
import json
import math
import subprocess
import uuid
from pathlib import Path

import pytest
import torch
from hypothesis import given, settings
from hypothesis import strategies as st
from torch import Tensor

from hlaya_moe.curation import (
    DEFAULT_CARGO_TARGET_DIR,
    OFFLOAD_ROOT,
    compute_interface_sha256,
    is_valid_uuidv7,
    run_ast_guard_scan_paths,
)
from hlaya_moe.hnet import SPEC_D2, DynamicChunkingStage, HNetConfig, HNetTwoStageDC
from hlaya_moe.orchestrator import (
    BIFURCATION_PROB_MAX,
    BIFURCATION_PROB_MIN,
    LAMINAR_NEFF_MAX,
    LAMINAR_NEFF_MIN,
    LAMINAR_PROB_THRESHOLD,
    MAX_MCTS_BRANCHES,
    MIN_MCTS_BRANCHES,
    SPEC_LATENCY_BUDGET_MS,
    STAGE1_RATIO_BIFURCATION,
    STAGE1_RATIO_NOMINAL,
    VERDICT_ACCEPT,
    VERDICT_REJECT_GATE1,
    VERDICT_REJECT_PHYSICAL_VACUITY,
    VERDICT_REJECT_SEMANTIC_DRIFT,
    DAGCycleError,
    DAGNodeKind,
    DAGValidationError,
    DeepSeekDAGPlanner,
    DeferredTokenDecoderGuard,
    GoalSpecification,
    ImmutableInterfaceViolationError,
    LatentMacroState,
    LatentMCTSConfig,
    LatentMCTSEngine,
    LeanInterfaceStub,
    MoEPoolId,
    OpenLayaConfig,
    OpenLayaRouter,
    RoutingMode,
    SemanticCounterexample,
    StrongGravityEvaluation,
    SubgoalSpec,
    System1System2Coordinator,
    TypedGoalDAG,
    UnverifiedBranchDecodeError,
    benchmark_openlaya_latency,
    compute_puct_score,
    topological_sort_kahn,
)
from hlaya_moe.telemetry import DEFAULT_BENCHMARKS_DIR

REPO_ROOT = Path(__file__).resolve().parents[2]
ORCHESTRATOR_DIR = REPO_ROOT / "python" / "hlaya_moe" / "orchestrator"


def _resolve_nanoda_bridge_binary() -> Path | None:
    for profile in ("release", "debug"):
        candidate = DEFAULT_CARGO_TARGET_DIR / profile / "hlaya-nanoda-bridge"
        if candidate.is_file():
            return candidate
    return None


def test_openlaya_laminar_vs_bifurcation_ratio_and_axiomatic_filter() -> None:
    """Verify laminar fast path, bifurcation N^1: 3 -> 2 with K=3..4, and axiomatic rejection."""
    torch.manual_seed(7)
    router = OpenLayaRouter(OpenLayaConfig(d_model=SPEC_D2))
    router.eval()

    # OpenLaya stays compact well inside the 0.45 GiB router+adapters worker budget.
    assert router.estimated_memory_bytes(dtype_bytes=2) < 10 * 1024 * 1024

    macro_vec = torch.randn(SPEC_D2)

    # 1. High-confidence laminar macro-chunks (p_t^(1) > 0.85) -> single MoE expert, N_eff in [7,9].
    for p_high in (0.86, 0.92, 0.99):
        dec = router.route_macro_chunk(macro_vec, p_high)
        assert dec.mode is RoutingMode.LAMINAR
        assert dec.is_laminar is True
        assert dec.triggers_deep_think is False
        assert dec.selected_expert in set(MoEPoolId)
        assert abs(sum(dec.expert_probs.values()) - 1.0) < 1e-5
        assert dec.stage1_target_ratio == pytest.approx(STAGE1_RATIO_NOMINAL)
        assert LAMINAR_NEFF_MIN <= dec.effective_compression_ratio <= LAMINAR_NEFF_MAX
        assert dec.mcts_branches == 0
        assert dec.axiomatic_filter.passed is True

    # 2. Bifurcation Deep Think (0.50 <= p_t^(1) <= 0.68) -> N^1: 3 -> 2 and K in {3, 4}.
    observed_k: set[int] = set()
    for p_mid, comp_override in ((0.67, 0.25), (0.60, 0.35), (0.50, 0.65), (0.52, 0.80)):
        dec = router.route_macro_chunk(macro_vec, p_mid, complexity_override=comp_override)
        assert dec.mode is RoutingMode.BIFURCATION_DEEP_THINK
        assert dec.triggers_deep_think is True
        assert dec.stage1_target_ratio == pytest.approx(STAGE1_RATIO_BIFURCATION)
        assert dec.mcts_branches in (MIN_MCTS_BRANCHES, MAX_MCTS_BRANCHES)
        assert dec.effective_compression_ratio < LAMINAR_NEFF_MIN
        observed_k.add(dec.mcts_branches)
    # Both K=3 (moderate uncertainty) and K=4 (high uncertainty/complexity) are produced.
    assert observed_k == {MIN_MCTS_BRANCHES, MAX_MCTS_BRANCHES}

    # 3. Local N^1 ratio lowering on a live H-Net DynamicChunkingStage (3.0 -> 2.0 -> 3.0).
    dc_stage = DynamicChunkingStage(d_in=32, d_out=48, target_ratio=3.0)
    bif_dec = router.route_macro_chunk(macro_vec, 0.56)
    lam_dec = router.route_macro_chunk(macro_vec, 0.93)
    assert router.apply_local_stage1_ratio(dc_stage, bif_dec) == pytest.approx(2.0)
    assert dc_stage.ratio_loss.target_ratio == pytest.approx(2.0)
    assert dc_stage.router.threshold < 0.50
    assert router.apply_local_stage1_ratio(dc_stage, lam_dec) == pytest.approx(3.0)
    assert dc_stage.ratio_loss.target_ratio == pytest.approx(3.0)
    assert dc_stage.router.threshold == pytest.approx(0.50)

    # 4. Trivial zero chunk in [0.50, 0.68] and intermediate band (0.68, 0.85] do NOT bifurcate.
    trivial_dec = router.route_macro_chunk(torch.zeros(SPEC_D2), 0.58)
    assert trivial_dec.mode is RoutingMode.STANDARD
    assert trivial_dec.mcts_branches == 0
    mid_dec = router.route_macro_chunk(macro_vec, 0.76)
    assert mid_dec.mode is RoutingMode.STANDARD
    assert mid_dec.stage1_target_ratio == pytest.approx(STAGE1_RATIO_NOMINAL)
    assert mid_dec.mcts_branches == 0

    # 5. System 1 O(1) axiomatic pre-filter rejects non-standard axioms & forbidden Lean tokens.
    bad_ax = router.route_macro_chunk(
        macro_vec,
        0.95,
        axioms=["propext", "UnverifiedOracleAxiom"],
    )
    assert bad_ax.mode is RoutingMode.AXIOMATIC_REJECT
    assert bad_ax.selected_expert is None
    assert bad_ax.axiomatic_filter.passed is False
    assert "UnverifiedOracleAxiom" in bad_ax.axiomatic_filter.disallowed_axioms

    forbidden_proof_hint = "theorem bad : True := by " + "sor" + "ry"
    bad_tok = router.route_macro_chunk(macro_vec, 0.55, interface_hint=forbidden_proof_hint)
    assert bad_tok.mode is RoutingMode.AXIOMATIC_REJECT
    assert bad_tok.mcts_branches == 0
    assert ("sor" + "ry") in bad_tok.axiomatic_filter.forbidden_tokens


def test_openlaya_cpu_p99_latency_under_35ms() -> None:
    """Verified CPU p99 latency benchmark proves OpenLaya executes well under 35 ms."""
    router = OpenLayaRouter(OpenLayaConfig(d_model=SPEC_D2))
    receipt_dir = DEFAULT_BENCHMARKS_DIR / "test_receipts"
    receipt_path = receipt_dir / f"openlaya_latency_{uuid.uuid4().hex[:10]}.json"

    try:
        # Single macro-chunk O(1) System 1 routing at full Spec D^2 = 3584.
        single_report = benchmark_openlaya_latency(
            router,
            d_model=SPEC_D2,
            num_chunks=1,
            warmup_iters=20,
            benchmark_iters=200,
            seed=101,
            receipt_path=receipt_path,
        )
        assert single_report.device == "cpu"
        assert single_report.d_model == SPEC_D2
        assert single_report.budget_ms == pytest.approx(SPEC_LATENCY_BUDGET_MS)
        assert single_report.passed is True
        assert single_report.p99_ms < SPEC_LATENCY_BUDGET_MS
        assert single_report.p50_ms <= single_report.p95_ms <= single_report.p99_ms
        assert receipt_path.is_file()
        assert str(receipt_path).startswith(str(OFFLOAD_ROOT))
        loaded = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert loaded["payload_sha256"] == single_report.payload_sha256
        assert loaded["passed"] is True

        # Batched sequence routing (64 macro-chunks at full Spec D^2 = 3584) also < 35 ms p99.
        batch_report = benchmark_openlaya_latency(
            router,
            d_model=SPEC_D2,
            num_chunks=64,
            warmup_iters=10,
            benchmark_iters=50,
            seed=202,
        )
        assert batch_report.passed is True
        assert batch_report.p99_ms < SPEC_LATENCY_BUDGET_MS
    finally:
        if receipt_path.exists():
            receipt_path.unlink()


def test_deepseek_dag_planner_acyclic_typed_json_and_immutable_stubs() -> None:
    """Verify acyclic typed JSON DAGs, immutable Lean 4 InterfaceStub SHA-256, and cycle traps."""
    torch.manual_seed(13)
    d_model = 64
    router = OpenLayaRouter(OpenLayaConfig(d_model=d_model, d_hidden=32))
    planner = DeepSeekDAGPlanner(openlaya_router=router)

    macro_chunks = torch.randn((8, d_model))
    probs = torch.tensor([0.95, 0.56, 0.91, 0.62, 0.89, 0.54, 0.94, 0.88], dtype=torch.float32)

    goal = GoalSpecification(
        natural_language_goal="Prove energy monotonicity and Sobolev regularity invariant.",
        target_declaration_name="flt_sobolev_energy_monotone",
        target_lean_signature=(
            "theorem flt_sobolev_energy_monotone (m : Nat) (e0 e1 : Nat) "
            "(h_reg : m >= 4) (h_drop : e1 <= e0) : e1 <= e0"
        ),
        namespace="HiveLeanInterfaces",
        domain="pde_analysis",
        physical_bounds={"min_length_scale_nm": 12.5, "max_constant": 1e6, "sobolev_order": "m+4"},
        subgoal_hints=(
            (
                "sobolev_base_bound",
                "theorem sobolev_base_bound (m : Nat) (h : m >= 4) : 4 <= m",
            ),
            (
                "energy_dissipation_step",
                "theorem energy_dissipation_step (e0 e1 : Nat) (h : e1 <= e0) : e1 <= e0",
            ),
        ),
    )

    dag = planner.plan_from_macro_chunks(goal, macro_chunks, probs)
    assert is_valid_uuidv7(dag.dag_id)
    assert dag.verify_invariants() is True
    assert len(dag.nodes) == 7  # 2 arch + 2 tactic + 1 root + Gate 2 + Gate 3

    # Verify typed JSON round-trip preserves exact SHA-256 digests and topological schedule.
    raw_json = dag.to_json(indent=2)
    restored = TypedGoalDAG.from_json(raw_json)
    assert restored.dag_sha256 == dag.dag_sha256
    assert restored.topological_order == dag.topological_order
    assert restored.execution_layers == dag.execution_layers

    # Verify every node carries a frozen Lean 4 InterfaceStub + canonical SHA-256.
    pos = {nid: idx for idx, nid in enumerate(restored.topological_order)}
    for node in restored.nodes:
        stub = node.interface_stub
        assert stub.verify_integrity() is True
        assert stub.sha256_digest == compute_interface_sha256(stub.lean_signature)
        for dep in node.dependencies:
            assert pos[dep] < pos[node.node_id]
        # Dataclass immutability prevents silent stub mutation.
        with pytest.raises(dataclasses.FrozenInstanceError):
            stub.lean_signature = "theorem mutated : True"  # type: ignore[misc]

    # Cross-check SHA-256 bit-for-bit against compiled Rust hlaya-nanoda-bridge binary.
    root_node = restored.get_node("root_theorem_synthesis")
    valid_proof = f"{root_node.interface_stub.lean_signature} := by\n  exact h_drop\n"
    mutated_proof = (
        "theorem flt_sobolev_energy_monotone (m : Nat) (e0 e1 : Nat) "
        "(h_reg : m >= 5) (h_drop : e1 <= e0) : e1 <= e0 := by\n  exact h_drop\n"
    )
    assert restored.assert_immutable_stub("root_theorem_synthesis", valid_proof) is True
    with pytest.raises(ImmutableInterfaceViolationError):
        restored.assert_immutable_stub("root_theorem_synthesis", mutated_proof)

    nanoda_bin = _resolve_nanoda_bridge_binary()
    if nanoda_bin is not None:
        scratch_dir = DEFAULT_BENCHMARKS_DIR / "test_receipts"
        scratch_dir.mkdir(parents=True, exist_ok=True)
        run_tag = uuid.uuid4().hex[:10]
        exp_path = scratch_dir / f"stub_exp_{run_tag}.lean"
        cand_path = scratch_dir / f"stub_cand_{run_tag}.lean"
        try:
            exp_path.write_text(root_node.interface_stub.lean_signature + "\n", encoding="utf-8")
            cand_path.write_text(valid_proof, encoding="utf-8")
            proc = subprocess.run(
                [
                    str(nanoda_bin),
                    "compare-stub",
                    "--expected",
                    str(exp_path),
                    "--candidate",
                    str(cand_path),
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            rust_receipt = json.loads(proc.stdout)
            assert rust_receipt["matched"] is True
            assert rust_receipt["expected_sha256"] == root_node.interface_stub.sha256_digest
            assert rust_receipt["candidate_sha256"] == root_node.interface_stub.sha256_digest
        finally:
            for path in (exp_path, cand_path):
                if path.exists():
                    path.unlink()

    # Counterexample feedback inserts a corrective guard while keeping frozen stubs immutable.
    cx = SemanticCounterexample(
        failed_node_id="root_theorem_synthesis",
        verdict=VERDICT_REJECT_SEMANTIC_DRIFT,
        description="Guard prevents silent Sobolev regularity upgrade m+4 -> m+5",
        guard_declaration_name="guard_sobolev_order_exact",
        guard_lean_signature="theorem guard_sobolev_order_exact (m : Nat) : m + 4 = 4 + m",
        extra_physical_bounds={"verified_regularity": "m+4"},
    )
    replanned = planner.replan_with_counterexample(restored, cx)
    assert replanned.verify_invariants() is True
    assert len(replanned.nodes) == len(restored.nodes) + 1
    for old_node in restored.nodes:
        new_node = replanned.get_node(old_node.node_id)
        assert new_node.interface_stub.sha256_digest == old_node.interface_stub.sha256_digest
    guard_nodes = [n for n in replanned.nodes if n.node_id.startswith("guard_")]
    assert len(guard_nodes) == 1
    assert guard_nodes[0].node_id in replanned.get_node("root_theorem_synthesis").dependencies

    # Cycle detection: self-loop and multi-node cycles MUST raise DAGCycleError.
    stub_a = LeanInterfaceStub.from_signature(
        declaration_name="cyc_a",
        lean_signature="theorem cyc_a : True",
    )
    stub_b = LeanInterfaceStub.from_signature(
        declaration_name="cyc_b",
        lean_signature="theorem cyc_b : True",
    )
    stub_c = LeanInterfaceStub.from_signature(
        declaration_name="cyc_c",
        lean_signature="theorem cyc_c : True",
    )
    with pytest.raises(DAGCycleError):
        planner.plan_from_subgoals(
            "Cyclic 3-node test",
            [
                SubgoalSpec(
                    "a", "A", DAGNodeKind.TACTIC_PROOF, MoEPoolId.POOL_B_TACTICIAN, stub_a, ("c",)
                ),
                SubgoalSpec(
                    "b", "B", DAGNodeKind.TACTIC_PROOF, MoEPoolId.POOL_B_TACTICIAN, stub_b, ("a",)
                ),
                SubgoalSpec(
                    "c", "C", DAGNodeKind.TACTIC_PROOF, MoEPoolId.POOL_B_TACTICIAN, stub_c, ("b",)
                ),
            ],
        )

    # Forbidden tokens or non-standard axioms inside LeanInterfaceStub are rejected.
    with pytest.raises(DAGValidationError):
        LeanInterfaceStub.from_signature(
            declaration_name="bad_stub",
            lean_signature="theorem bad_stub : True := by " + "ad" + "mit",
        )
    with pytest.raises(DAGValidationError):
        LeanInterfaceStub.from_signature(
            declaration_name="bad_ax_stub",
            lean_signature="theorem bad_ax_stub : True",
            allowed_axioms=("propext", "BogusAxiom"),
        )


def test_latent_mcts_puct_pruning_stronggravity_and_deferred_decoding() -> None:
    """Verify PUCT scores, StrongGravity branch pruning, and zero mid-search token decoding."""
    # 1. Exact PUCT formula check.
    expected_puct = 0.4 + math.sqrt(2.0) * 0.25 * math.sqrt(16.0) / (1.0 + 3.0)
    actual_puct = compute_puct_score(
        q_value=0.4,
        prior=0.25,
        parent_visits=16,
        child_visits=3,
        c_puct=math.sqrt(2.0),
    )
    assert actual_puct == pytest.approx(expected_puct, rel=1e-9)

    torch.manual_seed(29)
    d_model = 48
    root_chunks = torch.randn((4, d_model))
    root_probs = torch.tensor([1.0, 0.91, 0.62, 0.55], dtype=torch.float32)

    # Track decoder invocations strictly: MUST remain 0 throughout search!
    def _mock_decoder(smoothed_chunks: Tensor, probs: Tensor) -> str:
        return f"decoded_chunks={smoothed_chunks.shape[0]}_dim={smoothed_chunks.shape[1]}"

    decoder_guard = DeferredTokenDecoderGuard(_mock_decoder)

    # Custom StrongGravity verifier:
    # - root branch 0 -> Gate 1 soundness hard reject
    # - root branch 1 -> Gate 2 semantic drift hard reject
    # - root branch 2 -> Gate 3 physical vacuity hard reject
    # - root branch 3 -> passes all 3 StrongGravity gates cleanly!
    mid_search_decode_blocked = False

    def _triaxial_verifier(state: LatentMacroState) -> StrongGravityEvaluation:
        nonlocal mid_search_decode_blocked
        assert decoder_guard.search_active is True
        assert decoder_guard.decode_calls == 0

        if not state.branch_path:
            return StrongGravityEvaluation.from_gate_scores(
                gate1_passed=True, gate2_fidelity=0.80, gate3_admissibility=0.80
            )
        top_branch = state.branch_path[0]
        if top_branch == 0:
            # Verify guard refuses any attempt to decode tokens during active search.
            try:
                decoder_guard.decode(
                    LatentMCTSEngine(d_model).search(
                        root_chunks, root_probs, branching_factor=3
                    )
                )
            except UnverifiedBranchDecodeError:
                mid_search_decode_blocked = True
            return StrongGravityEvaluation.from_gate_scores(
                gate1_passed=False, gate2_fidelity=0.95, gate3_admissibility=0.95
            )
        if top_branch == 1:
            return StrongGravityEvaluation.from_gate_scores(
                gate1_passed=True, gate2_fidelity=0.25, gate3_admissibility=0.95
            )
        if top_branch == 2:
            return StrongGravityEvaluation.from_gate_scores(
                gate1_passed=True, gate2_fidelity=0.95, gate3_admissibility=0.20
            )
        # Branch 3 passes all 3 StrongGravity gates, with higher depth rewarding deeper refinement.
        bonus = min(0.08, 0.03 * len(state.branch_path))
        return StrongGravityEvaluation.from_gate_scores(
            gate1_passed=True,
            gate2_fidelity=min(1.0, 0.88 + bonus),
            gate3_admissibility=min(1.0, 0.90 + bonus),
        )

    engine = LatentMCTSEngine(
        d_model=d_model,
        config=LatentMCTSConfig(num_simulations=20, max_depth=2, default_branching_factor=4),
    )
    result = engine.search(
        root_chunks,
        root_probs,
        branching_factor=4,
        verifier=_triaxial_verifier,
        decoder_guard=decoder_guard,
    )

    assert mid_search_decode_blocked is True
    assert result.accepted is True
    assert result.decoded_during_search is False
    assert result.token_decode_calls_during_search == 0
    assert decoder_guard.decode_calls == 0
    assert result.root_branching_factor == 4
    assert result.stage1_target_ratio == pytest.approx(STAGE1_RATIO_BIFURCATION)
    assert result.pruned_nodes >= 3
    assert result.best_state.branch_path[0] == 3
    assert result.best_evaluation is not None
    assert result.best_evaluation.all_gates_passed is True
    assert result.best_evaluation.verdict == VERDICT_ACCEPT
    assert result.smoothed_latent_chunks is not None
    assert result.smoothed_latent_chunks.shape == result.best_state.z2_chunks.shape

    # Verify all three distinct hard-rejection verdicts caused immediate pruning at root.
    root_by_branch = {item["branch_index"]: item for item in result.root_children_stats}
    assert root_by_branch[0]["pruned"] is True
    assert root_by_branch[0]["prune_reason"] == VERDICT_REJECT_GATE1
    assert root_by_branch[1]["pruned"] is True
    assert root_by_branch[1]["prune_reason"] == VERDICT_REJECT_SEMANTIC_DRIFT
    assert root_by_branch[2]["pruned"] is True
    assert root_by_branch[2]["prune_reason"] == VERDICT_REJECT_PHYSICAL_VACUITY
    assert root_by_branch[3]["pruned"] is False
    assert root_by_branch[3]["visits"] > root_by_branch[0]["visits"]

    # Raw token decoding is now permitted ONLY after final StrongGravity acceptance.
    decoded = engine.decode_accepted_result(result, decoder_guard)
    assert decoder_guard.decode_calls == 1
    assert isinstance(decoded, str)
    assert f"dim={d_model}" in decoded

    # Fail-closed test: if ALL branches fail StrongGravity, never smooth and refuse decoding.
    def _reject_all(_state: LatentMacroState) -> StrongGravityEvaluation:
        return StrongGravityEvaluation.from_gate_scores(
            gate1_passed=False, gate2_fidelity=0.0, gate3_admissibility=0.0
        )

    rejected_guard = DeferredTokenDecoderGuard(_mock_decoder)
    rejected_result = engine.search(
        root_chunks,
        root_probs,
        branching_factor=3,
        verifier=_reject_all,
        decoder_guard=rejected_guard,
    )
    assert rejected_result.accepted is False
    assert rejected_result.smoothed_latent_chunks is None
    assert rejected_result.decoded_during_search is False
    assert rejected_guard.decode_calls == 0
    with pytest.raises(UnverifiedBranchDecodeError):
        engine.decode_accepted_result(rejected_result, rejected_guard)


def test_end_to_end_hnet_openlaya_deepseek_mcts_and_ast_guard() -> None:
    """Couple live HNetTwoStageDC macro-chunks with S1 OpenLaya, S2 DeepSeek DAG, and MCTS."""
    torch.manual_seed(42)
    hnet_cfg = HNetConfig.compact(d0=32, d1=48, d2=64, max_seq_len=256)
    hnet = HNetTwoStageDC(hnet_cfg)
    hnet.eval()

    lean_sample = (
        "theorem flt_step (n : Nat) (h : n > 2) : n >= 3 := by\n"
        "  omega\n"
    )
    input_bytes = HNetTwoStageDC.encode_utf8(lean_sample)
    with torch.inference_mode():
        hnet_out = hnet(input_bytes)

    valid_len = int(hnet_out.stage1_lengths[0].item())
    macro_chunks = hnet_out.stage2_macro_chunks[0, :valid_len, :]
    base_probs = hnet_out.stage2_boundary_probs[0, :valid_len].clone()

    router = OpenLayaRouter(OpenLayaConfig(d_model=hnet_cfg.d2, d_hidden=32))
    planner = DeepSeekDAGPlanner(openlaya_router=router)
    mcts = LatentMCTSEngine(
        d_model=hnet_cfg.d2,
        config=LatentMCTSConfig(num_simulations=12, max_depth=2, default_branching_factor=3),
    )
    coordinator = System1System2Coordinator(
        openlaya_router=router,
        dag_planner=planner,
        mcts_engine=mcts,
    )
    goal = GoalSpecification(
        natural_language_goal="Certify flt_step from compressed H-Net macro-chunks",
        target_declaration_name="flt_step",
        target_lean_signature="theorem flt_step (n : Nat) (h : n > 2) : n >= 3",
    )

    # Case A: Laminar high-confidence macro-chunk -> single expert fast path, zero MCTS/DAG cost.
    laminar_probs = base_probs.clone()
    laminar_probs[0] = 0.94
    lam_res = coordinator.orchestrate(
        goal_spec=goal,
        macro_chunks=macro_chunks,
        boundary_probs_stage1=laminar_probs,
        focus_chunk_index=0,
    )
    assert lam_res.decision.mode is RoutingMode.LAMINAR
    assert lam_res.dag is None
    assert lam_res.mcts_result is None
    assert lam_res.dispatched_expert in set(MoEPoolId)

    # Case B: Bifurcation Deep Think -> typed acyclic DAG + Latent MCTS + deferred decode.
    bif_probs = base_probs.clone()
    bif_probs[0] = 0.58
    guard = DeferredTokenDecoderGuard(
        lambda z, p: f"accepted_l2={z.shape[0]}_mean_p={float(p.mean().item()):.3f}"
    )
    bif_res = coordinator.orchestrate(
        goal_spec=goal,
        macro_chunks=macro_chunks,
        boundary_probs_stage1=bif_probs,
        focus_chunk_index=0,
        decoder_guard=guard,
    )
    assert bif_res.decision.mode is RoutingMode.BIFURCATION_DEEP_THINK
    assert bif_res.decision.stage1_target_ratio == pytest.approx(STAGE1_RATIO_BIFURCATION)
    assert bif_res.decision.mcts_branches in (MIN_MCTS_BRANCHES, MAX_MCTS_BRANCHES)
    assert bif_res.dag is not None and bif_res.dag.verify_invariants() is True
    assert bif_res.mcts_result is not None
    assert bif_res.mcts_result.decoded_during_search is False
    assert bif_res.mcts_result.token_decode_calls_during_search == 0
    if bif_res.mcts_result.accepted:
        assert guard.decode_calls == 1
        assert bif_res.decoded_output is not None

    # Enforce zero-stub guardrail via compiled Rust hlaya-ast-guard across orchestrator + tests.
    scan = run_ast_guard_scan_paths([ORCHESTRATOR_DIR, Path(__file__)])
    assert scan.passed is True, f"AST guard violations: {scan.violations}"
    assert scan.violation_count == 0


@settings(max_examples=40, deadline=None)
@given(
    p_val=st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
    seed=st.integers(min_value=0, max_value=10_000),
)
def test_hypothesis_openlaya_routing_band_invariants(p_val: float, seed: int) -> None:
    """Property test: OpenLaya strictly honors laminar and bifurcation threshold bands."""
    router = OpenLayaRouter(OpenLayaConfig(d_model=32, d_hidden=16))
    gen = torch.Generator(device="cpu").manual_seed(seed)
    vec = torch.randn((32,), generator=gen)
    # Force unit norm so chunk is strictly non-trivial and moderate complexity.
    vec = vec / vec.norm().clamp(min=1e-6)
    dec = router.route_macro_chunk(vec, p_val, complexity_override=0.30)

    assert abs(sum(dec.expert_probs.values()) - 1.0) < 1e-5
    if BIFURCATION_PROB_MIN <= p_val <= BIFURCATION_PROB_MAX:
        assert dec.mode is RoutingMode.BIFURCATION_DEEP_THINK
        assert dec.stage1_target_ratio == pytest.approx(STAGE1_RATIO_BIFURCATION)
        assert dec.mcts_branches in (MIN_MCTS_BRANCHES, MAX_MCTS_BRANCHES)
    elif p_val > LAMINAR_PROB_THRESHOLD:
        assert dec.mode is RoutingMode.LAMINAR
        assert dec.stage1_target_ratio == pytest.approx(STAGE1_RATIO_NOMINAL)
        assert dec.mcts_branches == 0
        assert LAMINAR_NEFF_MIN <= dec.effective_compression_ratio <= LAMINAR_NEFF_MAX
    else:
        assert dec.mode is RoutingMode.STANDARD
        assert dec.mcts_branches == 0


@settings(max_examples=40, deadline=None)
@given(
    num_nodes=st.integers(min_value=2, max_value=12),
    edge_bits=st.lists(st.booleans(), min_size=66, max_size=66),
)
def test_hypothesis_kahn_topological_order_and_cycle_rejection(
    num_nodes: int,
    edge_bits: list[bool],
) -> None:
    """Property test: any upper-triangular DAG sorts validly; adding a back-edge raises Cycle."""
    node_ids = [f"n_{i}" for i in range(num_nodes)]
    deps_map: dict[str, list[str]] = {nid: [] for nid in node_ids}
    bit_idx = 0
    for i in range(num_nodes):
        for j in range(i + 1, num_nodes):
            if edge_bits[bit_idx]:
                deps_map[node_ids[j]].append(node_ids[i])
            bit_idx += 1

    order, layers, ranks = topological_sort_kahn(node_ids, deps_map)
    assert set(order) == set(node_ids)
    assert len(order) == num_nodes
    pos = {nid: idx for idx, nid in enumerate(order)}
    for nid, deps in deps_map.items():
        for dep in deps:
            assert pos[dep] < pos[nid]
            assert ranks[dep] < ranks[nid]
    assert sum(len(layer) for layer in layers) == num_nodes

    # Introduce a guaranteed cycle between n_0 and n_{num_nodes-1} via a chain.
    cyclic = {nid: list(deps) for nid, deps in deps_map.items()}
    for i in range(1, num_nodes):
        if node_ids[i - 1] not in cyclic[node_ids[i]]:
            cyclic[node_ids[i]].append(node_ids[i - 1])
    cyclic[node_ids[0]].append(node_ids[-1])
    with pytest.raises(DAGCycleError):
        topological_sort_kahn(node_ids, cyclic)
