# Workflow 2 — Distill H-Net `(3,3)-DC` Adapter (`wf2-distill-hnet-adapter`)

## Objective

Implement, verify causality, and distill the byte-level two-stage H-Net `(3,3)-DC` dynamic chunking architecture (`D^0=1024 -> D^1=1536 -> D^2=3584`) on a single 16 GB GPU budget (`<= 15.2 GiB` peak).

## Stages

1. **Architecture Assembly (`python/hlaya_moe/hnet/`)**
   - Byte embedding (256 UTF-8 entries, `D^0=1024`, `L^0=8192`).
   - Stage 0 (`E^0`/`D^0`): 4 causal Mamba-2 layers (no MLP, zero KV-cache).
   - `DC^0` (`N^0=3`): `CosineBoundaryRouter` (fp32 cosine norm, `p_1=1.0`, `b_t=1[p_t>=0.5]`), direct `Downsampler` + trainable `PadExpand`, `CausalEMASmoother`, `STEUpsampler`, mandatory `RMSNorm` + near-zero `W_res` (`std=1e-3`).
   - Stage 1 (`E^1`/`D^1`): `T1M4` encoder / `M4T1` decoder (`SWA=1024`, `D^1=1536`).
   - `DC^1` (`N^1=3`): macro-chunk extraction (`L^2 ≈ 1130`, `D^2=3584`).
   - `RatioLoss` (`alpha=0.03`) and muP stage learning rates (`2.0x / 1.5x / 1.0x`).
2. **Strict Causality & Mutation Verification**
   - Run `pytest python/tests/test_hnet_causality.py` across 500 random `Hypothesis` sequences asserting zero prefix leakage and zero upper-triangular Jacobian (`d(out_t)/d(in_{t'}) == 0` for `t' > t`).
   - Verify non-zero STE gradients into `W_q`, `W_k` and stabilized compression in `[6.5, 8.0]` bytes/chunk on Lean 4 byte streams.
3. **Appendix F Modular Distillation (`python/hlaya_moe/distill/appendix_f.py`)**
   - Frozen `NF4` 7B backbone (`~3.8 GB` VRAM).
   - Stage 2A warmup: `L_BCE` boundary alignment + `0.02 * L_MSE` causally 1-step shifted hidden alignment.
   - Stage 2B end-to-end release: decay `L_BCE` into `L_AR + 0.03 * (L_ratio^0 + L_ratio^1)`.
4. **VRAM Telemetry Gate**
   - Verify peak memory `<= 15.2 GiB` with SHA-256 receipt via `python -m hlaya_moe.telemetry`.
