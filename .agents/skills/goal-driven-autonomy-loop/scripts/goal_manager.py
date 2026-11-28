#!/usr/bin/env python3
"""CLI manager for durable autonomous goals in `.agents/autonomy/goals.json`.

Run with `--help` for subcommands (`status`, `add`, `update`, `bump-stall`, `next-focus`).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any

AUTON_DIR = Path("/home/xavkal/xdev/AutoevolveAI/.agents/autonomy")
GOALS_PATH = AUTON_DIR / "goals.json"
RUNS_LOG = AUTON_DIR / "goal_loop_runs.jsonl"

VALID_STATUSES = ("active", "blocked", "completed", "cancelled")
VALID_TIERS = ("flash_lite", "hydrogen_high", "hydrogen_xhigh", "neon", "carbon")


def _utc_now() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_manifest(path: Path = GOALS_PATH) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"Goal manifest not found: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def save_manifest(data: dict[str, Any], path: Path = GOALS_PATH) -> None:
    data["updated_utc"] = _utc_now()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def _find_goal(data: dict[str, Any], goal_id: str) -> dict[str, Any]:
    for g in data.get("goals", []):
        if g.get("id") == goal_id:
            return g
    raise KeyError(f"Goal not found: {goal_id}")


def cmd_status(args: argparse.Namespace) -> int:
    data = load_manifest(args.manifest)
    goals = data.get("goals", [])
    if args.json:
        summary = {
            "updated_utc": data.get("updated_utc"),
            "total": len(goals),
            "by_status": {
                st: sum(1 for g in goals if g.get("status") == st)
                for st in VALID_STATUSES
            },
            "goals": [
                {
                    "id": g["id"],
                    "status": g.get("status"),
                    "priority": g.get("priority", 99),
                    "default_tier": g.get("default_tier"),
                    "escalation_tier": g.get("escalation_tier"),
                    "stall_count": g.get("stall_count", 0),
                    "max_stall_before_carbon": g.get("max_stall_before_carbon", 2),
                    "needs_carbon_audit": (
                        g.get("status") == "active"
                        and g.get("stall_count", 0) >= g.get("max_stall_before_carbon", 2)
                    ),
                    "title": g.get("title"),
                }
                for g in goals
            ],
        }
        print(json.dumps(summary, indent=2))
        return 0

    print(f"Goals Manifest ({args.manifest}) | updated={data.get('updated_utc')}")
    print("-" * 100)
    for g in sorted(goals, key=lambda x: (x.get("status") != "active", x.get("priority", 99))):
        stall = g.get("stall_count", 0)
        cap = g.get("max_stall_before_carbon", 2)
        flag = " [CARBON AUDIT]" if (g.get("status") == "active" and stall >= cap) else ""
        print(
            f"[P{g.get('priority', 9)}][{g.get('status', '?').upper():9s}] "
            f"{g['id']:32s} tier={g.get('default_tier')}->{g.get('escalation_tier')} "
            f"stall={stall}/{cap}{flag}"
        )
        print(f"    {g.get('title')}")
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    data = load_manifest(args.manifest)
    if any(g.get("id") == args.id for g in data.get("goals", [])):
        raise ValueError(f"Goal ID already exists: {args.id}")
    entry = {
        "id": args.id,
        "title": args.title,
        "status": "active",
        "priority": args.priority,
        "owner_cron": args.owner_cron,
        "default_tier": args.default_tier,
        "escalation_tier": args.escalation_tier,
        "audit_tier": "carbon",
        "stall_count": 0,
        "max_stall_before_carbon": args.max_stall,
        "exit_criteria": args.criterion,
        "evidence": {},
    }
    data.setdefault("goals", []).append(entry)
    save_manifest(data, args.manifest)
    print(json.dumps(entry, indent=2))
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    data = load_manifest(args.manifest)
    g = _find_goal(data, args.id)
    if args.status:
        g["status"] = args.status
    if args.stall_count is not None:
        g["stall_count"] = args.stall_count
    if args.note:
        g["last_note"] = args.note
        g["last_updated_utc"] = _utc_now()
    if args.evidence_json:
        patch = json.loads(args.evidence_json)
        if not isinstance(patch, dict):
            raise ValueError("--evidence-json must decode to a JSON object")
        g.setdefault("evidence", {}).update(patch)
    save_manifest(data, args.manifest)
    print(json.dumps(g, indent=2))
    return 0


def cmd_bump_stall(args: argparse.Namespace) -> int:
    data = load_manifest(args.manifest)
    g = _find_goal(data, args.id)
    g["stall_count"] = 0 if args.reset else int(g.get("stall_count", 0)) + 1
    g["last_updated_utc"] = _utc_now()
    if args.reason:
        g["last_stall_reason"] = args.reason
    save_manifest(data, args.manifest)
    escalate = g["stall_count"] >= g.get("max_stall_before_carbon", 2)
    print(json.dumps({"id": g["id"], "stall_count": g["stall_count"], "escalate_to_carbon": escalate}))
    return 0


def cmd_next_focus(args: argparse.Namespace) -> int:
    data = load_manifest(args.manifest)
    active = [g for g in data.get("goals", []) if g.get("status") == "active"]
    if not active:
        print(json.dumps({"status": "all_goals_settled", "goal": None}))
        return 0
    active.sort(
        key=lambda g: (
            -(1 if g.get("stall_count", 0) >= g.get("max_stall_before_carbon", 2) else 0),
            g.get("priority", 99),
            -g.get("stall_count", 0),
        )
    )
    top = active[0]
    needs_carbon = top.get("stall_count", 0) >= top.get("max_stall_before_carbon", 2)
    tier = "carbon" if needs_carbon else top.get("default_tier", "neon")
    print(
        json.dumps(
            {
                "status": "active",
                "focus_goal_id": top["id"],
                "title": top["title"],
                "recommended_tier": tier,
                "needs_carbon_audit": needs_carbon,
                "exit_criteria": top.get("exit_criteria", []),
            },
            indent=2,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Manage durable autonomous goals and Carbon/Neon/Hydrogen escalation.")
    p.add_argument("--manifest", type=Path, default=GOALS_PATH)
    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("status", help="Show status of all goals")
    ps.add_argument("--json", action="store_true")
    ps.set_defaults(func=cmd_status)

    pa = sub.add_parser("add", help="Add a new goal with verifiable exit criteria")
    pa.add_argument("--id", required=True)
    pa.add_argument("--title", required=True)
    pa.add_argument("--priority", type=int, default=2)
    pa.add_argument("--owner-cron", default="goal-loop-3h")
    pa.add_argument("--default-tier", choices=VALID_TIERS, default="neon")
    pa.add_argument("--escalation-tier", choices=VALID_TIERS, default="carbon")
    pa.add_argument("--max-stall", type=int, default=2)
    pa.add_argument("--criterion", action="append", required=True)
    pa.set_defaults(func=cmd_add)

    pu = sub.add_parser("update", help="Update goal status, stall count, note, or evidence")
    pu.add_argument("--id", required=True)
    pu.add_argument("--status", choices=VALID_STATUSES)
    pu.add_argument("--stall-count", type=int)
    pu.add_argument("--note")
    pu.add_argument("--evidence-json")
    pu.set_defaults(func=cmd_update)

    pb = sub.add_parser("bump-stall", help="Increment or reset a goal's stall counter")
    pb.add_argument("--id", required=True)
    pb.add_argument("--reset", action="store_true")
    pb.add_argument("--reason")
    pb.set_defaults(func=cmd_bump_stall)

    pn = sub.add_parser("next-focus", help="Select the highest-priority next goal and recommended model tier")
    pn.set_defaults(func=cmd_next_focus)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
