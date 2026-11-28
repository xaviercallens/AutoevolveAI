# Rule 00 — Epistemic Zero-Stub Guardrail

## Mandatory Policy

Every Python (`.py`), Rust (`.rs`), and Lean 4 (`.lean`) source file in `hivemind-hlaya-moe` MUST pass `hlaya-ast-guard` with **0 violations** in **< 5 ms** before any task completion, commit, or PR merge.

## Strictly Forbidden Constructs

| Language | Forbidden Tokens / Patterns | Reason |
| :--- | :--- | :--- |
| **Lean 4** | `sorry`, `admit`, `axiom`, `native_decide`, `unsafe`, `partial def`, `implemented_by`, `extern` | Unsound proofs, unverified trusted kernel extensions, or non-terminating definitions |
| **Rust** | `unsafe`, `extern`, `unimplemented!()`, `todo!()` | Memory-unsafety escape hatches, FFI bypasses, or unfinished stubs |
| **Python** | Bare `pass` block bodies (functions, methods, classes, exception handlers), `NotImplementedError` | Placeholder stubs and silent error swallowing |
| **All Languages** | `TODO`, `FIXME` markers in comments or code | Deferred or incomplete implementation |

## Interface Immutability

- Proof files under `lean/HiveLeanProofs/` MUST NOT redefine types, structures, or theorem signatures declared in `lean/HiveLeanInterfaces/`.
- Every extracted FLT training unit from `hlaya-ast-guard curateur-flt` MUST be self-contained (`<= 8192` UTF-8 bytes), pruned of redundant `rw` chains and unused `have` bindings, and verified clean by `hlaya-ast-guard`.

## Enforcement Command

```bash
cargo run --release -p hlaya-ast-guard -- scan --json crates/ python/ lean/
```

Any non-zero exit code is a hard block.
