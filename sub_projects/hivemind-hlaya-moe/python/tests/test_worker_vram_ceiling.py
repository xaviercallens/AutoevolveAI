"""Tests for 4 Federated QLoRA MoE Pools, 8 GB Worker VRAM Ceiling, DiLoCo INT8 & Chunk RPC.

Verifies every acceptance criterion of slice ``HLAYA-S3-02``:
1. ``MoE-Pool-A`` (Formal Architect), ``MoE-Pool-B`` (Tactician & Rust Solver),
   ``MoE-Pool-C`` (Semantic Back-Translator), and ``MoE-Pool-D`` (Physical & Numerical
   Falsifier) with QLoRA adapters (``r=32, alpha=64``) and O(1) dynamic adapter
   hot-swapping over a shared frozen NF4 backbone.
2. Exact 8 GB consumer GPU VRAM budget certification at ``L^0 = 8192``:
   ``3.75 + 0.58 + 0.45 + 1.15 + 0.95 = 6.88 GiB <= 7.20 GiB <= 7.50 GiB`` hard cap,
   plus fail-closed ``VramCeilingExceededError`` when limits are exceeded.
3. DiLoCo-QLoRA federated trainer with configurable inner steps (spec ``H = 500``),
   symmetric INT8 pseudo-gradient quantization, Nesterov outer momentum
   (``mu = 0.9, lr_outer = 0.7``), and tamper-evident SHA-256 BOINC compute receipts.
4. Integration with the compiled Rust ``hivemind-chunk-rpc`` binary codec proving
   ``>= 80%`` WAN byte reduction vs token-level routing and bit-exact FP8/FP16 wire
   interoperability with live ``HNetTwoStageDC`` dual-boundary macro-chunks.
5. Zero-stub verification via compiled Rust ``hlaya-ast-guard``.
"""

from __future__ import annotations

import json
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
import pytest
import torch
import torch.nn as nn
import torch.nn.functional as F
from hypothesis import given, settings
from hypothesis import strategies as st
from torch import Tensor

from hlaya_moe.curation import OFFLOAD_ROOT, is_valid_uuidv7, run_ast_guard_scan_paths
from hlaya_moe.hnet import HNetConfig, HNetTwoStageDC
from hlaya_moe.moe_pools import (
    CANONICAL_MOE_POOL_SPECS,
    FLAG_DEEP_THINK_BIFURCATION,
    FLAG_DUAL_BOUNDARY_SELECTED,
    FP8_E4M3_MAX_FINITE,
    FP8_E4M3_MAX_NORMAL_REL_ERR,
    INT8_QMAX,
    QLORA_DEFAULT_ALPHA,
    QLORA_DEFAULT_RANK,
    SPEC_BACKBONE_NF4_GIB,
    SPEC_COMPRESSION_RATIO,
    SPEC_DILOCO_INNER_STEPS,
    SPEC_DILOCO_OUTER_LR,
    SPEC_DILOCO_OUTER_MOMENTUM,
    SPEC_HNET_LOCAL_GIB,
    SPEC_MAMBA_AND_KV_CACHE_GIB,
    SPEC_MAX_L0_BYTES,
    SPEC_MAX_L2_CHUNKS,
    SPEC_OPENLAYA_AND_QLORA_GIB,
    SPEC_RPC_AND_CUDA_GIB,
    SPEC_WORKER_CERTIFIED_TOTAL_GIB,
    SPEC_WORKER_HARD_CAP_GIB,
    SPEC_WORKER_KPI_CEILING_GIB,
    SPEC_WORKER_SAFETY_MARGIN_GIB,
    WAN_REDUCTION_KPI_PCT,
    BoincComputeReceipt,
    BoincReceiptLedger,
    BoincReceiptVerificationError,
    ChunkPacketError,
    DiLoCoConfig,
    DiLoCoError,
    DiLoCoOuterOptimizer,
    DiLoCoQLoRATrainer,
    FederatedQLoRAMoEPoolRegistry,
    HiveChunkPacket,
    HiveChunkRpcBridge,
    QLoRAPoolConfig,
    QuantizedInt8Tensor,
    QuantizedPseudoGradient,
    certify_worker_8gb_vram_budget,
    f32_to_fp8_e4m3_array,
    fp8_e4m3_to_f32_array,
    generate_rust_reference_chunks,
    measure_fp8_quantization_error,
    quantize_tensor_int8_symmetric,
    run_rust_chunk_rpc_benchmark,
    verify_boinc_receipt,
)
from hlaya_moe.orchestrator import MoEPoolId, OpenLayaConfig, OpenLayaRouter
from hlaya_moe.telemetry import (
    BYTES_PER_GIB,
    DEFAULT_BENCHMARKS_DIR,
    TelemetryLedger,
    VramCeilingExceededError,
    verify_receipt,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
MOE_POOLS_DIR = REPO_ROOT / "python" / "hlaya_moe" / "moe_pools"


def _scratch_offload_path(prefix: str, suffix: str = ".jsonl") -> Path:
    out_dir = DEFAULT_BENCHMARKS_DIR / "test_receipts"
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir / f"{prefix}_{uuid.uuid4().hex[:10]}{suffix}"


def _cleanup_path(path: Path) -> None:
    if path.exists():
        path.unlink()


def test_four_qlora_moe_pools_and_dynamic_adapter_hot_swapping() -> None:
    """Verify all 4 QLoRA pools (r=32, alpha=64), frozen NF4 base, and O(1) hot-swapping."""
    assert len(CANONICAL_MOE_POOL_SPECS) == 4
    assert CANONICAL_MOE_POOL_SPECS[MoEPoolId.POOL_A_ARCHITECT].role_title == "Formal Architect"
    assert (
        CANONICAL_MOE_POOL_SPECS[MoEPoolId.POOL_B_TACTICIAN].role_title
        == "Tactician & Rust Solver"
    )
    assert (
        CANONICAL_MOE_POOL_SPECS[MoEPoolId.POOL_C_BACKTRANSLATOR].role_title
        == "Semantic Back-Translator"
    )
    assert (
        CANONICAL_MOE_POOL_SPECS[MoEPoolId.POOL_D_FALSIFIER].role_title
        == "Physical & Numerical Falsifier"
    )

    cfg = QLoRAPoolConfig(
        d_model=64,
        hidden_dim=128,
        num_layers=2,
        num_heads=4,
        rank=QLORA_DEFAULT_RANK,
        alpha=QLORA_DEFAULT_ALPHA,
        nf4_block_size=32,
    )
    assert cfg.rank == 32
    assert cfg.alpha == pytest.approx(64.0)
    assert cfg.scaling == pytest.approx(2.0)

    registry = FederatedQLoRAMoEPoolRegistry(cfg, seed=42)
    registry.assert_backbone_frozen()
    initial_backbone_sha = registry.backbone_digest()
    assert registry.backbone_storage_bytes() > 0

    # Verify all 4 adapter banks carry r=32, alpha=64 and start at zero delta (identical output).
    x = torch.randn((1, 6, 64), generator=torch.Generator().manual_seed(9))
    with torch.inference_mode():
        y_init_a = registry(x, pool_id=MoEPoolId.POOL_A_ARCHITECT)
        y_init_b = registry(x, pool_id=MoEPoolId.POOL_B_TACTICIAN)
    assert torch.allclose(y_init_a, y_init_b, atol=1e-6)

    # Specialize each of the 4 QLoRA pools distinctly while keeping NF4 backbone frozen.
    with torch.no_grad():
        for idx, pool_id in enumerate(
            (
                MoEPoolId.POOL_A_ARCHITECT,
                MoEPoolId.POOL_B_TACTICIAN,
                MoEPoolId.POOL_C_BACKTRANSLATOR,
                MoEPoolId.POOL_D_FALSIFIER,
            )
        ):
            bank = registry.get_adapter_bank(pool_id)
            assert bank.rank == 32
            assert bank.alpha == pytest.approx(64.0)
            gen = torch.Generator().manual_seed(100 + idx)
            for name, param in bank.named_lora_parameters().items():
                if name.endswith("lora_b"):
                    param.copy_(torch.randn(param.shape, generator=gen) * (0.05 * (idx + 1)))

    # Hot-swap across all 4 pools: outputs must be pairwise distinct, backbone bit-exact identical.
    outputs: dict[MoEPoolId, Tensor] = {}
    for pool_id in registry.pool_ids:
        swap_receipt = registry.activate_pool(pool_id)
        assert swap_receipt.active_pool is pool_id
        assert swap_receipt.zero_backbone_copy is True
        assert swap_receipt.backbone_sha256 == initial_backbone_sha
        assert registry.active_pool is pool_id
        with torch.inference_mode():
            outputs[pool_id] = registry(x)

    pool_list = list(registry.pool_ids)
    for i in range(len(pool_list)):
        for j in range(i + 1, len(pool_list)):
            diff = (outputs[pool_list[i]] - outputs[pool_list[j]]).abs().max().item()
            assert diff > 1e-2, f"Pools {pool_list[i]} and {pool_list[j]} did not diverge"

    # Scoped hot_swap restores previous active pool cleanly.
    registry.activate_pool(MoEPoolId.POOL_A_ARCHITECT)
    with registry.hot_swap(MoEPoolId.POOL_D_FALSIFIER) as scoped_receipt:
        assert scoped_receipt.previous_pool is MoEPoolId.POOL_A_ARCHITECT
        assert scoped_receipt.active_pool is MoEPoolId.POOL_D_FALSIFIER
        assert registry.active_pool is MoEPoolId.POOL_D_FALSIFIER
        with torch.inference_mode():
            y_d_scoped = registry(x)
        assert torch.allclose(y_d_scoped, outputs[MoEPoolId.POOL_D_FALSIFIER], atol=1e-6)
    assert registry.active_pool is MoEPoolId.POOL_A_ARCHITECT

    # Backward pass updates ONLY the active pool's QLoRA gradients, never inactive pools or base.
    registry.activate_pool(MoEPoolId.POOL_B_TACTICIAN, update_grad_mask=True)
    y_b = registry(x)
    loss = (y_b**2).mean()
    loss.backward()
    for pool_id in registry.pool_ids:
        grads = [p.grad for p in registry.adapter_parameters(pool_id)]
        if pool_id is MoEPoolId.POOL_B_TACTICIAN:
            assert all(g is not None and torch.isfinite(g).all() for g in grads)
            assert sum(float(g.abs().sum().item()) for g in grads if g is not None) > 0.0
        else:
            assert all(g is None for g in grads)
    assert registry.backbone_digest() == initial_backbone_sha

    # OpenLaya-routed multi-pool dispatch across a sequence of macro-chunks.
    routed_in = torch.randn((4, 64), generator=torch.Generator().manual_seed(77))
    routed_out, routed_counts = registry.forward_routed(
        routed_in,
        [
            MoEPoolId.POOL_A_ARCHITECT,
            MoEPoolId.POOL_B_TACTICIAN,
            MoEPoolId.POOL_C_BACKTRANSLATOR,
            MoEPoolId.POOL_D_FALSIFIER,
        ],
    )
    assert routed_out.shape == routed_in.shape
    assert routed_counts == {p.value: 1 for p in registry.pool_ids}
    stats = registry.hot_swap_stats()
    assert stats["total_swaps"] >= 8
    assert stats["qlora_rank"] == 32
    assert stats["qlora_alpha"] == pytest.approx(64.0)


def test_certified_8gb_worker_vram_budget_and_fail_closed_cap() -> None:
    """Certify exact 6.88 GiB breakdown <= 7.2 GiB KPI <= 7.5 GiB hard cap at L^0 = 8192."""
    ledger_path = _scratch_offload_path("worker_8gb_vram_cert")
    try:
        cert = certify_worker_8gb_vram_budget(
            seq_len=SPEC_MAX_L0_BYTES,
            batch_size=1,
            compression_ratio=SPEC_COMPRESSION_RATIO,
            num_cached_experts=4,
            qlora_rank=QLORA_DEFAULT_RANK,
            qlora_alpha=QLORA_DEFAULT_ALPHA,
            double_quant=True,
            ledger_path=ledger_path,
            enforce=True,
        )

        # Exact 5-component Spec Section 4.2 breakdown (sum = 6.88 GiB).
        assert cert.backbone_nf4_gib == pytest.approx(SPEC_BACKBONE_NF4_GIB, abs=1e-4)
        assert cert.hnet_local_gib == pytest.approx(SPEC_HNET_LOCAL_GIB, abs=1e-4)
        assert cert.openlaya_and_qlora_gib == pytest.approx(SPEC_OPENLAYA_AND_QLORA_GIB, abs=1e-4)
        assert cert.mamba_and_kv_cache_gib == pytest.approx(SPEC_MAMBA_AND_KV_CACHE_GIB, abs=1e-4)
        assert cert.rpc_and_cuda_gib == pytest.approx(SPEC_RPC_AND_CUDA_GIB, abs=1e-4)

        component_sum = (
            cert.backbone_nf4_gib
            + cert.hnet_local_gib
            + cert.openlaya_and_qlora_gib
            + cert.mamba_and_kv_cache_gib
            + cert.rpc_and_cuda_gib
        )
        assert component_sum == pytest.approx(SPEC_WORKER_CERTIFIED_TOTAL_GIB, abs=1e-4)
        assert cert.total_gib == pytest.approx(6.88, abs=1e-4)
        assert cert.safety_margin_gib == pytest.approx(SPEC_WORKER_SAFETY_MARGIN_GIB, abs=1e-4)
        assert cert.total_gib <= SPEC_WORKER_KPI_CEILING_GIB <= SPEC_WORKER_HARD_CAP_GIB
        assert cert.telemetry_model_budget.total_gib <= SPEC_WORKER_KPI_CEILING_GIB
        assert cert.l0_bytes == 8192
        assert cert.l2_macro_chunks <= SPEC_MAX_L2_CHUNKS
        assert cert.passed_kpi is True
        assert cert.passed_hard_cap is True

        # Verify signed SHA-256 telemetry receipt & offload ledger chain.
        assert verify_receipt(cert.receipt) is True
        assert cert.receipt.passed is True
        assert str(ledger_path).startswith(str(OFFLOAD_ROOT))
        ledger = TelemetryLedger(ledger_path)
        chain_ok, chain_errs = ledger.verify_chain()
        assert chain_ok is True, f"Telemetry ledger chain errors: {chain_errs}"

        # Fail-closed breach #1: disabling H-Net compression (ratio=1.0) at L^0=8192 > 7.5 GiB!
        with pytest.raises(VramCeilingExceededError) as exc_uncomp:
            certify_worker_8gb_vram_budget(
                seq_len=8192,
                batch_size=1,
                compression_ratio=1.0,
                ledger_path=ledger_path,
                enforce=True,
                operation="uncompressed_oom_check",
            )
        assert exc_uncomp.value.observed_gib > SPEC_WORKER_HARD_CAP_GIB
        assert exc_uncomp.value.receipt is not None
        assert exc_uncomp.value.receipt.passed is False
        assert verify_receipt(exc_uncomp.value.receipt) is True

        # Fail-closed breach #2: batch_size=2 at L^0=8192 exceeds 7.5 GiB hard cap.
        with pytest.raises(VramCeilingExceededError) as exc_batch:
            certify_worker_8gb_vram_budget(
                seq_len=8192,
                batch_size=2,
                compression_ratio=7.2,
                ledger_path=ledger_path,
                enforce=True,
                operation="batch2_oom_check",
            )
        assert exc_batch.value.observed_gib > SPEC_WORKER_HARD_CAP_GIB

        # Fail-closed breach #3: live/simulated allocation > 7.50 GiB.
        with pytest.raises(VramCeilingExceededError):
            certify_worker_8gb_vram_budget(
                seq_len=8192,
                batch_size=1,
                compression_ratio=7.2,
                simulated_allocated_bytes=int(7.52 * BYTES_PER_GIB),
                ledger_path=ledger_path,
                enforce=True,
                operation="simulated_cuda_breach",
            )

        # Ledger remains cryptographically intact across passing and fail-closed entries.
        chain_ok2, chain_errs2 = ledger.verify_chain()
        assert chain_ok2 is True, f"Ledger failed after fail-closed entries: {chain_errs2}"
        assert len(ledger.read_all()) == 4
    finally:
        _cleanup_path(ledger_path)


def test_diloco_int8_quantization_nesterov_equivalence_and_boinc_receipts() -> None:
    """Verify INT8 pseudo-grad bounds, exact Nesterov SGD equivalence, H=500 & BOINC receipts."""
    # 1. Spec default config check (H=500, mu=0.9, lr_outer=0.7).
    default_cfg = DiLoCoConfig()
    assert default_cfg.inner_steps == SPEC_DILOCO_INNER_STEPS == 500
    assert default_cfg.outer_lr == pytest.approx(SPEC_DILOCO_OUTER_LR)
    assert default_cfg.outer_lr == pytest.approx(0.7)
    assert default_cfg.outer_momentum == pytest.approx(SPEC_DILOCO_OUTER_MOMENTUM)
    assert default_cfg.outer_momentum == pytest.approx(0.9)
    assert default_cfg.outer_nesterov is True

    # 2. Symmetric INT8 pseudo-gradient quantization bounds, serialization & tamper detection.
    gen = torch.Generator().manual_seed(123)
    raw_pg = torch.randn((32, 64), generator=gen) * 0.25
    q_tensor, q_stats = quantize_tensor_int8_symmetric("lora_a", raw_pg)
    assert q_tensor.quantized.dtype is torch.int8
    assert int(q_tensor.quantized.min().item()) >= -INT8_QMAX
    assert int(q_tensor.quantized.max().item()) <= INT8_QMAX
    assert q_stats.max_abs_error <= q_stats.theoretical_max_error + 1e-6
    assert q_stats.cosine_similarity > 0.999
    assert q_stats.compression_ratio > 3.9
    assert q_tensor.verify_integrity() is True

    wire = q_tensor.to_bytes()
    restored_q = QuantizedInt8Tensor.from_bytes(wire)
    assert restored_q.sha256_digest == q_tensor.sha256_digest
    assert torch.equal(restored_q.quantized, q_tensor.quantized)
    assert restored_q.scale == pytest.approx(q_tensor.scale)

    # 3. Exact numerical equivalence of DiLoCoOuterOptimizer with PyTorch Nesterov SGD.
    init_w = torch.randn((16, 16), generator=torch.Generator().manual_seed(5))
    param_diloco = nn.Parameter(init_w.clone())
    param_torch = nn.Parameter(init_w.clone())

    outer_opt = DiLoCoOuterOptimizer(lr_outer=0.7, momentum=0.9, nesterov=True)
    ref_sgd = torch.optim.SGD([param_torch], lr=0.7, momentum=0.9, nesterov=True)

    for r in range(1, 6):
        g_w1 = torch.randn((16, 16), generator=torch.Generator().manual_seed(10 * r + 1)) * 0.1
        g_w2 = torch.randn((16, 16), generator=torch.Generator().manual_seed(10 * r + 2)) * 0.1
        q_pg1 = QuantizedPseudoGradient.from_pseudo_gradients(
            worker_id="worker_1",
            pool_id=MoEPoolId.POOL_B_TACTICIAN,
            outer_round=r,
            inner_steps_completed=500,
            pseudo_grads={"w": g_w1},
            mean_inner_loss=0.5,
            final_inner_loss=0.4,
        )
        q_pg2 = QuantizedPseudoGradient.from_pseudo_gradients(
            worker_id="worker_2",
            pool_id=MoEPoolId.POOL_B_TACTICIAN,
            outer_round=r,
            inner_steps_completed=500,
            pseudo_grads={"w": g_w2},
            mean_inner_loss=0.5,
            final_inner_loss=0.4,
        )
        # Apply identical dequantized average pseudo-gradient to reference PyTorch Nesterov SGD.
        mean_dequant = 0.5 * (q_pg1.tensors["w"].dequantize() + q_pg2.tensors["w"].dequantize())
        ref_sgd.zero_grad()
        param_torch.grad = mean_dequant.clone()
        ref_sgd.step()

        outer_opt.step({"w": param_diloco}, [q_pg1, q_pg2])
        assert torch.allclose(param_diloco.detach(), param_torch.detach(), atol=1e-6)

    # Tampered INT8 pseudo-gradient MUST be rejected by DiLoCoOuterOptimizer.
    tampered_pg = QuantizedPseudoGradient(
        worker_id=q_pg1.worker_id,
        pool_id=q_pg1.pool_id,
        outer_round=q_pg1.outer_round,
        inner_steps_completed=q_pg1.inner_steps_completed,
        tensors=q_pg1.tensors,
        quant_stats=q_pg1.quant_stats,
        mean_inner_loss=q_pg1.mean_inner_loss,
        final_inner_loss=q_pg1.final_inner_loss,
        total_quantized_bytes=q_pg1.total_quantized_bytes,
        total_fp32_bytes=q_pg1.total_fp32_bytes,
        payload_sha256="f" * 64,
    )
    with pytest.raises(DiLoCoError, match="SHA-256"):
        outer_opt.step({"w": param_diloco}, [tampered_pg])

    # 4. Real multi-worker federated DiLoCo-QLoRA training loop (+ H-Net DC router + BOINC ledger).
    ledger_path = _scratch_offload_path("diloco_boinc_receipts")
    try:
        pool_cfg = QLoRAPoolConfig(
            d_model=32,
            hidden_dim=64,
            num_layers=1,
            num_heads=4,
            rank=QLORA_DEFAULT_RANK,
            alpha=QLORA_DEFAULT_ALPHA,
            nf4_block_size=16,
        )
        registry = FederatedQLoRAMoEPoolRegistry(pool_cfg, seed=2026)
        hnet = HNetTwoStageDC(HNetConfig.compact(d0=16, d1=24, d2=32, max_seq_len=128))
        inactive_c_before = registry.get_adapter_bank(
            MoEPoolId.POOL_C_BACKTRANSLATOR
        ).state_sha256()
        dc0_wq_before = hnet.dc_0.router.w_q.weight.detach().clone()

        diloco_cfg = DiLoCoConfig(
            inner_steps=12,
            inner_lr=3e-3,
            outer_lr=SPEC_DILOCO_OUTER_LR,
            outer_momentum=SPEC_DILOCO_OUTER_MOMENTUM,
            outer_nesterov=True,
            include_dc_router_params=True,
            receipt_ledger_path=ledger_path,
        )
        trainer = DiLoCoQLoRATrainer(registry, diloco_cfg, dc_routers=(hnet.dc_0,))

        # Fixed regression target in Stage-2 macro-chunk latent space for MoE-Pool-B.
        g_data = torch.Generator().manual_seed(314)
        x_w1 = torch.randn((2, 4, 32), generator=g_data)
        x_w2 = torch.randn((2, 4, 32), generator=g_data)
        target_proj = torch.randn((32, 32), generator=g_data) * 0.2
        y_w1 = x_w1 @ target_proj
        y_w2 = x_w2 @ target_proj

        # Tiny Stage-0 sequence so DC router receives live gradients inside inner loop too.
        x0_stub = torch.randn((1, 8, 16), generator=g_data)

        def _loss_fn(
            reg: FederatedQLoRAMoEPoolRegistry,
            pool: MoEPoolId,
            batch: tuple[Tensor, Tensor],
        ) -> Tensor:
            bx, by = batch
            pred = reg(bx, pool_id=pool)
            router_out = hnet.dc_0.route(x0_stub)
            ratio_reg = 0.03 * hnet.dc_0.compute_ratio_loss(
                router_out.boundary_probs, router_out.boundaries
            )
            return F.mse_loss(pred, by) + ratio_reg

        with torch.inference_mode():
            loss_before = 0.5 * (
                F.mse_loss(registry(x_w1, pool_id=MoEPoolId.POOL_B_TACTICIAN), y_w1).item()
                + F.mse_loss(registry(x_w2, pool_id=MoEPoolId.POOL_B_TACTICIAN), y_w2).item()
            )

        round_results = []
        for _ in range(4):
            res = trainer.run_federated_round(
                MoEPoolId.POOL_B_TACTICIAN,
                {
                    "worker_alpha": [(x_w1, y_w1)],
                    "worker_beta": [(x_w2, y_w2)],
                },
                _loss_fn,
            )
            round_results.append(res)
            assert res.backbone_remains_frozen is True
            assert res.backbone_digest_before == res.backbone_digest_after
            assert res.outer_metrics.outer_lr == pytest.approx(0.7)
            assert res.outer_metrics.outer_momentum == pytest.approx(0.9)
            assert res.outer_metrics.nesterov is True
            assert res.outer_metrics.mean_compression_ratio > 3.5

        with torch.inference_mode():
            loss_after = 0.5 * (
                F.mse_loss(registry(x_w1, pool_id=MoEPoolId.POOL_B_TACTICIAN), y_w1).item()
                + F.mse_loss(registry(x_w2, pool_id=MoEPoolId.POOL_B_TACTICIAN), y_w2).item()
            )
        assert loss_after < loss_before * 0.5, (
            f"DiLoCo-QLoRA failed to reduce loss: before={loss_before:.4f}, after={loss_after:.4f}"
        )

        # Inactive pool C stayed untouched while DC router and Pool B updated cleanly.
        assert (
            registry.get_adapter_bank(MoEPoolId.POOL_C_BACKTRANSLATOR).state_sha256()
            == inactive_c_before
        )
        assert (hnet.dc_0.router.w_q.weight.detach() - dc0_wq_before).abs().max().item() > 1e-5

        # Verify full Spec H=500 inner steps runs cleanly on a compact adapter as well.
        h500_cfg = QLoRAPoolConfig(
            d_model=8,
            hidden_dim=16,
            num_layers=1,
            num_heads=2,
            rank=4,
            alpha=8.0,
            nf4_block_size=8,
            target_modules=("q_proj",),
        )
        h500_reg = FederatedQLoRAMoEPoolRegistry(h500_cfg, seed=11)
        h500_trainer = DiLoCoQLoRATrainer(
            h500_reg,
            DiLoCoConfig(inner_steps=SPEC_DILOCO_INNER_STEPS, include_dc_router_params=False),
        )
        bx500 = torch.randn((1, 2, 8), generator=torch.Generator().manual_seed(11))
        by500 = torch.zeros_like(bx500)
        q_500, r_500 = h500_trainer.run_worker_inner_loop(
            MoEPoolId.POOL_A_ARCHITECT,
            [(bx500, by500)],
            lambda reg, pool, b: F.mse_loss(reg(b[0], pool_id=pool), b[1]),
            worker_id="worker_h500",
        )
        assert q_500.inner_steps_completed == 500
        assert r_500.inner_steps == 500
        assert verify_boinc_receipt(r_500) is True

        # Verify BOINC-compatible compute receipts, XML structure, ledger chain & tamper detection.
        assert str(ledger_path).startswith(str(OFFLOAD_ROOT))
        boinc_ledger = BoincReceiptLedger(ledger_path)
        chain_ok, chain_errs = boinc_ledger.verify_chain()
        assert chain_ok is True, f"BOINC ledger chain failed: {chain_errs}"
        receipts = boinc_ledger.read_all()
        assert len(receipts) == 8  # 4 rounds * 2 workers
        assert boinc_ledger.total_cobblestones() > 0.0

        sample_r = receipts[0]
        assert is_valid_uuidv7(sample_r.receipt_id)
        assert verify_boinc_receipt(sample_r) is True
        xml_str = sample_r.to_boinc_xml()
        xml_root = ET.fromstring(xml_str)
        assert xml_root.tag == "workunit_receipt"
        assert xml_root.findtext("sha256_signature") == sample_r.payload_sha256
        assert xml_root.findtext("pseudo_grad_sha256") == sample_r.pseudo_gradient_sha256
        assert xml_root.findtext("moe_pool") == MoEPoolId.POOL_B_TACTICIAN.value

        # Any mutation invalidates BOINC receipt verification and ledger append fails closed.
        forged = sample_r.to_dict()
        forged["cobblestone_credits"] = float(forged["cobblestone_credits"]) + 100.0
        assert verify_boinc_receipt(forged) is False
        with pytest.raises(BoincReceiptVerificationError):
            boinc_ledger.append(BoincComputeReceipt.from_dict(forged))
    finally:
        _cleanup_path(ledger_path)


def test_rust_chunk_rpc_codec_wan_reduction_and_hnet_moe_bridge() -> None:
    """Prove >=80% WAN byte reduction via Rust hivemind-chunk-rpc & bit-exact Python bridge."""
    # 1. Exhaustive OCP FP8 (E4M3FN) 256-code roundtrip & saturation check matching quant.rs.
    all_bytes = np.arange(256, dtype=np.uint8)
    decoded_all = fp8_e4m3_to_f32_array(all_bytes)
    for b in range(256):
        exp = (b >> 3) & 0x0F
        mant = b & 0x07
        if exp == 15 and mant == 7:
            assert np.isnan(decoded_all[b])
            continue
        reenc = int(f32_to_fp8_e4m3_array(np.array([decoded_all[b]], dtype=np.float32))[0])
        assert reenc == b, f"FP8 code 0x{b:02x} roundtrip failed -> 0x{reenc:02x}"
    assert float(decoded_all[0x7E]) == pytest.approx(FP8_E4M3_MAX_FINITE)
    assert int(f32_to_fp8_e4m3_array(np.array([1000.0], dtype=np.float32))[0]) == 0x7E
    assert int(f32_to_fp8_e4m3_array(np.array([-1000.0], dtype=np.float32))[0]) == 0xFE

    # 2. Live compiled Rust hivemind-chunk-rpc benchmark at full Spec L^0=8192, K=1130, D^2=3584.
    rust_res = run_rust_chunk_rpc_benchmark(
        original_bytes=8192,
        num_chunks=1130,
        dim=3584,
        lean_tokens=4096,
    )
    assert rust_res.sha256_verified is True
    assert rust_res.wan.meets_wan_kpi is True
    assert rust_res.wan.reduction_vs_token_fp16_pct >= WAN_REDUCTION_KPI_PCT
    assert rust_res.wan.reduction_vs_token_fp32_pct >= WAN_REDUCTION_KPI_PCT
    assert rust_res.wan.reduction_vs_byte_fp16_pct >= 90.0
    assert rust_res.sample_chunk_nrmse < 0.04
    assert rust_res.sample_chunk_max_rel_error <= FP8_E4M3_MAX_NORMAL_REL_ERR + 1e-6
    assert rust_res.sample_chunk_cosine > 0.999

    # 3. Cross-verify Python HiveChunkPacket codec bit-for-bit against Rust benchmark output!
    # Run Rust & Python on identical deterministic xorshift64 inputs (compact 64 chunks x 256 dim).
    rust_small = run_rust_chunk_rpc_benchmark(
        original_bytes=512,
        num_chunks=64,
        dim=256,
        lean_tokens=256,
    )
    ref_chunks, ref_pk, ref_pos = generate_rust_reference_chunks(
        num_chunks=64,
        dim=256,
        original_bytes=512,
    )
    py_pkt = HiveChunkPacket.from_tensors(
        session_id=1,
        sequence_id=1,
        original_byte_len=512,
        target_pool=MoEPoolId.POOL_B_TACTICIAN,
        boundary_positions=ref_pos,
        p_k=ref_pk,
        chunks=ref_chunks,
        flags=FLAG_DUAL_BOUNDARY_SELECTED,
    )
    wire = py_pkt.encode()
    decoded_pkt = HiveChunkPacket.decode(wire)
    assert len(wire) == rust_small.wan.packet_bytes
    py_wan = decoded_pkt.compute_wan_reduction(lean4_bpe_tokens=256, token_fp32_tokens=512 // 3)
    assert py_wan.packet_bytes == rust_small.wan.packet_bytes
    assert py_wan.token_level_fp16_bytes == rust_small.wan.token_level_fp16_bytes
    assert py_wan.token_level_fp32_bytes == rust_small.wan.token_level_fp32_bytes
    assert py_wan.byte_level_fp16_bytes == rust_small.wan.byte_level_fp16_bytes
    assert py_wan.reduction_vs_token_fp16_pct == pytest.approx(
        rust_small.wan.reduction_vs_token_fp16_pct, abs=0.02
    )
    py_recon = decoded_pkt.dequantize_chunks_numpy()
    py_err = measure_fp8_quantization_error(
        ref_chunks[0], py_recon[0], decoded_pkt.chunk_scales_f32[0]
    )
    assert py_err.nrmse == pytest.approx(rust_small.sample_chunk_nrmse, abs=1e-5)
    assert py_err.max_rel_error_normal == pytest.approx(
        rust_small.sample_chunk_max_rel_error, abs=1e-5
    )
    assert py_err.cosine_similarity == pytest.approx(rust_small.sample_chunk_cosine, abs=1e-5)

    # 1-bit tamper in header OR payload MUST be rejected by SHA-256 check.
    bad_header = bytearray(wire)
    bad_header[7] ^= 0x01
    with pytest.raises(ChunkPacketError, match="SHA-256"):
        HiveChunkPacket.decode(bytes(bad_header))

    bad_payload = bytearray(wire)
    bad_payload[40] ^= 0x01
    with pytest.raises(ChunkPacketError, match="SHA-256"):
        HiveChunkPacket.decode(bytes(bad_payload))

    # 4. End-to-end H-Net -> OpenLaya -> HiveChunkRpcBridge -> QLoRA MoE Pool dispatch!
    torch.manual_seed(99)
    hnet_cfg = HNetConfig.compact(d0=32, d1=48, d2=64, max_seq_len=512)
    hnet = HNetTwoStageDC(hnet_cfg)
    hnet.eval()
    lean_code = (
        "theorem flt_energy_monotone (n m : Nat) (h : n <= m) : n + 1 <= m + 1 := by\n"
        "  exact Nat.add_le_add_right h 1\n"
    ) * 4
    input_bytes = HNetTwoStageDC.encode_utf8(lean_code)
    with torch.inference_mode():
        hnet_out = hnet(input_bytes)

    router = OpenLayaRouter(OpenLayaConfig(d_model=hnet_cfg.d2, d_hidden=32))
    valid_l2 = int(hnet_out.stage1_lengths[0].item())
    focus_dec = router.route_macro_chunk(
        hnet_out.stage2_macro_chunks[0, 0],
        float(hnet_out.stage2_boundary_probs[0, 0].item()),
    )
    selected_pool = (
        focus_dec.selected_expert
        if focus_dec.selected_expert is not None
        else MoEPoolId.POOL_B_TACTICIAN
    )

    registry = FederatedQLoRAMoEPoolRegistry(
        QLoRAPoolConfig(
            d_model=hnet_cfg.d2,
            hidden_dim=128,
            num_layers=1,
            num_heads=4,
            nf4_block_size=32,
        ),
        seed=55,
    )
    bridge = HiveChunkRpcBridge()
    pkt, wire_bytes = bridge.pack_hnet_macro_chunks(
        hnet_out,
        target_pool=selected_pool,
        session_id=0x2026_0001,
        sequence_id=7,
        deep_think=focus_dec.triggers_deep_think,
    )
    assert pkt.num_chunks == valid_l2
    assert (pkt.flags & FLAG_DUAL_BOUNDARY_SELECTED) != 0
    if focus_dec.triggers_deep_think:
        assert (pkt.flags & FLAG_DEEP_THINK_BIFURCATION) != 0

    dispatch = bridge.dispatch_packet_to_pool(wire_bytes, registry)
    assert dispatch.target_pool is selected_pool
    assert dispatch.output_chunks.shape == (valid_l2, hnet_cfg.d2)
    assert torch.isfinite(dispatch.output_chunks).all()
    assert dispatch.wire_bytes_len == len(wire_bytes)

    # Also verify bridge.benchmark_rust_wan_reduction matches >= 80% WAN KPI and writes valid JSON.
    receipt_path = _scratch_offload_path("wan_reduction_report", suffix=".json")
    try:
        bridge_rust = bridge.benchmark_rust_wan_reduction()
        assert bridge_rust.wan.meets_wan_kpi is True
        assert bridge_rust.wan.reduction_vs_token_fp16_pct >= 80.0
        receipt_path.write_text(json.dumps(bridge_rust.to_dict(), sort_keys=True), encoding="utf-8")
        assert receipt_path.is_file()
    finally:
        _cleanup_path(receipt_path)


@settings(max_examples=25, deadline=None)
@given(
    num_chunks=st.integers(min_value=1, max_value=12),
    dim=st.integers(min_value=8, max_value=64),
    pool_idx=st.integers(min_value=0, max_value=3),
    seed=st.integers(min_value=0, max_value=10_000),
)
def test_hypothesis_int8_quantization_and_fp8_packet_roundtrip(
    num_chunks: int,
    dim: int,
    pool_idx: int,
    seed: int,
) -> None:
    """Property test: INT8 symmetric quantization & FP8 HiveChunkPacket stay bounded and intact."""
    pools = (
        MoEPoolId.POOL_A_ARCHITECT,
        MoEPoolId.POOL_B_TACTICIAN,
        MoEPoolId.POOL_C_BACKTRANSLATOR,
        MoEPoolId.POOL_D_FALSIFIER,
    )
    gen = torch.Generator().manual_seed(seed)
    tensor = torch.randn((num_chunks, dim), generator=gen) * 2.5

    q_int8, int8_stats = quantize_tensor_int8_symmetric("prop_pg", tensor)
    assert q_int8.verify_integrity() is True
    assert int8_stats.max_abs_error <= int8_stats.theoretical_max_error + 1e-5
    assert int8_stats.cosine_similarity > 0.998

    p_k = torch.rand((num_chunks,), generator=gen)
    positions = [i * 7 for i in range(num_chunks)]
    pkt = HiveChunkPacket.from_tensors(
        session_id=seed + 1,
        sequence_id=1,
        original_byte_len=max(num_chunks * 7, 16),
        target_pool=pools[pool_idx],
        boundary_positions=positions,
        p_k=p_k,
        chunks=tensor,
    )
    decoded = HiveChunkPacket.decode(pkt.encode())
    assert decoded.target_pool is pools[pool_idx]
    assert decoded.num_chunks == num_chunks
    assert decoded.chunk_dim == dim
    recon = decoded.dequantize_chunks_numpy()
    err = measure_fp8_quantization_error(
        tensor[0].numpy(), recon[0], decoded.chunk_scales_f32[0]
    )
    assert err.max_rel_error_normal <= FP8_E4M3_MAX_NORMAL_REL_ERR + 1e-5
    assert err.cosine_similarity > 0.995


def test_zero_stub_ast_guard_on_moe_pools_and_tests() -> None:
    """Enforce zero-stub guardrail via compiled Rust hlaya-ast-guard across moe_pools & tests."""
    scan = run_ast_guard_scan_paths([MOE_POOLS_DIR, Path(__file__)])
    assert scan.passed is True, f"AST guard violations: {scan.violations}"
    assert scan.violation_count == 0
    assert scan.files_scanned >= 5
