---
name: autonomous-cron-orchestrator
description: Relaunches, audits, and coordinates all standing Antigravity daemon crons and host OS nightly retraining crons from durable workspace state with Gemini 4 Carbon/Neon/Hydrogen tiering. Use after a session restart or whenever asked to relaunch, inspect, or harden autonomous cron schedules.
---

# Autonomous Cron Orchestrator (`autonomous-cron-orchestrator`)

Use this skill to recover or launch the complete standing autonomous cron stack in one deterministic pass without hunting ephemeral per-conversation scratch folders.

## 1. Durable Workspace Anchors

All persistent state and scripts live inside the repository:
- **Workflows:** `/home/xavkal/xdev/AutoevolveAI/.agents/workflows/`
- **State, Backlogs, Goals & Living Plans:** `/home/xavkal/xdev/AutoevolveAI/.agents/autonomy/`
- **Large Pilot Offload (`/mnt/data`, preserves `/` headroom):** `/home/xavkal/xdev/AutoevolveAI/.agents/autonomy/pilots_offload`
- **Host OS Nightly Crontab Manager:** `/home/xavkal/xdev/AutoevolveAI/scripts/setup_nightly_cron.sh`

## 2. Standing Daemon Cron Roster (5 Antigravity `schedule` Daemons)

Always run the coordinator session on **Gemini 4 Neon (`gemini-4-neon-xhigh`)** so `model="inherit"` in workflows resolves directly to Neon XHigh while `pro`/`flash`/`flash_lite` resolve to Hydrogen XHigh/High/Flash-Lite and `model_tier_router.py` invokes **Gemini 4 Carbon (High)** for deep synthesis & audits.

| # | Cron (`IsDaemon=true`) | Job | Script / Action | Model Tiers |
| :-: | :--- | :--- | :--- | :--- |
| **1** | `*/30 * * * *` | Local PR Gatekeeper & Telemetry Sync | `pr_gatekeeper.py --merge` in `worktrees/pr-gatekeeper` + sync `.agents/autonomy/` backlogs/goals + check `AutoevolveAI` PRs + check `PILOT18+` | Hydrogen High ops / Neon adjudication |
| **2** | `10 */2 * * *` | Noel-at-Scale 2h Workflow | `run_workflow` → `.agents/workflows/noel_improvement_workflow.py` | Flash-Lite scouts → Hydrogen XHigh author (Neon on gateway/fix) → Hydrogen High publish |
| **3** | `30 2,6,10,14,18,22 * * *` | Reine-Cortex NeuroController 4h Workflow | `run_workflow` → `.agents/workflows/neuro_controller_workflow.py` (`Cwd=worktrees/neural-weight-control`) | Flash-Lite/Hydrogen scouts → **Carbon** synthesis → **Neon XHigh** author → Hydrogen XHigh/Flash-Lite verify → Hydrogen High publish |
| **4** | `45 6 * * *` | Daily Roadmap & Foundation Paper v4.5.0 | `run_workflow` → `.agents/workflows/daily_roadmap_paper_workflow.py` (`Cwd=worktrees/auto-open-weight`) | Flash-Lite/Hydrogen scouts → **Carbon**/**Neon XHigh** triage & author → Hydrogen High/Flash-Lite verify → Hydrogen High publish |
| **5** | `50 */3 * * *` | Goal-Driven Convergence & Carbon Audit Loop | `run_workflow` → `.agents/workflows/goal_loop_workflow.py` | Flash-Lite sensor → Hydrogen High evaluator → **Carbon** stall/completion auditor → Neon/Hydrogen executor |

## 3. Host OS Nightly Crontab (Verify Never Overwritten)

Verify host cron with:
```bash
bash /home/xavkal/xdev/AutoevolveAI/scripts/setup_nightly_cron.sh --status
```
Expected 3 entries: `15 */6 * * *` (`run_cron_memory_sync.sh`), `0 2 * * *` (`run_cron_dream.sh`), `0 5 * * *` (`run_cron_retrain.sh`). Reinstall with `--install` only if missing.

## 4. Mandatory Safety Invariants (Every Cron Run)

1. **Duplicate Guard:** Call `manage_task(Action="list")` before launching any `run_workflow` or `PILOT18+` script; never spawn duplicate concurrent runs.
2. **ZERO T4 SSH:** Never SSH into or touch `socreateai-agora-hermes-node1`.
3. **ZERO `hivemind/coder` Inference:** Never call `/v1/chat/completions` on `hivemind/coder`.
4. **Clean GitHub Auth:** Always prefix `gh`, `git push`, and `pr_gatekeeper.py` with `env -u GITHUB_TOKEN -u GH_TOKEN`.
5. **Zero Guardrail Bypass:** Never bypass `PRSecurityScanner` (`CB-01..04`), `OwnerOrderGuardrail`, `ZeroStubAudit`, or `>= 95.0%` coverage. Never touch dirty `sub_projects/hivemind/HiveMind/` or re-evaluate locked `.lock.json` vaults.
6. **Disk Headroom:** Keep `/` free space `>= 500 MiB` by routing large new pilot outputs to `/mnt/data/xdev-cache/autoevolve_offload/reine_cortex_pilots`.
