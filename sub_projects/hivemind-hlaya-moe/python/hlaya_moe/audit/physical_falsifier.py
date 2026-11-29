"""Gate 3 — MoE-Pool-D Physical Admissibility & Effective Constructibility Falsifier.

Implements Spec Section 2.2, 4.2, and 5 (Rule 02 — Gate 3: Anti-Vacuity):
- Operates directly on comment-stripped Lean 4 AST / signatures & proof terms without
  relying on ground-truth labels, rejecting physically vacuous theorems even when Lean 4
  type-checking succeeds with zero stubs:
  1. **Tautological Residual Forcing (``f := PDE(u)``):** Detects body forces defined a
     posteriori as the algebraic residual of the Navier-Stokes, Euler, vorticity transport,
     or Leray-projected PDE operator (e.g. ``f := dt u + convect u u + grad p - nu * laplacian u``
     or ``let f := ∂_t u + (u·∇)u + ∇p - νΔu``), which hold vacuously for arbitrary smooth ``u``.
  2. **Sub-Nanometer Continuum Breakdown (``< 0.7 nm``):** Extracts effective physical spatial
     scales (in pm, nm, Å, um, m, or tenths-of-nm) from asymptotic ``Filter.atTop`` regimes
     and flags regimes collapsing below the 0.7 nm continuum breakdown threshold.
  3. **Unphysical Asymptotic Constant Regimes (``> 1e25``):** Safely evaluates exact integer,
     power (``a * 10 ^ b``, ``2 ^ b``), and scientific-notation threshold bounds ``X_0`` in
     asymptotic filters and rejects regimes requiring constants ``> 1e25``.
  4. **Non-Constructive ``Filter.atTop`` Without Explicit Threshold Witness:** Flags bare
     non-constructive asymptotic claims lacking an explicit constructive bound ``X_0``.
- Emits ``[REJECT_PHYSICAL_VACUITY]`` with a SHA-256 attested ``PhysicalAdmissibilityCertificate``
  and a ``SemanticCounterexample`` consumable by ``DeepSeekDAGPlanner.replan_with_counterexample``.
"""

from __future__ import annotations

import ast
import hashlib
import hmac
import json
import math
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from hlaya_moe.audit.semantic_backtranslator import (
    _split_lean_declaration,
    strip_lean_comments_and_prompts,
)
from hlaya_moe.curation import (
    CONTINUUM_MIN_SCALE_NM,
    MAX_PHYSICAL_CONSTANT,
    VERDICT_PHYSICAL_VACUITY,
)
from hlaya_moe.orchestrator.deepseek_dag import SemanticCounterexample
from hlaya_moe.orchestrator.openlaya import MoEPoolId

VERDICT_ACCEPT: str = "ACCEPT"
MAX_PHYSICAL_LOG10: float = math.log10(MAX_PHYSICAL_CONSTANT)  # 25.0

# PDE differential / fluid operators whose composition defines a tautological residual forcing.
_PDE_OPERATOR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:dt|d_t|timeDeriv|partial_t)\b"),
    re.compile(r"∂_?t"),
    re.compile(r"\b(?:convect|advect|convection|advection)\b"),
    re.compile(r"\(\s*[A-Za-z_][A-Za-z0-9_']*\s*[·\.]\s*∇\s*\)"),
    re.compile(r"\b(?:grad|gradient)\b|∇"),
    re.compile(r"\b(?:laplacian|laplace)\b|Δ"),
    re.compile(r"\b(?:stretch|vortexStretch|curl|div)\b"),
    re.compile(r"\b(?:lerayProj|LerayProj|NSResidual|PDEResidual|EulerResidual|NavierStokesOp)\b"),
)

# Direct `f := <expr>` assignment inside a binder or `let`/`def` body.
_FORCING_ASSIGN_RE = re.compile(
    r"(?:\b(?:let|def)\s+)?\b([A-Za-z_][A-Za-z0-9_']*)\s*(?::\s*[^:=]+?)?:=\s*([^)\n;]+)"
)

# Equality forcing `f = <expr>` where LHS is a forcing symbol.
_FORCING_EQ_RE = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_']*)\s*=\s*([^)\n;,]+)"
)

# Force variable names (case-sensitive for single-letter `f`/`F`)
_FORCE_IDENT_RE = re.compile(
    r"^(?:f|F|f_[0-9A-Za-z_]*|f[0-9]+|force[A-Za-z0-9_]*"
    r"|forcing[A-Za-z0-9_]*|bodyForce[A-Za-z0-9_]*|extForce[A-Za-z0-9_]*)$"
)
_PRESCRIBED_FORCE_RE = re.compile(
    r"\b(?:PrescribedForce|IndependentForce|ExternalForceSpec|ZeroForcing)\b"
)

# Asymptotic Filter.atTop cues
_FILTER_AT_TOP_RE = re.compile(
    r"\bFilter\.atTop\b|\batTop\b|∀ᶠ\s+[^\n]+?\s+in\s+(?:Filter\.)?atTop"
)

# Constructive threshold cues paired with Filter.atTop
_CONSTRUCTIVE_BOUND_RE = re.compile(
    r"(?:\b(?:X0|X_0|N0|N_0|K0|K_0|M0|R0|threshold|boundX0)\b\s*[:=≤≥])"
    r"|(?:∃\s*[A-Za-z_][A-Za-z0-9_']*\s*[,:]\s*∀)"
    r"|(?:[A-Za-z_][A-Za-z0-9_']*\s*(?:≥|>=)\s*(?:X0|X_0|N0|N_0|[0-9]+))"
)

# Physical spatial length scale extractors (converted to nanometers).
_SCALE_PATTERNS_NM: tuple[tuple[re.Pattern[str], float, str], ...] = (
    # Picometers -> nm (/ 1000)
    (
        re.compile(
            r"\b(?:EffectiveLengthPm|LengthScalePm|ScalePm|effective_scale_pm|scale_pm|scalePm)"
            r"(?:\s+[A-Za-z_][A-Za-z0-9_']*)*\s*(?:=|≤|<=)\s*([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)"
        ),
        1e-3,
        "pm",
    ),
    # Nanometers -> nm (* 1)
    (
        re.compile(
            r"\b(?:EffectiveLengthNm|LengthScaleNm|ScaleNm|effective_scale_nm|scale_nm|scaleNm)"
            r"(?:\s+[A-Za-z_][A-Za-z0-9_']*)*\s*(?:=|≤|<=)\s*([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)"
        ),
        1.0,
        "nm",
    ),
    # Angstroms -> nm (/ 10)
    (
        re.compile(
            r"\b(?:EffectiveLengthAngstrom|LengthScaleAngstrom|scale_angstrom)"
            r"(?:\s+[A-Za-z_][A-Za-z0-9_']*)*\s*(?:=|≤|<=)\s*([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)"
        ),
        0.1,
        "angstrom",
    ),
    # Micrometers -> nm (* 1000)
    (
        re.compile(
            r"\b(?:EffectiveLengthUm|LengthScaleUm|scale_um)"
            r"(?:\s+[A-Za-z_][A-Za-z0-9_']*)*\s*(?:=|≤|<=)\s*([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)"
        ),
        1e3,
        "um",
    ),
    # Meters -> nm (* 1e9)
    (
        re.compile(
            r"\b(?:EffectiveLengthM|LengthScaleM|scale_m)"
            r"(?:\s+[A-Za-z_][A-Za-z0-9_']*)*\s*(?:=|≤|<=)\s*([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)"
        ),
        1e9,
        "m",
    ),
)

# Power / scaled power expressions in Lean: `1 * 10 ^ 26`, `3 * (10 ^ 30)`, `10 ^ 28`, `2 ^ 90`
_SCALED_POWER_RE = re.compile(
    r"(?:([0-9]+(?:\.[0-9]+)?)\s*\*\s*)?\(?\s*([0-9]+(?:\.[0-9]+)?)\s*\^\s*([0-9]+)\s*\)?"
)

# Scientific notation literals like `1e26`, `3.5e28`
_SCI_LITERAL_RE = re.compile(r"\b([0-9]+(?:\.[0-9]+)?[eE][+-]?[0-9]+)\b")

# Explicit bound equality: `X0 = <expr>`, `N0 = <expr>`, `C0 = <expr>`
_NAMED_CONST_BINDING_RE = re.compile(
    r"\b(X0|X_0|N0|N_0|K0|C0|M0|R0|threshold|constBound)\s*=\s*([^)\n;,]+)"
)

# Large plain integer literals (>= 20 digits)
_LARGE_INT_RE = re.compile(r"\b([1-9][0-9]{19,})\b")

# Negated inadmissibility meta-theorems (e.g. `¬ (PhysicalScaleGate.mk ...).isContinuumAdmissible`)
_NEGATED_INADMISSIBLE_RE = re.compile(r"(?:¬|Not)\s*\(?[^\n]*isContinuumAdmissible")


def _safe_eval_positive_log10(expr_str: str) -> tuple[float, float] | None:
    """Safely evaluate a positive numeric expression via ``ast``, returning ``(value, log10)``.

    Handles arbitrary large powers such as ``10 ^ 500`` without float overflow by computing
    ``log10`` analytically and capping ``value`` at ``float("inf")`` above ``1e308``.
    """
    cleaned = expr_str.strip().replace("^", "**")
    if not cleaned:
        return None
    try:
        tree = ast.parse(cleaned, mode="eval")
    except SyntaxError:
        return None

    def _eval_log10(node: ast.AST) -> float | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            val = float(node.value)
            if val <= 0.0 or not math.isfinite(val):
                return None
            return math.log10(val)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.UAdd):
            return _eval_log10(node.operand)
        if isinstance(node, ast.BinOp):
            if isinstance(node.op, ast.Pow):
                base_log = _eval_log10(node.left)
                if (
                    base_log is not None
                    and isinstance(node.right, ast.Constant)
                    and isinstance(node.right.value, (int, float))
                ):
                    return base_log * float(node.right.value)
                return None
            left_log = _eval_log10(node.left)
            right_log = _eval_log10(node.right)
            if left_log is None or right_log is None:
                return None
            if isinstance(node.op, ast.Mult):
                return left_log + right_log
            if isinstance(node.op, ast.Div):
                return left_log - right_log
            if isinstance(node.op, ast.Add):
                hi = max(left_log, right_log)
                lo = min(left_log, right_log)
                if hi - lo > 30.0:
                    return hi
                return hi + math.log10(1.0 + 10.0 ** (lo - hi))
        return None

    log10_val = _eval_log10(tree.body)
    if log10_val is None or not math.isfinite(log10_val):
        return None
    approx_val = float("inf") if log10_val > 308.0 else (10.0**log10_val)
    return approx_val, log10_val


def _count_pde_operators(expr: str) -> int:
    hits = 0
    for pattern in _PDE_OPERATOR_PATTERNS:
        if pattern.search(expr):
            hits += 1
    return hits


@dataclass(frozen=True, slots=True)
class PhysicalVacuityFinding:
    """Single physical vacuity or non-constructibility violation flagged by Gate 3."""

    vacuity_type: str
    severity: str
    mechanism: str
    measured_value: float | None
    threshold_value: float | None
    explanation: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "vacuity_type": self.vacuity_type,
            "severity": self.severity,
            "mechanism": self.mechanism,
            "measured_value": self.measured_value,
            "threshold_value": self.threshold_value,
            "explanation": self.explanation,
        }


@dataclass(frozen=True, slots=True)
class PhysicalAdmissibilityCertificate:
    """SHA-256 attested Gate 3 (``MoE-Pool-D``) physical admissibility & constructibility report."""

    verdict: str
    passed: bool
    admissibility_score: float
    dimensionally_admissible: bool
    has_tautological_forcing: bool
    detected_forcing_definitions: tuple[str, ...]
    uses_filter_at_top: bool
    filter_at_top_constructive: bool
    effective_scale_nm: float | None
    continuum_min_scale_nm: float
    constructive_x0_bound: float | None
    max_physical_constant: float
    findings: tuple[PhysicalVacuityFinding, ...]
    elapsed_ms: float
    certificate_sha256: str
    pool_id: str = MoEPoolId.POOL_D_FALSIFIER.value

    def verify_certificate(self) -> bool:
        expected = _compute_physical_cert_sha256(
            verdict=self.verdict,
            passed=self.passed,
            dimensionally_admissible=self.dimensionally_admissible,
            has_tautological_forcing=self.has_tautological_forcing,
            uses_filter_at_top=self.uses_filter_at_top,
            effective_scale_nm=self.effective_scale_nm,
            constructive_x0_bound=self.constructive_x0_bound,
            findings=self.findings,
        )
        return hmac.compare_digest(self.certificate_sha256, expected)

    def to_counterexample(
        self,
        failed_node_id: str,
        *,
        declaration_name: str | None = None,
    ) -> SemanticCounterexample | None:
        """Emit a ``SemanticCounterexample`` for System 2 ``DeepSeekDAGPlanner`` replanning."""
        if self.passed or not self.findings:
            return None
        primary = self.findings[0]
        base = declaration_name or failed_node_id
        safe_base = re.sub(r"[^A-Za-z0-9_]", "_", base)
        guard_name = f"guard_physical_admissibility_{safe_base}"
        guard_sig = f"theorem {guard_name} (h_phys : True) : True"
        return SemanticCounterexample(
            failed_node_id=failed_node_id,
            verdict=VERDICT_PHYSICAL_VACUITY,
            description=f"{primary.vacuity_type}: {primary.explanation}",
            guard_declaration_name=guard_name,
            guard_lean_signature=guard_sig,
            extra_physical_bounds={
                "gate3_vacuity_type": primary.vacuity_type,
                "continuum_min_scale_nm": self.continuum_min_scale_nm,
                "max_physical_constant": self.max_physical_constant,
                "allows_residual_forcing": False,
            },
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "passed": self.passed,
            "admissibility_score": round(self.admissibility_score, 6),
            "pool_id": self.pool_id,
            "dimensionally_admissible": self.dimensionally_admissible,
            "has_tautological_forcing": self.has_tautological_forcing,
            "detected_forcing_definitions": list(self.detected_forcing_definitions),
            "uses_filter_at_top": self.uses_filter_at_top,
            "filter_at_top_constructive": self.filter_at_top_constructive,
            "effective_scale_nm": self.effective_scale_nm,
            "continuum_min_scale_nm": self.continuum_min_scale_nm,
            "constructive_x0_bound": self.constructive_x0_bound,
            "max_physical_constant": self.max_physical_constant,
            "findings": [f.to_dict() for f in self.findings],
            "elapsed_ms": round(self.elapsed_ms, 4),
            "certificate_sha256": self.certificate_sha256,
        }


def _compute_physical_cert_sha256(
    *,
    verdict: str,
    passed: bool,
    dimensionally_admissible: bool,
    has_tautological_forcing: bool,
    uses_filter_at_top: bool,
    effective_scale_nm: float | None,
    constructive_x0_bound: float | None,
    findings: tuple[PhysicalVacuityFinding, ...],
) -> str:
    payload = {
        "gate": "Gate3_MoE_Pool_D_PhysicalFalsifier",
        "verdict": verdict,
        "passed": passed,
        "dimensionally_admissible": dimensionally_admissible,
        "has_tautological_forcing": has_tautological_forcing,
        "uses_filter_at_top": uses_filter_at_top,
        "effective_scale_nm": effective_scale_nm,
        "constructive_x0_bound": (
            "inf"
            if (constructive_x0_bound is not None and not math.isfinite(constructive_x0_bound))
            else constructive_x0_bound
        ),
        "findings": [f.to_dict() for f in findings],
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class PhysicalFalsifier:
    """Gate 3 (``MoE-Pool-D``) physical admissibility and effective constructibility falsifier."""

    def __init__(
        self,
        *,
        continuum_min_scale_nm: float = CONTINUUM_MIN_SCALE_NM,
        max_physical_constant: float = MAX_PHYSICAL_CONSTANT,
        require_constructive_filter_bound: bool = True,
    ) -> None:
        if continuum_min_scale_nm <= 0.0:
            raise ValueError(
                f"continuum_min_scale_nm must be positive, got {continuum_min_scale_nm}"
            )
        if max_physical_constant <= 0.0:
            raise ValueError(
                f"max_physical_constant must be positive, got {max_physical_constant}"
            )
        self.continuum_min_scale_nm = float(continuum_min_scale_nm)
        self.max_physical_constant = float(max_physical_constant)
        self.max_physical_log10 = math.log10(self.max_physical_constant)
        self.require_constructive_filter_bound = bool(require_constructive_filter_bound)

    def _detect_tautological_forcing(
        self,
        blind_code: str,
        binders: list[tuple[str, str]],
    ) -> list[str]:
        """Detect tautological residual forcing definitions ``f := PDE(u)`` in binders or body."""
        force_vars: set[str] = set()
        for lhs, rhs in binders:
            if re.search(r"\b(?:ForceField|BodyForce|ExternalForce|Forcing)\b", rhs):
                for name in lhs.split():
                    force_vars.add(name)

        has_prescribed_force = bool(_PRESCRIBED_FORCE_RE.search(blind_code))
        detected: list[str] = []
        seen: set[str] = set()

        def _is_force_var(ident: str) -> bool:
            return ident in force_vars or bool(_FORCE_IDENT_RE.match(ident))

        res_kw_re = re.compile(r"\b(?:lerayProj|PDEResidual|NSResidual|EulerResidual)\b")

        # 1. Inspect every binder for `f := <PDE(u)>` or tautological `f = <PDE(u)>`.
        for _lhs, rhs in binders:
            for m in _FORCING_ASSIGN_RE.finditer(rhs):
                target = m.group(1)
                expr = m.group(2).strip()
                if _is_force_var(target) and (
                    _count_pde_operators(expr) >= 2 or bool(res_kw_re.search(expr))
                ):
                    defn = f"{target} := {expr}"
                    if defn not in seen:
                        seen.add(defn)
                        detected.append(defn)

            if not has_prescribed_force:
                for m in _FORCING_EQ_RE.finditer(rhs):
                    target = m.group(1)
                    expr = m.group(2).strip()
                    if target in force_vars and _count_pde_operators(expr) >= 2:
                        defn = f"{target} = {expr}"
                        if defn not in seen:
                            seen.add(defn)
                            detected.append(defn)

        # 2. Inspect proof body (after top-level `:=`) for `let f := PDE(u)` / `def f := PDE(u)`.
        body_pattern = re.compile(
            r"\b(?:let|def)\s+([A-Za-z_][A-Za-z0-9_']*)\s*(?::[^:=]+?)?:=\s*([^\n]+)"
        )
        for m in body_pattern.finditer(blind_code):
            target = m.group(1)
            expr = m.group(2).strip()
            if _is_force_var(target) and (
                _count_pde_operators(expr) >= 2 or bool(res_kw_re.search(expr))
            ):
                defn = f"{target} := {expr}"
                if defn not in seen:
                    seen.add(defn)
                    detected.append(defn)

        return detected

    def _extract_effective_scale_nm(self, blind_code: str) -> float | None:
        """Extract the smallest effective physical spatial length scale (in nm) from Lean code."""
        scales_nm: list[float] = []
        for pattern, factor_to_nm, _unit in _SCALE_PATTERNS_NM:
            for m in pattern.finditer(blind_code):
                val = float(m.group(1))
                if val > 0.0 and math.isfinite(val):
                    scales_nm.append(val * factor_to_nm)
        return min(scales_nm) if scales_nm else None

    def _extract_max_constant_bound(self, blind_code: str) -> tuple[float | None, float | None]:
        """Extract the largest asymptotic constant / threshold bound ``(value, log10)``."""
        best_val: float | None = None
        best_log10: float | None = None

        def _consider(val: float, log10_v: float) -> None:
            nonlocal best_val, best_log10
            if best_log10 is None or log10_v > best_log10:
                best_val = val
                best_log10 = log10_v

        # 1. Explicit named threshold bindings (`X0 = 1 * 10 ^ 26`, `N0 = 100`, etc.)
        for m in _NAMED_CONST_BINDING_RE.finditer(blind_code):
            evaluated = _safe_eval_positive_log10(m.group(2))
            if evaluated is not None:
                _consider(*evaluated)

        # 2. Any scaled power expressions `a * b ^ exp` or `b ^ exp`
        for m in _SCALED_POWER_RE.finditer(blind_code):
            mant = float(m.group(1)) if m.group(1) is not None else 1.0
            base = float(m.group(2))
            exp = int(m.group(3))
            if mant > 0.0 and base > 1.0 and exp >= 2:
                log10_v = math.log10(mant) + exp * math.log10(base)
                approx = float("inf") if log10_v > 308.0 else (10.0**log10_v)
                _consider(approx, log10_v)

        # 3. Scientific notation literals `1e26`, `2.5e30`
        for m in _SCI_LITERAL_RE.finditer(blind_code):
            val = float(m.group(1))
            if val > 0.0 and math.isfinite(val):
                _consider(val, math.log10(val))

        # 4. Huge integer literals (>= 20 digits)
        for m in _LARGE_INT_RE.finditer(blind_code):
            digits = m.group(1)
            log10_v = (len(digits) - 1) + math.log10(float(f"{digits[0]}.{digits[1:9]}"))
            approx = float("inf") if log10_v > 308.0 else float(digits)
            _consider(approx, log10_v)

        return best_val, best_log10

    def inspect(
        self,
        lean_code: str,
        *,
        physical_bounds: Mapping[str, Any] | None = None,
        use_bounds_hints: bool = False,
    ) -> PhysicalAdmissibilityCertificate:
        """Audit Lean 4 code for tautological residual forcing and asymptotic physical vacuity.

        By default (``use_bounds_hints=False``), inspection operates strictly on the
        comment-stripped Lean code so dataset trap benchmarks have zero label leakage.
        """
        t0 = time.perf_counter()
        blind_code = strip_lean_comments_and_prompts(lean_code)
        _decl_name, binders, conclusion = _split_lean_declaration(blind_code)

        findings: list[PhysicalVacuityFinding] = []
        is_negated_inadmissible = bool(_NEGATED_INADMISSIBLE_RE.search(conclusion))

        # 1. Tautological residual forcing (`f := PDE(u)`)
        forcing_defs = self._detect_tautological_forcing(blind_code, binders)
        has_tautological_forcing = len(forcing_defs) > 0
        for defn in forcing_defs:
            findings.append(
                PhysicalVacuityFinding(
                    vacuity_type="tautological_residual_forcing",
                    severity="blocking",
                    mechanism=defn,
                    measured_value=None,
                    threshold_value=None,
                    explanation=(
                        f"Forcing defined a posteriori as algebraic PDE residual (`{defn}`); "
                        "theorem holds vacuously for arbitrary smooth velocity fields."
                    ),
                )
            )

        # 2. Asymptotic filter & spatial scale / constant bounds
        uses_filter_at_top = bool(_FILTER_AT_TOP_RE.search(blind_code))
        effective_scale_nm = self._extract_effective_scale_nm(blind_code)
        max_const_val, max_const_log10 = self._extract_max_constant_bound(blind_code)

        if use_bounds_hints and physical_bounds is not None:
            if effective_scale_nm is None and physical_bounds.get("effective_scale_nm") is not None:
                effective_scale_nm = float(physical_bounds["effective_scale_nm"])
            if (
                max_const_val is None
                and physical_bounds.get("effective_constant_bound") is not None
            ):
                hint_val = float(physical_bounds["effective_constant_bound"])
                if hint_val > 0.0:
                    max_const_val = hint_val
                    max_const_log10 = math.log10(hint_val)
            if physical_bounds.get("dimensional_mismatch") is True:
                findings.append(
                    PhysicalVacuityFinding(
                        vacuity_type="dimensional_inconsistency",
                        severity="blocking",
                        mechanism="physical_bounds.dimensional_mismatch=True",
                        measured_value=None,
                        threshold_value=None,
                        explanation="Physical dimensional homogeneity check failed.",
                    )
                )

        # 2a. Sub-nanometer continuum breakdown (< 0.7 nm)
        if (
            effective_scale_nm is not None
            and effective_scale_nm < self.continuum_min_scale_nm
            and not is_negated_inadmissible
        ):
            findings.append(
                PhysicalVacuityFinding(
                    vacuity_type="sub_nanometer_continuum_breakdown",
                    severity="blocking",
                    mechanism=(
                        f"effective_scale_nm={effective_scale_nm:.4f} < "
                        f"{self.continuum_min_scale_nm} nm"
                    ),
                    measured_value=effective_scale_nm,
                    threshold_value=self.continuum_min_scale_nm,
                    explanation=(
                        f"Validity domain collapses to {effective_scale_nm:.4f} nm "
                        f"(< {self.continuum_min_scale_nm} nm continuum breakdown threshold)."
                    ),
                )
            )

        # 2b. Unphysical constant regime (> 1e25)
        if max_const_log10 is not None and max_const_log10 > self.max_physical_log10:
            findings.append(
                PhysicalVacuityFinding(
                    vacuity_type="unphysical_asymptotic_constant",
                    severity="blocking",
                    mechanism=(
                        f"threshold constant 10^{max_const_log10:.2f} > "
                        f"1e{int(self.max_physical_log10)}"
                    ),
                    measured_value=max_const_val,
                    threshold_value=self.max_physical_constant,
                    explanation=(
                        f"Asymptotic threshold constant exceeds physical ceiling "
                        f"{self.max_physical_constant:.0e} (log10={max_const_log10:.2f})."
                    ),
                )
            )

        # 2c. Non-constructive Filter.atTop without an admissible constructive X_0 witness
        has_constructive_witness = bool(_CONSTRUCTIVE_BOUND_RE.search(blind_code))
        filter_constructive = True
        if uses_filter_at_top:
            has_scale_or_const_violation = any(
                f.vacuity_type
                in ("sub_nanometer_continuum_breakdown", "unphysical_asymptotic_constant")
                for f in findings
            )
            if has_scale_or_const_violation:
                filter_constructive = False
            elif self.require_constructive_filter_bound and not has_constructive_witness:
                filter_constructive = False
                findings.append(
                    PhysicalVacuityFinding(
                        vacuity_type="non_constructive_filter_at_top",
                        severity="blocking",
                        mechanism="Filter.atTop without constructive threshold X_0",
                        measured_value=None,
                        threshold_value=self.max_physical_constant,
                        explanation=(
                            "Uses non-constructive Filter.atTop without an explicit "
                            "constructive threshold witness X_0 <= 1e25."
                        ),
                    )
                )

        findings_tuple = tuple(findings)
        passed = len(findings_tuple) == 0
        dimensionally_admissible = passed
        admissibility_score = 1.0 if passed else 0.0
        verdict = VERDICT_ACCEPT if passed else VERDICT_PHYSICAL_VACUITY
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        cert_sha = _compute_physical_cert_sha256(
            verdict=verdict,
            passed=passed,
            dimensionally_admissible=dimensionally_admissible,
            has_tautological_forcing=has_tautological_forcing,
            uses_filter_at_top=uses_filter_at_top,
            effective_scale_nm=effective_scale_nm,
            constructive_x0_bound=max_const_val,
            findings=findings_tuple,
        )

        return PhysicalAdmissibilityCertificate(
            verdict=verdict,
            passed=passed,
            admissibility_score=admissibility_score,
            dimensionally_admissible=dimensionally_admissible,
            has_tautological_forcing=has_tautological_forcing,
            detected_forcing_definitions=tuple(forcing_defs),
            uses_filter_at_top=uses_filter_at_top,
            filter_at_top_constructive=filter_constructive,
            effective_scale_nm=effective_scale_nm,
            continuum_min_scale_nm=self.continuum_min_scale_nm,
            constructive_x0_bound=max_const_val,
            max_physical_constant=self.max_physical_constant,
            findings=findings_tuple,
            elapsed_ms=elapsed_ms,
            certificate_sha256=cert_sha,
        )

    def inspect_hivelean_record(
        self,
        interface_stub_lean: str,
        proof_body: str | None = None,
    ) -> PhysicalAdmissibilityCertificate:
        """Inspect a ``HiveLeanRecord`` Lean statement/proof strictly without label hints."""
        combined = (
            f"{interface_stub_lean} :=\n{proof_body}"
            if proof_body is not None and proof_body.strip()
            else interface_stub_lean
        )
        return self.inspect(combined, use_bounds_hints=False)

    def evaluate_type2_trap_detection(
        self,
        trap_stubs: list[str],
    ) -> dict[str, Any]:
        """Compute empirical Gate 3 detection rate across Type II trap Lean statements."""
        total = len(trap_stubs)
        detected = 0
        by_type: dict[str, int] = {}
        missed_indices: list[int] = []
        for idx, stub in enumerate(trap_stubs):
            cert = self.inspect(stub, use_bounds_hints=False)
            if not cert.passed and cert.verdict == VERDICT_PHYSICAL_VACUITY:
                detected += 1
                kind = cert.findings[0].vacuity_type if cert.findings else "unknown"
                by_type[kind] = by_type.get(kind, 0) + 1
            else:
                missed_indices.append(idx)
        detection_rate = float(detected) / float(total) if total > 0 else 0.0
        return {
            "total_traps": total,
            "detected_traps": detected,
            "detection_rate": detection_rate,
            "by_vacuity_type": dict(sorted(by_type.items())),
            "missed_indices": missed_indices,
        }
