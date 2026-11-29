"""Two-Stage Byte-Level H-Net (3,3)-DC Model Architecture (Spec Section 3).

Assembles the full hierarchical byte-level dynamic chunking architecture:
- Input: UTF-8 byte embedding table (256 entries -> ``D^0``)
- Stage 0 (``E^0`` / ``D^0``): 4 causal Mamba-2 layers (no MLP, zero KV-cache) + ``RMSNorm``
- ``DC^0`` (``N^0 = 3``): ``CosineBoundaryRouter``, ``DirectDownsampler`` + ``PadExpand``
  (``D^0 -> D^1``), ``CausalEMASmoother``, ``STEUpsampler``, ``RMSNorm`` + near-zero ``W_res``
- Stage 1 (``E^1`` / ``D^1``): Hybrid ``T1M4`` encoder / ``M4T1`` decoder with
  ``SlidingWindowAttention`` (``SWA = 1024``) + ``RMSNorm``
- ``DC^1`` (``N^1 = 3``): Macro-chunk extraction (``D^1 -> D^2``)
- Stage 2 Backbone ``M``: Causal Transformer (or external pluggable 7B backbone) + ``RMSNorm``
- Loss: ``L_total = L_AR + 0.03 * (L_ratio^0 + L_ratio^1)``
- muP LR groups: ``stage_0 = 2.0x``, ``stage_1 = 1.5x``, ``main = 1.0x``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import torch
import torch.nn as nn
import torch.nn.functional as F
from torch import Tensor

from hlaya_moe.hnet.blocks import RMSNorm, StageBlockStack
from hlaya_moe.hnet.dynamic_chunking import (
    DEFAULT_RATIO_LOSS_ALPHA,
    DEFAULT_TARGET_RATIO,
    DEFAULT_W_RES_INIT_STD,
    DynamicChunkingStage,
)

BYTE_VOCAB_SIZE: int = 256
SPEC_D0: int = 1024
SPEC_D1: int = 1536
SPEC_D2: int = 3584
SPEC_MAX_SEQ_LEN: int = 8192
SPEC_SWA_WINDOW: int = 1024

MUP_LR_STAGE_0: float = 2.0
MUP_LR_STAGE_1: float = 1.5
MUP_LR_MAIN: float = 1.0


@dataclass(frozen=True)
class HNetConfig:
    """Configuration for ``HNetTwoStageDC`` supporting full spec and compact modes."""

    vocab_size: int = BYTE_VOCAB_SIZE
    d0: int = SPEC_D0
    d1: int = SPEC_D1
    d2: int = SPEC_D2
    max_seq_len: int = SPEC_MAX_SEQ_LEN

    stage0_pattern: str = "M4"
    stage1_encoder_pattern: str = "T1M4"
    stage1_decoder_pattern: str = "M4T1"
    stage2_layers: int = 2

    swa_window_size: int = SPEC_SWA_WINDOW
    stage1_num_heads: int = 12
    stage2_num_heads: int = 28

    mamba_expand: int = 2
    mamba_d_state: int = 64
    mamba_headdim: int = 64
    mamba_d_conv: int = 4
    mamba_chunk_size: int = 64

    target_ratio_0: float = DEFAULT_TARGET_RATIO
    target_ratio_1: float = DEFAULT_TARGET_RATIO
    ratio_loss_alpha: float = DEFAULT_RATIO_LOSS_ALPHA
    w_res_init_std: float = DEFAULT_W_RES_INIT_STD

    use_distill_adapter: bool = False
    rope_base: float = 10000.0
    norm_eps: float = 1e-6

    def __post_init__(self) -> None:
        if self.vocab_size <= 0:
            raise ValueError(f"vocab_size must be positive, got {self.vocab_size}")
        if not (0 < self.d0 <= self.d1 <= self.d2):
            raise ValueError(
                f"Expected 0 < d0 <= d1 <= d2, got ({self.d0}, {self.d1}, {self.d2})"
            )
        if self.target_ratio_0 <= 1.0 or self.target_ratio_1 <= 1.0:
            raise ValueError(
                f"Target ratios must exceed 1.0, got ({self.target_ratio_0}, {self.target_ratio_1})"
            )
        if self.ratio_loss_alpha < 0.0:
            raise ValueError(f"ratio_loss_alpha must be >= 0.0, got {self.ratio_loss_alpha}")
        if self.stage1_num_heads <= 0 or self.d1 % self.stage1_num_heads != 0:
            raise ValueError(
                f"d1 ({self.d1}) must be divisible by stage1_num_heads ({self.stage1_num_heads})"
            )
        if self.stage2_num_heads <= 0 or self.d2 % self.stage2_num_heads != 0:
            raise ValueError(
                f"d2 ({self.d2}) must be divisible by stage2_num_heads ({self.stage2_num_heads})"
            )
        if self.stage2_layers < 0:
            raise ValueError(f"stage2_layers must be >= 0, got {self.stage2_layers}")

    @classmethod
    def full_spec(cls, *, stage2_layers: int = 2) -> HNetConfig:
        """Return the canonical Spec Section 3.1 configuration (D0=1024, D1=1536, D2=3584)."""
        return cls(stage2_layers=stage2_layers)

    @classmethod
    def compact(
        cls,
        *,
        d0: int = 32,
        d1: int = 48,
        d2: int = 64,
        stage0_pattern: str = "M2",
        stage1_encoder_pattern: str = "T1M2",
        stage1_decoder_pattern: str = "M2T1",
        stage2_layers: int = 2,
        swa_window_size: int = 16,
        stage1_num_heads: int = 4,
        stage2_num_heads: int = 4,
        mamba_d_state: int = 8,
        mamba_headdim: int = 8,
        mamba_chunk_size: int = 8,
        max_seq_len: int = 512,
        target_ratio_0: float = DEFAULT_TARGET_RATIO,
        target_ratio_1: float = DEFAULT_TARGET_RATIO,
        ratio_loss_alpha: float = DEFAULT_RATIO_LOSS_ALPHA,
    ) -> HNetConfig:
        """Return a fast compact configuration preserving exact (3,3)-DC & T1M4/M4T1 semantics."""
        return cls(
            d0=d0,
            d1=d1,
            d2=d2,
            max_seq_len=max_seq_len,
            stage0_pattern=stage0_pattern,
            stage1_encoder_pattern=stage1_encoder_pattern,
            stage1_decoder_pattern=stage1_decoder_pattern,
            stage2_layers=stage2_layers,
            swa_window_size=swa_window_size,
            stage1_num_heads=stage1_num_heads,
            stage2_num_heads=stage2_num_heads,
            mamba_expand=2,
            mamba_d_state=mamba_d_state,
            mamba_headdim=mamba_headdim,
            mamba_d_conv=4,
            mamba_chunk_size=mamba_chunk_size,
            target_ratio_0=target_ratio_0,
            target_ratio_1=target_ratio_1,
            ratio_loss_alpha=ratio_loss_alpha,
        )


@dataclass(frozen=True)
class HNetForwardOutput:
    """Structured telemetry and predictions returned by ``HNetTwoStageDC.forward``."""

    logits: Tensor
    hidden_states: Tensor
    stage0_probs: Tensor
    stage0_boundaries: Tensor
    stage1_probs: Tensor
    stage1_boundaries: Tensor
    stage1_mask: Tensor
    stage2_macro_chunks: Tensor
    stage2_mask: Tensor
    stage2_boundary_probs: Tensor
    stage0_lengths: Tensor
    stage1_lengths: Tensor
    ratio_loss_0: Tensor
    ratio_loss_1: Tensor
    ratio_loss: Tensor
    ar_loss: Tensor | None = None
    total_loss: Tensor | None = None

    @property
    def stage0_compression_ratio(self) -> float:
        """Average bytes per Stage-1 chunk (``L^0 / mean(L^1)``)."""
        seq_len = float(self.logits.shape[1])
        mean_l1 = float(self.stage0_lengths.float().mean().item())
        return seq_len / max(mean_l1, 1.0)

    @property
    def stage1_compression_ratio(self) -> float:
        """Average Stage-1 chunks per Stage-2 macro-chunk (``mean(L^1) / mean(L^2)``)."""
        mean_l1 = float(self.stage0_lengths.float().mean().item())
        mean_l2 = float(self.stage1_lengths.float().mean().item())
        return mean_l1 / max(mean_l2, 1.0)

    @property
    def effective_compression_ratio(self) -> float:
        """End-to-end bytes per Stage-2 macro-chunk (``L^0 / mean(L^2)``)."""
        seq_len = float(self.logits.shape[1])
        mean_l2 = float(self.stage1_lengths.float().mean().item())
        return seq_len / max(mean_l2, 1.0)


class _DistillInterfaceAdapter(nn.Module):
    """Lightweight residual MLP adapter for frozen-backbone Appendix F distillation."""

    def __init__(self, d_model: int, norm_eps: float = 1e-6) -> None:
        super().__init__()
        self.norm = RMSNorm(d_model, eps=norm_eps)
        self.up = nn.Linear(d_model, d_model, bias=False)
        self.down = nn.Linear(d_model, d_model, bias=False)
        nn.init.normal_(self.up.weight, mean=0.0, std=0.02)
        nn.init.normal_(self.down.weight, mean=0.0, std=1e-3)

    def forward(self, x: Tensor) -> Tensor:
        return x + self.down(F.silu(self.up(self.norm(x))))


class HNetTwoStageDC(nn.Module):
    """Byte-level two-stage H-Net ``(3,3)-DC`` model (Spec Section 3.1 & 3.2)."""

    def __init__(
        self,
        config: HNetConfig | None = None,
        *,
        external_backbone: nn.Module | None = None,
    ) -> None:
        super().__init__()
        self.config = config if config is not None else HNetConfig.full_spec()
        cfg = self.config

        # Byte-level UTF-8 embedding (256 entries -> D^0).
        self.byte_embedding = nn.Embedding(cfg.vocab_size, cfg.d0)
        nn.init.normal_(self.byte_embedding.weight, mean=0.0, std=0.02)

        # Stage 0 local edge (Mamba-2 without MLP, zero KV-cache) + mandatory RMSNorm.
        self.encoder_0 = StageBlockStack(
            cfg.d0,
            cfg.stage0_pattern,
            mamba_expand=cfg.mamba_expand,
            mamba_d_state=cfg.mamba_d_state,
            mamba_headdim=cfg.mamba_headdim,
            mamba_d_conv=cfg.mamba_d_conv,
            mamba_chunk_size=cfg.mamba_chunk_size,
            norm_eps=cfg.norm_eps,
        )
        self.dc_0 = DynamicChunkingStage(
            cfg.d0,
            cfg.d1,
            target_ratio=cfg.target_ratio_0,
            ratio_loss_alpha=cfg.ratio_loss_alpha,
            w_res_init_std=cfg.w_res_init_std,
            norm_eps=cfg.norm_eps,
        )

        # Stage 1 local edge (T1M4 encoder / M4T1 decoder with SWA) + mandatory RMSNorm.
        self.encoder_1 = StageBlockStack(
            cfg.d1,
            cfg.stage1_encoder_pattern,
            num_heads=cfg.stage1_num_heads,
            window_size=cfg.swa_window_size,
            mamba_expand=cfg.mamba_expand,
            mamba_d_state=cfg.mamba_d_state,
            mamba_headdim=cfg.mamba_headdim,
            mamba_d_conv=cfg.mamba_d_conv,
            mamba_chunk_size=cfg.mamba_chunk_size,
            rope_base=cfg.rope_base,
            norm_eps=cfg.norm_eps,
        )
        self.dc_1 = DynamicChunkingStage(
            cfg.d1,
            cfg.d2,
            target_ratio=cfg.target_ratio_1,
            ratio_loss_alpha=cfg.ratio_loss_alpha,
            w_res_init_std=cfg.w_res_init_std,
            norm_eps=cfg.norm_eps,
        )

        # Stage 2 main backbone M (built-in causal Transformer or plugged 7B backbone).
        self.distill_in_adapter: nn.Module | None
        self.distill_out_adapter: nn.Module | None
        if cfg.use_distill_adapter:
            self.distill_in_adapter = _DistillInterfaceAdapter(cfg.d2, norm_eps=cfg.norm_eps)
            self.distill_out_adapter = _DistillInterfaceAdapter(cfg.d2, norm_eps=cfg.norm_eps)
        else:
            self.distill_in_adapter = None
            self.distill_out_adapter = None

        if external_backbone is not None:
            self.main_backbone: nn.Module = external_backbone
            self.main_out_norm = RMSNorm(cfg.d2, eps=cfg.norm_eps)
        elif cfg.stage2_layers > 0:
            self.main_backbone = StageBlockStack(
                cfg.d2,
                f"T{cfg.stage2_layers}",
                num_heads=cfg.stage2_num_heads,
                window_size=None,
                rope_base=cfg.rope_base,
                norm_eps=cfg.norm_eps,
            )
            self.main_out_norm = RMSNorm(cfg.d2, eps=cfg.norm_eps)
        else:
            self.main_backbone = nn.Identity()
            self.main_out_norm = RMSNorm(cfg.d2, eps=cfg.norm_eps)

        self.decoder_1 = StageBlockStack(
            cfg.d1,
            cfg.stage1_decoder_pattern,
            num_heads=cfg.stage1_num_heads,
            window_size=cfg.swa_window_size,
            mamba_expand=cfg.mamba_expand,
            mamba_d_state=cfg.mamba_d_state,
            mamba_headdim=cfg.mamba_headdim,
            mamba_d_conv=cfg.mamba_d_conv,
            mamba_chunk_size=cfg.mamba_chunk_size,
            rope_base=cfg.rope_base,
            norm_eps=cfg.norm_eps,
        )
        self.decoder_0 = StageBlockStack(
            cfg.d0,
            cfg.stage0_pattern,
            mamba_expand=cfg.mamba_expand,
            mamba_d_state=cfg.mamba_d_state,
            mamba_headdim=cfg.mamba_headdim,
            mamba_d_conv=cfg.mamba_d_conv,
            mamba_chunk_size=cfg.mamba_chunk_size,
            norm_eps=cfg.norm_eps,
        )
        self.lm_head = nn.Linear(cfg.d0, cfg.vocab_size, bias=False)
        nn.init.normal_(self.lm_head.weight, mean=0.0, std=0.02)

    @staticmethod
    def encode_utf8(text: str, *, device: torch.device | str | None = None) -> Tensor:
        """Convert a UTF-8 string into a ``(1, L)`` byte token tensor in ``[0, 255]``."""
        raw = list(text.encode("utf-8"))
        if not raw:
            raise ValueError("Input UTF-8 text must contain at least 1 byte")
        return torch.tensor([raw], dtype=torch.long, device=device)

    def forward(
        self,
        input_bytes: Tensor | None = None,
        *,
        inputs_embeds: Tensor | None = None,
        targets: Tensor | None = None,
        compute_loss: bool = False,
    ) -> HNetForwardOutput:
        if (input_bytes is None) == (inputs_embeds is None):
            raise ValueError("Provide exactly one of `input_bytes` or `inputs_embeds`")

        if inputs_embeds is not None:
            if inputs_embeds.ndim != 3 or inputs_embeds.shape[-1] != self.config.d0:
                raise ValueError(
                    f"inputs_embeds must have shape (B, L, {self.config.d0}), "
                    f"got {tuple(inputs_embeds.shape)}"
                )
            x0 = inputs_embeds
        else:
            assert input_bytes is not None
            if input_bytes.ndim != 2:
                raise ValueError(
                    f"input_bytes must have shape (B, L), got {tuple(input_bytes.shape)}"
                )
            x0 = self.byte_embedding(input_bytes.to(dtype=torch.long))

        if x0.shape[1] == 0:
            raise ValueError("Sequence length must be >= 1")

        # 1. Stage 0 Encoder (E^0: Mamba-2 stack + RMSNorm) & Dynamic Chunking 0.
        x0_hat = self.encoder_0(x0)
        r0 = self.dc_0.route(x0_hat)
        down0 = self.dc_0.downsample(x0_hat, r0.boundary_probs, r0.boundaries)
        ratio_loss_0 = self.dc_0.compute_ratio_loss(r0.boundary_probs, r0.boundaries)

        # 2. Stage 1 Encoder (E^1: T1M4 with SWA + RMSNorm) & Dynamic Chunking 1.
        x1_hat = self.encoder_1(down0.chunks)
        x1_hat = x1_hat * down0.chunk_mask.unsqueeze(-1).to(dtype=x1_hat.dtype)
        r1 = self.dc_1.route(x1_hat, valid_mask=down0.chunk_mask)
        down1 = self.dc_1.downsample(x1_hat, r1.boundary_probs, r1.boundaries)
        ratio_loss_1 = self.dc_1.compute_ratio_loss(
            r1.boundary_probs,
            r1.boundaries,
            valid_mask=down0.chunk_mask,
        )

        # 3. Stage 2 Main Backbone M + mandatory output RMSNorm.
        x2_in = down1.chunks
        if self.distill_in_adapter is not None:
            x2_in = self.distill_in_adapter(x2_in)
        z2_raw = self.main_backbone(x2_in)
        if self.distill_out_adapter is not None:
            z2_raw = self.distill_out_adapter(z2_raw)
        z2_hat = self.main_out_norm(z2_raw)
        z2_hat = z2_hat * down1.chunk_mask.unsqueeze(-1).to(dtype=z2_hat.dtype)

        # 4. Dechunk 1 (Truncate D2->D1, Causal EMA, STE Upsampler, W_res residual) & Decoder 1.
        z1_dechunk = self.dc_1.dechunk(
            z2_hat,
            down1.selected_probs,
            r1.boundary_probs,
            r1.boundaries,
            valid_mask=down0.chunk_mask,
        )
        z1 = self.dc_1.combine_residual(z1_dechunk, x1_hat, valid_mask=down0.chunk_mask)
        z1_hat = self.decoder_1(z1)
        z1_hat = z1_hat * down0.chunk_mask.unsqueeze(-1).to(dtype=z1_hat.dtype)

        # 5. Dechunk 0 (Truncate D1->D0, Causal EMA, STE Upsampler, W_res residual) & Decoder 0.
        z0_dechunk = self.dc_0.dechunk(
            z1_hat,
            down0.selected_probs,
            r0.boundary_probs,
            r0.boundaries,
        )
        z0 = self.dc_0.combine_residual(z0_dechunk, x0_hat)
        z0_hat = self.decoder_0(z0)
        logits = self.lm_head(z0_hat)

        # 6. Combined Ratio Loss & optional Autoregressive Byte Loss.
        ratio_loss = self.config.ratio_loss_alpha * (ratio_loss_0 + ratio_loss_1)
        ar_loss: Tensor | None = None
        total_loss: Tensor | None = None

        if compute_loss or targets is not None:
            if targets is not None:
                ar_loss = F.cross_entropy(
                    logits.float().reshape(-1, self.config.vocab_size),
                    targets.to(dtype=torch.long).reshape(-1),
                )
            elif input_bytes is not None and input_bytes.shape[1] >= 2:
                ar_loss = F.cross_entropy(
                    logits[:, :-1, :].float().reshape(-1, self.config.vocab_size),
                    input_bytes[:, 1:].to(dtype=torch.long).reshape(-1),
                )
            else:
                raise ValueError(
                    "compute_loss=True requires `targets` or `input_bytes` with length >= 2"
                )
            total_loss = ar_loss + ratio_loss

        return HNetForwardOutput(
            logits=logits,
            hidden_states=z0_hat,
            stage0_probs=r0.boundary_probs,
            stage0_boundaries=r0.boundaries,
            stage1_probs=r1.boundary_probs,
            stage1_boundaries=r1.boundaries,
            stage1_mask=down0.chunk_mask,
            stage2_macro_chunks=z2_hat,
            stage2_mask=down1.chunk_mask,
            stage2_boundary_probs=down1.selected_probs,
            stage0_lengths=down0.chunk_lengths,
            stage1_lengths=down1.chunk_lengths,
            ratio_loss_0=ratio_loss_0,
            ratio_loss_1=ratio_loss_1,
            ratio_loss=ratio_loss,
            ar_loss=ar_loss,
            total_loss=total_loss,
        )

    def mup_param_groups(
        self,
        lr_base: float,
        *,
        weight_decay: float = 0.01,
    ) -> list[dict[str, Any]]:
        """Build muP stage learning-rate parameter groups (Spec Section 3.2 Eq. 6).

        Returns three disjoint groups covering every trainable parameter:
        - ``stage_0``: ``lr = 2.0 * lr_base`` (byte embedding, E^0, DC^0, D^0, lm_head)
        - ``stage_1``: ``lr = 1.5 * lr_base`` (E^1, DC^1, D^1)
        - ``main``: ``lr = 1.0 * lr_base`` (main backbone M, main_out_norm, adapters)
        """
        if lr_base <= 0.0:
            raise ValueError(f"lr_base must be positive, got {lr_base}")

        stage0_modules: tuple[nn.Module, ...] = (
            self.byte_embedding,
            self.encoder_0,
            self.dc_0,
            self.decoder_0,
            self.lm_head,
        )
        stage1_modules: tuple[nn.Module, ...] = (
            self.encoder_1,
            self.dc_1,
            self.decoder_1,
        )
        main_modules_list: list[nn.Module] = [self.main_backbone, self.main_out_norm]
        if self.distill_in_adapter is not None:
            main_modules_list.append(self.distill_in_adapter)
        if self.distill_out_adapter is not None:
            main_modules_list.append(self.distill_out_adapter)

        def _collect(modules: tuple[nn.Module, ...] | list[nn.Module]) -> list[nn.Parameter]:
            seen: set[int] = set()
            params: list[nn.Parameter] = []
            for mod in modules:
                for p in mod.parameters():
                    if p.requires_grad and id(p) not in seen:
                        seen.add(id(p))
                        params.append(p)
            return params

        s0_params = _collect(stage0_modules)
        s1_params = _collect(stage1_modules)
        main_params = _collect(main_modules_list)

        groups: list[dict[str, Any]] = [
            {
                "name": "stage_0",
                "params": s0_params,
                "lr": MUP_LR_STAGE_0 * lr_base,
                "lr_multiplier": MUP_LR_STAGE_0,
                "weight_decay": weight_decay,
            },
            {
                "name": "stage_1",
                "params": s1_params,
                "lr": MUP_LR_STAGE_1 * lr_base,
                "lr_multiplier": MUP_LR_STAGE_1,
                "weight_decay": weight_decay,
            },
            {
                "name": "main",
                "params": main_params,
                "lr": MUP_LR_MAIN * lr_base,
                "lr_multiplier": MUP_LR_MAIN,
                "weight_decay": weight_decay,
            },
        ]
        return groups

    def parameter_breakdown(self) -> dict[str, int]:
        """Count parameters per hierarchical stage for VRAM budget auditing."""

        def _count(modules: list[nn.Module]) -> int:
            return sum(p.numel() for mod in modules for p in mod.parameters())

        stage_0 = _count(
            [self.byte_embedding, self.encoder_0, self.dc_0, self.decoder_0, self.lm_head]
        )
        stage_1 = _count([self.encoder_1, self.dc_1, self.decoder_1])
        main_mods: list[nn.Module] = [self.main_backbone, self.main_out_norm]
        if self.distill_in_adapter is not None:
            main_mods.append(self.distill_in_adapter)
        if self.distill_out_adapter is not None:
            main_mods.append(self.distill_out_adapter)
        main = _count(main_mods)
        local_edge_total = stage_0 + stage_1
        return {
            "stage_0": stage_0,
            "stage_1": stage_1,
            "local_edge_total": local_edge_total,
            "main": main,
            "total": local_edge_total + main,
        }
