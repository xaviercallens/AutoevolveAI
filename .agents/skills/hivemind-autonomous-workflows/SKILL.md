---
name: hivemind-autonomous-workflows
description: Operates the three tiered HiveMind run_workflow pipelines (Noel-at-Scale 2h, Reine-Cortex NeuroController 4h + PILOT18+ WSP, and Daily Roadmap & Foundation Paper v4.5.0) plus the 30-minute local PR gatekeeper. Use when executing, debugging, or updating HiveMind autonomous engineering workflows.
---

# HiveMind Autonomous Workflows (`hivemind-autonomous-workflows`)

Operational runbook for Project HiveMind's four isolated-worktree autonomous pipelines, anchored permanently under `.agents/workflows/` and `.agents/autonomy/`.

## 1. Worktree Isolation Map (Zero Cross-Workflow Collisions)

| Pipeline | Worktree (`sub_projects/hivemind/worktrees/...`) | Durable Workflow Script | Durable Backlog |
| :--- | :--- | :--- | :--- |
| **PR Gatekeeper (30m)** | `pr-gatekeeper` | `scripts/pr_gatekeeper.py --merge` | Syncs all 3 backlogs + `goals.json` |
| **Noel-at-Scale (2h)** | `christmas-easy-onboard` | [`.agents/workflows/noel_improvement_workflow.py`](../../workflows/noel_improvement_workflow.py) | `.agents/autonomy/noel_improvement_backlog.json` |
| **Reine-Cortex NeuroController (4h)** | `neural-weight-control` | [`.agents/workflows/neuro_controller_workflow.py`](../../workflows/neuro_controller_workflow.py) | `.agents/autonomy/neural_control_backlog.json` |
| **Daily Roadmap & Paper v4.5.0 (06:45)** | `auto-open-weight` | [`.agents/workflows/daily_roadmap_paper_workflow.py`](../../workflows/daily_roadmap_paper_workflow.py) | `.agents/autonomy/daily_roadmap_paper_backlog.json` |

**NEVER touch** `/home/xavkal/xdev/AutoevolveAI/sub_projects/hivemind/HiveMind` (dirty user checkout; use only its `.venv/bin/python` interpreter read-only).

## 2. Model-Tier Assignments per Pipeline

- **Noel-at-Scale:** `Flash-Lite` conflict scout + `Hydrogen High` gatekeeper sync → `Hydrogen XHigh` authoring (auto-escalates to `Neon XHigh` for gateway slices or Attempt-1 repair) → parallel `Hydrogen High` / `Flash-Lite` verify → `Hydrogen High` publish & AGY audit.
- **Reine-Cortex NeuroController:** `Flash-Lite` / `Hydrogen High` scouts → **`Carbon High`** mathematical slice synthesis (when backlog needs a new `NEURAL-CTRL-DYN-*` operator) & double-failure root-cause audit → **`Neon XHigh`** triage & cleanroom authoring → parallel `Hydrogen XHigh` / `Flash-Lite` verify → `Hydrogen High` publish.
- **Daily Roadmap & Paper:** 3 parallel `Flash-Lite`/`Hydrogen High` scouts → **`Carbon High`** v4.5.0 synthesis (when backlog empty) & **`Neon XHigh`** triage/authoring → parallel `Hydrogen High` / `Flash-Lite` verify → `Hydrogen High` publish.

## 3. Hard Repository & Scientific Guardrails

1. **AGPL-3.0 Header:** `# Copyright (c) 2024-2026 Xavier Callens / Project HiveMind. Licensed under the AGPL-3.0.` within first 300 chars of every `.py` file under `src/hivemind/`.
2. **Non-Monetary & Amadeus Compliance:** `0.00 EUR / 0.00 USD`, personal home PCs & open-source/hobby projects only, zero payment links/wallets/secrets.
3. **Standalone Coverage (`>= 95.0%`):** Always run `coverage run --rcfile=/dev/null` **without** `COVERAGE_CORE=ctrace` (segfaults with PyTorch on Python 3.12). Guard optional `gwaya` imports in tests (`try: from gwaya.ast_audit import ZeroStubAudit except ImportError: ...`).
4. **No Root `ROADMAP.md` Edits & No Directive Triggers:** Track progress in `docs/NEURO_CONTROLLER_ROADMAP.md`, `docs/NEURO_CONTROLLER_IMPLEMENTATION_PLAN.md`, and `docs/DAILY_ROADMAP_PAPER_LEDGER.md`. Never emit `OwnerOrderGuardrail` directive phrases, `HM-S...`, `fixes #N`, or static `<digit> ms` metrics in docs/UI.
5. **Single-Shot Virgin Holdout Vaults:** Never re-evaluate any existing `.lock.json` holdout vault under `.agents/autonomy/pilots_vault_archive/` or `.agents/autonomy/pilots_offload/`. Always run local CPU `PILOT18+` scripts with `nice -n 5` and `--out-dir /mnt/data/xdev-cache/autoevolve_offload/reine_cortex_pilots/<pilot_dir>` (`ZERO T4 SSH`).
