# Workflow 1 — Curate `HiveLean-2026` (`wf1-curate-hivelean`)

## Objective

Build the verified, SHA-256 attested `HiveLean-2026` Parquet dataset under `/mnt/data/xdev-cache/autoevolve_offload/hlaya_moe/datasets/hivelean_2026_v1.parquet` combining decoupled FLT formal units with the contrastive `NS-Epistemic-Trap-Suite`.

## Stages

1. **Build & Verify Rust Tooling (Offline)**
   ```bash
   cargo test --workspace
   ```
2. **Modular FLT Extraction (`hlaya-ast-guard curateur-flt`)**
   - Decouple every theorem/lemma into `(InterfaceHeader, DependencySignatures, NaturalLanguageIntent, TacticBody)`.
   - Prune degenerate tactic chains (redundant/cancelling `rw` steps, unused `have` bindings).
   - Package with rank-1 direct dependency signatures strictly `<= 8192` UTF-8 bytes per unit.
3. **Construct `NS-Epistemic-Trap-Suite` (200 Negative Contrastive Pairs)**
   - **100 Type I (`[REJECT_SEMANTIC_DRIFT]`):** silent regularity upgrades (`m+4 -> m+5`), altered Hölder exponents, postulated `PhysicalFields`.
   - **100 Type II (`[REJECT_PHYSICAL_VACUITY]`):** tautological residual forcing (`f := PDE(u)`), non-constructive `Filter.atTop` pushing validity `< 0.7 nm` or constants `> 10^25`.
4. **Canonical Parquet Serialization & Integrity Manifest**
   - Schema (`HiveLeanRecord`): `record_id` (UUIDv7), `sha256_digest`, `source_corpus`, `raw_utf8_bytes`, `interface_stub_lean`, `target_proof_or_verdict`, `physical_bounds_json`.
   - Write `hivelean_2026_v1.parquet` + SHA-256 manifest JSON to `/mnt/data/xdev-cache/autoevolve_offload/hlaya_moe/datasets/`.
5. **Deterministic Gate**
   - Verify `hlaya-ast-guard` rejects 100% of forbidden tokens in `< 5 ms` and reports 0 violations on all positive records and repo source files.
   - Run `pytest python/tests/test_curation.py` and `ruff check python/`.
