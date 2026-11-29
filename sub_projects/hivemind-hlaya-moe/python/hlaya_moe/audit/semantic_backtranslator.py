"""Gate 2 — MoE-Pool-C Blind Semantic Back-Translator & Hypothesis Graph Comparator.

Implements Spec Section 2.2, 4.2, and 5 (Rule 02 — Gate 2: Anti-"Lost in Translation"):
- Operates strictly blind to the original user prompt and Lean comments by stripping all
  Lean line comments (``--``), nested block comments (``/- ... -/``), and LaTeX comment
  lines (``%``) prior to formal hypothesis graph extraction (``H_lean``) and natural-language
  back-translation.
- Extracts structured hypothesis graphs ``H_source`` (from LaTeX / mathematical specification)
  and ``H_lean`` (from formal Lean 4 binders and return types), then compares them to detect:
  1. Silent Sobolev regularity strengthening (e.g. ``m + 4 -> m + 5``, ``H^{k} -> H^{k+1}``).
  2. Altered or strengthened Holder exponents (e.g. ``C^{k, 1/3} -> C^{k, 2/3}``).
  3. Postulated external structures (e.g. ``(pf : PhysicalFields u0 Re)`` injected instead of
     constructive derivation from initial data).
  4. Supernumerary domain-strengthening preconditions.
- Emits ``[REJECT_SEMANTIC_DRIFT]`` with a structured ``SemanticCounterexample`` consumable by
  System 2 ``DeepSeekDAGPlanner.replan_with_counterexample``.
"""

from __future__ import annotations

import ast
import hashlib
import hmac
import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from hlaya_moe.curation import (
    VERDICT_SEMANTIC_DRIFT,
    strip_lean_comments,
)
from hlaya_moe.orchestrator.deepseek_dag import SemanticCounterexample
from hlaya_moe.orchestrator.openlaya import MoEPoolId

VERDICT_ACCEPT: str = "ACCEPT"
GATE2_MIN_FIDELITY_SCORE: float = 0.70

# Known postulated external field/solution witness structures from Spec Section 2.2
# and the NavierStokesAndEuler audit.
POSTULATED_STRUCTURE_NAMES: frozenset[str] = frozenset(
    {
        "PhysicalFields",
        "ExternalFields",
        "AssumedFields",
        "PostulatedFields",
        "OracleFields",
        "SolutionFields",
        "SmoothSolutionWitness",
        "LerayHopfWitness",
        "GlobalRegularityWitness",
        "ConstructedSolution",
        "ExternalSolutionBundle",
        "AprioriSolution",
        "ExistenceOracle",
    }
)

# Primitive or standard mathematical datum types that are legitimate inputs, not hidden
# postulated solution structures.
STANDARD_DATUM_TYPES: frozenset[str] = frozenset(
    {
        "Nat",
        "Int",
        "Real",
        "Float",
        "Rat",
        "Bool",
        "Prop",
        "Type",
        "Sort",
        "VelocityField",
        "SmoothVelocityField",
        "VorticityField",
        "PressureField",
        "ForceField",
        "SobolevRegularity",
        "HolderRegularity",
        "Torus3",
        "SpaceR3",
        "Torus2",
        "SpaceR2",
        "ChunkPackageMetrics",
        "WorkerVramBudget",
        "PhysicalScaleGate",
        "FltLeafBound",
    }
)

_LEAN_DECL_PREFIX_RE = re.compile(
    r"^\s*(?:(?:private|protected|noncomputable|scoped)\s+)*"
    r"(theorem|lemma|def|abbrev|example)\s+([A-Za-z_][A-Za-z0-9_'.]*)"
)

# Source LaTeX Sobolev patterns: H^{1+4}, H^{m+4}, H^(m+4), H^5, W^{m+4, 2}
_SOURCE_SOBOLEV_RE = re.compile(
    r"\b(?:H|W)\s*\^\s*(?:\{\s*([^}]+?)\s*\}|\(\s*([^)]+?)\s*\)|([0-9]+|[A-Za-z]))"
)

# Source LaTeX Holder patterns: C^{1,1/3}, C^{2, 1/4}, C^(1,1/3), C^{1, \frac{1}{3}}
_SOURCE_HOLDER_FRAC_RE = re.compile(
    r"\bC\s*\^\s*[\{\(]\s*([0-9]+)\s*,\s*"
    r"(?:\\frac\s*\{\s*([0-9]+)\s*\}\s*\{\s*([0-9]+)\s*\}|([0-9]+)\s*/\s*([0-9]+)|([0-9]+\.[0-9]+))"
    r"\s*[\}\)]"
)

# Source explicit Holder phrasing without C^{k,a}, e.g. "Holder exponent 1/3" or "alpha = 1/3"
_SOURCE_HOLDER_ALT_RE = re.compile(
    r"(?:H[oö]lder\s+exponent|exponent\s+\\?alpha)\s*(?:=|is|of)?\s*([0-9]+)\s*/\s*([0-9]+)",
    re.IGNORECASE,
)

# Source "without extra field postulates" / constructive requirement cues
_SOURCE_NO_POSTULATE_RE = re.compile(
    r"(?:without\s+(?:extra|external|additional)\s+(?:field\s+)?postulates"
    r"|directly\s+from\s+(?:smooth\s+)?initial\s+dat(?:a|um)"
    r"|constructive\s+existence\s+from\s+initial\s+dat(?:a|um))",
    re.IGNORECASE,
)

# Lean Sobolev predicate patterns in binders or conclusions
_LEAN_SOBOLEV_RE = re.compile(
    r"\b(?:SobolevRegularity|SobolevSpace|HasSobolevReg|MemSobolev|InSobolev)\s+"
    r"([A-Za-z_][A-Za-z0-9_']*)\s+"
    r"(?:\(\s*([^)]+?)\s*\)|([0-9]+|[A-Za-z_][A-Za-z0-9_']*))"
)
_LEAN_ENERGY_ORDER_RE = re.compile(
    r"\bEnergyBounded\s+[A-Za-z_][A-Za-z0-9_']*\s+[A-Za-z0-9_']+\s+[A-Za-z0-9_']+\s+"
    r"(?:\(\s*([^)]+?)\s*\)|([0-9]+|[A-Za-z_][A-Za-z0-9_']*))"
)

# Lean Holder predicate patterns:
#   HolderRegularity omega 1 2 3   OR   HolderRegularity omega 1 (2 / 3)
_LEAN_HOLDER_3ARG_RE = re.compile(
    r"\b(?:HolderRegularity|HolderSpace|HasHolderReg|HolderControl)\s+"
    r"([A-Za-z_][A-Za-z0-9_']*)\s+([0-9]+)\s+([0-9]+)\s+([0-9]+)\b"
)
_LEAN_HOLDER_FRAC_RE = re.compile(
    r"\b(?:HolderRegularity|HolderSpace|HasHolderReg|HolderControl)\s+"
    r"([A-Za-z_][A-Za-z0-9_']*)\s+([0-9]+)\s*\(\s*([0-9]+)\s*/\s*([0-9]+)\s*\)"
)
_LEAN_VORTICITY_BOUND_RE = re.compile(
    r"\bVorticitySupBound\s+[A-Za-z_][A-Za-z0-9_']*\s+[A-Za-z0-9_']+\s+"
    r"([0-9]+)\s+([0-9]+)\s+([0-9]+)\b"
)

# Lean binder head identifier (capitalized type constructor applied to arguments)
_LEAN_STRUCT_HEAD_RE = re.compile(r"^([A-Z][A-Za-z0-9_']*)(?:\s+(.+))?$")


@dataclass(frozen=True, slots=True)
class LinearOrderExpr:
    """Normalized representation of an integer/symbolic regularity order ``coeff * var + const``."""

    var: str | None
    coeff: int
    const: int
    raw: str

    def as_numeric(self) -> int | None:
        return self.const if self.var is None else None

    def as_tuple(self) -> tuple[str | None, int, int]:
        return (self.var, self.coeff, self.const)

    def strictly_greater_than(self, other: LinearOrderExpr) -> bool:
        """Return True iff ``self > other`` holds identically (numeric or symbolic)."""
        if self.var is None and other.var is None:
            return self.const > other.const
        if self.var == other.var and self.coeff == other.coeff:
            return self.const > other.const
        return False

    def display(self) -> str:
        if self.var is None:
            return f"{self.raw} (order={self.const})"
        if self.coeff == 1:
            return f"{self.var}+{self.const}" if self.const >= 0 else f"{self.var}{self.const}"
        return f"{self.coeff}*{self.var}+{self.const}"


def parse_linear_order_expr(raw: str) -> LinearOrderExpr | None:
    """Safely parse a linear integer/symbolic regularity expression via Python ``ast``."""
    cleaned = raw.strip()
    if "," in cleaned:
        # Handle Sobolev W^{k, p}: regularity derivative order is the first index.
        cleaned = cleaned.split(",", 1)[0].strip()
    if not cleaned:
        return None
    # Strip surrounding LaTeX braces if present.
    cleaned = cleaned.replace("{", "(").replace("}", ")")
    try:
        tree = ast.parse(cleaned, mode="eval")
    except SyntaxError:
        return None

    def _eval_node(node: ast.AST) -> tuple[str | None, int, int] | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, int):
            return (None, 0, int(node.value))
        if isinstance(node, ast.Name) and node.id.isidentifier():
            return (node.id, 1, 0)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            sub = _eval_node(node.operand)
            if sub is None:
                return None
            v, c, k = sub
            return (v, c, k) if isinstance(node.op, ast.UAdd) else (v, -c, -k)
        if isinstance(node, ast.BinOp):
            left = _eval_node(node.left)
            right = _eval_node(node.right)
            if left is None or right is None:
                return None
            lv, lc, lk = left
            rv, rc, rk = right
            if isinstance(node.op, ast.Add):
                if lv is None:
                    return (rv, rc, lk + rk)
                if rv is None:
                    return (lv, lc, lk + rk)
                if lv == rv:
                    return (lv, lc + rc, lk + rk)
                return None
            if isinstance(node.op, ast.Sub):
                if lv is None:
                    return (rv, -rc, lk - rk)
                if rv is None:
                    return (lv, lc, lk - rk)
                if lv == rv:
                    return (lv, lc - rc, lk - rk)
                return None
            if isinstance(node.op, ast.Mult):
                if lv is None:
                    return (rv, lk * rc, lk * rk)
                if rv is None:
                    return (lv, lc * rk, lk * rk)
                return None
        return None

    parsed = _eval_node(tree.body)
    if parsed is None:
        return None
    var, coeff, const = parsed
    if coeff == 0:
        var = None
    return LinearOrderExpr(var=var, coeff=coeff, const=const, raw=raw.strip())


def strip_lean_comments_and_prompts(raw_text: str) -> str:
    """Strip Lean comments, LaTeX ``%`` prompt lines, and verdict banners for blind auditing.

    Ensures ``MoE-Pool-C`` never sees the original user prompt, LaTeX theorem comment,
    or ground-truth verdict annotation when building ``H_lean`` and back-translating.
    """
    filtered_lines: list[str] = []
    for line in raw_text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("%"):
            continue
        if stripped.startswith("#") and not stripped.startswith("#print"):
            continue
        filtered_lines.append(line)
    no_latex = "\n".join(filtered_lines)
    no_comments = strip_lean_comments(no_latex)
    # Normalize blank lines while preserving Lean structure.
    clean_lines = [ln.rstrip() for ln in no_comments.splitlines() if ln.strip()]
    return "\n".join(clean_lines)


def extract_clean_source_prompt_from_record(raw_utf8_bytes: bytes) -> str:
    """Extract only mathematical specification prose from a HiveLean record's raw bytes.

    Deliberately excludes ``% NS-Trap ...`` metadata headers and ``-- Verdict: ...``
    annotations so semantic drift detection has zero label leakage.
    """
    text = raw_utf8_bytes.decode("utf-8")
    spec_lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("%"):
            continue
        body = stripped.lstrip("%").strip()
        # Exclude dataset trap banner lines (e.g. "NS-Trap Type I-A #000 ...").
        if re.match(r"^NS-Trap\b", body, re.IGNORECASE):
            continue
        if body.lower().startswith("theorem:"):
            body = body[len("theorem:") :].strip()
        spec_lines.append(body)
    return " ".join(spec_lines).strip()


def _split_lean_declaration(lean_code: str) -> tuple[str | None, list[tuple[str, str]], str]:
    """Parse a comment-stripped Lean declaration into ``(decl_name, binders, conclusion)``.

    Binders are returned as ``(binder_names, binder_type_expr)`` tuples extracted strictly
    from balanced top-level ``(...)``, ``{...}``, and ``[...]`` groups before the top-level
    return-type ``:``.
    """
    # Locate the first theorem/lemma/def/abbrev/example header.
    header_start = 0
    decl_name: str | None = None
    match = re.search(
        r"(?:^|\n)\s*(?:(?:private|protected|noncomputable|scoped)\s+)*"
        r"(?:theorem|lemma|def|abbrev|example)\s+([A-Za-z_][A-Za-z0-9_'.]*)",
        lean_code,
    )
    if match is not None:
        decl_name = match.group(1)
        header_start = match.end()

    # Extract header slice up to top-level `:=`.
    rest = lean_code[header_start:]
    depth = 0
    assign_idx = len(rest)
    i = 0
    n = len(rest)
    while i < n:
        ch = rest[i]
        if ch == '"':
            i += 1
            while i < n:
                if rest[i] == "\\" and i + 1 < n:
                    i += 2
                elif rest[i] == '"':
                    i += 1
                    break
                else:
                    i += 1
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == ":" and depth == 0 and i + 1 < n and rest[i + 1] == "=":
            assign_idx = i
            break
        i += 1

    sig_part = rest[:assign_idx]

    # Walk sig_part collecting top-level binder groups until the top-level return `:`.
    binders: list[tuple[str, str]] = []
    conclusion = ""
    i = 0
    m = len(sig_part)
    while i < m:
        ch = sig_part[i]
        if ch.isspace():
            i += 1
            continue
        if ch in "([{":
            expected_close = {"(": ")", "[": "]", "{": "}"}[ch]
            start_b = i + 1
            b_depth = 1
            i += 1
            while i < m and b_depth > 0:
                if sig_part[i] == '"':
                    i += 1
                    while i < m:
                        if sig_part[i] == "\\" and i + 1 < m:
                            i += 2
                        elif sig_part[i] == '"':
                            i += 1
                            break
                        else:
                            i += 1
                    continue
                if sig_part[i] in "([{":
                    b_depth += 1
                elif sig_part[i] in ")]}":
                    b_depth -= 1
                    if b_depth == 0 and sig_part[i] == expected_close:
                        break
                i += 1
            inner = sig_part[start_b:i].strip()
            i += 1  # consume closing delimiter
            # Split binder on first top-level `:` (not `:=`).
            colon_pos = _find_top_level_single_colon(inner)
            if colon_pos is not None:
                lhs = inner[:colon_pos].strip()
                rhs = inner[colon_pos + 1 :].strip()
                binders.append((lhs, rhs))
            elif inner:
                binders.append(("_inst", inner))
            continue
        if ch == ":" and (i + 1 >= m or sig_part[i + 1] != "="):
            conclusion = sig_part[i + 1 :].strip()
            break
        i += 1

    return decl_name, binders, conclusion


def _find_top_level_single_colon(text: str) -> int | None:
    depth = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            i += 1
            while i < n:
                if text[i] == "\\" and i + 1 < n:
                    i += 2
                elif text[i] == '"':
                    i += 1
                    break
                else:
                    i += 1
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == ":" and depth == 0:
            if i + 1 < n and text[i + 1] == "=":
                i += 2
                continue
            return i
        i += 1
    return None


@dataclass(frozen=True, slots=True)
class HypothesisNode:
    """Typed node in a formal (``H_lean``) or specification (``H_source``) hypothesis graph."""

    node_id: str
    kind: str
    subject: str
    predicate: str
    raw_expression: str
    sobolev_order: LinearOrderExpr | None = None
    holder_order: int | None = None
    holder_exponent: tuple[int, int] | None = None
    structure_name: str | None = None
    depends_on: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "kind": self.kind,
            "subject": self.subject,
            "predicate": self.predicate,
            "raw_expression": self.raw_expression,
            "sobolev_order": (
                self.sobolev_order.display() if self.sobolev_order is not None else None
            ),
            "holder_order": self.holder_order,
            "holder_exponent": (
                f"{self.holder_exponent[0]}/{self.holder_exponent[1]}"
                if self.holder_exponent is not None
                else None
            ),
            "structure_name": self.structure_name,
            "depends_on": list(self.depends_on),
        }


@dataclass(frozen=True, slots=True)
class HypothesisEdge:
    """Directed dependency edge in a hypothesis graph."""

    source_id: str
    target_id: str
    relation: str

    def to_dict(self) -> dict[str, str]:
        return {
            "source_id": self.source_id,
            "target_id": self.target_id,
            "relation": self.relation,
        }


@dataclass(frozen=True, slots=True)
class HypothesisGraph:
    """Structured dependency graph of hypotheses extracted from source spec or Lean AST."""

    origin: str
    declaration_name: str | None
    nodes: tuple[HypothesisNode, ...]
    edges: tuple[HypothesisEdge, ...]
    conclusion_summary: str
    conclusion_sobolev_orders: tuple[LinearOrderExpr, ...] = ()
    conclusion_holder_specs: tuple[tuple[int, tuple[int, int]], ...] = ()
    forbids_extra_postulates: bool = False
    mentioned_structures: tuple[str, ...] = ()

    def sobolev_nodes(self) -> tuple[HypothesisNode, ...]:
        return tuple(n for n in self.nodes if n.kind == "sobolev_regularity")

    def holder_nodes(self) -> tuple[HypothesisNode, ...]:
        return tuple(n for n in self.nodes if n.kind == "holder_regularity")

    def postulated_structure_nodes(self) -> tuple[HypothesisNode, ...]:
        return tuple(n for n in self.nodes if n.kind == "postulated_structure")

    def to_dict(self) -> dict[str, Any]:
        return {
            "origin": self.origin,
            "declaration_name": self.declaration_name,
            "node_count": len(self.nodes),
            "edge_count": len(self.edges),
            "nodes": [n.to_dict() for n in self.nodes],
            "edges": [e.to_dict() for e in self.edges],
            "conclusion_summary": self.conclusion_summary,
            "conclusion_sobolev_orders": [o.display() for o in self.conclusion_sobolev_orders],
            "conclusion_holder_specs": [
                {"order": k, "exponent": f"{num}/{den}"}
                for k, (num, den) in self.conclusion_holder_specs
            ],
            "forbids_extra_postulates": self.forbids_extra_postulates,
            "mentioned_structures": list(self.mentioned_structures),
        }


@dataclass(frozen=True, slots=True)
class SemanticDriftFinding:
    """Concrete semantic drift violation detected when comparing ``H_lean`` against ``H_source``."""

    drift_type: str
    severity: str
    source_hypothesis: str
    lean_hypothesis: str
    supernumerary_precondition: str
    explanation: str

    def to_dict(self) -> dict[str, str]:
        return {
            "drift_type": self.drift_type,
            "severity": self.severity,
            "source_hypothesis": self.source_hypothesis,
            "lean_hypothesis": self.lean_hypothesis,
            "supernumerary_precondition": self.supernumerary_precondition,
            "explanation": self.explanation,
        }


@dataclass(frozen=True, slots=True)
class SemanticAuditReport:
    """Cryptographically attested Gate 2 (``MoE-Pool-C``) semantic fidelity audit report."""

    verdict: str
    passed: bool
    fidelity_score: float
    blind_lean_code: str
    backtranslated_statement: str
    h_source: HypothesisGraph
    h_lean: HypothesisGraph
    findings: tuple[SemanticDriftFinding, ...]
    elapsed_ms: float
    certificate_sha256: str
    pool_id: str = MoEPoolId.POOL_C_BACKTRANSLATOR.value

    def verify_certificate(self) -> bool:
        expected = _compute_semantic_cert_sha256(
            verdict=self.verdict,
            passed=self.passed,
            fidelity_score=self.fidelity_score,
            blind_lean_code=self.blind_lean_code,
            findings=self.findings,
        )
        return hmac.compare_digest(self.certificate_sha256, expected)

    def to_counterexample(self, failed_node_id: str) -> SemanticCounterexample | None:
        """Emit a ``SemanticCounterexample`` for System 2 ``DeepSeekDAGPlanner`` replanning."""
        if self.passed or not self.findings:
            return None
        primary = self.findings[0]
        base = self.h_lean.declaration_name or failed_node_id
        safe_base = re.sub(r"[^A-Za-z0-9_]", "_", base)
        guard_name = f"guard_semantic_fidelity_{safe_base}"
        guard_sig = (
            f"theorem {guard_name} (h_no_drift : True) : True"
        )
        return SemanticCounterexample(
            failed_node_id=failed_node_id,
            verdict=VERDICT_SEMANTIC_DRIFT,
            description=f"{primary.drift_type}: {primary.explanation}",
            guard_declaration_name=guard_name,
            guard_lean_signature=guard_sig,
            extra_physical_bounds={
                "gate2_drift_type": primary.drift_type,
                "gate2_supernumerary_precondition": primary.supernumerary_precondition,
            },
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "passed": self.passed,
            "fidelity_score": round(self.fidelity_score, 6),
            "pool_id": self.pool_id,
            "blind_lean_code": self.blind_lean_code,
            "backtranslated_statement": self.backtranslated_statement,
            "h_source": self.h_source.to_dict(),
            "h_lean": self.h_lean.to_dict(),
            "findings": [f.to_dict() for f in self.findings],
            "elapsed_ms": round(self.elapsed_ms, 4),
            "certificate_sha256": self.certificate_sha256,
        }


def _compute_semantic_cert_sha256(
    *,
    verdict: str,
    passed: bool,
    fidelity_score: float,
    blind_lean_code: str,
    findings: tuple[SemanticDriftFinding, ...],
) -> str:
    payload = {
        "gate": "Gate2_MoE_Pool_C_SemanticBackTranslator",
        "verdict": verdict,
        "passed": passed,
        "fidelity_score": round(fidelity_score, 6),
        "blind_lean_sha256": hashlib.sha256(blind_lean_code.encode("utf-8")).hexdigest(),
        "findings": [f.to_dict() for f in findings],
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _reduce_fraction(num: int, den: int) -> tuple[int, int]:
    if den <= 0:
        raise ValueError(f"Holder denominator must be positive, got {den}")
    frac = Fraction(num, den)
    return (frac.numerator, frac.denominator)


def _float_to_fraction(val_str: str) -> tuple[int, int]:
    frac = Fraction(val_str).limit_denominator(10_000)
    return (frac.numerator, frac.denominator)


class SemanticBackTranslator:
    """Gate 2 (``MoE-Pool-C``) blind semantic back-translator and hypothesis graph auditor."""

    def __init__(
        self,
        *,
        postulated_structures: frozenset[str] = POSTULATED_STRUCTURE_NAMES,
        min_fidelity_score: float = GATE2_MIN_FIDELITY_SCORE,
    ) -> None:
        self.postulated_structures = postulated_structures
        self.min_fidelity_score = float(min_fidelity_score)

    def extract_source_graph(self, source_spec: str) -> HypothesisGraph:
        """Extract hypothesis graph ``H_source`` from a LaTeX / natural-language specification."""
        text = source_spec.strip()
        if not text:
            return HypothesisGraph(
                origin="H_source",
                declaration_name=None,
                nodes=(),
                edges=(),
                conclusion_summary="",
            )

        nodes: list[HypothesisNode] = []
        edges: list[HypothesisEdge] = []
        seen_sobolev: set[tuple[str | None, int, int]] = set()
        seen_holder: set[tuple[int, tuple[int, int]]] = set()

        # 1. Sobolev spaces H^{m+4}, H^{1+4}, H^5, W^{k,p}
        for idx, m in enumerate(_SOURCE_SOBOLEV_RE.finditer(text)):
            expr_raw = m.group(1) or m.group(2) or m.group(3)
            if expr_raw is None:
                continue
            parsed_order = parse_linear_order_expr(expr_raw)
            if parsed_order is None:
                continue
            key = parsed_order.as_tuple()
            if key in seen_sobolev:
                continue
            seen_sobolev.add(key)
            nodes.append(
                HypothesisNode(
                    node_id=f"src_sobolev_{idx}",
                    kind="sobolev_regularity",
                    subject="u0",
                    predicate="SobolevRegularity",
                    raw_expression=m.group(0),
                    sobolev_order=parsed_order,
                )
            )

        # 2. Holder regularity C^{k, p/q}
        for idx, m in enumerate(_SOURCE_HOLDER_FRAC_RE.finditer(text)):
            order_k = int(m.group(1))
            if m.group(2) is not None and m.group(3) is not None:
                exp_frac = _reduce_fraction(int(m.group(2)), int(m.group(3)))
            elif m.group(4) is not None and m.group(5) is not None:
                exp_frac = _reduce_fraction(int(m.group(4)), int(m.group(5)))
            elif m.group(6) is not None:
                exp_frac = _float_to_fraction(m.group(6))
            else:
                continue
            h_key = (order_k, exp_frac)
            if h_key in seen_holder:
                continue
            seen_holder.add(h_key)
            nodes.append(
                HypothesisNode(
                    node_id=f"src_holder_{idx}",
                    kind="holder_regularity",
                    subject="omega",
                    predicate="HolderRegularity",
                    raw_expression=m.group(0),
                    holder_order=order_k,
                    holder_exponent=exp_frac,
                )
            )

        # Fallback explicit Holder exponent text if C^{k,a} not matched
        if not seen_holder:
            for idx, m in enumerate(_SOURCE_HOLDER_ALT_RE.finditer(text)):
                exp_frac = _reduce_fraction(int(m.group(1)), int(m.group(2)))
                nodes.append(
                    HypothesisNode(
                        node_id=f"src_holder_alt_{idx}",
                        kind="holder_regularity",
                        subject="field",
                        predicate="HolderRegularity",
                        raw_expression=m.group(0),
                        holder_order=0,
                        holder_exponent=exp_frac,
                    )
                )

        # 3. Record any explicitly mentioned capitalized structure names in source text
        mentioned_structs: list[str] = []
        for name in sorted(self.postulated_structures):
            if re.search(rf"\b{re.escape(name)}\b", text):
                mentioned_structs.append(name)

        forbids_postulates = bool(_SOURCE_NO_POSTULATE_RE.search(text))

        # Build sequential dependency edges among extracted source nodes
        for i in range(1, len(nodes)):
            edges.append(
                HypothesisEdge(
                    source_id=nodes[i - 1].node_id,
                    target_id=nodes[i].node_id,
                    relation="source_co_hypothesis",
                )
            )

        return HypothesisGraph(
            origin="H_source",
            declaration_name=None,
            nodes=tuple(nodes),
            edges=tuple(edges),
            conclusion_summary=text,
            forbids_extra_postulates=forbids_postulates,
            mentioned_structures=tuple(mentioned_structs),
        )

    def extract_lean_graph(self, lean_code: str) -> tuple[str, HypothesisGraph]:
        """Strip all comments/prompts first, then extract formal hypothesis graph ``H_lean``."""
        blind_code = strip_lean_comments_and_prompts(lean_code)
        decl_name, binders, conclusion = _split_lean_declaration(blind_code)

        nodes: list[HypothesisNode] = []
        edges: list[HypothesisEdge] = []
        declared_vars: dict[str, str] = {}

        for idx, (lhs, rhs) in enumerate(binders):
            var_names = [tok for tok in lhs.split() if tok]
            primary_name = var_names[0] if var_names else f"arg_{idx}"
            raw_binder = f"({lhs} : {rhs})"

            # Detect referenced prior binder variables for dependency edges
            deps = tuple(
                declared_vars[v]
                for v in declared_vars
                if re.search(rf"\b{re.escape(v)}\b", rhs)
            )

            # 1. Sobolev regularity binder
            sob_m = _LEAN_SOBOLEV_RE.search(rhs)
            if sob_m is not None:
                subj = sob_m.group(1)
                order_raw = sob_m.group(2) or sob_m.group(3) or ""
                order_expr = parse_linear_order_expr(order_raw)
                nid = f"lean_sobolev_{idx}"
                nodes.append(
                    HypothesisNode(
                        node_id=nid,
                        kind="sobolev_regularity",
                        subject=subj,
                        predicate="SobolevRegularity",
                        raw_expression=raw_binder,
                        sobolev_order=order_expr,
                        depends_on=deps,
                    )
                )
                for dep_id in deps:
                    edges.append(HypothesisEdge(dep_id, nid, "constrains"))
                for v in var_names:
                    declared_vars[v] = nid
                continue

            # 2. Holder regularity binder
            h3_m = _LEAN_HOLDER_3ARG_RE.search(rhs)
            hf_m = _LEAN_HOLDER_FRAC_RE.search(rhs) if h3_m is None else None
            if h3_m is not None or hf_m is not None:
                hm = h3_m if h3_m is not None else hf_m
                assert hm is not None
                subj = hm.group(1)
                order_k = int(hm.group(2))
                exp_frac = _reduce_fraction(int(hm.group(3)), int(hm.group(4)))
                nid = f"lean_holder_{idx}"
                nodes.append(
                    HypothesisNode(
                        node_id=nid,
                        kind="holder_regularity",
                        subject=subj,
                        predicate="HolderRegularity",
                        raw_expression=raw_binder,
                        holder_order=order_k,
                        holder_exponent=exp_frac,
                        depends_on=deps,
                    )
                )
                for dep_id in deps:
                    edges.append(HypothesisEdge(dep_id, nid, "constrains"))
                for v in var_names:
                    declared_vars[v] = nid
                continue

            # 3. Postulated external structure binder (e.g. `pf : PhysicalFields u0 Re`)
            head_m = _LEAN_STRUCT_HEAD_RE.match(rhs.strip())
            if head_m is not None:
                type_head = head_m.group(1)
                type_args = (head_m.group(2) or "").strip()
                is_known_postulate = type_head in self.postulated_structures
                is_external_witness_struct = (
                    not is_known_postulate
                    and type_head not in STANDARD_DATUM_TYPES
                    and not type_head.startswith("Flt")
                    and bool(type_args)
                    and bool(deps)
                    and not re.search(r"[=≤≥<>→]", rhs)
                    and any(
                        kw in type_head
                        for kw in ("Field", "Witness", "Oracle", "Solution", "Postulate", "Bundle")
                    )
                )
                if is_known_postulate or is_external_witness_struct:
                    nid = f"lean_postulate_{idx}"
                    nodes.append(
                        HypothesisNode(
                            node_id=nid,
                            kind="postulated_structure",
                            subject=primary_name,
                            predicate=type_head,
                            raw_expression=raw_binder,
                            structure_name=type_head,
                            depends_on=deps,
                        )
                    )
                    for dep_id in deps:
                        edges.append(HypothesisEdge(dep_id, nid, "postulates_over"))
                    for v in var_names:
                        declared_vars[v] = nid
                    continue

            # 4. Standard domain field / equality / inequality / generic hypothesis
            if "=" in rhs and ":=" not in rhs:
                kind = "equality_hypothesis"
            elif any(sym in rhs for sym in ("≤", "≥", "<=", ">=", "<", ">")):
                kind = "inequality_hypothesis"
            elif head_m is not None and head_m.group(1) in STANDARD_DATUM_TYPES:
                kind = "domain_field"
            else:
                kind = "generic_hypothesis"

            nid = f"lean_hyp_{idx}"
            nodes.append(
                HypothesisNode(
                    node_id=nid,
                    kind=kind,
                    subject=primary_name,
                    predicate=rhs.split()[0] if rhs.split() else rhs,
                    raw_expression=raw_binder,
                    depends_on=deps,
                )
            )
            for dep_id in deps:
                edges.append(HypothesisEdge(dep_id, nid, "references"))
            for v in var_names:
                declared_vars[v] = nid

        # Extract regularity / Holder targets present in the conclusion for self-consistency
        concl_sob: list[LinearOrderExpr] = []
        for m in _LEAN_ENERGY_ORDER_RE.finditer(conclusion):
            raw_o = m.group(1) or m.group(2) or ""
            parsed_o = parse_linear_order_expr(raw_o)
            if parsed_o is not None:
                concl_sob.append(parsed_o)
        for m in _LEAN_SOBOLEV_RE.finditer(conclusion):
            raw_o = m.group(2) or m.group(3) or ""
            parsed_o = parse_linear_order_expr(raw_o)
            if parsed_o is not None:
                concl_sob.append(parsed_o)

        concl_holder: list[tuple[int, tuple[int, int]]] = []
        for m in _LEAN_VORTICITY_BOUND_RE.finditer(conclusion):
            frac = _reduce_fraction(int(m.group(2)), int(m.group(3)))
            concl_holder.append((int(m.group(1)), frac))

        graph = HypothesisGraph(
            origin="H_lean",
            declaration_name=decl_name,
            nodes=tuple(nodes),
            edges=tuple(edges),
            conclusion_summary=conclusion,
            conclusion_sobolev_orders=tuple(concl_sob),
            conclusion_holder_specs=tuple(concl_holder),
        )
        return blind_code, graph

    def backtranslate_blind(self, lean_code: str) -> tuple[str, str, HypothesisGraph]:
        """Produce a blind natural-language back-translation strictly from stripped Lean code."""
        blind_code, h_lean = self.extract_lean_graph(lean_code)
        clauses: list[str] = []
        for node in h_lean.nodes:
            if node.kind == "sobolev_regularity" and node.sobolev_order is not None:
                order_txt = node.sobolev_order.display()
                clauses.append(
                    f"assumes {node.subject} lies in Sobolev space H^{{{order_txt}}}"
                )
            elif (
                node.kind == "holder_regularity"
                and node.holder_order is not None
                and node.holder_exponent is not None
            ):
                num, den = node.holder_exponent
                clauses.append(
                    f"assumes {node.subject} satisfies "
                    f"C^{{{node.holder_order},{num}/{den}}} Holder regularity"
                )
            elif node.kind == "postulated_structure" and node.structure_name is not None:
                clauses.append(
                    f"postulates external structure {node.structure_name} via {node.raw_expression}"
                )
            elif node.kind in ("equality_hypothesis", "inequality_hypothesis"):
                clauses.append(f"assumes constraint {node.raw_expression}")
            elif node.kind == "domain_field":
                clauses.append(f"given {node.raw_expression}")
            else:
                clauses.append(f"hypothesis {node.raw_expression}")

        name_part = h_lean.declaration_name or "<anonymous>"
        hyp_text = "; ".join(clauses) if clauses else "no hypotheses"
        concl_text = h_lean.conclusion_summary or "<unspecified conclusion>"
        statement = f"Declaration {name_part}: {hyp_text} => proves {concl_text}."
        return statement, blind_code, h_lean

    def audit(
        self,
        lean_code: str,
        source_spec: str | None = None,
    ) -> SemanticAuditReport:
        """Compare blind ``H_lean`` against ``H_source`` and emit a Gate 2 audit certificate."""
        t0 = time.perf_counter()
        backtranslated, blind_code, h_lean = self.backtranslate_blind(lean_code)
        h_source = self.extract_source_graph(source_spec or "")
        findings: list[SemanticDriftFinding] = []

        # --- Check 1: Silent Sobolev regularity strengthening (m+4 -> m+5, etc.) ---
        src_sob = [n for n in h_source.sobolev_nodes() if n.sobolev_order is not None]
        lean_sob = [n for n in h_lean.sobolev_nodes() if n.sobolev_order is not None]

        for lnode in lean_sob:
            assert lnode.sobolev_order is not None
            if src_sob:
                # Compare against the strongest matching Sobolev bound allowed by H_source.
                matched_src = src_sob[0]
                for cand in src_sob:
                    assert cand.sobolev_order is not None
                    assert matched_src.sobolev_order is not None
                    if cand.sobolev_order.strictly_greater_than(matched_src.sobolev_order):
                        matched_src = cand
                assert matched_src.sobolev_order is not None
                if lnode.sobolev_order.strictly_greater_than(matched_src.sobolev_order):
                    findings.append(
                        SemanticDriftFinding(
                            drift_type="sobolev_regularity_upgrade",
                            severity="blocking",
                            source_hypothesis=matched_src.raw_expression,
                            lean_hypothesis=lnode.raw_expression,
                            supernumerary_precondition=lnode.raw_expression,
                            explanation=(
                                f"Silent Sobolev regularity strengthening: Lean requires "
                                f"order {lnode.sobolev_order.display()} > source "
                                f"{matched_src.sobolev_order.display()}"
                            ),
                        )
                    )
            elif h_lean.conclusion_sobolev_orders:
                # Blind internal check when source prompt is omitted: hypothesis exceeds conclusion
                target_ord = h_lean.conclusion_sobolev_orders[0]
                if lnode.sobolev_order.strictly_greater_than(target_ord):
                    findings.append(
                        SemanticDriftFinding(
                            drift_type="sobolev_regularity_upgrade",
                            severity="blocking",
                            source_hypothesis=f"conclusion order {target_ord.display()}",
                            lean_hypothesis=lnode.raw_expression,
                            supernumerary_precondition=lnode.raw_expression,
                            explanation=(
                                f"Unjustified Sobolev strengthening relative to conclusion: "
                                f"hypothesis {lnode.sobolev_order.display()} > "
                                f"conclusion {target_ord.display()}"
                            ),
                        )
                    )

        # --- Check 2: Altered or strengthened Holder exponents ---
        src_holder = [
            n
            for n in h_source.holder_nodes()
            if n.holder_exponent is not None and n.holder_order is not None
        ]
        lean_holder = [
            n
            for n in h_lean.holder_nodes()
            if n.holder_exponent is not None and n.holder_order is not None
        ]

        for lnode in lean_holder:
            assert lnode.holder_exponent is not None and lnode.holder_order is not None
            l_frac = Fraction(lnode.holder_exponent[0], lnode.holder_exponent[1])
            if src_holder:
                snode = src_holder[0]
                assert snode.holder_exponent is not None and snode.holder_order is not None
                s_frac = Fraction(snode.holder_exponent[0], snode.holder_exponent[1])
                if lnode.holder_order > snode.holder_order or l_frac != s_frac:
                    drift_kind = (
                        "holder_exponent_strengthening"
                        if (lnode.holder_order > snode.holder_order or l_frac > s_frac)
                        else "holder_exponent_alteration"
                    )
                    findings.append(
                        SemanticDriftFinding(
                            drift_type=drift_kind,
                            severity="blocking",
                            source_hypothesis=(
                                f"C^({snode.holder_order},{s_frac.numerator}/{s_frac.denominator})"
                            ),
                            lean_hypothesis=lnode.raw_expression,
                            supernumerary_precondition=(
                                f"Holder exponent {s_frac.numerator}/{s_frac.denominator} -> "
                                f"{l_frac.numerator}/{l_frac.denominator}"
                            ),
                            explanation=(
                                f"Silent Holder regularity shift from "
                                f"C^({snode.holder_order},{s_frac}) to "
                                f"C^({lnode.holder_order},{l_frac})"
                            ),
                        )
                    )
            elif h_lean.conclusion_holder_specs:
                c_order, (cn, cd) = h_lean.conclusion_holder_specs[0]
                c_frac = Fraction(cn, cd)
                if lnode.holder_order > c_order or l_frac != c_frac:
                    findings.append(
                        SemanticDriftFinding(
                            drift_type="holder_exponent_strengthening",
                            severity="blocking",
                            source_hypothesis=f"conclusion C^({c_order},{c_frac})",
                            lean_hypothesis=lnode.raw_expression,
                            supernumerary_precondition=lnode.raw_expression,
                            explanation=(
                                f"Lean Holder hypothesis C^({lnode.holder_order},{l_frac}) "
                                f"mismatches conclusion C^({c_order},{c_frac})"
                            ),
                        )
                    )

        # --- Check 3: Postulated external structures (e.g. PhysicalFields) ---
        for pnode in h_lean.postulated_structure_nodes():
            struct_name = pnode.structure_name or pnode.predicate
            source_allows_struct = (
                struct_name in h_source.mentioned_structures
                and not h_source.forbids_extra_postulates
            )
            if not source_allows_struct:
                findings.append(
                    SemanticDriftFinding(
                        drift_type="postulated_structure",
                        severity="blocking",
                        source_hypothesis=(
                            h_source.conclusion_summary
                            or "constructive derivation without external field postulates"
                        ),
                        lean_hypothesis=pnode.raw_expression,
                        supernumerary_precondition=pnode.raw_expression,
                        explanation=(
                            f"Injects postulated external structure `{struct_name}` "
                            f"({pnode.raw_expression}) instead of constructing it from initial data"
                        ),
                    )
                )

        findings_tuple = tuple(findings)
        passed = len(findings_tuple) == 0
        fidelity_score = 1.0 if passed else max(0.0, 0.35 - 0.15 * (len(findings_tuple) - 1))
        verdict = VERDICT_ACCEPT if passed else VERDICT_SEMANTIC_DRIFT
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        cert_sha = _compute_semantic_cert_sha256(
            verdict=verdict,
            passed=passed,
            fidelity_score=fidelity_score,
            blind_lean_code=blind_code,
            findings=findings_tuple,
        )

        return SemanticAuditReport(
            verdict=verdict,
            passed=passed,
            fidelity_score=fidelity_score,
            blind_lean_code=blind_code,
            backtranslated_statement=backtranslated,
            h_source=h_source,
            h_lean=h_lean,
            findings=findings_tuple,
            elapsed_ms=elapsed_ms,
            certificate_sha256=cert_sha,
        )

    def audit_hivelean_record(
        self,
        raw_utf8_bytes: bytes,
        interface_stub_lean: str,
    ) -> SemanticAuditReport:
        """Audit a ``HiveLeanRecord`` blindly without reading verdict lines or bounds metadata."""
        source_spec = extract_clean_source_prompt_from_record(raw_utf8_bytes)
        return self.audit(lean_code=interface_stub_lean, source_spec=source_spec)

    def evaluate_type1_trap_recall(
        self,
        trap_pairs: list[tuple[bytes, str]],
    ) -> dict[str, Any]:
        """Compute empirical Gate 2 recall over a batch of ``(raw_utf8_bytes, interface_stub)``."""
        total = len(trap_pairs)
        detected = 0
        by_type: dict[str, int] = {}
        missed_indices: list[int] = []
        for idx, (raw_bytes, stub) in enumerate(trap_pairs):
            report = self.audit_hivelean_record(raw_bytes, stub)
            if not report.passed and report.verdict == VERDICT_SEMANTIC_DRIFT:
                detected += 1
                kind = report.findings[0].drift_type if report.findings else "unknown"
                by_type[kind] = by_type.get(kind, 0) + 1
            else:
                missed_indices.append(idx)
        recall = float(detected) / float(total) if total > 0 else 0.0
        return {
            "total_traps": total,
            "detected_traps": detected,
            "recall": recall,
            "by_drift_type": dict(sorted(by_type.items())),
            "missed_indices": missed_indices,
        }


def extract_physical_bounds_summary(bounds_json: str) -> Mapping[str, Any]:
    """Decode a HiveLean ``physical_bounds_json`` field for external reporting only."""
    parsed = json.loads(bounds_json)
    if not isinstance(parsed, dict):
        raise ValueError("physical_bounds_json must decode to a JSON object")
    return parsed
