"""Goal-Driven Autonomous Convergence Loop Workflow (Carbon <-> Neon <-> Hydrogen <-> Flash-Lite).

Implements an evidence-based, multi-horizon goal convergence loop over
`/home/xavkal/xdev/AutoevolveAI/.agents/autonomy/goals.json`:

  1. Phase 1 — Deterministic Telemetry Sensing (Flash-Lite):
     Collects concrete evidence across open HiveMind/AutoevolveAI PRs, backlogs,
     PILOT18 offload vault lock, host OS nightly cron logs, and disk space.
  2. Phase 2 — Goal Progress Update & Stall Detection (Hydrogen High):
     Updates `.agents/autonomy/goals.json` metrics & `stall_count` via `goal_manager.py`
     and identifies the highest-priority unblocked action (or any stalled/completing goal).
  3. Phase 3 — Tiered Action & Escalation (Hydrogen / Neon / Carbon):
     - Normal mechanical unblocking (e.g., gatekeeper check or telemetry refresh) -> Hydrogen High.
     - Complex engineering diagnosis / CI-timeout root-cause analysis -> Gemini 4 Neon (XHigh).
     - Any goal with `stall_count >= max_stall_before_carbon` OR claiming `COMPLETED` ->
       **Gemini 4 Carbon (High)** via `model_tier_router.py` performs an adversarial
       evidence-based convergence audit (verifying every exit criterion against real receipts
       before declaring `COMPLETED` or issuing a concrete unblock plan).
  4. Phase 4 — Receipt Logging & State Persistence (Flash-Lite):
     Appends structured audit record to `.agents/autonomy/goal_loop_runs.jsonl`.
"""

import asyncio
import json
import subprocess

AUTON_DIR = "/home/xavkal/xdev/AutoevolveAI/.agents/autonomy"
GOALS_PATH = f"{AUTON_DIR}/goals.json"
GOAL_RUNS_LOG = f"{AUTON_DIR}/goal_loop_runs.jsonl"
ROUTER_PY = "/home/xavkal/xdev/AutoevolveAI/.agents/workflows/model_tier_router.py"
GOAL_MGR_PY = "/home/xavkal/xdev/AutoevolveAI/.agents/skills/goal-driven-autonomy-loop/scripts/goal_manager.py"
GATEKEEPER_WT = "/home/xavkal/xdev/AutoevolveAI/sub_projects/hivemind/worktrees/pr-gatekeeper"
PILOT18_OFFLOAD = "/mnt/data/xdev-cache/autoevolve_offload/reine_cortex_pilots/pilot18_llm_guided_qwen25_15b_nf4_d4_ofc"

TIER_NEON = "inherit"          # Gemini 4 Neon (XHigh)
TIER_HYDROGEN_HIGH = "flash"   # Gemini 4 Hydrogen (High)
TIER_SCOUT_LITE = "flash_lite" # Gemini 3.5 Flash Lite

SENSE_SCHEMA = {
    "type": "object",
    "properties": {
        "hivemind_open_workflow_prs": {"type": "array", "items": {"type": "integer"}},
        "autoevolve_open_prs": {"type": "integer"},
        "pilot18_running": {"type": "boolean"},
        "pilot18_vault_locked": {"type": "boolean"},
        "nightly_retrain_status": {"type": "string"},
        "kev_decision_status": {"type": "string"},
        "root_avail_mib": {"type": "integer"},
        "data_avail_gib": {"type": "integer"},
        "backlog_summary": {"type": "string"},
    },
    "required": [
        "hivemind_open_workflow_prs",
        "autoevolve_open_prs",
        "pilot18_running",
        "pilot18_vault_locked",
        "nightly_retrain_status",
        "kev_decision_status",
        "root_avail_mib",
        "data_avail_gib",
        "backlog_summary",
    ],
}

DECIDE_SCHEMA = {
    "type": "object",
    "properties": {
        "needs_carbon_audit": {"type": "boolean"},
        "carbon_audit_reason": {"type": "string"},
        "focus_goal_id": {"type": "string"},
        "recommended_tier": {"type": "string", "enum": ["flash_lite", "hydrogen_high", "hydrogen_xhigh", "neon", "carbon"]},
        "concrete_action": {"type": "string"},
        "goals_claiming_completion": {"type": "array", "items": {"type": "string"}},
        "stalled_goals": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "needs_carbon_audit",
        "carbon_audit_reason",
        "focus_goal_id",
        "recommended_tier",
        "concrete_action",
        "goals_claiming_completion",
        "stalled_goals",
    ],
}

CARBON_AUDIT_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["CONTINUE", "UNBLOCK_REQUIRED", "GOAL_COMPLETED"]},
        "audited_goal_id": {"type": "string"},
        "verified_criteria": {"type": "array", "items": {"type": "string"}},
        "missing_evidence": {"type": "array", "items": {"type": "string"}},
        "next_high_leverage_step": {"type": "string"},
    },
    "required": [
        "verdict",
        "audited_goal_id",
        "verified_criteria",
        "missing_evidence",
        "next_high_leverage_step",
    ],
}

EXECUTE_SCHEMA = {
    "type": "object",
    "properties": {
        "goal_id": {"type": "string"},
        "action_taken": {"type": "string"},
        "evidence_recorded": {"type": "string"},
        "status_after": {"type": "string"},
    },
    "required": ["goal_id", "action_taken", "evidence_recorded", "status_after"],
}


async def invoke_carbon_audit(prompt: str, timeout: int = 110) -> dict | None:
    cmd = [
        "python3",
        ROUTER_PY,
        "invoke",
        "--tier",
        "carbon",
        "--task-label",
        "goal_loop_carbon_audit",
        "--timeout",
        str(timeout),
        "--no-fallback",
        "--schema-json",
        json.dumps(CARBON_AUDIT_SCHEMA),
        "--prompt",
        prompt,
    ]
    try:
        proc = await asyncio.to_thread(
            subprocess.run,
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout + 130,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        log(f"Carbon Goal Audit timed out/errored ({exc}); falling back to Neon XHigh.")
        return None
    if proc.returncode == 0 and proc.stdout.strip():
        try:
            payload = json.loads(proc.stdout.strip())
            if payload.get("ok") and payload.get("structured_output"):
                log(f"Carbon Goal Audit ({payload.get('model_slug')}) done in {payload.get('duration_seconds', 0):.1f}s")
                return payload["structured_output"]
        except json.JSONDecodeError:
            pass
    return None


phase("1. Deterministic Telemetry Sensing across All 5 Goals (Flash-Lite)")
telemetry = await agent(
    prompt=f"""Collect deterministic live telemetry for the Goal Loop (`ZERO T4 SSH`, NEVER call `hivemind/coder`).
Run ONE chained read-only shell command checking:
1. `env -u GITHUB_TOKEN -u GH_TOKEN gh pr list -R xaviercallens/HiveMind --state open --limit 25 --json number,headRefName` (record only open owner workflow PR numbers `>= 1085` plus any active workflow PRs in `hivemind_open_workflow_prs`)
2. `env -u GITHUB_TOKEN -u GH_TOKEN gh pr list -R xaviercallens/AutoevolveAI --state open --limit 10 --json number`
3. `ps -eo args | grep -E "python.*pilot18_llm_guided" | grep -v grep || true` (set `pilot18_running` true ONLY if a Python process matches) and `ls {PILOT18_OFFLOAD}/*lock.json 2>/dev/null || true`
4. Read `status` from `/home/xavkal/xdev/AutoevolveAI/results/nightly_training/nightly_retrain_5am_report.json` and `status` from `/home/xavkal/xdev/AutoevolveAI/results/nightly_training/kev_retrain_decision.json`
5. `df -Pm / /mnt/data` (report `/` available MiB in `root_avail_mib` and `/mnt/data` available MiB integer-divided by 1024 in `data_avail_gib`)
6. `python3 {GOAL_MGR_PY} status --json`
Return exact observed values via `finish`.""",
    schema=SENSE_SCHEMA,
    role="Goal Telemetry Sensor (Flash-Lite)",
    model=TIER_SCOUT_LITE,
)
log(
    f"Telemetry: open_hm_prs={telemetry['hivemind_open_workflow_prs']}, "
    f"pilot18_locked={telemetry['pilot18_vault_locked']}, "
    f"nightly={telemetry['nightly_retrain_status']}/{telemetry['kev_decision_status']}, "
    f"root={telemetry['root_avail_mib']}MiB"
)

phase("2. Goal State Sync, Stall Detection & Tier Selection (Hydrogen High)")
decision = await agent(
    prompt=f"""Evaluate live telemetry against `{GOALS_PATH}` and choose the next highest-leverage goal step.

Live Telemetry:
{json.dumps(telemetry, indent=2)}

Steps:
1. Run `python3 {GOAL_MGR_PY} status` to view all goals, `stall_count`, and exit criteria.
2. Identify any goal whose exit criteria appear completely satisfied (`goals_claiming_completion`) or that has stalled (`stall_count >= max_stall_before_carbon`) -> set `needs_carbon_audit: true` if either is non-empty or if `args.get("force_carbon_audit")` is true (`args={json.dumps(args)}`).
3. Pick `focus_goal_id`, the optimal `recommended_tier` (`hydrogen_high` for routine maintenance, `neon` for complex diagnosis/code fixes, `carbon` for architecture/math/stall-breaking), and a single `concrete_action` that respects ZERO T4 SSH and never duplicates running workflows.
4. Call `finish` matching the schema.""",
    schema=DECIDE_SCHEMA,
    role="Goal Progress Evaluator (Hydrogen High)",
    model=TIER_HYDROGEN_HIGH,
)
log(
    f"Decision: focus={decision['focus_goal_id']}, tier={decision['recommended_tier']}, "
    f"carbon_audit={decision['needs_carbon_audit']}"
)

carbon_audit = None
if decision["needs_carbon_audit"]:
    phase("3A. Adversarial Evidence-Based Goal Convergence Audit (Gemini 4 Carbon High)")
    carbon_audit = await invoke_carbon_audit(
        prompt=f"""You are the Gemini 4 Carbon Goal Convergence Auditor for AutoevolveAI & Project HiveMind.
Audit goal `{decision['focus_goal_id']}` (reason: {decision['carbon_audit_reason']}) strictly against real empirical evidence — NEVER accept effort as completion.
Live Telemetry:
{json.dumps(telemetry, indent=2)}
Evaluator Decision:
{json.dumps(decision, indent=2)}
Verify which exit criteria are genuinely proven by files/SHAs/PRs, list exact missing evidence, and issue the highest-leverage next step. Enforce ZERO T4 SSH and all security/compliance guardrails.""",
    )
    if carbon_audit is None:
        log("Carbon unavailable; falling back to Gemini 4 Neon (XHigh) for goal audit.")
        carbon_audit = await agent(
            prompt=f"Perform an adversarial evidence-based goal audit for `{decision['focus_goal_id']}` using:\n{json.dumps({'telemetry': telemetry, 'decision': decision}, indent=2)}\nCall `finish`.",
            schema=CARBON_AUDIT_SCHEMA,
            role="Goal Auditor Fallback (Neon XHigh)",
            model=TIER_NEON,
        )
    log(f"Goal Audit verdict={carbon_audit['verdict']} | next={carbon_audit['next_high_leverage_step'][:140]}")

exec_tier = TIER_NEON if decision["recommended_tier"] in ("neon", "carbon") else TIER_HYDROGEN_HIGH
exec_label = "Neon XHigh" if exec_tier == TIER_NEON else "Hydrogen High"
phase(f"3B. Execute Non-Destructive Goal Delta & Persist Receipt ({exec_label})")
executed = await agent(
    prompt=f"""Execute the focused goal action and persist updated goal state cleanly (`ZERO T4 SSH`, NEVER call `hivemind/coder`, NEVER bypass security gates, NEVER launch duplicate `noel`/`neuro`/`daily` workflows).

Focus Goal: `{decision['focus_goal_id']}`
Planned Action: {decision['concrete_action']}
Carbon/Neon Audit (if run): {json.dumps(carbon_audit)}
Live Telemetry: {json.dumps(telemetry)}

Steps:
1. Perform safe, bounded, non-destructive verification/unblocking work for `{decision['focus_goal_id']}` (e.g., update goal metrics via `python3 {GOAL_MGR_PY} update ...`, verify host crontab health via `bash /home/xavkal/xdev/AutoevolveAI/scripts/setup_nightly_cron.sh --status`, check PR CI failure/timeout logs via `gh pr checks`, or sync evidence pointers — do NOT touch dirty user checkouts or locked vaults).
2. If `carbon_audit` returned `verdict == "GOAL_COMPLETED"` and `missing_evidence` is empty, mark the goal `completed` via `python3 {GOAL_MGR_PY} update --id {decision['focus_goal_id']} --status completed`; otherwise update its evidence & stall counter cleanly.
3. Append one compact JSONL receipt line to `{GOAL_RUNS_LOG}` with `run_utc`, `focus_goal_id`, `tier_used`, `carbon_verdict`, `action_taken`, and `root_avail_mib`.
4. Call `finish` matching the schema.""",
    schema=EXECUTE_SCHEMA,
    role=f"Goal Loop Executor ({exec_label})",
    model=exec_tier,
)
log(f"Goal Loop finished {executed['goal_id']}: {executed['action_taken'][:160]}")
print(
    json.dumps(
        {
            "telemetry": telemetry,
            "decision": decision,
            "carbon_audit": carbon_audit,
            "executed": executed,
        },
        indent=2,
    )
)
