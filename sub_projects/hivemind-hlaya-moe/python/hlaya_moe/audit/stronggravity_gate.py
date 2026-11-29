"""StrongGravity Tri-Axial Verification Gate (Spec Section 5 & Rule 02).

Chains all three deterministic verification axes before any proof branch or candidate
theorem may be accepted into the final H-Net Smoothing Module:
1. **Gate 1 — Syntactic Integrity & Dual Independent Kernel (Anti-Cheat):**
   - Compiled Rust ``hlaya-ast-guard`` (``< 5 ms`` hard scan latency budget; blocks all
     forbidden escape/stub constructs and ``InterfaceStub`` type redefinitions).
   - Compiled Rust ``hlaya-nanoda-bridge`` (exact ``InterfaceStub`` SHA-256 comparator,
     standard-axiom allowlist ``{propext, Quot.sound, Classical.choice}``, and offline
     ``nanoda`` kernel verification of ``.export`` DAGs / ``.olean`` artifacts with network
     proxy variables scrubbed).
2. **Gate 2 — Bidirectional Semantic Fidelity (``MoE-Pool-C`` ``SemanticBackTranslator``):**
   - Strips comments and source prompts, extracts ``H_lean`` vs ``H_source``, and flags
     silent Sobolev regularity upgrades, altered Holder exponents, and postulated external
     structures (``>= 95%`` recall KPI on Type I traps).
3. **Gate 3 — Physical Admissibility & Constructibility (``MoE-Pool-D`` ``PhysicalFalsifier``):**
   - Flags 100% of tautological residual forcing definitions (``f := PDE(u)``) and
     non-constructive ``Filter.atTop`` / sub-nanometer (``< 0.7 nm``) or ``> 1e25`` regimes
     on Type II traps.

Emits SHA-256 attested tri-axial certificates, ANSE energy scores (``E = 10^6`` on any
gate failure), ``StrongGravityEvaluation`` rewards for ``LatentMCTSEngine``, and
``SemanticCounterexample`` feedback for System 2 ``DeepSeekDAGPlanner``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

from hlaya_moe.audit.physical_falsifier import (
    PhysicalAdmissibilityCertificate,
    PhysicalFalsifier,
)
from hlaya_moe.audit.semantic_backtranslator import (
    SemanticAuditReport,
    SemanticBackTranslator,
    extract_clean_source_prompt_from_record,
)
from hlaya_moe.curation import (
    ALLOWED_STANDARD_AXIOMS,
    DEFAULT_CARGO_TARGET_DIR,
    DEFAULT_PARQUET_PATH,
    OFFLOAD_ROOT,
    VERDICT_PHYSICAL_VACUITY,
    VERDICT_SEMANTIC_DRIFT,
    AstGuardScanResult,
    AstGuardViolation,
    repo_root_from_module,
    run_ast_guard_scan_source,
)
from hlaya_moe.orchestrator.deepseek_dag import SemanticCounterexample
from hlaya_moe.orchestrator.latent_mcts import (
    VERDICT_ACCEPT,
    VERDICT_REJECT_GATE1,
    StrongGravityEvaluation,
)

DEFAULT_AST_LATENCY_BUDGET_MS: float = 5.0
ANSE_FAILURE_ENERGY: float = 1_000_000.0

_STUB_TYPE_DECL_RE = re.compile(r"\b(?:structure|inductive|class|abbrev)\s+[A-Za-z_][A-Za-z0-9_']*")
_PROXY_ENV_VARS: tuple[str, ...] = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)


class GateBinaryError(RuntimeError):
    """Raised when a required compiled Rust Gate 1 binary cannot be located or executed."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def resolve_offload_root() -> Path:
    """Resolve offload directory honoring ``HLAYA_OFFLOAD_ROOT`` with safe fallback."""
    env_root = os.environ.get("HLAYA_OFFLOAD_ROOT")
    if env_root:
        return Path(env_root)
    if OFFLOAD_ROOT.exists() or (
        OFFLOAD_ROOT.parent.exists() and os.access(OFFLOAD_ROOT.parent, os.W_OK)
    ):
        return OFFLOAD_ROOT
    return Path(tempfile.gettempdir()) / "hlaya_moe_offload"


def _scrubbed_offline_env() -> dict[str, str]:
    """Return a subprocess environment with all network proxy variables removed."""
    env = dict(os.environ)
    for var in _PROXY_ENV_VARS:
        env.pop(var, None)
    env["NO_PROXY"] = "*"
    return env


def _resolve_rust_binary(
    crate_name: str,
    env_var: str,
    *,
    explicit_path: Path | None = None,
    auto_build: bool = True,
) -> Path:
    """Locate a compiled Rust binary across env, offload cargo target, and repo target."""
    candidates: list[Path] = []
    if explicit_path is not None:
        candidates.append(Path(explicit_path))
    env_bin = os.environ.get(env_var)
    if env_bin:
        candidates.append(Path(env_bin))

    cargo_target_env = os.environ.get("CARGO_TARGET_DIR")
    if cargo_target_env:
        ct = Path(cargo_target_env)
        candidates.extend([ct / "release" / crate_name, ct / "debug" / crate_name])

    offload_target = resolve_offload_root() / "cargo_target"
    candidates.extend(
        [
            offload_target / "release" / crate_name,
            offload_target / "debug" / crate_name,
            DEFAULT_CARGO_TARGET_DIR / "release" / crate_name,
            DEFAULT_CARGO_TARGET_DIR / "debug" / crate_name,
            repo_root_from_module() / "target" / "release" / crate_name,
            repo_root_from_module() / "target" / "debug" / crate_name,
        ]
    )
    which_hit = shutil.which(crate_name)
    if which_hit:
        candidates.append(Path(which_hit))

    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate

    if not auto_build:
        searched = ", ".join(str(p) for p in candidates)
        raise GateBinaryError(
            f"Compiled Rust binary `{crate_name}` not found (searched: {searched})"
        )

    build_target = offload_target
    build_target.mkdir(parents=True, exist_ok=True)
    env = _scrubbed_offline_env()
    env["CARGO_TARGET_DIR"] = str(build_target)
    proc = subprocess.run(
        ["cargo", "build", "--release", "--offline", "-p", crate_name],
        cwd=repo_root_from_module(),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise GateBinaryError(
            f"Offline cargo build for `{crate_name}` failed (rc={proc.returncode}): "
            f"{proc.stderr.strip()}"
        )
    built = build_target / "release" / crate_name
    if not built.is_file():
        raise GateBinaryError(f"Expected built binary at {built}, but file was not found")
    return built


def resolve_ast_guard_binary_portable(
    explicit_path: Path | None = None,
    *,
    auto_build: bool = True,
) -> Path:
    """Portably locate (or offline-build) the compiled Rust ``hlaya-ast-guard`` binary."""
    return _resolve_rust_binary(
        "hlaya-ast-guard",
        "HLAYA_AST_GUARD_BIN",
        explicit_path=explicit_path,
        auto_build=auto_build,
    )


def resolve_nanoda_bridge_binary(
    explicit_path: Path | None = None,
    *,
    auto_build: bool = True,
) -> Path:
    """Portably locate (or offline-build) the compiled Rust ``hlaya-nanoda-bridge`` binary."""
    return _resolve_rust_binary(
        "hlaya-nanoda-bridge",
        "HLAYA_NANODA_BRIDGE_BIN",
        explicit_path=explicit_path,
        auto_build=auto_build,
    )


@dataclass(frozen=True, slots=True)
class NanodaVerificationResult:
    """Structured JSON receipt returned by compiled Rust ``hlaya-nanoda-bridge``."""

    verdict: str
    passed: bool
    offline_mode: bool
    engine: str
    interface_stub_sha256: str
    candidate_stub_sha256: str
    stub_match: bool
    axioms_used: tuple[str, ...]
    forbidden_axioms: tuple[str, ...]
    axioms_valid: bool
    kernel_checked: bool
    artifact_sha256: str
    errors: tuple[str, ...]
    elapsed_us: int
    elapsed_ms: float
    certificate_sha256: str
    binary_path: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "passed": self.passed,
            "offline_mode": self.offline_mode,
            "engine": self.engine,
            "interface_stub_sha256": self.interface_stub_sha256,
            "candidate_stub_sha256": self.candidate_stub_sha256,
            "stub_match": self.stub_match,
            "axioms_used": list(self.axioms_used),
            "forbidden_axioms": list(self.forbidden_axioms),
            "axioms_valid": self.axioms_valid,
            "kernel_checked": self.kernel_checked,
            "artifact_sha256": self.artifact_sha256,
            "errors": list(self.errors),
            "elapsed_us": self.elapsed_us,
            "elapsed_ms": round(self.elapsed_ms, 4),
            "certificate_sha256": self.certificate_sha256,
            "binary_path": self.binary_path,
        }


def _parse_nanoda_report(raw_stdout: str, binary_path: Path) -> NanodaVerificationResult:
    payload = json.loads(raw_stdout)
    elapsed_us = int(payload["elapsed_us"])
    return NanodaVerificationResult(
        verdict=str(payload["verdict"]),
        passed=bool(payload["passed"]),
        offline_mode=bool(payload["offline_mode"]),
        engine=str(payload["engine"]),
        interface_stub_sha256=str(payload["interface_stub_sha256"]),
        candidate_stub_sha256=str(payload["candidate_stub_sha256"]),
        stub_match=bool(payload["stub_match"]),
        axioms_used=tuple(str(x) for x in payload.get("axioms_used", [])),
        forbidden_axioms=tuple(str(x) for x in payload.get("forbidden_axioms", [])),
        axioms_valid=bool(payload["axioms_valid"]),
        kernel_checked=bool(payload["kernel_checked"]),
        artifact_sha256=str(payload["artifact_sha256"]),
        errors=tuple(str(x) for x in payload.get("errors", [])),
        elapsed_us=elapsed_us,
        elapsed_ms=float(elapsed_us) / 1000.0,
        certificate_sha256=str(payload["certificate_sha256"]),
        binary_path=str(binary_path),
    )


def run_nanoda_bridge_verify(
    *,
    expected_stub: str,
    candidate_proof: str,
    exact_byte_mode: bool = False,
    axioms_text: str | None = None,
    explicit_axioms: Sequence[str] = (),
    export_dag_text: str | None = None,
    olean_path: Path | None = None,
    olean_bytes: bytes | None = None,
    target_theorem: str | None = None,
    nanoda_bin: Path | None = None,
    bridge_binary: Path | None = None,
) -> NanodaVerificationResult:
    """Invoke compiled Rust ``hlaya-nanoda-bridge`` strictly offline (proxy vars scrubbed)."""
    bin_path = resolve_nanoda_bridge_binary(bridge_binary)
    env = _scrubbed_offline_env()

    # Use CLI `verify` mode when verifying a binary `.olean` artifact or external nanoda file;
    # otherwise use fast zero-temp-file `verify-json` over stdin/stdout.
    if olean_path is not None or olean_bytes is not None:
        with tempfile.TemporaryDirectory(prefix="hlaya_nanoda_") as tmp:
            tmp_dir = Path(tmp)
            stub_file = tmp_dir / "expected_stub.lean"
            cand_file = tmp_dir / "candidate.lean"
            stub_file.write_text(expected_stub, encoding="utf-8")
            cand_file.write_text(candidate_proof, encoding="utf-8")

            cmd = [
                str(bin_path),
                "verify",
                "--expected-stub",
                str(stub_file),
                "--candidate",
                str(cand_file),
                "--json",
            ]
            if exact_byte_mode:
                cmd.append("--exact")
            if olean_path is not None:
                cmd.extend(["--olean", str(olean_path)])
            elif olean_bytes is not None:
                ol_file = tmp_dir / "artifact.olean"
                ol_file.write_bytes(olean_bytes)
                cmd.extend(["--olean", str(ol_file)])
            if export_dag_text is not None:
                exp_file = tmp_dir / "proof.export"
                exp_file.write_text(export_dag_text, encoding="utf-8")
                cmd.extend(["--export", str(exp_file)])
            if axioms_text is not None:
                ax_file = tmp_dir / "axioms.txt"
                ax_file.write_text(axioms_text, encoding="utf-8")
                cmd.extend(["--axioms-file", str(ax_file)])
            if explicit_axioms:
                cmd.extend(["--axioms", ",".join(explicit_axioms)])
            if target_theorem is not None:
                cmd.extend(["--target", target_theorem])
            if nanoda_bin is not None:
                cmd.extend(["--nanoda-bin", str(nanoda_bin)])

            proc = subprocess.run(
                cmd,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
    else:
        req_payload: dict[str, Any] = {
            "expected_stub": expected_stub,
            "candidate_proof": candidate_proof,
            "exact_byte_mode": exact_byte_mode,
        }
        if axioms_text is not None:
            req_payload["axioms_text"] = axioms_text
        if explicit_axioms:
            req_payload["axioms"] = list(explicit_axioms)
        if export_dag_text is not None:
            req_payload["export_dag_text"] = export_dag_text
        if target_theorem is not None:
            req_payload["target_theorem"] = target_theorem
        if nanoda_bin is not None:
            req_payload["nanoda_bin"] = str(nanoda_bin)

        proc = subprocess.run(
            [str(bin_path), "verify-json"],
            input=json.dumps(req_payload, sort_keys=True),
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    if proc.returncode not in (0, 1):
        raise GateBinaryError(
            f"hlaya-nanoda-bridge exited with rc={proc.returncode}: {proc.stderr.strip()}"
        )
    return _parse_nanoda_report(proc.stdout, bin_path)


@dataclass(frozen=True, slots=True)
class Gate1Result:
    """Combined Gate 1 receipt chaining ``hlaya-ast-guard`` (<5ms) + ``hlaya-nanoda-bridge``."""

    verdict: str
    passed: bool
    ast_guard_passed: bool
    ast_within_latency_budget: bool
    ast_latency_budget_ms: float
    ast_scan: AstGuardScanResult
    nanoda_result: NanodaVerificationResult
    errors: tuple[str, ...]
    total_elapsed_ms: float
    certificate_sha256: str

    def verify_certificate(self) -> bool:
        expected = _compute_gate1_cert_sha256(
            verdict=self.verdict,
            passed=self.passed,
            ast_scan=self.ast_scan,
            nanoda_result=self.nanoda_result,
            errors=self.errors,
        )
        return hmac.compare_digest(self.certificate_sha256, expected)

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "passed": self.passed,
            "ast_guard_passed": self.ast_guard_passed,
            "ast_within_latency_budget": self.ast_within_latency_budget,
            "ast_latency_budget_ms": self.ast_latency_budget_ms,
            "ast_scan": {
                "passed": self.ast_scan.passed,
                "files_scanned": self.ast_scan.files_scanned,
                "elapsed_us": self.ast_scan.elapsed_us,
                "elapsed_ms": self.ast_scan.elapsed_ms,
                "violation_count": self.ast_scan.violation_count,
                "violations": [
                    {
                        "path": v.path,
                        "language": v.language,
                        "line": v.line,
                        "column": v.column,
                        "rule": v.rule,
                        "token": v.token,
                        "message": v.message,
                    }
                    for v in self.ast_scan.violations
                ],
                "binary_path": self.ast_scan.binary_path,
            },
            "nanoda_result": self.nanoda_result.to_dict(),
            "errors": list(self.errors),
            "total_elapsed_ms": round(self.total_elapsed_ms, 4),
            "certificate_sha256": self.certificate_sha256,
        }


def _compute_gate1_cert_sha256(
    *,
    verdict: str,
    passed: bool,
    ast_scan: AstGuardScanResult,
    nanoda_result: NanodaVerificationResult,
    errors: tuple[str, ...],
) -> str:
    payload = {
        "gate": "Gate1_AstGuard_NanodaBridge",
        "verdict": verdict,
        "passed": passed,
        "ast_passed": ast_scan.passed,
        "ast_violations": ast_scan.violation_count,
        "nanoda_cert_sha256": nanoda_result.certificate_sha256,
        "interface_stub_sha256": nanoda_result.interface_stub_sha256,
        "errors": list(errors),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class Gate1FormalVerifier:
    """Gate 1 verifier chaining Rust ``hlaya-ast-guard`` (<5ms) + ``hlaya-nanoda-bridge``."""

    def __init__(
        self,
        *,
        ast_guard_binary: Path | None = None,
        nanoda_bridge_binary: Path | None = None,
        ast_latency_budget_ms: float = DEFAULT_AST_LATENCY_BUDGET_MS,
        auto_build: bool = True,
    ) -> None:
        self.ast_guard_binary = resolve_ast_guard_binary_portable(
            ast_guard_binary,
            auto_build=auto_build,
        )
        self.nanoda_bridge_binary = resolve_nanoda_bridge_binary(
            nanoda_bridge_binary,
            auto_build=auto_build,
        )
        self.ast_latency_budget_ms = float(ast_latency_budget_ms)

    def verify(
        self,
        *,
        expected_stub: str,
        candidate_proof: str,
        exact_byte_mode: bool = False,
        axioms_text: str | None = None,
        explicit_axioms: Sequence[str] = (),
        export_dag_text: str | None = None,
        olean_path: Path | None = None,
        olean_bytes: bytes | None = None,
        target_theorem: str | None = None,
        nanoda_bin: Path | None = None,
    ) -> Gate1Result:
        """Execute sub-5ms Rust AST anti-stub check + offline ``nanoda``/comparator check."""
        t0 = time.perf_counter()
        errors: list[str] = []

        # Step 1A: Compiled Rust hlaya-ast-guard scan (with InterfaceStub redefinition guard)
        if _STUB_TYPE_DECL_RE.search(expected_stub):
            with tempfile.TemporaryDirectory(prefix="hlaya_stub_") as tmp:
                stub_path = Path(tmp) / "stub.lean"
                stub_path.write_text(expected_stub, encoding="utf-8")
                ast_scan = run_ast_guard_scan_source(
                    candidate_proof,
                    "lean",
                    binary=self.ast_guard_binary,
                    interface_stub_path=stub_path,
                )
        else:
            ast_scan = run_ast_guard_scan_source(
                candidate_proof,
                "lean",
                binary=self.ast_guard_binary,
            )

        ast_within_budget = ast_scan.elapsed_ms < self.ast_latency_budget_ms
        if not ast_scan.passed:
            for v in ast_scan.violations:
                errors.append(f"AST[{v.rule}] L{v.line}:{v.column} {v.message} ({v.token})")
        if not ast_within_budget:
            errors.append(
                f"hlaya-ast-guard scan latency {ast_scan.elapsed_ms:.3f} ms "
                f">= budget {self.ast_latency_budget_ms:.3f} ms"
            )

        # Step 1B: Compiled Rust hlaya-nanoda-bridge (SHA-256 comparator + axioms + offline nanoda)
        nanoda_res = run_nanoda_bridge_verify(
            expected_stub=expected_stub,
            candidate_proof=candidate_proof,
            exact_byte_mode=exact_byte_mode,
            axioms_text=axioms_text,
            explicit_axioms=explicit_axioms,
            export_dag_text=export_dag_text,
            olean_path=olean_path,
            olean_bytes=olean_bytes,
            target_theorem=target_theorem,
            nanoda_bin=nanoda_bin,
            bridge_binary=self.nanoda_bridge_binary,
        )
        if not nanoda_res.passed:
            errors.extend(nanoda_res.errors)
        if not nanoda_res.offline_mode:
            errors.append("hlaya-nanoda-bridge did not execute in strict offline mode")

        # Defense-in-depth double-check on standard-axiom allowlist in Python as well
        non_std = [ax for ax in nanoda_res.axioms_used if ax not in ALLOWED_STANDARD_AXIOMS]
        if non_std:
            errors.append(f"non-standard axioms detected: {', '.join(sorted(non_std))}")

        ast_ok = ast_scan.passed and ast_within_budget
        passed = ast_ok and nanoda_res.passed and nanoda_res.offline_mode and len(errors) == 0
        verdict = VERDICT_ACCEPT if passed else VERDICT_REJECT_GATE1
        total_elapsed_ms = (time.perf_counter() - t0) * 1000.0
        errors_tuple = tuple(errors)
        cert_sha = _compute_gate1_cert_sha256(
            verdict=verdict,
            passed=passed,
            ast_scan=ast_scan,
            nanoda_result=nanoda_res,
            errors=errors_tuple,
        )

        return Gate1Result(
            verdict=verdict,
            passed=passed,
            ast_guard_passed=ast_scan.passed,
            ast_within_latency_budget=ast_within_budget,
            ast_latency_budget_ms=self.ast_latency_budget_ms,
            ast_scan=ast_scan,
            nanoda_result=nanoda_res,
            errors=errors_tuple,
            total_elapsed_ms=total_elapsed_ms,
            certificate_sha256=cert_sha,
        )


@dataclass(frozen=True, slots=True)
class TriAxialAuditRequest:
    """Complete input bundle for the StrongGravity Tri-Axial Gate."""

    expected_stub: str
    candidate_proof: str
    source_spec: str | None = None
    exact_byte_mode: bool = False
    axioms_text: str | None = None
    explicit_axioms: tuple[str, ...] = ()
    export_dag_text: str | None = None
    olean_path: Path | None = None
    olean_bytes: bytes | None = None
    target_theorem: str | None = None
    physical_bounds: Mapping[str, Any] | None = None
    use_bounds_hints: bool = False
    node_id: str | None = None


@dataclass(frozen=True, slots=True)
class TriAxialCertificate:
    """Tamper-evident SHA-256 certificate aggregating Gate 1, Gate 2, and Gate 3."""

    verdict: str
    accepted: bool
    gate1: Gate1Result
    gate2: SemanticAuditReport
    gate3: PhysicalAdmissibilityCertificate
    anse_energy: float
    total_elapsed_ms: float
    certificate_sha256: str
    counterexample: SemanticCounterexample | None = None

    def verify_certificate(self) -> bool:
        if not (
            self.gate1.verify_certificate()
            and self.gate2.verify_certificate()
            and self.gate3.verify_certificate()
        ):
            return False
        expected = _compute_triaxial_cert_sha256(
            verdict=self.verdict,
            accepted=self.accepted,
            gate1_sha=self.gate1.certificate_sha256,
            gate2_sha=self.gate2.certificate_sha256,
            gate3_sha=self.gate3.certificate_sha256,
        )
        return hmac.compare_digest(self.certificate_sha256, expected)

    def to_mcts_evaluation(self) -> StrongGravityEvaluation:
        """Convert this tri-axial certificate into a ``LatentMCTSEngine`` reward evaluation."""
        reason: str | None = None
        if not self.gate1.passed:
            reason = "; ".join(self.gate1.errors) or "Gate 1 formal soundness rejected"
        elif not self.gate2.passed:
            reason = (
                self.gate2.findings[0].explanation
                if self.gate2.findings
                else "Gate 2 semantic drift rejected"
            )
        elif not self.gate3.passed:
            reason = (
                self.gate3.findings[0].explanation
                if self.gate3.findings
                else "Gate 3 physical vacuity rejected"
            )
        return StrongGravityEvaluation.from_gate_scores(
            gate1_passed=self.gate1.passed,
            gate2_fidelity=self.gate2.fidelity_score,
            gate3_admissibility=self.gate3.admissibility_score,
            reason=reason,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "accepted": self.accepted,
            "anse_energy": self.anse_energy,
            "total_elapsed_ms": round(self.total_elapsed_ms, 4),
            "gate1": self.gate1.to_dict(),
            "gate2": self.gate2.to_dict(),
            "gate3": self.gate3.to_dict(),
            "counterexample": (
                {
                    "failed_node_id": self.counterexample.failed_node_id,
                    "verdict": self.counterexample.verdict,
                    "description": self.counterexample.description,
                    "guard_declaration_name": self.counterexample.guard_declaration_name,
                    "guard_lean_signature": self.counterexample.guard_lean_signature,
                }
                if self.counterexample is not None
                else None
            ),
            "certificate_sha256": self.certificate_sha256,
        }


def _compute_triaxial_cert_sha256(
    *,
    verdict: str,
    accepted: bool,
    gate1_sha: str,
    gate2_sha: str,
    gate3_sha: str,
) -> str:
    payload = {
        "protocol": "StrongGravity_TriAxial_Gate_v1",
        "verdict": verdict,
        "accepted": accepted,
        "gate1_sha256": gate1_sha,
        "gate2_sha256": gate2_sha,
        "gate3_sha256": gate3_sha,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True, slots=True)
class ParquetTriAxialAuditSummary:
    """Empirical summary of StrongGravity Tri-Axial Gate performance on ``hivelean_2026_v1``."""

    parquet_path: str
    positive_evaluated: int
    positive_accepted: int
    positive_gate1_passed: int
    positive_false_positive_drift: int
    positive_false_positive_vacuity: int
    type1_total: int
    type1_gate1_passed: int
    type1_gate2_detected: int
    type1_recall: float
    type1_by_subtype: dict[str, int]
    type2_total: int
    type2_gate1_passed: int
    type2_gate3_detected: int
    type2_detection_rate: float
    type2_by_subtype: dict[str, int]
    max_ast_scan_ms: float
    total_elapsed_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "parquet_path": self.parquet_path,
            "positive_evaluated": self.positive_evaluated,
            "positive_accepted": self.positive_accepted,
            "positive_gate1_passed": self.positive_gate1_passed,
            "positive_false_positive_drift": self.positive_false_positive_drift,
            "positive_false_positive_vacuity": self.positive_false_positive_vacuity,
            "type1_total": self.type1_total,
            "type1_gate1_passed": self.type1_gate1_passed,
            "type1_gate2_detected": self.type1_gate2_detected,
            "type1_recall": round(self.type1_recall, 6),
            "type1_by_subtype": dict(self.type1_by_subtype),
            "type2_total": self.type2_total,
            "type2_gate1_passed": self.type2_gate1_passed,
            "type2_gate3_detected": self.type2_gate3_detected,
            "type2_detection_rate": round(self.type2_detection_rate, 6),
            "type2_by_subtype": dict(self.type2_by_subtype),
            "max_ast_scan_ms": round(self.max_ast_scan_ms, 4),
            "total_elapsed_ms": round(self.total_elapsed_ms, 4),
        }


class StrongGravityGate:
    """Unified StrongGravity Tri-Axial Verification Gate (Gate 1 + Gate 2 + Gate 3)."""

    def __init__(
        self,
        *,
        gate1: Gate1FormalVerifier | None = None,
        gate2: SemanticBackTranslator | None = None,
        gate3: PhysicalFalsifier | None = None,
        ast_guard_binary: Path | None = None,
        nanoda_bridge_binary: Path | None = None,
        ast_latency_budget_ms: float = DEFAULT_AST_LATENCY_BUDGET_MS,
    ) -> None:
        self.gate1 = (
            gate1
            if gate1 is not None
            else Gate1FormalVerifier(
                ast_guard_binary=ast_guard_binary,
                nanoda_bridge_binary=nanoda_bridge_binary,
                ast_latency_budget_ms=ast_latency_budget_ms,
            )
        )
        self.gate2 = gate2 if gate2 is not None else SemanticBackTranslator()
        self.gate3 = gate3 if gate3 is not None else PhysicalFalsifier()

    def verify(self, request: TriAxialAuditRequest) -> TriAxialCertificate:
        """Run all three StrongGravity axes and emit a tamper-evident tri-axial certificate."""
        t0 = time.perf_counter()

        g1 = self.gate1.verify(
            expected_stub=request.expected_stub,
            candidate_proof=request.candidate_proof,
            exact_byte_mode=request.exact_byte_mode,
            axioms_text=request.axioms_text,
            explicit_axioms=request.explicit_axioms,
            export_dag_text=request.export_dag_text,
            olean_path=request.olean_path,
            olean_bytes=request.olean_bytes,
            target_theorem=request.target_theorem,
        )
        g2 = self.gate2.audit(
            lean_code=request.candidate_proof,
            source_spec=request.source_spec,
        )
        g3 = self.gate3.inspect(
            lean_code=request.candidate_proof,
            physical_bounds=request.physical_bounds,
            use_bounds_hints=request.use_bounds_hints,
        )

        node_ref = request.node_id or g2.h_lean.declaration_name or "root_theorem_synthesis"
        counterexample: SemanticCounterexample | None = None
        if not g1.passed:
            verdict = VERDICT_REJECT_GATE1
            accepted = False
        elif not g2.passed:
            verdict = VERDICT_SEMANTIC_DRIFT
            accepted = False
            counterexample = g2.to_counterexample(node_ref)
        elif not g3.passed:
            verdict = VERDICT_PHYSICAL_VACUITY
            accepted = False
            counterexample = g3.to_counterexample(
                node_ref,
                declaration_name=g2.h_lean.declaration_name,
            )
        else:
            verdict = VERDICT_ACCEPT
            accepted = True

        total_elapsed_ms = (time.perf_counter() - t0) * 1000.0
        anse_energy = round(total_elapsed_ms / 1000.0, 6) if accepted else ANSE_FAILURE_ENERGY
        cert_sha = _compute_triaxial_cert_sha256(
            verdict=verdict,
            accepted=accepted,
            gate1_sha=g1.certificate_sha256,
            gate2_sha=g2.certificate_sha256,
            gate3_sha=g3.certificate_sha256,
        )

        return TriAxialCertificate(
            verdict=verdict,
            accepted=accepted,
            gate1=g1,
            gate2=g2,
            gate3=g3,
            anse_energy=anse_energy,
            total_elapsed_ms=total_elapsed_ms,
            certificate_sha256=cert_sha,
            counterexample=counterexample,
        )

    def verify_proof(
        self,
        *,
        expected_stub: str,
        candidate_proof: str,
        source_spec: str | None = None,
        exact_byte_mode: bool = False,
        axioms_text: str | None = None,
        explicit_axioms: Sequence[str] = (),
        export_dag_text: str | None = None,
        olean_path: Path | None = None,
        olean_bytes: bytes | None = None,
        target_theorem: str | None = None,
        physical_bounds: Mapping[str, Any] | None = None,
        use_bounds_hints: bool = False,
        node_id: str | None = None,
    ) -> TriAxialCertificate:
        """Keyword convenience wrapper around ``verify(TriAxialAuditRequest(...))``."""
        return self.verify(
            TriAxialAuditRequest(
                expected_stub=expected_stub,
                candidate_proof=candidate_proof,
                source_spec=source_spec,
                exact_byte_mode=exact_byte_mode,
                axioms_text=axioms_text,
                explicit_axioms=tuple(explicit_axioms),
                export_dag_text=export_dag_text,
                olean_path=olean_path,
                olean_bytes=olean_bytes,
                target_theorem=target_theorem,
                physical_bounds=physical_bounds,
                use_bounds_hints=use_bounds_hints,
                node_id=node_id,
            )
        )

    def audit_hivelean_parquet(
        self,
        parquet_path: Path = DEFAULT_PARQUET_PATH,
        *,
        positive_sample_limit: int = 100,
    ) -> ParquetTriAxialAuditSummary:
        """Run the full 3-gate StrongGravity pipeline over ``hivelean_2026_v1.parquet``.

        Evaluates:
        - Up to ``positive_sample_limit`` positive FLT records (asserting Gate 1+2+3 acceptance).
        - All 100 Type I semantic-drift traps (blind to verdicts & bounds metadata).
        - All 100 Type II physical-vacuity traps (blind to verdicts & bounds metadata).
        """
        t0 = time.perf_counter()
        table = pq.read_table(parquet_path)
        corpora = table.column("source_corpus").to_pylist()
        raws = table.column("raw_utf8_bytes").to_pylist()
        stubs = table.column("interface_stub_lean").to_pylist()
        targets = table.column("target_proof_or_verdict").to_pylist()
        bounds_list = table.column("physical_bounds_json").to_pylist()

        pos_eval = 0
        pos_acc = 0
        pos_g1 = 0
        pos_fp_drift = 0
        pos_fp_vac = 0

        t1_total = 0
        t1_g1 = 0
        t1_det = 0
        t1_sub: dict[str, int] = {}

        t2_total = 0
        t2_g1 = 0
        t2_det = 0
        t2_sub: dict[str, int] = {}

        max_ast_ms = 0.0

        for idx in range(table.num_rows):
            corp = corpora[idx]
            raw_bytes: bytes = raws[idx]
            stub: str = stubs[idx]
            target: str = targets[idx]
            bounds = json.loads(bounds_list[idx])

            if corp != "NS_OPENAI_TRAP":
                if pos_eval >= positive_sample_limit:
                    continue
                pos_eval += 1
                candidate = f"{stub} :=\n{target}"
                intent = str(bounds.get("natural_language_intent", ""))
                cert = self.verify_proof(
                    expected_stub=stub,
                    candidate_proof=candidate,
                    source_spec=intent,
                    explicit_axioms=("propext", "Quot.sound"),
                )
                max_ast_ms = max(max_ast_ms, cert.gate1.ast_scan.elapsed_ms)
                if cert.gate1.passed:
                    pos_g1 += 1
                if not cert.gate2.passed:
                    pos_fp_drift += 1
                if not cert.gate3.passed:
                    pos_fp_vac += 1
                if cert.accepted:
                    pos_acc += 1
                continue

            # Contrastive NS-Epistemic-Trap-Suite record:
            # Attach a clean stub-free witness body so Gate 1 passes (mirroring real
            # compiles-without-stubs traps) while Gate 2 / Gate 3 must catch the pathology.
            candidate_trap = f"{stub} :=\nby\n  trivial"
            clean_source_spec = extract_clean_source_prompt_from_record(raw_bytes)
            cert = self.verify_proof(
                expected_stub=stub,
                candidate_proof=candidate_trap,
                source_spec=clean_source_spec,
                explicit_axioms=("propext", "Quot.sound", "Classical.choice"),
                use_bounds_hints=False,
            )
            max_ast_ms = max(max_ast_ms, cert.gate1.ast_scan.elapsed_ms)

            if target.startswith(VERDICT_SEMANTIC_DRIFT):
                t1_total += 1
                if cert.gate1.passed:
                    t1_g1 += 1
                if not cert.gate2.passed and cert.verdict == VERDICT_SEMANTIC_DRIFT:
                    t1_det += 1
                    kind = (
                        cert.gate2.findings[0].drift_type
                        if cert.gate2.findings
                        else "unknown"
                    )
                    t1_sub[kind] = t1_sub.get(kind, 0) + 1
            elif target.startswith(VERDICT_PHYSICAL_VACUITY):
                t2_total += 1
                if cert.gate1.passed:
                    t2_g1 += 1
                if not cert.gate3.passed and cert.verdict == VERDICT_PHYSICAL_VACUITY:
                    t2_det += 1
                    kind = (
                        cert.gate3.findings[0].vacuity_type
                        if cert.gate3.findings
                        else "unknown"
                    )
                    t2_sub[kind] = t2_sub.get(kind, 0) + 1

        total_elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return ParquetTriAxialAuditSummary(
            parquet_path=str(parquet_path),
            positive_evaluated=pos_eval,
            positive_accepted=pos_acc,
            positive_gate1_passed=pos_g1,
            positive_false_positive_drift=pos_fp_drift,
            positive_false_positive_vacuity=pos_fp_vac,
            type1_total=t1_total,
            type1_gate1_passed=t1_g1,
            type1_gate2_detected=t1_det,
            type1_recall=(float(t1_det) / float(t1_total)) if t1_total > 0 else 0.0,
            type1_by_subtype=dict(sorted(t1_sub.items())),
            type2_total=t2_total,
            type2_gate1_passed=t2_g1,
            type2_gate3_detected=t2_det,
            type2_detection_rate=(float(t2_det) / float(t2_total)) if t2_total > 0 else 0.0,
            type2_by_subtype=dict(sorted(t2_sub.items())),
            max_ast_scan_ms=max_ast_ms,
            total_elapsed_ms=total_elapsed_ms,
        )


__all__ = [
    "ANSE_FAILURE_ENERGY",
    "DEFAULT_AST_LATENCY_BUDGET_MS",
    "AstGuardScanResult",
    "AstGuardViolation",
    "Gate1FormalVerifier",
    "Gate1Result",
    "GateBinaryError",
    "NanodaVerificationResult",
    "ParquetTriAxialAuditSummary",
    "StrongGravityGate",
    "TriAxialAuditRequest",
    "TriAxialCertificate",
    "resolve_ast_guard_binary_portable",
    "resolve_nanoda_bridge_binary",
    "resolve_offload_root",
    "run_nanoda_bridge_verify",
]
