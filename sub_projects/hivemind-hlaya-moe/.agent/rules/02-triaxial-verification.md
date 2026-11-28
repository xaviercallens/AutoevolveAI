# Rule 02 — StrongGravity Tri-Axial Verification Protocol

No branch may be merged into the final H-Net Smoothing Module, no formal proof accepted, and no PR approved unless it passes **all three deterministic verification gates**:

## Gate 1 — Syntactic Integrity & Dual Independent Kernel (Anti-Cheat)

1. **`hlaya-ast-guard` (`< 5 ms`):** 0 violations across Python, Rust, and Lean 4 (`sorry`, `admit`, `axiom`, `native_decide`, `unsafe`, `partial def`, `implemented_by`, `extern`, bare `pass`, `TODO`, `FIXME`, `unimplemented!()`, `todo!()`, `NotImplementedError`, and no redefinition of `InterfaceStub` types).
2. **`Lean 4.34+` + `leanprover/comparator` (`hlaya-nanoda-bridge`):**
   - Exact SHA-256 identity between the verified declaration header and the frozen `InterfaceStub`.
   - Axiom closure strictly restricted to the standard mathematical allowlist:
     `#print axioms ⊆ {propext, Quot.sound, Classical.choice}`.
3. **Independent Offline Rust Kernel (`nanoda`):**
   - Offline verification of the exported proof artifact (`.export` / `.olean`) without network access, emitting a SHA-256 signed verification certificate.

## Gate 2 — Bidirectional Semantic Fidelity (Anti-"Lost in Translation")

- Managed by **`MoE-Pool-C` (Semantic Back-Translator)** operating blind to the original user prompt.
- Extracts the formal hypothesis graph `H_lean` from compiled Lean code and compares it against the source specification `H_source`.
- Flags silent hypothesis strengthening (e.g., Sobolev regularity raised from `m+4` to `m+5`, altered Hölder exponents, or postulated external structures such as `PhysicalFields`) with verdict `[REJECT_SEMANTIC_DRIFT]` and feeds a structured counterexample back to System 2 (`DeepSeek Reasoning`).
- Required KPI: **>= 95% recall** on Type I semantic-drift traps.

## Gate 3 — Physical Admissibility & Effective Constructibility (Anti-Vacuity)

- Managed by **`MoE-Pool-D` (Physical & Numerical Falsifier)**.
- Rejects tautological residual forcing definitions (e.g., `f := ∂_t u + (u·∇)u + ∇p - νΔu`) with verdict `[REJECT_PHYSICAL_VACUITY]`.
- Inspects non-constructive asymptotic filters (`Filter.atTop`) and extracts or bounds the effective validity threshold `X_0`, blocking regimes that collapse below continuum validity (`< 0.7 nm`) or require unphysical constants (`> 10^25`).
- Required KPI: **100% detection** on Type II physical-vacuity traps.
