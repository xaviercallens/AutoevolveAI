"""HiveMind Reine-Cortex NeuroController — Autonomous 4-Hour Workflow (Carbon + Neon + Hydrogen).

Model-Tier Intelligence Routing (Carbon <-> Neon <-> Hydrogen <-> Flash-Lite):
  - Phase 1 (Parallel Fast Scouts, Flash-Lite + Hydrogen High):
      * Scout A (Flash-Lite): Check merged PRs in `neural_control_backlog.json` & cross-workflow
        claimed files (`noel_improvement_backlog.json`, `daily_roadmap_paper_backlog.json`).
      * Scout B (Hydrogen High): Inspect local CPU empirical receipts (`PILOT1..17` locked vaults +
        `PILOT18+` offloaded outputs in `/mnt/data/xdev-cache/autoevolve_offload/reine_cortex_pilots`)
        without ever re-evaluating any `.lock.json` vault or touching T4.
  - Phase 2 (Slice Triage & Carbon Math Synthesis):
      * If backlog has a queued `pending` slice -> Gemini 4 Neon (XHigh) (`model="inherit"`).
      * If backlog needs a net-new `NEURAL-CTRL-DYN-<N>` mathematical WSP operator -> invokes
        **Gemini 4 Carbon (High)** via `model_tier_router.py invoke --tier carbon` (automatic Neon
        fallback) to design the falsifiable mathematical operator spec & invariants!
  - Phase 3 (Cleanroom Module, 5-Scenario CPU Tests & Repo Roadmap/Plan Docs):
      * **Gemini 4 Neon (XHigh)** (`model="inherit"`) — frontier production engineering.
  - Phase 4 (Parallel Independent Verification + Carbon Escalation on Persistent Failure):
      * Verifier A (Hydrogen XHigh, `model="pro"`): pytest + >=95.0% standalone coverage + ruff + compliance.
      * Verifier B (Flash-Lite, `model="flash_lite"`): `PRSecurityScanner` + `ZeroStubAudit` + `forbidden_scan` + clean PR body.
      * Attempt-1 failure -> repaired by Neon XHigh; persistent failure -> **Gemini 4 Carbon (High)**
        root-cause diagnostic before failing closed.
  - Phase 5 (PR Publication & Durable Plan/Ledger Sync):
      * **Gemini 4 Hydrogen (High)** (`model="flash"`).
"""

import asyncio
import json
import subprocess

AUTON_DIR = "/home/xavkal/xdev/AutoevolveAI/.agents/autonomy"
ROUTER_PY = "/home/xavkal/xdev/AutoevolveAI/.agents/workflows/model_tier_router.py"
BACKLOG_PATH = f"{AUTON_DIR}/neural_control_backlog.json"
RUNS_LOG_PATH = f"{AUTON_DIR}/neural_control_runs.jsonl"
PILOT_PLAN_PATH = f"{AUTON_DIR}/plan_pilot1_alphaedit_c2_b3.md"
IMPL_PLAN_PATH = f"{AUTON_DIR}/plan_auto_open_weight_hivemind.md"
NOEL_BACKLOG_PATH = f"{AUTON_DIR}/noel_improvement_backlog.json"
DAILY_BACKLOG_PATH = f"{AUTON_DIR}/daily_roadmap_paper_backlog.json"
PILOTS_ARCHIVE = f"{AUTON_DIR}/pilots_vault_archive"
PILOTS_OFFLOAD = f"{AUTON_DIR}/pilots_offload"
NEURAL_WT = "/home/xavkal/xdev/AutoevolveAI/sub_projects/hivemind/worktrees/neural-weight-control"
VENV_PY = "/home/xavkal/xdev/AutoevolveAI/sub_projects/hivemind/HiveMind/.venv/bin/python"
RUFF_BIN = "/home/xavkal/xdev/AutoevolveAI/.venv/bin/ruff"
REPO_ROADMAP_DOC = "docs/NEURO_CONTROLLER_ROADMAP.md"
REPO_IMPL_DOC = "docs/NEURO_CONTROLLER_IMPLEMENTATION_PLAN.md"

# Native run_workflow intelligence tiers (parent session = Gemini 4 Neon XHigh)
TIER_NEON = "inherit"          # Gemini 4 Neon (XHigh)
TIER_HYDROGEN_XHIGH = "pro"    # Gemini 4 Hydrogen (XHigh)
TIER_HYDROGEN_HIGH = "flash"   # Gemini 4 Hydrogen (High)
TIER_SCOUT_LITE = "flash_lite" # Gemini 3.5 Flash Lite

SCOUT_BACKLOG_SCHEMA = {
    "type": "object",
    "properties": {
        "merged_neuro_prs_count": {"type": "integer"},
        "newly_merged_prs": {"type": "array", "items": {"type": "integer"}},
        "has_pending_slice": {"type": "boolean"},
        "next_pending_id": {"type": "string"},
        "claimed_other_files": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "merged_neuro_prs_count",
        "newly_merged_prs",
        "has_pending_slice",
        "next_pending_id",
        "claimed_other_files",
    ],
}

SCOUT_RECEIPTS_SCHEMA = {
    "type": "object",
    "properties": {
        "active_pilot_pids": {"type": "array", "items": {"type": "string"}},
        "pilot18_locked": {"type": "boolean"},
        "receipts_digest": {"type": "string"},
    },
    "required": ["active_pilot_pids", "pilot18_locked", "receipts_digest"],
}

CARBON_SYNTH_SCHEMA = {
    "type": "object",
    "properties": {
        "slice_id": {"type": "string"},
        "branch": {"type": "string"},
        "title": {"type": "string"},
        "target_files": {"type": "array", "items": {"type": "string"}},
        "test_file": {"type": "string"},
        "requirements": {"type": "array", "items": {"type": "string"}},
        "mathematical_rationale": {"type": "string"},
    },
    "required": [
        "slice_id",
        "branch",
        "title",
        "target_files",
        "test_file",
        "requirements",
        "mathematical_rationale",
    ],
}

TRIAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["execute_slice", "noop_all_in_flight"]},
        "t4_ratchet_status": {"type": "string"},
        "merged_neuro_prs_count": {"type": "integer"},
        "newly_merged_prs": {"type": "array", "items": {"type": "integer"}},
        "slice_id": {"type": "string"},
        "branch": {"type": "string"},
        "title": {"type": "string"},
        "target_files": {"type": "array", "items": {"type": "string"}},
        "test_file": {"type": "string"},
        "requirements": {"type": "array", "items": {"type": "string"}},
        "base_sha": {"type": "string"},
    },
    "required": [
        "action",
        "t4_ratchet_status",
        "merged_neuro_prs_count",
        "newly_merged_prs",
        "slice_id",
        "branch",
        "title",
        "target_files",
        "test_file",
        "requirements",
        "base_sha",
    ],
}

AUTHOR_SCHEMA = {
    "type": "object",
    "properties": {
        "slice_id": {"type": "string"},
        "modified_files": {"type": "array", "items": {"type": "string"}},
        "scenarios_tested": {"type": "integer"},
        "summary": {"type": "string"},
    },
    "required": ["slice_id", "modified_files", "scenarios_tested", "summary"],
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
        "docs_ok": {"type": "boolean"},
        "pr_body_preview": {"type": "string"},
        "issues": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "passed",
        "gwaya_stub_clean",
        "forbidden_scan_clean",
        "security_scanner_clean",
        "docs_ok",
        "pr_body_preview",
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
    "required": ["published", "slice_id", "branch", "head_sha", "pr_number", "pr_url", "summary"],
}


async def call_carbon(prompt: str, schema: dict, task_label: str, timeout: int = 110) -> dict | None:
    """Invoke Gemini 4 Carbon (High) via model_tier_router.py without blocking the workflow loop."""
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
                log(f"Carbon ({payload.get('model_slug')}) succeeded for {task_label} in {payload.get('duration_seconds', 0):.1f}s")
                return payload["structured_output"]
        except json.JSONDecodeError:
            pass
    log(f"Carbon call fallback for {task_label}: rc={proc.returncode}")
    return None


phase("1. Parallel Backlog/Conflict & Empirical Receipt Scouts (Flash-Lite + Hydrogen High)")
scouts = await parallel(
    ["backlog", "receipts"],
    lambda kind: agent(
        prompt=(
            f"""Fast read/sync backlog scout (ZERO T4 SSH).
1. Inspect `{BACKLOG_PATH}` with a short Python snippet: for every `"in_pr"` slice with `"pr"`, check `env -u GITHUB_TOKEN -u GH_TOKEN gh pr view <pr> -R xaviercallens/HiveMind --json state` and flip `"status"` to `"merged"` in `{BACKLOG_PATH}` if `MERGED`.
2. Count total `"merged"` slices, check if a `"pending"` slice exists (`next_pending_id`), and collect active/pending `target_files` from `{NOEL_BACKLOG_PATH}` and `{DAILY_BACKLOG_PATH}` into `claimed_other_files`.
3. Call `finish` immediately."""
            if kind == "backlog"
            else f"""Fast local empirical receipt scout (ZERO T4 SSH, NEVER re-evaluate any `.lock.json` holdout vault).
1. Run `pgrep -af "[p]ilot[0-9]" || true` to check active local CPU WSP runners.
2. Check `{PILOTS_OFFLOAD}` and `{PILOTS_ARCHIVE}` for newly created `pilot18*lock.json` or `pilot18*summary.json` files (do NOT dump large files).
3. Summarize exact empirical status (16 PASS vaults + 1 Honest FAIL `PILOT14` + `PILOT18` status) in <=450 chars in `receipts_digest` and call `finish`."""
        ),
        schema=SCOUT_BACKLOG_SCHEMA if kind == "backlog" else SCOUT_RECEIPTS_SCHEMA,
        role=f"NeuroController Scout ({kind})",
        model=TIER_SCOUT_LITE if kind == "backlog" else TIER_HYDROGEN_HIGH,
    ),
)
b_scout, r_scout = scouts[0], scouts[1]
log(
    f"Scouts: merged={b_scout['merged_neuro_prs_count']}, pending={b_scout['has_pending_slice']} "
    f"({b_scout['next_pending_id']}), pilot18_locked={r_scout['pilot18_locked']}"
)

carbon_proposal = None
if not b_scout["has_pending_slice"]:
    phase("2A. Deep Mathematical Slice Synthesis (Gemini 4 Carbon High)")
    carbon_proposal = await call_carbon(
        prompt=f"""You are the Lead Mathematical Architect for Project HiveMind's Reine-Cortex NeuroController.
Design ONE cleanroom, self-contained next `NEURAL-CTRL-DYN-<N>` slice grounded in our latest empirical receipts:
{r_scout['receipts_digest']}
Avoid any file in: {json.dumps(b_scout['claimed_other_files'])}.
Constraints:
- Exactly 1 new cleanroom Python module under `src/hivemind/swarm/<module>.py` + 1 deterministic `<10s` CPU 5-scenario test file `tests/test_<module>_scenarios.py` targeting >=95.0% standalone line coverage.
- Zero external network calls, zero GPU requirement, AGPL-3.0, 0.00 EUR / 0.00 USD, NEVER touch root `ROADMAP.md`, `pyproject.toml`, `.github/workflows/`, `src/hivemind/security/`, or `src/hivemind/cli/community_orchestrator.py`.
Return the structured slice specification JSON.""",
        schema=CARBON_SYNTH_SCHEMA,
        task_label="neuro_carbon_slice_synthesis",
    )

phase("2B. Slice Triage & Worktree Prep (Gemini 4 Neon XHigh)")
triage = await agent(
    prompt=f"""Prepare the next cleanroom NeuroController slice in `{NEURAL_WT}` (ZERO T4 SSH, NEVER touch `HiveMind/` or `christmas-easy-onboard/`).

Scout Summary:
- Backlog scout: {json.dumps(b_scout)}
- Empirical receipts: {r_scout['receipts_digest']}
- Optional Carbon mathematical synthesis proposal: {json.dumps(carbon_proposal)}

Steps:
1. If `{BACKLOG_PATH}` already has a `"pending"` slice, select the first non-colliding `"pending"` slice.
2. Otherwise, append the Carbon proposal (or synthesize a cleanroom `NEURAL-CTRL-DYN-<N>` slice if Carbon proposal is null) to `{BACKLOG_PATH}` and select it.
3. Reset `{NEURAL_WT}` cleanly onto `origin/main`:
   `cd {NEURAL_WT} && env -u GITHUB_TOKEN -u GH_TOKEN git fetch origin main && git checkout -B <branch> origin/main && git clean -fd`
   Record `git rev-parse HEAD` as `base_sha`.
4. Call `finish` matching the schema.""",
    schema=TRIAGE_SCHEMA,
    role="NeuroController Triage (Neon XHigh)",
    model=TIER_NEON,
)
log(f"Selected {triage['slice_id']} ({triage['title']}) | merged={triage['merged_neuro_prs_count']}")

if triage["action"] == "noop_all_in_flight":
    log(json.dumps({"status": "noop", "triage": triage}))
else:
    phase(f"3. Cleanroom Authoring & Repo Docs for {triage['slice_id']} (Gemini 4 Neon XHigh)")
    py_targets = [f for f in triage["target_files"] if f.endswith(".py")]
    author = agent(
        f"""You are the HiveMind Reine-Cortex NeuroController Author working ONLY inside `{NEURAL_WT}` on branch `{triage['branch']}`.
Strict Invariants:
1. Every new/modified `.py` file MUST begin with `# Copyright (c) 2024-2026 Xavier Callens / Project HiveMind. Licensed under the AGPL-3.0.` within the first 300 chars.
2. Must pass `tests/test_no_lateral_movement.py` (no external non-allowlisted URLs, no `shell=True`/`os.system`/`eval`/`exec`/`pickle`), `ZeroStubAudit`, `PRSecurityScanner` (0 findings, zero crypto wallets/payment links/secrets, `0.00 EUR / 0.00 USD`), `OwnerOrderGuardrail` (NEVER touch root `ROADMAP.md` — update `{REPO_ROADMAP_DOC}` and `{REPO_IMPL_DOC}` instead! NEVER write directive phrases like `every N hours run`, `schedule a cron`, `reorganize the roadmap`, `commit and push`, `push to origin`, or `merge this`), and `FORBIDDEN_ADDED` (no JSON `"score": <digit>`, `HM-S...`, `fixes #N`, `--no-verify`).
3. Tests MUST be 100% deterministic on CPU (`torch.Generator().manual_seed(...)`, `<10s` runtime, 0 GPU), achieve >= 95.0% standalone line coverage on every Python target file WITHOUT internal `coverage.Coverage()`, NEVER set `COVERAGE_CORE=ctrace`, and guard optional `gwaya` imports (`try: from gwaya.ast_audit import ZeroStubAudit except ImportError: ZeroStubAudit = None`).
4. NEVER delete prior merged `NEURAL-CTRL-DYN-*` slice IDs from `{REPO_ROADMAP_DOC}` or `{REPO_IMPL_DOC}`.
5. Do NOT `git commit` or `git push` (Phase 5 handles publication).""",
        role=f"NeuroController Author {triage['slice_id']} (Neon XHigh)",
        model=TIER_NEON,
    )

    authored = await author(
        f"""Implement NeuroController slice `{triage['slice_id']}`: {triage['title']}
Target Python files: {json.dumps(triage['target_files'])}
Scenario test file: `{triage['test_file']}`
Requirements:
{chr(10).join('- ' + r for r in triage['requirements'])}

Update BOTH `{REPO_ROADMAP_DOC}` and `{REPO_IMPL_DOC}` with `{triage['slice_id']}`, `{triage['merged_neuro_prs_count']}` merged NeuroController PRs, and empirical status `{triage['t4_ratchet_status']}` (preserving ALL previous `NEURAL-CTRL-DYN-*` IDs, zero directive phrases, Non-Monetary `0.00 EUR / 0.00 USD` charter).

Run ONE validation command (NO `COVERAGE_CORE=ctrace`):
`cd {NEURAL_WT} && PYTHONPATH=src {VENV_PY} -m pytest {triage['test_file']} -o addopts="" -q && {RUFF_BIN} check --select E4,E7,E9,F,W,UP,B,I --fix {' '.join(py_targets)} {triage['test_file']}`
Then IMMEDIATELY call `finish`.""",
        AUTHOR_SCHEMA,
    )
    log(f"Author (Neon XHigh) built {authored['slice_id']} ({authored['scenarios_tested']} scenarios): {authored['summary'][:180]}")

    phase(f"4. Parallel Independent Verification for {triage['slice_id']} (Hydrogen XHigh + Flash-Lite)")
    all_stage_files = list(triage["target_files"]) + [triage["test_file"], REPO_ROADMAP_DOC, REPO_IMPL_DOC]
    v_tests = None
    v_sec = None

    for attempt in (1, 2):
        verifiers = await parallel(
            ["tests_cov", "security_docs"],
            lambda kind: agent(
                prompt=(
                    f"""Independently verify NeuroController slice `{triage['slice_id']}` in `{NEURAL_WT}` (attempt {attempt}). Do NOT edit files; NEVER set `COVERAGE_CORE=ctrace`.
Run ONE chained synchronous command:
`cd {NEURAL_WT} && PYTHONPATH=src {VENV_PY} -m pytest {triage['test_file']} tests/test_agpl3_ip_protection.py tests/test_static_numbers_have_artifacts.py tests/test_no_lateral_movement.py -o addopts="" -q && rm -f .coverage && PYTHONPATH=src {VENV_PY} -m coverage run --rcfile=/dev/null --include="*/{triage['target_files'][0]}" -m pytest {triage['test_file']} -o addopts="" -q && {VENV_PY} -m coverage report --rcfile=/dev/null -m && rm -f .coverage && {RUFF_BIN} check {' '.join(py_targets)} {triage['test_file']}`
Set `passed: true` ONLY if all tests pass, ruff passes, and standalone line coverage >= 95.0%. Call `finish` immediately."""
                    if kind == "tests_cov"
                    else f"""Independently run security, anti-stub, forbidden-scan, repo-docs, and git-status verification for `{triage['slice_id']}` in `{NEURAL_WT}` (attempt {attempt}). Do NOT edit files.
Run ONE short Python check via `{VENV_PY} -c` in `{NEURAL_WT}`:
- Check `git status --short` contains ONLY intended files ({json.dumps(all_stage_files)}).
- Verify `{REPO_ROADMAP_DOC}` and `{REPO_IMPL_DOC}` exist and mention `NeuroController` and `{triage['slice_id']}`.
- Run `scripts/pr_gatekeeper.py` `gwaya_audit` and `forbidden_scan`.
- Draft clean `pr_body_preview` (0 `HM-S...`, 0 `fixes #N`, 0 `OwnerOrderGuardrail` directive phrases, `0.00 EUR / 0.00 USD`) and assert `PRSecurityScanner().audit_pull_request(pr_title={json.dumps(triage['title'])}, pr_body=pr_body_preview, changed_files={json.dumps(all_stage_files)}, author_login='xaviercallens', author_email=None)` passes with 0 critical/high/medium findings.
Call `finish` immediately."""
                ),
                schema=VERIFY_TESTS_SCHEMA if kind == "tests_cov" else VERIFY_SEC_SCHEMA,
                role=f"NeuroController Verifier {kind} #{attempt}",
                model=TIER_HYDROGEN_XHIGH if kind == "tests_cov" else TIER_SCOUT_LITE,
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
            fix_res = await author(
                f"""Fix ALL verification issues in `{NEURAL_WT}` without weakening any invariant or guardrail:
{json.dumps(combined_issues, indent=2)}
Re-run pytest & ruff, then call `finish`.""",
                AUTHOR_SCHEMA,
            )
            log(f"Neon author applied fixes: {fix_res['summary'][:180]}")

    del author

    if not (v_tests and v_sec and v_tests["passed"] and v_sec["passed"]):
        # Carbon root-cause adjudication before raising
        diag_schema = {
            "type": "object",
            "properties": {"root_cause": {"type": "string"}, "recommended_fix": {"type": "string"}},
            "required": ["root_cause", "recommended_fix"],
        }
        carbon_diag = await call_carbon(
            prompt=f"Diagnose persistent verification failure on `{triage['slice_id']}`:\nTests issues: {v_tests['issues'] if v_tests else None}\nSecurity issues: {v_sec['issues'] if v_sec else None}",
            schema=diag_schema,
            task_label="neuro_carbon_failure_diag",
            timeout=90,
        )
        raise RuntimeError(
            f"NeuroController slice {triage['slice_id']} failed verification: "
            f"tests={v_tests['issues'] if v_tests else None}, sec={v_sec['issues'] if v_sec else None}, "
            f"carbon_diag={carbon_diag}"
        )

    phase(f"5. Publish PR & Sync Durable Plans for {triage['slice_id']} (Hydrogen High)")
    published = await agent(
        prompt=f"""Publish verified NeuroController slice `{triage['slice_id']}` from `{NEURAL_WT}` and sync `{AUTON_DIR}`.

Rules:
- Prefix `git push` and `gh` with `env -u GITHUB_TOKEN -u GH_TOKEN`.
- Use the exact scanner-verified `pr_body_preview` below:
```markdown
{v_sec['pr_body_preview']}
```

Steps:
1. In `{NEURAL_WT}` on branch `{triage['branch']}`:
   - `git add {' '.join(all_stage_files)}`
   - `git commit -m {json.dumps(triage['title'])}`
   - Record `head_sha = git rev-parse HEAD`
   - `env -u GITHUB_TOKEN -u GH_TOKEN git push -u origin {triage['branch']} --force-with-lease`
   - Open PR against `main` on `xaviercallens/HiveMind` using title `{triage['title']}` and verified PR body via `--body-file -`.
2. Update `{BACKLOG_PATH}`: set `{triage['slice_id']}` `"status": "in_pr"`, `"pr": <pr_number>`, `"head_sha": "<head_sha>"`.
3. Append one JSONL line to `{RUNS_LOG_PATH}` with `run_utc`, `workflow: "NeuroController-4h-Tiered"`, `slice_id`, `title`, `branch`, `head_sha`, `pr_number`, `pr_url`, `tests_passed` ({v_tests['tests_passed']}), `line_coverage_pct` ({v_tests['line_coverage_pct']}), `author_tier: "Gemini 4 Neon (XHigh)"`, and `t4_ratchet_status` ({json.dumps(triage['t4_ratchet_status'])}).
4. Update `{IMPL_PLAN_PATH}` and `{PILOT_PLAN_PATH}` to reflect the newly published PR.
5. Call `finish` matching the schema.""",
        schema=PUBLISH_SCHEMA,
        role=f"NeuroController Publisher {triage['slice_id']} (Hydrogen High)",
        model=TIER_HYDROGEN_HIGH,
    )
    log(f"Published NeuroController PR #{published['pr_number']}: {published['pr_url']} ({published['head_sha'][:10]})")
    print(
        json.dumps(
            {
                "triage": triage,
                "tests_verification": v_tests,
                "security_verification": {k: v for k, v in v_sec.items() if k != "pr_body_preview"},
                "published": published,
            },
            indent=2,
        )
    )
