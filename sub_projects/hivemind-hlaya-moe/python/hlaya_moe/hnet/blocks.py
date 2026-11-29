"""Strictly causal sequence building blocks for H-Net (3,3)-DC.

Implements:
- ``causal_affine_scan``: O(log T) strictly causal Hillis-Steele inclusive prefix scan
  for linear recurrences ``s_0 = u_0``, ``s_t = a_t * s_{t-1} + u_t``.
- ``RMSNorm``: Mandatory fp32-normalized RMS layer normalization for norm balancing.
- ``CausalMamba2Block``: Pure-PyTorch Mamba-2 Chunked Structured State Space Duality
  (SSD) layer without MLP (~6 * D^2 params/layer, zero KV-cache, O(L) complexity).
- ``SlidingWindowAttention``: Strictly causal local sliding-window multi-head
  attention with RoPE (O(L * W) blockwise memory).
- ``CausalTransformerBlock`` & ``StageBlockStack``: Composable stacks supporting
  Stage 0 Mamba-2 (``M4``), Stage 1 Encoder (``T1M4``), Stage 1 Decoder (``M4T1``),
  and Stage 2 Backbone Transformer layers, always ending in mandatory ``RMSNorm``.
"""

from __future__ import annotations

import math

import torch
import torch.nn as nn
import torch.nn.functional as F
from torch import Tensor


def causal_affine_scan(a: Tensor, u: Tensor) -> Tensor:
    """Compute a strictly causal linear recurrence via Hillis-Steele prefix scan.

    Evaluates ``s_0 = u_0`` and ``s_t = a_t * s_{t-1} + u_t`` for ``1 <= t < T``
    along dimension 1 in ``O(log T)`` vectorized steps. Each position ``t`` reads
    strictly from indices ``<= t``, guaranteeing exact causality and bit-for-bit
    prefix invariance even when the total sequence length ``T`` varies.

    Args:
        a: Decay/transition multipliers of shape ``(B, T, ...)``, broadcastable to ``u``.
        u: Input forcing terms of shape ``(B, T, ...)``.

    Returns:
        Recurrence states ``s`` with the exact same shape and dtype as ``u``.
    """
    if u.ndim < 2 or a.ndim < 2:
        raise ValueError(
            f"causal_affine_scan expects at least 2D tensors (B, T, ...), "
            f"got a={tuple(a.shape)}, u={tuple(u.shape)}"
        )
    if a.shape[0] != u.shape[0] or a.shape[1] != u.shape[1]:
        raise ValueError(
            f"Batch and sequence dimensions must match: a={tuple(a.shape)}, u={tuple(u.shape)}"
        )
    seq_len = u.shape[1]
    if seq_len == 0:
        raise ValueError("causal_affine_scan requires sequence length >= 1")
    if seq_len == 1:
        return u

    cur_a = a
    cur_u = u
    stride = 1
    while stride < seq_len:
        a_right = cur_a[:, stride:]
        u_right = cur_u[:, stride:] + a_right * cur_u[:, :-stride]
        a_next = a_right * cur_a[:, :-stride]
        cur_u = torch.cat([cur_u[:, :stride], u_right], dim=1)
        cur_a = torch.cat([cur_a[:, :stride], a_next], dim=1)
        stride *= 2
    return cur_u


def _causal_segsum(g: Tensor) -> Tensor:
    """Compute strictly causal lower-triangular segment sums without subtraction.

    For a tensor ``g`` of shape ``(..., Q)`` containing non-positive log-decays
    ``g_r <= 0``, returns ``S`` of shape ``(..., Q, Q)`` where:
    - ``S[..., i, j] = sum_{r=j+1}^{i} g_r`` for ``i > j``
    - ``S[..., i, j] = 0`` for ``i <= j``

    Zero subtraction prevents catastrophic cancellation in fp32 exponentials.
    """
    chunk_len = g.shape[-1]
    g_rep = g.unsqueeze(-1).expand(*g.shape, chunk_len)
    strict_lower = torch.tril(
        torch.ones((chunk_len, chunk_len), dtype=torch.bool, device=g.device),
        diagonal=-1,
    )
    g_masked = g_rep.masked_fill(~strict_lower, 0.0)
    return torch.cumsum(g_masked, dim=-2)


class RMSNorm(nn.Module):
    """Root Mean Square Layer Normalization computed in fp32 for stability."""

    def __init__(self, d_model: int, eps: float = 1e-6) -> None:
        super().__init__()
        if d_model <= 0:
            raise ValueError(f"d_model must be positive, got {d_model}")
        if eps <= 0.0:
            raise ValueError(f"eps must be positive, got {eps}")
        self.d_model = d_model
        self.eps = eps
        self.weight = nn.Parameter(torch.ones(d_model))

    def forward(self, x: Tensor) -> Tensor:
        x_f32 = x.float()
        rms = torch.rsqrt(x_f32.pow(2).mean(dim=-1, keepdim=True) + self.eps)
        normed = (x_f32 * rms).to(dtype=x.dtype)
        return normed * self.weight.to(dtype=x.dtype)


class RotaryEmbedding(nn.Module):
    """Strictly pointwise Rotary Positional Embedding (RoPE)."""

    def __init__(self, head_dim: int, base: float = 10000.0) -> None:
        super().__init__()
        if head_dim <= 0 or head_dim % 2 != 0:
            raise ValueError(f"RoPE requires positive even head_dim, got {head_dim}")
        self.head_dim = head_dim
        self.base = base
        inv_freq = 1.0 / (base ** (torch.arange(0, head_dim, 2, dtype=torch.float32) / head_dim))
        self.register_buffer("inv_freq", inv_freq, persistent=False)

    def get_cos_sin(self, seq_len: int, device: torch.device) -> tuple[Tensor, Tensor]:
        positions = torch.arange(seq_len, device=device, dtype=torch.float32)
        freqs = torch.outer(positions, self.inv_freq.to(device=device))
        cos = torch.cos(freqs)
        sin = torch.sin(freqs)
        return cos, sin

    @staticmethod
    def apply_rotary(x: Tensor, cos: Tensor, sin: Tensor) -> Tensor:
        """Apply RoPE to tensor ``x`` of shape ``(B, H, L, head_dim)``."""
        x_f32 = x.float()
        x_even = x_f32[..., 0::2]
        x_odd = x_f32[..., 1::2]
        cos_b = cos.unsqueeze(0).unsqueeze(0)
        sin_b = sin.unsqueeze(0).unsqueeze(0)
        out_even = x_even * cos_b - x_odd * sin_b
        out_odd = x_even * sin_b + x_odd * cos_b
        out = torch.stack([out_even, out_odd], dim=-1).flatten(-2)
        return out.to(dtype=x.dtype)


class CausalMamba2Block(nn.Module):
    """Strictly causal Mamba-2 Chunked SSD block without MLP (~6 * D^2 params).

    Uses scalar-identity per-head state transitions (Mamba-2 SSD), causal depthwise
    1D convolution, chunked intra-chunk duality, and an ``O(log C)`` causal
    Hillis-Steele scan across chunks. Requires zero KV-cache and scales linearly
    ``O(L)`` in sequence length.
    """

    has_kv_cache: bool = False

    def __init__(
        self,
        d_model: int,
        *,
        expand: int = 2,
        d_state: int = 64,
        headdim: int = 64,
        d_conv: int = 4,
        ngroups: int = 1,
        chunk_size: int = 64,
        dt_min: float = 0.001,
        dt_max: float = 0.1,
        norm_eps: float = 1e-6,
    ) -> None:
        super().__init__()
        if d_model <= 0:
            raise ValueError(f"d_model must be positive, got {d_model}")
        if expand <= 0:
            raise ValueError(f"expand must be positive, got {expand}")
        d_inner = d_model * expand
        if d_inner % headdim != 0:
            raise ValueError(
                f"d_inner ({d_inner}) must be divisible by headdim ({headdim})"
            )
        nheads = d_inner // headdim
        if ngroups <= 0 or nheads % ngroups != 0:
            raise ValueError(f"nheads ({nheads}) must be divisible by ngroups ({ngroups})")
        if d_conv < 1:
            raise ValueError(f"d_conv must be >= 1, got {d_conv}")
        if chunk_size < 1:
            raise ValueError(f"chunk_size must be >= 1, got {chunk_size}")

        self.d_model = d_model
        self.expand = expand
        self.d_inner = d_inner
        self.d_state = d_state
        self.headdim = headdim
        self.nheads = nheads
        self.ngroups = ngroups
        self.d_conv = d_conv
        self.chunk_size = chunk_size

        self.pre_norm = RMSNorm(d_model, eps=norm_eps)
        conv_dim = d_inner + 2 * ngroups * d_state
        in_proj_dim = d_inner + conv_dim + nheads
        self.in_proj = nn.Linear(d_model, in_proj_dim, bias=False)
        self.conv1d = nn.Conv1d(
            in_channels=conv_dim,
            out_channels=conv_dim,
            kernel_size=d_conv,
            groups=conv_dim,
            bias=True,
        )

        # Initialize dt_bias via inverse softplus of log-uniform [dt_min, dt_max].
        log_dt = torch.linspace(math.log(dt_min), math.log(dt_max), nheads)
        dt_init = torch.exp(log_dt)
        inv_softplus_dt = dt_init + torch.log(-torch.expm1(-dt_init))
        self.dt_bias = nn.Parameter(inv_softplus_dt)

        # Initialize A = -exp(A_log) across a multi-scale spectrum [1, 16].
        a_init = torch.linspace(1.0, 16.0, nheads)
        self.A_log = nn.Parameter(torch.log(a_init))
        self.D_skip = nn.Parameter(torch.ones(nheads))

        self.ssm_norm = RMSNorm(d_inner, eps=norm_eps)
        self.out_proj = nn.Linear(d_inner, d_model, bias=False)

        self._init_weights()

    def _init_weights(self) -> None:
        nn.init.normal_(self.in_proj.weight, mean=0.0, std=0.02)
        nn.init.normal_(self.out_proj.weight, mean=0.0, std=0.02)

    def _ssd_chunked(
        self,
        x_ssm: Tensor,
        b_ssm: Tensor,
        c_ssm: Tensor,
        dt: Tensor,
    ) -> Tensor:
        """Exact Chunked Structured State Space Duality recurrence in fp32.

        Args:
            x_ssm: ``(B, L, H, P)`` input signal.
            b_ssm: ``(B, L, G, N)`` input-to-state projections.
            c_ssm: ``(B, L, G, N)`` state-to-output projections.
            dt: ``(B, L, H)`` positive discretization steps (fp32).

        Returns:
            ``(B, L, H, P)`` SSM output (fp32).
        """
        batch, seq_len, nheads, headdim = x_ssm.shape
        d_state = b_ssm.shape[-1]
        q_len = min(self.chunk_size, seq_len)

        # Expand group dimension G -> H.
        heads_per_group = nheads // self.ngroups
        if heads_per_group == 1:
            b_h = b_ssm
            c_h = c_ssm
        else:
            b_h = b_ssm.repeat_interleave(heads_per_group, dim=2)
            c_h = c_ssm.repeat_interleave(heads_per_group, dim=2)

        # Right-pad sequence strictly on the right to a multiple of q_len.
        pad_len = (q_len - (seq_len % q_len)) % q_len
        if pad_len > 0:
            x_pad = F.pad(x_ssm, (0, 0, 0, 0, 0, pad_len))
            b_pad = F.pad(b_h, (0, 0, 0, 0, 0, pad_len))
            c_pad = F.pad(c_h, (0, 0, 0, 0, 0, pad_len))
            dt_pad = F.pad(dt, (0, 0, 0, pad_len))
        else:
            x_pad = x_ssm
            b_pad = b_h
            c_pad = c_h
            dt_pad = dt

        num_chunks = x_pad.shape[1] // q_len

        # Reshape to chunked layout: (B, C, Q, H, ...).
        x_c = x_pad.float().view(batch, num_chunks, q_len, nheads, headdim)
        b_c = b_pad.float().view(batch, num_chunks, q_len, nheads, d_state)
        c_c = c_pad.float().view(batch, num_chunks, q_len, nheads, d_state)
        dt_c = dt_pad.float().view(batch, num_chunks, q_len, nheads)

        # Log decay per step: g_{c,i,h} = dt_{c,i,h} * A_h <= 0.
        a_neg = -torch.exp(self.A_log.float())  # (H,)
        g = (dt_c * a_neg.view(1, 1, 1, nheads)).permute(0, 1, 3, 2)  # (B, C, H, Q)

        # Discretized input: dx_{c,j,h,p} = dt_{c,j,h} * x_{c,j,h,p}.
        dx = x_c * dt_c.unsqueeze(-1)  # (B, C, Q, H, P)

        # 1. Intra-chunk causal duality: M_{i,j} = exp(sum_{r=j+1}^i g_r) * 1[i >= j].
        seg = _causal_segsum(g)  # (B, C, H, Q, Q)
        lower_mask = torch.tril(
            torch.ones((q_len, q_len), dtype=torch.bool, device=x_ssm.device)
        )
        m_decay = torch.exp(seg) * lower_mask.to(dtype=seg.dtype)  # (B, C, H, Q, Q)

        # Permute to BLAS-friendly (B, C, H, Q, ...) layout for fast matmul GEMMs.
        c_p = c_c.permute(0, 1, 3, 2, 4)  # (B, C, H, Q, N)
        b_p = b_c.permute(0, 1, 3, 2, 4)  # (B, C, H, Q, N)
        dx_p = dx.permute(0, 1, 3, 2, 4)  # (B, C, H, Q, P)

        # Gram matrix <C_i, B_j>: (B, C, H, Q, Q).
        cb_gram = torch.matmul(c_p, b_p.transpose(-2, -1))
        kernel = cb_gram * m_decay  # strictly lower-triangular
        y_diag_p = torch.matmul(kernel, dx_p)  # (B, C, H, Q, P)

        # 2. Local end-of-chunk state S_local[c] (B, C, H, P, N).
        if num_chunks > 1:
            decay_to_end = m_decay[..., q_len - 1, :]  # (B, C, H, Q)
            dx_decayed = dx_p * decay_to_end.unsqueeze(-1)  # (B, C, H, Q, P)
            s_local = torch.matmul(dx_decayed.transpose(-2, -1), b_p)  # (B, C, H, P, N)

            # 3. Inter-chunk causal scan for incoming state S_prev[c] = S_end[c-1].
            chunk_decay = torch.exp(g.sum(dim=-1))  # (B, C, H)
            s_end = causal_affine_scan(
                chunk_decay.unsqueeze(-1).unsqueeze(-1),
                s_local,
            )  # (B, C, H, P, N)
            zero_init = torch.zeros_like(s_end[:, :1])
            s_prev = torch.cat([zero_init, s_end[:, :-1]], dim=1)  # (B, C, H, P, N)

            # 4. Inter-chunk contribution Y_off[c, i] = exp(cumsum(g)_i) * (S_prev[c] @ C_i).
            decay_from_start = torch.exp(torch.cumsum(g, dim=-1))  # (B, C, H, Q)
            y_off_p = torch.matmul(c_p, s_prev.transpose(-2, -1)) * decay_from_start.unsqueeze(-1)
            y_chunks = (y_diag_p + y_off_p).permute(0, 1, 3, 2, 4)
        else:
            y_chunks = y_diag_p.permute(0, 1, 3, 2, 4)

        y_flat = y_chunks.reshape(batch, num_chunks * q_len, nheads, headdim)
        return y_flat[:, :seq_len]

    def forward(self, x: Tensor) -> Tensor:
        """Apply pre-normalized causal Mamba-2 residual transformation to ``(B, L, D)``."""
        batch, seq_len, _ = x.shape
        if seq_len == 0:
            raise ValueError("CausalMamba2Block requires sequence length >= 1")

        h = self.pre_norm(x)
        proj = self.in_proj(h)
        conv_dim = self.d_inner + 2 * self.ngroups * self.d_state
        z_gate, x_bc, dt_raw = torch.split(proj, [self.d_inner, conv_dim, self.nheads], dim=-1)

        # Strictly causal left-padded depthwise 1D convolution.
        x_bc_t = x_bc.transpose(1, 2)  # (B, conv_dim, L)
        if self.d_conv > 1:
            x_bc_t = F.pad(x_bc_t, (self.d_conv - 1, 0))
        x_bc_conv = F.silu(self.conv1d(x_bc_t)).transpose(1, 2)  # (B, L, conv_dim)

        group_state_dim = self.ngroups * self.d_state
        x_ssm_flat, b_flat, c_flat = torch.split(
            x_bc_conv,
            [self.d_inner, group_state_dim, group_state_dim],
            dim=-1,
        )

        x_ssm = x_ssm_flat.view(batch, seq_len, self.nheads, self.headdim)
        b_ssm = b_flat.view(batch, seq_len, self.ngroups, self.d_state)
        c_ssm = c_flat.view(batch, seq_len, self.ngroups, self.d_state)
        dt = F.softplus(dt_raw.float() + self.dt_bias.float().view(1, 1, self.nheads))

        y_ssm = self._ssd_chunked(x_ssm, b_ssm, c_ssm, dt)
        skip = self.D_skip.float().view(1, 1, self.nheads, 1) * x_ssm.float()
        y_combined = (y_ssm + skip).reshape(batch, seq_len, self.d_inner).to(dtype=x.dtype)

        gated = self.ssm_norm(y_combined * F.silu(z_gate))
        return x + self.out_proj(gated)


class SlidingWindowAttention(nn.Module):
    """Strictly causal local Sliding-Window Multi-Head Attention with RoPE.

    Position ``i`` attends exclusively to keys ``j`` with ``0 <= i - j < window_size``.
    When ``window_size is None``, performs full causal attention (``0 <= j <= i``).
    Uses blockwise query evaluation for ``O(L * W)`` memory scaling on long sequences.
    """

    def __init__(
        self,
        d_model: int,
        num_heads: int,
        *,
        window_size: int | None = 1024,
        rope_base: float = 10000.0,
        query_block_size: int = 512,
    ) -> None:
        super().__init__()
        if d_model <= 0:
            raise ValueError(f"d_model must be positive, got {d_model}")
        if num_heads <= 0 or d_model % num_heads != 0:
            raise ValueError(f"d_model ({d_model}) must be divisible by num_heads ({num_heads})")
        head_dim = d_model // num_heads
        if head_dim % 2 != 0:
            raise ValueError(f"head_dim ({head_dim}) must be even for RoPE")
        if window_size is not None and window_size < 1:
            raise ValueError(f"window_size must be >= 1 or None, got {window_size}")
        if query_block_size < 1:
            raise ValueError(f"query_block_size must be >= 1, got {query_block_size}")

        self.d_model = d_model
        self.num_heads = num_heads
        self.head_dim = head_dim
        self.window_size = window_size
        self.scale = 1.0 / math.sqrt(head_dim)
        self.query_block_size = query_block_size

        self.q_proj = nn.Linear(d_model, d_model, bias=False)
        self.k_proj = nn.Linear(d_model, d_model, bias=False)
        self.v_proj = nn.Linear(d_model, d_model, bias=False)
        self.out_proj = nn.Linear(d_model, d_model, bias=False)
        self.rope = RotaryEmbedding(head_dim, base=rope_base)

        self._init_weights()

    def _init_weights(self) -> None:
        for proj in (self.q_proj, self.k_proj, self.v_proj, self.out_proj):
            nn.init.normal_(proj.weight, mean=0.0, std=0.02)

    def forward(self, x: Tensor) -> Tensor:
        batch, seq_len, _ = x.shape
        if seq_len == 0:
            raise ValueError("SlidingWindowAttention requires sequence length >= 1")

        q = self.q_proj(x).view(batch, seq_len, self.num_heads, self.head_dim).transpose(1, 2)
        k = self.k_proj(x).view(batch, seq_len, self.num_heads, self.head_dim).transpose(1, 2)
        v = self.v_proj(x).view(batch, seq_len, self.num_heads, self.head_dim).transpose(1, 2)

        cos, sin = self.rope.get_cos_sin(seq_len, device=x.device)
        q = self.rope.apply_rotary(q, cos, sin)
        k = self.rope.apply_rotary(k, cos, sin)

        q_f32 = q.float()
        k_f32 = k.float()
        v_f32 = v.float()

        block = self.query_block_size
        if seq_len <= block:
            out_f32 = self._attend_block(q_f32, k_f32, v_f32, q_start=0, k_start=0)
        else:
            outputs: list[Tensor] = []
            for q_start in range(0, seq_len, block):
                q_end = min(q_start + block, seq_len)
                k_start = (
                    0 if self.window_size is None else max(0, q_start - self.window_size + 1)
                )
                k_end = q_end
                q_blk = q_f32[:, :, q_start:q_end, :]
                k_blk = k_f32[:, :, k_start:k_end, :]
                v_blk = v_f32[:, :, k_start:k_end, :]
                outputs.append(
                    self._attend_block(q_blk, k_blk, v_blk, q_start=q_start, k_start=k_start)
                )
            out_f32 = torch.cat(outputs, dim=2)

        out = out_f32.to(dtype=x.dtype).transpose(1, 2).contiguous().view(
            batch, seq_len, self.d_model
        )
        return self.out_proj(out)

    def _attend_block(
        self,
        q_blk: Tensor,
        k_blk: Tensor,
        v_blk: Tensor,
        *,
        q_start: int,
        k_start: int,
    ) -> Tensor:
        q_len = q_blk.shape[2]
        k_len = k_blk.shape[2]
        q_pos = torch.arange(q_start, q_start + q_len, device=q_blk.device).unsqueeze(1)
        k_pos = torch.arange(k_start, k_start + k_len, device=q_blk.device).unsqueeze(0)
        delta = q_pos - k_pos

        mask = (
            delta >= 0
            if self.window_size is None
            else (delta >= 0) & (delta < self.window_size)
        )

        scores = torch.matmul(q_blk, k_blk.transpose(-2, -1)) * self.scale
        scores = scores.masked_fill(~mask.unsqueeze(0).unsqueeze(0), float("-inf"))
        weights = torch.softmax(scores, dim=-1)
        return torch.matmul(weights, v_blk)


class SwiGLUFeedForward(nn.Module):
    """Pointwise SwiGLU feed-forward network used inside Transformer layers."""

    def __init__(self, d_model: int, hidden_dim: int | None = None) -> None:
        super().__init__()
        if hidden_dim is None:
            raw = int(round(d_model * 8.0 / 3.0))
            hidden_dim = max(8, ((raw + 7) // 8) * 8)
        self.d_model = d_model
        self.hidden_dim = hidden_dim
        self.gate_proj = nn.Linear(d_model, hidden_dim, bias=False)
        self.up_proj = nn.Linear(d_model, hidden_dim, bias=False)
        self.down_proj = nn.Linear(hidden_dim, d_model, bias=False)
        for proj in (self.gate_proj, self.up_proj, self.down_proj):
            nn.init.normal_(proj.weight, mean=0.0, std=0.02)

    def forward(self, x: Tensor) -> Tensor:
        return self.down_proj(F.silu(self.gate_proj(x)) * self.up_proj(x))


class CausalTransformerBlock(nn.Module):
    """Pre-RMSNorm causal Transformer block with SlidingWindowAttention and SwiGLU."""

    def __init__(
        self,
        d_model: int,
        num_heads: int,
        *,
        window_size: int | None = 1024,
        ffn_hidden_dim: int | None = None,
        rope_base: float = 10000.0,
        norm_eps: float = 1e-6,
    ) -> None:
        super().__init__()
        self.attn_norm = RMSNorm(d_model, eps=norm_eps)
        self.attn = SlidingWindowAttention(
            d_model,
            num_heads,
            window_size=window_size,
            rope_base=rope_base,
        )
        self.ffn_norm = RMSNorm(d_model, eps=norm_eps)
        self.ffn = SwiGLUFeedForward(d_model, hidden_dim=ffn_hidden_dim)

    def forward(self, x: Tensor) -> Tensor:
        x = x + self.attn(self.attn_norm(x))
        x = x + self.ffn(self.ffn_norm(x))
        return x


def _parse_layer_pattern(pattern: str) -> list[str]:
    """Parse compact architecture pattern strings like ``'M4'``, ``'T1M4'``, ``'M4T1'``."""
    if not pattern:
        raise ValueError("Layer pattern must be non-empty (e.g. 'M4', 'T1M4', 'M4T1')")
    tokens: list[str] = []
    idx = 0
    length = len(pattern)
    while idx < length:
        kind = pattern[idx].upper()
        if kind not in {"M", "T"}:
            raise ValueError(
                f"Unsupported layer code '{pattern[idx]}' in pattern '{pattern}'; "
                f"expected 'M' (Mamba-2) or 'T' (Transformer/SWA)"
            )
        idx += 1
        num_start = idx
        while idx < length and pattern[idx].isdigit():
            idx += 1
        count = int(pattern[num_start:idx]) if idx > num_start else 1
        if count < 1:
            raise ValueError(f"Layer count must be >= 1 in pattern '{pattern}'")
        tokens.extend([kind] * count)
    return tokens


class StageBlockStack(nn.Module):
    """Composable causal sub-network stack ending in mandatory output ``RMSNorm``.

    Supports H-Net patterns:
    - Stage 0 ``E^0`` / ``D^0``: ``'M4'`` (4 Mamba-2 layers without MLP)
    - Stage 1 ``E^1``: ``'T1M4'`` (1 SlidingWindowAttention Transformer + 4 Mamba-2)
    - Stage 1 ``D^1``: ``'M4T1'`` (4 Mamba-2 + 1 SlidingWindowAttention Transformer)
    - Stage 2 ``M``: ``'T<k>'`` (causal Transformer backbone)
    """

    def __init__(
        self,
        d_model: int,
        pattern: str,
        *,
        num_heads: int = 8,
        window_size: int | None = 1024,
        mamba_expand: int = 2,
        mamba_d_state: int = 64,
        mamba_headdim: int = 64,
        mamba_d_conv: int = 4,
        mamba_chunk_size: int = 64,
        ffn_hidden_dim: int | None = None,
        rope_base: float = 10000.0,
        norm_eps: float = 1e-6,
    ) -> None:
        super().__init__()
        self.d_model = d_model
        self.pattern = pattern.upper()
        self.layer_kinds = _parse_layer_pattern(self.pattern)

        layers: list[nn.Module] = []
        for kind in self.layer_kinds:
            if kind == "M":
                layers.append(
                    CausalMamba2Block(
                        d_model,
                        expand=mamba_expand,
                        d_state=mamba_d_state,
                        headdim=mamba_headdim,
                        d_conv=mamba_d_conv,
                        chunk_size=mamba_chunk_size,
                        norm_eps=norm_eps,
                    )
                )
            else:
                layers.append(
                    CausalTransformerBlock(
                        d_model,
                        num_heads,
                        window_size=window_size,
                        ffn_hidden_dim=ffn_hidden_dim,
                        rope_base=rope_base,
                        norm_eps=norm_eps,
                    )
                )
        self.layers = nn.ModuleList(layers)
        self.out_norm = RMSNorm(d_model, eps=norm_eps)

    def forward(self, x: Tensor) -> Tensor:
        h = x
        for layer in self.layers:
            h = layer(h)
        return self.out_norm(h)
