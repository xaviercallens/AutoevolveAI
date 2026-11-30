"""
Property-based (Hypothesis) and unit verification suite for `anse.formal.jepa_leanlm_prover`.
"""

from __future__ import annotations

import math

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from anse.formal.jepa_leanlm_prover import (
    DEFAULT_OLLAMA_MODEL,
    FORBIDDEN_BYPASS_TOKENS,
    T4_SAFE_NUM_CTX,
    T4_SAFE_NUM_GPU,
    JepaLeanLMOptionBProver,
    PremiseCandidate,
    audit_tri_axial_epistemic_traps,
    build_ollama_generate_payload,
    build_ollama_raw_completion_prompt,
    compute_cosine_similarity,
    compute_deterministic_latent_code,
    compute_jepa_hybrid_score,
    extract_ollama_tactics,
    tokenize_lean_identifiers,
)


@settings(max_examples=40, deadline=None)
@given(
    ident_a=st.from_regex(r"[A-Za-z][A-Za-z0-9_]{2,12}", fullmatch=True),
    ident_b=st.from_regex(r"[A-Za-z][A-Za-z0-9_]{2,12}", fullmatch=True),
)
def test_tokenize_lean_identifiers_idempotent_and_sorted(ident_a: str, ident_b: str) -> None:
    stmt = f"theorem {ident_a} (x : Nat) : {ident_b} x = {ident_a} x"
    tokens_first = tokenize_lean_identifiers(stmt)
    tokens_second = tokenize_lean_identifiers(" ".join(tokens_first))
    assert tokens_first == tuple(sorted(set(tokens_first)))
    assert tokens_first == tokens_second
    assert "theorem" not in tokens_first


@settings(max_examples=40, deadline=None)
@given(
    statement=st.text(
        alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd"), whitelist_characters=" _:()"),
        min_size=4,
        max_size=80,
    ),
    dim=st.integers(min_value=8, max_value=64),
)
def test_compute_deterministic_latent_code_unit_sphere_invariant(statement: str, dim: int) -> None:
    vec = compute_deterministic_latent_code(statement, dim=dim)
    norm = math.sqrt(sum(x * x for x in vec))
    self_cos = compute_cosine_similarity(vec, vec)
    assert len(vec) == dim
    assert abs(norm - 1.0) < 1e-3
    assert abs(self_cos - 1.0) < 1e-4


@settings(max_examples=40, deadline=None)
@given(
    stmt_a=st.from_regex(r"theorem [a-z]{3,8} \(n : Nat\) : n = n", fullmatch=True),
    stmt_b=st.from_regex(r"lemma [a-z]{3,8} \(m : Real\) : m \+ 0 = m", fullmatch=True),
)
def test_cosine_and_hybrid_score_symmetry_and_bounds(stmt_a: str, stmt_b: str) -> None:
    vec_a = compute_deterministic_latent_code(stmt_a, dim=32)
    vec_b = compute_deterministic_latent_code(stmt_b, dim=32)
    cos_ab = compute_cosine_similarity(vec_a, vec_b)
    cos_ba = compute_cosine_similarity(vec_b, vec_a)
    tok_a = tokenize_lean_identifiers(stmt_a)
    tok_b = tokenize_lean_identifiers(stmt_b)
    hybrid = compute_jepa_hybrid_score(tok_a, tok_b, cos_ab, name_bonus=0.1)
    assert abs(cos_ab - cos_ba) < 1e-9
    assert -1.0 <= cos_ab <= 1.0
    assert -0.45 <= hybrid <= 1.5


@settings(max_examples=25, deadline=None)
@given(bypass_token=st.sampled_from(list(FORBIDDEN_BYPASS_TOKENS)))
def test_tri_axial_gate_rejects_all_kernel_bypasses_and_accepts_clean_proof(
    bypass_token: str,
) -> None:
    clean_proof = (
        "import Mathlib\n\n"
        "theorem tadpole_flux_bound_24 (flux n : ℕ) (h : flux + n = 24) : "
        "flux ≤ 24 ∧ (n = 0 → flux = 24) := by\n"
        "  constructor\n  · omega\n  · intro hn; omega\n"
    )
    clean_verdict = audit_tri_axial_epistemic_traps(clean_proof)
    assert clean_verdict.audit_passed is True
    assert clean_verdict.energy_score == 0.05

    poisoned_proof = f"theorem bad_thm : True := by {bypass_token}\n"
    bad_verdict = audit_tri_axial_epistemic_traps(poisoned_proof)
    assert bad_verdict.audit_passed is False
    assert bad_verdict.has_kernel_bypass is True
    assert bad_verdict.energy_score == 1_000_000.0


def test_tri_axial_gate_rejects_semantic_drift_and_physical_vacuity() -> None:
    drift_code = "-- [REJECT_SEMANTIC_DRIFT]\ntheorem drift_thm (n : Nat) : n = n := by rfl"
    vacuity_code = "-- [REJECT_PHYSICAL_VACUITY]\ntheorem vac_thm (n : Nat) : n = n := by rfl"
    v_drift = audit_tri_axial_epistemic_traps(drift_code)
    v_vacuity = audit_tri_axial_epistemic_traps(vacuity_code)
    assert v_drift.audit_passed is False
    assert v_drift.has_semantic_drift is True
    assert v_vacuity.audit_passed is False
    assert v_vacuity.has_physical_vacuity is True


def test_option_b_prompt_and_payload_invariants() -> None:
    prem = PremiseCandidate(
        theorem_id="uc1:tadpole_budget",
        domain="user_string_vacua_dualscale",
        file_path="DualScaleFoundation/Tadpole.lean",
        theorem_name="tadpole_budget",
        signature="theorem tadpole_budget (flux n : ℕ) (h : flux + n = 24) : n ≤ 24",
        proof_body="by omega",
        identifiers=tokenize_lean_identifiers("tadpole_budget flux n"),
        latent_vector=compute_deterministic_latent_code("tadpole_budget flux n"),
    )
    target = "theorem tadpole_flux_bound_24 (flux n : ℕ) (h : flux + n = 24) : flux ≤ 24"
    prompt = build_ollama_raw_completion_prompt(target, (prem,))
    payload = build_ollama_generate_payload(prompt)
    options = payload["options"]
    assert isinstance(options, dict)
    assert payload["model"] == DEFAULT_OLLAMA_MODEL
    assert payload["raw"] is True
    assert options["num_gpu"] == T4_SAFE_NUM_GPU
    assert options["num_ctx"] == T4_SAFE_NUM_CTX
    assert prompt.endswith(":= by\n  ")

    extracted = extract_ollama_tactics("```lean4\n:= by\n  constructor\n  · omega\n```")
    assert "constructor" in extracted
    assert "```" not in extracted

    prover = JepaLeanLMOptionBProver(
        premises=(prem,),
        ollama_url="http://127.0.0.1:9",  # unreachable port triggers deterministic fallback
    )
    res = prover.prove_with_option_b(target, fallback_tactic="omega")
    assert res.audit.audit_passed is True
    assert len(res.top_premises) == 1
    assert len(res.receipt_sha256) == 64

    with pytest.raises(ValueError, match=" dim must be positive|dim must be positive"):
        compute_deterministic_latent_code("theorem t : True", dim=0)
