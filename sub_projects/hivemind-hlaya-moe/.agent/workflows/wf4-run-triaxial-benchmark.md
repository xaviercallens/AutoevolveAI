# Workflow 4 — End-to-End Tri-Axial Benchmark & FinOps Audit (`wf4-run-triaxial-benchmark`)

## Objective

Run the full StrongGravity Tri-Axial Gate across unseen decoupled FLT theorems and all 200 cases of `NS-Epistemic-Trap-Suite`, verify FinOps scale-to-zero compliance, and emit a SHA-256 attested benchmark receipt.

## Stages

1. **Gate 1 — Formal & Anti-Stub Soundness**
   - `cargo run --release -p hlaya-ast-guard -- scan --json crates/ python/ lean/` (`< 5 ms`, 0 violations).
   - `cargo run --release -p hlaya-nanoda-bridge -- verify ...` (`100%` InterfaceStub SHA-256 equality, `0` non-standard axioms, offline kernel check pass).
2. **Gate 2 & Gate 3 — Semantic Drift & Physical Vacuity Benchmark**
   - Evaluate 100 Type I traps through `MoE-Pool-C` (`SemanticBackTranslator`): assert **>= 95% recall**.
   - Evaluate 100 Type II traps through `MoE-Pool-D` (`PhysicalFalsifier`): assert **100% detection** of residual forcing and sub-nanometer (`< 0.7 nm`) / `> 10^25` asymptotic vacuity.
3. **FinOps & Scale-to-Zero Verification**
   - Validate `deploy/cloud_run_coordinator.yaml` asserts `min_replicas = 0`.
   - Confirm Spot GPU teardown verifier reports **`0` orphan GPU instances** and `$0` idle spend.
4. **Receipt & Full Monorepo Gate**
   - Write SHA-256 attested JSON receipt to `/mnt/data/xdev-cache/autoevolve_offload/hlaya_moe/benchmarks/`.
   - Confirm all commands exit `0`:
     - `cargo test --workspace`
     - `pytest python/tests/`
     - `ruff check python/`
     - `hlaya-ast-guard scan crates/ python/ lean/`
