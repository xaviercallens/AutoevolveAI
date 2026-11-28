# Rule 01 — VRAM Ceiling & Cloud FinOps Guardrail

## 1. Citizen Worker GPU Budget (<= 8 GB VRAM)

All federated HiveMind worker workloads (RTX 2070 / 3060 / 4060 8 GB profile) at full input length `L^0 = 8192` bytes MUST stay strictly within the certified budget:

| Component | Certified Allocation |
| :--- | :---: |
| Shared 7B backbone (`NF4`, double quantization) | `3.75 GB` |
| Local H-Net stages (`E^0, E^1, D^1, D^0`, ~280M params `bf16/fp16`) | `0.58 GB` |
| System 1 OpenLaya router + 4 cached QLoRA adapters (`r=32, alpha=64`) | `0.45 GB` |
| Mamba-2 recurrent states + 7.2x reduced Stage-2 KV-cache (`L^2 <= 1536`) | `1.15 GB` |
| `hivemind-chunk-rpc` buffers + CUDA context | `0.95 GB` |
| **Total Certified Maximum** | **`6.88 GB`** |
| Safety Margin | `1.12 GB` |
| Acceptance Test KPI Ceiling | `<= 7.20 GB` |
| `mcp-vram-telemetry` Hard Fail-Closed Limit | **`> 7.50 GiB` -> ABORT** |

## 2. Single-GPU Appendix F Distillation Ceiling (16 GB GPU)

- Modular H-Net distillation (frozen `NF4` 7B backbone ~3.8 GB + trainable `(3,3)-DC` encoder/decoder) MUST NOT exceed **`15.2 GiB`** peak VRAM.
- Every run emits a tamper-evident SHA-256 telemetry receipt via `python -m hlaya_moe.telemetry`.

## 3. Cloud FinOps & Zero-Spend Verification

- **Serverless Scale-to-Zero:** All Cloud Run coordinator manifests MUST enforce `min_replicas = 0` (`autoscaling.knative.dev/minScale: "0"`) so idle cost is strictly `$0`.
- **Automatic Spot Teardown:** Any benchmark workflow using Spot GPU instances MUST guarantee automatic immediate teardown with **`0` orphan Spot GPU instances** post-run.
- **Zero Unauthorized Remote Spend:** NEVER run SSH sessions to remote T4/cloud GPUs or trigger billable cloud provisioning during offline development and verification.

## 4. Storage & Offload Discipline

- Root partition `/` usage MUST stay minimal:
  - Cargo `build.target-dir` MUST point to `/mnt/data/xdev-cache/autoevolve_offload/hlaya_moe/cargo_target`.
  - `HiveLean-2026` Parquet datasets MUST be written under `/mnt/data/xdev-cache/autoevolve_offload/hlaya_moe/datasets/`.
  - Benchmark receipts and telemetry archives MUST be written under `/mnt/data/xdev-cache/autoevolve_offload/hlaya_moe/benchmarks/`.
