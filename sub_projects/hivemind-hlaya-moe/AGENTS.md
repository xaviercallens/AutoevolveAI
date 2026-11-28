# H-Laya-MoE — Global Multi-Agent Contract & MCP Topology (`AGENTS.md`)

> **Canonical Specification:** `../../docs/specs/H_LAYA_MOE_ARCHITECTURE_SPEC.md` (v1.0)
> **Build & Dataset Offload Root:** `/mnt/data/xdev-cache/autoevolve_offload/hlaya_moe/`

## 1. Mission & Engineering Paradigm

`hivemind-hlaya-moe` implements the end-to-end **H-Laya-MoE** architecture:
1. **Byte-Level Two-Stage Dynamic Chunking (`(3,3)-DC` H-Net, `arXiv:2507.07955`):** Eliminates BPE tokenizer fragility on Lean 4, Rust, Python, and LaTeX while compressing sequences by ~7.2x before WAN routing.
2. **Latent-Space System 1 / System 2 Orchestration:** Couples a fast non-autoregressive System 1 router (`OpenLaya`, `< 35 ms`, laminar routing vs. bifurcation Deep Think MCTS) with a System 2 `DeepSeek Reasoning` typed JSON DAG planner across 4 federated QLoRA MoE pools (`MoE-Pool-A`..`D`).
3. **StrongGravity Tri-Axial Verification Gate:** Combines decoupled interface/proof compilation + dual independent kernel checking (`Lean 4.34+` + `leanprover/comparator` + offline Rust `nanoda`) with semantic back-translation (`MoE-Pool-C`) and physical/dimensional falsification (`MoE-Pool-D`).
4. **Citizen-GPU & Scale-to-Zero FinOps Discipline:** Worker inference/training strictly under **8 GB VRAM** (certified **6.88 GB**, hard fail-closed at **7.5 GiB**), single-GPU Appendix F distillation under **15.2 GiB** (16 GB GPU), serverless `min_replicas = 0`, and `0` orphan Spot GPUs.

## 2. Antigravity Intelligence Tier Routing

| Tier | Model Role | Owned Responsibilities |
| :--- | :--- | :--- |
| **Gemini 4 Carbon** | Principal Architect & Formal Auditor | Architecture invariants, Lean 4 formal proofs, Sprint convergence & tri-axial epistemic audits |
| **Gemini 4 Neon** | Lead Systems & ML Engineer | Rust crates (`hlaya-ast-guard`, `hlaya-nanoda-bridge`, `hivemind-chunk-rpc`), PyTorch H-Net, OpenLaya, MoE/DiLoCo |
| **Gemini 4 Hydrogen** | Verification & Curation Engineer | Unit/property-based tests (`Hypothesis`), `HiveLean-2026` curation, FinOps & scale-to-zero verification |

## 3. Repository Layout

```text
hivemind-hlaya-moe/
├── AGENTS.md                                # This global agent contract
├── Cargo.toml                               # Pure stdlib zero-network Rust workspace
├── .cargo/config.toml                       # Offloads target-dir to /mnt/data/.../cargo_target
├── .agent/
│   ├── rules/
│   │   ├── 00-epistemic-zero-stub.md        # Strict zero-stub AST guardrail (Python, Rust, Lean 4)
│   │   ├── 01-vram-and-cloud-finops.md      # 8 GB VRAM worker ceiling, min_replicas=0, Spot teardown
│   │   └── 02-triaxial-verification.md      # Mandatory 3-gate StrongGravity verification protocol
│   └── workflows/
│       ├── wf1-curate-hivelean.md           # Phase 1: FLT extraction + Navier-Stokes Trap Suite
│       ├── wf2-distill-hnet-adapter.md      # Phase 2: Mamba-2 + (3,3)-DC + Appendix F distillation
│       ├── wf3-train-diloco-multimoe.md     # Phase 3: OpenLaya + 4 QLoRA MoEs + DiLoCo INT8
│       └── wf4-run-triaxial-benchmark.md    # Phase 4: End-to-end tri-axial benchmark & FinOps
├── crates/
│   ├── hlaya-ast-guard/                     # Sub-5ms anti-stub scanner & `curateur-flt` extractor
│   ├── hlaya-nanoda-bridge/                 # Offline nanoda kernel & InterfaceStub SHA-256 comparator
│   └── hivemind-chunk-rpc/                  # FP8 (E4M3) + FP16 P_k binary HiveChunkPacket codec
├── python/                                  # H-Net, Appendix F, OpenLaya, MoE pools, StrongGravity
└── lean/                                    # Decoupled HiveLeanInterfaces/ & HiveLeanProofs/
```

## 4. Required MCP Servers & Deterministic Guardrails

| MCP Server | Binary / Command | Role in Autonomous Loop | Deterministic Guardrail |
| :--- | :--- | :--- | :--- |
| `mcp-lean4-repl` | `lake env repl` | Incremental in-memory Lean 4 tactic checking without reloading Mathlib | Hard `15 s` timeout per lemma; immediate rejection of non-terminal tactics |
| `mcp-nanoda-verifier` | `cargo run --release -p hlaya-nanoda-bridge` | Offline double-verification of exported Lean artifacts via independent Rust `nanoda` kernel & `comparator` | Network-isolated offline execution; exact SHA-256 equality with target `InterfaceStub`; standard axioms only |
| `mcp-ast-antistub` | `cargo run --release -p hlaya-ast-guard` | Static lexical/AST analysis before any commit across Python, Rust, and Lean 4 | `< 5 ms` scan; blocks `sorry`, `admit`, `axiom`, `native_decide`, `unsafe`, `partial def`, `implemented_by`, `extern`, bare `pass`, `TODO`, `FIXME`, `unimplemented!()`, `todo!()`, `NotImplementedError` |
| `mcp-vram-telemetry` | `uv run python -m hlaya_moe.telemetry` | CUDA/RSS memory profiling and SHA-256 cryptographic receipt logging | Hard fail if `max_memory_allocated > 7.5 GiB` (worker) or `> 15.2 GiB` (16 GB distillation) |

## 5. Non-Negotiable Operational Rules

All agents MUST obey `.agent/rules/00-epistemic-zero-stub.md`, `.agent/rules/01-vram-and-cloud-finops.md`, and `.agent/rules/02-triaxial-verification.md`:
- **Zero Stubs:** Never emit placeholders, incomplete proofs, or unverified axioms.
- **Offline & Disk Hygiene:** Keep Rust crates pure stdlib with zero crates.io fetches; direct all build artifacts, Parquet datasets, and benchmark receipts under `/mnt/data/xdev-cache/autoevolve_offload/hlaya_moe/`.
- **Zero Live Cloud Spend / Zero T4 SSH:** Never invoke remote T4 SSH sessions or spin up billable cloud GPU instances in automated tests.
- **Immutable Interfaces:** Never weaken or alter a frozen `InterfaceStub` to make a proof pass.
