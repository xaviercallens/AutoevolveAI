#!/usr/bin/env python3
"""Gemini 4 Intelligence Tier Router (Carbon <-> Neon <-> Hydrogen <-> Flash-Lite).

Provides a unified, verified routing table and headless `agy -p` bridge for
Google Antigravity workflows, skills, and goal-driven autonomy loops:

  - Tier 1 (CARBON)         : `gemini-4-carbon-high` (fallback `gemini-4-carbon-medium`)
      Maximum-depth frontier reasoning: mathematical WSP operator synthesis,
      architectural planning, hard failure escalation, and goal convergence audits.
      Invoked via headless `agy -p --model gemini-4-carbon-high --output-format json`.
  - Tier 2 (NEON)           : `gemini-4-neon-xhigh` / `gemini-4-neon-high`
      Production frontier sweet spot between Carbon and Hydrogen: complex cleanroom
      module authoring, multi-file refactoring, NeuroController/JEPA engineering,
      and attempt-1 verification repair.
      In `run_workflow` (when parent session runs Gemini 4 Neon), mapped natively
      to `model="inherit"`.
  - Tier 3A (HYDROGEN_XHIGH): `gemini-4-hydrogen-xhigh`
      High-velocity deep execution: well-scoped Noel-at-Scale authoring and
      independent test/coverage/compliance verification.
      In `run_workflow`, mapped natively to `model="pro"`.
  - Tier 3B (HYDROGEN_HIGH) : `gemini-4-hydrogen-high`
      High-velocity routine execution: PR commit/push/creation, backlog & plan sync,
      PR gatekeeper checks, and targeted paper section scouting.
      In `run_workflow`, mapped natively to `model="flash"`.
  - Tier 0 (FLASH_LITE)     : `gemini-3.5-flash-lite`
      Ultra-cheap mechanical fan-out: parallel read-only git/backlog scouts,
      cross-workflow collision guards, and deterministic static security scans.
      In `run_workflow`, mapped natively to `model="flash_lite"`.

Note: `gemini-4-argon`, `gemini-3.8-flash`, `gpt-oss-120b`, and Claude 4.6 are
retiring on 2026-11-30 and are intentionally excluded from all active tiers.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

AUTONOMY_DIR = Path("/home/xavkal/xdev/AutoevolveAI/.agents/autonomy")
TELEMETRY_LOG = AUTONOMY_DIR / "model_tier_telemetry.jsonl"

# Native run_workflow `agent(..., model=...)` tier constants (verified empirically):
WORKFLOW_TIER_NEON = "inherit"          # Inherits coordinator's Gemini 4 Neon (XHigh)
WORKFLOW_TIER_HYDROGEN_XHIGH = "pro"    # Resolves to gemini-4-hydrogen-tiered-xhigh
WORKFLOW_TIER_HYDROGEN_HIGH = "flash"   # Resolves to gemini-4-hydrogen-tiered-high
WORKFLOW_TIER_FLASH_LITE = "flash_lite" # Resolves to gemini-3.5-flash-lite


@dataclass(frozen=True)
class ModelTierSpec:
    tier: str
    family: str
    cli_slug: str
    fallback_slug: str
    workflow_alias: str | None
    intelligence_rank: int
    intended_tasks: tuple[str, ...]


TIER_REGISTRY: dict[str, ModelTierSpec] = {
    "carbon": ModelTierSpec(
        tier="carbon",
        family="Gemini 4 Carbon",
        cli_slug="gemini-4-carbon-high",
        fallback_slug="gemini-4-carbon-medium",
        workflow_alias=None,  # Invoked via headless agy -p (or fallback to Neon inherit)
        intelligence_rank=4,
        intended_tasks=(
            "math_wsp_synthesis",
            "architecture_plan",
            "goal_convergence_audit",
            "double_failure_escalation",
            "security_epistemic_adjudication",
            "roadmap_paper_v450_synthesis",
        ),
    ),
    "neon": ModelTierSpec(
        tier="neon",
        family="Gemini 4 Neon",
        cli_slug="gemini-4-neon-xhigh",
        fallback_slug="gemini-4-neon-high",
        workflow_alias=WORKFLOW_TIER_NEON,
        intelligence_rank=3,
        intended_tasks=(
            "neuro_controller_authoring",
            "jepa_brain_reward_authoring",
            "milestone_triage",
            "verification_repair",
            "gateway_or_security_slice",
            "dynamic_slice_synthesis",
        ),
    ),
    "hydrogen_xhigh": ModelTierSpec(
        tier="hydrogen_xhigh",
        family="Gemini 4 Hydrogen (XHigh)",
        cli_slug="gemini-4-hydrogen-xhigh",
        fallback_slug="gemini-4-hydrogen-high",
        workflow_alias=WORKFLOW_TIER_HYDROGEN_XHIGH,
        intelligence_rank=2,
        intended_tasks=(
            "noel_scale_authoring",
            "independent_test_coverage_verify",
            "deterministic_unit_test_authoring",
            "standard_code_fix",
        ),
    ),
    "hydrogen_high": ModelTierSpec(
        tier="hydrogen_high",
        family="Gemini 4 Hydrogen (High)",
        cli_slug="gemini-4-hydrogen-high",
        fallback_slug="gemini-4-hydrogen-medium",
        workflow_alias=WORKFLOW_TIER_HYDROGEN_HIGH,
        intelligence_rank=1,
        intended_tasks=(
            "pr_publish_and_sync",
            "gatekeeper_merge_check",
            "targeted_paper_scout",
            "agy_control_audit",
            "artifact_doc_sync",
        ),
    ),
    "flash_lite": ModelTierSpec(
        tier="flash_lite",
        family="Gemini 3.5 Flash Lite",
        cli_slug="gemini-3.5-flash-lite",
        fallback_slug="gemini-4-hydrogen-low",
        workflow_alias=WORKFLOW_TIER_FLASH_LITE,
        intelligence_rank=0,
        intended_tasks=(
            "backlog_git_scout",
            "cross_workflow_conflict_guard",
            "static_security_scanner_run",
            "goal_telemetry_sensor",
        ),
    ),
}

TASK_TO_TIER: dict[str, str] = {
    task: tier
    for tier, spec in TIER_REGISTRY.items()
    for task in spec.intended_tasks
}

ESCALATION_ORDER: tuple[str, ...] = (
    "flash_lite",
    "hydrogen_high",
    "hydrogen_xhigh",
    "neon",
    "carbon",
)


def recommend_tier(task_type: str, attempt: int = 1, stall_count: int = 0) -> ModelTierSpec:
    """Select the right intelligence tier with automatic upward escalation on retries/stalls."""
    base_tier = TASK_TO_TIER.get(task_type, "neon")
    idx = ESCALATION_ORDER.index(base_tier)
    if attempt >= 2:
        idx = min(len(ESCALATION_ORDER) - 1, idx + 1)
    if stall_count >= 2:
        idx = len(ESCALATION_ORDER) - 1  # Escalate directly to Gemini 4 Carbon
    return TIER_REGISTRY[ESCALATION_ORDER[idx]]


def _log_telemetry(record: dict[str, Any]) -> None:
    try:
        AUTONOMY_DIR.mkdir(parents=True, exist_ok=True)
        with TELEMETRY_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def invoke_headless_tier(
    prompt: str,
    tier: str = "carbon",
    schema: dict[str, Any] | None = None,
    timeout_seconds: int = 180,
    cwd: str | None = None,
    task_label: str = "unspecified",
    allow_fallback_to_neon: bool = True,
) -> dict[str, Any]:
    """Invoke an explicit Gemini 4 model tier (`carbon`, `neon`, `hydrogen_*`) via `agy -p`.

    Returns a dict containing `ok`, `tier_used`, `model_slug`, `structured_output`,
    `response`, `duration_seconds`, `usage`, and `error` (if failed).
    """
    spec = TIER_REGISTRY.get(tier, TIER_REGISTRY["carbon"])
    agy_bin = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE") or shutil.which("agy") or "/home/xavkal/.local/bin/agy"

    candidates = [(spec.tier, spec.cli_slug)]
    if spec.fallback_slug and spec.fallback_slug != spec.cli_slug:
        candidates.append((f"{spec.tier}_fallback", spec.fallback_slug))
    if allow_fallback_to_neon and spec.tier == "carbon":
        candidates.append(("neon_fallback", TIER_REGISTRY["neon"].cli_slug))

    last_error = "no_attempt"
    effective_prompt = prompt
    if schema is not None:
        effective_prompt = (
            "IMPORTANT: Do NOT call shell, file, or web tools. Perform pure deep reasoning strictly from "
            "the context provided below and IMMEDIATELY return the JSON matching the required schema.\n\n"
            + prompt
        )
    per_candidate_timeout = max(45, min(timeout_seconds, 110))

    for candidate_tier, slug in candidates:
        cmd = [
            agy_bin,
            "-p",
            effective_prompt,
            "--model",
            slug,
            "--disable-slash-commands",
            "--output-format",
            "json",
            "--print-timeout",
            f"{per_candidate_timeout}s",
        ]
        if schema is not None:
            cmd.extend(["--json-schema", json.dumps(schema)])

        started = dt.datetime.now(dt.UTC).isoformat()
        try:
            proc = subprocess.run(
                cmd,
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=per_candidate_timeout + 20,
                check=False,
            )
        except subprocess.TimeoutExpired:
            last_error = f"timeout after {timeout_seconds}s on {slug}"
            _log_telemetry(
                {
                    "ts_utc": started,
                    "task_label": task_label,
                    "requested_tier": tier,
                    "candidate_tier": candidate_tier,
                    "model_slug": slug,
                    "ok": False,
                    "error": last_error,
                }
            )
            continue
        except OSError as exc:
            last_error = f"os_error launching {agy_bin}: {exc}"
            break

        stdout = (proc.stdout or "").strip()
        parsed: dict[str, Any] | None = None
        if stdout:
            for line in reversed(stdout.splitlines()):
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    try:
                        parsed = json.loads(line)
                        break
                    except json.JSONDecodeError:
                        continue

        if proc.returncode == 0 and parsed and parsed.get("status") == "SUCCESS":
            result = {
                "ok": True,
                "tier_used": candidate_tier,
                "model_slug": slug,
                "conversation_id": parsed.get("conversation_id", ""),
                "structured_output": parsed.get("structured_output"),
                "response": parsed.get("response", ""),
                "duration_seconds": parsed.get("duration_seconds", 0.0),
                "usage": parsed.get("usage", {}),
                "error": None,
            }
            _log_telemetry(
                {
                    "ts_utc": started,
                    "task_label": task_label,
                    "requested_tier": tier,
                    "tier_used": candidate_tier,
                    "model_slug": slug,
                    "ok": True,
                    "duration_seconds": result["duration_seconds"],
                    "total_tokens": result["usage"].get("total_tokens", 0),
                }
            )
            return result

        last_error = (
            (parsed.get("error") if parsed else None)
            or (proc.stderr or "").strip()[:400]
            or f"exit={proc.returncode}"
        )
        _log_telemetry(
            {
                "ts_utc": started,
                "task_label": task_label,
                "requested_tier": tier,
                "candidate_tier": candidate_tier,
                "model_slug": slug,
                "ok": False,
                "error": last_error,
            }
        )

    return {
        "ok": False,
        "tier_used": None,
        "model_slug": None,
        "conversation_id": "",
        "structured_output": None,
        "response": "",
        "duration_seconds": 0.0,
        "usage": {},
        "error": last_error,
    }


def _build_cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Gemini 4 Carbon / Neon / Hydrogen / Flash-Lite Intelligence Tier Router"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("matrix", help="Print the full Gemini 4 tier routing matrix as JSON")

    p_rec = sub.add_parser("recommend", help="Recommend a tier for a task type / retry / stall count")
    p_rec.add_argument("--task", required=True, help="Task category (e.g. math_wsp_synthesis, neuro_controller_authoring)")
    p_rec.add_argument("--attempt", type=int, default=1)
    p_rec.add_argument("--stall-count", type=int, default=0)

    p_inv = sub.add_parser("invoke", help="Invoke a specific Gemini 4 model tier headlessly via `agy -p`")
    p_inv.add_argument("--tier", choices=list(TIER_REGISTRY.keys()), default="carbon")
    p_inv.add_argument("--prompt", required=True)
    p_inv.add_argument("--schema-json", default=None, help="Optional JSON schema string")
    p_inv.add_argument("--timeout", type=int, default=180)
    p_inv.add_argument("--cwd", default=None)
    p_inv.add_argument("--task-label", default="cli_invoke")
    p_inv.add_argument("--no-fallback", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_cli().parse_args(argv)
    if args.cmd == "matrix":
        payload = {k: asdict(v) for k, v in TIER_REGISTRY.items()}
        print(json.dumps(payload, indent=2))
        return 0
    if args.cmd == "recommend":
        spec = recommend_tier(args.task, attempt=args.attempt, stall_count=args.stall_count)
        print(json.dumps(asdict(spec), indent=2))
        return 0
    if args.cmd == "invoke":
        schema = json.loads(args.schema_json) if args.schema_json else None
        res = invoke_headless_tier(
            prompt=args.prompt,
            tier=args.tier,
            schema=schema,
            timeout_seconds=args.timeout,
            cwd=args.cwd,
            task_label=args.task_label,
            allow_fallback_to_neon=not args.no_fallback,
        )
        print(json.dumps(res, indent=2))
        return 0 if res["ok"] else 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
