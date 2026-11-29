"""Tests for H-Net Appendix F 16 GB modular distillation & mcp-vram-telemetry.

Verifies every acceptance criterion of slice ``HLAYA-S2-02``:
- Real packed 4-bit NF4 quantized linear layers + frozen 7B backbone adapter interface
  (~3.80 GiB NF4 budget, permanent eval mode, bit-for-bit weight immutability, and
  differentiable pass-through gradients).
- Stage 2A warmup (``L_BCE`` boundary alignment + ``0.02 * L_MSE`` causally 1-step
  shifted hidden alignment eliminating tokenization bias and future leakage).
- Stage 2B end-to-end release (progressive decay of ``L_BCE``/``L_MSE`` down to ``0.0``
  into pure ``L_AR + 0.03 * (L_ratio^0 + L_ratio^1)``).
- Stage 2A -> Stage 2B loss descent on Lean 4 UTF-8 byte batches (including streamed
  ``hivelean_2026_v1.parquet`` with manifest SHA-256 verification and ``NS_OPENAI_TRAP``
  isolation).
- Exact ``<= 15.2 GiB`` Appendix F distillation peak accounting and ``<= 7.2 GiB``
  (certified ``~6.88 GiB``) worker 8 GB GPU budget accounting.
- Hard fail-closed enforcement (``> 7.5 GiB`` worker ceiling, ``> 15.2 GiB`` distill
  ceiling), tamper-evident SHA-256 receipts & hash-chained JSONL ledgers, and
  ``python -m hlaya_moe.telemetry`` CLI exit codes.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import torch
import torch.nn as nn
import torch.nn.functional as F

from hlaya_moe.distill import (
    NF4_QUANT_LEVELS,
    STAGE_2A_MSE_WEIGHT,
    STAGE_2B_RATIO_ALPHA,
    AppendixFDistillationConfig,
    AppendixFDistiller,
    DistillationPhase,
    FrozenQuantizedBackboneAdapter,
    LeanByteBatchLoader,
    NF4QuantizationSpec,
    NF4QuantizedLinear,
    ReferenceLeanTokenizer,
    compute_boundary_bce_loss,
    compute_causally_shifted_mse_loss,
    extract_selected_byte_indices,
    project_macro_targets_to_stage1,
)
from hlaya_moe.hnet import HNetConfig
from hlaya_moe.telemetry import (
    BYTES_PER_GIB,
    DEFAULT_BENCHMARKS_DIR,
    DISTILL_16GB_HARD_CEILING_GIB,
    OFFLOAD_ROOT,
    WORKER_HARD_CEILING_GIB,
    WORKER_KPI_CEILING_GIB,
    ReceiptVerificationError,
    TelemetryLedger,
    TelemetryProfile,
    VramCeilingExceededError,
    VramTelemetryProfiler,
    compute_payload_sha256,
    enforce_vram_ceiling,
    estimate_distill_vram_budget,
    estimate_worker_vram_budget,
    read_process_rss_bytes,
    verify_receipt,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
PYTHON_SRC = REPO_ROOT / "python"
LEAN_INTERFACE_PATH = REPO_ROOT / "lean" / "HiveLeanInterfaces" / "Basic.lean"
LEAN_PROOFS_PATH = REPO_ROOT / "lean" / "HiveLeanProofs" / "BasicProofs.lean"
HIVELEAN_PARQUET_PATH = OFFLOAD_ROOT / "datasets" / "hivelean_2026_v1.parquet"
HIVELEAN_MANIFEST_PATH = OFFLOAD_ROOT / "datasets" / "hivelean_2026_v1.manifest.json"


def _make_offload_ledger_path(prefix: str) -> Path:
    """Create a unique scratch ledger path strictly under the /mnt/data offload root."""
    out_dir = DEFAULT_BENCHMARKS_DIR / "test_receipts"
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir / f"{prefix}_{uuid.uuid4().hex[:10]}.jsonl"


def _cleanup_path(path: Path) -> None:
    if path.exists():
        path.unlink()


def test_nf4_quantized_linear_and_frozen_backbone_adapter_interface() -> None:
    """NF4QuantizedLinear packs 4-bit weights and FrozenQuantizedBackboneAdapter stays frozen."""
    assert len(NF4_QUANT_LEVELS) == 16
    assert NF4_QUANT_LEVELS[0] == -1.0 and NF4_QUANT_LEVELS[-1] == 1.0
    assert list(NF4_QUANT_LEVELS) == sorted(NF4_QUANT_LEVELS)

    torch.manual_seed(17)
    ref_linear = nn.Linear(128, 256, bias=False)
    nn.init.normal_(ref_linear.weight, mean=0.0, std=0.05)

    q_linear = NF4QuantizedLinear.from_linear(ref_linear, block_size=64)
    # Zero trainable parameters, real packed uint8 nibble storage.
    assert sum(p.numel() for p in q_linear.parameters()) == 0
    fp32_bytes = ref_linear.weight.numel() * 4
    assert q_linear.storage_bytes() < fp32_bytes * 0.20

    # High-fidelity NF4 dequantization reconstruction.
    w_dequant = q_linear.dequantize(torch.float32)
    cos_sim = F.cosine_similarity(
        ref_linear.weight.detach().reshape(1, -1),
        w_dequant.reshape(1, -1),
    ).item()
    assert cos_sim > 0.99

    # Differentiable input pass-through with zero trainable parameters.
    x = torch.randn(2, 6, 128, requires_grad=True)
    y = q_linear(x)
    assert y.shape == (2, 6, 256)
    y.sum().backward()
    assert x.grad is not None and torch.isfinite(x.grad).all()
    assert x.grad.abs().sum().item() > 0.0

    # Canonical 7B NF4 specs (~3.80 GiB VRAM budget per Spec Section 3.3).
    qwen_spec = NF4QuantizationSpec.qwen2_5_coder_7b()
    deepseek_spec = NF4QuantizationSpec.deepseek_r1_distill_qwen_7b()
    assert 3.70 <= qwen_spec.estimated_vram_gib() <= 3.90
    assert 3.70 <= deepseek_spec.estimated_vram_gib() <= 3.90

    # FrozenQuantizedBackboneAdapter enforces permanent eval() and freeze invariance.
    adapter = FrozenQuantizedBackboneAdapter.build_nf4_transformer(
        d_model=48,
        num_layers=2,
        num_heads=4,
        spec=qwen_spec,
        block_size=32,
        seed=99,
    )
    adapter.assert_frozen()
    assert adapter.quantized_buffer_bytes() > 0
    assert 3.70 <= adapter.nf4_vram_budget_gib <= 3.90

    adapter.train(True)
    assert adapter.training is False
    assert adapter.backbone.training is False

    # External pretrained module wrapper freezes all parameters automatically.
    external = nn.Sequential(
        nn.Linear(32, 32, bias=False),
        nn.SiLU(),
        nn.Linear(32, 32, bias=False),
    )
    assert any(p.requires_grad for p in external.parameters())
    wrapped = FrozenQuantizedBackboneAdapter.from_pretrained_module(external, d_model=32)
    wrapped.assert_frozen()
    assert all(not p.requires_grad for p in wrapped.parameters())


def test_causally_1step_shifted_mse_and_zero_tokenization_bias() -> None:
    """Causally 1-step shifted L_MSE matches student[1:] vs teacher[:-1] with 0 future leakage."""
    torch.manual_seed(29)
    student = torch.randn(2, 6, 32, requires_grad=True)
    teacher = torch.randn(2, 6, 32, requires_grad=True)

    # 1. Direct sequence mode: exact 1-step shift student[:, 1:] vs teacher[:, :-1].
    mse_direct, count_direct = compute_causally_shifted_mse_loss(student, teacher)
    expected_shifted = F.mse_loss(student[:, 1:, :], teacher[:, :-1, :].detach())
    unshifted = F.mse_loss(student, teacher.detach())
    assert count_direct == 2 * 5
    assert torch.allclose(mse_direct, expected_shifted, atol=1e-6)
    assert not torch.allclose(mse_direct, unshifted, atol=1e-3)

    # Gradient flows strictly into student[:, 1:], never into teacher or student[:, 0].
    grad_s, grad_t = torch.autograd.grad(
        mse_direct,
        (student, teacher),
        allow_unused=True,
    )
    assert grad_t is None
    assert grad_s is not None
    assert grad_s[:, 0, :].abs().max().item() == 0.0
    assert grad_s[:, 1:, :].abs().min().item() > 0.0

    # 2. Dynamic byte-indexed mode reduces identically to 1-step shift on exact token starts.
    # Token spans: [0..2], [3..5], [6..8], [9..11], [12..14], [15..17]
    token_ids = torch.tensor(
        [
            [0, 0, 0, 1, 1, 1, 2, 2, 2, 3, 3, 3, 4, 4, 4, 5, 5, 5],
            [0, 0, 0, 1, 1, 1, 2, 2, 2, 3, 3, 3, 4, 4, 4, 5, 5, 5],
        ],
        dtype=torch.long,
    )
    exact_starts = torch.tensor([[0, 3, 6, 9, 12, 15], [0, 3, 6, 9, 12, 15]], dtype=torch.long)
    mse_indexed, count_indexed = compute_causally_shifted_mse_loss(
        student,
        teacher,
        student_byte_indices=exact_starts,
        teacher_token_ids=token_ids,
    )
    assert count_indexed == count_direct
    assert torch.allclose(mse_indexed, expected_shifted, atol=1e-6)

    # 3. Strict causal invariance under suffix perturbation (zero tokenization bias!).
    lean_snippet = (
        "theorem flt_norm_bound (x y : Nat) : ∀ n : Nat, x + y ≤ n → x ≤ n := by\n"
        "  intro n h\n"
        "  exact Nat.le_trans (Nat.le_add_right x y) h\n"
    ).encode()
    seq_len = len(lean_snippet)
    cut_t = seq_len // 2
    # Ensure cut_t does not split inside a multibyte UTF-8 sequence.
    while (lean_snippet[cut_t] & 0xC0) == 0x80:
        cut_t += 1

    orig_bytes = list(lean_snippet)
    pert_bytes = [*orig_bytes[: cut_t + 1], *([ord("Z")] * (seq_len - cut_t - 1))]
    x_orig = torch.tensor([orig_bytes], dtype=torch.long)
    x_pert = torch.tensor([pert_bytes], dtype=torch.long)

    tokenizer = ReferenceLeanTokenizer()
    tok_orig = tokenizer.tokenize_batch(x_orig)
    tok_pert = tokenizer.tokenize_batch(x_pert)

    # Causal prefix boundary targets and token IDs up to cut_t must be bit-for-bit identical.
    assert torch.equal(
        tok_orig.stage0_boundary_targets[:, : cut_t + 1],
        tok_pert.stage0_boundary_targets[:, : cut_t + 1],
    )
    assert torch.equal(
        tok_orig.macro_boundary_targets[:, : cut_t + 1],
        tok_pert.macro_boundary_targets[:, : cut_t + 1],
    )
    assert torch.equal(
        tok_orig.macro_token_ids[:, : cut_t + 1],
        tok_pert.macro_token_ids[:, : cut_t + 1],
    )

    backbone = FrozenQuantizedBackboneAdapter.build_nf4_transformer(
        d_model=32,
        num_layers=2,
        num_heads=4,
        block_size=16,
        seed=123,
    )
    h_orig, _ = backbone.compute_teacher_hidden_states(x_orig, tok_orig.macro_spans)
    h_pert, _ = backbone.compute_teacher_hidden_states(x_pert, tok_pert.macro_spans)

    # Every 1-step shifted teacher target for positions <= cut_t must be bit-for-bit invariant!
    shifted_k_at_cut = int(tok_orig.macro_token_ids[0, cut_t].item()) - 1
    assert shifted_k_at_cut >= 1
    assert torch.allclose(
        h_orig[:, : shifted_k_at_cut + 1, :],
        h_pert[:, : shifted_k_at_cut + 1, :],
        atol=1e-6,
    )


def test_stage_2a_to_2b_schedule_and_bce_gradient_flow() -> None:
    """Verify exact Stage 2A (L_BCE + 0.02*L_MSE) -> Stage 2B (L_AR + 0.03*(L_r0+L_r1)) schedule."""
    cfg = AppendixFDistillationConfig(
        stage_2a_steps=10,
        stage_2b_steps=10,
        stage_2a_bce_weight=1.0,
        stage_2a_mse_weight=STAGE_2A_MSE_WEIGHT,
        stage_2b_ratio_alpha=STAGE_2B_RATIO_ALPHA,
        stage_2b_decay_fraction=0.5,
    )
    assert cfg.stage_2a_mse_weight == pytest.approx(0.02)
    assert cfg.stage_2b_ratio_alpha == pytest.approx(0.03)

    # Stage 2A weights.
    for step in range(10):
        w = cfg.weights_for_step(step)
        assert w.phase is DistillationPhase.STAGE_2A_WARMUP
        assert w.bce_weight == pytest.approx(1.0)
        assert w.mse_weight == pytest.approx(0.02)
        assert w.ratio_alpha == pytest.approx(0.0)

    # Stage 2B monotonic cosine decay -> exact 0.0 in second half.
    prev_bce = float("inf")
    for offset in range(10):
        w = cfg.weights_for_step(10 + offset)
        assert w.phase is DistillationPhase.STAGE_2B_RELEASE
        assert w.ar_weight == pytest.approx(1.0)
        assert w.ratio_alpha == pytest.approx(0.03)
        assert w.bce_weight <= prev_bce + 1e-12
        prev_bce = w.bce_weight

    w_final = cfg.weights_for_step(19)
    assert w_final.bce_weight == 0.0
    assert w_final.mse_weight == 0.0
    assert w_final.ratio_alpha == pytest.approx(0.03)

    # Verify BCE gradient flow into both Stage-0 and Stage-1 cosine routers.
    torch.manual_seed(55)
    hnet_cfg = HNetConfig.compact(
        d0=16,
        d1=24,
        d2=32,
        stage0_pattern="M2",
        stage1_encoder_pattern="T1M2",
        stage1_decoder_pattern="M2T1",
        stage2_layers=0,
        swa_window_size=16,
        stage1_num_heads=4,
        stage2_num_heads=4,
        mamba_d_state=4,
        mamba_headdim=4,
        mamba_chunk_size=8,
    )
    distiller = AppendixFDistiller.build(
        hnet_cfg,
        backbone_layers=1,
        backbone_heads=4,
        distill_config=cfg,
        block_size=16,
        seed=55,
    )
    loader = LeanByteBatchLoader.from_lean_files(
        [LEAN_INTERFACE_PATH, LEAN_PROOFS_PATH],
        seq_len=64,
        stride=32,
    )
    xb = loader.sample_batch(2, generator=torch.Generator().manual_seed(5))
    out = distiller.model(xb, compute_loss=True)
    tok = distiller.tokenizer.tokenize_batch(xb)
    s1_targets, s0_idx = project_macro_targets_to_stage1(
        tok.macro_boundary_targets,
        out.stage0_boundaries,
        out.stage1_mask,
    )
    assert s0_idx.shape == out.stage1_mask.shape
    s2_idx = extract_selected_byte_indices(
        out.stage1_boundaries,
        max_chunks=out.stage2_mask.shape[1],
        valid_mask=out.stage2_mask,
    )
    assert s2_idx.shape == out.stage2_mask.shape

    bce = compute_boundary_bce_loss(
        out.stage0_probs,
        tok.stage0_boundary_targets,
        stage1_probs=out.stage1_probs,
        stage1_targets=s1_targets,
        stage1_mask=out.stage1_mask,
    )
    assert torch.isfinite(bce)
    bce.backward()
    for dc in (distiller.model.dc_0, distiller.model.dc_1):
        assert dc.router.w_q.weight.grad is not None
        assert dc.router.w_k.weight.grad is not None
        assert dc.router.w_q.weight.grad.abs().sum().item() > 0.0
        assert dc.router.w_k.weight.grad.abs().sum().item() > 0.0

    # Verify exact Stage 2B tail total_loss == L_AR + 0.03 * (L_ratio^0 + L_ratio^1).
    distiller.optimizer.zero_grad(set_to_none=True)
    tail_loss, tail_out, tail_scalars = distiller.compute_step_objectives(xb, w_final)
    assert tail_out.ar_loss is not None
    expected_tail = tail_out.ar_loss + 0.03 * (tail_out.ratio_loss_0 + tail_out.ratio_loss_1)
    assert torch.allclose(tail_loss, expected_tail, atol=1e-6)
    assert tail_scalars["bce_loss"] == 0.0
    assert tail_scalars["mse_loss"] == 0.0


def test_appendix_f_stage_2a_to_2b_loss_descent_on_lean4_batches_and_parquet() -> None:
    """Verify full Stage 2A -> 2B loss descent on Lean 4 byte batches with frozen NF4 backbone."""
    torch.manual_seed(2026)

    # 1. Verify streamed HiveLean-2026 Parquet ingestion, SHA-256 manifest, and trap isolation.
    assert HIVELEAN_PARQUET_PATH.is_file(), f"Missing {HIVELEAN_PARQUET_PATH}"
    assert HIVELEAN_MANIFEST_PATH.is_file(), f"Missing {HIVELEAN_MANIFEST_PATH}"
    parquet_loader = LeanByteBatchLoader.from_hivelean_parquet(
        HIVELEAN_PARQUET_PATH,
        manifest_path=HIVELEAN_MANIFEST_PATH,
        seq_len=96,
        max_positive_records=256,
        exclude_traps=True,
    )
    assert parquet_loader.metadata["positive_records_loaded"] == 256
    assert parquet_loader.metadata["trap_records_excluded"] == 200
    assert len(str(parquet_loader.metadata["parquet_sha256"])) == 64

    # Combine curated HiveLean-2026 positive proof windows with local Lean 4 files.
    lean_file_loader = LeanByteBatchLoader.from_lean_files(
        [LEAN_INTERFACE_PATH, LEAN_PROOFS_PATH],
        seq_len=96,
        stride=24,
    )
    combined_windows = [
        *parquet_loader.dataset[:64].tolist(),
        *lean_file_loader.dataset[:64].tolist(),
    ]
    batch_loader = LeanByteBatchLoader(combined_windows, metadata=parquet_loader.metadata)

    ledger_path = _make_offload_ledger_path("appendix_f_distill")
    try:
        hnet_cfg = HNetConfig.compact(
            d0=32,
            d1=48,
            d2=64,
            stage0_pattern="M2",
            stage1_encoder_pattern="T1M2",
            stage1_decoder_pattern="M2T1",
            stage2_layers=0,
            swa_window_size=32,
            stage1_num_heads=4,
            stage2_num_heads=4,
            mamba_d_state=8,
            mamba_headdim=8,
            mamba_chunk_size=16,
        )
        distill_cfg = AppendixFDistillationConfig(
            lr_base=4e-3,
            weight_decay=0.01,
            stage_2a_steps=20,
            stage_2b_steps=20,
            stage_2a_bce_weight=1.0,
            stage_2a_mse_weight=0.02,
            stage_2b_ratio_alpha=0.03,
            stage_2b_decay_fraction=0.5,
            spec_seq_len=8192,
            spec_micro_batch_size=1,
            gradient_checkpointing=True,
            optimizer_bytes_per_param=12,
            telemetry_ledger_path=ledger_path,
        )
        distiller = AppendixFDistiller.build(
            hnet_cfg,
            backbone_spec=NF4QuantizationSpec.qwen2_5_coder_7b(),
            backbone_layers=2,
            backbone_heads=4,
            distill_config=distill_cfg,
            block_size=32,
            seed=2026,
        )

        # Snapshot trainable interface adapter weights before distillation.
        assert distiller.model.distill_in_adapter is not None
        assert distiller.model.distill_out_adapter is not None
        in_adapter_init = distiller.model.distill_in_adapter.up.weight.detach().clone()
        out_adapter_init = distiller.model.distill_out_adapter.up.weight.detach().clone()
        wq0_init = distiller.model.dc_0.router.w_q.weight.detach().clone()

        batches_2a = batch_loader.iter_batches(distill_cfg.stage_2a_steps, batch_size=4, seed=101)
        batches_2b = batch_loader.iter_batches(distill_cfg.stage_2b_steps, batch_size=4, seed=202)

        result = distiller.run_distillation(
            batches_2a,
            batches_2b,
            dataset_metadata=batch_loader.metadata,
        )

        # 2. Verify Stage 2A warmup loss descent (total, AR, BCE, and 1-step shifted MSE).
        s2a = result.stage_2a_history
        assert len(s2a) == 20
        assert all(m.phase is DistillationPhase.STAGE_2A_WARMUP for m in s2a)
        assert all(m.aligned_chunk_positions > 0 for m in s2a)

        s2a_early_total = sum(m.total_loss for m in s2a[:4]) / 4.0
        s2a_late_total = sum(m.total_loss for m in s2a[-4:]) / 4.0
        assert s2a_late_total < s2a_early_total - 0.8

        s2a_early_bce = sum(m.bce_loss for m in s2a[:4]) / 4.0
        s2a_late_bce = sum(m.bce_loss for m in s2a[-4:]) / 4.0
        assert s2a_late_bce < s2a_early_bce - 0.05

        s2a_early_mse = sum(m.mse_loss for m in s2a[:4]) / 4.0
        s2a_late_mse = sum(m.mse_loss for m in s2a[-4:]) / 4.0
        assert s2a_late_mse < s2a_early_mse

        # 3. Verify Stage 2B end-to-end release descent (L_AR + 0.03 * (L_ratio^0 + L_ratio^1)).
        s2b = result.stage_2b_history
        assert len(s2b) == 20
        assert all(m.phase is DistillationPhase.STAGE_2B_RELEASE for m in s2b)
        assert s2b[-1].bce_weight == 0.0
        assert s2b[-1].mse_weight == 0.0
        assert s2b[-1].ratio_alpha == pytest.approx(0.03)

        s2b_early_ar = sum(m.ar_loss for m in s2b[:4]) / 4.0
        s2b_late_ar = sum(m.ar_loss for m in s2b[-4:]) / 4.0
        assert s2b_late_ar < s2b_early_ar - 0.3

        # End-to-end Stage 2B final loss must equal L_AR + 0.03*(L_r0 + L_r1) and beat initial.
        final_step = s2b[-1]
        expected_final_total = final_step.ar_loss + 0.03 * (
            final_step.ratio_loss_0 + final_step.ratio_loss_1
        )
        assert final_step.total_loss == pytest.approx(expected_final_total, abs=1e-5)
        assert final_step.total_loss < s2a_early_total - 1.5

        # 4. Verify frozen NF4 backbone remained bit-for-bit identical while adapters updated.
        assert result.backbone_remains_frozen is True
        assert result.backbone_digest_before == result.backbone_digest_after
        assert (
            distiller.model.distill_in_adapter.up.weight.detach() - in_adapter_init
        ).abs().max().item() > 1e-3
        assert (
            distiller.model.distill_out_adapter.up.weight.detach() - out_adapter_init
        ).abs().max().item() > 1e-3
        assert (
            distiller.model.dc_0.router.w_q.weight.detach() - wq0_init
        ).abs().max().item() > 1e-3

        # 5. Verify exact <= 15.2 GiB Appendix F peak VRAM accounting & SHA-256 receipts.
        assert result.vram_budget.within_hard_ceiling is True
        assert result.vram_budget.total_gib <= DISTILL_16GB_HARD_CEILING_GIB
        assert 3.70 <= result.vram_budget.components_gib()["frozen_backbone_nf4_7b"] <= 3.90
        assert len(result.receipts) == 2
        assert all(verify_receipt(r) and r.passed for r in result.receipts)
        assert result.receipts[1].prev_receipt_sha256 == result.receipts[0].payload_sha256

        ledger = TelemetryLedger(ledger_path)
        chain_ok, chain_errors = ledger.verify_chain()
        assert chain_ok is True, f"Ledger chain verification failed: {chain_errors}"
    finally:
        _cleanup_path(ledger_path)


def test_exact_vram_budget_accounting_worker_8gb_and_distill_16gb() -> None:
    """Certify <=7.2 GiB (6.88 GiB) worker budget and <=15.2 GiB Appendix F distill budget."""
    # 1. Citizen Worker 8 GB GPU budget at L^0 = 8192, 7.2x H-Net compression.
    worker_budget = estimate_worker_vram_budget(
        seq_len=8192,
        batch_size=1,
        compression_ratio=7.2,
    )
    w_gib = worker_budget.components_gib()
    assert 3.65 <= w_gib["backbone_nf4_7b"] <= 3.85
    assert 0.50 <= w_gib["hnet_local_stages"] <= 0.65
    assert 0.40 <= w_gib["openlaya_and_qlora_cache"] <= 0.50
    assert 1.05 <= w_gib["mamba_states_and_kv_cache"] <= 1.25
    assert 0.90 <= w_gib["rpc_buffers_and_cuda_ctx"] <= 1.05
    assert 6.60 <= worker_budget.total_gib <= 7.05
    assert worker_budget.total_gib <= WORKER_KPI_CEILING_GIB
    assert worker_budget.within_kpi_ceiling is True
    assert worker_budget.within_hard_ceiling is True

    # Removing H-Net compression (ratio=1.0) at L^0=8192 blows past the 7.5 GiB worker cap!
    uncompressed_worker = estimate_worker_vram_budget(
        seq_len=8192,
        batch_size=1,
        compression_ratio=1.0,
    )
    assert uncompressed_worker.total_gib > WORKER_HARD_CEILING_GIB
    assert uncompressed_worker.within_hard_ceiling is False

    # 2. Single-GPU Appendix F 16 GB distillation budget at full spec (D0=1024, D1=1536, D2=3584).
    distill_budget = estimate_distill_vram_budget(
        seq_len=8192,
        batch_size=1,
        hnet_config=HNetConfig.full_spec(stage2_layers=0),
        gradient_checkpointing=True,
        optimizer_bytes_per_param=12,
        stage_2a_aux_enabled=True,
    )
    d_gib = distill_budget.components_gib()
    assert 3.70 <= d_gib["frozen_backbone_nf4_7b"] <= 3.90
    assert distill_budget.total_gib <= DISTILL_16GB_HARD_CEILING_GIB
    assert distill_budget.within_hard_ceiling is True
    assert distill_budget.safety_margin_gib > 0.8

    # 8-bit AdamW further reduces peak VRAM strictly below fp32 AdamW.
    distill_8bit = estimate_distill_vram_budget(
        seq_len=8192,
        batch_size=1,
        hnet_config=HNetConfig.full_spec(stage2_layers=0),
        gradient_checkpointing=True,
        optimizer_bytes_per_param=6,
    )
    assert distill_8bit.total_gib < distill_budget.total_gib
    assert distill_8bit.within_hard_ceiling is True

    # Disabling gradient checkpointing at L^0=8192 exceeds 15.2 GiB ceiling!
    uncheckpointed_distill = estimate_distill_vram_budget(
        seq_len=8192,
        batch_size=1,
        hnet_config=HNetConfig.full_spec(stage2_layers=0),
        gradient_checkpointing=False,
    )
    assert uncheckpointed_distill.total_gib > DISTILL_16GB_HARD_CEILING_GIB
    assert uncheckpointed_distill.within_hard_ceiling is False


def test_fail_closed_vram_enforcement_and_tamper_evident_sha256_receipts() -> None:
    """Hard fail-closed (>7.5 GiB worker, >15.2 GiB distill) & SHA-256 tamper detection."""
    rss_cur, rss_peak = read_process_rss_bytes()
    assert rss_cur > 0 and rss_peak >= rss_cur

    ledger_path = _make_offload_ledger_path("tamper_test")
    try:
        # 1. Passing checks just under both ceilings.
        r_worker_ok = enforce_vram_ceiling(
            int(7.49 * BYTES_PER_GIB),
            TelemetryProfile.WORKER_8GB,
            operation="worker_just_under_cap",
            ledger_path=ledger_path,
        )
        assert r_worker_ok.passed is True
        assert verify_receipt(r_worker_ok) is True
        assert r_worker_ok.prev_receipt_sha256 is None

        r_distill_ok = enforce_vram_ceiling(
            int(15.19 * BYTES_PER_GIB),
            TelemetryProfile.DISTILL_16GB,
            operation="distill_just_under_cap",
            ledger_path=ledger_path,
        )
        assert r_distill_ok.passed is True
        assert verify_receipt(r_distill_ok) is True
        assert r_distill_ok.prev_receipt_sha256 == r_worker_ok.payload_sha256

        # 2. Hard fail-closed breach > 7.5 GiB (worker).
        with pytest.raises(VramCeilingExceededError) as worker_exc:
            enforce_vram_ceiling(
                int(7.51 * BYTES_PER_GIB),
                TelemetryProfile.WORKER_8GB,
                operation="worker_oom_breach",
                ledger_path=ledger_path,
            )
        assert worker_exc.value.profile is TelemetryProfile.WORKER_8GB
        assert worker_exc.value.receipt is not None
        assert worker_exc.value.receipt.passed is False
        assert verify_receipt(worker_exc.value.receipt) is True

        # 3. Hard fail-closed breach > 15.2 GiB (16 GB distillation).
        profiler = VramTelemetryProfiler(
            TelemetryProfile.DISTILL_16GB,
            ledger_path=ledger_path,
            enforce=True,
        )
        with (
            pytest.raises(VramCeilingExceededError) as distill_exc,
            profiler.track(
                "distill_oom_breach",
                simulated_allocated_bytes=int(15.25 * BYTES_PER_GIB),
            ),
        ):
            _ = torch.zeros(16)
        assert distill_exc.value.profile is TelemetryProfile.DISTILL_16GB
        assert distill_exc.value.receipt is not None
        assert distill_exc.value.receipt.passed is False
        assert verify_receipt(distill_exc.value.receipt) is True

        # 4. Full 4-entry ledger verifies cleanly before tampering.
        ledger = TelemetryLedger(ledger_path)
        ok, errs = ledger.verify_chain()
        assert ok is True, f"Expected intact chain, got errors: {errs}"
        receipts = ledger.read_all()
        assert len(receipts) == 4

        # 5. Any field mutation invalidates verify_receipt immediately.
        for field_name, mutated_value in (
            ("effective_peak_vram_gib", 1.0),
            ("effective_peak_vram_bytes", 1024),
            ("passed", False),
            ("operation", "forged_op"),
            ("metadata", {"injected": True}),
            ("payload_sha256", "0" * 64),
        ):
            tampered = r_worker_ok.to_dict()
            tampered[field_name] = mutated_value
            assert verify_receipt(tampered) is False, f"Failed to detect tamper on {field_name}"

        # Refuses to append tampered receipt to ledger.
        forged_dict = r_worker_ok.to_dict()
        forged_dict["operation"] = "tampered"
        forged_receipt = r_worker_ok.from_dict(forged_dict)
        with pytest.raises(ReceiptVerificationError):
            ledger.append(forged_receipt)

        # 6. Re-signing entry #1 in-place breaks hash chain link at entry #2!
        lines = [ln for ln in ledger_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        entry0 = json.loads(lines[0])
        entry0["operation"] = "silently_rewritten_entry0"
        unsigned0 = {k: v for k, v in entry0.items() if k != "payload_sha256"}
        entry0["payload_sha256"] = compute_payload_sha256(unsigned0)
        assert verify_receipt(entry0) is True  # Individually re-signed...
        lines[0] = json.dumps(entry0, sort_keys=True, separators=(",", ":"))
        ledger_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        ok_after, errs_after = ledger.verify_chain()
        assert ok_after is False
        assert any("chain break" in err for err in errs_after)
    finally:
        _cleanup_path(ledger_path)


def test_telemetry_cli_module_and_fail_closed_exit_codes() -> None:
    """Exercise ``python -m hlaya_moe.telemetry`` CLI end-to-end (pass, fail-closed, tamper)."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(PYTHON_SRC)
    ledger_path = _make_offload_ledger_path("cli_telemetry")

    try:
        # 1. Passing 16 GB distill audit CLI call.
        res_distill = subprocess.run(
            [
                sys.executable,
                "-m",
                "hlaya_moe.telemetry",
                "--profile",
                "distill_16gb",
                "--seq-len",
                "8192",
                "--batch-size",
                "1",
                "--ledger",
                str(ledger_path),
                "--json",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_distill.returncode == 0, res_distill.stderr
        d_payload = json.loads(res_distill.stdout)
        assert d_payload["passed"] is True
        assert d_payload["effective_peak_vram_gib"] <= DISTILL_16GB_HARD_CEILING_GIB
        assert d_payload["rss_peak_bytes"] > 0
        assert verify_receipt(d_payload) is True

        # 2. Passing 8 GB worker audit CLI call.
        res_worker = subprocess.run(
            [
                sys.executable,
                "-m",
                "hlaya_moe.telemetry",
                "--profile",
                "worker_8gb",
                "--seq-len",
                "8192",
                "--batch-size",
                "1",
                "--ledger",
                str(ledger_path),
                "--json",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_worker.returncode == 0, res_worker.stderr
        w_payload = json.loads(res_worker.stdout)
        assert w_payload["passed"] is True
        assert w_payload["effective_peak_vram_gib"] <= WORKER_KPI_CEILING_GIB
        assert verify_receipt(w_payload) is True

        # 3. Verify ledger CLI exits 0 on intact 2-entry hash chain.
        res_verify = subprocess.run(
            [
                sys.executable,
                "-m",
                "hlaya_moe.telemetry",
                "--verify-ledger",
                str(ledger_path),
                "--json",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_verify.returncode == 0, res_verify.stdout
        v_payload = json.loads(res_verify.stdout)
        assert v_payload["verified"] is True
        assert v_payload["receipt_count"] == 2

        # 4. Fail-closed CLI exit code 2 when exceeding 7.5 GiB worker ceiling.
        res_worker_fail = subprocess.run(
            [
                sys.executable,
                "-m",
                "hlaya_moe.telemetry",
                "--profile",
                "worker_8gb",
                "--simulated-allocated-gib",
                "7.6",
                "--json",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_worker_fail.returncode == 2
        wf_payload = json.loads(res_worker_fail.stderr)
        assert wf_payload["passed"] is False
        assert "FAIL-CLOSED" in wf_payload["error"]

        # 5. Fail-closed CLI exit code 2 when exceeding 15.2 GiB distill ceiling.
        res_distill_fail = subprocess.run(
            [
                sys.executable,
                "-m",
                "hlaya_moe.telemetry",
                "--profile",
                "distill_16gb",
                "--no-grad-checkpointing",
                "--seq-len",
                "8192",
                "--batch-size",
                "1",
                "--json",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_distill_fail.returncode == 2
        df_payload = json.loads(res_distill_fail.stderr)
        assert df_payload["passed"] is False
        assert df_payload["effective_peak_vram_gib"] > DISTILL_16GB_HARD_CEILING_GIB

        # 6. Tamper ledger on disk and assert --verify-ledger fails closed (exit 2).
        corrupted = ledger_path.read_text(encoding="utf-8").replace(
            "cli_vram_audit",
            "forged_audit",
            1,
        )
        ledger_path.write_text(corrupted, encoding="utf-8")
        res_tamper = subprocess.run(
            [
                sys.executable,
                "-m",
                "hlaya_moe.telemetry",
                "--verify-ledger",
                str(ledger_path),
                "--json",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_tamper.returncode == 2
        t_payload = json.loads(res_tamper.stdout)
        assert t_payload["verified"] is False
    finally:
        _cleanup_path(ledger_path)
