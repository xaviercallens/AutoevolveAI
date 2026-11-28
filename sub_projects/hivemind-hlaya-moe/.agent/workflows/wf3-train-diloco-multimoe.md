# Workflow 3 — Train Federated DiLoCo Multi-MoE (`wf3-train-diloco-multimoe`)

## Objective

Couple System 1 `OpenLaya` latent routing, System 2 `DeepSeek Reasoning` typed DAG decomposition, 4 specialized QLoRA MoE pools (`<= 8 GB` worker VRAM), FP8 `HiveChunkPacket` WAN transport, and `DiLoCo-QLoRA` INT8 outer synchronization.

## Stages

1. **System 1 / System 2 Orchestrator (`python/hlaya_moe/orchestrator/`)**
   - `OpenLaya` non-autoregressive router (`< 35 ms` p99 latency):
     - Laminar mode (`p_t^(1) > 0.85`): single MoE expert (`N_eff ≈ 7-9`).
     - Deep Think bifurcation (`0.50 <= p_t^(1) <= 0.68`): locally drop `N^1: 3 -> 2` and expand `K=3..4` latent MCTS branches using PUCT + StrongGravity verifier rewards.
   - `DeepSeekDAGPlanner`: outputs acyclic typed JSON DAG with immutable Lean 4 `InterfaceStub` + SHA-256 per node.
2. **4 Federated QLoRA MoE Pools (`r=32, alpha=64`)**
   - `MoE-Pool-A` (Formal Architect)
   - `MoE-Pool-B` (Tactician & Rust Solver)
   - `MoE-Pool-C` (Semantic Back-Translator)
   - `MoE-Pool-D` (Physical & Numerical Falsifier)
3. **Binary WAN Transport (`hivemind-chunk-rpc`)**
   - Transmit only selected macro-chunks (`b_t^(0)=1 && b_t^(1)=1`) quantized to `FP8 (E4M3)` + `FP16 P_k` with SHA-256 integrity.
   - Verify `>= 80%` WAN byte reduction vs token-level serialization (`cargo test -p hivemind-chunk-rpc`).
4. **DiLoCo-QLoRA Outer Loop & Worker VRAM Gate**
   - Inner local loop `H = 500` steps; outer loop `INT8` symmetric pseudo-gradients + Nesterov momentum (`mu = 0.9`, `lr_outer = 0.7`) with SHA-256 BOINC-compatible compute receipts.
   - Assert worker peak `<= 7.2 GB` (certified `6.88 GB`, hard limit `7.5 GiB`) at `L^0 = 8192` via `pytest python/tests/test_worker_vram_ceiling.py`.
