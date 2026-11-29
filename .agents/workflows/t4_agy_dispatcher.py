#!/usr/bin/env python3
"""Lease-safe remote GPU T4 `agy` session dispatcher for AutoevolveAI / H-Laya-MoE.

Dispatches GPU-bound verification, PyTorch CUDA VRAM profiling, and QLoRA/H-Net
benchmarks to a separate `agy` CLI session running on the NVIDIA Tesla T4 VM
(`socreateai-agora-hermes-node1`, `us-east4-b`), strictly coordinated through
`scripts/shared_gpu_lease/gpu_lease.py` so concurrent GPU workloads are never
preempted or interrupted.

Usage:
    python3 .agents/workflows/t4_agy_dispatcher.py probe
    python3 .agents/workflows/t4_agy_dispatcher.py dispatch \\
        --slice-id HLAYA-S2-02 --min-free-vram-mib 4096 \\
        --sync-dir /home/xavkal/xdev/AutoevolveAI/sub_projects/hivemind-hlaya-moe \\
        --model gemini-4-neon-xhigh --prompt "..."
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

DEFAULT_HOST = os.environ.get("HLAYA_T4_HOST", "socreateai-agora-hermes-node1")
DEFAULT_ZONE = os.environ.get("HLAYA_T4_ZONE", "us-east4-b")
REMOTE_DISK_ROOT = "/mnt/disks/disk-socrateai-local-1"
REMOTE_WORKSPACE = f"{REMOTE_DISK_ROOT}/hlaya_moe_t4_workspace"
REMOTE_LEASE_SCRIPT = f"{REMOTE_DISK_ROOT}/AutoevolveAI/scripts/shared_gpu_lease/gpu_lease.py"
REMOTE_AGY_BIN = "/home/callensxavier_gmail_com/.local/bin/agy"
TELEMETRY_LOG = Path("/home/xavkal/xdev/AutoevolveAI/.agents/autonomy/t4_agy_dispatch_telemetry.jsonl")


def _utc_now() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _gcloud_env() -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("CLOUDSDK_METRICS_ENVIRONMENT", "").strip()
    tag = "datacloud.antigravity"
    if tag not in existing.split():
        env["CLOUDSDK_METRICS_ENVIRONMENT"] = f"{existing} {tag}".strip()
    return env


def _ssh_cmd(host: str, zone: str, remote_command: str, connect_timeout: int = 12) -> list[str]:
    return [
        "gcloud",
        "compute",
        "ssh",
        host,
        f"--zone={zone}",
        f"--ssh-flag=-o ConnectTimeout={connect_timeout} -o BatchMode=yes",
        f"--command={remote_command}",
    ]


def _append_telemetry(record: dict[str, Any]) -> None:
    try:
        TELEMETRY_LOG.parent.mkdir(parents=True, exist_ok=True)
        with TELEMETRY_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def probe_t4(host: str = DEFAULT_HOST, zone: str = DEFAULT_ZONE, timeout: int = 30) -> dict[str, Any]:
    """Inspect Tesla T4 VRAM headroom, active GPU compute apps, lease state, and remote `agy`."""
    remote_py = r"""
import json, os, shutil, subprocess, time
from pathlib import Path

out = {
    "reachable": True,
    "hostname": os.uname().nodename,
    "gpu_name": None,
    "vram_total_mib": 0,
    "vram_used_mib": 0,
    "vram_free_mib": 0,
    "gpu_util_pct": 0,
    "compute_apps": [],
    "lease_free": True,
    "lease_holder": None,
    "agy_path": None,
    "agy_version": None,
    "disk_free_gib": 0.0,
}

p = subprocess.run(
    ["nvidia-smi", "--query-gpu=name,memory.total,memory.used,memory.free,utilization.gpu", "--format=csv,noheader,nounits"],
    capture_output=True, text=True, check=False,
)
if p.returncode == 0 and p.stdout.strip():
    parts = [x.strip() for x in p.stdout.strip().splitlines()[0].split(",")]
    if len(parts) >= 5:
        out["gpu_name"] = parts[0]
        out["vram_total_mib"] = int(float(parts[1]))
        out["vram_used_mib"] = int(float(parts[2]))
        out["vram_free_mib"] = int(float(parts[3]))
        out["gpu_util_pct"] = int(float(parts[4]))

p_apps = subprocess.run(
    ["nvidia-smi", "--query-compute-apps=pid,process_name,used_memory", "--format=csv,noheader,nounits"],
    capture_output=True, text=True, check=False,
)
if p_apps.returncode == 0 and p_apps.stdout.strip():
    for line in p_apps.stdout.strip().splitlines():
        cols = [c.strip() for c in line.split(",")]
        if len(cols) >= 3:
            out["compute_apps"].append({"pid": cols[0], "process": cols[1], "used_mib": cols[2]})

lease_file = Path("/mnt/disks/disk-socrateai-local-1/gpu_lease/t4.json")
if lease_file.exists():
    try:
        st = json.loads(lease_file.read_text(encoding="utf-8"))
        expired = time.time() > float(st.get("expires_at", 0))
        if not expired:
            out["lease_free"] = False
            out["lease_holder"] = st.get("holder")
    except (OSError, ValueError, json.JSONDecodeError):
        pass

env_path = f"{os.environ.get('HOME', '')}/.local/bin:/usr/local/bin:{os.environ.get('PATH', '')}"
agy = shutil.which("agy", path=env_path)
if agy:
    out["agy_path"] = agy
    pv = subprocess.run([agy, "--version"], capture_output=True, text=True, check=False)
    if pv.returncode == 0:
        out["agy_version"] = pv.stdout.strip()

disk = Path("/mnt/disks/disk-socrateai-local-1")
if disk.exists():
    st = os.statvfs(disk)
    out["disk_free_gib"] = round((st.f_bavail * st.f_frsize) / (1024 ** 3), 2)

print(json.dumps(out))
"""
    b64 = base64.b64encode(remote_py.encode("utf-8")).decode("ascii")
    cmd = _ssh_cmd(
        host,
        zone,
        f"python3 -c 'import base64; exec(base64.b64decode(\"{b64}\").decode())'",
    )
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_gcloud_env(),
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {
            "reachable": False,
            "host": host,
            "zone": zone,
            "error": str(exc),
            "duration_seconds": round(time.monotonic() - t0, 2),
        }

    elapsed = round(time.monotonic() - t0, 2)
    if proc.returncode != 0 or not proc.stdout.strip():
        return {
            "reachable": False,
            "host": host,
            "zone": zone,
            "returncode": proc.returncode,
            "error": (proc.stderr or proc.stdout).strip()[-500:],
            "duration_seconds": elapsed,
        }

    last_line = proc.stdout.strip().splitlines()[-1]
    try:
        payload = json.loads(last_line)
    except json.JSONDecodeError as exc:
        return {
            "reachable": False,
            "host": host,
            "zone": zone,
            "error": f"invalid probe json: {exc}",
            "raw_stdout": proc.stdout[-400:],
            "duration_seconds": elapsed,
        }
    payload["host"] = host
    payload["zone"] = zone
    payload["duration_seconds"] = elapsed
    return payload


def _sync_workspace_to_t4(local_dir: Path, host: str, zone: str, timeout: int = 120) -> tuple[bool, str]:
    """Stream clean source files (excluding target/.venv/parquet) to the T4 workspace."""
    if not local_dir.is_dir():
        return False, f"sync_dir does not exist: {local_dir}"
    remote_unpack = f"mkdir -p {shlex.quote(REMOTE_WORKSPACE)} && tar -xzf - -C {shlex.quote(REMOTE_WORKSPACE)}"
    ssh_cmd = _ssh_cmd(host, zone, remote_unpack)
    tar_cmd = [
        "tar",
        "-czf",
        "-",
        "--exclude=target",
        "--exclude=.venv",
        "--exclude=__pycache__",
        "--exclude=*.parquet",
        "--exclude=.git",
        "-C",
        str(local_dir),
        ".",
    ]
    try:
        tar_proc = subprocess.Popen(tar_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        assert tar_proc.stdout is not None
        ssh_proc = subprocess.run(
            ssh_cmd,
            stdin=tar_proc.stdout,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_gcloud_env(),
            check=False,
        )
        tar_proc.stdout.close()
        _, tar_err = tar_proc.communicate(timeout=15)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"sync failed: {exc}"

    if tar_proc.returncode != 0:
        return False, f"tar error: {tar_err.decode('utf-8', errors='replace')[-300:]}"
    if ssh_proc.returncode != 0:
        return False, f"remote unpack error: {ssh_proc.stderr[-300:]}"
    return True, "synced"


def dispatch_t4_agy(
    *,
    slice_id: str,
    prompt: str,
    model: str = "gemini-4-neon-xhigh",
    min_free_vram_mib: int = 4096,
    sync_dir: Path | None = None,
    schema_json: str | None = None,
    holder: str = "hlaya-moe-t4-agy",
    ttl_seconds: int = 1800,
    timeout_seconds: int = 600,
    host: str = DEFAULT_HOST,
    zone: str = DEFAULT_ZONE,
) -> dict[str, Any]:
    """Probe T4, acquire `gpu_lease`, and run a bounded remote `agy` session on the T4 VM."""
    t0 = time.monotonic()
    probe = probe_t4(host=host, zone=zone)
    if not probe.get("reachable"):
        res = {
            "ok": False,
            "skipped_reason": "t4_unreachable",
            "slice_id": slice_id,
            "probe": probe,
        }
        _append_telemetry({"ts_utc": _utc_now(), **res})
        return res

    if not probe.get("agy_path"):
        res = {
            "ok": False,
            "skipped_reason": "remote_agy_not_found",
            "slice_id": slice_id,
            "probe": probe,
        }
        _append_telemetry({"ts_utc": _utc_now(), **res})
        return res

    if not probe.get("lease_free"):
        res = {
            "ok": False,
            "skipped_reason": f"gpu_lease_held_by:{probe.get('lease_holder')}",
            "slice_id": slice_id,
            "probe": probe,
        }
        _append_telemetry({"ts_utc": _utc_now(), **res})
        return res

    free_vram = int(probe.get("vram_free_mib", 0))
    if free_vram < min_free_vram_mib:
        res = {
            "ok": False,
            "skipped_reason": f"insufficient_free_vram:{free_vram}MiB<{min_free_vram_mib}MiB",
            "slice_id": slice_id,
            "probe": probe,
        }
        _append_telemetry({"ts_utc": _utc_now(), **res})
        return res

    if sync_dir is not None:
        synced, sync_msg = _sync_workspace_to_t4(sync_dir, host=host, zone=zone)
        if not synced:
            res = {
                "ok": False,
                "skipped_reason": f"workspace_sync_failed:{sync_msg}",
                "slice_id": slice_id,
                "probe": probe,
            }
            _append_telemetry({"ts_utc": _utc_now(), **res})
            return res

    prompt_b64 = base64.b64encode(prompt.encode("utf-8")).decode("ascii")
    schema_b64 = base64.b64encode(schema_json.encode("utf-8")).decode("ascii") if schema_json else ""
    agy_bin = str(probe["agy_path"])

    remote_script = f"""
set -euo pipefail
LEASE_SCRIPT={shlex.quote(REMOTE_LEASE_SCRIPT)}
HOLDER={shlex.quote(holder)}
cleanup() {{
  if [ -f "$LEASE_SCRIPT" ]; then
    python3 "$LEASE_SCRIPT" release --holder "$HOLDER" >/dev/null 2>&1 || true
  fi
}}
trap cleanup EXIT

if [ -f "$LEASE_SCRIPT" ]; then
  python3 "$LEASE_SCRIPT" acquire --holder "$HOLDER" --purpose {shlex.quote(f"H-Laya-MoE T4 agy {slice_id}")} --ttl {int(ttl_seconds)} --pid $$ >/dev/null
fi

mkdir -p {shlex.quote(REMOTE_WORKSPACE)}
cd {shlex.quote(REMOTE_WORKSPACE)}
PROMPT_TEXT="$(python3 -c 'import base64; print(base64.b64decode("{prompt_b64}").decode("utf-8"), end="")')"
ARGS=(-p "$PROMPT_TEXT" --model {shlex.quote(model)} --mode auto --disable-slash-commands --output-format json --print-timeout {int(timeout_seconds)}s)
if [ -n "{schema_b64}" ]; then
  SCHEMA_TEXT="$(python3 -c 'import base64; print(base64.b64decode("{schema_b64}").decode("utf-8"), end="")')"
  ARGS+=(--json-schema "$SCHEMA_TEXT")
fi
{shlex.quote(agy_bin)} "${{ARGS[@]}}"
"""
    script_b64 = base64.b64encode(remote_script.encode("utf-8")).decode("ascii")
    cmd = _ssh_cmd(
        host,
        zone,
        f"bash -c \"$(echo {shlex.quote(script_b64)} | base64 -d)\"",
    )
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_seconds + 60,
            env=_gcloud_env(),
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        res = {
            "ok": False,
            "skipped_reason": f"t4_agy_timeout_or_error:{exc}",
            "slice_id": slice_id,
            "model": model,
            "duration_seconds": round(time.monotonic() - t0, 2),
        }
        _append_telemetry({"ts_utc": _utc_now(), **res})
        return res

    elapsed = round(time.monotonic() - t0, 2)
    parsed_output: Any = None
    if proc.stdout.strip():
        try:
            parsed_output = json.loads(proc.stdout.strip())
        except json.JSONDecodeError:
            parsed_output = proc.stdout.strip()[-2000:]

    res = {
        "ok": proc.returncode == 0,
        "slice_id": slice_id,
        "host": host,
        "zone": zone,
        "model": model,
        "vram_free_mib_at_dispatch": free_vram,
        "returncode": proc.returncode,
        "duration_seconds": elapsed,
        "agy_output": parsed_output,
        "stderr_tail": proc.stderr.strip()[-400:] if proc.stderr else "",
    }
    _append_telemetry(
        {
            "ts_utc": _utc_now(),
            "ok": res["ok"],
            "slice_id": slice_id,
            "host": host,
            "model": model,
            "vram_free_mib_at_dispatch": free_vram,
            "duration_seconds": elapsed,
            "returncode": proc.returncode,
        }
    )
    return res


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Lease-safe NVIDIA Tesla T4 remote `agy` session dispatcher.")
    p.add_argument("--host", default=DEFAULT_HOST)
    p.add_argument("--zone", default=DEFAULT_ZONE)
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("probe", help="Inspect T4 VRAM, lease state, and remote agy binary")
    sp.add_argument("--timeout", type=int, default=30)

    sd = sub.add_parser("dispatch", help="Acquire T4 gpu_lease and run a headless agy session on T4")
    sd.add_argument("--slice-id", required=True)
    sd.add_argument("--prompt", required=True)
    sd.add_argument("--model", default="gemini-4-neon-xhigh")
    sd.add_argument("--min-free-vram-mib", type=int, default=4096)
    sd.add_argument("--sync-dir", type=Path, default=None)
    sd.add_argument("--schema-json", default=None)
    sd.add_argument("--holder", default="hlaya-moe-t4-agy")
    sd.add_argument("--ttl", type=int, default=1800)
    sd.add_argument("--timeout", type=int, default=600)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "probe":
        print(json.dumps(probe_t4(host=args.host, zone=args.zone, timeout=args.timeout), indent=2))
        return 0
    if args.cmd == "dispatch":
        result = dispatch_t4_agy(
            slice_id=args.slice_id,
            prompt=args.prompt,
            model=args.model,
            min_free_vram_mib=args.min_free_vram_mib,
            sync_dir=args.sync_dir,
            schema_json=args.schema_json,
            holder=args.holder,
            ttl_seconds=args.ttl,
            timeout_seconds=args.timeout,
            host=args.host,
            zone=args.zone,
        )
        print(json.dumps(result, indent=2))
        return 0 if result.get("ok") else 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
