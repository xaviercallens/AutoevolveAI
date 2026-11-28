---
name: gemini4-tier-router
description: Routes agent tasks, dynamic workflows, crons, and goal loops to the optimal Gemini 4 intelligence tier across Carbon, Neon, Hydrogen, and Flash-Lite. Use when selecting models for multi-agent workflows, escalating hard reasoning or math failures, optimizing token/quota efficiency, or invoking Gemini 4 Carbon headlessly.
---

# Gemini 4 Intelligence Tier Router (`Carbon` ↔ `Neon` ↔ `Hydrogen`)

Select the minimum intelligence tier that guarantees first-pass correctness, and escalate upward automatically on verification failure or goal stalls.

## 1. Verified Tier Matrix (Antigravity CLI & `run_workflow`)

| Tier | Model Family | CLI Slug (`agy models`) | `run_workflow` `model=` | Best Used For |
| :--- | :--- | :--- | :--- | :--- |
| **Tier 1 — `CARBON`** | **Gemini 4 Carbon** | `gemini-4-carbon-high` (fallback `gemini-4-carbon-medium`) | Headless via [`model_tier_router.py`](../../workflows/model_tier_router.py) (`agy -p --model gemini-4-carbon-high`) | Deep mathematical WSP/Lean synthesis, long-horizon architecture, hard double-failure root-cause analysis, and adversarial Goal-Loop convergence audits. |
| **Tier 2 — `NEON`** | **Gemini 4 Neon** | `gemini-4-neon-xhigh` (coordinator) / `gemini-4-neon-high` | `"inherit"` (inherits session's Neon XHigh) | Production frontier sweet spot between Carbon and Hydrogen: complex cleanroom engineering (`Reine-Cortex`, `LLM-JEPA`, `C5` brain-reward), milestone triage, gateway/security slices, and Attempt-1 repair turns. |
| **Tier 3A — `HYDROGEN_XHIGH`** | **Gemini 4 Hydrogen (XHigh)** | `gemini-4-hydrogen-xhigh` | `"pro"` (resolves to `gemini-4-hydrogen-tiered-xhigh`) | High-velocity deep execution: well-scoped Noel-at-Scale scripts/soak tests and independent test/coverage/ruff verification. |
| **Tier 3B — `HYDROGEN_HIGH`** | **Gemini 4 Hydrogen (High)** | `gemini-4-hydrogen-high` | `"flash"` (resolves to `gemini-4-hydrogen-tiered-high`) | Routine ops: PR commit/push/creation (`gh pr create`), backlog/plan sync, PR gatekeeper merge cycles, AGY audits, and targeted paper section scouting. |
| **Tier 0 — `FLASH_LITE`** | **Gemini 3.5 Flash Lite** | `gemini-3.5-flash-lite` | `"flash_lite"` | Mechanical parallel fan-out: read-only git/backlog scouts, cross-workflow file-collision guards, static security scanner runs, and goal telemetry sensors. |

> [!IMPORTANT]
> Do **not** route new workflows to `gemini-4-argon`, `gemini-3.8-flash`, `gpt-oss-120b`, or Claude 4.6 (retiring 2026-11-30).

## 2. Escalation Ladder & Decision Tree

1. **Read-only mechanical extraction / static scan?** → `flash_lite` (`model="flash_lite"`).
2. **Git/GH PR publish, doc sync, or gatekeeper pass?** → `hydrogen_high` (`model="flash"`).
3. **Well-scoped implementation or independent test/coverage verification?** → `hydrogen_xhigh` (`model="pro"`).
4. **Complex multi-file engineering, math/ML module, gateway/security code, OR Attempt-1 verification failure?** → `neon` (`model="inherit"` while coordinator runs Gemini 4 Neon).
5. **Net-new mathematical hypothesis/WSP operator synthesis, persistent double-failure diagnosis, OR Goal-Loop stall (`stall_count >= 2`) / completion audit?** → `carbon` (`model_tier_router.py invoke --tier carbon`).

## 3. CLI Black-Box Usage

Run with `--help` first or query the router directly:

```bash
# Inspect full routing matrix
python3 /home/xavkal/xdev/AutoevolveAI/.agents/workflows/model_tier_router.py matrix

# Compute recommended tier for a task with retries / stall count
python3 /home/xavkal/xdev/AutoevolveAI/.agents/workflows/model_tier_router.py recommend \
  --task math_wsp_synthesis --attempt 1 --stall-count 0

# Invoke Gemini 4 Carbon headlessly with structured JSON schema output & automatic Neon fallback
python3 /home/xavkal/xdev/AutoevolveAI/.agents/workflows/model_tier_router.py invoke \
  --tier carbon \
  --task-label goal_convergence_audit \
  --schema-json '{"type":"object","properties":{"verdict":{"type":"string"}},"required":["verdict"]}' \
  --prompt "Audit goal evidence..."
```

All headless invocations log token usage, latency, and fallback status to `.agents/autonomy/model_tier_telemetry.jsonl`.
