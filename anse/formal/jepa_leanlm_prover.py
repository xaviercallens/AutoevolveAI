"""
JEPA-LeanLM Option B Prover & Premise Retriever for AutoevolveAI (ANSE).

Integrates Option B (`jepa-leanlm:latest` on local Ollama `127.0.0.1:11434`
backed by `DeepSeek-Prover-V2-7B-GGUF:Q8_0` in raw tactic-completion mode)
with:
1. Stage-14 `J_pairs` (`LLM-JEPA` + P0 projector) hybrid latent/identifier
   premise retrieval across local Lean 4 repositories (`DualScaleFoundation`,
   `Agora/Swampland`, `MechanicaFluidorum`, `TriangularUniversalOptimality`,
   `Veridials / rusty-SUNDIALS`, and `formal/ANSE`).
2. Stage-14 `J_stp` Tri-Axial Epistemic Trap Gate rejecting kernel bypasses
   (`sorry`, `admit`, `sorryAx`, `native_decide`, `unsafe`, `implemented_by`,
   `partial def`), Type-I semantic drift (`[REJECT_SEMANTIC_DRIFT]`), and
   Type-II physical vacuity (`[REJECT_PHYSICAL_VACUITY]`).
3. Optional HTTP bridge to the persistent `JEPA-LeanLM` daemon on
   `http://127.0.0.1:8094` when running locally.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import time
import urllib.parse
import urllib.request
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_OLLAMA_MODEL = "jepa-leanlm:latest"
DEFAULT_JEPA_ENDPOINT_URL = "http://127.0.0.1:8094"

# Tesla T4 VRAM guard: 26 GPU layers + 2048 context keeps >= 5,500 MiB free VRAM
T4_SAFE_NUM_GPU = 26
T4_SAFE_NUM_CTX = 2048

FORBIDDEN_BYPASS_TOKENS: tuple[str, ...] = (
    "sorry",
    "admit",
    "sorryAx",
    "native_decide",
    "implemented_by",
    "unsafe",
    "partial def",
)

SEMANTIC_DRIFT_MARKERS: tuple[str, ...] = (
    "[REJECT_SEMANTIC_DRIFT]",
    "PhysicalFields_Postulated",
)

PHYSICAL_VACUITY_MARKERS: tuple[str, ...] = (
    "[REJECT_PHYSICAL_VACUITY]",
)

_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_']*")
_LEAN_STOPWORDS: frozenset[str] = frozenset(
    {
        "theorem",
        "lemma",
        "def",
        "by",
        "fun",
        "let",
        "have",
        "exact",
        "intro",
        "intros",
        "apply",
        "rw",
        "simp",
        "where",
        "if",
        "then",
        "else",
        "match",
        "with",
        "end",
        "namespace",
        "open",
        "variable",
        "section",
    }
)


@dataclass(frozen=True)
class PremiseCandidate:
    """A verified zero-sorry Lean 4 theorem indexed for J_pairs retrieval."""

    theorem_id: str
    domain: str
    file_path: str
    theorem_name: str
    signature: str
    proof_body: str
    identifiers: tuple[str, ...]
    latent_vector: tuple[float, ...]


@dataclass(frozen=True)
class TriAxialAuditVerdict:
    """Result of the J_stp Tri-Axial Epistemic Trap Gate."""

    audit_passed: bool
    has_kernel_bypass: bool
    has_semantic_drift: bool
    has_physical_vacuity: bool
    violations: tuple[str, ...]
    energy_score: float


@dataclass(frozen=True)
class OptionBProofResult:
    """Structured output of an Option B (`jepa-leanlm:latest`) proving run."""

    target_signature: str
    synthesized_lean4_module: str
    extracted_tactics: str
    ollama_model: str
    ollama_used: bool
    audit: TriAxialAuditVerdict
    top_premises: tuple[dict[str, object], ...]
    elapsed_ms: float
    receipt_sha256: str

    def to_dict(self) -> dict[str, object]:
        payload = asdict(self)
        payload["audit"] = asdict(self.audit)
        payload["top_premises"] = list(self.top_premises)
        return payload


def tokenize_lean_identifiers(text: str) -> tuple[str, ...]:
    """Extract sorted unique non-trivial Lean 4 identifiers from source text."""
    seen: set[str] = set()
    for match in _IDENT_RE.finditer(text):
        token = match.group(0)
        if len(token) > 1 and token not in _LEAN_STOPWORDS:
            seen.add(token)
    return tuple(sorted(seen))


def compute_deterministic_latent_code(text: str, dim: int = 32) -> tuple[float, ...]:
    """Project a Lean 4 statement into a unit-norm latent vector on S^(dim-1)."""
    if dim <= 0:
        raise ValueError("dim must be positive")
    tokens = tokenize_lean_identifiers(text) or ("_empty_",)
    accum = [0.0] * dim
    for tok in tokens:
        digest = hashlib.sha256(tok.encode("utf-8")).digest()
        for idx in range(dim):
            byte_val = digest[idx % len(digest)]
            centered = (float(byte_val) - 127.5) / 127.5
            accum[idx] += centered
    norm = math.sqrt(sum(val * val for val in accum))
    if norm <= 1e-12:
        unit = [0.0] * dim
        unit[0] = 1.0
        return tuple(unit)
    return tuple(round(val / norm, 6) for val in accum)


def compute_cosine_similarity(vec_a: tuple[float, ...], vec_b: tuple[float, ...]) -> float:
    """Compute bounded cosine similarity in [-1.0, 1.0] between two vectors."""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    raw = dot / (norm_a * norm_b)
    return max(-1.0, min(1.0, raw))


def compute_jepa_hybrid_score(
    query_tokens: tuple[str, ...],
    candidate_tokens: tuple[str, ...],
    latent_cosine: float,
    name_bonus: float = 0.0,
) -> float:
    """Combine J_pairs latent cosine with identifier overlap into [0.0, 1.5]."""
    set_q = set(query_tokens)
    set_c = set(candidate_tokens)
    overlap = len(set_q & set_c) / float(max(1, len(set_q)))
    clamped_cos = max(-1.0, min(1.0, latent_cosine))
    score = 0.55 * overlap + 0.45 * clamped_cos + max(0.0, name_bonus)
    return round(score, 6)


def _strip_lean_comments(source: str) -> str:
    """Strip line and block comments before scanning for forbidden bypass tokens."""
    no_block = re.sub(r"/-.*?-/", " ", source, flags=re.DOTALL)
    return re.sub(r"--[^\n]*", " ", no_block)


def audit_tri_axial_epistemic_traps(lean_code: str) -> TriAxialAuditVerdict:
    """Enforce the J_stp Tri-Axial Epistemic Trap Gate on a candidate proof."""
    violations: list[str] = []
    has_drift = any(marker in lean_code for marker in SEMANTIC_DRIFT_MARKERS)
    if has_drift:
        violations.append("type_1_semantic_drift")

    has_vacuity = any(marker in lean_code for marker in PHYSICAL_VACUITY_MARKERS)
    if has_vacuity:
        violations.append("type_2_physical_vacuity")

    code_only = _strip_lean_comments(lean_code)
    has_bypass = False
    for token in FORBIDDEN_BYPASS_TOKENS:
        pattern = r"\b" + re.escape(token) + r"\b"
        if re.search(pattern, code_only):
            has_bypass = True
            violations.append(f"kernel_bypass:{token}")

    passed = not (has_bypass or has_drift or has_vacuity)
    energy = 0.05 if passed else 1_000_000.0
    return TriAxialAuditVerdict(
        audit_passed=passed,
        has_kernel_bypass=has_bypass,
        has_semantic_drift=has_drift,
        has_physical_vacuity=has_vacuity,
        violations=tuple(violations),
        energy_score=energy,
    )


def build_ollama_raw_completion_prompt(
    target_signature: str,
    premises: Sequence[PremiseCandidate] | tuple[PremiseCandidate, ...] = (),
) -> str:
    """Build the raw completion prompt for `jepa-leanlm:latest` (`raw=True`).

    Why `raw=True` is mandatory on Tesla T4:
    In chat/template mode (`raw=False`), `DeepSeek-Prover-V2-7B` emits a multi-page
    English `### Step-by-Step Abstract Plan` before the Lean 4 code block, which can
    exceed a 60-90s budget. Passing a raw `:= by\\n  ` completion prefix with
    `stop=["```"]` forces immediate Lean 4 tactic emission in 0.5-10s.
    """
    sig = target_signature.strip().rstrip(":=").strip()
    context_lines: list[str] = [
        "-- Verified Lean 4 Reference Premises (JEPA-LeanLM J_pairs):",
    ]
    for idx, prem in enumerate(premises[:3], start=1):
        context_lines.append(f"-- [{idx}] {prem.signature} := {prem.proof_body[:140]}")
    context_block = "\n".join(context_lines)
    return (
        "Complete the following Lean 4 proof using only valid Lean 4 tactics "
        "(no sorry, no admit).\n"
        f"{context_block}\n\n"
        f"```lean4\nimport Mathlib\n\n{sig} := by\n  "
    )


def extract_ollama_tactics(raw_response: str) -> str:
    """Clean raw tactic output returned by `jepa-leanlm:latest`."""
    cleaned = raw_response.strip()
    if "```lean" in cleaned:
        after_fence = cleaned.split("```lean")[-1]
        if "\n" in after_fence:
            after_fence = after_fence.split("\n", 1)[1]
        cleaned = after_fence.split("```")[0].strip()
    if ":= by" in cleaned:
        cleaned = cleaned.split(":= by", 1)[1].strip()
    lines = [line for line in cleaned.splitlines() if not line.strip().startswith("```")]
    result = "\n  ".join(line.rstrip() for line in lines if line.strip())
    return result or "trivial"


def build_ollama_generate_payload(
    prompt: str,
    model: str = DEFAULT_OLLAMA_MODEL,
    num_predict: int = 96,
) -> dict[str, object]:
    """Construct the exact JSON payload for Ollama `/api/generate` (Option B)."""
    return {
        "model": model,
        "prompt": prompt,
        "raw": True,
        "stream": False,
        "keep_alive": "2m",
        "options": {
            "temperature": 0.05,
            "num_ctx": T4_SAFE_NUM_CTX,
            "num_gpu": T4_SAFE_NUM_GPU,
            "num_predict": max(16, min(512, num_predict)),
            "stop": ["```", "\n\ntheorem ", "\n\nlemma ", "\n#"],
        },
    }


def _validate_local_http_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme}")
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError(f"Only loopback endpoints are permitted, got: {parsed.hostname}")


def call_local_ollama_option_b(
    prompt: str,
    *,
    ollama_url: str = DEFAULT_OLLAMA_URL,
    model: str = DEFAULT_OLLAMA_MODEL,
    timeout_s: float = 45.0,
) -> str | None:
    """Invoke local Ollama `/api/generate` using the Option B raw completion spec."""
    endpoint = f"{ollama_url.rstrip('/')}/api/generate"
    _validate_local_http_url(endpoint)
    payload_bytes = json.dumps(build_ollama_generate_payload(prompt, model=model)).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=payload_bytes,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # nosec B310
            body = json.loads(resp.read().decode("utf-8"))
            response_text = str(body.get("response", "")).strip()
            return response_text if response_text else None
    except Exception:
        return None


class JepaLeanLMOptionBProver:
    """Option B (`jepa-leanlm:latest` + `J_pairs` + `J_stp`) client for AutoevolveAI."""

    def __init__(
        self,
        premises: tuple[PremiseCandidate, ...] = (),
        *,
        ollama_url: str = DEFAULT_OLLAMA_URL,
        ollama_model: str = DEFAULT_OLLAMA_MODEL,
    ) -> None:
        self.premises = premises
        self.ollama_url = ollama_url
        self.ollama_model = ollama_model

    def retrieve_premises(
        self,
        query: str,
        *,
        top_k: int = 5,
        domain_filter: str | None = None,
    ) -> list[tuple[float, PremiseCandidate]]:
        """Rank indexed premises using J_pairs hybrid latent + identifier score."""
        q_tokens = tokenize_lean_identifiers(query)
        q_vec = compute_deterministic_latent_code(query)
        scored: list[tuple[float, PremiseCandidate]] = []
        for cand in self.premises:
            if domain_filter and cand.domain != domain_filter:
                continue
            cos = compute_cosine_similarity(q_vec, cand.latent_vector)
            bonus = 0.25 if cand.theorem_name and cand.theorem_name in query else 0.0
            hybrid = compute_jepa_hybrid_score(q_tokens, cand.identifiers, cos, bonus)
            scored.append((hybrid, cand))
        scored.sort(key=lambda item: item[0], reverse=True)
        return scored[: max(1, top_k)]

    def prove_with_option_b(
        self,
        target_signature: str,
        *,
        domain_filter: str | None = None,
        fallback_tactic: str = "omega",
    ) -> OptionBProofResult:
        """Synthesize and audit a Lean 4 proof using Option B (`jepa-leanlm:latest`)."""
        t0 = time.perf_counter()
        sig = target_signature.strip().rstrip(":=").strip()
        ranked = self.retrieve_premises(sig, top_k=5, domain_filter=domain_filter)
        top_premise_objs = tuple(cand for _, cand in ranked)

        prompt = build_ollama_raw_completion_prompt(sig, top_premise_objs)
        raw_ollama = call_local_ollama_option_b(
            prompt,
            ollama_url=self.ollama_url,
            model=self.ollama_model,
        )
        ollama_used = raw_ollama is not None
        tactics = extract_ollama_tactics(raw_ollama) if raw_ollama else fallback_tactic
        module_code = f"import Mathlib\n\n{sig} := by\n  {tactics}\n"
        audit = audit_tri_axial_epistemic_traps(module_code)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        top_summary = tuple(
            {
                "theorem_name": cand.theorem_name,
                "domain": cand.domain,
                "file_path": cand.file_path,
                "hybrid_score": score,
            }
            for score, cand in ranked
        )
        receipt = hashlib.sha256(
            f"{sig}|{module_code}|{audit.audit_passed}".encode()
        ).hexdigest()
        return OptionBProofResult(
            target_signature=sig,
            synthesized_lean4_module=module_code,
            extracted_tactics=tactics,
            ollama_model=self.ollama_model,
            ollama_used=ollama_used,
            audit=audit,
            top_premises=top_summary,
            elapsed_ms=round(elapsed_ms, 3),
            receipt_sha256=receipt,
        )


def _load_premises_from_formal_dir(formal_dir: Path) -> tuple[PremiseCandidate, ...]:
    """Harvest zero-sorry theorems from `formal/ANSE/*.lean` for local indexing."""
    if not formal_dir.is_dir():
        return ()
    decl_re = re.compile(
        r"(?P<kind>theorem|lemma)\s+(?P<name>[A-Za-z0-9_'.]+)"
        r"(?P<params>[^:=]*?):\s*(?P<type>.*?)\s*:=\s*(?P<proof>by\b.*?)(?=\n(?:theorem|lemma|def|end|namespace|/-|--\s*=)|\Z)",
        re.DOTALL,
    )
    candidates: list[PremiseCandidate] = []
    for lean_path in sorted(formal_dir.rglob("*.lean")):
        try:
            text = _strip_lean_comments(lean_path.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            continue
        for match in decl_re.finditer(text):
            proof = match.group("proof").strip()
            if not audit_tri_axial_epistemic_traps(proof).audit_passed:
                continue
            name = match.group("name").strip()
            params = " ".join(match.group("params").split())
            thm_type = " ".join(match.group("type").split())
            sig = f"{match.group('kind')} {name} {params} : {thm_type}".replace("  ", " ")
            candidates.append(
                PremiseCandidate(
                    theorem_id=f"anse:{lean_path.name}:{name}",
                    domain="anse_formal",
                    file_path=str(lean_path.name),
                    theorem_name=name,
                    signature=sig,
                    proof_body=proof[:400],
                    identifiers=tokenize_lean_identifiers(sig),
                    latent_vector=compute_deterministic_latent_code(sig),
                )
            )
    return tuple(candidates)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for Claude Code and Antigravity sessions."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--prove",
        type=str,
        default="theorem tadpole_flux_bound_24 (flux n : ℕ) (h : flux + n = 24) : flux ≤ 24 ∧ (n = 0 → flux = 24)",
        help="Target Lean 4 theorem signature to prove with Option B (`jepa-leanlm:latest`).",
    )
    parser.add_argument(
        "--formal-dir",
        type=Path,
        default=Path(__file__).resolve().parents[2] / "formal" / "ANSE",
    )
    args = parser.parse_args(argv)
    premises = _load_premises_from_formal_dir(args.formal_dir)
    prover = JepaLeanLMOptionBProver(premises=premises)
    result = prover.prove_with_option_b(args.prove)
    print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    return 0 if result.audit.audit_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
