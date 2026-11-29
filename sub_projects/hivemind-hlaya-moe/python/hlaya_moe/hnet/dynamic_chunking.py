"""Exact causal Dynamic Chunking primitives for H-Net (3,3)-DC (Spec Section 3.2).

Implements every equation from ``docs/specs/H_LAYA_MOE_ARCHITECTURE_SPEC.md`` Section 3.2:
1. ``CosineBoundaryRouter``: fp32 cosine similarity norm, ``p_1 = 1.0``,
   ``p_t = 0.5 * (1 - <q_t, k_{t-1}> / max(||q_t||_2 ||k_{t-1}||_2, 1e-8))``,
   ``b_t = 1[p_t >= 0.5]``.
2. ``PadExpand`` & ``DirectDownsampler``: direct boundary selection without pooling
   plus trainable shared pad-vector expansion ``D^s -> D^{s+1}`` (and truncation
   ``D^{s+1} -> D^s`` on the way back down).
3. ``CausalEMASmoother``: strictly causal exponential moving average
   ``z_bar_1 = z_hat_1``, ``z_bar_k = P_k * z_hat_k + (1 - P_k) * z_bar_{k-1}``.
4. ``STEUpsampler``: confidence ``c_t = p_t if b_t == 1 else 1 - p_t``,
   ``c_ste = c_t + (1 - c_t).detach()``, ``dechunk_t = c_ste * z_bar_{cumsum(b)_t}``.
5. Norm balance (mandatory ``RMSNorm``) and projected residual branch ``W_res``
   initialized near zero (``std = 1e-3``).
6. ``RatioLoss``: ``(N / (N - 1)) * ((N - 1) * F * G + (1 - F) * (1 - G))`` with
   detached ``F = mean(b)``, differentiable ``G = mean(p)``, and default ``alpha = 0.03``.
"""

from __future__ import annotations

from dataclasses import dataclass

import torch
import torch.nn as nn
from torch import Tensor

from hlaya_moe.hnet.blocks import RMSNorm, causal_affine_scan

DEFAULT_TARGET_RATIO: float = 3.0
DEFAULT_RATIO_LOSS_ALPHA: float = 0.03
DEFAULT_W_RES_INIT_STD: float = 1e-3
DEFAULT_COSINE_EPS: float = 1e-8


@dataclass(frozen=True)
class RouterOutput:
    """Outputs of ``CosineBoundaryRouter``."""

    boundary_probs: Tensor
    boundaries: Tensor
    queries: Tensor
    keys: Tensor


@dataclass(frozen=True)
class DownsampleOutput:
    """Outputs of ``DirectDownsampler``."""

    chunks: Tensor
    selected_probs: Tensor
    chunk_mask: Tensor
    chunk_lengths: Tensor
    selected_indices: Tensor


class CosineBoundaryRouter(nn.Module):
    """Strictly causal cosine-similarity boundary router (Spec Section 3.2 Eq. 1).

    Computes ``q_t = W_q(x_hat_t)``, ``k_t = W_k(x_hat_t)``, ``p_1 = 1.0``, and for
    ``t >= 2`` (0-indexed ``t >= 1``):
    ``p_t = 0.5 * (1.0 - <q_t, k_{t-1}> / max(||q_t||_2 ||k_{t-1}||_2, 1e-8))``
    strictly in ``float32`` with binary indicator ``b_t = 1[p_t >= 0.5]``.
    """

    def __init__(
        self,
        d_model: int,
        *,
        eps: float = DEFAULT_COSINE_EPS,
        threshold: float = 0.5,
    ) -> None:
        super().__init__()
        if d_model <= 0:
            raise ValueError(f"d_model must be positive, got {d_model}")
        if eps <= 0.0:
            raise ValueError(f"eps must be positive, got {eps}")
        self.d_model = d_model
        self.eps = eps
        self.threshold = threshold

        self.q_proj = nn.Linear(d_model, d_model, bias=False)
        self.k_proj = nn.Linear(d_model, d_model, bias=False)
        self.reset_parameters()

    def reset_parameters(self) -> None:
        """Initialize W_q and W_k to identity as prescribed by H-Net (arXiv:2507.07955)."""
        nn.init.eye_(self.q_proj.weight)
        nn.init.eye_(self.k_proj.weight)

    @property
    def w_q(self) -> nn.Linear:
        """Alias for ``q_proj`` matching spec symbol ``W_q``."""
        return self.q_proj

    @property
    def w_k(self) -> nn.Linear:
        """Alias for ``k_proj`` matching spec symbol ``W_k``."""
        return self.k_proj

    def forward(self, x_hat: Tensor, valid_mask: Tensor | None = None) -> RouterOutput:
        if x_hat.ndim != 3:
            raise ValueError(f"Expected 3D input (B, L, D), got {tuple(x_hat.shape)}")
        batch, seq_len, _ = x_hat.shape
        if seq_len == 0:
            raise ValueError("CosineBoundaryRouter requires sequence length >= 1")

        q = self.q_proj(x_hat)
        k = self.k_proj(x_hat)

        p_first = torch.ones((batch, 1), dtype=torch.float32, device=x_hat.device)
        if seq_len == 1:
            boundary_probs = p_first
        else:
            q_f32 = q[:, 1:, :].float()
            k_f32 = k[:, :-1, :].float()
            dot = (q_f32 * k_f32).sum(dim=-1)
            # Clamp squared norm at 1e-30 (sqrt = 1e-15 << eps = 1e-8) to prevent NaN
            # gradients at exact zero vectors while matching ||q||_2 * ||k||_2 identically.
            q_norm = torch.sqrt((q_f32 * q_f32).sum(dim=-1).clamp(min=1e-30))
            k_norm = torch.sqrt((k_f32 * k_f32).sum(dim=-1).clamp(min=1e-30))
            denom = (q_norm * k_norm).clamp(min=self.eps)
            cos_sim = (dot / denom).clamp(-1.0, 1.0)
            p_rest = (0.5 * (1.0 - cos_sim)).clamp(0.0, 1.0)
            boundary_probs = torch.cat([p_first, p_rest], dim=1)

        boundaries = boundary_probs >= self.threshold

        if valid_mask is not None:
            vm = valid_mask.to(dtype=torch.bool, device=x_hat.device)
            if vm.shape != (batch, seq_len):
                raise ValueError(
                    f"valid_mask shape {tuple(vm.shape)} must match {(batch, seq_len)}"
                )
            boundary_probs = torch.where(vm, boundary_probs, torch.zeros_like(boundary_probs))
            boundaries = boundaries & vm

        return RouterOutput(
            boundary_probs=boundary_probs,
            boundaries=boundaries,
            queries=q,
            keys=k,
        )


class PadExpand(nn.Module):
    """Expands channel dimension ``D^s -> D^{s+1}`` via a shared trainable pad vector.

    Also provides the matched inverse ``truncate`` (``D^{s+1} -> D^s``) retaining
    the leading ``D^s`` coordinates per Spec Section 3.1.
    """

    def __init__(self, d_in: int, d_out: int) -> None:
        super().__init__()
        if d_in <= 0 or d_out < d_in:
            raise ValueError(f"PadExpand requires 0 < d_in <= d_out, got {d_in} -> {d_out}")
        self.d_in = d_in
        self.d_out = d_out
        self.pad_dim = d_out - d_in
        if self.pad_dim > 0:
            self.pad_vector = nn.Parameter(torch.zeros(self.pad_dim))
        else:
            self.register_parameter("pad_vector", None)

    def forward(self, x: Tensor) -> Tensor:
        if x.shape[-1] != self.d_in:
            raise ValueError(f"Expected last dimension {self.d_in}, got {x.shape[-1]}")
        if self.pad_dim == 0 or self.pad_vector is None:
            return x
        pad = self.pad_vector.to(dtype=x.dtype).expand(*x.shape[:-1], self.pad_dim)
        return torch.cat([x, pad], dim=-1)

    def truncate(self, z_upper: Tensor) -> Tensor:
        """Truncate upper-stage hidden representations ``D^{s+1} -> D^s``."""
        if z_upper.shape[-1] != self.d_out:
            raise ValueError(f"Expected last dimension {self.d_out}, got {z_upper.shape[-1]}")
        return z_upper[..., : self.d_in]


class DirectDownsampler(nn.Module):
    """Direct boundary selection downsampler without pooling + ``PadExpand``."""

    def __init__(self, d_in: int, d_out: int) -> None:
        super().__init__()
        self.d_in = d_in
        self.d_out = d_out
        self.pad_expand = PadExpand(d_in, d_out)

    def forward(
        self,
        x_hat: Tensor,
        boundary_probs: Tensor,
        boundaries: Tensor,
    ) -> DownsampleOutput:
        if x_hat.ndim != 3:
            raise ValueError(f"Expected 3D x_hat (B, L, D), got {tuple(x_hat.shape)}")
        batch, seq_len, d_in = x_hat.shape
        if d_in != self.d_in:
            raise ValueError(f"Expected d_in={self.d_in}, got {d_in}")

        b_bool = boundaries.to(dtype=torch.bool)
        if b_bool.shape != (batch, seq_len) or boundary_probs.shape != (batch, seq_len):
            raise ValueError(
                f"Shape mismatch: x_hat={tuple(x_hat.shape)}, "
                f"probs={tuple(boundary_probs.shape)}, boundaries={tuple(b_bool.shape)}"
            )

        if x_hat.device.type == "meta":
            k_meta = max(1, (seq_len + 2) // 3)
            meta_idx = torch.arange(k_meta, device=x_hat.device).unsqueeze(0).expand(batch, -1)
            gathered_x = torch.gather(
                x_hat,
                dim=1,
                index=meta_idx.unsqueeze(-1).expand(-1, -1, self.d_in),
            )
            chunks = self.pad_expand(gathered_x)
            selected_probs = torch.gather(boundary_probs, dim=1, index=meta_idx)
            chunk_mask = torch.ones((batch, k_meta), dtype=torch.bool, device=x_hat.device)
            chunk_lengths = torch.full((batch,), k_meta, dtype=torch.long, device=x_hat.device)
            return DownsampleOutput(
                chunks=chunks,
                selected_probs=selected_probs,
                chunk_mask=chunk_mask,
                chunk_lengths=chunk_lengths,
                selected_indices=meta_idx,
            )

        if not bool(torch.all(b_bool[:, 0]).item()):
            raise ValueError(
                "DirectDownsampler requires b[:, 0] == True for all batch elements (p_1 = 1.0)"
            )

        chunk_lengths = b_bool.sum(dim=1).to(dtype=torch.long)  # (B,), each >= 1
        max_chunks = int(chunk_lengths.max().item())

        # Stable descending sort places all boundary positions first in ascending order.
        sorted_indices = torch.argsort(
            b_bool.to(dtype=torch.int8),
            dim=1,
            descending=True,
            stable=True,
        )[:, :max_chunks]

        chunk_mask = (
            torch.arange(max_chunks, device=x_hat.device).unsqueeze(0)
            < chunk_lengths.unsqueeze(1)
        )
        # Replace inactive right-padding indices with 0 so gather never reads future slots.
        safe_indices = torch.where(chunk_mask, sorted_indices, torch.zeros_like(sorted_indices))

        gather_x_idx = safe_indices.unsqueeze(-1).expand(-1, -1, self.d_in)
        gathered_x = torch.gather(x_hat, dim=1, index=gather_x_idx)
        chunks = self.pad_expand(gathered_x) * chunk_mask.unsqueeze(-1).to(dtype=x_hat.dtype)

        gathered_p = torch.gather(boundary_probs, dim=1, index=safe_indices)
        selected_probs = gathered_p * chunk_mask.to(dtype=boundary_probs.dtype)

        return DownsampleOutput(
            chunks=chunks,
            selected_probs=selected_probs,
            chunk_mask=chunk_mask,
            chunk_lengths=chunk_lengths,
            selected_indices=safe_indices,
        )


class CausalEMASmoother(nn.Module):
    """Strictly causal Exponential Moving Average smoother in the Dechunker.

    Evaluates ``z_bar_1 = z_hat_1`` and for ``k >= 2``:
    ``z_bar_k = P_k * z_hat_k + (1 - P_k) * z_bar_{k-1}``
    in ``float32`` via ``causal_affine_scan`` and returns ``z_bar`` in ``z_hat.dtype``.
    """

    def forward(self, z_hat: Tensor, selected_probs: Tensor) -> Tensor:
        if z_hat.ndim != 3:
            raise ValueError(f"Expected 3D z_hat (B, K, D), got {tuple(z_hat.shape)}")
        batch, num_chunks, _ = z_hat.shape
        if selected_probs.shape != (batch, num_chunks):
            raise ValueError(
                f"selected_probs shape {tuple(selected_probs.shape)} "
                f"must match {(batch, num_chunks)}"
            )
        if num_chunks == 0:
            raise ValueError("CausalEMASmoother requires num_chunks >= 1")
        if num_chunks == 1:
            return z_hat

        z_f32 = z_hat.float()
        p_f32 = selected_probs.float().unsqueeze(-1)  # (B, K, 1)
        a_decay = 1.0 - p_f32
        u_forcing = torch.cat([z_f32[:, :1, :], p_f32[:, 1:, :] * z_f32[:, 1:, :]], dim=1)
        z_bar_f32 = causal_affine_scan(a_decay, u_forcing)
        return z_bar_f32.to(dtype=z_hat.dtype)


class STEUpsampler(nn.Module):
    """Strictly causal Straight-Through Estimator (STE) Upsampler (Spec Section 3.2 Eq. 4).

    Computes:
    - ``c_t = p_t`` if ``b_t == 1`` else ``1 - p_t``
    - ``c_ste_t = c_t + (1 - c_t).detach()`` (forward value 1.0, exact STE gradient)
    - ``idx_t = cumsum(b)_t - 1`` (0-indexed active chunk pointer)
    - ``dechunk_t = c_ste_t * z_bar[idx_t]``
    """

    def forward(
        self,
        z_bar: Tensor,
        boundary_probs: Tensor,
        boundaries: Tensor,
        valid_mask: Tensor | None = None,
    ) -> Tensor:
        if z_bar.ndim != 3:
            raise ValueError(f"Expected 3D z_bar (B, K, D), got {tuple(z_bar.shape)}")
        batch, seq_len = boundary_probs.shape
        if boundaries.shape != (batch, seq_len) or z_bar.shape[0] != batch:
            raise ValueError(
                f"Shape mismatch: z_bar={tuple(z_bar.shape)}, "
                f"probs={tuple(boundary_probs.shape)}, boundaries={tuple(boundaries.shape)}"
            )
        if seq_len == 0:
            raise ValueError("STEUpsampler requires sequence length >= 1")

        b_bool = boundaries.to(dtype=torch.bool)
        if z_bar.device.type != "meta" and not bool(torch.all(b_bool[:, 0]).item()):
            raise ValueError("STEUpsampler requires b[:, 0] == True for all batch elements")

        p_f32 = boundary_probs.float()
        confidence = torch.where(b_bool, p_f32, 1.0 - p_f32)
        c_ste = confidence + (1.0 - confidence).detach()

        if z_bar.device.type == "meta":
            k_max = z_bar.shape[1]
            idx = (torch.arange(seq_len, device=z_bar.device) % k_max).unsqueeze(0).expand(
                batch, -1
            )
        else:
            idx = b_bool.to(dtype=torch.long).cumsum(dim=1) - 1

        gather_idx = idx.unsqueeze(-1).expand(-1, -1, z_bar.shape[-1])
        z_upsampled = torch.gather(z_bar, dim=1, index=gather_idx)
        dechunk = c_ste.to(dtype=z_upsampled.dtype).unsqueeze(-1) * z_upsampled

        if valid_mask is not None:
            vm = valid_mask.to(dtype=dechunk.dtype, device=dechunk.device).unsqueeze(-1)
            dechunk = dechunk * vm

        return dechunk


class RatioLoss(nn.Module):
    """Compression-rate load-balancing RatioLoss (Spec Section 3.2 Eq. 6).

    Computes ``L_ratio = (N / (N - 1)) * ((N - 1) * F * G + (1 - F) * (1 - G))``
    with detached ``F = mean(b_t)`` and differentiable ``G = mean(p_t)``.
    Minimized at ``F = G = 1 / N`` where ``L_ratio = 1.0``.
    """

    def __init__(
        self,
        target_ratio: float = DEFAULT_TARGET_RATIO,
        alpha: float = DEFAULT_RATIO_LOSS_ALPHA,
    ) -> None:
        super().__init__()
        if target_ratio <= 1.0:
            raise ValueError(f"target_ratio N^s must be > 1.0, got {target_ratio}")
        if alpha < 0.0:
            raise ValueError(f"alpha must be >= 0.0, got {alpha}")
        self.target_ratio = float(target_ratio)
        self.alpha = float(alpha)

    def forward(
        self,
        boundary_probs: Tensor,
        boundaries: Tensor,
        valid_mask: Tensor | None = None,
    ) -> Tensor:
        b_detached = boundaries.detach().to(dtype=torch.float32)
        p_f32 = boundary_probs.to(dtype=torch.float32)

        if valid_mask is not None:
            mask_f32 = valid_mask.to(dtype=torch.float32, device=p_f32.device)
            denom = mask_f32.sum().clamp(min=1.0)
            f_rate = (b_detached * mask_f32).sum() / denom
            g_rate = (p_f32 * mask_f32).sum() / denom
        else:
            f_rate = b_detached.mean()
            g_rate = p_f32.mean()

        n = self.target_ratio
        scale = n / (n - 1.0)
        return scale * ((n - 1.0) * f_rate * g_rate + (1.0 - f_rate) * (1.0 - g_rate))


class DynamicChunkingStage(nn.Module):
    """Complete single-stage causal Dynamic Chunking module ``DC^s``.

    Couples:
    - ``router``: ``CosineBoundaryRouter``
    - ``downsampler``: ``DirectDownsampler`` + ``PadExpand`` (``D^s -> D^{s+1}``)
    - ``smoother``: ``CausalEMASmoother``
    - ``upsampler``: ``STEUpsampler``
    - ``ratio_loss``: ``RatioLoss`` (default ``N^s = 3.0``, ``alpha = 0.03``)
    - ``res_norm`` + ``w_res``: mandatory ``RMSNorm`` balance and near-zero
      residual projection (``std = 1e-3``) implementing
      ``z^s_t = Dechunk(z_hat^{s+1}, p^s)_t + W_res(RMSNorm(x_hat^s_t))``.
    """

    def __init__(
        self,
        d_in: int,
        d_out: int,
        *,
        target_ratio: float = DEFAULT_TARGET_RATIO,
        ratio_loss_alpha: float = DEFAULT_RATIO_LOSS_ALPHA,
        w_res_init_std: float = DEFAULT_W_RES_INIT_STD,
        cosine_eps: float = DEFAULT_COSINE_EPS,
        norm_eps: float = 1e-6,
    ) -> None:
        super().__init__()
        self.d_in = d_in
        self.d_out = d_out
        self.w_res_init_std = float(w_res_init_std)

        self.router = CosineBoundaryRouter(d_in, eps=cosine_eps)
        self.downsampler = DirectDownsampler(d_in, d_out)
        self.smoother = CausalEMASmoother()
        self.upsampler = STEUpsampler()
        self.ratio_loss = RatioLoss(target_ratio=target_ratio, alpha=ratio_loss_alpha)

        self.res_norm = RMSNorm(d_in, eps=norm_eps)
        self.w_res = nn.Linear(d_in, d_in, bias=False)
        nn.init.normal_(self.w_res.weight, mean=0.0, std=self.w_res_init_std)

    def route(self, x_hat: Tensor, valid_mask: Tensor | None = None) -> RouterOutput:
        return self.router(x_hat, valid_mask=valid_mask)

    def downsample(
        self,
        x_hat: Tensor,
        boundary_probs: Tensor,
        boundaries: Tensor,
    ) -> DownsampleOutput:
        return self.downsampler(x_hat, boundary_probs, boundaries)

    def truncate(self, z_upper: Tensor) -> Tensor:
        return self.downsampler.pad_expand.truncate(z_upper)

    def dechunk(
        self,
        z_upper: Tensor,
        selected_probs: Tensor,
        boundary_probs: Tensor,
        boundaries: Tensor,
        valid_mask: Tensor | None = None,
    ) -> Tensor:
        z_trunc = self.truncate(z_upper)
        z_bar = self.smoother(z_trunc, selected_probs)
        return self.upsampler(z_bar, boundary_probs, boundaries, valid_mask=valid_mask)

    def combine_residual(
        self,
        dechunked: Tensor,
        x_hat: Tensor,
        valid_mask: Tensor | None = None,
    ) -> Tensor:
        """Apply Spec Eq. 5: ``Dechunk(z_hat^{s+1}, p^s) + W_res(RMSNorm(x_hat^s))``."""
        residual = self.w_res(self.res_norm(x_hat))
        out = dechunked + residual
        if valid_mask is not None:
            out = out * valid_mask.to(dtype=out.dtype, device=out.device).unsqueeze(-1)
        return out

    def compute_ratio_loss(
        self,
        boundary_probs: Tensor,
        boundaries: Tensor,
        valid_mask: Tensor | None = None,
    ) -> Tensor:
        return self.ratio_loss(boundary_probs, boundaries, valid_mask=valid_mask)
