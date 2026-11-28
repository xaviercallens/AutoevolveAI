"""Autonomous 2-Hour HiveMind Noel-at-Scale Improvement Workflow (Tiered Gemini 4).

Model-Tier Intelligence Routing (Carbon <-> Neon <-> Hydrogen <-> Flash-Lite):
  - Phase 1 (Parallel Fast Scouts):
      * Gatekeeper merge & backlog sync -> Hydrogen High (`model="flash"`)
      * Cross-workflow file-collision guard -> Flash-Lite (`model="flash_lite"`)
  - Phase 2 (Slice Triage & Worktree Prep):
      * Queued slice selection -> Hydrogen XHigh (`model="pro"`)
      * Escalates cleanly to Neon XHigh (`model="inherit"`) when authoring gateway/security
        slices or fixing Attempt-1 verification failures.
  - Phase 3 (Small-Perimeter Implementation & 48-User Soak Tests):
      * Standard onboarding/soak slices -> Hydrogen XHigh (`model="pro"`)
      * Gateway / security-sensitive slices -> Neon XHigh (`model="inherit"`)
      * Attempt-1 failure repair -> escalated to Neon XHigh (`model="inherit"`)
  - Phase 4 (Parallel Independent Verification):
      * Pytest + >=95% standalone coverage + ruff + compliance -> Hydrogen High (`model="flash"`)
      * PRSecurityScanner + ZeroStubAudit + forbidden_scan -> Flash-Lite (`model="flash_lite"`)
  - Phase 5 (PR Publication, Backlog/Plan Sync & AGY Control Audit):
      * Hydrogen High (`model="flash"`)
"""

import json

AUTON_DIR = "/home/xavkal/xdev/AutoevolveAI/.agents/autonomy"
BACKLOG_PATH = f"{AUTON_DIR}/noel_improvement_backlog.json"
RUNS_LOG_PATH = f"{AUTON_DIR}/noel_improvement_runs.jsonl"
PLAN_ARTIFACT_PATH = f"{AUTON_DIR}/plan_adoption_noel_2026.md"
NEURO_BACKLOG_PATH = f"{AUTON_DIR}/neural_control_backlog.json"
DAILY_BACKLOG_PATH = f"{AUTON_DIR}/daily_roadmap_paper_backlog.json"
GATEKEEPER_WT = "/home/xavkal/xdev/AutoevolveAI/sub_projects/hivemind/worktrees/pr-gatekeeper"
WORK_WT = "/home/xavkal/xdev/AutoevolveAI/sub_projects/hivemind/worktrees/christmas-easy-onboard"
VENV_PY = "/home/xavkal/xdev/AutoevolveAI/sub_projects/hivemind/HiveMind/.venv/bin/python"
RUFF_BIN = "/home/xavkal/xdev/AutoevolveAI/.venv/bin/ruff"

# Native run_workflow intelligence tiers (parent session = Gemini 4 Neon XHigh)
TIER_NEON = "inherit"          # Gemini 4 Neon (XHigh)
TIER_HYDROGEN_XHIGH = "pro"    # Gemini 4 Hydrogen (XHigh)
TIER_HYDROGEN_HIGH = "flash"   # Gemini 4 Hydrogen (High)
TIER_SCOUT_LITE = "flash_lite" # Gemini 3.5 Flash Lite

SCOUT_SCHEMA = {
    "type": "object",
    "properties": {
        "scout_id": {"type": "string"},
        "merged_prs": {"type": "array", "items": {"type": "integer"}},
        "claimed_files": {"type": "array", "items": {"type": "string"}},
        "notes": {"type": "string"},
    },
    "required": ["scout_id", "merged_prs", "claimed_files", "notes"],
}

TRIAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["execute_slice", "noop_all_in_flight"]},
        "merged_prs": {"type": "array", "items": {"type": "integer"}},
        "slice_id": {"type": "string"},
        "branch": {"type": "string"},
        "title": {"type": "string"},
        "target_files": {"type": "array", "items": {"type": "string"}},
        "test_file": {"type": "string"},
        "requirements": {"type": "array", "items": {"type": "string"}},
        "touches_gateway": {"type": "boolean"},
        "base_sha": {"type": "string"},
        "notes": {"type": "string"},
    },
    "required": [
        "action",
        "merged_prs",
        "slice_id",
        "branch",
        "title",
        "target_files",
        "test_file",
        "requirements",
        "touches_gateway",
        "base_sha",
        "notes",
    ],
}

AUTHOR_SCHEMA = {
    "type": "object",
    "properties": {
        "slice_id": {"type": "string"},
        "modified_files": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
    "required": ["slice_id", "modified_files", "summary"],
}

VERIFY_TESTS_SCHEMA = {
    "type": "object",
    "properties": {
        "passed": {"type": "boolean"},
        "tests_passed": {"type": "integer"},
        "line_coverage_pct": {"type": "number"},
        "ruff_clean": {"type": "boolean"},
        "compliance_gates_clean": {"type": "boolean"},
        "issues": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "passed",
        "tests_passed",
        "line_coverage_pct",
        "ruff_clean",
        "compliance_gates_clean",
        "issues",
    ],
}

VERIFY_SEC_SCHEMA = {
    "type": "object",
    "properties": {
        "passed": {"type": "boolean"},
        "gwaya_stub_clean": {"type": "boolean"},
        "forbidden_scan_clean": {"type": "boolean"},
        "security_scanner_clean": {"type": "boolean"},
        "issues": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "passed",
        "gwaya_stub_clean",
        "forbidden_scan_clean",
        "security_scanner_clean",
        "issues",
    ],
}

PUBLISH_SCHEMA = {
    "type": "object",
    "properties": {
        "published": {"type": "boolean"},
        "slice_id": {"type": "string"},
        "branch": {"type": "string"},
        "head_sha": {"type": "string"},
        "pr_number": {"type": "integer"},
        "pr_url": {"type": "string"},
        "summary": {"type": "string"},
    },
    "required": [
        "published",
        "slice_id",
        "branch",
        "head_sha",
        "pr_number",
        "pr_url",
        "summary",
    ],
}

phase("1. Parallel Gatekeeper Sync & Cross-Workflow Conflict Scouts (Hydrogen High + Flash-Lite)")
scout_specs = [
    (
        "gatekeeper_sync",
        TIER_HYDROGEN_HIGH,
        f"""Sync `{GATEKEEPER_WT}` cleanly and run `pr_gatekeeper.py --merge` (ZERO T4 SSH, NEVER touch `HiveMind/`).
1. Run: `cd {GATEKEEPER_WT} && env -u GITHUB_TOKEN -u GH_TOKEN git fetch origin main && git reset --hard origin/main && env -u GITHUB_TOKEN -u GH_TOKEN HIVEMIND_PY={VENV_PY} PYTHONPATH=src {VENV_PY} scripts/pr_gatekeeper.py --merge`
2. Inspect `artifacts/pr_gatekeeper/latest.json` for newly merged PR numbers.
3. For any slice in `{BACKLOG_PATH}` with `"status": "in_pr"` and `"pr"`, check `env -u GITHUB_TOKEN -u GH_TOKEN gh pr view <pr> -R xaviercallens/HiveMind --json state`; if `MERGED`, update `"status"` to `"merged"` in `{BACKLOG_PATH}`.
4. Return `merged_prs`, empty `claimed_files`, and a concise 1-line note via `finish`.""",
    ),
    (
        "conflict_guard",
        TIER_SCOUT_LITE,
        f"""Read-only cross-workflow file-collision check (ZERO T4 SSH).
1. Run ONE short Python one-liner reading active/pending `target_files` in `{NEURO_BACKLOG_PATH}` and `{DAILY_BACKLOG_PATH}` (do NOT dump whole files).
2. Return those file paths in `claimed_files` so Noel-at-Scale never collides with Reine-Cortex or Daily Roadmap workflows.
3. Call `finish` immediately.""",
    ),
]
scouts = await parallel(
    scout_specs,
    lambda s: agent(prompt=s[2], schema=SCOUT_SCHEMA, role=f"Noel Scout ({s[0]})", model=s[1]),
)
merged_at_start = scouts[0]["merged_prs"]
claimed_files = scouts[1]["claimed_files"]
log(f"Scouts complete: merged={merged_at_start}, claimed_other={len(claimed_files)}")

phase("2. Select Next Conflict-Free Slice & Prep Worktree (Hydrogen XHigh)")
triage = await agent(
    prompt=f"""Select and prepare the next HiveMind Christmas onboarding / Noel-at-Scale improvement slice.

Scout Digests:
- Gatekeeper merged PRs: {json.dumps(merged_at_start)} ({scouts[0]['notes']})
- Files claimed by sibling workflows: {json.dumps(claimed_files)}

Rules (MANDATORY):
- ZERO T4 SSH; NEVER touch `/home/xavkal/xdev/AutoevolveAI/sub_projects/hivemind/HiveMind` (dirty checkout); NEVER call `hivemind/coder`.
- Prefix `gh` and `git` network commands with `env -u GITHUB_TOKEN -u GH_TOKEN`.

Steps:
1. Read `{BACKLOG_PATH}` using a short Python command to inspect only non-merged slices (`status != "merged"`).
2. Pick the first `"pending"` slice that does NOT conflict with open `"in_pr"` gateway slices or `claimed_files`.
   - If NO `"pending"` slice exists, read `/home/xavkal/.hivemind/agy_control_agent/improvement_proposals.jsonl` (last 5 lines) and `{PLAN_ARTIFACT_PATH}`, synthesize ONE small Python/Markdown `SLICE-SCALE-DYN-<N>` slice (<=2 target files, NEVER touching `.bat`/`.exe`, `.github/workflows/`, `pyproject.toml`, `ROADMAP.md`, `SECURITY.md`, `CODEOWNERS`, `LEGAL_DISCLAIMER_AND_COMPUTE_RECIPROCITY.md`, `src/hivemind/security/`, or `src/hivemind/cli/community_orchestrator.py`), append it to `{BACKLOG_PATH}`, and select it.
3. Prepare `{WORK_WT}` cleanly from `origin/main` (if `{WORK_WT}` already has uncommitted work for the exact selected `branch` and `slice_id` that passes syntax check, keep it only if based on current `origin/main`; otherwise run `cd {WORK_WT} && env -u GITHUB_TOKEN -u GH_TOKEN git fetch origin main && git checkout -B <branch> origin/main && git clean -fd`).
4. Record `git rev-parse HEAD` as `base_sha` and call `finish`.""",
    schema=TRIAGE_SCHEMA,
    role="Noel Slice Triage (Hydrogen XHigh)",
    model=TIER_HYDROGEN_XHIGH,
)
log(f"Triage selected {triage['slice_id']} ({triage['title']}) | gateway={triage['touches_gateway']}")

if triage["action"] == "noop_all_in_flight":
    log(json.dumps({"status": "noop", "triage": triage}))
else:
    author_tier = TIER_NEON if triage["touches_gateway"] else TIER_HYDROGEN_XHIGH
    author_tier_label = "Neon XHigh" if author_tier == TIER_NEON else "Hydrogen XHigh"
    phase(f"3. Implement {triage['slice_id']} & Tests ({author_tier_label})")
    author_instructions = f"""You are the HiveMind Onboarding Improvement Author working ONLY inside `{WORK_WT}` on branch `{triage['branch']}`.
Strict repository & compliance invariants:
1. Every `.py` file under `src/hivemind/` MUST include `# Copyright (c) 2024-2026 Xavier Callens / Project HiveMind. Licensed under the AGPL-3.0.` within the first 300 chars.
2. HTML pages under `src/hivemind/router/` MUST use per-request CSP nonces, `textContent` ONLY (NEVER `innerHTML`), and zero static telemetry regex matches (`\\d[\\d.,]*\\s?(?:ms\\b|tok/s|HTTP Reqs|Completions|\\bs/round)`).
3. Scripts MUST only reference allowlisted hosts (`*.run.app`, `*.googleapis.com`, `datasets-server.huggingface.co`, or loopback — `tests/test_no_lateral_movement.py`).
4. NEVER introduce `curl...|sh`, `--no-verify`, `git push -f`, `rm -rf /`, JSON `"score": <digit>`, or `OwnerOrderGuardrail` directive phrases.
5. Enforce Amadeus / Personal-PC Compliance Rule: 100% personal home PCs & hobby/open-source projects only, `0.00 EUR / 0.00 USD`.
6. Achieve >= 95.0% standalone line coverage on every new/modified Python file (NEVER set `COVERAGE_CORE=ctrace`).
7. Always guard optional `gwaya` imports in tests (`try: from gwaya.ast_audit import ZeroStubAudit except ImportError: ...` implementing both `check_file` and `audit_python_code`), and preserve exact 5-key dict equality on `/v1/hivemind/onboarding/feedback/summary`.
8. Do NOT `git commit` or `git push` (Phase 5 handles publication)."""

    author = agent(author_instructions, role=f"Noel Author {triage['slice_id']} ({author_tier_label})", model=author_tier)
    authored = await author(
        f"""Implement slice `{triage['slice_id']}`: {triage['title']}
Target files: {json.dumps(triage['target_files'])}
Test file: `{triage['test_file']}`
Requirements:
{chr(10).join('- ' + r for r in triage['requirements'])}

Validate with ONE command: `cd {WORK_WT} && PYTHONPATH=src {VENV_PY} -m pytest {triage['test_file']} -o addopts="" -q && {RUFF_BIN} check --select E4,E7,E9,F,W,UP,B,I --fix {' '.join(triage['target_files'])} {triage['test_file']}`, then IMMEDIATELY call `finish`.""",
        AUTHOR_SCHEMA,
    )
    log(f"Author ({author_tier_label}) completed {authored['slice_id']}: {authored['summary'][:180]}")

    phase(f"4. Parallel Independent Verification for {triage['slice_id']} (Hydrogen High + Flash-Lite)")
    v_tests = None
    v_sec = None
    for attempt in (1, 2):
        verifiers = await parallel(
            ["tests_cov", "security_scan"],
            lambda kind: agent(
                prompt=(
                    f"""Independently verify tests, >=95.0% standalone coverage, ruff, and repo compliance for `{triage['slice_id']}` in `{WORK_WT}` (attempt {attempt}). Do NOT edit files; NEVER set `COVERAGE_CORE=ctrace`.
Run ONE chained synchronous command:
`cd {WORK_WT} && git status --short && rm -f .coverage && PYTHONPATH=src {VENV_PY} -m coverage run --rcfile=/dev/null --include="*/{triage['target_files'][0]}" -m pytest {triage['test_file']} -o addopts="" -q && {VENV_PY} -m coverage report --rcfile=/dev/null --fail-under=95.0 -m && rm -f .coverage && PYTHONPATH=src {VENV_PY} -m pytest tests/test_christmas_easy_onboard.py tests/test_router_connect.py tests/test_no_lateral_movement.py -o addopts="" -q && {RUFF_BIN} check {' '.join(triage['target_files'])} {triage['test_file']}`
Set `passed: true` ONLY if all tests pass, standalone line coverage >= 95.0%, ruff is clean, and compliance passes. Call `finish` immediately."""
                    if kind == "tests_cov"
                    else f"""Independently run `pr_gatekeeper.py` static security gates for `{triage['slice_id']}` in `{WORK_WT}` (attempt {attempt}). Do NOT edit files.
Run ONE short Python check via `{VENV_PY} -c` in `{WORK_WT}` verifying `gk.gwaya_audit`, `gk.forbidden_scan`, and `PRSecurityScanner().audit_pull_request(..., author_login='xaviercallens', author_email=None)` return 0 critical/high/medium findings and clean `git status --short`. Call `finish` immediately."""
                ),
                schema=VERIFY_TESTS_SCHEMA if kind == "tests_cov" else VERIFY_SEC_SCHEMA,
                role=f"Noel Verifier {kind} #{attempt}",
                model=TIER_HYDROGEN_HIGH if kind == "tests_cov" else TIER_SCOUT_LITE,
            ),
        )
        v_tests, v_sec = verifiers[0], verifiers[1]
        log(
            f"Verification #{attempt}: tests_ok={v_tests['passed']} "
            f"({v_tests['tests_passed']} passed, cov={v_tests['line_coverage_pct']}%), sec_ok={v_sec['passed']}"
        )
        if v_tests["passed"] and v_sec["passed"]:
            break
        if attempt == 1:
            combined_issues = list(v_tests["issues"]) + list(v_sec["issues"])
            # Escalate repair to Gemini 4 Neon (XHigh) if initial author was Hydrogen
            if author_tier != TIER_NEON:
                log("Escalating verification repair to Gemini 4 Neon (XHigh)...")
                fixer = agent(
                    author_instructions,
                    role=f"Noel Escalated Fixer {triage['slice_id']} (Neon XHigh)",
                    model=TIER_NEON,
                )
                fix_res = await fixer(
                    f"""Independent verification found issues in `{WORK_WT}` that MUST be fixed without weakening any test or guardrail:
{json.dumps(combined_issues, indent=2)}
Fix every issue cleanly, re-run pytest & ruff, and call `finish`.""",
                    AUTHOR_SCHEMA,
                )
                del fixer
            else:
                fix_res = await author(
                    f"""Independent verification found issues in `{WORK_WT}` that MUST be fixed without weakening any test or guardrail:
{json.dumps(combined_issues, indent=2)}
Fix every issue cleanly, re-run pytest & ruff, and call `finish`.""",
                    AUTHOR_SCHEMA,
                )
            log(f"Repair applied: {fix_res['summary'][:180]}")

    del author

    if not (v_tests and v_sec and v_tests["passed"] and v_sec["passed"]):
        raise RuntimeError(
            f"Slice {triage['slice_id']} failed verification gate: tests={v_tests['issues'] if v_tests else None}, sec={v_sec['issues'] if v_sec else None}"
        )

    phase(f"5. Publish PR, Sync Plan & AGY Control Audit (Hydrogen High)")
    published = await agent(
        prompt=f"""Publish verified slice `{triage['slice_id']}` from `{WORK_WT}` and update durable tracking files in `{AUTON_DIR}`.

Rules:
- Prefix `git push` and `gh` with `env -u GITHUB_TOKEN -u GH_TOKEN`.
- PR title and body MUST NOT contain `HM-S...`, `HM-M...`, `fixes #N`, or `OwnerOrderGuardrail` directive phrases.
- Do NOT force-push `main` or merge without CI.

Steps:
1. In `{WORK_WT}` on branch `{triage['branch']}`:
   - Stage only `{' '.join(triage['target_files'])} {triage['test_file']}`, commit with `{triage['title']}`, record `head_sha = git rev-parse HEAD`.
   - Push: `env -u GITHUB_TOKEN -u GH_TOKEN git push -u origin {triage['branch']} --force-with-lease`.
   - Open PR via `env -u GITHUB_TOKEN -u GH_TOKEN gh pr create -R xaviercallens/HiveMind --base main --head {triage['branch']} --title {json.dumps(triage['title'])} --body "..."` summarizing the user-facing simplicity/scale improvement, personal-PC compliance (`0.00 EUR / 0.00 USD`), and measured results (`{v_tests['tests_passed']}` tests passed, `{v_tests['line_coverage_pct']}%` standalone coverage).
2. Update `{BACKLOG_PATH}`: set `{triage['slice_id']}` `"status": "in_pr"`, `"pr": <pr_number>`, `"head_sha": "<head_sha>"`.
3. Append one JSONL line to `{RUNS_LOG_PATH}` with `run_utc`, `slice_id`, `title`, `branch`, `head_sha`, `pr_number`, `pr_url`, `tests_passed` ({v_tests['tests_passed']}), `line_coverage_pct` ({v_tests['line_coverage_pct']}), `author_tier` ({json.dumps(author_tier_label)}), and `merged_prs_at_start` ({json.dumps(merged_at_start)}).
4. Update `{PLAN_ARTIFACT_PATH}` with the newly opened PR line.
5. Call `finish` matching the schema.""",
        schema=PUBLISH_SCHEMA,
        role=f"Noel Publisher {triage['slice_id']} (Hydrogen High)",
        model=TIER_HYDROGEN_HIGH,
    )
    log(f"Published PR #{published['pr_number']}: {published['pr_url']} ({published['head_sha'][:10]})")

    agy_audit = await agent(
        prompt=f"""Run the HiveMind AGY Control Agent audit against `{BACKLOG_PATH}`:
`{VENV_PY} /home/xavkal/xdev/AutoevolveAI/sub_projects/hivemind/worktrees/agy-control-agent/scripts/hivemind_agy_control_agent.py --mode audit --backlog {BACKLOG_PATH}`
Call `finish` with a concise 2-sentence verdict.""",
        schema={"type": "string"},
        role="AGY Control Audit (Hydrogen High)",
        model=TIER_HYDROGEN_HIGH,
    )
    log(f"AGY Control Audit: {agy_audit}")
    print(
        json.dumps(
            {
                "triage": triage,
                "tests_verification": v_tests,
                "security_verification": v_sec,
                "published": published,
                "agy_control_audit": agy_audit,
            },
            indent=2,
        )
    )
