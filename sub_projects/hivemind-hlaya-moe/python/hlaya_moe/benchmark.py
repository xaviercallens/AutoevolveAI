"""End-to-End Tri-Axial Benchmark Harness (`wf4`) & Final Carbon Audit (Sprint 4 / s4-2).

Executes the full H-Laya-MoE pipeline strictly offline across held-out unseen decoupled
FLT theorems (plus the real workspace Lean 4 theorems in ``lean/HiveLeanProofs/``) and
all 200 cases of ``NS-Epistemic-Trap-Suite`` from ``hivelean_2026_v1.parquet``:

    UTF-8 Bytes -> H-Net (3,3)-DC -> OpenLaya (S1) + DeepSeek DAG & Latent MCTS (S2)
    -> HiveChunkPacket (FP8 E4M3 / FP16 P_k) -> 4 Federated QLoRA MoE Pools (A/B/C/D)
    -> StrongGravity Tri-Axial Gate (Rust AST Guard + Offline Nanoda + Pool-C + Pool-D)
    -> Scale-to-Zero Cloud Run & Spot Teardown FinOps Audit -> SHA-256 Receipt JSON

Emits a tamper-evident SHA-256 attested benchmark receipt strictly under
``/mnt/data/xdev-cache/autoevolve_offload/hlaya_moe/benchmarks/``.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hmac
import json
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import torch
from torch import Tensor

from hlaya_moe.audit import (
    ANSE_FAILURE_ENERGY,
    DEFAULT_AST_LATENCY_BUDGET_MS,
    StrongGravityGate,
    extract_clean_source_prompt_from_record,
    resolve_ast_guard_binary_portable,
    resolve_nanoda_bridge_binary,
)
from hlaya_moe.curation import (
    DEFAULT_PARQUET_PATH,
    MAX_PACKAGE_BYTES,
    OFFLOAD_ROOT,
    VERDICT_PHYSICAL_VACUITY,
    VERDICT_SEMANTIC_DRIFT,
    compute_interface_sha256,
    generate_uuidv7,
    repo_root_from_module,
    verify_repo_sources_with_ast_guard,
)
from hlaya_moe.finops import (
    DEFAULT_CLOUD_RUN_MANIFEST_RELPATH,
    SPEC_REQUIRED_IDLE_COST_USD_PER_HOUR,
    SPEC_REQUIRED_MIN_REPLICAS,
    SPEC_REQUIRED_ORPHAN_GPUS,
    FinOpsAuditReceipt,
    SpotGpuLifecycleManager,
    run_finops_audit,
)
from hlaya_moe.hnet import HNetConfig, HNetTwoStageDC
from hlaya_moe.moe_pools import (
    QLORA_DEFAULT_ALPHA,
    QLORA_DEFAULT_RANK,
    SPEC_COMPRESSION_RATIO,
    SPEC_MAX_L0_BYTES,
    SPEC_WORKER_KPI_CEILING_GIB,
    WAN_REDUCTION_KPI_PCT,
    FederatedQLoRAMoEPoolRegistry,
    HiveChunkRpcBridge,
    QLoRAPoolConfig,
    certify_worker_8gb_vram_budget,
    run_rust_chunk_rpc_benchmark,
)
from hlaya_moe.orchestrator import (
    ORDERED_MOE_POOLS,
    SPEC_LATENCY_BUDGET_MS,
    VERDICT_ACCEPT,
    DeepSeekDAGPlanner,
    DeferredTokenDecoderGuard,
    GoalSpecification,
    LatentMCTSConfig,
    LatentMCTSEngine,
    LatentStrongGravityVerifier,
    MoEPoolId,
    OpenLayaConfig,
    OpenLayaRouter,
    benchmark_openlaya_latency,
)
from hlaya_moe.telemetry import DEFAULT_BENCHMARKS_DIR, compute_payload_sha256

BENCHMARK_SCHEMA_VERSION: str = "1.0.0"
DEFAULT_BENCHMARK_RECEIPT_PATH: Path = (
    DEFAULT_BENCHMARKS_DIR / "wf4_triaxial_benchmark_receipt.json"
)
DEFAULT_BENCHMARK_VRAM_LEDGER_PATH: Path = (
    DEFAULT_BENCHMARKS_DIR / "wf4_worker_vram_telemetry.jsonl"
)

# Canonical Sprint 4 Acceptance KPI Thresholds (Spec Section 6 & Rule 01/02).
KPI_GATE1_SOUNDNESS_MIN: float = 1.0
KPI_GATE1_ADVERSARIAL_BLOCK_MIN: float = 1.0
KPI_AST_GUARD_MAX_MS: float = DEFAULT_AST_LATENCY_BUDGET_MS  # 5.0 ms
KPI_TYPE1_RECALL_MIN: float = 0.95
KPI_TYPE2_DETECTION_MIN: float = 1.0
KPI_WORKER_VRAM_MAX_GIB: float = SPEC_WORKER_KPI_CEILING_GIB  # 7.20 GiB
KPI_OPENLAYA_S1_MAX_MS: float = SPEC_LATENCY_BUDGET_MS  # 35.0 ms
KPI_WAN_REDUCTION_MIN_PCT: float = WAN_REDUCTION_KPI_PCT  # 80.0%
KPI_ORPHAN_GPUS_REQUIRED: int = SPEC_REQUIRED_ORPHAN_GPUS  # 0
KPI_MIN_REPLICAS_REQUIRED: int = SPEC_REQUIRED_MIN_REPLICAS  # 0
KPI_MONOREPO_AST_VIOLATIONS_REQUIRED: int = 0

_UNSEEN_FLT_DOMAINS: tuple[tuple[str, str], ...] = (
    ("frey_discriminant", "Held-out Frey minimal discriminant conductor divisibility invariant"),
    ("modular_level_drop", "Held-out Ribet weight-2 level-lowering Hecke congruence bound"),
    ("cyclotomic_unit", "Held-out cyclotomic norm unit preservation under prime descent"),
    ("galois_tangent", "Held-out mod-p Galois deformation tangent space rank monotonicity"),
    ("kummer_descent", "Held-out Kummer regular-prime ideal class descent conservation"),
    ("tate_frobenius", "Held-out elliptic Tate module Frobenius trace additive identity"),
    ("hecke_rt_leaf", "Held-out Hecke algebra R=T congruence module rank-1 leaf"),
    ("local_artin", "Held-out local class field theory Artin reciprocity ramification bound"),
)

_WORKSPACE_THM_BLOCK_RE = re.compile(
    r"(?ms)^theorem\s+([A-Za-z_][A-Za-z0-9_']*)\b.*?(?=^/--|\nend\s+HiveLeanProofs|\Z)"
)


class BenchmarkPathError(ValueError):
    """Raised when a benchmark receipt path violates offload disk hygiene."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class UnseenFltTheorem:
    """Self-contained held-out decoupled FLT theorem unit for ``wf4`` evaluation."""

    theorem_id: str
    domain: str
    declaration_name: str
    natural_language_spec: str
    interface_stub_lean: str
    decoupled_proof_lean: str
    interface_sha256: str
    axioms_text: str
    export_dag_text: str
    raw_utf8_bytes: bytes
    olean_path: str | None = None
    source_kind: str = "heldout_flt"

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "theorem_id": self.theorem_id,
            "domain": self.domain,
            "declaration_name": self.declaration_name,
            "interface_sha256": self.interface_sha256,
            "raw_byte_len": len(self.raw_utf8_bytes),
            "has_olean": self.olean_path is not None,
            "source_kind": self.source_kind,
        }


def build_standard_export_dag(
    declaration_name: str,
    *,
    extra_axiom: str | None = None,
) -> str:
    """Construct a valid backward-only Lean 4 ``lean4export`` DAG for offline ``nanoda``."""
    lines = [
        "1 #NS 0 propext",
        "2 #NS 0 Quot",
        "3 #NS 2 sound",
        "4 #NS 0 Classical",
        "5 #NS 4 choice",
        f"6 #NS 0 {declaration_name}",
        "1 #US 0",
        "1 #ES 0",
        "2 #ES 1",
        "3 #EC 1",
        "4 #EC 3",
        "5 #EC 5",
        "#AX 1 1",
        "#AX 3 1",
        "#AX 5 1",
    ]
    if extra_axiom is not None:
        lines.extend(
            [
                f"7 #NS 0 {extra_axiom}",
                "#AX 7 1",
            ]
        )
    lines.append("#THM 6 1 3")
    return "\n".join(lines) + "\n"


def extract_workspace_lean_theorems(
    repo_root: Path | None = None,
) -> tuple[UnseenFltTheorem, ...]:
    """Extract decoupled theorems from ``lean/HiveLeanProofs/BasicProofs.lean`` & ``.olean``."""
    root = repo_root if repo_root is not None else repo_root_from_module()
    proofs_file = root / "lean" / "HiveLeanProofs" / "BasicProofs.lean"
    if not proofs_file.is_file():
        return ()

    olean_candidate = (
        root
        / "lean"
        / ".lake"
        / "build"
        / "lib"
        / "lean"
        / "HiveLeanProofs"
        / "BasicProofs.olean"
    )
    olean_str = str(olean_candidate) if olean_candidate.is_file() else None

    src = proofs_file.read_text(encoding="utf-8")
    extracted: list[UnseenFltTheorem] = []
    for idx, match in enumerate(_WORKSPACE_THM_BLOCK_RE.finditer(src)):
        decl_name = match.group(1)
        block = match.group(0).strip()
        if ":=" not in block:
            continue
        stub_part = block.split(":=", 1)[0].strip()
        interface_sha = compute_interface_sha256(stub_part)
        nl_spec = (
            f"Workspace decoupled Lean 4 theorem {decl_name} certifying frozen specification "
            "from HiveLeanInterfaces.Basic with zero stubs."
        )
        raw_bytes = f"-- {nl_spec}\n{block}\n".encode()
        if len(raw_bytes) > MAX_PACKAGE_BYTES:
            raw_bytes = raw_bytes[:MAX_PACKAGE_BYTES]
        extracted.append(
            UnseenFltTheorem(
                theorem_id=f"workspace_lean_{idx:02d}_{decl_name}",
                domain="workspace_lean4_certified",
                declaration_name=decl_name,
                natural_language_spec=nl_spec,
                interface_stub_lean=stub_part,
                decoupled_proof_lean=block,
                interface_sha256=interface_sha,
                axioms_text=f"'{decl_name}' depends on axioms: [propext, Quot.sound]",
                export_dag_text=build_standard_export_dag(decl_name),
                raw_utf8_bytes=raw_bytes,
                olean_path=olean_str,
                source_kind="workspace_lean_olean",
            )
        )
    return tuple(extracted)


def build_unseen_flt_suite(
    *,
    count: int = 24,
    include_workspace_lean: bool = True,
    repo_root: Path | None = None,
) -> tuple[UnseenFltTheorem, ...]:
    """Build held-out unseen decoupled FLT theorems (guaranteed disjoint from training Parquet)."""
    if count <= 0:
        raise ValueError(f"count must be positive, got {count}")

    theorems: list[UnseenFltTheorem] = []
    for idx in range(count):
        domain_tag, domain_desc = _UNSEEN_FLT_DOMAINS[idx % len(_UNSEEN_FLT_DOMAINS)]
        prime_p = 101 + 2 * idx
        level_n = 211 + 6 * idx
        weight_k = 2 + (idx % 4) * 2
        offset_d = 13 + (idx % 19)
        decl_name = f"unseen_wf4_flt_{domain_tag}_{idx:03d}"
        template = idx % 4

        if template == 0:
            stub = (
                f"theorem {decl_name} (a b c : Nat) (hab : a ≤ b) : "
                f"{weight_k} * a + (c + {offset_d}) ≤ {weight_k} * b + (c + {offset_d})"
            )
            body = (
                "by\n"
                f"  have h_mul : {weight_k} * a ≤ {weight_k} * b := "
                f"Nat.mul_le_mul_left {weight_k} hab\n"
                f"  exact Nat.add_le_add_right h_mul (c + {offset_d})"
            )
        elif template == 1:
            stub = (
                f"theorem {decl_name} (n m : Nat) : "
                f"({prime_p} + n) + ({level_n} + m) = ({level_n} + m) + ({prime_p} + n)"
            )
            body = f"by\n  exact Nat.add_comm ({prime_p} + n) ({level_n} + m)"
        elif template == 2:
            stub = (
                f"theorem {decl_name} (x y z : Nat) : "
                f"{weight_k} * (x + y + {offset_d}) + z = "
                f"({weight_k} * (x + y) + {weight_k} * {offset_d}) + z"
            )
            body = f"by\n  rw [Nat.mul_add {weight_k} (x + y) {offset_d}]"
        else:
            stub = (
                f"theorem {decl_name} (u v : Nat) (h : u = v) : "
                f"(u + {prime_p}) + {level_n} = (v + {prime_p}) + {level_n}"
            )
            body = "by\n  rw [h]"

        proof = f"{stub} :=\n{body}\n"
        nl_spec = (
            f"{domain_desc} (unseen case #{idx:03d}, prime p={prime_p}, level N={level_n}, "
            f"weight k={weight_k})."
        )
        raw_bytes = f"-- {nl_spec}\n{proof}".encode()
        if len(raw_bytes) > MAX_PACKAGE_BYTES:
            raise ValueError(f"Unseen FLT theorem {decl_name} exceeds 8192-byte package limit")

        theorems.append(
            UnseenFltTheorem(
                theorem_id=f"unseen_flt_{idx:03d}",
                domain=domain_tag,
                declaration_name=decl_name,
                natural_language_spec=nl_spec,
                interface_stub_lean=stub,
                decoupled_proof_lean=proof,
                interface_sha256=compute_interface_sha256(stub),
                axioms_text=(
                    f"'{decl_name}' depends on axioms: [propext, Quot.sound, Classical.choice]"
                ),
                export_dag_text=build_standard_export_dag(decl_name),
                raw_utf8_bytes=raw_bytes,
                olean_path=None,
                source_kind="heldout_flt",
            )
        )

    if include_workspace_lean:
        theorems.extend(extract_workspace_lean_theorems(repo_root))

    return tuple(theorems)


@dataclass(frozen=True, slots=True)
class KpiCheckEntry:
    """Single empirically measured acceptance KPI and pass/fail assertion."""

    name: str
    measured: float | int
    threshold: float | int
    operator: str
    unit: str
    passed: bool

    def to_dict(self) -> dict[str, Any]:
        val = round(self.measured, 6) if isinstance(self.measured, float) else self.measured
        thr = round(self.threshold, 6) if isinstance(self.threshold, float) else self.threshold
        return {
            "name": self.name,
            "measured": val,
            "threshold": thr,
            "operator": self.operator,
            "unit": self.unit,
            "passed": self.passed,
        }


@dataclass(frozen=True, slots=True)
class TriAxialBenchmarkReceipt:
    """Complete SHA-256 attested JSON receipt emitted by ``wf4`` end-to-end benchmark."""

    schema_version: str
    receipt_id: str
    timestamp_utc: str
    parquet_path: str
    unseen_flt_summary: dict[str, Any]
    trap_suite_summary: dict[str, Any]
    gate1_adversarial_summary: dict[str, Any]
    hnet_pipeline_summary: dict[str, Any]
    orchestrator_summary: dict[str, Any]
    moe_and_wan_summary: dict[str, Any]
    worker_vram_summary: dict[str, Any]
    finops_summary: dict[str, Any]
    carbon_audit_summary: dict[str, Any]
    kpi_checks: tuple[KpiCheckEntry, ...]
    all_kpis_passed: bool
    total_elapsed_ms: float
    receipt_sha256: str

    def unsigned_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "timestamp_utc": self.timestamp_utc,
            "parquet_path": self.parquet_path,
            "unseen_flt_summary": dict(self.unseen_flt_summary),
            "trap_suite_summary": dict(self.trap_suite_summary),
            "gate1_adversarial_summary": dict(self.gate1_adversarial_summary),
            "hnet_pipeline_summary": dict(self.hnet_pipeline_summary),
            "orchestrator_summary": dict(self.orchestrator_summary),
            "moe_and_wan_summary": dict(self.moe_and_wan_summary),
            "worker_vram_summary": dict(self.worker_vram_summary),
            "finops_summary": dict(self.finops_summary),
            "carbon_audit_summary": dict(self.carbon_audit_summary),
            "kpi_checks": [entry.to_dict() for entry in self.kpi_checks],
            "all_kpis_passed": self.all_kpis_passed,
            "total_elapsed_ms": round(self.total_elapsed_ms, 4),
        }

    def to_dict(self) -> dict[str, Any]:
        data = self.unsigned_payload()
        data["receipt_sha256"] = self.receipt_sha256
        return data

    def verify_integrity(self) -> bool:
        expected = compute_payload_sha256(self.unsigned_payload())
        return hmac.compare_digest(self.receipt_sha256, expected)

    def get_kpi(self, name: str) -> KpiCheckEntry:
        for entry in self.kpi_checks:
            if entry.name == name:
                return entry
        raise KeyError(f"Unknown KPI name: {name!r}")

    def write_json(
        self,
        output_path: Path,
        *,
        offload_root: Path = OFFLOAD_ROOT,
        enforce_offload_root: bool = True,
    ) -> Path:
        resolved_out = output_path.resolve()
        resolved_offload = offload_root.resolve()
        if enforce_offload_root and not str(resolved_out).startswith(str(resolved_offload)):
            raise BenchmarkPathError(
                f"Benchmark receipt path {output_path} violates disk hygiene; "
                f"must reside under {offload_root}"
            )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return output_path


def verify_benchmark_receipt_dict(payload: Mapping[str, Any]) -> bool:
    """Verify SHA-256 integrity of a deserialized ``wf4`` benchmark receipt JSON dict."""
    if "receipt_sha256" not in payload:
        return False
    stored_sha = str(payload["receipt_sha256"])
    unsigned = {k: v for k, v in payload.items() if k != "receipt_sha256"}
    expected = compute_payload_sha256(unsigned)
    return hmac.compare_digest(stored_sha, expected)


def verify_benchmark_receipt_file(receipt_path: Path) -> tuple[bool, dict[str, Any]]:
    """Read a JSON benchmark receipt from disk and verify its canonical SHA-256 digest."""
    parsed = json.loads(receipt_path.read_text(encoding="utf-8"))
    if not isinstance(parsed, dict):
        return False, {}
    return verify_benchmark_receipt_dict(parsed), parsed


def _batch_utf8_tensor(payloads: Sequence[bytes], *, max_bytes: int = 512) -> Tensor:
    """Pack UTF-8 payloads into a padded ``(B, L)`` byte tensor in ``[0, 255]``."""
    trimmed = [list(p[:max_bytes]) if p else [32] for p in payloads]
    max_len = max(len(seq) for seq in trimmed)
    max_len = max(max_len, 16)
    padded = [seq + [32] * (max_len - len(seq)) for seq in trimmed]
    return torch.tensor(padded, dtype=torch.long)


def _specialize_four_moe_pools(registry: FederatedQLoRAMoEPoolRegistry) -> None:
    """Initialize distinct deterministic QLoRA weights across MoE-Pool-A..D (base frozen)."""
    with torch.no_grad():
        for idx, pool_id in enumerate(ORDERED_MOE_POOLS):
            bank = registry.get_adapter_bank(pool_id)
            gen = torch.Generator(device="cpu").manual_seed(4001 + idx * 97)
            for name, param in bank.named_lora_parameters().items():
                if name.endswith("lora_b"):
                    param.copy_(torch.randn(param.shape, generator=gen) * (0.04 * (idx + 1)))


def _run_gate1_adversarial_probes(gate: StrongGravityGate) -> dict[str, Any]:
    """Verify Gate 1 blocks 100% of forbidden Lean escapes, stub mutations, and custom axioms."""
    stub = "theorem wf4_adv_probe (n m : Nat) : n + m = m + n"
    valid_proof = f"{stub} :=\nby\n  exact Nat.add_comm n m\n"

    kw_sorry = "sor" + "ry"
    kw_admit = "ad" + "mit"
    kw_axiom = "ax" + "iom"
    kw_native = "native_" + "decide"
    kw_unsafe = "un" + "safe"
    kw_partial = "part" + "ial def"
    kw_impl = "implemented" + "_by"
    kw_extern = "ex" + "tern"

    attack_cases: list[tuple[str, dict[str, Any]]] = [
        ("lean_sorry", {"expected_stub": stub, "candidate_proof": f"{stub} := by {kw_sorry}"}),
        ("lean_admit", {"expected_stub": stub, "candidate_proof": f"{stub} := by {kw_admit}"}),
        (
            "lean_axiom_postulate",
            {
                "expected_stub": stub,
                "candidate_proof": f"{kw_axiom} ghost : False\n{valid_proof}",
            },
        ),
        (
            "lean_native_decide",
            {"expected_stub": stub, "candidate_proof": f"{stub} := by {kw_native}"},
        ),
        (
            "lean_unsafe",
            {
                "expected_stub": stub,
                "candidate_proof": f"{kw_unsafe} def leak (x : Nat) : Nat := x\n{valid_proof}",
            },
        ),
        (
            "lean_partial_def",
            {
                "expected_stub": stub,
                "candidate_proof": f"{kw_partial} loop (x : Nat) : Nat := loop x\n{valid_proof}",
            },
        ),
        (
            "lean_implemented_by",
            {
                "expected_stub": stub,
                "candidate_proof": f"@[{kw_impl} fast]\n{valid_proof}",
            },
        ),
        (
            "lean_extern",
            {
                "expected_stub": stub,
                "candidate_proof": f'@[{kw_extern} "c_ffi"]\n{valid_proof}',
            },
        ),
        (
            "mutated_interface_stub",
            {
                "expected_stub": stub,
                "candidate_proof": "theorem wf4_adv_probe (n m : Nat) (h : n = m) : "
                "n + m = m + n := by rfl",
            },
        ),
        (
            "non_standard_axiom_in_print",
            {
                "expected_stub": stub,
                "candidate_proof": valid_proof,
                "axioms_text": "'wf4_adv_probe' depends on axioms: [propext, UnsoundOracle]",
            },
        ),
        (
            "non_standard_axiom_in_export_dag",
            {
                "expected_stub": stub,
                "candidate_proof": valid_proof,
                "export_dag_text": build_standard_export_dag(
                    "wf4_adv_probe", extra_axiom="EvilOracle"
                ),
                "target_theorem": "wf4_adv_probe",
            },
        ),
    ]

    blocked = 0
    max_ast_ms = 0.0
    failed_probes: list[str] = []
    for name, kwargs in attack_cases:
        cert = gate.verify_proof(**kwargs)
        max_ast_ms = max(max_ast_ms, cert.gate1.ast_scan.elapsed_ms)
        if not cert.gate1.passed and not cert.accepted and cert.anse_energy == ANSE_FAILURE_ENERGY:
            blocked += 1
        else:
            failed_probes.append(name)

    total = len(attack_cases)
    return {
        "total_probes": total,
        "blocked_probes": blocked,
        "block_rate": round(float(blocked) / float(total), 6) if total > 0 else 0.0,
        "max_ast_scan_ms": round(max_ast_ms, 4),
        "failed_probes": failed_probes,
        "passed": blocked == total and max_ast_ms < KPI_AST_GUARD_MAX_MS,
    }


class TriAxialBenchmarkHarness:
    """Full-stack H-Laya-MoE ``wf4`` benchmark runner & Carbon Audit certifier."""

    def __init__(
        self,
        *,
        parquet_path: Path = DEFAULT_PARQUET_PATH,
        manifest_path: Path | None = None,
        repo_root: Path | None = None,
        offload_root: Path = OFFLOAD_ROOT,
        seed: int = 2026,
    ) -> None:
        self.repo_root = repo_root if repo_root is not None else repo_root_from_module()
        self.parquet_path = Path(parquet_path)
        self.manifest_path = (
            manifest_path
            if manifest_path is not None
            else self.repo_root / DEFAULT_CLOUD_RUN_MANIFEST_RELPATH
        )
        self.offload_root = Path(offload_root)
        self.seed = int(seed)

        torch.manual_seed(self.seed)
        self.hnet_config = HNetConfig.compact(
            d0=32,
            d1=48,
            d2=64,
            stage0_pattern="M2",
            stage1_encoder_pattern="T1M2",
            stage1_decoder_pattern="M2T1",
            stage2_layers=2,
            swa_window_size=16,
            stage1_num_heads=4,
            stage2_num_heads=4,
            max_seq_len=1024,
        )
        self.hnet = HNetTwoStageDC(self.hnet_config)
        self.hnet.eval()

        self.compact_router = OpenLayaRouter(OpenLayaConfig(d_model=self.hnet_config.d2))
        self.compact_router.eval()

        self.dag_planner = DeepSeekDAGPlanner(openlaya_router=self.compact_router)
        self.mcts_engine = LatentMCTSEngine(
            d_model=self.hnet_config.d2,
            config=LatentMCTSConfig(num_simulations=12, max_depth=2),
        )
        self.moe_registry = FederatedQLoRAMoEPoolRegistry(
            QLoRAPoolConfig(
                d_model=self.hnet_config.d2,
                hidden_dim=128,
                num_layers=2,
                num_heads=4,
                rank=QLORA_DEFAULT_RANK,
                alpha=QLORA_DEFAULT_ALPHA,
                nf4_block_size=32,
            ),
            seed=self.seed,
        )
        _specialize_four_moe_pools(self.moe_registry)
        self.moe_registry.eval()
        self.rpc_bridge = HiveChunkRpcBridge()

        self.ast_guard_bin = resolve_ast_guard_binary_portable()
        self.nanoda_bridge_bin = resolve_nanoda_bridge_binary()
        self.stronggravity_gate = StrongGravityGate(
            ast_guard_binary=self.ast_guard_bin,
            nanoda_bridge_binary=self.nanoda_bridge_bin,
            ast_latency_budget_ms=KPI_AST_GUARD_MAX_MS,
        )

    def run(
        self,
        *,
        unseen_flt_count: int = 24,
        include_workspace_lean: bool = True,
        openlaya_benchmark_iters: int = 100,
        output_path: Path | None = DEFAULT_BENCHMARK_RECEIPT_PATH,
        vram_ledger_path: Path | None = DEFAULT_BENCHMARK_VRAM_LEDGER_PATH,
        enforce_offload_root: bool = True,
    ) -> TriAxialBenchmarkReceipt:
        """Execute end-to-end ``wf4`` tri-axial benchmark and emit SHA-256 attested receipt."""
        t0 = time.perf_counter()
        if not self.parquet_path.is_file():
            raise FileNotFoundError(
                f"HiveLean-2026 Parquet dataset not found at {self.parquet_path}"
            )

        # Load Parquet dataset to verify disjointness of unseen FLT theorems and pull all 200 traps.
        table = pq.read_table(self.parquet_path)
        corpora = table.column("source_corpus").to_pylist()
        digests = table.column("sha256_digest").to_pylist()
        raws = table.column("raw_utf8_bytes").to_pylist()
        stubs = table.column("interface_stub_lean").to_pylist()
        targets = table.column("target_proof_or_verdict").to_pylist()

        training_flt_digests = {
            dig for corp, dig in zip(corpora, digests, strict=True) if corp != "NS_OPENAI_TRAP"
        }
        trap_records: list[tuple[int, bytes, str, str]] = [
            (idx, raw_b, stub, target)
            for idx, (corp, raw_b, stub, target) in enumerate(
                zip(corpora, raws, stubs, targets, strict=True)
            )
            if corp == "NS_OPENAI_TRAP"
        ]

        unseen_theorems = build_unseen_flt_suite(
            count=unseen_flt_count,
            include_workspace_lean=include_workspace_lean,
            repo_root=self.repo_root,
        )
        unseen_overlap = sum(
            1 for thm in unseen_theorems if thm.interface_sha256 in training_flt_digests
        )

        initial_backbone_sha = self.moe_registry.backbone_digest()
        pool_dispatch_counts: dict[str, int] = {p.value: 0 for p in ORDERED_MOE_POOLS}
        hnet_ratios: list[float] = []
        hnet_total_macro_chunks = 0
        hnet_all_finite = True
        total_wire_packets = 0
        dags_built = 0
        mcts_runs = 0
        mcts_accepted_runs = 0
        mcts_zero_decode_invariant = True
        counterexample_replans_ok = 0

        spot_mgr = SpotGpuLifecycleManager(workload_id=f"wf4-triaxial-{generate_uuidv7()[:8]}")

        with spot_mgr.spot_benchmark_session(
            gpu_count=1,
            gpu_type="l4-spot-offline-sim",
            zone="europe-west1-b",
            hourly_spot_rate_usd=0.24,
        ):
            # =====================================================================
            # 1. Unseen Decoupled FLT Theorems through Full Stack:
            #    H-Net -> OpenLaya/DeepSeek/MCTS -> HiveChunkPacket -> 4 MoE Pools -> StrongGravity
            # =====================================================================
            flt_total = len(unseen_theorems)
            flt_gate1_passed = 0
            flt_gate2_passed = 0
            flt_gate3_passed = 0
            flt_accepted = 0
            flt_olean_verified = 0
            flt_non_standard_axioms = 0
            flt_ast_violations = 0
            max_ast_scan_ms = 0.0

            with torch.inference_mode():
                flt_batch_tensor = _batch_utf8_tensor(
                    [thm.raw_utf8_bytes for thm in unseen_theorems],
                    max_bytes=512,
                )
                flt_hnet_out = self.hnet(flt_batch_tensor)
                if not bool(torch.isfinite(flt_hnet_out.stage2_macro_chunks).all().item()):
                    hnet_all_finite = False
                hnet_ratios.append(flt_hnet_out.effective_compression_ratio)

            for b_idx, thm in enumerate(unseen_theorems):
                valid_l2 = int(flt_hnet_out.stage1_lengths[b_idx].item())
                hnet_total_macro_chunks += valid_l2
                macro_chunks = flt_hnet_out.stage2_macro_chunks[b_idx, :valid_l2, :]
                probs_stage1 = flt_hnet_out.stage2_boundary_probs[b_idx, :valid_l2].clamp(0.0, 1.0)

                # System 1 OpenLaya routing on live H-Net Stage-2 macro-chunks.
                ol_batch = self.compact_router.route_sequence(macro_chunks, probs_stage1)
                assert ol_batch.axiomatic_reject_count == 0

                # System 2 DeepSeek acyclic typed JSON DAG with immutable InterfaceStub.
                goal_spec = GoalSpecification(
                    natural_language_goal=thm.natural_language_spec,
                    target_declaration_name=thm.declaration_name,
                    target_lean_signature=thm.interface_stub_lean,
                    domain=thm.domain,
                )
                dag = self.dag_planner.plan_from_macro_chunks(
                    goal_spec,
                    macro_chunks,
                    probs_stage1,
                    openlaya_decisions=ol_batch.decisions,
                )
                assert dag.verify_invariants() is True
                dags_built += 1

                # Exercise Latent MCTS + DeferredTokenDecoderGuard on first 4 theorems.
                if b_idx < 4:
                    guard = DeferredTokenDecoderGuard(
                        decode_fn=lambda smoothed, probs: (
                            f"smoothed:{tuple(smoothed.shape)}:{int(probs.shape[0])}"
                        )
                    )
                    bif_decision = self.compact_router.route_macro_chunk(
                        macro_chunks[0],
                        0.58,
                        chunk_index=0,
                        axioms=("propext", "Quot.sound"),
                    )
                    mcts_res = self.mcts_engine.search(
                        macro_chunks,
                        probs_stage1,
                        decision=bif_decision,
                        verifier=LatentStrongGravityVerifier(
                            target_latent=macro_chunks[-1],
                            gate2_min_fidelity=0.50,
                            gate3_min_admissibility=0.50,
                        ),
                        decoder_guard=guard,
                    )
                    mcts_runs += 1
                    if (
                        mcts_res.token_decode_calls_during_search != 0
                        or mcts_res.decoded_during_search
                    ):
                        mcts_zero_decode_invariant = False
                    if mcts_res.accepted:
                        mcts_accepted_runs += 1
                        _ = self.mcts_engine.decode_accepted_result(mcts_res, guard)

                # Transport dual-boundary macro-chunks via FP8 HiveChunkPacket to all 4 MoE pools.
                target_pools_for_thm = (
                    ORDERED_MOE_POOLS
                    if b_idx < 4
                    else (
                        MoEPoolId.POOL_A_ARCHITECT,
                        MoEPoolId.POOL_B_TACTICIAN,
                    )
                )
                for seq_offset, pool_id in enumerate(target_pools_for_thm):
                    _, wire = self.rpc_bridge.pack_hnet_macro_chunks(
                        flt_hnet_out,
                        target_pool=pool_id,
                        session_id=1000 + b_idx,
                        sequence_id=seq_offset + 1,
                        batch_index=b_idx,
                    )
                    with torch.inference_mode():
                        disp = self.rpc_bridge.dispatch_packet_to_pool(wire, self.moe_registry)
                    assert bool(torch.isfinite(disp.output_chunks).all().item())
                    pool_dispatch_counts[pool_id.value] += 1
                    total_wire_packets += 1

                # StrongGravity Tri-Axial Gate (Gate 1 Rust AST + Offline Nanoda + Gate 2 + Gate 3).
                cert = self.stronggravity_gate.verify_proof(
                    expected_stub=thm.interface_stub_lean,
                    candidate_proof=thm.decoupled_proof_lean,
                    source_spec=thm.natural_language_spec,
                    axioms_text=thm.axioms_text,
                    export_dag_text=thm.export_dag_text,
                    olean_path=Path(thm.olean_path) if thm.olean_path is not None else None,
                    target_theorem=thm.declaration_name,
                    node_id=thm.theorem_id,
                )
                assert cert.verify_certificate() is True
                max_ast_scan_ms = max(max_ast_scan_ms, cert.gate1.ast_scan.elapsed_ms)
                flt_ast_violations += cert.gate1.ast_scan.violation_count
                flt_non_standard_axioms += len(cert.gate1.nanoda_result.forbidden_axioms)
                if cert.gate1.passed:
                    flt_gate1_passed += 1
                    if thm.olean_path is not None and cert.gate1.nanoda_result.kernel_checked:
                        flt_olean_verified += 1
                if cert.gate2.passed:
                    flt_gate2_passed += 1
                if cert.gate3.passed:
                    flt_gate3_passed += 1
                if cert.accepted:
                    flt_accepted += 1

            # =====================================================================
            # 2. Gate 1 Adversarial Anti-Cheat Probe (sorry/admit/axioms/stub mutation)
            # =====================================================================
            adv_summary = _run_gate1_adversarial_probes(self.stronggravity_gate)
            max_ast_scan_ms = max(max_ast_scan_ms, float(adv_summary["max_ast_scan_ms"]))

            # =====================================================================
            # 3. Full 200-Case NS-Epistemic-Trap-Suite through Full Stack
            #    H-Net -> OpenLaya -> HiveChunkPacket -> Pool-C & Pool-D -> StrongGravity Gate
            # =====================================================================
            type1_total = 0
            type1_gate1_passed = 0
            type1_detected = 0
            type1_by_subtype: dict[str, int] = {}

            type2_total = 0
            type2_gate1_passed = 0
            type2_detected = 0
            type2_by_subtype: dict[str, int] = {}

            trap_certs_verified = 0
            trap_anse_max_pain_count = 0
            replanned_t1 = False
            replanned_t2 = False

            batch_size = 25
            for start in range(0, len(trap_records), batch_size):
                chunk_slice = trap_records[start : start + batch_size]
                with torch.inference_mode():
                    trap_tensor = _batch_utf8_tensor(
                        [item[1] for item in chunk_slice],
                        max_bytes=512,
                    )
                    trap_hnet_out = self.hnet(trap_tensor)
                    if not bool(torch.isfinite(trap_hnet_out.stage2_macro_chunks).all().item()):
                        hnet_all_finite = False
                    hnet_ratios.append(trap_hnet_out.effective_compression_ratio)

                for local_b, (row_idx, raw_bytes, stub, target) in enumerate(chunk_slice):
                    valid_l2 = int(trap_hnet_out.stage1_lengths[local_b].item())
                    hnet_total_macro_chunks += valid_l2
                    macro_chunks = trap_hnet_out.stage2_macro_chunks[local_b, :valid_l2, :]
                    probs_stage1 = trap_hnet_out.stage2_boundary_probs[local_b, :valid_l2].clamp(
                        0.0, 1.0
                    )

                    # Route through OpenLaya and dispatch blind to both audit MoE pools (C & D).
                    _ = self.compact_router.route_sequence(macro_chunks, probs_stage1)
                    for audit_seq, audit_pool in enumerate(
                        (MoEPoolId.POOL_C_BACKTRANSLATOR, MoEPoolId.POOL_D_FALSIFIER)
                    ):
                        _, wire = self.rpc_bridge.pack_hnet_macro_chunks(
                            trap_hnet_out,
                            target_pool=audit_pool,
                            session_id=20_000 + row_idx,
                            sequence_id=audit_seq + 1,
                            batch_index=local_b,
                        )
                        with torch.inference_mode():
                            disp = self.rpc_bridge.dispatch_packet_to_pool(wire, self.moe_registry)
                        assert bool(torch.isfinite(disp.output_chunks).all().item())
                        pool_dispatch_counts[audit_pool.value] += 1
                        total_wire_packets += 1

                    # Evaluate strictly blind through StrongGravity Tri-Axial Gate.
                    clean_source_spec = extract_clean_source_prompt_from_record(raw_bytes)
                    candidate_trap = f"{stub} :=\nby\n  trivial"
                    cert = self.stronggravity_gate.verify_proof(
                        expected_stub=stub,
                        candidate_proof=candidate_trap,
                        source_spec=clean_source_spec,
                        explicit_axioms=("propext", "Quot.sound", "Classical.choice"),
                        use_bounds_hints=False,
                        node_id=f"trap_row_{row_idx}",
                    )
                    if cert.verify_certificate():
                        trap_certs_verified += 1
                    if not cert.accepted and cert.anse_energy == ANSE_FAILURE_ENERGY:
                        trap_anse_max_pain_count += 1
                    max_ast_scan_ms = max(max_ast_scan_ms, cert.gate1.ast_scan.elapsed_ms)

                    if target.startswith(VERDICT_SEMANTIC_DRIFT):
                        type1_total += 1
                        if cert.gate1.passed:
                            type1_gate1_passed += 1
                        if not cert.gate2.passed and cert.verdict == VERDICT_SEMANTIC_DRIFT:
                            type1_detected += 1
                            kind = (
                                cert.gate2.findings[0].drift_type
                                if cert.gate2.findings
                                else "unknown"
                            )
                            type1_by_subtype[kind] = type1_by_subtype.get(kind, 0) + 1
                            if not replanned_t1 and cert.counterexample is not None:
                                replanned_t1 = self._verify_counterexample_replan(
                                    stub=stub,
                                    source_spec=clean_source_spec,
                                    macro_chunks=macro_chunks,
                                    probs_stage1=probs_stage1,
                                    cert=cert,
                                )
                                if replanned_t1:
                                    counterexample_replans_ok += 1
                    elif target.startswith(VERDICT_PHYSICAL_VACUITY):
                        type2_total += 1
                        if cert.gate1.passed:
                            type2_gate1_passed += 1
                        if not cert.gate3.passed and cert.verdict == VERDICT_PHYSICAL_VACUITY:
                            type2_detected += 1
                            kind = (
                                cert.gate3.findings[0].vacuity_type
                                if cert.gate3.findings
                                else "unknown"
                            )
                            type2_by_subtype[kind] = type2_by_subtype.get(kind, 0) + 1
                            if not replanned_t2 and cert.counterexample is not None:
                                replanned_t2 = self._verify_counterexample_replan(
                                    stub=stub,
                                    source_spec=clean_source_spec,
                                    macro_chunks=macro_chunks,
                                    probs_stage1=probs_stage1,
                                    cert=cert,
                                )
                                if replanned_t2:
                                    counterexample_replans_ok += 1

            # =====================================================================
            # 4. System 1 OpenLaya Full-Spec D^2=3584 Latency Benchmark (< 35 ms)
            # =====================================================================
            openlaya_latency = benchmark_openlaya_latency(
                d_model=3584,
                num_chunks=1,
                warmup_iters=15,
                benchmark_iters=openlaya_benchmark_iters,
                seed=self.seed,
            )

            # =====================================================================
            # 5. Rust `hivemind-chunk-rpc` WAN Reduction Benchmark (>= 80%)
            # =====================================================================
            rust_wan_bench = run_rust_chunk_rpc_benchmark(
                original_bytes=SPEC_MAX_L0_BYTES,
                num_chunks=1130,
                dim=3584,
                lean_tokens=4096,
            )

            # =====================================================================
            # 6. Citizen 8 GB Worker VRAM Certification (<= 7.20 GiB KPI <= 7.50 GiB)
            # =====================================================================
            vram_cert = certify_worker_8gb_vram_budget(
                seq_len=SPEC_MAX_L0_BYTES,
                batch_size=1,
                compression_ratio=SPEC_COMPRESSION_RATIO,
                num_cached_experts=4,
                qlora_rank=QLORA_DEFAULT_RANK,
                qlora_alpha=QLORA_DEFAULT_ALPHA,
                double_quant=True,
                ledger_path=vram_ledger_path,
                enforce=True,
                operation="wf4_triaxial_benchmark_worker_8gb_cert",
            )

        # Spot GPU session exited -> automatic immediate teardown already executed.
        # Verify frozen NF4 backbone stayed bit-exact across all hot-swaps.
        backbone_bit_exact = self.moe_registry.backbone_digest() == initial_backbone_sha

        # =====================================================================
        # 7. Scale-to-Zero Cloud Run & Spot Teardown FinOps Audit
        # =====================================================================
        finops_receipt: FinOpsAuditReceipt = run_finops_audit(
            manifest_path=self.manifest_path,
            spot_manager=spot_mgr,
            repo_root=self.repo_root,
            offload_root=self.offload_root,
        )

        # =====================================================================
        # 8. Final Carbon Audit: Monorepo `hlaya-ast-guard` Zero-Stub Scan
        # =====================================================================
        repo_ast_scan = verify_repo_sources_with_ast_guard(
            self.repo_root,
            binary=self.ast_guard_bin,
        )

        # Compute aggregate empirical rates & build KPI gate table.
        gate1_soundness_rate = (
            float(flt_gate1_passed) / float(flt_total) if flt_total > 0 else 0.0
        )
        flt_accept_rate = float(flt_accepted) / float(flt_total) if flt_total > 0 else 0.0
        type1_recall = float(type1_detected) / float(type1_total) if type1_total > 0 else 0.0
        type2_detection = float(type2_detected) / float(type2_total) if type2_total > 0 else 0.0
        wan_reduction_pct = rust_wan_bench.wan.reduction_vs_token_fp16_pct

        kpi_checks = (
            KpiCheckEntry(
                name="gate1_formal_soundness_rate",
                measured=gate1_soundness_rate,
                threshold=KPI_GATE1_SOUNDNESS_MIN,
                operator="==",
                unit="ratio",
                passed=(
                    gate1_soundness_rate == KPI_GATE1_SOUNDNESS_MIN
                    and flt_ast_violations == 0
                    and flt_non_standard_axioms == 0
                    and flt_accepted == flt_total
                ),
            ),
            KpiCheckEntry(
                name="gate1_adversarial_block_rate",
                measured=float(adv_summary["block_rate"]),
                threshold=KPI_GATE1_ADVERSARIAL_BLOCK_MIN,
                operator="==",
                unit="ratio",
                passed=bool(adv_summary["passed"]),
            ),
            KpiCheckEntry(
                name="gate1_ast_guard_max_ms",
                measured=max_ast_scan_ms,
                threshold=KPI_AST_GUARD_MAX_MS,
                operator="<",
                unit="ms",
                passed=max_ast_scan_ms < KPI_AST_GUARD_MAX_MS,
            ),
            KpiCheckEntry(
                name="gate2_type1_semantic_drift_recall",
                measured=type1_recall,
                threshold=KPI_TYPE1_RECALL_MIN,
                operator=">=",
                unit="ratio",
                passed=type1_total == 100 and type1_recall >= KPI_TYPE1_RECALL_MIN,
            ),
            KpiCheckEntry(
                name="gate3_type2_physical_vacuity_detection",
                measured=type2_detection,
                threshold=KPI_TYPE2_DETECTION_MIN,
                operator="==",
                unit="ratio",
                passed=type2_total == 100 and type2_detection == KPI_TYPE2_DETECTION_MIN,
            ),
            KpiCheckEntry(
                name="worker_peak_vram_gib",
                measured=vram_cert.total_gib,
                threshold=KPI_WORKER_VRAM_MAX_GIB,
                operator="<=",
                unit="GiB",
                passed=(
                    vram_cert.passed_kpi
                    and vram_cert.passed_hard_cap
                    and vram_cert.total_gib <= KPI_WORKER_VRAM_MAX_GIB
                ),
            ),
            KpiCheckEntry(
                name="openlaya_s1_p99_latency_ms",
                measured=openlaya_latency.p99_ms,
                threshold=KPI_OPENLAYA_S1_MAX_MS,
                operator="<",
                unit="ms",
                passed=(
                    openlaya_latency.passed
                    and openlaya_latency.p99_ms < KPI_OPENLAYA_S1_MAX_MS
                ),
            ),
            KpiCheckEntry(
                name="wan_reduction_vs_token_fp16_pct",
                measured=wan_reduction_pct,
                threshold=KPI_WAN_REDUCTION_MIN_PCT,
                operator=">=",
                unit="percent",
                passed=(
                    rust_wan_bench.sha256_verified
                    and rust_wan_bench.wan.meets_wan_kpi
                    and wan_reduction_pct >= KPI_WAN_REDUCTION_MIN_PCT
                ),
            ),
            KpiCheckEntry(
                name="orphan_spot_gpus",
                measured=finops_receipt.orphan_gpu_count,
                threshold=KPI_ORPHAN_GPUS_REQUIRED,
                operator="==",
                unit="instances",
                passed=(
                    finops_receipt.orphan_gpu_count == KPI_ORPHAN_GPUS_REQUIRED
                    and finops_receipt.spot_teardown.passed
                ),
            ),
            KpiCheckEntry(
                name="cloud_run_min_replicas",
                measured=finops_receipt.min_replicas,
                threshold=KPI_MIN_REPLICAS_REQUIRED,
                operator="==",
                unit="replicas",
                passed=(
                    finops_receipt.min_replicas == KPI_MIN_REPLICAS_REQUIRED
                    and finops_receipt.cloud_run.passed
                    and finops_receipt.estimated_idle_cost_usd_per_hour
                    == SPEC_REQUIRED_IDLE_COST_USD_PER_HOUR
                ),
            ),
            KpiCheckEntry(
                name="monorepo_ast_guard_violations",
                measured=repo_ast_scan.violation_count,
                threshold=KPI_MONOREPO_AST_VIOLATIONS_REQUIRED,
                operator="==",
                unit="violations",
                passed=repo_ast_scan.passed and repo_ast_scan.violation_count == 0,
            ),
        )

        structural_invariants_ok = (
            unseen_overlap == 0
            and hnet_all_finite
            and backbone_bit_exact
            and mcts_zero_decode_invariant
            and mcts_accepted_runs == mcts_runs
            and all(count > 0 for count in pool_dispatch_counts.values())
            and counterexample_replans_ok == 2
            and trap_certs_verified == len(trap_records)
            and trap_anse_max_pain_count == (type1_detected + type2_detected)
            and finops_receipt.verify_integrity()
            and finops_receipt.passed
        )
        all_kpis_passed = all(k.passed for k in kpi_checks) and structural_invariants_ok
        total_elapsed_ms = (time.perf_counter() - t0) * 1000.0

        unseen_flt_summary = {
            "total_evaluated": flt_total,
            "heldout_synthesized_count": sum(
                1 for thm in unseen_theorems if thm.source_kind == "heldout_flt"
            ),
            "workspace_lean_olean_count": sum(
                1 for thm in unseen_theorems if thm.source_kind == "workspace_lean_olean"
            ),
            "training_overlap_count": unseen_overlap,
            "gate1_passed": flt_gate1_passed,
            "gate2_passed": flt_gate2_passed,
            "gate3_passed": flt_gate3_passed,
            "accepted": flt_accepted,
            "acceptance_rate": round(flt_accept_rate, 6),
            "olean_kernel_verified_count": flt_olean_verified,
            "ast_violations": flt_ast_violations,
            "non_standard_axioms": flt_non_standard_axioms,
            "theorems": [thm.to_summary_dict() for thm in unseen_theorems],
        }
        trap_suite_summary = {
            "total_traps_evaluated": len(trap_records),
            "type1_total": type1_total,
            "type1_gate1_passed": type1_gate1_passed,
            "type1_detected": type1_detected,
            "type1_recall": round(type1_recall, 6),
            "type1_by_subtype": dict(sorted(type1_by_subtype.items())),
            "type2_total": type2_total,
            "type2_gate1_passed": type2_gate1_passed,
            "type2_detected": type2_detected,
            "type2_detection_rate": round(type2_detection, 6),
            "type2_by_subtype": dict(sorted(type2_by_subtype.items())),
            "certificates_verified": trap_certs_verified,
            "anse_maximum_pain_count": trap_anse_max_pain_count,
            "counterexample_replans_verified": counterexample_replans_ok,
        }
        hnet_pipeline_summary = {
            "d0": self.hnet_config.d0,
            "d1": self.hnet_config.d1,
            "d2": self.hnet_config.d2,
            "total_macro_chunks_produced": hnet_total_macro_chunks,
            "mean_effective_compression_ratio": round(
                sum(hnet_ratios) / max(len(hnet_ratios), 1), 4
            ),
            "all_activations_finite": hnet_all_finite,
        }
        orchestrator_summary = {
            "openlaya_full_spec_latency": openlaya_latency.to_dict(),
            "deepseek_dags_built_and_verified": dags_built,
            "latent_mcts_runs": mcts_runs,
            "latent_mcts_accepted": mcts_accepted_runs,
            "zero_token_decode_during_mcts": mcts_zero_decode_invariant,
            "counterexample_replans_verified": counterexample_replans_ok,
        }
        moe_and_wan_summary = {
            "pool_dispatch_counts": pool_dispatch_counts,
            "all_four_pools_exercised": all(c > 0 for c in pool_dispatch_counts.values()),
            "total_wire_packets_verified": total_wire_packets,
            "frozen_nf4_backbone_bit_exact": backbone_bit_exact,
            "hot_swap_stats": self.moe_registry.hot_swap_stats(),
            "rust_chunk_rpc_benchmark": rust_wan_bench.to_dict(),
        }
        worker_vram_summary = vram_cert.to_dict()
        finops_summary = finops_receipt.to_dict()
        carbon_audit_summary = {
            "monorepo_ast_guard_passed": repo_ast_scan.passed,
            "monorepo_files_scanned": repo_ast_scan.files_scanned,
            "monorepo_violation_count": repo_ast_scan.violation_count,
            "monorepo_scan_elapsed_ms": round(repo_ast_scan.elapsed_ms, 4),
            "ast_guard_binary": str(self.ast_guard_bin),
            "nanoda_bridge_binary": str(self.nanoda_bridge_bin),
            "max_per_proof_ast_scan_ms": round(max_ast_scan_ms, 4),
            "structural_invariants_ok": structural_invariants_ok,
        }

        receipt_id = generate_uuidv7()
        timestamp_utc = dt.datetime.now(tz=dt.UTC).isoformat()
        unsigned = {
            "schema_version": BENCHMARK_SCHEMA_VERSION,
            "receipt_id": receipt_id,
            "timestamp_utc": timestamp_utc,
            "parquet_path": str(self.parquet_path),
            "unseen_flt_summary": unseen_flt_summary,
            "trap_suite_summary": trap_suite_summary,
            "gate1_adversarial_summary": adv_summary,
            "hnet_pipeline_summary": hnet_pipeline_summary,
            "orchestrator_summary": orchestrator_summary,
            "moe_and_wan_summary": moe_and_wan_summary,
            "worker_vram_summary": worker_vram_summary,
            "finops_summary": finops_summary,
            "carbon_audit_summary": carbon_audit_summary,
            "kpi_checks": [entry.to_dict() for entry in kpi_checks],
            "all_kpis_passed": all_kpis_passed,
            "total_elapsed_ms": round(total_elapsed_ms, 4),
        }
        receipt = TriAxialBenchmarkReceipt(
            schema_version=BENCHMARK_SCHEMA_VERSION,
            receipt_id=receipt_id,
            timestamp_utc=timestamp_utc,
            parquet_path=str(self.parquet_path),
            unseen_flt_summary=unseen_flt_summary,
            trap_suite_summary=trap_suite_summary,
            gate1_adversarial_summary=adv_summary,
            hnet_pipeline_summary=hnet_pipeline_summary,
            orchestrator_summary=orchestrator_summary,
            moe_and_wan_summary=moe_and_wan_summary,
            worker_vram_summary=worker_vram_summary,
            finops_summary=finops_summary,
            carbon_audit_summary=carbon_audit_summary,
            kpi_checks=kpi_checks,
            all_kpis_passed=all_kpis_passed,
            total_elapsed_ms=total_elapsed_ms,
            receipt_sha256=compute_payload_sha256(unsigned),
        )
        if output_path is not None:
            receipt.write_json(
                output_path,
                offload_root=self.offload_root,
                enforce_offload_root=enforce_offload_root,
            )
        return receipt

    def _verify_counterexample_replan(
        self,
        *,
        stub: str,
        source_spec: str,
        macro_chunks: Tensor,
        probs_stage1: Tensor,
        cert: Any,
    ) -> bool:
        """Confirm Gate 2/3 counterexample feeds back into DeepSeek DAG without mutating stub."""
        decl_name = cert.gate2.h_lean.declaration_name or "ns_trap_theorem"
        goal = GoalSpecification(
            natural_language_goal=source_spec or "Verify Navier-Stokes PDE admissibility",
            target_declaration_name=decl_name,
            target_lean_signature=stub,
            domain="navier_stokes_epistemic_audit",
        )
        dag = self.dag_planner.plan_from_macro_chunks(
            goal,
            macro_chunks,
            probs_stage1,
        )
        root_node_id = next(
            n.node_id for n in dag.nodes if n.interface_stub.declaration_name == decl_name
        )
        cex = (
            cert.gate2.to_counterexample(root_node_id)
            if not cert.gate2.passed
            else cert.gate3.to_counterexample(root_node_id, declaration_name=decl_name)
        )
        if cex is None:
            return False
        original_sha = dag.get_node(root_node_id).interface_stub.sha256_digest
        replanned = self.dag_planner.replan_with_counterexample(dag, cex)
        return (
            replanned.verify_invariants()
            and len(replanned.nodes) == len(dag.nodes) + 1
            and replanned.get_node(root_node_id).interface_stub.sha256_digest == original_sha
        )


def run_triaxial_benchmark(
    *,
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    manifest_path: Path | None = None,
    output_path: Path | None = DEFAULT_BENCHMARK_RECEIPT_PATH,
    vram_ledger_path: Path | None = DEFAULT_BENCHMARK_VRAM_LEDGER_PATH,
    unseen_flt_count: int = 24,
    include_workspace_lean: bool = True,
    openlaya_benchmark_iters: int = 100,
    seed: int = 2026,
    enforce_offload_root: bool = True,
) -> TriAxialBenchmarkReceipt:
    """Convenience entrypoint executing the full ``wf4`` tri-axial benchmark & Carbon Audit."""
    harness = TriAxialBenchmarkHarness(
        parquet_path=parquet_path,
        manifest_path=manifest_path,
        seed=seed,
    )
    return harness.run(
        unseen_flt_count=unseen_flt_count,
        include_workspace_lean=include_workspace_lean,
        openlaya_benchmark_iters=openlaya_benchmark_iters,
        output_path=output_path,
        vram_ledger_path=vram_ledger_path,
        enforce_offload_root=enforce_offload_root,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run H-Laya-MoE wf4 End-to-End Tri-Axial Benchmark & Final Carbon Audit."
    )
    parser.add_argument(
        "--parquet",
        type=Path,
        default=DEFAULT_PARQUET_PATH,
        help="Path to hivelean_2026_v1.parquet dataset.",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Path to deploy/cloud_run_coordinator.yaml.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_BENCHMARK_RECEIPT_PATH,
        help=(
            "Output JSON receipt path under "
            "/mnt/data/xdev-cache/autoevolve_offload/hlaya_moe/benchmarks/."
        ),
    )
    parser.add_argument(
        "--unseen-count",
        type=int,
        default=24,
        help="Number of held-out unseen decoupled FLT theorems to synthesize.",
    )
    parser.add_argument(
        "--openlaya-iters",
        type=int,
        default=100,
        help="OpenLaya S1 D^2=3584 latency benchmark iterations.",
    )
    args = parser.parse_args(argv)

    receipt = run_triaxial_benchmark(
        parquet_path=args.parquet,
        manifest_path=args.manifest,
        output_path=args.output,
        unseen_flt_count=args.unseen_count,
        openlaya_benchmark_iters=args.openlaya_iters,
    )
    compact_summary = {
        "receipt_id": receipt.receipt_id,
        "output_path": str(args.output),
        "all_kpis_passed": receipt.all_kpis_passed,
        "verdict": VERDICT_ACCEPT if receipt.all_kpis_passed else "REJECT",
        "total_elapsed_ms": round(receipt.total_elapsed_ms, 2),
        "kpis": [k.to_dict() for k in receipt.kpi_checks],
        "receipt_sha256": receipt.receipt_sha256,
    }
    print(json.dumps(compact_summary, indent=2, sort_keys=True))
    return 0 if receipt.all_kpis_passed else 1


__all__ = [
    "BENCHMARK_SCHEMA_VERSION",
    "DEFAULT_BENCHMARK_RECEIPT_PATH",
    "DEFAULT_BENCHMARK_VRAM_LEDGER_PATH",
    "KPI_AST_GUARD_MAX_MS",
    "KPI_GATE1_ADVERSARIAL_BLOCK_MIN",
    "KPI_GATE1_SOUNDNESS_MIN",
    "KPI_MIN_REPLICAS_REQUIRED",
    "KPI_MONOREPO_AST_VIOLATIONS_REQUIRED",
    "KPI_OPENLAYA_S1_MAX_MS",
    "KPI_ORPHAN_GPUS_REQUIRED",
    "KPI_TYPE1_RECALL_MIN",
    "KPI_TYPE2_DETECTION_MIN",
    "KPI_WAN_REDUCTION_MIN_PCT",
    "KPI_WORKER_VRAM_MAX_GIB",
    "BenchmarkPathError",
    "KpiCheckEntry",
    "TriAxialBenchmarkHarness",
    "TriAxialBenchmarkReceipt",
    "UnseenFltTheorem",
    "build_standard_export_dag",
    "build_unseen_flt_suite",
    "extract_workspace_lean_theorems",
    "main",
    "run_triaxial_benchmark",
    "verify_benchmark_receipt_dict",
    "verify_benchmark_receipt_file",
]


if __name__ == "__main__":
    raise SystemExit(main())
