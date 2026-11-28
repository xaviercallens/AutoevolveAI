---
name: goal-driven-autonomy-loop
description: Defines, tracks, executes, and audits persistent multi-horizon autonomous goal loops with verifiable exit criteria and automatic Hydrogen -> Neon -> Carbon escalation. Use when setting up goal-driven loops, checking goal convergence, unblocking stalled milestones, or pairing /goal with scheduled workflows.
---

# Goal-Driven Autonomy Loop (`goal-driven-autonomy-loop`)

Combines evidence-based completion (matching Antigravity's `/goal` discipline) with durable workspace state ([`.agents/autonomy/goals.json`](../../autonomy/goals.json)), scheduled execution ([`goal_loop_workflow.py`](../../workflows/goal_loop_workflow.py)), and tiered intelligence routing (`Flash-Lite` → `Hydrogen` → `Neon` → `Carbon`).

## 1. Core Loop Architecture (`Sense -> Evaluate -> Carbon Audit -> Execute`)

1. **Sense (`Flash-Lite`)**: Read deterministic facts only — open GitHub PRs, backlog statuses, locked vault SHAs, nightly retrain reports, and disk headroom. Never guess state.
2. **Evaluate (`Hydrogen High`)**: Sync live metrics against `goals.json`, detect progress vs stalls (`stall_count`), and choose the highest-priority active goal.
3. **Adversarial Convergence Audit (`Gemini 4 Carbon High`)**: Triggered automatically whenever:
   - A goal reaches `stall_count >= max_stall_before_carbon` (default `2`), OR
   - A goal claims all `exit_criteria` are satisfied, OR
   - Invoked manually with `Args={"force_carbon_audit": true}`.
   Carbon maps every exit criterion to concrete evidence (files, SHAs, merged PRs, passing test logs) and returns `CONTINUE`, `UNBLOCK_REQUIRED`, or `GOAL_COMPLETED`.
4. **Execute & Log (`Hydrogen High` / `Neon XHigh`)**: Applies a bounded, non-destructive delta, updates `goals.json`, and appends a JSONL receipt to `.agents/autonomy/goal_loop_runs.jsonl`.

## 2. Managing Goals via CLI Helper

Always inspect or mutate goals through [goal_manager.py](./scripts/goal_manager.py) (run `--help` first):

```bash
# View all active/completed goals and Carbon-audit triggers
python3 /home/xavkal/xdev/AutoevolveAI/.agents/skills/goal-driven-autonomy-loop/scripts/goal_manager.py status

# Pick the next highest-leverage goal and its recommended Gemini 4 model tier
python3 /home/xavkal/xdev/AutoevolveAI/.agents/skills/goal-driven-autonomy-loop/scripts/goal_manager.py next-focus

# Add a new goal with verifiable exit criteria
python3 /home/xavkal/xdev/AutoevolveAI/.agents/skills/goal-driven-autonomy-loop/scripts/goal_manager.py add \
  --id GOAL-EXAMPLE-01 \
  --title "Ship example subsystem with >=95% coverage" \
  --priority 2 \
  --default-tier neon \
  --escalation-tier carbon \
  --criterion "Unit tests pass with >=95% standalone coverage" \
  --criterion "PR merged on main via pr_gatekeeper.py --merge"

# Update status / evidence or bump stall counter
python3 /home/xavkal/xdev/AutoevolveAI/.agents/skills/goal-driven-autonomy-loop/scripts/goal_manager.py update \
  --id GOAL-REINE-CORTEX-PILOT18-GEN35 --note "PILOT18 virgin vault locked PASS"
python3 /home/xavkal/xdev/AutoevolveAI/.agents/skills/goal-driven-autonomy-loop/scripts/goal_manager.py bump-stall \
  --id GOAL-HIVEMIND-PR-VELOCITY --reason "Swarm CI runner 25m timeout"
```

## 3. Running One Goal Loop Iteration On-Demand

Invoke `run_workflow` directly:
- `ScriptPath`: `/home/xavkal/xdev/AutoevolveAI/.agents/workflows/goal_loop_workflow.py`
- `Args`: `{}` (or `{"force_carbon_audit": true}` to force an immediate Gemini 4 Carbon convergence audit)

For interactive single-objective sessions that must not stop until completely verified, recommend the user run `/goal <objective with verifiable exit criteria>`.
