"""Project HiveMind — Daily Autonomous Roadmap & Foundation Paper Workflow (Carbon + Neon + Hydrogen).

Model-Tier Intelligence Routing (Carbon <-> Neon <-> Hydrogen <-> Flash-Lite):
  - Phase 1 (Parallel Read-Only Scouts, Flash-Lite ×2 + Hydrogen High ×1):
      3 lightweight scouts inspect backlog/git/MVP_SCORECARD, Foundation Paper v4.4.0 §15.4/§16,
      and sibling workflow backlogs (`noel`, `neural`), returning <1.2 KB digests (>85% token savings).
  - Phase 2 (Milestone Triage & Carbon Synthesis when Backlog Exhausted):
      * Optional **Gemini 4 Carbon (High)** via `model_tier_router.py` when synthesizing a new
        Foundation Paper v4.5.0 chantier step from the 3 digests.
      * **Gemini 4 Neon (XHigh)** (`model="inherit"`) selects the next achievable 1-day step and
        prepares `worktrees/auto-open-weight` cleanly on `origin/main`.
  - Phase 3 (Cleanroom Implementation & Deterministic CPU Tests):
      * **Gemini 4 Neon (XHigh)** (`model="inherit"`): implements 1 cleanroom module + `<10s` CPU
        tests (`>=95.0%` coverage) + updates `docs/DAILY_ROADMAP_PAPER_LEDGER.md`.
  - Phase 4 (Parallel Independent Verification):
      * Verifier A (**Hydrogen High**, `model="flash"`): pytest + >=95% cov + ruff + compliance.
      * Verifier B (**Flash-Lite**, `model="flash_lite"`): `PRSecurityScanner` + `ZeroStubAudit` + `forbidden_scan`.
      * Attempt-1 failure wakes Neon author; persistent failure invokes Carbon root-cause audit.
  - Phase 5 (PR Publication & Living Artifact Sync):
      * **Hydrogen High** (`model="flash"`).
"""

import asyncio
import json
import subprocess

AUTON_DIR = "/home/xavkal/xdev/AutoevolveAI/.agents/autonomy"
ROUTER_PY = "/home/xavkal/xdev/AutoevolveAI/.agents/workflows/model_tier_router.py"
BACKLOG_PATH = f"{AUTON_DIR}/daily_roadmap_paper_backlog.json"
RUNS_LOG_PATH = f"{AUTON_DIR}/daily_roadmap_paper_runs.jsonl"
PLAN_ARTIFACT_PATH = f"{AUTON_DIR}/plan_daily_roadmap_paper_chantiers.md"
NOEL_BACKLOG_PATH = f"{AUTON_DIR}/noel_improvement_backlog.json"
NEURO_BACKLOG_PATH = f"{AUTON_DIR}/neural_control_backlog.json"
WORKTREE = "/home/xavkal/xdev/AutoevolveAI/sub_projects/hivemind/worktrees/auto-open-weight"
READONLY_REF = "/home/xavkal/xdev/AutoevolveAI/sub_projects/hivemind/worktrees/pr-gatekeeper"
VENV_PY = "/home/xavkal/xdev/AutoevolveAI/sub_projects/hivemind/HiveMind/.venv/bin/python"
RUFF_BIN = "/home/xavkal/xdev/AutoevolveAI/.venv/bin/ruff"
REPO_LEDGER_DOC = "docs/DAILY_ROADMAP_PAPER_LEDGER.md"

# Native run_workflow intelligence tiers (parent session = Gemini 4 Neon XHigh)
TIER_NEON = "inherit"          # Gemini 4 Neon (XHigh)
TIER_HYDROGEN_HIGH = "flash"   # Gemini 4 Hydrogen (High)
TIER_SCOUT_LITE = "flash_lite" # Gemini 3.5 Flash Lite

SCOUT_SCHEMA = {
    "type": "object",
    "properties": {
        "scout_id": {"type": "string"},
        "highlights": {"type": "array", "items": {"type": "string"}},
        "merged_prs_detected": {"type": "array", "items": {"type": "integer"}},
        "blocked_or_claimed_files": {"type": "array", "items": {"type": "string"}},
        "pending_steps_remaining": {"type": "integer"},
        "recommended_focus": {"type": "string"},
    },
    "required": [
        "scout_id",
        "highlights",
        "merged_prs_detected",
        "blocked_or_claimed_files",
        "pending_steps_remaining",
        "recommended_focus",
    ],
}

TRIAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["execute_step", "noop_all_in_flight"]},
        "chantier_id": {"type": "string"},
        "step_id": {"type": "string"},
        "paper_ref": {"type": "string"},
        "title": {"type": "string"},
        "branch": {"type": "string"},
        "base_sha": {"type": "string"},
        "target_files": {"type": "array", "items": {"type": "string"}},
        "test_file": {"type": "string"},
        "acceptance_criteria": {"type": "array", "items": {"type": "string"}},
        "merged_steps_count": {"type": "integer"},
        "rationale": {"type": "string"},
    },
    "required": [
        "action",
        "chantier_id",
        "step_id",
        "paper_ref",
        "title",
        "branch",
        "base_sha",
        "target_files",
        "test_file",
        "acceptance_criteria",
        "merged_steps_count",
        "rationale",
    ],
}

AUTHOR_SCHEMA = {
    "type": "object",
    "properties": {
        "step_id": {"type": "string"},
        "modified_files": {"type": "array", "items": {"type": "string"}},
        "scenarios_tested": {"type": "integer"},
        "summary": {"type": "string"},
    },
    "required": ["step_id", "modified_files", "scenarios_tested", "summary"],
}

VERIFY_TESTS_SCHEMA = {
    "type": "object",
    "properties": {
        "passed": {"type": "boolean"},
        "tests_passed": {"type": "integer"},
        "line_coverage_pct": {"type": "number"},
        "ruff_clean": {"type": "boolean"},
        "compliance_clean": {"type": "boolean"},
        "issues": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["passed", "tests_passed", "line_coverage_pct", "ruff_clean", "compliance_clean", "issues"],
}

VERIFY_SEC_SCHEMA = {
    "type": "object",
    "properties": {
        "passed": {"type": "boolean"},
        "gwaya_stub_clean": {"type": "boolean"},
        "forbidden_scan_clean": {"type": "boolean"},
        "security_scanner_clean": {"type": "boolean"},
        "ledger_ok": {"type": "boolean"},
        "pr_body_preview": {"type": "string"},
        "issues": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "passed",
        "gwaya_stub_clean",
        "forbidden_scan_clean",
        "security_scanner_clean",
        "ledger_ok",
        "pr_body_preview",
        "issues",
    ],
}

PUBLISH_SCHEMA = {
    "type": "object",
    "properties": {
        "published": {"type": "boolean"},
        "step_id": {"type": "string"},
        "branch": {"type": "string"},
        "head_sha": {"type": "string"},
        "pr_number": {"type": "integer"},
        "pr_url": {"type": "string"},
        "artifact_updated": {"type": "boolean"},
        "summary": {"type": "string"},
    },
    "required": ["published", "step_id", "branch", "head_sha", "pr_number", "pr_url", "artifact_updated", "summary"],
}


async def call_carbon(prompt: str, schema: dict, task_label: str, timeout: int = 110) -> dict | None:
    cmd = [
        "python3",
        ROUTER_PY,
        "invoke",
        "--tier",
        "carbon",
        "--task-label",
        task_label,
        "--timeout",
        str(timeout),
        "--no-fallback",
        "--schema-json",
        json.dumps(schema),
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
        log(f"Carbon call fallback for {task_label}: {exc}")
        return None
    if proc.returncode == 0 and proc.stdout.strip():
        try:
            payload = json.loads(proc.stdout.strip())
            if payload.get("ok") and payload.get("structured_output"):
                log(f"Carbon ({payload.get('model_slug')}) succeeded for {task_label}")
                return payload["structured_output"]
        except json.JSONDecodeError:
            pass
    return None


phase("1. Parallel Roadmap & Foundation Paper Scouts (Flash-Lite ×2 + Hydrogen High)")
scout_specs = [
    (
        "scout_backlog_git",
        TIER_SCOUT_LITE,
        f"""Fast backlog & git scout (`ZERO T4 SSH`).
1. Read `{BACKLOG_PATH}`. For every `"in_pr"` step with `"pr"`, check `env -u GITHUB_TOKEN -u GH_TOKEN gh pr view <pr> -R xaviercallens/HiveMind --json state`; flip `"status"` to `"merged"` if `MERGED`. Record count of `"pending"` steps in `pending_steps_remaining`.
2. Run `git -C {READONLY_REF} log -n 8 --oneline origin/main` and inspect top 40 lines of `{READONLY_REF}/docs/MVP_SCORECARD.md` if present.
3. Keep `highlights` <=5 compact bullets and call `finish`.""",
    ),
    (
        "scout_foundation_paper",
        TIER_HYDROGEN_HIGH,
        f"""Fast Foundation Paper v4.4.0 scout (read-only, `ZERO T4 SSH`).
1. Read targeted lines 2312-2418 of `{READONLY_REF}/paper/hivemind_foundation_article.tex` (§15.4 J1-J4, §16 Limitations).
2. Read top 40 lines of `{READONLY_REF}/paper/PEER_REVIEW_REPORT.json` and list `{READONLY_REF}/src/hivemind/jepa/`.
3. Return <=5 compact bullets on open v4.5.0 chantiers/vault drift, `pending_steps_remaining: 0`, and call `finish`.""",
    ),
    (
        "scout_cross_workflow",
        TIER_SCOUT_LITE,
        f"""Fast cross-workflow conflict guard (read-only, `ZERO T4 SSH`).
1. Run ONE short Python one-liner reading active/pending `target_files` in `{NOEL_BACKLOG_PATH}` and `{NEURO_BACKLOG_PATH}`.
2. Return those paths in `blocked_or_claimed_files`, `pending_steps_remaining: 0`, and call `finish`.""",
    ),
]
scouts = await parallel(
    scout_specs,
    lambda s: agent(prompt=s[2], schema=SCOUT_SCHEMA, role=f"Daily Scout ({s[0]})", model=s[1]),
)
for sc in scouts:
    log(f"Scout {sc['scout_id']}: focus={sc['recommended_focus'][:120]} | merged={sc['merged_prs_detected']}")

carbon_step = None
if scouts[0]["pending_steps_remaining"] == 0:
    phase("2A. Carbon v4.5.0 Chantier Synthesis (Gemini 4 Carbon High)")
    carbon_step_schema = {
        "type": "object",
        "properties": {
            "chantier_id": {"type": "string"},
            "step_id": {"type": "string"},
            "paper_ref": {"type": "string"},
            "title": {"type": "string"},
            "branch": {"type": "string"},
            "target_files": {"type": "array", "items": {"type": "string"}},
            "test_file": {"type": "string"},
            "acceptance_criteria": {"type": "array", "items": {"type": "string"}},
            "rationale": {"type": "string"},
        },
        "required": [
            "chantier_id",
            "step_id",
            "paper_ref",
            "title",
            "branch",
            "target_files",
            "test_file",
            "acceptance_criteria",
            "rationale",
        ],
    }
    carbon_step = await call_carbon(
        prompt=f"Synthesize ONE achievable 1-day Foundation Paper v4.5.0 chantier step from these scout digests:\n{json.dumps(scouts, indent=2)}\nAvoid blocked files and forbidden paths.",
        schema=carbon_step_schema,
        task_label="daily_carbon_paper_step_synthesis",
    )

phase("2B. Milestone Selection & Worktree Prep (Gemini 4 Neon XHigh)")
triage = await agent(
    prompt=f"""Select today's achievable 1-day roadmap/paper step and prepare `{WORKTREE}` cleanly on `origin/main`.

Compact Scout Digests:
{json.dumps(scouts, indent=2)}
Optional Carbon Synthesis:
{json.dumps(carbon_step)}

Rules:
- ZERO T4 SSH; NEVER call `hivemind/coder`; NEVER touch `pr-gatekeeper`, `christmas-easy-onboard`, `neural-weight-control`, or `HiveMind/`.
- NEVER touch root `ROADMAP.md`, `.github/workflows/`, `pyproject.toml`, `SECURITY.md`, `CODEOWNERS`, `src/hivemind/security/`, or `src/hivemind/cli/community_orchestrator.py`.

Steps:
1. Read `{BACKLOG_PATH}` and count `"status": "merged"` as `merged_steps_count`.
2. If an `"in_pr"` step from `{BACKLOG_PATH}` is still OPEN on GitHub and touches `{REPO_LEDGER_DOC}`, return `action: "noop_all_in_flight"` to avoid stacking conflicting ledger PRs; otherwise pick the first non-colliding `"pending"` step (or append Carbon synthesis / new step if none pending).
3. If executing, reset `{WORKTREE}` cleanly onto `origin/main`:
   `cd {WORKTREE} && env -u GITHUB_TOKEN -u GH_TOKEN git fetch origin main && git checkout -B <branch> origin/main && git clean -fd`
   Record `git rev-parse HEAD` as `base_sha`.
4. Call `finish` matching the schema.""",
    schema=TRIAGE_SCHEMA,
    role="Daily Roadmap & Paper Triage (Neon XHigh)",
    model=TIER_NEON,
)
log(f"Selected {triage['step_id']} [{triage['chantier_id']}]: {triage['title']} (action={triage['action']})")

if triage["action"] == "noop_all_in_flight":
    log(json.dumps({"status": "noop", "triage": triage}))
else:
    phase(f"3. Implement {triage['step_id']} & Deterministic CPU Tests (Gemini 4 Neon XHigh)")
    py_targets = [f for f in triage["target_files"] if f.endswith(".py")]
    author = agent(
        f"""You are the HiveMind Daily Roadmap & Paper Author working ONLY inside `{WORKTREE}` on branch `{triage['branch']}`.
Strict Invariants:
1. Every new/modified `.py` file MUST begin with `# Copyright (c) 2024-2026 Xavier Callens / Project HiveMind. Licensed under the AGPL-3.0.` within the first 300 chars.
2. Zero external network calls, zero `shell=True`/`os.system`/`eval`/`exec`/`pickle`, zero stubs (`ZeroStubAudit`), zero secrets/payment links/wallets (`0.00 EUR / 0.00 USD`).
3. NEVER touch root `ROADMAP.md`! Track daily progress ONLY in `{REPO_LEDGER_DOC}`. Zero `OwnerOrderGuardrail` directive phrases or `FORBIDDEN_ADDED` patterns.
4. Tests MUST be 100% deterministic on CPU (`<10s`, 0 GPU), achieve >=95.0% standalone coverage WITHOUT internal `coverage.Coverage()`, NEVER set `COVERAGE_CORE=ctrace`, and guard optional `gwaya` imports.
5. Do NOT `git commit` or `git push` (Phase 5 handles publication).""",
        role=f"Daily Author {triage['step_id']} (Neon XHigh)",
        model=TIER_NEON,
    )

    authored = await author(
        f"""Implement step `{triage['step_id']}` ({triage['paper_ref']}): {triage['title']}
Target files: {json.dumps(triage['target_files'])}
Test file: `{triage['test_file']}`
Acceptance criteria:
{chr(10).join('- ' + c for c in triage['acceptance_criteria'])}

Update `{REPO_LEDGER_DOC}` with v4.4.0 anchor (`10.5281/zenodo.24553269`), Non-Monetary AGPL-3.0 Charter (`0.00 EUR / 0.00 USD`), and active step `{triage['step_id']}` (zero directive phrases, zero static `ms` telemetry).
Run ONE validation command:
`cd {WORKTREE} && PYTHONPATH=src {VENV_PY} -m pytest {triage['test_file']} -o addopts="" -q && {RUFF_BIN} check --select E4,E7,E9,F,W,UP,B,I --fix {' '.join(py_targets)} {triage['test_file']}`
Then IMMEDIATELY call `finish`.""",
        AUTHOR_SCHEMA,
    )
    log(f"Author (Neon XHigh) built {authored['step_id']}: {authored['summary'][:180]}")

    phase(f"4. Parallel Independent Verification for {triage['step_id']} (Hydrogen High + Flash-Lite)")
    all_changed = list(triage["target_files"]) + [triage["test_file"], REPO_LEDGER_DOC]
    v_tests = None
    v_sec = None
    for attempt in (1, 2):
        verifiers = await parallel(
            ["tests_cov", "security_pr"],
            lambda kind: agent(
                prompt=(
                    f"""Independently verify tests, >=95.0% standalone coverage, ruff, and repo compliance for `{triage['step_id']}` in `{WORKTREE}` (attempt {attempt}). Do NOT edit files; NEVER set `COVERAGE_CORE=ctrace`.
Run ONE chained command:
`cd {WORKTREE} && PYTHONPATH=src {VENV_PY} -m pytest {triage['test_file']} tests/test_agpl3_ip_protection.py tests/test_static_numbers_have_artifacts.py tests/test_no_lateral_movement.py -o addopts="" -q && rm -f .coverage && PYTHONPATH=src {VENV_PY} -m coverage run --rcfile=/dev/null --include="*/{triage['target_files'][0]}" -m pytest {triage['test_file']} -o addopts="" -q && {VENV_PY} -m coverage report --rcfile=/dev/null -m && rm -f .coverage && {RUFF_BIN} check {' '.join(py_targets)} {triage['test_file']}`
Set `passed: true` ONLY if all tests pass, ruff passes, and coverage >= 95.0%. Call `finish` immediately."""
                    if kind == "tests_cov"
                    else f"""Independently run security, anti-stub, forbidden-pattern, ledger, and git-status verification for `{triage['step_id']}` in `{WORKTREE}` (attempt {attempt}). Do NOT edit files.
Verify via `{VENV_PY} -c` in `{WORKTREE}`: clean `git status --short` ({json.dumps(all_changed)}), `{REPO_LEDGER_DOC}` mentions `{triage['step_id']}`, `gk.gwaya_audit`, `gk.forbidden_scan`, and clean `PRSecurityScanner().audit_pull_request(..., author_login='xaviercallens', author_email=None)` with drafted `pr_body_preview`. Call `finish` immediately."""
                ),
                schema=VERIFY_TESTS_SCHEMA if kind == "tests_cov" else VERIFY_SEC_SCHEMA,
                role=f"Daily Verifier {kind} #{attempt}",
                model=TIER_HYDROGEN_HIGH if kind == "tests_cov" else TIER_SCOUT_LITE,
            ),
        )
        v_tests, v_sec = verifiers[0], verifiers[1]
        log(f"Verification #{attempt}: tests_ok={v_tests['passed']} ({v_tests['line_coverage_pct']}%), sec_ok={v_sec['passed']}")
        if v_tests["passed"] and v_sec["passed"]:
            break
        if attempt == 1:
            combined_issues = list(v_tests["issues"]) + list(v_sec["issues"])
            fix_res = await author(
                f"Fix ALL verification issues in `{WORKTREE}`:\n{json.dumps(combined_issues, indent=2)}\nRe-run pytest & ruff, then call `finish`.",
                AUTHOR_SCHEMA,
            )
            log(f"Neon author applied fixes: {fix_res['summary'][:180]}")

    del author

    if not (v_tests and v_sec and v_tests["passed"] and v_sec["passed"]):
        raise RuntimeError(f"Daily step {triage['step_id']} failed verification")

    phase(f"5. Publish PR & Sync Durable Plan for {triage['step_id']} (Hydrogen High)")
    published = await agent(
        prompt=f"""Publish verified daily step `{triage['step_id']}` from `{WORKTREE}` and sync `{AUTON_DIR}`.
Prefix `git push` and `gh` with `env -u GITHUB_TOKEN -u GH_TOKEN`.
Use verified `pr_body_preview`:
```markdown
{v_sec['pr_body_preview']}
```
1. Stage `{' '.join(all_changed)}`, commit `{triage['title']}`, push `--force-with-lease`, open PR on `xaviercallens/HiveMind`.
2. Update `{BACKLOG_PATH}` (`status: "in_pr"`, `pr`, `head_sha`), append to `{RUNS_LOG_PATH}`, and update `{PLAN_ARTIFACT_PATH}`.
3. Call `finish` matching the schema.""",
        schema=PUBLISH_SCHEMA,
        role=f"Daily Publisher {triage['step_id']} (Hydrogen High)",
        model=TIER_HYDROGEN_HIGH,
    )
    log(f"Published PR #{published['pr_number']}: {published['pr_url']} ({published['head_sha'][:10]})")
    print(json.dumps({"triage": triage, "tests_verification": v_tests, "published": published}, indent=2))
