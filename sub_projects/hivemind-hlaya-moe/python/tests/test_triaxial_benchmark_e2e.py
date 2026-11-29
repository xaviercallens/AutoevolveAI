"""End-to-End Tri-Axial Benchmark (`wf4`), Scale-to-Zero FinOps & Carbon Audit Tests (s4-2).

Empirically verifies every Sprint 4 acceptance KPI from H_LAYA_MOE_ARCHITECTURE_SPEC.md:
1. Full end-to-end pipeline: unseen decoupled FLT theorems + real Lean 4 workspace theorems
   (.olean) + all 200 cases of `NS-Epistemic-Trap-Suite` evaluated through
   H-Net (3,3)-DC -> OpenLaya (S1) + DeepSeek DAG & Latent MCTS (S2) -> HiveChunkPacket
   -> 4 federated QLoRA MoE pools (A/B/C/D) -> StrongGravity Tri-Axial Gate.
2. Tamper-evident SHA-256 benchmark JSON receipt persisted strictly under
   `/mnt/data/xdev-cache/autoevolve_offload/hlaya_moe/benchmarks/`.
3. FinOps & Scale-to-Zero verification: `deploy/cloud_run_coordinator.yaml` asserts
   `min_replicas == 0`, `$0.00/hr` idle cost, 0 coordinator GPUs, plus negative fail-closed
   tests rejecting `minScale > 0`, attached GPUs, disabled CPU throttling, live cloud spend,
   and leaked orphan Spot GPU instances.
4. Empirical KPI enforcement:
   - 100% formal Gate 1 soundness (0 sorry, 0 non-standard axioms, < 5 ms AST scan)
   - >= 95% Type I semantic drift recall (100 Type I traps)
   - 100% Type II physical vacuity detection (100 Type II traps)
   - <= 7.20 GiB worker VRAM (6.88 GiB certified <= 7.50 GiB hard cap)
   - < 35.0 ms OpenLaya S1 p99 latency at D^2 = 3584
   - >= 80.0% WAN byte reduction via compiled Rust `hivemind-chunk-rpc`
   - 0 orphan Spot GPUs & `min_replicas == 0`
   - 0 `hlaya-ast-guard` violations across the entire monorepo (`crates/`, `python/`, `lean/`).
"""

from __future__ import annotations

import dataclasses
import json
import uuid
from pathlib import Path

import pytest

from hlaya_moe.benchmark import (
    DEFAULT_BENCHMARK_RECEIPT_PATH,
    KPI_AST_GUARD_MAX_MS,
    KPI_OPENLAYA_S1_MAX_MS,
    KPI_TYPE1_RECALL_MIN,
    KPI_TYPE2_DETECTION_MIN,
    KPI_WAN_REDUCTION_MIN_PCT,
    KPI_WORKER_VRAM_MAX_GIB,
    BenchmarkPathError,
    build_unseen_flt_suite,
    run_triaxial_benchmark,
    verify_benchmark_receipt_dict,
    verify_benchmark_receipt_file,
)
from hlaya_moe.curation import (
    OFFLOAD_ROOT,
    repo_root_from_module,
    verify_repo_sources_with_ast_guard,
)
from hlaya_moe.finops import (
    DEFAULT_CLOUD_RUN_MANIFEST_RELPATH,
    FinOpsComplianceError,
    LiveCloudSpendForbiddenError,
    SpotGpuLifecycleManager,
    SpotInstanceState,
    assert_finops_compliant,
    parse_yaml_stdlib,
    run_finops_audit,
    verify_cloud_run_manifest,
    verify_cloud_run_manifest_text,
    verify_storage_hygiene,
)
from hlaya_moe.telemetry import DEFAULT_BENCHMARKS_DIR

REPO_ROOT = repo_root_from_module()


def _scratch_offload_file(prefix: str, suffix: str = ".json") -> Path:
    out_dir = DEFAULT_BENCHMARKS_DIR / "test_receipts"
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir / f"{prefix}_{uuid.uuid4().hex[:10]}{suffix}"


def _cleanup_file(path: Path) -> None:
    if path.exists():
        path.unlink()


def test_cloud_run_coordinator_yaml_scale_to_zero_and_negative_guards() -> None:
    """Verify deploy/cloud_run_coordinator.yaml enforces min_replicas=0 & fails closed on drift."""
    manifest_path = REPO_ROOT / DEFAULT_CLOUD_RUN_MANIFEST_RELPATH
    assert manifest_path.is_file(), f"Missing Cloud Run manifest: {manifest_path}"

    raw_yaml = manifest_path.read_text(encoding="utf-8")

    # Pure-stdlib YAML parser must cleanly parse the production Knative Cloud Run manifest.
    stdlib_parsed = parse_yaml_stdlib(raw_yaml)
    assert stdlib_parsed["apiVersion"] == "serving.knative.dev/v1"
    assert stdlib_parsed["kind"] == "Service"
    tmpl_ann = stdlib_parsed["spec"]["template"]["metadata"]["annotations"]
    assert tmpl_ann["autoscaling.knative.dev/minScale"] == "0"

    report = verify_cloud_run_manifest(manifest_path)
    assert report.passed is True, f"Cloud Run FinOps violations: {report.violations}"
    assert report.min_replicas == 0
    assert report.max_replicas >= 1
    assert report.cpu_throttling_enabled is True
    assert report.coordinator_gpu_count == 0
    assert report.estimated_idle_cost_usd_per_hour == 0.0
    assert len(report.manifest_sha256) == 64

    # Negative guard 1: non-zero minScale MUST fail closed with non-zero idle burn.
    bad_min_scale = raw_yaml.replace(
        'autoscaling.knative.dev/minScale: "0"',
        'autoscaling.knative.dev/minScale: "1"',
    )
    bad_rep_1 = verify_cloud_run_manifest_text(bad_min_scale, source_name="bad_min_scale.yaml")
    assert bad_rep_1.passed is False
    assert bad_rep_1.min_replicas == 1
    assert bad_rep_1.estimated_idle_cost_usd_per_hour > 0.0
    assert any("Scale-to-zero violation" in v for v in bad_rep_1.violations)

    # Negative guard 2: disabling cpu-throttling MUST fail closed ($0 idle guarantee broken).
    bad_throttle = raw_yaml.replace(
        'run.googleapis.com/cpu-throttling: "true"',
        'run.googleapis.com/cpu-throttling: "false"',
    )
    bad_rep_2 = verify_cloud_run_manifest_text(bad_throttle, source_name="bad_throttle.yaml")
    assert bad_rep_2.passed is False
    assert bad_rep_2.cpu_throttling_enabled is False
    assert bad_rep_2.estimated_idle_cost_usd_per_hour > 0.0

    # Negative guard 3: attaching an always-on GPU to the serverless coordinator MUST fail closed.
    bad_gpu = raw_yaml.replace("memory: 2Gi", 'memory: 2Gi\n              nvidia.com/gpu: "1"')
    bad_rep_3 = verify_cloud_run_manifest_text(bad_gpu, source_name="bad_gpu.yaml")
    assert bad_rep_3.passed is False
    assert bad_rep_3.coordinator_gpu_count == 1
    assert any("always-on GPUs" in v for v in bad_rep_3.violations)

    # Negative guard 4: live SSH / billable cloud directives MUST fail closed.
    bad_ssh = raw_yaml.replace(
        'value: "true"\n            - name: HLAYA_OFFLINE_KERNEL_ONLY',
        'value: "gcloud compute ssh t4-box"\n            - name: HLAYA_OFFLINE_KERNEL_ONLY',
    )
    bad_rep_4 = verify_cloud_run_manifest_text(bad_ssh, source_name="bad_ssh.yaml")
    assert bad_rep_4.passed is False
    assert any("Forbidden live cloud spend/SSH" in v for v in bad_rep_4.violations)


def test_spot_gpu_teardown_verifier_exception_safety_and_orphan_detection() -> None:
    """Spot lifecycle manager must guarantee 0 orphans even on error and block live cloud spend."""
    mgr = SpotGpuLifecycleManager(workload_id="wf4-unit-test")

    # Live cloud provisioning is strictly forbidden fail-closed.
    with pytest.raises(LiveCloudSpendForbiddenError):
        mgr.provision_offline_lease(offline_simulated=False)

    # Normal session tears down all leases cleanly on exit.
    with mgr.spot_benchmark_session(gpu_count=2) as active_leases:
        assert len(active_leases) == 2
        assert len({lease.instance_id for lease in active_leases}) == 2
        assert all(lease.state is SpotInstanceState.ACTIVE for lease in active_leases)
        assert all(lease.offline_simulated is True for lease in active_leases)

    assert mgr.last_teardown_report is not None
    assert mgr.last_teardown_report.passed is True
    assert mgr.last_teardown_report.provisioned_count == 2
    assert mgr.last_teardown_report.terminated_count == 2
    assert mgr.last_teardown_report.orphan_gpu_count == 0
    assert mgr.last_teardown_report.post_teardown_hourly_burn_usd == 0.0
    assert mgr.last_teardown_report.verify_integrity() is True

    # Exception inside benchmark session MUST STILL execute automatic teardown with 0 orphans.
    err_mgr = SpotGpuLifecycleManager(workload_id="wf4-exception-teardown")
    with (
        pytest.raises(RuntimeError, match="simulated benchmark crash"),
        err_mgr.spot_benchmark_session(gpu_count=1),
    ):
        raise RuntimeError("simulated benchmark crash")
    assert err_mgr.last_teardown_report is not None
    assert err_mgr.last_teardown_report.passed is True
    assert err_mgr.last_teardown_report.orphan_gpu_count == 0

    # Fault-injected leaked lease MUST be caught by verify_zero_orphans() and fail FinOps audit.
    leak_mgr = SpotGpuLifecycleManager(workload_id="wf4-orphan-detection")
    leaked = leak_mgr.provision_offline_lease(gpu_type="l4-spot-offline-sim")
    leak_mgr.mark_orphaned(leaked.instance_id)

    orphan_report = leak_mgr.verify_zero_orphans()
    assert orphan_report.passed is False
    assert orphan_report.orphan_gpu_count == 1
    assert leaked.instance_id in orphan_report.orphan_instance_ids
    assert orphan_report.post_teardown_hourly_burn_usd > 0.0

    bad_finops = run_finops_audit(spot_manager=leak_mgr)
    assert bad_finops.passed is False
    assert bad_finops.orphan_gpu_count == 1
    with pytest.raises(FinOpsComplianceError):
        assert_finops_compliant(bad_finops)

    # Reaping orphans restores strict 0-orphan compliance.
    reaped = leak_mgr.force_reap_orphans()
    assert reaped == (leaked.instance_id,)
    clean_finops = run_finops_audit(spot_manager=leak_mgr)
    assert_finops_compliant(clean_finops)
    assert clean_finops.min_replicas == 0
    assert clean_finops.orphan_gpu_count == 0
    assert clean_finops.estimated_idle_cost_usd_per_hour == 0.0

    # Storage hygiene confirms .cargo/config.toml offline + offload root alignment.
    hygiene = verify_storage_hygiene(repo_root=REPO_ROOT)
    assert hygiene.passed is True
    assert hygiene.cargo_offline_enabled is True
    assert hygiene.datasets_under_offload is True
    assert hygiene.benchmarks_under_offload is True


def test_end_to_end_wf4_triaxial_benchmark_kpis_and_sha256_receipt() -> None:
    """Run full wf4 benchmark across unseen FLT + 200 traps and verify every acceptance KPI."""
    receipt_path = DEFAULT_BENCHMARK_RECEIPT_PATH
    vram_ledger_path = _scratch_offload_file("wf4_e2e_vram_ledger", ".jsonl")

    try:
        receipt = run_triaxial_benchmark(
            output_path=receipt_path,
            vram_ledger_path=vram_ledger_path,
            unseen_flt_count=24,
            include_workspace_lean=True,
            openlaya_benchmark_iters=100,
        )

        # 1. Receipt exists strictly under offload root and passes SHA-256 verification.
        assert receipt_path.is_file()
        assert str(receipt_path.resolve()).startswith(str(OFFLOAD_ROOT.resolve()))
        assert receipt.verify_integrity() is True
        disk_ok, disk_payload = verify_benchmark_receipt_file(receipt_path)
        assert disk_ok is True
        assert disk_payload["receipt_sha256"] == receipt.receipt_sha256

        # 2. Overall pass verdict & all 11 KPI entries green.
        assert receipt.all_kpis_passed is True, (
            f"Failed KPIs: {[k.to_dict() for k in receipt.kpi_checks if not k.passed]}, "
            f"carbon={receipt.carbon_audit_summary}, orchestrator={receipt.orchestrator_summary}"
        )
        assert all(k.passed for k in receipt.kpi_checks)

        # Tampering with any field invalidates the SHA-256 receipt immediately.
        tampered_payload = dict(disk_payload)
        tampered_payload["all_kpis_passed"] = not bool(disk_payload["all_kpis_passed"])
        assert verify_benchmark_receipt_dict(tampered_payload) is False
        tampered_obj = dataclasses.replace(receipt, all_kpis_passed=not receipt.all_kpis_passed)
        assert tampered_obj.verify_integrity() is False

        # Disk hygiene blocks writing benchmark receipts outside offload root (e.g. /tmp).
        with pytest.raises(BenchmarkPathError):
            receipt.write_json(Path("/tmp/illegal_root_benchmark_receipt.json"))

        # 3. Unseen decoupled FLT theorems (disjoint from training Parquet) + real Lean .olean.
        flt = receipt.unseen_flt_summary
        assert flt["heldout_synthesized_count"] == 24
        assert flt["workspace_lean_olean_count"] == 7
        assert flt["total_evaluated"] == 31
        assert flt["training_overlap_count"] == 0
        assert flt["gate1_passed"] == 31
        assert flt["gate2_passed"] == 31
        assert flt["gate3_passed"] == 31
        assert flt["accepted"] == 31
        assert flt["olean_kernel_verified_count"] == 7
        assert flt["ast_violations"] == 0
        assert flt["non_standard_axioms"] == 0

        # 4. Gate 1 formal soundness = 100%, adversarial block rate = 100%, AST scan < 5 ms.
        assert receipt.get_kpi("gate1_formal_soundness_rate").measured == 1.0
        assert receipt.get_kpi("gate1_adversarial_block_rate").measured == 1.0
        assert receipt.gate1_adversarial_summary["blocked_probes"] == 11
        assert receipt.get_kpi("gate1_ast_guard_max_ms").measured < KPI_AST_GUARD_MAX_MS

        # 5. Full 200-case NS-Epistemic-Trap-Suite: >= 95% Type I recall & 100% Type II detection.
        traps = receipt.trap_suite_summary
        assert traps["total_traps_evaluated"] == 200
        assert traps["type1_total"] == 100
        assert traps["type1_gate1_passed"] == 100
        assert traps["type1_recall"] >= KPI_TYPE1_RECALL_MIN
        assert traps["type1_detected"] == 100
        assert traps["type2_total"] == 100
        assert traps["type2_gate1_passed"] == 100
        assert traps["type2_detection_rate"] == KPI_TYPE2_DETECTION_MIN
        assert traps["type2_detected"] == 100
        assert traps["certificates_verified"] == 200
        assert traps["anse_maximum_pain_count"] == 200
        assert traps["counterexample_replans_verified"] == 2

        # 6. Full pipeline exercised: H-Net -> OpenLaya/DeepSeek/MCTS -> 4 MoE pools -> WAN RPC.
        assert receipt.hnet_pipeline_summary["all_activations_finite"] is True
        assert receipt.hnet_pipeline_summary["total_macro_chunks_produced"] > 200
        assert receipt.orchestrator_summary["deepseek_dags_built_and_verified"] == 31
        assert receipt.orchestrator_summary["latent_mcts_runs"] == 4
        assert receipt.orchestrator_summary["latent_mcts_accepted"] == 4
        assert receipt.orchestrator_summary["zero_token_decode_during_mcts"] is True

        moe_wan = receipt.moe_and_wan_summary
        assert moe_wan["all_four_pools_exercised"] is True
        assert moe_wan["frozen_nf4_backbone_bit_exact"] is True
        assert moe_wan["total_wire_packets_verified"] > 450
        for pool_name in ("MoE-Pool-A", "MoE-Pool-B", "MoE-Pool-C", "MoE-Pool-D"):
            assert moe_wan["pool_dispatch_counts"][pool_name] > 0

        # 7. Hardware & Systems KPIs: VRAM <= 7.2 GiB, OpenLaya < 35 ms, WAN >= 80%.
        assert receipt.get_kpi("worker_peak_vram_gib").measured <= KPI_WORKER_VRAM_MAX_GIB
        assert receipt.worker_vram_summary["total_gib"] == pytest.approx(6.88, abs=1e-4)
        assert receipt.get_kpi("openlaya_s1_p99_latency_ms").measured < KPI_OPENLAYA_S1_MAX_MS
        assert receipt.get_kpi("wan_reduction_vs_token_fp16_pct").measured >= (
            KPI_WAN_REDUCTION_MIN_PCT
        )

        # 8. Scale-to-Zero FinOps & Carbon Zero-Stub Monorepo Audit.
        assert receipt.get_kpi("orphan_spot_gpus").measured == 0
        assert receipt.get_kpi("cloud_run_min_replicas").measured == 0
        assert receipt.finops_summary["estimated_idle_cost_usd_per_hour"] == 0.0
        assert receipt.get_kpi("monorepo_ast_guard_violations").measured == 0
        assert receipt.carbon_audit_summary["monorepo_ast_guard_passed"] is True
        assert receipt.carbon_audit_summary["monorepo_files_scanned"] >= 30

        # Double-check persisted JSON is clean valid UTF-8 JSON with expected top-level keys.
        reloaded = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert reloaded["schema_version"] == "1.0.0"
        assert reloaded["all_kpis_passed"] is True
    finally:
        _cleanup_file(vram_ledger_path)


def test_unseen_flt_suite_self_contained_and_monorepo_zero_stub_carbon_audit() -> None:
    """Confirm unseen FLT units respect <= 8192 B limit and full monorepo has 0 AST violations."""
    suite = build_unseen_flt_suite(count=16, include_workspace_lean=True, repo_root=REPO_ROOT)
    assert len(suite) == 23
    for thm in suite:
        assert 0 < len(thm.raw_utf8_bytes) <= 8192
        assert len(thm.interface_sha256) == 64

    repo_scan = verify_repo_sources_with_ast_guard(REPO_ROOT)
    assert repo_scan.passed is True, f"Monorepo AST violations: {repo_scan.violations}"
    assert repo_scan.violation_count == 0
    assert repo_scan.files_scanned >= 30
