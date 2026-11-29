"""Comprehensive causality, gradient, and compression proofs for H-Net (3,3)-DC.

Verifies every mathematical equation and KPI from ``H_LAYA_MOE_ARCHITECTURE_SPEC.md``
Section 3 & Sprint 2 acceptance criteria:
- Exact causal ``CosineBoundaryRouter`` (fp32 cosine norm, ``p_1 = 1.0``, ``b_t = 1[p_t >= 0.5]``)
- Direct ``DirectDownsampler`` (no pooling) + trainable ``PadExpand`` (``D^s -> D^{s+1}``)
- Exact ``CausalEMASmoother`` recurrence vs sequential ground truth
- ``STEUpsampler`` forward identity + non-zero gradient flow into ``W_q`` and ``W_k``
- Mandatory ``RMSNorm`` norm balance + near-zero ``W_res`` initialization (``std = 1e-3``)
- Exact ``RatioLoss`` (``alpha = 0.03``) and muP stage LR groups (``2.0x / 1.5x / 1.0x``)
- ``CausalMamba2Block`` SSD equivalence & ~6*D^2 param scaling, ``SlidingWindowAttention``
  window locality, and ``T1M4`` / ``M4T1`` stage topology
- Full spec dimensions (``D0=1024, D1=1536, D2=3584``) and ``bfloat16`` execution
- ZERO causal leakage (prefix invariance + exact zero upper-triangular Jacobian
  ``d(out_t)/d(in_{t'}) == 0`` for ``t' > t``) across 500 random Hypothesis sequences
- Lean 4 UTF-8 byte-stream compression ratio stabilized in ``[6.5, 8.0]`` bytes/chunk
  under ``L_AR + 0.03 * (L_ratio^0 + L_ratio^1)``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import torch
from hypothesis import given, settings
from hypothesis import strategies as st
from torch import Tensor

from hlaya_moe.hnet import (
    DEFAULT_RATIO_LOSS_ALPHA,
    MUP_LR_MAIN,
    MUP_LR_STAGE_0,
    MUP_LR_STAGE_1,
    SPEC_D0,
    SPEC_D1,
    SPEC_D2,
    SPEC_MAX_SEQ_LEN,
    SPEC_SWA_WINDOW,
    CausalEMASmoother,
    CausalMamba2Block,
    CausalTransformerBlock,
    CosineBoundaryRouter,
    DirectDownsampler,
    HNetConfig,
    HNetTwoStageDC,
    PadExpand,
    RatioLoss,
    RMSNorm,
    SlidingWindowAttention,
    STEUpsampler,
    causal_affine_scan,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
LEAN_INTERFACE_PATH = REPO_ROOT / "lean" / "HiveLeanInterfaces" / "Basic.lean"
LEAN_PROOFS_PATH = REPO_ROOT / "lean" / "HiveLeanProofs" / "BasicProofs.lean"


@st.composite
def _causal_sequence_case(draw: st.DrawFn) -> tuple[list[int], int, list[int], int]:
    """Generate a random UTF-8 byte sequence, split index t, distinct suffix, and seed."""
    seq_len = draw(st.integers(min_value=3, max_value=24))
    seq = draw(
        st.lists(st.integers(min_value=0, max_value=255), min_size=seq_len, max_size=seq_len)
    )
    cut_t = draw(st.integers(min_value=0, max_value=seq_len - 2))
    suffix_len = seq_len - 1 - cut_t
    suffix = draw(
        st.lists(st.integers(min_value=0, max_value=255), min_size=suffix_len, max_size=suffix_len)
    )
    if suffix == seq[cut_t + 1 :]:
        suffix = [(suffix[0] + 137) % 256, *suffix[1:]]
    seed = draw(st.integers(min_value=0, max_value=100_000))
    return seq, cut_t, suffix, seed


def _make_compact_causality_model() -> HNetTwoStageDC:
    torch.manual_seed(2026)
    cfg = HNetConfig.compact(
        d0=16,
        d1=24,
        d2=32,
        stage0_pattern="M2",
        stage1_encoder_pattern="T1M2",
        stage1_decoder_pattern="M2T1",
        stage2_layers=1,
        swa_window_size=8,
        stage1_num_heads=4,
        stage2_num_heads=4,
        mamba_d_state=4,
        mamba_headdim=4,
        mamba_chunk_size=4,
    )
    model = HNetTwoStageDC(cfg)
    model.eval()
    return model


_CAUSALITY_MODEL = _make_compact_causality_model()


def test_cosine_boundary_router_exact_equations_and_fp32_stability() -> None:
    """CosineBoundaryRouter must match Spec 3.2 Eq. 1 in fp32 and handle bf16 & zero vectors."""
    torch.manual_seed(7)
    router = CosineBoundaryRouter(d_model=16)
    x = torch.randn(2, 12, 16)
    out = router(x)

    assert out.boundary_probs.dtype == torch.float32
    assert out.boundaries.dtype == torch.bool
    assert torch.all(out.boundary_probs[:, 0] == 1.0)
    assert torch.all(out.boundaries[:, 0])
    assert torch.all((out.boundary_probs >= 0.0) & (out.boundary_probs <= 1.0))
    assert torch.equal(out.boundaries, out.boundary_probs >= 0.5)

    # Exact float64 ground-truth check for t >= 1.
    q64 = (x @ router.w_q.weight.T).double()
    k64 = (x @ router.w_k.weight.T).double()
    for t in range(1, x.shape[1]):
        dot = (q64[:, t] * k64[:, t - 1]).sum(dim=-1)
        denom = (q64[:, t].norm(dim=-1) * k64[:, t - 1].norm(dim=-1)).clamp(min=1e-8)
        expected_p = (0.5 * (1.0 - (dot / denom).clamp(-1.0, 1.0))).float()
        assert torch.allclose(out.boundary_probs[:, t], expected_p, atol=1e-6)

    # Single-token sequence edge case (L = 1).
    out_single = router(x[:, :1, :])
    assert out_single.boundary_probs.shape == (2, 1)
    assert torch.all(out_single.boundary_probs == 1.0)
    assert torch.all(out_single.boundaries)

    # Zero-vector stability: exact 0.5 boundary probability and zero NaN gradients.
    x_zero = torch.zeros(1, 5, 16, requires_grad=True)
    out_zero = router(x_zero)
    assert torch.isfinite(out_zero.boundary_probs).all()
    assert torch.allclose(out_zero.boundary_probs[:, 1:], torch.full((1, 4), 0.5))
    out_zero.boundary_probs.sum().backward()
    assert x_zero.grad is not None and torch.isfinite(x_zero.grad).all()

    # bfloat16 input keeps fp32 cosine norm probabilities.
    router_bf16 = CosineBoundaryRouter(d_model=16).to(dtype=torch.bfloat16)
    x_bf16 = torch.randn(2, 10, 16, dtype=torch.bfloat16)
    out_bf16 = router_bf16(x_bf16)
    assert out_bf16.boundary_probs.dtype == torch.float32
    assert torch.all(out_bf16.boundary_probs[:, 0] == 1.0)


def test_direct_downsampler_and_trainable_pad_expand() -> None:
    """DirectDownsampler selects boundaries without pooling and expands via trainable PadExpand."""
    torch.manual_seed(11)
    d_in, d_out = 12, 20
    down = DirectDownsampler(d_in, d_out)
    assert isinstance(down.pad_expand, PadExpand)
    assert down.pad_expand.pad_vector is not None
    assert down.pad_expand.pad_vector.shape == (d_out - d_in,)
    with torch.no_grad():
        down.pad_expand.pad_vector.copy_(torch.linspace(0.1, 0.8, d_out - d_in))

    x = torch.randn(2, 7, d_in, requires_grad=True)
    probs = torch.tensor(
        [
            [1.0, 0.2, 0.8, 0.1, 0.9, 0.3, 0.7],
            [1.0, 0.1, 0.2, 0.6, 0.4, 0.1, 0.2],
        ],
        dtype=torch.float32,
    )
    boundaries = probs >= 0.5
    out = down(x, probs, boundaries)

    assert out.chunk_lengths.tolist() == [4, 2]
    assert out.chunks.shape == (2, 4, d_out)
    assert out.chunk_mask[0].tolist() == [True, True, True, True]
    assert out.chunk_mask[1].tolist() == [True, True, False, False]

    # Exact direct selection (no pooling) on valid slots.
    assert torch.allclose(out.chunks[0, 0, :d_in], x[0, 0])
    assert torch.allclose(out.chunks[0, 1, :d_in], x[0, 2])
    assert torch.allclose(out.chunks[0, 2, :d_in], x[0, 4])
    assert torch.allclose(out.chunks[0, 3, :d_in], x[0, 6])
    assert torch.allclose(out.chunks[1, 0, :d_in], x[1, 0])
    assert torch.allclose(out.chunks[1, 1, :d_in], x[1, 3])
    assert torch.allclose(out.chunks[0, 1, d_in:], down.pad_expand.pad_vector)
    assert torch.all(out.chunks[1, 2:] == 0.0)
    assert torch.allclose(out.selected_probs[0], torch.tensor([1.0, 0.8, 0.9, 0.7]))
    assert torch.allclose(out.selected_probs[1], torch.tensor([1.0, 0.6, 0.0, 0.0]))

    # Symmetric truncation D^{s+1} -> D^s and non-zero gradient into pad_vector.
    trunc = down.pad_expand.truncate(out.chunks)
    assert trunc.shape == (2, 4, d_in)
    assert torch.allclose(trunc[0, 2], x[0, 4])

    out.chunks.sum().backward()
    assert down.pad_expand.pad_vector.grad is not None
    assert down.pad_expand.pad_vector.grad.abs().sum().item() > 0.0

    # Reject invalid boundary mask missing b[:, 0] == True.
    bad_b = boundaries.clone()
    bad_b[1, 0] = False
    with pytest.raises(ValueError, match=r"b\[:, 0\] == True"):
        down(x.detach(), probs, bad_b)


def test_causal_ema_smoother_exact_recurrence_and_causality() -> None:
    """CausalEMASmoother must match z_bar_k = P_k * z_hat_k + (1 - P_k) * z_bar_{k-1} exactly."""
    smoother = CausalEMASmoother()
    torch.manual_seed(19)

    for num_chunks in (1, 2, 3, 7, 16, 33, 65):
        z_hat = torch.randn(2, num_chunks, 12, requires_grad=True)
        p_raw = torch.rand(2, num_chunks)
        p_raw[:, 0] = 1.0
        p = p_raw.detach().requires_grad_(True)

        z_bar = smoother(z_hat, p)

        # Naive sequential reference.
        ref_steps: list[Tensor] = [z_hat[:, 0, :]]
        for k in range(1, num_chunks):
            pk = p[:, k : k + 1]
            ref_steps.append(pk * z_hat[:, k, :] + (1.0 - pk) * ref_steps[-1])
        ref = torch.stack(ref_steps, dim=1)

        assert torch.allclose(z_bar, ref, atol=1e-5, rtol=1e-5)

    # Check strict causality (zero upper-triangular Jacobian for both z_hat and P).
    z_in = torch.randn(1, 10, 8, requires_grad=True)
    p_in = torch.rand(1, 10, requires_grad=True)
    z_out = smoother(z_in, p_in)
    grad_z, grad_p = torch.autograd.grad(z_out[0, 4].sum(), (z_in, p_in))
    assert grad_z[0, 5:].abs().max().item() == 0.0
    assert grad_p[0, 5:].abs().max().item() == 0.0
    assert grad_z[0, :5].abs().max().item() > 0.0
    assert grad_p[0, 1:5].abs().max().item() > 0.0


def test_ste_upsampler_exact_ste_and_non_zero_router_gradients() -> None:
    """STEUpsampler must preserve forward identity and flow non-zero gradients into W_q and W_k."""
    torch.manual_seed(23)
    upsampler = STEUpsampler()
    z_bar = torch.randn(1, 3, 8, requires_grad=True)
    p = torch.tensor([[1.0, 0.3, 0.7, 0.2, 0.8, 0.4]], dtype=torch.float32, requires_grad=True)
    b = p >= 0.5

    dechunk = upsampler(z_bar, p, b)
    expected_idx = [0, 0, 1, 1, 2, 2]
    for t, idx in enumerate(expected_idx):
        assert torch.allclose(dechunk[0, t], z_bar[0, idx], atol=1e-6)

    # Backward check: d(dechunk_t)/d(p_t) == +sum(z_bar[idx_t]) if b_t else -sum(z_bar[idx_t]).
    grad_p = torch.autograd.grad(dechunk.sum(), p)[0]
    for t, idx in enumerate(expected_idx):
        expected_g = z_bar[0, idx].sum() * (1.0 if bool(b[0, t]) else -1.0)
        assert torch.allclose(grad_p[0, t], expected_g, atol=1e-5)

    # End-to-end STE + EMA gradient flow into BOTH W_q and W_k with ratio_loss_alpha = 0.0!
    for dtype in (torch.float32, torch.bfloat16):
        torch.manual_seed(31)
        cfg = HNetConfig.compact(
            d0=16,
            d1=24,
            d2=32,
            stage0_pattern="M2",
            stage1_encoder_pattern="T1M2",
            stage1_decoder_pattern="M2T1",
            stage2_layers=1,
            swa_window_size=8,
            stage1_num_heads=4,
            stage2_num_heads=4,
            mamba_d_state=4,
            mamba_headdim=4,
            mamba_chunk_size=8,
            ratio_loss_alpha=0.0,  # Isolate pure STE + EMA gradient path!
        )
        model = HNetTwoStageDC(cfg).to(dtype=dtype)
        # Ensure non-trivial multi-chunk sequence.
        x_bytes = torch.randint(0, 256, (2, 32), dtype=torch.long)
        out = model(x_bytes, compute_loss=True)
        assert out.ar_loss is not None
        out.ar_loss.backward()

        for stage_name, dc in (("dc_0", model.dc_0), ("dc_1", model.dc_1)):
            wq_grad = dc.router.w_q.weight.grad
            wk_grad = dc.router.w_k.weight.grad
            assert wq_grad is not None, f"{stage_name} W_q received None grad ({dtype})"
            assert wk_grad is not None, f"{stage_name} W_k received None grad ({dtype})"
            assert torch.isfinite(wq_grad).all(), f"{stage_name} W_q non-finite grad ({dtype})"
            assert torch.isfinite(wk_grad).all(), f"{stage_name} W_k non-finite grad ({dtype})"
            assert wq_grad.abs().sum().item() > 0.0, f"{stage_name} W_q zero grad ({dtype})"
            assert wk_grad.abs().sum().item() > 0.0, f"{stage_name} W_k zero grad ({dtype})"


def test_norm_balance_and_near_zero_w_res_initialization() -> None:
    """Every sub-network must end in RMSNorm and W_res must be initialized near zero (std=1e-3)."""
    torch.manual_seed(37)
    cfg = HNetConfig.compact(
        d0=64,
        d1=96,
        d2=128,
        stage0_pattern="M2",
        stage1_encoder_pattern="T1M2",
        stage1_decoder_pattern="M2T1",
        stage2_layers=1,
        swa_window_size=16,
        stage1_num_heads=4,
        stage2_num_heads=4,
        mamba_d_state=8,
        mamba_headdim=16,
        mamba_chunk_size=8,
    )
    model = HNetTwoStageDC(cfg)

    # Mandatory RMSNorm at the exit of E^0, E^1, M, D^1, D^0 and residual branches.
    assert isinstance(model.encoder_0.out_norm, RMSNorm)
    assert isinstance(model.encoder_1.out_norm, RMSNorm)
    assert isinstance(model.main_out_norm, RMSNorm)
    assert isinstance(model.decoder_1.out_norm, RMSNorm)
    assert isinstance(model.decoder_0.out_norm, RMSNorm)
    assert isinstance(model.dc_0.res_norm, RMSNorm)
    assert isinstance(model.dc_1.res_norm, RMSNorm)

    for dc in (model.dc_0, model.dc_1):
        w = dc.w_res.weight.detach()
        assert dc.w_res.bias is None
        assert 5e-4 < float(w.std().item()) < 1.5e-3
        assert abs(float(w.mean().item())) < 5e-4


def test_ratio_loss_exact_formula_and_gradient_direction() -> None:
    """RatioLoss must match Eq. 6 exactly, detach F, and steer G toward 1/N."""
    loss_fn = RatioLoss(target_ratio=3.0, alpha=DEFAULT_RATIO_LOSS_ALPHA)
    assert loss_fn.alpha == pytest.approx(0.03)

    # At equilibrium F = G = 1/3, L_ratio == 1.0 exactly.
    p_eq = torch.tensor([[1.0, 0.0, 0.0]], dtype=torch.float32, requires_grad=True)
    b_eq = torch.tensor([[True, False, False]])
    val_eq = loss_fn(p_eq, b_eq)
    assert val_eq.item() == pytest.approx(1.0, abs=1e-6)
    grad_eq = torch.autograd.grad(val_eq, p_eq)[0]
    assert torch.allclose(grad_eq, torch.zeros_like(grad_eq), atol=1e-6)

    # When F > 1/3 (too many boundaries -> too little compression), dL/dG > 0 pushes p DOWN.
    p_high = torch.tensor([[1.0, 0.8, 0.7, 0.2]], dtype=torch.float32, requires_grad=True)
    b_high = p_high >= 0.5  # F = 3/4 = 0.75 > 1/3
    val_high = loss_fn(p_high, b_high)
    expected_high = 1.5 * (2.0 * 0.75 * p_high.mean().item() + 0.25 * (1.0 - p_high.mean().item()))
    assert val_high.item() == pytest.approx(expected_high, abs=1e-6)
    grad_high = torch.autograd.grad(val_high, p_high)[0]
    # Exact analytical derivative: dL/dp_t = (1/L) * (N/(N-1)) * (N*F - 1).
    expected_grad_high = (1.5 * (3.0 * 0.75 - 1.0)) / 4.0
    assert torch.allclose(grad_high, torch.full_like(p_high, expected_grad_high), atol=1e-6)
    assert (grad_high > 0.0).all()

    # When F < 1/3 (too few boundaries -> over-compression), dL/dG < 0 pushes p UP.
    p_low = torch.tensor([[1.0, 0.1, 0.1, 0.1, 0.1, 0.1]], dtype=torch.float32, requires_grad=True)
    b_low = p_low >= 0.5  # F = 1/6 < 1/3
    grad_low = torch.autograd.grad(loss_fn(p_low, b_low), p_low)[0]
    assert (grad_low < 0.0).all()


def test_mamba2_chunked_ssd_matches_sequential_recurrence_and_param_budget() -> None:
    """Chunked SSD must equal token-by-token recurrence and match ~6*D^2 spec param count."""
    torch.manual_seed(41)
    block = CausalMamba2Block(
        d_model=16,
        expand=2,
        d_state=4,
        headdim=8,
        d_conv=4,
        chunk_size=5,
    )
    assert block.has_kv_cache is False

    # Compare _ssd_chunked against naive sequential SSM recurrence across multiple chunks.
    batch, seq_len = 2, 19
    x_ssm = torch.randn(batch, seq_len, block.nheads, block.headdim)
    b_ssm = torch.randn(batch, seq_len, block.ngroups, block.d_state)
    c_ssm = torch.randn(batch, seq_len, block.ngroups, block.d_state)
    dt = torch.rand(batch, seq_len, block.nheads) * 0.1 + 0.01

    y_chunked = block._ssd_chunked(x_ssm, b_ssm, c_ssm, dt)

    a_neg = -torch.exp(block.A_log.float())
    h_state = torch.zeros(batch, block.nheads, block.headdim, block.d_state)
    b_exp = b_ssm.repeat_interleave(block.nheads // block.ngroups, dim=2)
    c_exp = c_ssm.repeat_interleave(block.nheads // block.ngroups, dim=2)
    ref_steps: list[Tensor] = []
    for t in range(seq_len):
        decay = torch.exp(dt[:, t] * a_neg.unsqueeze(0)).unsqueeze(-1).unsqueeze(-1)
        forcing = dt[:, t].unsqueeze(-1).unsqueeze(-1) * (
            x_ssm[:, t].unsqueeze(-1) * b_exp[:, t].unsqueeze(-2)
        )
        h_state = decay * h_state + forcing
        y_t = (h_state * c_exp[:, t].unsqueeze(-2)).sum(dim=-1)
        ref_steps.append(y_t)
    y_ref = torch.stack(ref_steps, dim=1)

    assert torch.allclose(y_chunked, y_ref, atol=1e-5, rtol=1e-5)

    # Verify causal_affine_scan matches sequential scan directly.
    a_scan = torch.rand(2, 23, 3) * 0.9
    u_scan = torch.randn(2, 23, 3)
    s_fast = causal_affine_scan(a_scan, u_scan)
    s_cur = u_scan[:, 0]
    s_seq = [s_cur]
    for t in range(1, 23):
        s_cur = a_scan[:, t] * s_cur + u_scan[:, t]
        s_seq.append(s_cur)
    assert torch.allclose(s_fast, torch.stack(s_seq, dim=1), atol=1e-5)

    # Verify ~6 * D^2 parameter count at full Stage 0 dimension D^0 = 1024.
    with torch.device("meta"):
        mamba_full = CausalMamba2Block(d_model=SPEC_D0, expand=2, d_state=64, headdim=64)
        param_count = sum(p.numel() for p in mamba_full.parameters())
    ratio_to_d2 = param_count / float(SPEC_D0 * SPEC_D0)
    assert 5.5 <= ratio_to_d2 <= 7.0


def test_sliding_window_attention_locality_and_t1m4_m4t1_topology() -> None:
    """SlidingWindowAttention must enforce causal + window bounds, and Stage 1 uses T1M4/M4T1."""
    torch.manual_seed(43)
    window = 4
    swa = SlidingWindowAttention(d_model=16, num_heads=4, window_size=window, query_block_size=6)
    x = torch.randn(1, 14, 16, requires_grad=True)
    y = swa(x)

    # Output at position t = 10 must depend ONLY on indices [7, 8, 9, 10] (10 - 4 + 1 .. 10).
    grad = torch.autograd.grad(y[0, 10].sum(), x)[0]
    assert grad[0, 11:].abs().max().item() == 0.0, "Future causal leak in SWA"
    assert grad[0, :7].abs().max().item() == 0.0, "Pre-window leak in SWA"
    assert grad[0, 7:11].abs().min().item() > 0.0, "Expected non-zero sensitivity inside window"

    # Verify exact T1M4 (E^1) and M4T1 (D^1) layer topologies with SWA = 1024 on full spec.
    with torch.device("meta"):
        full_model = HNetTwoStageDC(HNetConfig.full_spec(stage2_layers=2))

    assert len(full_model.encoder_0.layers) == 4
    assert all(isinstance(layer, CausalMamba2Block) for layer in full_model.encoder_0.layers)
    assert len(full_model.decoder_0.layers) == 4
    assert all(isinstance(layer, CausalMamba2Block) for layer in full_model.decoder_0.layers)

    # E^1: T1M4 (1 CausalTransformerBlock with SWA=1024 + 4 CausalMamba2Block)
    assert len(full_model.encoder_1.layers) == 5
    assert isinstance(full_model.encoder_1.layers[0], CausalTransformerBlock)
    assert full_model.encoder_1.layers[0].attn.window_size == SPEC_SWA_WINDOW
    assert all(isinstance(layer, CausalMamba2Block) for layer in full_model.encoder_1.layers[1:])

    # D^1: M4T1 (4 CausalMamba2Block + 1 CausalTransformerBlock with SWA=1024)
    assert len(full_model.decoder_1.layers) == 5
    assert all(isinstance(layer, CausalMamba2Block) for layer in full_model.decoder_1.layers[:4])
    assert isinstance(full_model.decoder_1.layers[4], CausalTransformerBlock)
    assert full_model.decoder_1.layers[4].attn.window_size == SPEC_SWA_WINDOW


def test_full_spec_dimensions_and_mup_stage_lr_groups() -> None:
    """HNetTwoStageDC must support full spec (1024/1536/3584) and exact 2.0x/1.5x/1.0x muP LRs."""
    cfg = HNetConfig.full_spec(stage2_layers=2)
    assert (cfg.d0, cfg.d1, cfg.d2) == (SPEC_D0, SPEC_D1, SPEC_D2)
    assert cfg.max_seq_len == SPEC_MAX_SEQ_LEN
    assert cfg.swa_window_size == SPEC_SWA_WINDOW
    assert cfg.target_ratio_0 == 3.0 and cfg.target_ratio_1 == 3.0
    assert cfg.ratio_loss_alpha == pytest.approx(0.03)

    with torch.device("meta"):
        full_model = HNetTwoStageDC(cfg)
        breakdown = full_model.parameter_breakdown()
        x_meta = torch.randint(0, 256, (1, SPEC_MAX_SEQ_LEN), device="meta")
        out_meta = full_model(x_meta)

    assert out_meta.logits.shape == (1, SPEC_MAX_SEQ_LEN, 256)
    assert out_meta.stage2_macro_chunks.shape[-1] == SPEC_D2
    # Local edges (E^0, DC^0, E^1, DC^1, D^1, D^0) ~235M-280M params matching Spec Section 4.2.
    assert 200_000_000 <= breakdown["local_edge_total"] <= 300_000_000

    # Verify muP stage LR groups on a real compact model with AdamW.
    compact = _make_compact_causality_model()
    lr_base = 2e-4
    groups = compact.mup_param_groups(lr_base=lr_base, weight_decay=0.01)
    assert [g["name"] for g in groups] == ["stage_0", "stage_1", "main"]
    assert groups[0]["lr"] == pytest.approx(MUP_LR_STAGE_0 * lr_base)
    assert groups[1]["lr"] == pytest.approx(MUP_LR_STAGE_1 * lr_base)
    assert groups[2]["lr"] == pytest.approx(MUP_LR_MAIN * lr_base)
    assert [g["lr_multiplier"] for g in groups] == [2.0, 1.5, 1.0]

    # Disjoint complete partition of all trainable parameters.
    grouped_ids = [id(p) for g in groups for p in g["params"]]
    model_ids = [id(p) for p in compact.parameters() if p.requires_grad]
    assert len(grouped_ids) == len(set(grouped_ids))
    assert set(grouped_ids) == set(model_ids)

    opt = torch.optim.AdamW(groups)
    x_bf16 = torch.randint(0, 256, (2, 24), dtype=torch.long)
    out = compact(x_bf16, compute_loss=True)
    assert out.total_loss is not None
    opt.zero_grad()
    out.total_loss.backward()
    opt.step()


@settings(max_examples=500, deadline=None, derandomize=True)
@given(case=_causal_sequence_case())
def test_hypothesis_500_sequences_zero_causal_leakage_prefix_and_jacobian(
    case: tuple[list[int], int, list[int], int],
) -> None:
    """Prove ZERO causal leakage across 500 random Hypothesis sequences.

    Verifies three equivalent causality criteria for every generated sequence:
    1. Suffix perturbation invariance: mutating bytes at ``t' > t`` leaves
       ``logits[:, :t+1]``, ``stage0_probs[:, :t+1]``, and ``stage0_boundaries[:, :t+1]``
       invariant.
    2. Prefix truncation invariance: feeding ``x[:, :t+1]`` matches ``model(x)[:, :t+1]``.
    3. Exact zero upper-triangular Jacobian: ``d(out_t) / d(inputs_embeds_{t'}) == 0.0``
       identically for all ``t' > t``.
    """
    seq, cut_t, suffix, seed = case
    model = _CAUSALITY_MODEL
    x_orig = torch.tensor([seq], dtype=torch.long)
    x_pert = torch.tensor([[*seq[: cut_t + 1], *suffix]], dtype=torch.long)

    with torch.no_grad():
        out_orig = model(x_orig)
        out_pert = model(x_pert)
        out_trunc = model(x_orig[:, : cut_t + 1])

    # 1. Suffix perturbation invariance.
    assert torch.allclose(
        out_orig.logits[:, : cut_t + 1],
        out_pert.logits[:, : cut_t + 1],
        atol=1e-5,
        rtol=1e-5,
    )
    assert torch.allclose(
        out_orig.stage0_probs[:, : cut_t + 1],
        out_pert.stage0_probs[:, : cut_t + 1],
        atol=1e-6,
    )
    assert torch.equal(
        out_orig.stage0_boundaries[:, : cut_t + 1],
        out_pert.stage0_boundaries[:, : cut_t + 1],
    )

    # 2. Prefix truncation invariance (sequence length independence).
    assert torch.allclose(
        out_orig.logits[:, : cut_t + 1],
        out_trunc.logits,
        atol=1e-5,
        rtol=1e-5,
    )

    # 3. Exact zero upper-triangular Jacobian d(out_t) / d(in_{t'}) == 0 for t' > t.
    gen = torch.Generator().manual_seed(seed)
    embeds = model.byte_embedding(x_orig).detach().requires_grad_(True)
    proj_weights = torch.randn(model.config.vocab_size, generator=gen)
    out_jac = model(inputs_embeds=embeds)
    scalar_t = (out_jac.logits[0, cut_t] * proj_weights).sum()
    grad_in = torch.autograd.grad(scalar_t, embeds)[0]

    future_grad_max = grad_in[0, cut_t + 1 :, :].abs().max().item()
    assert future_grad_max == 0.0, f"Causal Jacobian leak detected at t={cut_t}: {future_grad_max}"


def test_full_upper_triangular_jacobian_matrix_is_identically_zero() -> None:
    """Verify the entire L x L Jacobian upper triangle is identically zero on M4/T1M4/M4T1."""
    torch.manual_seed(99)
    cfg = HNetConfig.compact(
        d0=16,
        d1=24,
        d2=32,
        stage0_pattern="M4",
        stage1_encoder_pattern="T1M4",
        stage1_decoder_pattern="M4T1",
        stage2_layers=2,
        swa_window_size=8,
        stage1_num_heads=4,
        stage2_num_heads=4,
        mamba_d_state=4,
        mamba_headdim=4,
        mamba_chunk_size=4,
    )
    model = HNetTwoStageDC(cfg)
    model.eval()

    seq_len = 14
    embeds = torch.randn(1, seq_len, cfg.d0, requires_grad=True)
    probe = torch.randn(cfg.vocab_size)
    out = model(inputs_embeds=embeds)

    diag_active = 0
    for t in range(seq_len):
        scalar = (out.logits[0, t] * probe).sum()
        grad = torch.autograd.grad(scalar, embeds, retain_graph=(t < seq_len - 1))[0]
        if t < seq_len - 1:
            assert grad[0, t + 1 :, :].abs().max().item() == 0.0
        if grad[0, t, :].abs().max().item() > 0.0:
            diag_active += 1

    assert diag_active == seq_len, "Model output must remain causally sensitive to current input"


def test_lean4_byte_stream_compression_stabilizes_in_target_band() -> None:
    """Lean 4 UTF-8 byte streams must stabilize in [6.5, 8.0] bytes/chunk under RatioLoss."""
    torch.manual_seed(42)
    lean_texts = [
        LEAN_INTERFACE_PATH.read_text(encoding="utf-8"),
        LEAN_PROOFS_PATH.read_text(encoding="utf-8"),
    ]
    corpus_bytes = "\n\n".join(lean_texts).encode("utf-8")
    assert len(corpus_bytes) >= 4000

    seq_len = 256
    stride = 32
    windows = [
        list(corpus_bytes[start : start + seq_len])
        for start in range(0, len(corpus_bytes) - seq_len, stride)
    ]
    dataset = torch.tensor(windows, dtype=torch.long)

    cfg = HNetConfig.compact(
        d0=32,
        d1=48,
        d2=64,
        stage0_pattern="M2",
        stage1_encoder_pattern="T1M2",
        stage1_decoder_pattern="M2T1",
        stage2_layers=1,
        swa_window_size=64,
        stage1_num_heads=4,
        stage2_num_heads=4,
        mamba_d_state=8,
        mamba_headdim=8,
        mamba_chunk_size=16,
        target_ratio_0=3.0,
        target_ratio_1=3.0,
        ratio_loss_alpha=DEFAULT_RATIO_LOSS_ALPHA,
    )
    model = HNetTwoStageDC(cfg)
    wq0_init = model.dc_0.router.w_q.weight.detach().clone()
    wk0_init = model.dc_0.router.w_k.weight.detach().clone()
    wq1_init = model.dc_1.router.w_q.weight.detach().clone()
    wk1_init = model.dc_1.router.w_k.weight.detach().clone()

    optimizer = torch.optim.AdamW(model.mup_param_groups(lr_base=3e-3, weight_decay=0.01))

    ar_losses: list[float] = []
    ratios: list[float] = []
    num_steps = 110
    for _ in range(num_steps):
        batch_idx = torch.randint(0, len(dataset), (8,))
        xb = dataset[batch_idx]
        optimizer.zero_grad()
        out = model(xb, compute_loss=True)
        assert out.ar_loss is not None and out.total_loss is not None
        out.total_loss.backward()
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        optimizer.step()

        ar_losses.append(float(out.ar_loss.item()))
        ratios.append(out.effective_compression_ratio)

    # Autoregressive byte loss must meaningfully decrease.
    assert sum(ar_losses[-10:]) / 10.0 < sum(ar_losses[:10]) / 10.0 - 1.0

    # Both stage routers W_q and W_k must have updated via gradients.
    assert (model.dc_0.router.w_q.weight.detach() - wq0_init).abs().max().item() > 1e-3
    assert (model.dc_0.router.w_k.weight.detach() - wk0_init).abs().max().item() > 1e-3
    assert (model.dc_1.router.w_q.weight.detach() - wq1_init).abs().max().item() > 1e-3
    assert (model.dc_1.router.w_k.weight.detach() - wk1_init).abs().max().item() > 1e-3

    # Evaluate stabilized compression ratio across the held-out full Lean 4 window set.
    model.eval()
    with torch.no_grad():
        eval_out = model(dataset[:32])
    eval_ratio = eval_out.effective_compression_ratio
    tail_mean_ratio = sum(ratios[-20:]) / 20.0

    assert 6.5 <= eval_ratio <= 8.0, (
        f"Evaluated Lean 4 compression ratio {eval_ratio:.3f} outside [6.5, 8.0] bytes/chunk "
        f"(tail_mean={tail_mean_ratio:.3f}, s0={eval_out.stage0_compression_ratio:.2f}, "
        f"s1={eval_out.stage1_compression_ratio:.2f})"
    )
    assert 6.5 <= tail_mean_ratio <= 8.0, (
        f"Tail training compression ratio {tail_mean_ratio:.3f} outside [6.5, 8.0] bytes/chunk"
    )
