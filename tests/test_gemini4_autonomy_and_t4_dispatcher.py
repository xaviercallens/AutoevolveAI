"""Deterministic unit tests for Gemini 4 tier router, goal manager, and T4 agy dispatcher."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, rel_path: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_model_tier_router_excludes_deprecated_models() -> None:
    router = _load_module("model_tier_router", ".agents/workflows/model_tier_router.py")
    forbidden = {"gemini-4-argon", "gemini-3.8-flash", "gpt-oss-120b"}
    for tier_name, spec in router.TIER_REGISTRY.items():
        for slug in (spec.cli_slug, spec.fallback_slug):
            assert slug not in forbidden, f"Deprecated model {slug} found in tier {tier_name}"
    assert "carbon" in router.TIER_REGISTRY
    assert "neon" in router.TIER_REGISTRY
    assert "hydrogen_xhigh" in router.TIER_REGISTRY


def test_goal_manager_lifecycle(tmp_path: Path) -> None:
    gm = _load_module(
        "goal_manager",
        ".agents/skills/goal-driven-autonomy-loop/scripts/goal_manager.py",
    )
    manifest = tmp_path / "goals.json"
    manifest.write_text(json.dumps({"goals": []}), encoding="utf-8")

    assert (
        gm.main(
            [
                "--manifest",
                str(manifest),
                "add",
                "--id",
                "GOAL-TEST-1",
                "--title",
                "Test Goal",
                "--priority",
                "1",
                "--criterion",
                "All tests pass",
            ]
        )
        == 0
    )
    assert (
        gm.main(
            [
                "--manifest",
                str(manifest),
                "bump-stall",
                "--id",
                "GOAL-TEST-1",
                "--reason",
                "CI timeout",
            ]
        )
        == 0
    )
    data = gm.load_manifest(manifest)
    assert data["goals"][0]["stall_count"] == 1

    assert (
        gm.main(
            [
                "--manifest",
                str(manifest),
                "update",
                "--id",
                "GOAL-TEST-1",
                "--stall-count",
                "0",
                "--status",
                "completed",
                "--evidence-json",
                '{"verified": true}',
            ]
        )
        == 0
    )
    data = gm.load_manifest(manifest)
    assert data["goals"][0]["status"] == "completed"
    assert data["goals"][0]["evidence"]["verified"] is True


def test_t4_dispatcher_probe_and_non_preemptive_skip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    disp = _load_module("t4_agy_dispatcher", ".agents/workflows/t4_agy_dispatcher.py")
    monkeypatch.setattr(disp, "TELEMETRY_LOG", tmp_path / "t4_telemetry.jsonl")

    # 1. Verify DAK metrics env attribution is appended cleanly
    monkeypatch.delenv("CLOUDSDK_METRICS_ENVIRONMENT", raising=False)
    env = disp._gcloud_env()
    assert "datacloud.antigravity" in env["CLOUDSDK_METRICS_ENVIRONMENT"].split()

    # 2. Lease busy -> must skip without invoking remote agy
    monkeypatch.setattr(
        disp,
        "probe_t4",
        lambda **_: {
            "reachable": True,
            "agy_path": "/usr/local/bin/agy",
            "lease_free": False,
            "lease_holder": "runux-ai-runtime",
            "vram_free_mib": 12000,
        },
    )
    res_busy = disp.dispatch_t4_agy(slice_id="HLAYA-S2-02", prompt="check cuda")
    assert res_busy["ok"] is False
    assert res_busy["skipped_reason"] == "gpu_lease_held_by:runux-ai-runtime"

    # 3. Insufficient free VRAM -> must skip cleanly without preempting active GPU process
    monkeypatch.setattr(
        disp,
        "probe_t4",
        lambda **_: {
            "reachable": True,
            "agy_path": "/usr/local/bin/agy",
            "lease_free": True,
            "lease_holder": None,
            "vram_free_mib": 2048,
        },
    )
    res_vram = disp.dispatch_t4_agy(
        slice_id="HLAYA-S2-02",
        prompt="check cuda",
        min_free_vram_mib=4096,
    )
    assert res_vram["ok"] is False
    assert "insufficient_free_vram" in res_vram["skipped_reason"]


def test_t4_dispatcher_executes_when_lease_and_vram_ready(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    disp = _load_module("t4_agy_dispatcher", ".agents/workflows/t4_agy_dispatcher.py")
    monkeypatch.setattr(disp, "TELEMETRY_LOG", tmp_path / "t4_telemetry.jsonl")
    monkeypatch.setattr(
        disp,
        "probe_t4",
        lambda **_: {
            "reachable": True,
            "agy_path": "/home/user/.local/bin/agy",
            "lease_free": True,
            "lease_holder": None,
            "vram_free_mib": 7293,
        },
    )
    fake_proc = MagicMock(spec=subprocess.CompletedProcess)
    fake_proc.returncode = 0
    fake_proc.stdout = json.dumps({"cuda_available": True, "peak_vram_mib": 3120.5, "passed": True})
    fake_proc.stderr = ""
    monkeypatch.setattr(disp.subprocess, "run", lambda *a, **kw: fake_proc)

    res = disp.dispatch_t4_agy(
        slice_id="HLAYA-S3-02",
        prompt="measure worker vram",
        min_free_vram_mib=4096,
    )
    assert res["ok"] is True
    assert res["vram_free_mib_at_dispatch"] == 7293
    assert res["agy_output"]["cuda_available"] is True
    assert (tmp_path / "t4_telemetry.jsonl").exists()
