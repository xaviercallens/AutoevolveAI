"""H-Laya-MoE Autonomous Sprint Implementation & Convergence Loop (Carbon + Neon + Hydrogen).

Executes up to `args.get("max_slices", 2)` pending slices per invocation across Sprints 1-4
of `/home/xavkal/xdev/AutoevolveAI/.agents/autonomy/hlaya_moe_backlog.json` inside
`/home/xavkal/xdev/AutoevolveAI/sub_projects/hivemind-hlaya-moe/`:

  Loop per pending slice:
    1. Sense & Pick Next Pending Slice (Flash-Lite)
    2. Cleanroom Implementation (Gemini 4 Neon XHigh, `model="inherit"`)
    3. Parallel Independent Verification:
       - Verifier A (Gemini 4 Hydrogen XHigh, `model="pro"`): Cargo tests + Pytest + Hypothesis + Ruff + KPIs
       - Verifier B (Flash-Lite, `model="flash_lite"`): Zero-Stub AST guard (`hlaya-ast-guard` / AST audit),
         offload hygiene (`/mnt/data`), and zero-T4/zero-cloud FinOps invariants
       - Attempt-1 failure -> repaired by Neon XHigh; persistent Attempt-2 failure ->
         **Gemini 4 Carbon (High)** root-cause diagnostic via `model_tier_router.py`.
    4. Sprint Boundary / Completion Audit (**Gemini 4 Carbon High** when a Sprint finishes or all 8 slices complete)
    5. Receipt & Goal Persistence (Gemini 4 Hydrogen High, `model="flash"`):
       updates `hlaya_moe_backlog.json`, appends `hlaya_moe_runs.jsonl`, updates `GOAL-HLAYA-MOE-ARCHITECTURE`
       in `goals.json` via `goal_manager.py`.
"""

import asyncio
import json
import subprocess

AUTON_DIR = "/home/xavkal/xdev/AutoevolveAI/.agents/autonomy"
BACKLOG_PATH = f"{AUTON_DIR}/hlaya_moe_backlog.json"
RUNS_LOG_PATH = f"{AUTON_DIR}/hlaya_moe_runs.jsonl"
SPEC_PATH = "/home/xavkal/xdev/AutoevolveAI/docs/specs/H_LAYA_MOE_ARCHITECTURE_SPEC.md"
REPO_ROOT = "/home/xavkal/xdev/AutoevolveAI/sub_projects/hivemind-hlaya-moe"
OFFLOAD_ROOT = "/mnt/data/xdev-cache/autoevolve_offload/hlaya_moe"
ROUTER_PY = "/home/xavkal/xdev/AutoevolveAI/.agents/workflows/model_tier_router.py"
T4_DISPATCHER_PY = "/home/xavkal/xdev/AutoevolveAI/.agents/workflows/t4_agy_dispatcher.py"
GOAL_MGR_PY = "/home/xavkal/xdev/AutoevolveAI/.agents/skills/goal-driven-autonomy-loop/scripts/goal_manager.py"
VENV_PY = "/home/xavkal/xdev/AutoevolveAI/.venv/bin/python"
RUFF_BIN = "/home/xavkal/xdev/AutoevolveAI/.venv/bin/ruff"

TIER_NEON = "inherit"          # Gemini 4 Neon (XHigh)
TIER_HYDROGEN_XHIGH = "pro"    # Gemini 4 Hydrogen (XHigh)
TIER_HYDROGEN_HIGH = "flash"   # Gemini 4 Hydrogen (High)
TIER_SCOUT_LITE = "flash_lite" # Gemini 3.5 Flash Lite

PICK_SCHEMA = {
    "type": "object",
    "properties": {
        "has_pending": {"type": "boolean"},
        "slice_id": {"type": "string"},
        "sprint": {"type": "integer"},
        "title": {"type": "string"},
        "target_paths": {"type": "array", "items": {"type": "string"}},
        "acceptance_criteria": {"type": "array", "items": {"type": "string"}},
        "completed_count": {"type": "integer"},
        "total_count": {"type": "integer"},
        "completes_sprint": {"type": "boolean"},
        "completes_all": {"type": "boolean"},
    },
    "required": [
        "has_pending",
        "slice_id",
        "sprint",
        "title",
        "target_paths",
        "acceptance_criteria",
        "completed_count",
        "total_count",
        "completes_sprint",
        "completes_all",
    ],
}

AUTHOR_SCHEMA = {
    "type": "object",
    "properties": {
        "slice_id": {"type": "string"},
        "files_created_or_updated": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
    "required": ["slice_id", "files_created_or_updated", "summary"],
}

VERIFY_FUNC_SCHEMA = {
    "type": "object",
    "properties": {
        "passed": {"type": "boolean"},
        "cargo_tests_passed": {"type": "integer"},
        "pytest_passed": {"type": "integer"},
        "ruff_clean": {"type": "boolean"},
        "measured_kpis": {"type": "string"},
        "issues": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["passed", "cargo_tests_passed", "pytest_passed", "ruff_clean", "measured_kpis", "issues"],
}

VERIFY_GUARD_SCHEMA = {
    "type": "object",
    "properties": {
        "passed": {"type": "boolean"},
        "zero_stub_clean": {"type": "boolean"},
        "offload_hygiene_ok": {"type": "boolean"},
        "finops_clean": {"type": "boolean"},
        "issues": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["passed", "zero_stub_clean", "offload_hygiene_ok", "finops_clean", "issues"],
}

CARBON_AUDIT_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["APPROVED", "NEEDS_FOLLOWUP"]},
        "sprint_audited": {"type": "integer"},
        "verified_kpis": {"type": "array", "items": {"type": "string"}},
        "gaps": {"type": "array", "items": {"type": "string"}},
        "guidance_for_next_sprint": {"type": "string"},
    },
    "required": ["verdict", "sprint_audited", "verified_kpis", "gaps", "guidance_for_next_sprint"],
}

SYNC_SCHEMA = {
    "type": "object",
    "properties": {
        "slice_id": {"type": "string"},
        "backlog_updated": {"type": "boolean"},
        "goal_updated": {"type": "boolean"},
        "summary": {"type": "string"},
    },
    "required": ["slice_id", "backlog_updated", "goal_updated", "summary"],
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
        log(f"Carbon fallback for {task_label}: {exc}")
        return None
    if proc.returncode == 0 and proc.stdout.strip():
        try:
            payload = json.loads(proc.stdout.strip())
            if payload.get("ok") and payload.get("structured_output"):
                log(f"Carbon ({payload.get('model_slug')}) done for {task_label} in {payload.get('duration_seconds', 0):.1f}s")
                return payload["structured_output"]
        except json.JSONDecodeError:
            pass
    return None


async def call_t4_agy_verify(slice_id: str, sprint: int, acceptance: list[str]) -> dict | None:
    """Optionally dispatch a lease-safe remote `agy` session on the NVIDIA Tesla T4 VM for CUDA VRAM checks."""
    if sprint < 2:
        return None
    t4_schema = {
        "type": "object",
        "properties": {
            "cuda_available": {"type": "boolean"},
            "gpu_name": {"type": "string"},
            "peak_vram_mib": {"type": "number"},
            "pytest_cuda_passed": {"type": "integer"},
            "kpis": {"type": "string"},
            "passed": {"type": "boolean"},
        },
        "required": ["cuda_available", "gpu_name", "peak_vram_mib", "pytest_cuda_passed", "kpis", "passed"],
    }
    prompt = (
        f"You are running inside the NVIDIA Tesla T4 GPU workspace for H-Laya-MoE slice `{slice_id}` (Sprint {sprint}). "
        "Do NOT stop or kill any running GPU processes or touch other repos. "
        "Use `/mnt/disks/disk-socrateai-local-1/offload_from_boot/autoevolve-venv/bin/python3.11` (already has PyTorch+CUDA) "
        "with `PYTHONPATH=python` to run ONE fast (<=90s) CUDA script verifying `torch.cuda.is_available()`, "
        "`torch.cuda.get_device_name(0)`, a real GPU forward/backward tensor micro-benchmark on the slice module(s) with "
        "`torch.cuda.max_memory_allocated() / 1024**2`, and the slice-specific pytest file (SKIP slow `test_hnet_causality.py` "
        "which already passed locally). "
        f"Acceptance criteria: {json.dumps(acceptance)}. "
        "IMMEDIATELY return strict JSON matching the schema with measured T4 peak VRAM MiB and KPIs."
    )
    cmd = [
        "python3",
        T4_DISPATCHER_PY,
        "dispatch",
        "--slice-id",
        slice_id,
        "--min-free-vram-mib",
        "4096",
        "--model",
        "gemini-4-neon-xhigh",
        "--sync-dir",
        REPO_ROOT,
        "--timeout",
        "480",
        "--schema-json",
        json.dumps(t4_schema),
        "--prompt",
        prompt,
    ]
    try:
        proc = await asyncio.to_thread(
            subprocess.run,
            cmd,
            capture_output=True,
            text=True,
            timeout=560,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        log(f"T4 agy dispatch skipped/error for {slice_id}: {exc}")
        return {"ok": False, "skipped_reason": str(exc)}
    if proc.stdout.strip():
        try:
            payload = json.loads(proc.stdout.strip())
            log(
                f"T4 agy ({slice_id}): ok={payload.get('ok')} "
                f"reason={payload.get('skipped_reason', 'executed')} "
                f"vram_free={payload.get('vram_free_mib_at_dispatch', '?')}MiB"
            )
            return payload
        except json.JSONDecodeError:
            pass
    return {"ok": False, "skipped_reason": f"rc={proc.returncode}"}


max_slices = int(args.get("max_slices", 2))
target_sprint = args.get("sprint")
executed_slices = []

for iteration in range(1, max_slices + 1):
    phase(f"Loop {iteration}/{max_slices} — 1. Sense & Pick Next Pending Slice (Flash-Lite)")
    picked = await agent(
        prompt=f"""Inspect `{BACKLOG_PATH}` using a short Python command to select the next `"pending"` slice (filter by `sprint == {json.dumps(target_sprint)}` if not null).
Compute:
- `completed_count`, `total_count`
- `completes_sprint`: true if completing this slice makes all slices in its `sprint` completed
- `completes_all`: true if this is the final pending slice in the entire backlog
If no pending slice exists, return `has_pending: false` with empty strings/lists and call `finish`.""",
        schema=PICK_SCHEMA,
        role=f"H-Laya Backlog Sensor #{iteration} (Flash-Lite)",
        model=TIER_SCOUT_LITE,
    )
    if not picked["has_pending"]:
        log(f"All H-Laya-MoE slices completed ({picked['completed_count']}/{picked['total_count']}).")
        break

    sid = picked["slice_id"]
    log(
        f"Picked {sid} (Sprint {picked['sprint']}, {picked['completed_count']}/{picked['total_count']} done): "
        f"{picked['title']}"
    )

    phase(f"Loop {iteration}/{max_slices} — 2. Cleanroom Build {sid} (Gemini 4 Neon XHigh)")
    author = agent(
        f"""You are the Lead Systems & ML Engineer implementing H-Laya-MoE slice `{sid}` (Sprint {picked['sprint']}) strictly inside `{REPO_ROOT}` (offload outputs/target-dir strictly under `{OFFLOAD_ROOT}`).
Canonical Spec: `{SPEC_PATH}`
Mandatory Invariants:
1. ZERO stubs: NEVER write `sorry`, `admit`, `axiom`, `native_decide`, `unsafe`, `partial def`, `implemented_by`, `extern`, bare `pass` function bodies, `TODO`, `FIXME`, `unimplemented!()`, `todo!()`, or `NotImplementedError` anywhere in source files.
2. Offline & Disk Hygiene: Pure zero-network Rust stdlib crates (with `.cargo/config.toml` setting `target-dir = "{OFFLOAD_ROOT}/cargo_target"`), zero external HTTP calls in tests, and write datasets/benchmarks strictly to `{OFFLOAD_ROOT}` (NOT `/`).
3. ZERO T4 SSH, ZERO live cloud spending, NEVER touch `sub_projects/hivemind/` or any files outside `{REPO_ROOT}` and `{OFFLOAD_ROOT}`.
4. Write clean, typed, well-tested code matching every equation, schema field, and KPI in the spec, and run your own cargo/pytest/ruff checks using `{VENV_PY}` and `{RUFF_BIN}` before calling `finish`.""",
        role=f"H-Laya Author {sid} (Neon XHigh)",
        model=TIER_NEON,
    )

    authored = await author(
        f"""Implement `{sid}`: {picked['title']}
Target paths inside `{REPO_ROOT}`:
{json.dumps(picked['target_paths'], indent=2)}

Acceptance criteria (EVERY ONE MUST BE REAL & TESTED):
{chr(10).join('- ' + c for c in picked['acceptance_criteria'])}

Run relevant `cargo test --workspace` and/or `PYTHONPATH={REPO_ROOT}/python {VENV_PY} -m pytest ...` + `{RUFF_BIN} check {REPO_ROOT}/python` in a single command to verify, then call `finish`.""",
        AUTHOR_SCHEMA,
    )
    log(f"Author (Neon XHigh) built {sid}: {authored['summary'][:180]}")

    phase(f"Loop {iteration}/{max_slices} — 3. Parallel Verification {sid} (Hydrogen XHigh + Flash-Lite)")
    v_func = None
    v_guard = None
    for attempt in (1, 2):
        verifiers = await parallel(
            ["functional", "guardrails"],
            lambda kind: agent(
                prompt=(
                    f"""Independently verify `{sid}` inside `{REPO_ROOT}` (attempt {attempt}). Do NOT edit files.
Run ONE chained synchronous command:
- If `{REPO_ROOT}/Cargo.toml` exists: `cd {REPO_ROOT} && CARGO_TARGET_DIR={OFFLOAD_ROOT}/cargo_target cargo test --workspace`
- If `{REPO_ROOT}/python/tests` has test files: `cd {REPO_ROOT} && PYTHONPATH={REPO_ROOT}/python {VENV_PY} -m pytest python/tests -q && {RUFF_BIN} check python`
- Verify every acceptance criterion for `{sid}`:
{chr(10).join('- ' + c for c in picked['acceptance_criteria'])}
Report exact measured test counts and KPIs in `measured_kpis`. Set `passed: true` ONLY if every check & criterion passes cleanly. Call `finish` immediately."""
                    if kind == "functional"
                    else f"""Independently audit `{sid}` inside `{REPO_ROOT}` for zero-stub compliance, disk offload hygiene, and FinOps invariants (attempt {attempt}). Do NOT edit files.
Run ONE short check verifying:
1. If `{OFFLOAD_ROOT}/cargo_target/debug/hlaya-ast-guard` or `release/hlaya-ast-guard` exists, run it on `{REPO_ROOT}/crates`, `{REPO_ROOT}/python/hlaya_moe`, and `{REPO_ROOT}/lean` (when present); otherwise run a strict Python AST/token scan checking zero `sorry`, `admit`, `axiom`, `native_decide`, `unsafe`, `partial def`, bare `pass`, `TODO`, `unimplemented!()`, `NotImplementedError` in production code (excluding legitimate test fixtures testing rejection).
2. Confirm no large build artifacts (`target/`, `.parquet`) were written inside `{REPO_ROOT}` on `/` (must reside under `{OFFLOAD_ROOT}`).
3. Confirm zero external network/SSH calls and FinOps compliance (`min_replicas: 0` when deploy YAML exists).
Call `finish` immediately."""
                ),
                schema=VERIFY_FUNC_SCHEMA if kind == "functional" else VERIFY_GUARD_SCHEMA,
                role=f"H-Laya Verifier {kind} {sid} #{attempt}",
                model=TIER_HYDROGEN_XHIGH if kind == "functional" else TIER_SCOUT_LITE,
            ),
        )
        v_func, v_guard = verifiers[0], verifiers[1]
        log(
            f"Verification #{attempt} ({sid}): func={v_func['passed']} "
            f"(cargo={v_func['cargo_tests_passed']}, pytest={v_func['pytest_passed']}), "
            f"guard={v_guard['passed']}"
        )
        if v_func["passed"] and v_guard["passed"]:
            break
        if attempt == 1:
            combined_issues = list(v_func["issues"]) + list(v_guard["issues"])
            fix_res = await author(
                f"""Independent verification found issues on `{sid}` that MUST be fixed cleanly without weakening any test or guardrail:
{json.dumps(combined_issues, indent=2)}
Fix every issue, re-run cargo/pytest/ruff, and call `finish`.""",
                AUTHOR_SCHEMA,
            )
            log(f"Neon XHigh repair applied for {sid}: {fix_res['summary'][:160]}")

    del author

    if not (v_func and v_guard and v_func["passed"] and v_guard["passed"]):
        diag_schema = {
            "type": "object",
            "properties": {"root_cause": {"type": "string"}, "fix_plan": {"type": "string"}},
            "required": ["root_cause", "fix_plan"],
        }
        carbon_diag = await call_carbon(
            prompt=f"Diagnose persistent verification failure on H-Laya-MoE slice `{sid}`:\nFunc: {v_func}\nGuard: {v_guard}",
            schema=diag_schema,
            task_label=f"hlaya_carbon_diag_{sid}",
        )
        raise RuntimeError(f"Slice {sid} failed verification: func={v_func}, guard={v_guard}, carbon_diag={carbon_diag}")

    t4_cuda_telemetry = None
    if picked["sprint"] >= 2:
        phase(f"Loop {iteration}/{max_slices} — 3B. Remote GPU T4 agy CUDA Telemetry {sid}")
        t4_cuda_telemetry = await call_t4_agy_verify(sid, picked["sprint"], picked["acceptance_criteria"])

    carbon_sprint_audit = None
    if picked["completes_sprint"] or picked["completes_all"]:
        phase(f"Loop {iteration}/{max_slices} — 4A. Sprint {picked['sprint']} Convergence Audit (Gemini 4 Carbon High)")
        carbon_sprint_audit = await call_carbon(
            prompt=f"""You are the Gemini 4 Carbon Sprint Auditor for H-Laya-MoE (`GOAL-HLAYA-MOE-ARCHITECTURE`).
Sprint {picked['sprint']} has just completed slice `{sid}` ({picked['completed_count'] + 1}/{picked['total_count']} total slices).
Empirical Verification Evidence:
- Functional: {json.dumps(v_func, indent=2)}
- Guardrails: {json.dumps(v_guard, indent=2)}
- Remote GPU T4 agy CUDA Telemetry (if applicable): {json.dumps(t4_cuda_telemetry, indent=2)}
- Author summary: {authored['summary']}
Audit strictly against the H-Laya-MoE acceptance KPIs: return `APPROVED` if verified evidence satisfies Sprint {picked['sprint']} gates, or `NEEDS_FOLLOWUP` with concrete gaps and guidance.""",
            schema=CARBON_AUDIT_SCHEMA,
            task_label=f"hlaya_carbon_sprint{picked['sprint']}_audit",
        )
        if carbon_sprint_audit:
            log(f"Carbon Sprint {picked['sprint']} Audit: {carbon_sprint_audit['verdict']}")

    phase(f"Loop {iteration}/{max_slices} — 4B. Persist Receipt & Sync Goal (Hydrogen High)")
    synced = await agent(
        prompt=f"""Persist completion receipt for `{sid}` (Sprint {picked['sprint']}) and update `GOAL-HLAYA-MOE-ARCHITECTURE`.
1. Update `{BACKLOG_PATH}`: mark slice `{sid}` `"status": "completed"`, recording `completed_utc`, `cargo_tests_passed`: {v_func['cargo_tests_passed']}, `pytest_passed`: {v_func['pytest_passed']}, `measured_kpis`: {json.dumps(v_func['measured_kpis'])}, `t4_cuda_telemetry`: {json.dumps(t4_cuda_telemetry)}, and `carbon_audit`: {json.dumps(carbon_sprint_audit)}.
2. Append one compact JSONL receipt to `{RUNS_LOG_PATH}` with `run_utc`, `slice_id`: `{sid}`, `sprint`: {picked['sprint']}, `cargo_tests_passed`, `pytest_passed`, `measured_kpis`, `t4_ok`: {bool(t4_cuda_telemetry and t4_cuda_telemetry.get('ok'))}, and `carbon_verdict`.
3. Update `GOAL-HLAYA-MOE-ARCHITECTURE` via `python3 {GOAL_MGR_PY} update --id GOAL-HLAYA-MOE-ARCHITECTURE --stall-count 0 --note "<concise slice/KPI note>" --evidence-json '<JSON object updating completed_slices, latest_slice, sprint_status, and carbon_audit>'` (add `--status completed` ONLY if `{picked['completes_all']}` is True AND Carbon audit verdict == `"APPROVED"`).
4. Call `finish` matching the schema.""",
        schema=SYNC_SCHEMA,
        role=f"H-Laya Receipt Sync {sid} (Hydrogen High)",
        model=TIER_HYDROGEN_HIGH,
    )
    executed_slices.append(
        {
            "slice_id": sid,
            "sprint": picked["sprint"],
            "functional": v_func,
            "guardrails": v_guard,
            "t4_cuda_telemetry": t4_cuda_telemetry,
            "carbon_audit": carbon_sprint_audit,
            "sync": synced,
        }
    )

print(json.dumps({"executed_slices": executed_slices}, indent=2))
