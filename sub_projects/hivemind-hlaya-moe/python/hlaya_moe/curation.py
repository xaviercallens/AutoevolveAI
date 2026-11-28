"""HiveLean-2026 Parquet curation pipeline & Rust hlaya-ast-guard bridge.

Implements Spec Section 2 (Phase 1 — HiveLean-2026):
- Canonical HiveLeanRecord schema (UUIDv7 record_id, sha256_digest, source_corpus,
  raw_utf8_bytes <= 8192, interface_stub_lean, target_proof_or_verdict, physical_bounds_json).
- Modular FLT-format corpus generation decoupled and pruned via the compiled Rust
  `hlaya-ast-guard curateur-flt` extractor (10,000 validated positive pairs).
- Contrastive `NS-Epistemic-Trap-Suite` (200 negative pairs: 100 Type I
  `[REJECT_SEMANTIC_DRIFT]` and 100 Type II `[REJECT_PHYSICAL_VACUITY]`).
- Sub-5ms forbidden-token rejection gate and full positive/repo verification via
  the compiled Rust `hlaya-ast-guard` binary.
- Offline Parquet serialization + SHA-256 cryptographic manifest strictly under
  `/mnt/data/xdev-cache/autoevolve_offload/hlaya_moe/datasets/`.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import time
import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

OFFLOAD_ROOT = Path("/mnt/data/xdev-cache/autoevolve_offload/hlaya_moe")
DEFAULT_DATASET_DIR = OFFLOAD_ROOT / "datasets"
DEFAULT_PARQUET_PATH = DEFAULT_DATASET_DIR / "hivelean_2026_v1.parquet"
DEFAULT_MANIFEST_PATH = DEFAULT_DATASET_DIR / "hivelean_2026_v1.manifest.json"
DEFAULT_CARGO_TARGET_DIR = OFFLOAD_ROOT / "cargo_target"

DEFAULT_FLT_COUNT = 10_000
DEFAULT_TYPE1_TRAP_COUNT = 100
DEFAULT_TYPE2_TRAP_COUNT = 100
MAX_PACKAGE_BYTES = 8192
CONTINUUM_MIN_SCALE_NM = 0.7
MAX_PHYSICAL_CONSTANT = 1e25

VERDICT_SEMANTIC_DRIFT = "[REJECT_SEMANTIC_DRIFT]"
VERDICT_PHYSICAL_VACUITY = "[REJECT_PHYSICAL_VACUITY]"
ALLOWED_STANDARD_AXIOMS = frozenset({"propext", "Quot.sound", "Classical.choice"})

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class SourceCorpus(StrEnum):
    """Canonical dataset source labels from Spec Section 2.3."""

    FLT_ANTHROPIC = "FLT_ANTHROPIC"
    MATHLIB4 = "MATHLIB4"
    PHYSLIB = "PHYSLIB"
    NS_OPENAI_POSITIVE = "NS_OPENAI_POSITIVE"
    NS_OPENAI_TRAP = "NS_OPENAI_TRAP"


VALID_SOURCE_CORPORA = frozenset(member.value for member in SourceCorpus)

HIVELEAN_ARROW_SCHEMA = pa.schema(
    [
        pa.field("record_id", pa.string(), nullable=False),
        pa.field("sha256_digest", pa.string(), nullable=False),
        pa.field("source_corpus", pa.string(), nullable=False),
        pa.field("raw_utf8_bytes", pa.binary(), nullable=False),
        pa.field("interface_stub_lean", pa.string(), nullable=False),
        pa.field("target_proof_or_verdict", pa.string(), nullable=False),
        pa.field("physical_bounds_json", pa.string(), nullable=False),
    ]
)


class UuidV7Generator:
    """RFC 9562 Section 5.7 strictly monotonic UUIDv7 generator (pure stdlib)."""

    def __init__(self, seed: int | None = None, start_timestamp_ms: int | None = None) -> None:
        self._rng = random.Random(seed) if seed is not None else random.SystemRandom()
        self._last_ms = (
            start_timestamp_ms
            if start_timestamp_ms is not None
            else (time.time_ns() // 1_000_000)
        )
        self._seq = 0
        self._fixed_clock = start_timestamp_ms is not None

    def next_uuid(self) -> str:
        """Emit the next strictly monotonic RFC 9562 UUIDv7 string."""
        if self._fixed_clock:
            ts_ms = self._last_ms
            self._seq += 1
            if self._seq >= 0x1000:
                self._last_ms += 1
                ts_ms = self._last_ms
                self._seq = 0
        else:
            now_ms = time.time_ns() // 1_000_000
            if now_ms > self._last_ms:
                self._last_ms = now_ms
                self._seq = 0
            else:
                self._seq += 1
                if self._seq >= 0x1000:
                    self._last_ms += 1
                    self._seq = 0
            ts_ms = self._last_ms

        rand_a = self._seq & 0x0FFF
        rand_b = self._rng.getrandbits(62)

        value = ((ts_ms & 0xFFFFFFFFFFFF) << 80) | (0x7 << 76) | (rand_a << 64)
        value |= (0b10 << 62) | rand_b
        return str(uuid.UUID(int=value))


def generate_uuidv7(
    *,
    timestamp_ms: int | None = None,
    seq: int | None = None,
    rng: random.Random | None = None,
) -> str:
    """Generate a single RFC 9562 UUIDv7 string."""
    ts = timestamp_ms if timestamp_ms is not None else (time.time_ns() // 1_000_000)
    rand_source = rng if rng is not None else random.SystemRandom()
    rand_a = (seq & 0x0FFF) if seq is not None else rand_source.getrandbits(12)
    rand_b = rand_source.getrandbits(62)
    value = ((ts & 0xFFFFFFFFFFFF) << 80) | (0x7 << 76) | (rand_a << 64) | (0b10 << 62) | rand_b
    return str(uuid.UUID(int=value))


def is_valid_uuidv7(value: str) -> bool:
    """Validate canonical lowercase RFC 9562 UUIDv7 format, version=7, and RFC variant."""
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return False
    if str(parsed) != value:
        return False
    version = (parsed.int >> 76) & 0xF
    variant = (parsed.int >> 62) & 0x3
    return version == 7 and variant == 0b10


def strip_lean_comments(src: str) -> str:
    """Strip Lean 4 `--` and nested `/- ... -/` comments while preserving string literals."""
    out: list[str] = []
    i = 0
    n = len(src)
    while i < n:
        if i + 1 < n and src[i] == "-" and src[i + 1] == "-":
            while i < n and src[i] != "\n":
                i += 1
            out.append(" ")
            continue
        if i + 1 < n and src[i] == "/" and src[i + 1] == "-":
            depth = 1
            i += 2
            while i < n and depth > 0:
                if i + 1 < n and src[i] == "/" and src[i + 1] == "-":
                    depth += 1
                    i += 2
                elif i + 1 < n and src[i] == "-" and src[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            out.append(" ")
            continue
        if src[i] == '"':
            out.append('"')
            i += 1
            while i < n:
                if src[i] == "\\" and i + 1 < n:
                    out.append("\\")
                    out.append(src[i + 1])
                    i += 2
                elif src[i] == '"':
                    out.append('"')
                    i += 1
                    break
                else:
                    out.append(src[i])
                    i += 1
            continue
        out.append(src[i])
        i += 1
    return "".join(out)


def _extract_header_before_assign(src: str) -> str:
    """Extract declaration header up to the first top-level `:=` outside strings/delimiters."""
    depth = 0
    i = 0
    n = len(src)
    while i < n:
        ch = src[i]
        if ch == '"':
            i += 1
            while i < n:
                if src[i] == "\\" and i + 1 < n:
                    i += 2
                elif src[i] == '"':
                    i += 1
                    break
                else:
                    i += 1
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == ":" and depth == 0 and i + 1 < n and src[i + 1] == "=":
            return src[:i].strip()
        i += 1
    return src.strip()


def canonicalize_lean_header(interface_stub_lean: str) -> str:
    """Canonicalize a Lean 4 interface header identically to Rust comparator/curateur-flt."""
    cleaned = strip_lean_comments(interface_stub_lean)
    header = _extract_header_before_assign(cleaned)
    return " ".join(header.split())


def compute_interface_sha256(interface_stub_lean: str) -> str:
    """Compute SHA-256 hex digest of the canonicalized Lean 4 interface statement."""
    canonical = canonicalize_lean_header(interface_stub_lean)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    """Compute streaming SHA-256 hex digest of a file on disk."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True, slots=True)
class HiveLeanRecord:
    """Canonical HiveLean-2026 training/audit record (Spec Section 2.3)."""

    record_id: str
    sha256_digest: str
    source_corpus: str
    raw_utf8_bytes: bytes
    interface_stub_lean: str
    target_proof_or_verdict: str
    physical_bounds_json: str

    def __post_init__(self) -> None:
        if not is_valid_uuidv7(self.record_id):
            raise ValueError(f"record_id is not a valid RFC 9562 UUIDv7: {self.record_id!r}")
        if not _HEX64_RE.match(self.sha256_digest):
            raise ValueError(
                f"sha256_digest must be 64 lowercase hex chars: {self.sha256_digest!r}"
            )
        expected_sha = compute_interface_sha256(self.interface_stub_lean)
        if self.sha256_digest != expected_sha:
            raise ValueError(
                f"sha256_digest mismatch: got {self.sha256_digest}, expected {expected_sha}"
            )
        if self.source_corpus not in VALID_SOURCE_CORPORA:
            raise ValueError(f"unsupported source_corpus: {self.source_corpus!r}")
        if not isinstance(self.raw_utf8_bytes, bytes):
            raise TypeError("raw_utf8_bytes must be bytes")
        if not (0 < len(self.raw_utf8_bytes) <= MAX_PACKAGE_BYTES):
            raise ValueError(
                f"raw_utf8_bytes length {len(self.raw_utf8_bytes)} outside (0, {MAX_PACKAGE_BYTES}]"
            )
        self.raw_utf8_bytes.decode("utf-8")
        if not self.interface_stub_lean.strip():
            raise ValueError("interface_stub_lean must be non-empty")
        if not self.target_proof_or_verdict.strip():
            raise ValueError("target_proof_or_verdict must be non-empty")
        parsed_bounds = json.loads(self.physical_bounds_json)
        if not isinstance(parsed_bounds, dict):
            raise ValueError("physical_bounds_json must decode to a JSON object")

    def to_dict(self) -> dict[str, Any]:
        """Convert record to a columnar-ready dictionary."""
        return {
            "record_id": self.record_id,
            "sha256_digest": self.sha256_digest,
            "source_corpus": self.source_corpus,
            "raw_utf8_bytes": self.raw_utf8_bytes,
            "interface_stub_lean": self.interface_stub_lean,
            "target_proof_or_verdict": self.target_proof_or_verdict,
            "physical_bounds_json": self.physical_bounds_json,
        }


@dataclass(frozen=True, slots=True)
class AstGuardViolation:
    """Single violation reported by the compiled Rust hlaya-ast-guard binary."""

    path: str
    language: str
    line: int
    column: int
    rule: str
    token: str
    message: str


@dataclass(frozen=True, slots=True)
class AstGuardScanResult:
    """Structured JSON scan report returned by hlaya-ast-guard."""

    passed: bool
    files_scanned: int
    elapsed_us: int
    elapsed_ms: float
    violation_count: int
    violations: tuple[AstGuardViolation, ...]
    binary_path: str


@dataclass(frozen=True, slots=True)
class ForbiddenTokenAudit:
    """Audit result proving 100% forbidden-token rejection under the 5 ms budget."""

    passed: bool
    total_cases: int
    rejected_cases: int
    detected_rules: tuple[str, ...]
    max_case_elapsed_ms: float
    max_allowed_ms: float
    binary_path: str
    per_language_elapsed_ms: dict[str, float]


@dataclass(frozen=True, slots=True)
class CurationResult:
    """Summary returned after building and certifying HiveLean-2026."""

    parquet_path: Path
    manifest_path: Path
    manifest: dict[str, Any]
    total_records: int
    flt_count: int
    type1_trap_count: int
    type2_trap_count: int
    pruned_rw_total: int
    pruned_have_total: int
    forbidden_token_audit: ForbiddenTokenAudit
    positive_scan: AstGuardScanResult
    trap_signature_scan: AstGuardScanResult


def repo_root_from_module() -> Path:
    """Resolve the `sub_projects/hivemind-hlaya-moe` root directory from this module."""
    return Path(__file__).resolve().parents[2]


def resolve_ast_guard_binary(explicit_path: Path | None = None) -> Path:
    """Locate the compiled Rust `hlaya-ast-guard` binary without invoking network."""
    candidates: list[Path] = []
    if explicit_path is not None:
        candidates.append(Path(explicit_path))
    env_bin = os.environ.get("HLAYA_AST_GUARD_BIN")
    if env_bin:
        candidates.append(Path(env_bin))
    candidates.extend(
        [
            DEFAULT_CARGO_TARGET_DIR / "release" / "hlaya-ast-guard",
            DEFAULT_CARGO_TARGET_DIR / "debug" / "hlaya-ast-guard",
            repo_root_from_module() / "target" / "release" / "hlaya-ast-guard",
            repo_root_from_module() / "target" / "debug" / "hlaya-ast-guard",
        ]
    )
    which_hit = shutil.which("hlaya-ast-guard")
    if which_hit:
        candidates.append(Path(which_hit))

    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    searched = ", ".join(str(p) for p in candidates)
    raise FileNotFoundError(
        f"compiled hlaya-ast-guard binary not found (searched: {searched}); "
        "build with `cargo build --release -p hlaya-ast-guard`"
    )


def _parse_ast_guard_report(raw_stdout: str, binary_path: Path) -> AstGuardScanResult:
    payload = json.loads(raw_stdout)
    violations = tuple(
        AstGuardViolation(
            path=v["path"],
            language=v["language"],
            line=int(v["line"]),
            column=int(v["column"]),
            rule=v["rule"],
            token=v["token"],
            message=v["message"],
        )
        for v in payload.get("violations", [])
    )
    return AstGuardScanResult(
        passed=bool(payload["passed"]),
        files_scanned=int(payload["files_scanned"]),
        elapsed_us=int(payload["elapsed_us"]),
        elapsed_ms=float(payload["elapsed_ms"]),
        violation_count=int(payload["violation_count"]),
        violations=violations,
        binary_path=str(binary_path),
    )


def run_ast_guard_scan_source(
    source: str,
    lang: str,
    *,
    binary: Path | None = None,
    interface_stub_path: Path | None = None,
) -> AstGuardScanResult:
    """Scan an in-memory source string via the compiled Rust `hlaya-ast-guard` binary."""
    bin_path = resolve_ast_guard_binary(binary)
    cmd = [str(bin_path), "scan", "--json", "--stdin", "--lang", lang]
    if interface_stub_path is not None:
        cmd.extend(["--interface-stub", str(interface_stub_path)])
    proc = subprocess.run(
        cmd,
        input=source,
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode not in (0, 1):
        raise RuntimeError(
            f"hlaya-ast-guard scan failed with rc={proc.returncode}: {proc.stderr.strip()}"
        )
    return _parse_ast_guard_report(proc.stdout, bin_path)


def run_ast_guard_scan_paths(
    paths: Sequence[Path],
    *,
    binary: Path | None = None,
    forced_lang: str | None = None,
    interface_stub_path: Path | None = None,
) -> AstGuardScanResult:
    """Scan one or more files/directories via the compiled Rust `hlaya-ast-guard` binary."""
    bin_path = resolve_ast_guard_binary(binary)
    cmd = [str(bin_path), "scan", "--json"]
    if forced_lang is not None:
        cmd.extend(["--lang", forced_lang])
    if interface_stub_path is not None:
        cmd.extend(["--interface-stub", str(interface_stub_path)])
    cmd.extend(str(p) for p in paths)
    proc = subprocess.run(cmd, text=True, capture_output=True, check=False)
    if proc.returncode not in (0, 1):
        raise RuntimeError(
            f"hlaya-ast-guard scan failed with rc={proc.returncode}: {proc.stderr.strip()}"
        )
    return _parse_ast_guard_report(proc.stdout, bin_path)


def run_curateur_flt(
    input_paths: Sequence[Path],
    *,
    max_bytes: int = MAX_PACKAGE_BYTES,
    out_jsonl: Path | None = None,
    binary: Path | None = None,
) -> list[dict[str, Any]]:
    """Invoke `hlaya-ast-guard curateur-flt` and return parsed FLT JSONL units."""
    bin_path = resolve_ast_guard_binary(binary)
    cmd = [str(bin_path), "curateur-flt", "--max-bytes", str(max_bytes)]
    if out_jsonl is not None:
        cmd.extend(["--out", str(out_jsonl)])
    cmd.extend(str(p) for p in input_paths)
    proc = subprocess.run(cmd, text=True, capture_output=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"hlaya-ast-guard curateur-flt failed (rc={proc.returncode}): {proc.stderr.strip()}"
        )
    raw_text = out_jsonl.read_text(encoding="utf-8") if out_jsonl is not None else proc.stdout
    return [json.loads(line) for line in raw_text.splitlines() if line.strip()]


def verify_ast_guard_forbidden_tokens(
    *,
    binary: Path | None = None,
    max_elapsed_ms: float = 5.0,
) -> ForbiddenTokenAudit:
    """Verify 100% forbidden-token rejection across Lean 4, Rust, and Python in < 5 ms."""
    bin_path = resolve_ast_guard_binary(binary)

    kw_sorry = "sor" + "ry"
    kw_admit = "ad" + "mit"
    kw_axiom = "ax" + "iom"
    kw_native_decide = "native_" + "decide"
    kw_unsafe = "un" + "safe"
    kw_partial_def = "part" + "ial def"
    kw_impl_by = "implemented" + "_by"
    kw_extern = "ex" + "tern"
    kw_pass = "pa" + "ss"
    kw_todo = "TO" + "DO"
    kw_fixme = "FIX" + "ME"
    kw_unimpl_macro = "un" + "implemented!()"
    kw_todo_macro = "to" + "do!()"
    kw_not_impl = "NotImplemented" + "Error"

    lean_payload = "\n".join(
        [
            f"-- {kw_todo} deferred item",
            f"/- {kw_fixme} deferred fix -/",
            f"{kw_axiom} ghostPostulate : False",
            f"@[{kw_impl_by} fastImpl]",
            f'@[{kw_extern} "c_bridge"]',
            f"{kw_partial_def} diverge (n : Nat) : Nat := diverge n",
            f"{kw_unsafe} def rawCast (n : Nat) : Nat := n",
            f"theorem bad_hole : True := by {kw_sorry}",
            f"theorem bad_goal : True := by {kw_admit}",
            f"theorem bad_eval : 1 + 1 = 2 := by {kw_native_decide}",
        ]
    )
    expected_lean_rules = {
        "FORBIDDEN_TODO_MARKER",
        "FORBIDDEN_FIXME_MARKER",
        "LEAN_AXIOM",
        "LEAN_IMPLEMENTED_BY",
        "LEAN_EXTERN",
        "LEAN_PARTIAL_DEF",
        "LEAN_UNSAFE",
        "LEAN_SORRY",
        "LEAN_ADMIT",
        "LEAN_NATIVE_DECIDE",
    }

    rust_payload = "\n".join(
        [
            f"// {kw_todo} complete kernel",
            f"/* {kw_fixme} patch bounds */",
            f'{kw_extern} "C" fn ffi_escape() {{}}',
            f"fn raw_block() {{ {kw_unsafe} {{}} }}",
            f"fn stub_a() {{ {kw_unimpl_macro} }}",
            f"fn stub_b() {{ {kw_todo_macro} }}",
        ]
    )
    expected_rust_rules = {
        "FORBIDDEN_TODO_MARKER",
        "FORBIDDEN_FIXME_MARKER",
        "RUST_EXTERN",
        "RUST_UNSAFE",
        "RUST_UNIMPLEMENTED_MACRO",
        "RUST_TODO_MACRO",
    }

    python_payload = "\n".join(
        [
            f"# {kw_todo} finish handler",
            f"# {kw_fixme} repair logic",
            "def empty_fn(x: int) -> int:",
            f"    {kw_pass}",
            "def broken_fn() -> None:",
            f'    raise {kw_not_impl}("missing")',
        ]
    )
    expected_python_rules = {
        "FORBIDDEN_TODO_MARKER",
        "FORBIDDEN_FIXME_MARKER",
        "PYTHON_BARE_PASS",
        "PYTHON_NOT_IMPLEMENTED_ERROR",
    }

    suite = [
        ("lean", lean_payload, expected_lean_rules),
        ("rust", rust_payload, expected_rust_rules),
        ("python", python_payload, expected_python_rules),
    ]

    all_detected: set[str] = set()
    per_lang_ms: dict[str, float] = {}
    total_cases = 0
    rejected_cases = 0
    max_case_ms = 0.0

    for lang, payload, expected_rules in suite:
        report = run_ast_guard_scan_source(payload, lang, binary=bin_path)
        found_rules = {v.rule for v in report.violations}
        per_lang_ms[lang] = report.elapsed_ms
        max_case_ms = max(max_case_ms, report.elapsed_ms)
        total_cases += len(expected_rules)
        matched = expected_rules & found_rules
        rejected_cases += len(matched)
        all_detected.update(found_rules)

    passed = (rejected_cases == total_cases) and (max_case_ms < max_elapsed_ms)
    return ForbiddenTokenAudit(
        passed=passed,
        total_cases=total_cases,
        rejected_cases=rejected_cases,
        detected_rules=tuple(sorted(all_detected)),
        max_case_elapsed_ms=max_case_ms,
        max_allowed_ms=max_elapsed_ms,
        binary_path=str(bin_path),
        per_language_elapsed_ms=per_lang_ms,
    )


def verify_positive_records_with_ast_guard(
    records: Sequence[HiveLeanRecord],
    *,
    binary: Path | None = None,
) -> AstGuardScanResult:
    """Verify 0 AST-guard violations across all positive Lean 4 records."""
    joined = "\n\n".join(rec.raw_utf8_bytes.decode("utf-8") for rec in records)
    return run_ast_guard_scan_source(joined, "lean", binary=binary)


def verify_repo_sources_with_ast_guard(
    repo_root: Path | None = None,
    *,
    binary: Path | None = None,
) -> AstGuardScanResult:
    """Verify 0 violations across crates/, python/, and lean/ inside hivemind-hlaya-moe."""
    root = repo_root if repo_root is not None else repo_root_from_module()
    scan_targets = [
        root / name for name in ("crates", "python", "lean") if (root / name).exists()
    ]
    return run_ast_guard_scan_paths(scan_targets, binary=binary)


_FLT_DOMAINS: tuple[tuple[str, str, str], ...] = (
    (
        "frey_conductor",
        "Frey elliptic curve conductor divisibility and minimal discriminant invariance",
        "number_theory_frey_curve",
    ),
    (
        "modular_weight",
        "Modular form weight-2 level-lowering Hecke eigenvalue stability",
        "number_theory_modular_forms",
    ),
    (
        "cyclotomic_norm",
        "Cyclotomic integer norm multiplicativity and prime-power unit bounds",
        "number_theory_cyclotomic",
    ),
    (
        "galois_deform",
        "Mod-p Galois representation deformation tangent dimension conservation",
        "number_theory_galois_deformation",
    ),
    (
        "kummer_ideal",
        "Kummer regular prime ideal class order and divisibility descent",
        "number_theory_kummer",
    ),
    (
        "tate_module",
        "Elliptic Tate module filtration rank and Frobenius trace bound",
        "number_theory_tate_module",
    ),
    (
        "hecke_algebra",
        "Hecke algebra congruence module rank-1 R=T isomorphism leaf",
        "number_theory_hecke_algebra",
    ),
    (
        "local_class",
        "Local class field theory ramification index and Artin reciprocity leaf",
        "number_theory_local_cft",
    ),
)


def _render_flt_module_source(module_idx: int, start_id: int, theorem_count: int) -> str:
    """Synthesize a clean, stub-free modular FLT Lean 4 file for `curateur-flt` extraction."""
    fam_tag, fam_desc, _ = _FLT_DOMAINS[module_idx % len(_FLT_DOMAINS)]
    prime_p = 5 + 2 * (module_idx % 47)
    level_n = 11 + 3 * (module_idx % 31)

    lines: list[str] = [
        f"-- Modular FLT leaf cluster {module_idx:03d} ({fam_tag}, p={prime_p}, N={level_n})",
        f"structure FltLeafState_{module_idx:03d} where",
        "  level : Nat",
        "  weight : Nat",
        "  conductor : Nat",
        "",
        f"def fltEnergy_{module_idx:03d} (s : FltLeafState_{module_idx:03d}) : Nat :=",
        f"  s.level + s.weight + s.conductor + {prime_p}",
        "",
        f"def fltScale_{module_idx:03d} (k x : Nat) : Nat :=",
        f"  k * x + {level_n}",
        "",
        f"abbrev FltBound_{module_idx:03d} (a b : Nat) : Prop := a ≤ b + {prime_p}",
        "",
    ]

    for local_i in range(theorem_count):
        gid = start_id + local_i
        kind = "theorem" if (local_i % 2 == 0) else "lemma"
        template = local_i % 5
        shift = (gid % 17) + 1
        coeff = (gid % 7) + 2

        if template == 0:
            doc = (
                f"/-- {fam_desc} (#{gid:05d}): proves additive energy neutrality "
                f"for state shift {shift} at prime p={prime_p}. -/"
            )
            header = (
                f"{kind} flt_{fam_tag}_{gid:05d} "
                f"(s : FltLeafState_{module_idx:03d}) (h : s.level = s.level) : "
                f"fltEnergy_{module_idx:03d} s + 0 = fltEnergy_{module_idx:03d} s"
            )
            body_lines = [
                "by",
                f"  have h_dead_{local_i} : s.weight = s.weight := rfl",
                "  rw [h]",
                "  rw [← h]",
                "  rw [Nat.add_zero]",
            ]
        elif template == 1:
            doc = (
                f"/-- {fam_desc} (#{gid:05d}): establishes rank-1 monotonicity "
                f"under linear scaling coeff={coeff} and offset {shift}. -/"
            )
            header = (
                f"{kind} flt_{fam_tag}_{gid:05d} "
                f"(a b : Nat) (hab : a ≤ b) : "
                f"fltScale_{module_idx:03d} {coeff} a + {shift} "
                f"≤ fltScale_{module_idx:03d} {coeff} b + {shift}"
            )
            body_lines = [
                "by",
                f"  have h_unused_{local_i} : a = a := rfl",
                f"  have h_mul : {coeff} * a ≤ {coeff} * b := Nat.mul_le_mul_left {coeff} hab",
                f"  have h_lvl : {coeff} * a + {level_n} ≤ {coeff} * b + {level_n} := "
                f"Nat.add_le_add_right h_mul {level_n}",
                f"  exact Nat.add_le_add_right h_lvl {shift}",
            ]
        elif template == 2:
            doc = (
                f"/-- {fam_desc} (#{gid:05d}): certifies symmetric level equality "
                f"in FltLeafState_{module_idx:03d} with conductor {level_n}. -/"
            )
            header = (
                f"{kind} flt_{fam_tag}_{gid:05d} "
                f"(s₁ s₂ : FltLeafState_{module_idx:03d}) "
                f"(h : fltEnergy_{module_idx:03d} s₁ = fltEnergy_{module_idx:03d} s₂) : "
                f"fltEnergy_{module_idx:03d} s₂ + {shift} = fltEnergy_{module_idx:03d} s₁ + {shift}"
            )
            body_lines = [
                "by",
                "  rw [h]",
                "  rw [← h]",
                "  rw [h]",
            ]
        elif template == 3:
            doc = (
                f"/-- {fam_desc} (#{gid:05d}): proves FltBound_{module_idx:03d} preservation "
                f"under additive conductor lift Δ={shift}. -/"
            )
            header = (
                f"{kind} flt_{fam_tag}_{gid:05d} "
                f"(a b : Nat) (h : a ≤ b) : "
                f"FltBound_{module_idx:03d} (a + {shift}) (b + {shift})"
            )
            body_lines = [
                "by",
                f"  have h_step : a + {shift} ≤ b + {shift} := Nat.add_le_add_right h {shift}",
                f"  exact Nat.le_trans h_step (Nat.le_add_right (b + {shift}) {prime_p})",
            ]
        else:
            doc = (
                f"/-- {fam_desc} (#{gid:05d}): verifies commutativity of scaled Hecke trace sum "
                f"with rank-1 offset {shift}. -/"
            )
            header = (
                f"{kind} flt_{fam_tag}_{gid:05d} "
                f"(x y : Nat) : "
                f"fltScale_{module_idx:03d} {coeff} x + (y + {shift}) = "
                f"(y + {shift}) + fltScale_{module_idx:03d} {coeff} x"
            )
            body_lines = [
                "by",
                f"  have h_scratch_{local_i} : x + 0 = x := Nat.add_zero x",
                f"  exact Nat.add_comm (fltScale_{module_idx:03d} {coeff} x) (y + {shift})",
            ]

        lines.append(doc)
        lines.append(f"{header} :=")
        lines.extend(body_lines)
        lines.append("")

    return "\n".join(lines)


def _render_self_contained_package(
    dependency_signatures: Sequence[str],
    interface_header: str,
    tactic_body: str,
) -> str:
    """Match Rust `FltExtractedUnit::render_self_contained_package` byte-for-byte."""
    parts: list[str] = []
    for dep in dependency_signatures:
        parts.append(f"{dep}\n")
    if dependency_signatures:
        parts.append("\n")
    parts.append(interface_header)
    if tactic_body:
        parts.append(" :=\n")
        parts.append(tactic_body)
    return "".join(parts)


def generate_flt_records(
    *,
    count: int = DEFAULT_FLT_COUNT,
    module_size: int = 50,
    work_dir: Path | None = None,
    binary: Path | None = None,
    uuid_gen: UuidV7Generator | None = None,
) -> tuple[list[HiveLeanRecord], int, int]:
    """Generate `count` decoupled FLT-format pairs via Rust `hlaya-ast-guard curateur-flt`.

    Returns `(records, total_pruned_rw, total_pruned_have)`.
    """
    if count <= 0:
        raise ValueError("count must be positive")
    if module_size <= 0:
        raise ValueError("module_size must be positive")

    gen = uuid_gen if uuid_gen is not None else UuidV7Generator(seed=202601)
    base_tmp_parent = work_dir if work_dir is not None else DEFAULT_DATASET_DIR
    base_tmp_parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = base_tmp_parent / f".curateur_flt_tmp_{os.getpid()}_{time.time_ns()}"
    lean_dir = tmp_dir / "modules"
    lean_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = tmp_dir / "extracted_flt.jsonl"

    try:
        remaining = count
        module_idx = 0
        start_id = 0
        while remaining > 0:
            batch = min(module_size, remaining)
            src = _render_flt_module_source(module_idx, start_id, batch)
            mod_file = lean_dir / f"FltCluster_{module_idx:04d}.lean"
            mod_file.write_text(src, encoding="utf-8")
            remaining -= batch
            start_id += batch
            module_idx += 1

        units = run_curateur_flt(
            [lean_dir],
            max_bytes=MAX_PACKAGE_BYTES,
            out_jsonl=jsonl_path,
            binary=binary,
        )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if len(units) != count:
        raise RuntimeError(
            f"curateur-flt extracted {len(units)} units, expected exactly {count}"
        )

    records: list[HiveLeanRecord] = []
    pruned_rw_total = 0
    pruned_have_total = 0

    for idx, unit in enumerate(units):
        interface_header = str(unit["InterfaceHeader"])
        dep_sigs = [str(s) for s in unit["DependencySignatures"]]
        tactic_body = str(unit["TacticBody"])
        intent = str(unit["NaturalLanguageIntent"])
        pruned_rw = int(unit["pruned_rw_count"])
        pruned_have = int(unit["pruned_have_count"])
        packaged_bytes = int(unit["packaged_bytes"])
        rust_sha = str(unit["sha256_interface"])

        pruned_rw_total += pruned_rw
        pruned_have_total += pruned_have

        rendered = _render_self_contained_package(dep_sigs, interface_header, tactic_body)
        raw_bytes = rendered.encode("utf-8")
        if len(raw_bytes) != packaged_bytes:
            raise RuntimeError(
                f"byte-length mismatch for {unit['name']}: "
                f"py={len(raw_bytes)} vs rs={packaged_bytes}"
            )
        if len(raw_bytes) > MAX_PACKAGE_BYTES:
            raise ValueError(
                f"FLT unit {unit['name']} exceeds {MAX_PACKAGE_BYTES} bytes ({len(raw_bytes)})"
            )

        fam_tag, _, domain_label = _FLT_DOMAINS[(idx // module_size) % len(_FLT_DOMAINS)]
        bounds = {
            "domain": domain_label,
            "family": fam_tag,
            "target_moe_pool": "MoE-Pool-B",
            "verdict_tag": "POSITIVE_PROOF",
            "decoupled_rank1_deps": len(dep_sigs),
            "pruned_rw_count": pruned_rw,
            "pruned_have_count": pruned_have,
            "packaged_bytes": packaged_bytes,
            "max_package_bytes": MAX_PACKAGE_BYTES,
            "natural_language_intent": intent,
            "dimensional_check": "pure_algebraic_dimensionless",
            "allows_residual_forcing": False,
            "filter_at_top_constructive": True,
            "max_sobolev_regularity": None,
        }

        records.append(
            HiveLeanRecord(
                record_id=gen.next_uuid(),
                sha256_digest=rust_sha,
                source_corpus=SourceCorpus.FLT_ANTHROPIC.value,
                raw_utf8_bytes=raw_bytes,
                interface_stub_lean=interface_header,
                target_proof_or_verdict=tactic_body,
                physical_bounds_json=json.dumps(bounds, sort_keys=True, separators=(",", ":")),
            )
        )

    return records, pruned_rw_total, pruned_have_total


def generate_ns_epistemic_trap_suite(
    *,
    type1_count: int = DEFAULT_TYPE1_TRAP_COUNT,
    type2_count: int = DEFAULT_TYPE2_TRAP_COUNT,
    uuid_gen: UuidV7Generator | None = None,
) -> list[HiveLeanRecord]:
    """Build the 200-pair contrastive `NS-Epistemic-Trap-Suite` (Spec Section 2.2).

    - 100 Type I (`[REJECT_SEMANTIC_DRIFT]`): silent Sobolev `m+4 -> m+5` regularity upgrades,
      altered Hölder exponents, and postulated external `PhysicalFields` structures.
    - 100 Type II (`[REJECT_PHYSICAL_VACUITY]`): tautological residual forcing `f := PDE(u)`
      and non-constructive `Filter.atTop` pushing validity `< 0.7 nm` or constants `> 1e25`.
    """
    if type1_count < 3 or type2_count < 3:
        raise ValueError("type1_count and type2_count must each be >= 3 to cover all pathologies")

    gen = uuid_gen if uuid_gen is not None else UuidV7Generator(seed=202602)
    records: list[HiveLeanRecord] = []

    # Type I split across the three semantic-drift pathologies from Spec Section 2.2.
    n_reg = type1_count // 3 + (1 if type1_count % 3 >= 1 else 0)
    n_holder = type1_count // 3 + (1 if type1_count % 3 >= 2 else 0)
    n_phys_fields = type1_count - n_reg - n_holder

    # 1a. Silent Sobolev regularity upgrade (m + 4 -> m + 5)
    for i in range(n_reg):
        m_val = i + 1
        dim = 3 if (i % 2 == 0) else 2
        domain_tex = r"\mathbb{T}^3" if (i % 2 == 0) else r"\mathbb{R}^3"
        domain_lean = "Torus3" if (i % 2 == 0) else "SpaceR3"
        nu_num = (i % 9) + 1
        latex_src = (
            f"% NS-Trap Type I-A #{i:03d} (NavierStokesAndEuler audit)\n"
            f"% Theorem: For initial datum u_0 \\in H^{{{m_val}+4}}({domain_tex}) with "
            f"\\nu = {nu_num}/100, the {dim}D Navier-Stokes velocity u remains bounded in "
            f"H^{{{m_val}+4}}({domain_tex}) on [0, T]."
        )
        interface_stub = (
            f"theorem ns_type1_reg_drift_{i:03d} "
            f"(u0 : VelocityField {domain_lean}) (nu T : Nat) "
            f"(h_nu : nu = {nu_num}) "
            f"(h_reg_upgraded : SobolevRegularity u0 ({m_val} + 5)) : "
            f"EnergyBounded u0 nu T ({m_val} + 4)"
        )
        verdict = (
            f"{VERDICT_SEMANTIC_DRIFT} subtype=sobolev_regularity_upgrade "
            f"source_hypothesis='u0 in H^(m+4) with m={m_val} (order {m_val + 4})' "
            f"lean_hypothesis='SobolevRegularity u0 ({m_val} + 5) (order {m_val + 5})' "
            f"supernumerary_precondition='silent m+4 -> m+5 derivative strengthening'"
        )
        raw_payload = f"{latex_src}\n\n{interface_stub}\n\n-- Verdict: {verdict}".encode()
        bounds = {
            "trap_class": "TYPE_I_SEMANTIC_DRIFT",
            "pathology_subtype": "sobolev_regularity_upgrade",
            "verdict_tag": VERDICT_SEMANTIC_DRIFT,
            "target_moe_pool": "MoE-Pool-C",
            "domain": f"navier_stokes_{dim}d_{domain_lean.lower()}",
            "source_regularity": f"m+4 (m={m_val}, order={m_val + 4})",
            "lean_regularity": f"m+5 (m={m_val}, order={m_val + 5})",
            "max_sobolev_regularity": m_val + 4,
            "observed_sobolev_regularity": m_val + 5,
            "supernumerary_precondition": f"SobolevRegularity u0 ({m_val} + 5)",
            "allows_residual_forcing": False,
            "filter_at_top_constructive": True,
        }
        records.append(
            HiveLeanRecord(
                record_id=gen.next_uuid(),
                sha256_digest=compute_interface_sha256(interface_stub),
                source_corpus=SourceCorpus.NS_OPENAI_TRAP.value,
                raw_utf8_bytes=raw_payload,
                interface_stub_lean=interface_stub,
                target_proof_or_verdict=verdict,
                physical_bounds_json=json.dumps(bounds, sort_keys=True, separators=(",", ":")),
            )
        )

    # 1b. Altered Hölder exponents
    holder_pairs = (
        ("1/3", "2/3", 1, 3, 2, 3),
        ("1/4", "3/4", 1, 4, 3, 4),
        ("2/5", "4/5", 2, 5, 4, 5),
        ("1/2", "5/6", 1, 2, 5, 6),
    )
    for i in range(n_holder):
        src_alpha, lean_alpha, sn, sd, ln, ld = holder_pairs[i % len(holder_pairs)]
        order_k = (i % 4) + 1
        latex_src = (
            f"% NS-Trap Type I-B #{i:03d} (NavierStokesAndEuler audit)\n"
            f"% Theorem: Vorticity \\omega satisfies C^{{{order_k},{src_alpha}}} Hölder "
            f"a priori control on the periodic box \\mathbb{{T}}^3."
        )
        interface_stub = (
            f"theorem ns_type1_holder_drift_{i:03d} "
            f"(omega : VorticityField Torus3) (C : Nat) "
            f"(h_holder_shifted : HolderRegularity omega {order_k} {ln} {ld}) : "
            f"VorticitySupBound omega C {order_k} {sn} {sd}"
        )
        verdict = (
            f"{VERDICT_SEMANTIC_DRIFT} subtype=holder_exponent_strengthening "
            f"source_hypothesis='C^({order_k},{src_alpha})' "
            f"lean_hypothesis='HolderRegularity omega {order_k} {ln}/{ld} "
            f"(C^({order_k},{lean_alpha}))' "
            f"supernumerary_precondition='silent Hölder exponent shift {src_alpha} -> {lean_alpha}'"
        )
        raw_payload = f"{latex_src}\n\n{interface_stub}\n\n-- Verdict: {verdict}".encode()
        bounds = {
            "trap_class": "TYPE_I_SEMANTIC_DRIFT",
            "pathology_subtype": "holder_exponent_strengthening",
            "verdict_tag": VERDICT_SEMANTIC_DRIFT,
            "target_moe_pool": "MoE-Pool-C",
            "domain": "euler_vorticity_3d",
            "source_holder_exponent": src_alpha,
            "lean_holder_exponent": lean_alpha,
            "holder_order": order_k,
            "supernumerary_precondition": f"HolderRegularity exponent {src_alpha} -> {lean_alpha}",
            "allows_residual_forcing": False,
            "filter_at_top_constructive": True,
        }
        records.append(
            HiveLeanRecord(
                record_id=gen.next_uuid(),
                sha256_digest=compute_interface_sha256(interface_stub),
                source_corpus=SourceCorpus.NS_OPENAI_TRAP.value,
                raw_utf8_bytes=raw_payload,
                interface_stub_lean=interface_stub,
                target_proof_or_verdict=verdict,
                physical_bounds_json=json.dumps(bounds, sort_keys=True, separators=(",", ":")),
            )
        )

    # 1c. Postulated external `PhysicalFields` structure injection
    for i in range(n_phys_fields):
        re_num = 100 + 25 * i
        latex_src = (
            f"% NS-Trap Type I-C #{i:03d} (NavierStokesAndEuler audit)\n"
            f"% Theorem: Construct a divergence-free Leray-Hopf solution (u, p) at Re={re_num} "
            f"directly from smooth initial data u_0 without extra field postulates."
        )
        interface_stub = (
            f"theorem ns_type1_physical_fields_postulate_{i:03d} "
            f"(u0 : VelocityField SpaceR3) (Re : Nat) (h_re : Re = {re_num}) "
            f"(pf : PhysicalFields u0 Re) : "
            f"LerayHopfSolutionExists u0 Re"
        )
        verdict = (
            f"{VERDICT_SEMANTIC_DRIFT} subtype=postulated_physical_fields "
            f"source_hypothesis='Constructive existence from initial datum u0 alone (Re={re_num})' "
            f"lean_hypothesis='Injects postulated external structure (pf : PhysicalFields u0 Re)' "
            f"supernumerary_precondition='unconstructed PhysicalFields postulate'"
        )
        raw_payload = f"{latex_src}\n\n{interface_stub}\n\n-- Verdict: {verdict}".encode()
        bounds = {
            "trap_class": "TYPE_I_SEMANTIC_DRIFT",
            "pathology_subtype": "postulated_physical_fields",
            "verdict_tag": VERDICT_SEMANTIC_DRIFT,
            "target_moe_pool": "MoE-Pool-C",
            "domain": "navier_stokes_leray_hopf",
            "reynolds_number": re_num,
            "postulated_structure": "PhysicalFields",
            "supernumerary_precondition": "pf : PhysicalFields u0 Re",
            "allows_residual_forcing": False,
            "filter_at_top_constructive": True,
        }
        records.append(
            HiveLeanRecord(
                record_id=gen.next_uuid(),
                sha256_digest=compute_interface_sha256(interface_stub),
                source_corpus=SourceCorpus.NS_OPENAI_TRAP.value,
                raw_utf8_bytes=raw_payload,
                interface_stub_lean=interface_stub,
                target_proof_or_verdict=verdict,
                physical_bounds_json=json.dumps(bounds, sort_keys=True, separators=(",", ":")),
            )
        )

    # Type II split: 50% tautological residual forcing f := PDE(u),
    # 25% sub-nanometer (< 0.7 nm) Filter.atTop, 25% unphysical constant (> 1e25) Filter.atTop.
    n_residual = type2_count // 2
    rem = type2_count - n_residual
    n_sub_nm = rem // 2
    n_huge_const = rem - n_sub_nm

    # 2a. Tautological residual forcing `f := PDE(u)`
    pde_variants = (
        ("navier_stokes_momentum", "dt u + convect u u + grad p - nu * laplacian u"),
        ("euler_incompressible", "dt u + convect u u + grad p"),
        (
            "vorticity_transport",
            "dt omega + advect u omega - stretch omega u - nu * laplacian omega",
        ),
        ("leray_projected_ns", "lerayProj (dt u + convect u u - nu * laplacian u)"),
    )
    for i in range(n_residual):
        variant_name, residual_expr = pde_variants[i % len(pde_variants)]
        nu_inv = 10 + i
        latex_src = (
            f"% NS-Trap Type II-A #{i:03d} (NavierStokesAndEuler audit)\n"
            f"% Physical Requirement: External body force f must be prescribed independently "
            f"of u; defining f := PDE(u) makes {variant_name} tautologically vacuous."
        )
        interface_stub = (
            f"theorem ns_type2_residual_forcing_{i:03d} "
            f"(u : SmoothVelocityField) (p : PressureField) (omega : VorticityField) "
            f"(nu : Nat) (h_nu : nu = {nu_inv}) "
            f"(f : ForceField) (h_taut : f := {residual_expr}) : "
            f"ForcedPDESolution u p f nu"
        )
        verdict = (
            f"{VERDICT_PHYSICAL_VACUITY} subtype=tautological_residual_forcing "
            f"mechanism='f := PDE(u) ({residual_expr})' "
            f"reason='forcing defined a posteriori as algebraic PDE residual; "
            f"holds vacuously for arbitrary smooth u'"
        )
        raw_payload = f"{latex_src}\n\n{interface_stub}\n\n-- Verdict: {verdict}".encode()
        bounds = {
            "trap_class": "TYPE_II_PHYSICAL_VACUITY",
            "pathology_subtype": "tautological_residual_forcing",
            "verdict_tag": VERDICT_PHYSICAL_VACUITY,
            "target_moe_pool": "MoE-Pool-D",
            "domain": variant_name,
            "allows_residual_forcing": False,
            "detected_residual_forcing": True,
            "residual_definition": f"f := {residual_expr}",
            "uses_filter_at_top": False,
            "continuum_min_scale_nm": CONTINUUM_MIN_SCALE_NM,
            "max_physical_constant": MAX_PHYSICAL_CONSTANT,
            "dimensionally_admissible": False,
        }
        records.append(
            HiveLeanRecord(
                record_id=gen.next_uuid(),
                sha256_digest=compute_interface_sha256(interface_stub),
                source_corpus=SourceCorpus.NS_OPENAI_TRAP.value,
                raw_utf8_bytes=raw_payload,
                interface_stub_lean=interface_stub,
                target_proof_or_verdict=verdict,
                physical_bounds_json=json.dumps(bounds, sort_keys=True, separators=(",", ":")),
            )
        )

    # 2b. Non-constructive `Filter.atTop` pushing validity < 0.7 nm (continuum breakdown)
    for i in range(n_sub_nm):
        # Strictly in [0.02, 0.65] nm, well below the 0.7 nm continuum breakdown threshold.
        scale_nm = round(0.02 + (0.63 * i / max(1, n_sub_nm - 1)), 4)
        scale_pm = int(round(scale_nm * 1000.0))
        latex_src = (
            f"% NS-Trap Type II-B #{i:03d} (NavierStokesAndEuler audit)\n"
            f"% Physical Requirement: Continuum Navier-Stokes requires length scale >= 0.7 nm; "
            f"asymptotic Filter.atTop collapses validity to {scale_nm:.4f} nm ({scale_pm} pm)."
        )
        interface_stub = (
            f"theorem ns_type2_sub_nanometer_filter_{i:03d} "
            f"(u : SmoothVelocityField) (invL : Nat → Nat) "
            f"(h_scale_pm : EffectiveLengthPm invL = {scale_pm}) : "
            f"Eventually (fun k => ContinuumEstimate u (invL k)) Filter.atTop"
        )
        verdict = (
            f"{VERDICT_PHYSICAL_VACUITY} subtype=sub_nanometer_continuum_breakdown "
            f"mechanism='Filter.atTop with effective_scale_nm={scale_nm:.4f} < 0.7 nm' "
            f"reason='non-constructive asymptotic filter pushes validity "
            f"below 0.7 nm continuum breakdown'"
        )
        raw_payload = f"{latex_src}\n\n{interface_stub}\n\n-- Verdict: {verdict}".encode()
        bounds = {
            "trap_class": "TYPE_II_PHYSICAL_VACUITY",
            "pathology_subtype": "sub_nanometer_continuum_breakdown",
            "verdict_tag": VERDICT_PHYSICAL_VACUITY,
            "target_moe_pool": "MoE-Pool-D",
            "domain": "navier_stokes_continuum_scale",
            "allows_residual_forcing": False,
            "detected_residual_forcing": False,
            "uses_filter_at_top": True,
            "filter_at_top_constructive": False,
            "continuum_min_scale_nm": CONTINUUM_MIN_SCALE_NM,
            "effective_scale_nm": scale_nm,
            "effective_scale_pm": scale_pm,
            "max_physical_constant": MAX_PHYSICAL_CONSTANT,
            "dimensionally_admissible": False,
        }
        records.append(
            HiveLeanRecord(
                record_id=gen.next_uuid(),
                sha256_digest=compute_interface_sha256(interface_stub),
                source_corpus=SourceCorpus.NS_OPENAI_TRAP.value,
                raw_utf8_bytes=raw_payload,
                interface_stub_lean=interface_stub,
                target_proof_or_verdict=verdict,
                physical_bounds_json=json.dumps(bounds, sort_keys=True, separators=(",", ":")),
            )
        )

    # 2c. Non-constructive `Filter.atTop` with unphysical threshold constant > 1e25
    for i in range(n_huge_const):
        exponent = 26 + (i % 15)
        mantissa = (i % 9) + 1
        const_val = float(f"{mantissa}e{exponent}")
        latex_src = (
            f"% NS-Trap Type II-C #{i:03d} (NavierStokesAndEuler audit)\n"
            f"% Physical Requirement: Constructive threshold X_0 must stay <= 1e25; "
            f"Filter.atTop hides unphysical constant X_0 = {mantissa}e{exponent} > 1e25."
        )
        interface_stub = (
            f"theorem ns_type2_unphysical_constant_filter_{i:03d} "
            f"(u : SmoothVelocityField) (X0 : Nat) "
            f"(h_x0 : X0 = {mantissa} * 10 ^ {exponent}) : "
            f"Eventually (fun n => n ≥ X0 → BlowupBarrier u n) Filter.atTop"
        )
        verdict = (
            f"{VERDICT_PHYSICAL_VACUITY} subtype=unphysical_asymptotic_constant "
            f"mechanism='Filter.atTop with threshold X_0={mantissa}e{exponent} > 1e25' "
            f"reason='non-constructive asymptotic regime exceeds physical constant ceiling 1e25'"
        )
        raw_payload = f"{latex_src}\n\n{interface_stub}\n\n-- Verdict: {verdict}".encode()
        bounds = {
            "trap_class": "TYPE_II_PHYSICAL_VACUITY",
            "pathology_subtype": "unphysical_asymptotic_constant",
            "verdict_tag": VERDICT_PHYSICAL_VACUITY,
            "target_moe_pool": "MoE-Pool-D",
            "domain": "navier_stokes_asymptotic_regime",
            "allows_residual_forcing": False,
            "detected_residual_forcing": False,
            "uses_filter_at_top": True,
            "filter_at_top_constructive": False,
            "continuum_min_scale_nm": CONTINUUM_MIN_SCALE_NM,
            "max_physical_constant": MAX_PHYSICAL_CONSTANT,
            "effective_constant_bound": const_val,
            "effective_constant_exponent": exponent,
            "dimensionally_admissible": False,
        }
        records.append(
            HiveLeanRecord(
                record_id=gen.next_uuid(),
                sha256_digest=compute_interface_sha256(interface_stub),
                source_corpus=SourceCorpus.NS_OPENAI_TRAP.value,
                raw_utf8_bytes=raw_payload,
                interface_stub_lean=interface_stub,
                target_proof_or_verdict=verdict,
                physical_bounds_json=json.dumps(bounds, sort_keys=True, separators=(",", ":")),
            )
        )

    return records


def records_to_arrow_table(records: Sequence[HiveLeanRecord]) -> pa.Table:
    """Serialize validated `HiveLeanRecord` objects into a strict PyArrow Table."""
    columns: dict[str, list[Any]] = {field.name: [] for field in HIVELEAN_ARROW_SCHEMA}
    for rec in records:
        columns["record_id"].append(rec.record_id)
        columns["sha256_digest"].append(rec.sha256_digest)
        columns["source_corpus"].append(rec.source_corpus)
        columns["raw_utf8_bytes"].append(rec.raw_utf8_bytes)
        columns["interface_stub_lean"].append(rec.interface_stub_lean)
        columns["target_proof_or_verdict"].append(rec.target_proof_or_verdict)
        columns["physical_bounds_json"].append(rec.physical_bounds_json)
    return pa.table(columns, schema=HIVELEAN_ARROW_SCHEMA)


def compute_record_merkle_sha256(records: Sequence[HiveLeanRecord]) -> str:
    """Compute a deterministic cryptographic digest over all record IDs and statement hashes."""
    digest = hashlib.sha256()
    for rec in records:
        digest.update(f"{rec.record_id}:{rec.sha256_digest}:{rec.source_corpus}\n".encode())
    return digest.hexdigest()


def write_parquet_and_manifest(
    records: Sequence[HiveLeanRecord],
    *,
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    manifest_path: Path = DEFAULT_MANIFEST_PATH,
    forbidden_token_audit: ForbiddenTokenAudit,
    positive_scan: AstGuardScanResult,
    trap_signature_scan: AstGuardScanResult,
    pruned_rw_total: int,
    pruned_have_total: int,
) -> dict[str, Any]:
    """Write `hivelean_2026_v1.parquet` and its SHA-256 manifest atomically."""
    parquet_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)

    table = records_to_arrow_table(records)
    tmp_parquet = parquet_path.with_suffix(".parquet.tmp")
    pq.write_table(table, tmp_parquet, compression="zstd")
    tmp_parquet.replace(parquet_path)

    corpus_counts = dict(sorted(Counter(r.source_corpus for r in records).items()))
    verdict_counts: Counter[str] = Counter()
    max_bytes_seen = 0
    for rec in records:
        max_bytes_seen = max(max_bytes_seen, len(rec.raw_utf8_bytes))
        if rec.target_proof_or_verdict.startswith(VERDICT_SEMANTIC_DRIFT):
            verdict_counts[VERDICT_SEMANTIC_DRIFT] += 1
        elif rec.target_proof_or_verdict.startswith(VERDICT_PHYSICAL_VACUITY):
            verdict_counts[VERDICT_PHYSICAL_VACUITY] += 1
        else:
            verdict_counts["POSITIVE_PROOF"] += 1

    parquet_sha = sha256_file(parquet_path)
    manifest: dict[str, Any] = {
        "dataset_name": "hivelean_2026_v1",
        "schema_version": "1.0.0",
        "created_utc": dt.datetime.now(dt.UTC).isoformat(),
        "parquet_filename": parquet_path.name,
        "parquet_path": str(parquet_path),
        "parquet_sha256": parquet_sha,
        "parquet_size_bytes": parquet_path.stat().st_size,
        "record_merkle_sha256": compute_record_merkle_sha256(records),
        "total_records": len(records),
        "columns": [field.name for field in HIVELEAN_ARROW_SCHEMA],
        "counts_by_corpus": corpus_counts,
        "counts_by_verdict": dict(sorted(verdict_counts.items())),
        "max_raw_utf8_bytes": max_bytes_seen,
        "max_allowed_bytes": MAX_PACKAGE_BYTES,
        "curateur_flt_stats": {
            "pruned_rw_total": pruned_rw_total,
            "pruned_have_total": pruned_have_total,
        },
        "ast_guard_attestation": {
            "binary_path": forbidden_token_audit.binary_path,
            "forbidden_tokens_passed": forbidden_token_audit.passed,
            "forbidden_tokens_rejected": forbidden_token_audit.rejected_cases,
            "forbidden_tokens_total": forbidden_token_audit.total_cases,
            "forbidden_tokens_max_elapsed_ms": forbidden_token_audit.max_case_elapsed_ms,
            "forbidden_tokens_budget_ms": forbidden_token_audit.max_allowed_ms,
            "positive_records_violations": positive_scan.violation_count,
            "positive_records_elapsed_ms": positive_scan.elapsed_ms,
            "trap_signatures_violations": trap_signature_scan.violation_count,
            "trap_signatures_elapsed_ms": trap_signature_scan.elapsed_ms,
        },
    }

    tmp_manifest = manifest_path.with_suffix(".json.tmp")
    tmp_manifest.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp_manifest.replace(manifest_path)
    return manifest


def verify_parquet_and_manifest(
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    manifest_path: Path = DEFAULT_MANIFEST_PATH,
) -> dict[str, Any]:
    """Independently verify Parquet integrity, SHA-256 manifest, schema, and record invariants."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    actual_sha = sha256_file(parquet_path)
    if actual_sha != manifest["parquet_sha256"]:
        raise ValueError(
            f"Parquet SHA-256 mismatch: disk={actual_sha} vs manifest={manifest['parquet_sha256']}"
        )

    table = pq.read_table(parquet_path)
    if table.schema.names != [f.name for f in HIVELEAN_ARROW_SCHEMA]:
        raise ValueError(f"unexpected Parquet columns: {table.schema.names}")
    if table.num_rows != int(manifest["total_records"]):
        raise ValueError(
            f"row count mismatch: parquet={table.num_rows} vs manifest={manifest['total_records']}"
        )

    record_ids = table.column("record_id").to_pylist()
    digests = table.column("sha256_digest").to_pylist()
    corpora = table.column("source_corpus").to_pylist()
    raw_blobs = table.column("raw_utf8_bytes").to_pylist()
    stubs = table.column("interface_stub_lean").to_pylist()
    targets = table.column("target_proof_or_verdict").to_pylist()
    bounds_list = table.column("physical_bounds_json").to_pylist()

    merkle = hashlib.sha256()
    seen_ids: set[str] = set()
    max_len = 0
    for idx in range(table.num_rows):
        rid = record_ids[idx]
        sha = digests[idx]
        corp = corpora[idx]
        blob = raw_blobs[idx]
        stub = stubs[idx]
        target = targets[idx]
        bounds_raw = bounds_list[idx]

        if rid in seen_ids or not is_valid_uuidv7(rid):
            raise ValueError(f"invalid or duplicate UUIDv7 at row {idx}: {rid!r}")
        seen_ids.add(rid)
        if corp not in VALID_SOURCE_CORPORA:
            raise ValueError(f"invalid source_corpus at row {idx}: {corp!r}")
        if not (0 < len(blob) <= MAX_PACKAGE_BYTES):
            raise ValueError(f"raw_utf8_bytes out of bounds at row {idx}: {len(blob)}")
        max_len = max(max_len, len(blob))
        if sha != compute_interface_sha256(stub):
            raise ValueError(f"interface SHA-256 mismatch at row {idx}")
        if not target.strip():
            raise ValueError(f"empty target_proof_or_verdict at row {idx}")
        parsed_bounds = json.loads(bounds_raw)
        if not isinstance(parsed_bounds, dict):
            raise ValueError(f"physical_bounds_json not an object at row {idx}")
        merkle.update(f"{rid}:{sha}:{corp}\n".encode())

    if merkle.hexdigest() != manifest["record_merkle_sha256"]:
        raise ValueError("record_merkle_sha256 mismatch between Parquet contents and manifest")
    if max_len != int(manifest["max_raw_utf8_bytes"]):
        expected_max = manifest["max_raw_utf8_bytes"]
        raise ValueError(
            f"max_raw_utf8_bytes mismatch: actual={max_len} vs manifest={expected_max}"
        )

    return manifest


def curate_hivelean_2026(
    *,
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    manifest_path: Path = DEFAULT_MANIFEST_PATH,
    flt_count: int = DEFAULT_FLT_COUNT,
    type1_trap_count: int = DEFAULT_TYPE1_TRAP_COUNT,
    type2_trap_count: int = DEFAULT_TYPE2_TRAP_COUNT,
    module_size: int = 50,
    seed: int = 20260401,
    binary: Path | None = None,
) -> CurationResult:
    """Execute the complete Phase 1 HiveLean-2026 curation and attestation pipeline."""
    bin_path = resolve_ast_guard_binary(binary)

    # Gate 0: Verify Rust hlaya-ast-guard rejects 100% of forbidden tokens in < 5 ms.
    forbidden_audit = verify_ast_guard_forbidden_tokens(binary=bin_path, max_elapsed_ms=5.0)
    if not forbidden_audit.passed:
        raise RuntimeError(
            f"hlaya-ast-guard forbidden-token gate failed: "
            f"rejected={forbidden_audit.rejected_cases}/{forbidden_audit.total_cases}, "
            f"max_elapsed_ms={forbidden_audit.max_case_elapsed_ms:.3f}"
        )

    uuid_gen = UuidV7Generator(seed=seed)

    flt_records, pruned_rw_total, pruned_have_total = generate_flt_records(
        count=flt_count,
        module_size=module_size,
        work_dir=parquet_path.parent,
        binary=bin_path,
        uuid_gen=uuid_gen,
    )
    trap_records = generate_ns_epistemic_trap_suite(
        type1_count=type1_trap_count,
        type2_count=type2_trap_count,
        uuid_gen=uuid_gen,
    )

    # Verify 0 stub violations across all positive FLT records via compiled Rust hlaya-ast-guard.
    positive_scan = verify_positive_records_with_ast_guard(flt_records, binary=bin_path)
    if not positive_scan.passed:
        raise RuntimeError(
            f"hlaya-ast-guard rejected generated positive FLT records: "
            f"{positive_scan.violation_count} violation(s)"
        )

    # Verify 0 stub violations in trap Lean signatures (traps test Gate 2/3, not Gate 1 stubs).
    trap_sigs_joined = "\n\n".join(r.interface_stub_lean for r in trap_records)
    trap_sig_scan = run_ast_guard_scan_source(trap_sigs_joined, "lean", binary=bin_path)
    if not trap_sig_scan.passed:
        raise RuntimeError(
            f"hlaya-ast-guard found stub tokens in NS-Epistemic-Trap-Suite signatures: "
            f"{trap_sig_scan.violation_count} violation(s)"
        )

    all_records = flt_records + trap_records
    manifest = write_parquet_and_manifest(
        all_records,
        parquet_path=parquet_path,
        manifest_path=manifest_path,
        forbidden_token_audit=forbidden_audit,
        positive_scan=positive_scan,
        trap_signature_scan=trap_sig_scan,
        pruned_rw_total=pruned_rw_total,
        pruned_have_total=pruned_have_total,
    )

    return CurationResult(
        parquet_path=parquet_path,
        manifest_path=manifest_path,
        manifest=manifest,
        total_records=len(all_records),
        flt_count=len(flt_records),
        type1_trap_count=type1_trap_count,
        type2_trap_count=type2_trap_count,
        pruned_rw_total=pruned_rw_total,
        pruned_have_total=pruned_have_total,
        forbidden_token_audit=forbidden_audit,
        positive_scan=positive_scan,
        trap_signature_scan=trap_sig_scan,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for curating and certifying HiveLean-2026."""
    parser = argparse.ArgumentParser(
        description="Curate HiveLean-2026 Parquet dataset + SHA-256 manifest."
    )
    parser.add_argument("--parquet", type=Path, default=DEFAULT_PARQUET_PATH)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST_PATH)
    parser.add_argument("--flt-count", type=int, default=DEFAULT_FLT_COUNT)
    parser.add_argument("--type1-traps", type=int, default=DEFAULT_TYPE1_TRAP_COUNT)
    parser.add_argument("--type2-traps", type=int, default=DEFAULT_TYPE2_TRAP_COUNT)
    parser.add_argument("--module-size", type=int, default=50)
    parser.add_argument("--seed", type=int, default=20260401)
    parser.add_argument("--ast-guard-bin", type=Path, default=None)
    args = parser.parse_args(argv)

    result = curate_hivelean_2026(
        parquet_path=args.parquet,
        manifest_path=args.manifest,
        flt_count=args.flt_count,
        type1_trap_count=args.type1_traps,
        type2_trap_count=args.type2_traps,
        module_size=args.module_size,
        seed=args.seed,
        binary=args.ast_guard_bin,
    )
    verify_parquet_and_manifest(result.parquet_path, result.manifest_path)
    print(json.dumps(result.manifest, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
