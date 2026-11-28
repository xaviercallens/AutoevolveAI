---
name: hlaya-moe-sprint-loop
description: Executes and monitors the 4-Sprint H-Laya-MoE autonomous implementation workflow and convergence loop (Rust AST/nanoda/FP8-RPC crates, HiveLean-2026 dataset, PyTorch H-Net (3,3)-DC + Appendix F distillation, OpenLaya/DeepSeek orchestrator, 4 QLoRA MoEs <=8 GB VRAM + DiLoCo INT8, and StrongGravity Tri-Axial Gate) using Gemini 4 Carbon/Neon/Hydrogen tiering.
---

# H-Laya-MoE Autonomous Sprint Loop (`hlaya-moe-sprint-loop`)

Drives continuous, evidence-gated implementation of [`docs/specs/H_LAYA_MOE_ARCHITECTURE_SPEC.md`](../../../docs/specs/H_LAYA_MOE_ARCHITECTURE_SPEC.md) inside `/home/xavkal/xdev/AutoevolveAI/sub_projects/hivemind-hlaya-moe/` with build/dataset offload on `/mnt/data/xdev-cache/autoevolve_offload/hlaya_moe/`.

## 1. Durable Anchors

- **Workflow Loop Script:** [`hlaya_moe_sprint_loop_workflow.py`](../../workflows/hlaya_moe_sprint_loop_workflow.py)
- **GPU T4 Remote `agy` Dispatcher:** [`t4_agy_dispatcher.py`](../../workflows/t4_agy_dispatcher.py) (coordinates NVIDIA Tesla T4 16 GB VRAM sessions on `socreateai-agora-hermes-node1` via `scripts/shared_gpu_lease/gpu_lease.py`)
- **8-Slice Backlog (Sprints 1–4):** [`hlaya_moe_backlog.json`](../../autonomy/hlaya_moe_backlog.json)
- **Execution Receipts:** `.agents/autonomy/hlaya_moe_runs.jsonl`
- **Tracked Goal:** `GOAL-HLAYA-MOE-ARCHITECTURE` in [`goals.json`](../../autonomy/goals.json)

## 2. Running the Sprint Loop

Run 2 slices (one complete Sprint) per wave via `run_workflow`:
- `ScriptPath`: `/home/xavkal/xdev/AutoevolveAI/.agents/workflows/hlaya_moe_sprint_loop_workflow.py`
- `Args`: `{"max_slices": 2}` (or `{"max_slices": 2, "sprint": 1}` to pin a specific sprint)
- **Overnight Daemon Schedule (`hlaya-moe-nightly-loop`):** `25 23,0,1,3,4,6 * * *` (local overnight window `23:25–06:25`, skipping `02:00` REM Dream and `05:00` Master Continual Retraining, and halting once all 8 slices pass & Gemini 4 Carbon approves Sprint 4).

Each slice executes:
1. **Flash-Lite** backlog sensor → picks next pending slice.
2. **Gemini 4 Neon (XHigh)** (`model="inherit"`) → cleanroom Rust/Python/Lean 4 implementation.
3. **Parallel Verification:** **Hydrogen XHigh** (`cargo test --workspace`, `pytest`, `Hypothesis`, `ruff`) + **Flash-Lite** (`hlaya-ast-guard` zero-stub check, `/mnt/data` offload hygiene, FinOps invariants). Attempt-1 failures repair in Neon XHigh; persistent failures escalate to **Gemini 4 Carbon (High)**.
4. **Gemini 4 Carbon (High)** Sprint convergence audit at every Sprint boundary (`HLAYA-S1-02`, `S2-02`, `S3-02`, `S4-02`).
5. **Hydrogen High** receipt persistence (`hlaya_moe_backlog.json`, `hlaya_moe_runs.jsonl`, `goals.json`).

## 3. Non-Negotiable Guardrails

- **Lease-Safe GPU T4 `agy` Delegation:** For Sprints 2–4 CUDA VRAM verification (`<= 15.2 GB` distillation / `<= 7.2 GB` worker QLoRA), dispatch a remote `agy` session on `socreateai-agora-hermes-node1` (`nvidia-tesla-t4`) strictly via [`t4_agy_dispatcher.py`](../../workflows/t4_agy_dispatcher.py), acquiring `/mnt/disks/disk-socrateai-local-1/gpu_lease/t4.lock` via `gpu_lease.py`, never killing active GPU processes, and gracefully falling back to deterministic CPU profiling if VRAM/lease is busy.
- `ZERO` live new cloud GPU spend, `min_replicas = 0`, `0` orphan Spot GPUs.
- All Rust `target-dir` and Parquet datasets strictly under `/mnt/data/xdev-cache/autoevolve_offload/hlaya_moe/`.
- Zero stubs (`sorry`, `admit`, `axiom`, `native_decide`, `unsafe`, `partial def`, bare `pass`, `TODO`, `unimplemented!()`).
