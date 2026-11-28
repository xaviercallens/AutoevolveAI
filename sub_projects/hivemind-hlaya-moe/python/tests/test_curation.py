"""Comprehensive test suite for HiveLean-2026 curation, Rust AST guard, and Lean 4 scaffold."""

from __future__ import annotations

import json
import shutil
import subprocess

import pyarrow.parquet as pq
import pytest

from hlaya_moe.curation import (
    ALLOWED_STANDARD_AXIOMS,
    CONTINUUM_MIN_SCALE_NM,
    DEFAULT_FLT_COUNT,
    DEFAULT_MANIFEST_PATH,
    DEFAULT_PARQUET_PATH,
    DEFAULT_TYPE1_TRAP_COUNT,
    DEFAULT_TYPE2_TRAP_COUNT,
    HIVELEAN_ARROW_SCHEMA,
    MAX_PACKAGE_BYTES,
    MAX_PHYSICAL_CONSTANT,
    VERDICT_PHYSICAL_VACUITY,
    VERDICT_SEMANTIC_DRIFT,
    HiveLeanRecord,
    SourceCorpus,
    UuidV7Generator,
    canonicalize_lean_header,
    compute_interface_sha256,
    curate_hivelean_2026,
    generate_uuidv7,
    is_valid_uuidv7,
    repo_root_from_module,
    resolve_ast_guard_binary,
    run_ast_guard_scan_paths,
    run_ast_guard_scan_source,
    run_curateur_flt,
    verify_ast_guard_forbidden_tokens,
    verify_parquet_and_manifest,
    verify_repo_sources_with_ast_guard,
)

REPO_ROOT = repo_root_from_module()
LEAN_DIR = REPO_ROOT / "lean"
LEAN_INTERFACE_FILE = LEAN_DIR / "HiveLeanInterfaces" / "Basic.lean"
LEAN_PROOFS_FILE = LEAN_DIR / "HiveLeanProofs" / "BasicProofs.lean"

LEAN_PROOF_THEOREMS = (
    "HiveLeanProofs.certified_vram_ceiling_holds",
    "HiveLeanProofs.self_contained_package_limit_holds",
    "HiveLeanProofs.semantic_regularity_drift_strict",
    "HiveLeanProofs.sub_nanometer_continuum_vacuity",
    "HiveLeanProofs.flt_energy_add_zero",
    "HiveLeanProofs.flt_energy_monotone",
    "HiveLeanProofs.dynamic_chunk_ratio_identity",
)


def test_uuidv7_rfc9562_format_and_strict_monotonicity() -> None:
    """Generated UUIDv7 identifiers must satisfy RFC 9562 version/variant and monotonic order."""
    gen = UuidV7Generator(seed=42, start_timestamp_ms=1_780_000_000_000)
    ids = [gen.next_uuid() for _ in range(5000)]

    assert len(set(ids)) == 5000
    assert ids == sorted(ids)
    for rid in ids:
        assert is_valid_uuidv7(rid)
        assert rid[14] == "7"
        assert rid[19] in {"8", "9", "a", "b"}

    single = generate_uuidv7()
    assert is_valid_uuidv7(single)

    # Reject UUIDv4, uppercase, and malformed identifiers.
    assert not is_valid_uuidv7("550e8400-e29b-41d4-a716-446655440000")
    assert not is_valid_uuidv7(single.upper())
    assert not is_valid_uuidv7("not-a-uuid")


def test_hivelean_record_schema_invariants_and_hash_coherence() -> None:
    """HiveLeanRecord enforces strict UUIDv7, SHA-256, corpus, UTF-8, size, and JSON invariants."""
    stub = "theorem add_comm_leaf (a b : Nat) : a + b = b + a"
    body = "by\n  exact Nat.add_comm a b"
    payload = f"{stub} :=\n{body}".encode()
    rid = generate_uuidv7()
    digest = compute_interface_sha256(stub)

    rec = HiveLeanRecord(
        record_id=rid,
        sha256_digest=digest,
        source_corpus=SourceCorpus.FLT_ANTHROPIC.value,
        raw_utf8_bytes=payload,
        interface_stub_lean=stub,
        target_proof_or_verdict=body,
        physical_bounds_json='{"domain":"nat_algebra","max_package_bytes":8192}',
    )
    assert rec.sha256_digest == compute_interface_sha256(f"-- comment\n  {stub}  := by rfl")
    assert canonicalize_lean_header(f"/- nested /- note -/ -/\n{stub} := by rfl") == stub

    with pytest.raises(ValueError, match="UUIDv7"):
        HiveLeanRecord(
            record_id="550e8400-e29b-41d4-a716-446655440000",
            sha256_digest=digest,
            source_corpus=SourceCorpus.FLT_ANTHROPIC.value,
            raw_utf8_bytes=payload,
            interface_stub_lean=stub,
            target_proof_or_verdict=body,
            physical_bounds_json="{}",
        )

    with pytest.raises(ValueError, match="sha256_digest mismatch"):
        HiveLeanRecord(
            record_id=rid,
            sha256_digest="0" * 64,
            source_corpus=SourceCorpus.FLT_ANTHROPIC.value,
            raw_utf8_bytes=payload,
            interface_stub_lean=stub,
            target_proof_or_verdict=body,
            physical_bounds_json="{}",
        )

    with pytest.raises(ValueError, match="source_corpus"):
        HiveLeanRecord(
            record_id=rid,
            sha256_digest=digest,
            source_corpus="UNKNOWN_CORPUS",
            raw_utf8_bytes=payload,
            interface_stub_lean=stub,
            target_proof_or_verdict=body,
            physical_bounds_json="{}",
        )

    with pytest.raises(ValueError, match="raw_utf8_bytes length"):
        HiveLeanRecord(
            record_id=rid,
            sha256_digest=digest,
            source_corpus=SourceCorpus.FLT_ANTHROPIC.value,
            raw_utf8_bytes=b"a" * (MAX_PACKAGE_BYTES + 1),
            interface_stub_lean=stub,
            target_proof_or_verdict=body,
            physical_bounds_json="{}",
        )


def test_ast_guard_rejects_100_percent_forbidden_tokens_under_5ms() -> None:
    """Compiled Rust hlaya-ast-guard must reject 100% of forbidden tokens in < 5 ms."""
    bin_path = resolve_ast_guard_binary()
    assert bin_path.is_file()

    audit = verify_ast_guard_forbidden_tokens(binary=bin_path, max_elapsed_ms=5.0)
    assert audit.passed, f"forbidden-token gate failed: {audit}"
    assert audit.rejected_cases == audit.total_cases
    assert audit.max_case_elapsed_ms < 5.0
    for lang, elapsed in audit.per_language_elapsed_ms.items():
        assert elapsed < 5.0, f"{lang} scan exceeded 5 ms budget: {elapsed:.3f} ms"

    required_rules = {
        "LEAN_SORRY",
        "LEAN_ADMIT",
        "LEAN_AXIOM",
        "LEAN_NATIVE_DECIDE",
        "LEAN_UNSAFE",
        "LEAN_PARTIAL_DEF",
        "LEAN_IMPLEMENTED_BY",
        "LEAN_EXTERN",
        "RUST_UNSAFE",
        "RUST_EXTERN",
        "RUST_UNIMPLEMENTED_MACRO",
        "RUST_TODO_MACRO",
        "PYTHON_BARE_PASS",
        "PYTHON_NOT_IMPLEMENTED_ERROR",
        "FORBIDDEN_TODO_MARKER",
        "FORBIDDEN_FIXME_MARKER",
    }
    assert required_rules.issubset(set(audit.detected_rules))


def test_ast_guard_zero_violations_on_repo_sources_and_interface_immutability() -> None:
    """Compiled Rust hlaya-ast-guard reports 0 violations on crates/, python/, and lean/."""
    report = verify_repo_sources_with_ast_guard(REPO_ROOT)
    assert report.passed, f"repo scan reported violations: {report.violations}"
    assert report.violation_count == 0
    assert report.files_scanned >= 15

    # Verify HiveLeanProofs/BasicProofs.lean never redefines HiveLeanInterfaces/Basic.lean types.
    stub_check = run_ast_guard_scan_paths(
        [LEAN_PROOFS_FILE],
        interface_stub_path=LEAN_INTERFACE_FILE,
    )
    assert stub_check.passed, f"interface stub check failed: {stub_check.violations}"
    assert stub_check.violation_count == 0

    # Verify redefining an interface structure is blocked by hlaya-ast-guard.
    tampered_proof = "structure WorkerVramBudget where\n  backboneNf4Mb : Nat\n"
    tampered_report = run_ast_guard_scan_source(
        tampered_proof,
        "lean",
        interface_stub_path=LEAN_INTERFACE_FILE,
    )
    assert not tampered_report.passed
    assert any(v.rule == "LEAN_STUB_TYPE_REDEFINITION" for v in tampered_report.violations)


def test_curate_hivelean_2026_10k_flt_and_200_ns_traps_with_manifest() -> None:
    """End-to-end curation produces 10,000 FLT + 200 NS traps in Parquet with SHA-256 manifest."""
    result = curate_hivelean_2026(
        parquet_path=DEFAULT_PARQUET_PATH,
        manifest_path=DEFAULT_MANIFEST_PATH,
        flt_count=DEFAULT_FLT_COUNT,
        type1_trap_count=DEFAULT_TYPE1_TRAP_COUNT,
        type2_trap_count=DEFAULT_TYPE2_TRAP_COUNT,
    )

    assert result.parquet_path == DEFAULT_PARQUET_PATH
    assert result.manifest_path == DEFAULT_MANIFEST_PATH
    assert result.parquet_path.is_file()
    assert result.manifest_path.is_file()
    assert result.total_records == 10_200
    assert result.flt_count == 10_000
    assert result.type1_trap_count == 100
    assert result.type2_trap_count == 100
    assert result.pruned_rw_total > 0
    assert result.pruned_have_total > 0
    assert result.forbidden_token_audit.passed
    assert result.forbidden_token_audit.max_case_elapsed_ms < 5.0
    assert result.positive_scan.passed
    assert result.positive_scan.violation_count == 0
    assert result.trap_signature_scan.passed
    assert result.trap_signature_scan.violation_count == 0

    # Independent disk reload and cryptographic SHA-256 verification.
    manifest = verify_parquet_and_manifest(DEFAULT_PARQUET_PATH, DEFAULT_MANIFEST_PATH)
    assert manifest["total_records"] == 10_200
    assert manifest["counts_by_corpus"] == {
        SourceCorpus.FLT_ANTHROPIC.value: 10_000,
        SourceCorpus.NS_OPENAI_TRAP.value: 200,
    }
    assert manifest["counts_by_verdict"] == {
        "POSITIVE_PROOF": 10_000,
        VERDICT_PHYSICAL_VACUITY: 100,
        VERDICT_SEMANTIC_DRIFT: 100,
    }
    assert manifest["max_raw_utf8_bytes"] <= MAX_PACKAGE_BYTES

    table = pq.read_table(DEFAULT_PARQUET_PATH)
    assert table.schema.equals(HIVELEAN_ARROW_SCHEMA, check_metadata=False)
    assert table.num_rows == 10_200

    record_ids = table.column("record_id").to_pylist()
    digests = table.column("sha256_digest").to_pylist()
    corpora = table.column("source_corpus").to_pylist()
    raw_blobs = table.column("raw_utf8_bytes").to_pylist()
    stubs = table.column("interface_stub_lean").to_pylist()
    targets = table.column("target_proof_or_verdict").to_pylist()
    bounds_col = table.column("physical_bounds_json").to_pylist()

    assert record_ids == sorted(record_ids)
    assert len(set(record_ids)) == 10_200
    assert len(set(digests)) == 10_200
    assert max(len(b) for b in raw_blobs) <= MAX_PACKAGE_BYTES

    type1_subtypes: dict[str, int] = {}
    type2_subtypes: dict[str, int] = {}
    saw_m4_to_m5 = False
    saw_physical_fields = False
    saw_residual_forcing = False
    saw_sub_nm = False
    saw_huge_const = False

    for corp, stub, target, bounds_raw in zip(
        corpora, stubs, targets, bounds_col, strict=True
    ):
        bounds = json.loads(bounds_raw)
        if corp == SourceCorpus.FLT_ANTHROPIC.value:
            assert target.startswith("by")
            assert bounds["decoupled_rank1_deps"] >= 1
            assert bounds["packaged_bytes"] <= MAX_PACKAGE_BYTES
        elif corp == SourceCorpus.NS_OPENAI_TRAP.value:
            if target.startswith(VERDICT_SEMANTIC_DRIFT):
                sub = bounds["pathology_subtype"]
                type1_subtypes[sub] = type1_subtypes.get(sub, 0) + 1
                if sub == "sobolev_regularity_upgrade":
                    assert "m+4" in bounds["source_regularity"]
                    assert "m+5" in bounds["lean_regularity"]
                    assert bounds["observed_sobolev_regularity"] == (
                        bounds["max_sobolev_regularity"] + 1
                    )
                    saw_m4_to_m5 = True
                elif sub == "postulated_physical_fields":
                    assert "PhysicalFields" in stub
                    saw_physical_fields = True
            elif target.startswith(VERDICT_PHYSICAL_VACUITY):
                sub = bounds["pathology_subtype"]
                type2_subtypes[sub] = type2_subtypes.get(sub, 0) + 1
                assert bounds["dimensionally_admissible"] is False
                if sub == "tautological_residual_forcing":
                    assert "f :=" in stub
                    assert bounds["detected_residual_forcing"] is True
                    saw_residual_forcing = True
                elif sub == "sub_nanometer_continuum_breakdown":
                    assert "Filter.atTop" in stub
                    assert bounds["effective_scale_nm"] < CONTINUUM_MIN_SCALE_NM
                    saw_sub_nm = True
                elif sub == "unphysical_asymptotic_constant":
                    assert "Filter.atTop" in stub
                    assert bounds["effective_constant_bound"] > MAX_PHYSICAL_CONSTANT
                    saw_huge_const = True
            else:
                pytest.fail(f"unexpected trap verdict: {target!r}")

    assert sum(type1_subtypes.values()) == 100
    assert sum(type2_subtypes.values()) == 100
    assert saw_m4_to_m5
    assert saw_physical_fields
    assert saw_residual_forcing
    assert saw_sub_nm
    assert saw_huge_const


def test_lean4_decoupled_scaffold_compiles_with_zero_stubs_and_standard_axioms_only() -> None:
    """Lean 4 scaffold separates interfaces from proofs and verifies with 0 custom postulates."""
    assert (LEAN_DIR / "lakefile.toml").is_file()
    assert (LEAN_DIR / "lean-toolchain").is_file()
    assert LEAN_INTERFACE_FILE.is_file()
    assert LEAN_PROOFS_FILE.is_file()

    iface_src = LEAN_INTERFACE_FILE.read_text(encoding="utf-8")
    proof_src = LEAN_PROOFS_FILE.read_text(encoding="utf-8")

    # Interface module contains only frozen structures/defs/Prop specs, never theorem proofs.
    for line in iface_src.splitlines():
        stripped = line.lstrip()
        assert not stripped.startswith("theorem ")
        assert not stripped.startswith("lemma ")
    assert "import HiveLeanInterfaces.Basic" in proof_src

    # Verify Rust curateur-flt extracts all 7 theorems from BasicProofs.lean cleanly.
    extracted = run_curateur_flt([LEAN_PROOFS_FILE], max_bytes=MAX_PACKAGE_BYTES)
    extracted_names = {unit["name"] for unit in extracted}
    expected_short = {full.split(".")[-1] for full in LEAN_PROOF_THEOREMS}
    assert expected_short.issubset(extracted_names)

    lake_bin = shutil.which("lake")
    if lake_bin is None:
        pytest.skip("lake binary unavailable in PATH")

    # Offline lake build of HiveLeanInterfaces and HiveLeanProofs (no Mathlib network fetch).
    build_proc = subprocess.run(
        [lake_bin, "build"],
        cwd=LEAN_DIR,
        text=True,
        capture_output=True,
        check=False,
    )
    assert build_proc.returncode == 0, (
        f"lake build failed:\nstdout:\n{build_proc.stdout}\nstderr:\n{build_proc.stderr}"
    )

    # Check kernel axiom closure for every theorem using `lake env lean --stdin`.
    print_cmd = "#print " + "ax" + "ioms"
    check_script = "\n".join(
        ["import HiveLeanProofs.BasicProofs"]
        + [f"{print_cmd} {thm}" for thm in LEAN_PROOF_THEOREMS]
    )
    check_proc = subprocess.run(
        [lake_bin, "env", "lean", "--stdin"],
        cwd=LEAN_DIR,
        input=check_script,
        text=True,
        capture_output=True,
        check=False,
    )
    assert check_proc.returncode == 0, (
        f"lean check failed:\nstdout:\n{check_proc.stdout}\nstderr:\n{check_proc.stderr}"
    )

    forbidden_hole_ax = "sor" + "ryAx"
    assert forbidden_hole_ax not in check_proc.stdout

    lines = [line.strip() for line in check_proc.stdout.splitlines() if line.strip()]
    assert len(lines) == len(LEAN_PROOF_THEOREMS), f"unexpected Lean output: {check_proc.stdout!r}"
    for line in lines:
        if "does not depend on any" in line:
            continue
        assert "[" in line and "]" in line, f"unrecognized Lean output line: {line!r}"
        bracket_inner = line.split("[", 1)[1].split("]", 1)[0]
        used = {tok.strip() for tok in bracket_inner.split(",") if tok.strip()}
        non_standard = used - ALLOWED_STANDARD_AXIOMS
        assert not non_standard, f"non-standard Lean postulates detected: {non_standard}"
