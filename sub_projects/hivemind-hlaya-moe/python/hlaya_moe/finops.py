"""Scale-to-Zero Cloud Run FinOps & Spot GPU Teardown Verifier (Spec Rule 01 & Sprint 4).

Enforces deterministic offline FinOps compliance without ever making external HTTP
calls, invoking remote SSH sessions, or spinning up live billable cloud GPUs:
1. Parses and audits ``deploy/cloud_run_coordinator.yaml`` to guarantee serverless
   scale-to-zero (``min_replicas == 0`` / ``autoscaling.knative.dev/minScale: "0"``),
   CPU throttling enabled while idle, zero attached coordinator GPUs, zero SSH/cloud
   spend escape directives, and strictly ``$0.00/hr`` idle burn.
2. Manages offline-simulated Spot GPU benchmark leases via ``SpotGpuLifecycleManager``
   with exception-safe automatic immediate teardown and fail-closed orphan detection
   asserting ``0`` orphan Spot GPU instances post-benchmark.
3. Verifies disk offload hygiene under ``/mnt/data/xdev-cache/autoevolve_offload/hlaya_moe``
   (``.cargo/config.toml`` ``target-dir`` and ``offline = true``) and emits a tamper-evident
   SHA-256 ``FinOpsAuditReceipt``.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import hmac
import json
import re
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from hlaya_moe.curation import (
    DEFAULT_CARGO_TARGET_DIR,
    DEFAULT_DATASET_DIR,
    OFFLOAD_ROOT,
    generate_uuidv7,
    repo_root_from_module,
)
from hlaya_moe.telemetry import DEFAULT_BENCHMARKS_DIR, compute_payload_sha256

FINOPS_RECEIPT_SCHEMA_VERSION: str = "1.0.0"

SPEC_REQUIRED_MIN_REPLICAS: int = 0
SPEC_REQUIRED_ORPHAN_GPUS: int = 0
SPEC_REQUIRED_IDLE_COST_USD_PER_HOUR: float = 0.0

DEFAULT_CLOUD_RUN_MANIFEST_RELPATH: Path = Path("deploy/cloud_run_coordinator.yaml")
DEFAULT_FINOPS_RECEIPT_PATH: Path = DEFAULT_BENCHMARKS_DIR / "finops_scale_to_zero_audit.json"

# Standard Cloud Run on-demand unit rates (USD/hour) used ONLY to quantify idle burn
# if a misconfigured manifest violates min_replicas == 0 or cpu-throttling.
_CLOUD_RUN_VCPU_USD_PER_HR: float = 0.0864
_CLOUD_RUN_MEM_GIB_USD_PER_HR: float = 0.009
_CLOUD_RUN_GPU_USD_PER_HR: float = 0.70

_FORBIDDEN_CLOUD_SPEND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ssh_invocation", re.compile(r"\b(?:gcloud\s+compute\s+ssh|ssh\s+-i|ssh\s+\S+@)", re.I)),
    ("live_t4_provision", re.compile(r"\bgcloud\s+compute\s+instances\s+create\b", re.I)),
    ("runpod_live_cli", re.compile(r"\brunpodctl\s+(?:create|start)\b", re.I)),
)


class FinOpsComplianceError(RuntimeError):
    """Raised when Cloud Run scale-to-zero, Spot teardown, or disk hygiene fails."""

    def __init__(self, reason: str, *, violations: Sequence[str] = ()) -> None:
        self.reason = reason
        self.violations = tuple(violations)
        super().__init__(reason)


class LiveCloudSpendForbiddenError(PermissionError):
    """Fail-closed guard blocking any non-offline or billable cloud GPU provisioning."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class ManifestParseError(ValueError):
    """Raised when a Cloud Run YAML manifest cannot be parsed cleanly."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def _strip_yaml_inline_comment(line: str) -> str:
    """Strip unquoted `# ...` inline comments from a single YAML line."""
    in_single = False
    in_double = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "\\" and in_double and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double and (i == 0 or line[i - 1].isspace()):
            return line[:i].rstrip()
        i += 1
    return line.rstrip()


def _parse_yaml_scalar(raw: str) -> Any:
    """Parse a YAML 1.2 scalar token into str, int, float, bool, or None."""
    val = raw.strip()
    if not val or val in ("null", "Null", "NULL", "~"):
        return None
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        inner = val[1:-1]
        return inner.replace('\\"', '"').replace("\\\\", "\\")
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1].replace("''", "'")
    if val in ("true", "True", "TRUE"):
        return True
    if val in ("false", "False", "FALSE"):
        return False
    if val == "[]":
        return []
    if val == "{}":
        return {}
    if re.fullmatch(r"[+-]?[0-9]+", val):
        return int(val)
    if re.fullmatch(r"[+-]?(?:[0-9]+\.[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", val):
        return float(val)
    return val


def _split_yaml_key_value(content: str) -> tuple[str, str] | None:
    """Split a `key: value` mapping entry respecting quoted keys."""
    in_single = False
    in_double = False
    for idx, ch in enumerate(content):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif (
            ch == ":"
            and not in_single
            and not in_double
            and (idx + 1 == len(content) or content[idx + 1].isspace())
        ):
            raw_key = content[:idx].strip()
            key = str(_parse_yaml_scalar(raw_key))
            rest = content[idx + 1 :].strip()
            return key, rest
    return None


def parse_yaml_stdlib(yaml_text: str) -> Any:
    """Pure-stdlib deterministic YAML parser supporting Knative / Cloud Run manifests."""
    lines: list[tuple[int, str]] = []
    for raw_line in yaml_text.splitlines():
        if "\t" in raw_line[: len(raw_line) - len(raw_line.lstrip(" \t"))]:
            raise ManifestParseError("Tabs are not allowed for YAML indentation")
        cleaned = _strip_yaml_inline_comment(raw_line)
        if not cleaned.strip() or cleaned.strip() in ("---", "..."):
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        lines.append((indent, cleaned.lstrip(" ")))

    if not lines:
        return {}

    def _parse_block(start_idx: int, min_indent: int) -> tuple[Any, int]:
        if start_idx >= len(lines):
            return {}, start_idx
        first_indent, first_text = lines[start_idx]
        if first_indent < min_indent:
            return {}, start_idx
        if first_text == "-" or first_text.startswith("- "):
            return _parse_sequence(start_idx, first_indent)
        return _parse_mapping(start_idx, first_indent)

    def _parse_sequence(start_idx: int, seq_indent: int) -> tuple[list[Any], int]:
        items: list[Any] = []
        idx = start_idx
        while idx < len(lines):
            indent, text = lines[idx]
            if indent < seq_indent:
                break
            if indent > seq_indent or not (text == "-" or text.startswith("- ")):
                break
            after_dash = text[1:].lstrip(" ")
            item_indent = indent + 2
            if not after_dash:
                child, idx = _parse_block(idx + 1, indent + 1)
                items.append(child)
                continue
            kv = _split_yaml_key_value(after_dash)
            if kv is not None:
                key, val_str = kv
                entry: dict[str, Any] = {}
                idx += 1
                if val_str:
                    entry[key] = _parse_yaml_scalar(val_str)
                elif idx < len(lines) and lines[idx][0] > item_indent:
                    child, idx = _parse_block(idx, item_indent + 1)
                    entry[key] = child
                else:
                    entry[key] = None
                if idx < len(lines) and lines[idx][0] >= item_indent:
                    extra, idx = _parse_mapping(idx, lines[idx][0])
                    entry.update(extra)
                items.append(entry)
            else:
                items.append(_parse_yaml_scalar(after_dash))
                idx += 1
        return items, idx

    def _parse_mapping(start_idx: int, map_indent: int) -> tuple[dict[str, Any], int]:
        mapping: dict[str, Any] = {}
        idx = start_idx
        while idx < len(lines):
            indent, text = lines[idx]
            if indent < map_indent:
                break
            if indent > map_indent:
                raise ManifestParseError(
                    f"Unexpected indentation at line content {text!r} (indent={indent})"
                )
            if text == "-" or text.startswith("- "):
                break
            kv = _split_yaml_key_value(text)
            if kv is None:
                raise ManifestParseError(f"Expected YAML key: value pair, got {text!r}")
            key, val_str = kv
            idx += 1
            if val_str:
                mapping[key] = _parse_yaml_scalar(val_str)
            elif idx < len(lines) and lines[idx][0] > map_indent:
                child, idx = _parse_block(idx, map_indent + 1)
                mapping[key] = child
            elif idx < len(lines) and lines[idx][0] == map_indent and (
                lines[idx][1] == "-" or lines[idx][1].startswith("- ")
            ):
                child, idx = _parse_sequence(idx, map_indent)
                mapping[key] = child
            else:
                mapping[key] = None
        return mapping, idx

    parsed, _ = _parse_block(0, 0)
    return parsed


def parse_cloud_run_yaml_text(yaml_text: str) -> dict[str, Any]:
    """Parse Cloud Run YAML via PyYAML when installed, falling back to ``parse_yaml_stdlib``."""
    parsed: Any
    try:
        import yaml

        parsed = yaml.safe_load(yaml_text)
    except ImportError:
        parsed = parse_yaml_stdlib(yaml_text)
    except Exception as exc:
        raise ManifestParseError(f"Failed to parse Cloud Run YAML manifest: {exc}") from exc

    if not isinstance(parsed, dict):
        raise ManifestParseError(
            f"Cloud Run manifest must decode to a YAML mapping, got {type(parsed).__name__}"
        )
    return parsed


def _parse_int_field(value: Any, field_name: str) -> int:
    if isinstance(value, bool):
        raise ManifestParseError(f"Field '{field_name}' must be an integer, got bool {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]+", value.strip()):
        return int(value.strip())
    raise ManifestParseError(f"Field '{field_name}' must be an integer, got {value!r}")


def _parse_cpu_cores(raw: Any) -> float:
    text = str(raw).strip()
    if text.endswith("m"):
        return float(text[:-1]) / 1000.0
    return float(text)


def _parse_memory_gib(raw: Any) -> float:
    text = str(raw).strip()
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*(Ki|Mi|Gi|Ti|K|M|G|T)?", text)
    if not match:
        return 0.0
    num = float(match.group(1))
    unit = match.group(2) or ""
    scale = {
        "": 1.0 / (1024.0**3),
        "Ki": 1.0 / (1024.0**2),
        "Mi": 1.0 / 1024.0,
        "Gi": 1.0,
        "Ti": 1024.0,
        "K": 1e3 / (1024.0**3),
        "M": 1e6 / (1024.0**3),
        "G": 1e9 / (1024.0**3),
        "T": 1e12 / (1024.0**3),
    }
    return num * scale.get(unit, 0.0)


@dataclass(frozen=True, slots=True)
class CloudRunScaleToZeroReport:
    """FinOps scale-to-zero verification report for ``deploy/cloud_run_coordinator.yaml``."""

    manifest_path: str
    manifest_sha256: str
    api_version: str
    kind: str
    service_name: str
    min_replicas: int
    max_replicas: int
    cpu_throttling_enabled: bool
    coordinator_gpu_count: int
    coordinator_cpu_cores: float
    coordinator_memory_gib: float
    estimated_idle_cost_usd_per_hour: float
    violations: tuple[str, ...]
    passed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "manifest_path": self.manifest_path,
            "manifest_sha256": self.manifest_sha256,
            "api_version": self.api_version,
            "kind": self.kind,
            "service_name": self.service_name,
            "min_replicas": self.min_replicas,
            "max_replicas": self.max_replicas,
            "cpu_throttling_enabled": self.cpu_throttling_enabled,
            "coordinator_gpu_count": self.coordinator_gpu_count,
            "coordinator_cpu_cores": round(self.coordinator_cpu_cores, 4),
            "coordinator_memory_gib": round(self.coordinator_memory_gib, 4),
            "estimated_idle_cost_usd_per_hour": round(self.estimated_idle_cost_usd_per_hour, 6),
            "violations": list(self.violations),
            "passed": self.passed,
        }


def verify_cloud_run_manifest_text(
    yaml_text: str,
    *,
    source_name: str = "<memory>",
) -> CloudRunScaleToZeroReport:
    """Audit raw Cloud Run Service YAML enforcing ``min_replicas == 0`` and ``$0`` idle cost."""
    manifest_sha256 = hashlib.sha256(yaml_text.encode("utf-8")).hexdigest()
    doc = parse_cloud_run_yaml_text(yaml_text)
    violations: list[str] = []

    api_version = str(doc.get("apiVersion", ""))
    kind = str(doc.get("kind", ""))
    metadata = doc.get("metadata") if isinstance(doc.get("metadata"), Mapping) else {}
    service_name = str(metadata.get("name", ""))
    spec = doc.get("spec") if isinstance(doc.get("spec"), Mapping) else {}
    template = spec.get("template") if isinstance(spec.get("template"), Mapping) else {}
    tmpl_meta = template.get("metadata") if isinstance(template.get("metadata"), Mapping) else {}
    tmpl_spec = template.get("spec") if isinstance(template.get("spec"), Mapping) else {}

    if api_version != "serving.knative.dev/v1":
        violations.append(
            f"Unsupported Cloud Run apiVersion {api_version!r}; expected 'serving.knative.dev/v1'"
        )
    if kind != "Service":
        violations.append(f"Unsupported Cloud Run kind {kind!r}; expected 'Service'")
    if not service_name:
        violations.append("Missing metadata.name in Cloud Run coordinator manifest")

    top_ann = (
        metadata.get("annotations") if isinstance(metadata.get("annotations"), Mapping) else {}
    )
    tmpl_ann = (
        tmpl_meta.get("annotations") if isinstance(tmpl_meta.get("annotations"), Mapping) else {}
    )

    # Collect every explicit replica/scale floor declared anywhere in the manifest.
    min_candidates: list[tuple[str, int]] = []
    if "autoscaling.knative.dev/minScale" in tmpl_ann:
        min_candidates.append(
            (
                "spec.template.metadata.annotations['autoscaling.knative.dev/minScale']",
                _parse_int_field(
                    tmpl_ann["autoscaling.knative.dev/minScale"],
                    "autoscaling.knative.dev/minScale",
                ),
            )
        )
    else:
        violations.append(
            "Missing mandatory "
            "spec.template.metadata.annotations['autoscaling.knative.dev/minScale']"
        )

    if "autoscaling.knative.dev/minScale" in top_ann:
        min_candidates.append(
            (
                "metadata.annotations['autoscaling.knative.dev/minScale']",
                _parse_int_field(
                    top_ann["autoscaling.knative.dev/minScale"],
                    "metadata.annotations.minScale",
                ),
            )
        )
    if "hlaya.hivemind.ai/min-replicas" in tmpl_ann:
        min_candidates.append(
            (
                "spec.template.metadata.annotations['hlaya.hivemind.ai/min-replicas']",
                _parse_int_field(
                    tmpl_ann["hlaya.hivemind.ai/min-replicas"],
                    "hlaya.hivemind.ai/min-replicas",
                ),
            )
        )
    if "hlaya.hivemind.ai/min-replicas" in top_ann:
        min_candidates.append(
            (
                "metadata.annotations['hlaya.hivemind.ai/min-replicas']",
                _parse_int_field(
                    top_ann["hlaya.hivemind.ai/min-replicas"],
                    "metadata.hlaya.hivemind.ai/min-replicas",
                ),
            )
        )
    if "minReplicas" in spec:
        min_candidates.append(
            ("spec.minReplicas", _parse_int_field(spec["minReplicas"], "spec.minReplicas"))
        )
    scaling_block = tmpl_spec.get("scaling")
    if isinstance(scaling_block, Mapping) and "minInstanceCount" in scaling_block:
        min_candidates.append(
            (
                "spec.template.spec.scaling.minInstanceCount",
                _parse_int_field(
                    scaling_block["minInstanceCount"],
                    "scaling.minInstanceCount",
                ),
            )
        )

    # Check container env overrides, GPUs, CPU/memory, and forbidden SSH/cloud commands.
    containers_raw = tmpl_spec.get("containers")
    containers: list[Mapping[str, Any]] = (
        [c for c in containers_raw if isinstance(c, Mapping)]
        if isinstance(containers_raw, list)
        else []
    )
    if not containers:
        violations.append("Cloud Run manifest must declare at least one coordinator container")

    total_gpu_count = 0
    total_cpu_cores = 0.0
    total_mem_gib = 0.0
    for idx, container in enumerate(containers):
        env_list = container.get("env")
        if isinstance(env_list, list):
            for entry in env_list:
                if not isinstance(entry, Mapping):
                    continue
                env_name = str(entry.get("name", ""))
                env_val = entry.get("value")
                if env_name == "HLAYA_MIN_REPLICAS" and env_val is not None:
                    min_candidates.append(
                        (
                            f"containers[{idx}].env.HLAYA_MIN_REPLICAS",
                            _parse_int_field(env_val, "HLAYA_MIN_REPLICAS"),
                        )
                    )
                if env_name == "HLAYA_MAX_ORPHAN_GPUS" and env_val is not None:
                    max_orphans = _parse_int_field(env_val, "HLAYA_MAX_ORPHAN_GPUS")
                    if max_orphans != SPEC_REQUIRED_ORPHAN_GPUS:
                        violations.append(
                            f"HLAYA_MAX_ORPHAN_GPUS must be 0, got {max_orphans}"
                        )

        res = container.get("resources")
        limits = res.get("limits") if isinstance(res, Mapping) else None
        if isinstance(limits, Mapping):
            if "cpu" in limits:
                total_cpu_cores += _parse_cpu_cores(limits["cpu"])
            if "memory" in limits:
                total_mem_gib += _parse_memory_gib(limits["memory"])
            for gpu_key in ("nvidia.com/gpu", "amd.com/gpu"):
                if gpu_key in limits:
                    gpu_qty = _parse_int_field(limits[gpu_key], gpu_key)
                    total_gpu_count += max(0, gpu_qty)

        # Scan container command/args/env values for forbidden live SSH / billable cloud directives.
        inspect_blobs: list[str] = []
        for field_key in ("command", "args"):
            field_val = container.get(field_key)
            if isinstance(field_val, list):
                inspect_blobs.append(" ".join(str(x) for x in field_val))
        if isinstance(env_list, list):
            for entry in env_list:
                if isinstance(entry, Mapping) and entry.get("value") is not None:
                    inspect_blobs.append(str(entry["value"]))
        joined_blob = "\n".join(inspect_blobs)
        for rule_name, pattern in _FORBIDDEN_CLOUD_SPEND_PATTERNS:
            if pattern.search(joined_blob):
                violations.append(
                    f"Forbidden live cloud spend/SSH pattern ({rule_name}) in container[{idx}]"
                )

    if total_gpu_count > 0:
        violations.append(
            f"Serverless coordinator must attach 0 always-on GPUs (found {total_gpu_count})"
        )

    if min_candidates:
        resolved_min_replicas = max(val for _, val in min_candidates)
        for src_label, val in min_candidates:
            if val != SPEC_REQUIRED_MIN_REPLICAS:
                violations.append(
                    f"Scale-to-zero violation: {src_label} = {val} (required: 0)"
                )
    else:
        resolved_min_replicas = -1

    max_replicas = 0
    if "autoscaling.knative.dev/maxScale" in tmpl_ann:
        max_replicas = _parse_int_field(
            tmpl_ann["autoscaling.knative.dev/maxScale"],
            "autoscaling.knative.dev/maxScale",
        )
        if max_replicas <= 0:
            violations.append(f"autoscaling.knative.dev/maxScale must be >= 1, got {max_replicas}")
    else:
        violations.append(
            "Missing spec.template.metadata.annotations['autoscaling.knative.dev/maxScale']"
        )

    cpu_throttling_raw = tmpl_ann.get("run.googleapis.com/cpu-throttling", "true")
    cpu_throttling_enabled = str(cpu_throttling_raw).strip().lower() == "true"
    if not cpu_throttling_enabled:
        violations.append(
            "run.googleapis.com/cpu-throttling must be 'true' to guarantee $0 idle billing"
        )

    # Estimate idle burn: $0.00/hr iff min_replicas == 0, 0 GPUs, and cpu-throttling=true.
    effective_idle_instances = max(0, resolved_min_replicas)
    if effective_idle_instances == 0 and total_gpu_count == 0 and cpu_throttling_enabled:
        idle_cost_usd_per_hr = 0.0
    else:
        billed_instances = max(1, effective_idle_instances)
        idle_cost_usd_per_hr = billed_instances * (
            total_cpu_cores * _CLOUD_RUN_VCPU_USD_PER_HR
            + total_mem_gib * _CLOUD_RUN_MEM_GIB_USD_PER_HR
            + total_gpu_count * _CLOUD_RUN_GPU_USD_PER_HR
        )
        if idle_cost_usd_per_hr <= 0.0:
            idle_cost_usd_per_hr = _CLOUD_RUN_VCPU_USD_PER_HR

    if idle_cost_usd_per_hr > SPEC_REQUIRED_IDLE_COST_USD_PER_HOUR:
        violations.append(
            f"Non-zero idle cost detected: ${idle_cost_usd_per_hr:.4f}/hr > $0.00/hr"
        )

    return CloudRunScaleToZeroReport(
        manifest_path=source_name,
        manifest_sha256=manifest_sha256,
        api_version=api_version,
        kind=kind,
        service_name=service_name,
        min_replicas=resolved_min_replicas,
        max_replicas=max_replicas,
        cpu_throttling_enabled=cpu_throttling_enabled,
        coordinator_gpu_count=total_gpu_count,
        coordinator_cpu_cores=total_cpu_cores,
        coordinator_memory_gib=total_mem_gib,
        estimated_idle_cost_usd_per_hour=idle_cost_usd_per_hr,
        violations=tuple(violations),
        passed=len(violations) == 0,
    )


def verify_cloud_run_manifest(
    manifest_path: Path | None = None,
) -> CloudRunScaleToZeroReport:
    """Read and verify ``deploy/cloud_run_coordinator.yaml`` for scale-to-zero FinOps compliance."""
    path = (
        manifest_path
        if manifest_path is not None
        else repo_root_from_module() / DEFAULT_CLOUD_RUN_MANIFEST_RELPATH
    )
    if not path.is_file():
        raise FileNotFoundError(f"Cloud Run coordinator manifest not found: {path}")
    yaml_text = path.read_text(encoding="utf-8")
    return verify_cloud_run_manifest_text(yaml_text, source_name=str(path))


class SpotInstanceState(StrEnum):
    """Lifecycle states of a Spot GPU benchmark worker lease."""

    PROVISIONED = "provisioned"
    ACTIVE = "active"
    DRAINING = "draining"
    TERMINATED = "terminated"
    ORPHANED = "orphaned"


@dataclass(frozen=True, slots=True)
class SpotGpuLease:
    """Immutable snapshot of an offline-simulated Spot GPU lease."""

    instance_id: str
    gpu_type: str
    zone: str
    hourly_spot_rate_usd: float
    workload_tag: str
    lease_ttl_seconds: int
    allocated_at_utc: str
    terminated_at_utc: str | None
    state: SpotInstanceState
    offline_simulated: bool = True

    @property
    def is_terminated(self) -> bool:
        return self.state is SpotInstanceState.TERMINATED

    def to_dict(self) -> dict[str, Any]:
        return {
            "instance_id": self.instance_id,
            "gpu_type": self.gpu_type,
            "zone": self.zone,
            "hourly_spot_rate_usd": round(self.hourly_spot_rate_usd, 4),
            "workload_tag": self.workload_tag,
            "lease_ttl_seconds": self.lease_ttl_seconds,
            "allocated_at_utc": self.allocated_at_utc,
            "terminated_at_utc": self.terminated_at_utc,
            "state": self.state.value,
            "offline_simulated": self.offline_simulated,
        }


@dataclass(frozen=True, slots=True)
class SpotTeardownReport:
    """Cryptographically attested post-benchmark Spot GPU teardown audit report."""

    workload_id: str
    provisioned_count: int
    terminated_count: int
    orphan_gpu_count: int
    active_instance_ids: tuple[str, ...]
    orphan_instance_ids: tuple[str, ...]
    teardown_latency_ms: float
    post_teardown_hourly_burn_usd: float
    offline_mode_enforced: bool
    passed: bool
    errors: tuple[str, ...]
    audit_sha256: str

    def unsigned_payload(self) -> dict[str, Any]:
        return {
            "workload_id": self.workload_id,
            "provisioned_count": self.provisioned_count,
            "terminated_count": self.terminated_count,
            "orphan_gpu_count": self.orphan_gpu_count,
            "active_instance_ids": list(self.active_instance_ids),
            "orphan_instance_ids": list(self.orphan_instance_ids),
            "teardown_latency_ms": round(self.teardown_latency_ms, 6),
            "post_teardown_hourly_burn_usd": round(self.post_teardown_hourly_burn_usd, 6),
            "offline_mode_enforced": self.offline_mode_enforced,
            "passed": self.passed,
            "errors": list(self.errors),
        }

    def verify_integrity(self) -> bool:
        expected = compute_payload_sha256(self.unsigned_payload())
        return hmac.compare_digest(self.audit_sha256, expected)

    def to_dict(self) -> dict[str, Any]:
        data = self.unsigned_payload()
        data["audit_sha256"] = self.audit_sha256
        return data


class SpotGpuLifecycleManager:
    """Offline Spot GPU lifecycle & fail-closed automatic teardown verifier.

    Guarantees:
    - Strictly offline simulation (``offline_simulated=True``); live cloud API
      provisioning or remote SSH is blocked fail-closed with ``LiveCloudSpendForbiddenError``.
    - ``spot_benchmark_session(...)`` always executes immediate teardown in ``finally:``
      even if the wrapped benchmark raises an exception.
    - ``verify_zero_orphans()`` flags any non-terminated lease as an orphan GPU instance
      with non-zero post-teardown hourly burn.
    """

    def __init__(self, *, workload_id: str | None = None) -> None:
        self.workload_id = workload_id or f"wf4-{generate_uuidv7()[:8]}"
        self._leases: dict[str, SpotGpuLease] = {}
        self._lease_counter: int = 0
        self._teardown_latency_ms: float = 0.0
        self.last_teardown_report: SpotTeardownReport | None = None

    @staticmethod
    def _utc_now_iso() -> str:
        return dt.datetime.now(tz=dt.UTC).isoformat()

    def provision_offline_lease(
        self,
        *,
        gpu_type: str = "l4-spot-offline-sim",
        zone: str = "europe-west1-b",
        hourly_spot_rate_usd: float = 0.24,
        lease_ttl_seconds: int = 900,
        workload_tag: str | None = None,
        offline_simulated: bool = True,
    ) -> SpotGpuLease:
        """Provision a tracked offline-simulated Spot GPU lease (blocks live cloud spend)."""
        if not offline_simulated:
            raise LiveCloudSpendForbiddenError(
                "Live cloud Spot GPU provisioning is strictly forbidden by Rule 01; "
                "offline_simulated=True is mandatory."
            )
        if hourly_spot_rate_usd < 0.0:
            raise ValueError(f"hourly_spot_rate_usd must be >= 0, got {hourly_spot_rate_usd}")
        if lease_ttl_seconds <= 0:
            raise ValueError(f"lease_ttl_seconds must be positive, got {lease_ttl_seconds}")

        self._lease_counter += 1
        uid_tail = generate_uuidv7().split("-")[-1]
        instance_id = f"spot-{self._lease_counter:04d}-{uid_tail}"
        lease = SpotGpuLease(
            instance_id=instance_id,
            gpu_type=gpu_type,
            zone=zone,
            hourly_spot_rate_usd=float(hourly_spot_rate_usd),
            workload_tag=workload_tag or self.workload_id,
            lease_ttl_seconds=int(lease_ttl_seconds),
            allocated_at_utc=self._utc_now_iso(),
            terminated_at_utc=None,
            state=SpotInstanceState.PROVISIONED,
            offline_simulated=True,
        )
        self._leases[instance_id] = lease
        return lease

    def mark_active(self, instance_id: str) -> SpotGpuLease:
        lease = self._leases[instance_id]
        if lease.is_terminated:
            raise FinOpsComplianceError(f"Cannot activate already-terminated lease {instance_id}")
        updated = SpotGpuLease(
            instance_id=lease.instance_id,
            gpu_type=lease.gpu_type,
            zone=lease.zone,
            hourly_spot_rate_usd=lease.hourly_spot_rate_usd,
            workload_tag=lease.workload_tag,
            lease_ttl_seconds=lease.lease_ttl_seconds,
            allocated_at_utc=lease.allocated_at_utc,
            terminated_at_utc=None,
            state=SpotInstanceState.ACTIVE,
            offline_simulated=lease.offline_simulated,
        )
        self._leases[instance_id] = updated
        return updated

    def mark_orphaned(self, instance_id: str) -> SpotGpuLease:
        """Mark an uncleaned lease as ORPHANED (used for fail-closed orphan detection tests)."""
        lease = self._leases[instance_id]
        if lease.is_terminated:
            raise FinOpsComplianceError(f"Cannot mark terminated lease {instance_id} as orphaned")
        updated = SpotGpuLease(
            instance_id=lease.instance_id,
            gpu_type=lease.gpu_type,
            zone=lease.zone,
            hourly_spot_rate_usd=lease.hourly_spot_rate_usd,
            workload_tag=lease.workload_tag,
            lease_ttl_seconds=lease.lease_ttl_seconds,
            allocated_at_utc=lease.allocated_at_utc,
            terminated_at_utc=None,
            state=SpotInstanceState.ORPHANED,
            offline_simulated=lease.offline_simulated,
        )
        self._leases[instance_id] = updated
        return updated

    def terminate_lease(self, instance_id: str) -> SpotGpuLease:
        lease = self._leases[instance_id]
        if lease.is_terminated:
            return lease
        updated = SpotGpuLease(
            instance_id=lease.instance_id,
            gpu_type=lease.gpu_type,
            zone=lease.zone,
            hourly_spot_rate_usd=lease.hourly_spot_rate_usd,
            workload_tag=lease.workload_tag,
            lease_ttl_seconds=lease.lease_ttl_seconds,
            allocated_at_utc=lease.allocated_at_utc,
            terminated_at_utc=self._utc_now_iso(),
            state=SpotInstanceState.TERMINATED,
            offline_simulated=lease.offline_simulated,
        )
        self._leases[instance_id] = updated
        return updated

    def teardown_all(self) -> int:
        """Immediately terminate all non-terminated Spot leases and record teardown latency."""
        t0 = time.perf_counter_ns()
        terminated = 0
        for instance_id, lease in list(self._leases.items()):
            if not lease.is_terminated:
                self.terminate_lease(instance_id)
                terminated += 1
        self._teardown_latency_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        return terminated

    def force_reap_orphans(self) -> tuple[str, ...]:
        """Reap all non-terminated leases and return their terminated instance IDs."""
        t0 = time.perf_counter_ns()
        reaped: list[str] = []
        for instance_id, lease in list(self._leases.items()):
            if not lease.is_terminated:
                self.terminate_lease(instance_id)
                reaped.append(instance_id)
        self._teardown_latency_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        return tuple(reaped)

    def list_leases(self) -> tuple[SpotGpuLease, ...]:
        return tuple(self._leases.values())

    def verify_zero_orphans(self) -> SpotTeardownReport:
        """Verify 0 active/orphan Spot GPU leases and $0.00/hr post-teardown burn."""
        leases = list(self._leases.values())
        terminated_count = sum(1 for lease in leases if lease.is_terminated)
        non_terminated = [lease for lease in leases if not lease.is_terminated]
        active_ids = tuple(
            lease.instance_id
            for lease in non_terminated
            if lease.state in (SpotInstanceState.PROVISIONED, SpotInstanceState.ACTIVE)
        )
        orphan_ids = tuple(lease.instance_id for lease in non_terminated)
        orphan_count = len(orphan_ids)
        post_burn = sum(lease.hourly_spot_rate_usd for lease in non_terminated)
        offline_enforced = all(lease.offline_simulated for lease in leases)

        errors: list[str] = []
        if orphan_count != SPEC_REQUIRED_ORPHAN_GPUS:
            errors.append(
                f"Detected {orphan_count} orphan Spot GPU instance(s): {', '.join(orphan_ids)}"
            )
        if post_burn > 0.0:
            errors.append(f"Non-zero post-teardown Spot burn rate: ${post_burn:.4f}/hr")
        if not offline_enforced:
            errors.append("Detected non-offline Spot lease violating zero-live-spend policy")

        passed = len(errors) == 0
        unsigned = {
            "workload_id": self.workload_id,
            "provisioned_count": len(leases),
            "terminated_count": terminated_count,
            "orphan_gpu_count": orphan_count,
            "active_instance_ids": list(active_ids),
            "orphan_instance_ids": list(orphan_ids),
            "teardown_latency_ms": round(self._teardown_latency_ms, 6),
            "post_teardown_hourly_burn_usd": round(post_burn, 6),
            "offline_mode_enforced": offline_enforced,
            "passed": passed,
            "errors": errors,
        }
        report = SpotTeardownReport(
            workload_id=self.workload_id,
            provisioned_count=len(leases),
            terminated_count=terminated_count,
            orphan_gpu_count=orphan_count,
            active_instance_ids=active_ids,
            orphan_instance_ids=orphan_ids,
            teardown_latency_ms=self._teardown_latency_ms,
            post_teardown_hourly_burn_usd=post_burn,
            offline_mode_enforced=offline_enforced,
            passed=passed,
            errors=tuple(errors),
            audit_sha256=compute_payload_sha256(unsigned),
        )
        self.last_teardown_report = report
        return report

    @contextlib.contextmanager
    def spot_benchmark_session(
        self,
        *,
        gpu_count: int = 1,
        gpu_type: str = "l4-spot-offline-sim",
        zone: str = "europe-west1-b",
        hourly_spot_rate_usd: float = 0.24,
        lease_ttl_seconds: int = 900,
    ) -> Iterator[tuple[SpotGpuLease, ...]]:
        """Run a benchmark block under tracked offline Spot leases with guaranteed teardown."""
        if gpu_count < 0:
            raise ValueError(f"gpu_count must be >= 0, got {gpu_count}")
        active_leases: list[SpotGpuLease] = []
        try:
            for _ in range(gpu_count):
                lease = self.provision_offline_lease(
                    gpu_type=gpu_type,
                    zone=zone,
                    hourly_spot_rate_usd=hourly_spot_rate_usd,
                    lease_ttl_seconds=lease_ttl_seconds,
                    offline_simulated=True,
                )
                active_leases.append(self.mark_active(lease.instance_id))
            yield tuple(active_leases)
        finally:
            self.teardown_all()
            self.verify_zero_orphans()


@dataclass(frozen=True, slots=True)
class StorageHygieneReport:
    """Offload-root disk hygiene check matching Rule 01 Section 4."""

    offload_root: str
    cargo_config_path: str
    cargo_target_dir: str
    cargo_offline_enabled: bool
    datasets_under_offload: bool
    benchmarks_under_offload: bool
    violations: tuple[str, ...]
    passed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "offload_root": self.offload_root,
            "cargo_config_path": self.cargo_config_path,
            "cargo_target_dir": self.cargo_target_dir,
            "cargo_offline_enabled": self.cargo_offline_enabled,
            "datasets_under_offload": self.datasets_under_offload,
            "benchmarks_under_offload": self.benchmarks_under_offload,
            "violations": list(self.violations),
            "passed": self.passed,
        }


def verify_storage_hygiene(
    *,
    repo_root: Path | None = None,
    offload_root: Path = OFFLOAD_ROOT,
    datasets_dir: Path = DEFAULT_DATASET_DIR,
    benchmarks_dir: Path = DEFAULT_BENCHMARKS_DIR,
) -> StorageHygieneReport:
    """Verify Cargo target-dir, offline=true, datasets, and benchmarks stay under offload root."""
    root = repo_root if repo_root is not None else repo_root_from_module()
    cargo_cfg_path = root / ".cargo" / "config.toml"
    violations: list[str] = []

    cargo_target_dir = ""
    cargo_offline = False
    if cargo_cfg_path.is_file():
        cfg_text = cargo_cfg_path.read_text(encoding="utf-8")
        target_match = re.search(r'^\s*target-dir\s*=\s*"([^"]+)"', cfg_text, re.MULTILINE)
        if target_match:
            cargo_target_dir = target_match.group(1)
        else:
            violations.append(".cargo/config.toml is missing build.target-dir setting")
        cargo_offline = bool(
            re.search(r"^\s*offline\s*=\s*true\b", cfg_text, re.MULTILINE)
        )
        if not cargo_offline:
            violations.append(".cargo/config.toml must enforce [net] offline = true")
    else:
        violations.append(f"Missing Cargo config at {cargo_cfg_path}")

    offload_resolved = offload_root.resolve()
    expected_cargo_target = (offload_resolved / "cargo_target").resolve()
    if cargo_target_dir:
        actual_target = Path(cargo_target_dir).resolve()
        if actual_target != expected_cargo_target and not str(actual_target).startswith(
            str(offload_resolved)
        ):
            violations.append(
                f"Cargo target-dir {cargo_target_dir!r} does not point under {offload_resolved}"
            )
    else:
        cargo_target_dir = str(DEFAULT_CARGO_TARGET_DIR)

    datasets_ok = str(datasets_dir.resolve()).startswith(str(offload_resolved))
    benchmarks_ok = str(benchmarks_dir.resolve()).startswith(str(offload_resolved))
    if not datasets_ok:
        violations.append(
            f"Dataset directory {datasets_dir} is outside offload root {offload_root}"
        )
    if not benchmarks_ok:
        violations.append(
            f"Benchmarks directory {benchmarks_dir} is outside offload root {offload_root}"
        )

    return StorageHygieneReport(
        offload_root=str(offload_root),
        cargo_config_path=str(cargo_cfg_path),
        cargo_target_dir=cargo_target_dir,
        cargo_offline_enabled=cargo_offline,
        datasets_under_offload=datasets_ok,
        benchmarks_under_offload=benchmarks_ok,
        violations=tuple(violations),
        passed=len(violations) == 0,
    )


@dataclass(frozen=True, slots=True)
class FinOpsAuditReceipt:
    """Tamper-evident SHA-256 FinOps & Scale-to-Zero compliance receipt."""

    schema_version: str
    receipt_id: str
    timestamp_utc: str
    cloud_run: CloudRunScaleToZeroReport
    spot_teardown: SpotTeardownReport
    storage_hygiene: StorageHygieneReport
    min_replicas: int
    orphan_gpu_count: int
    estimated_idle_cost_usd_per_hour: float
    passed: bool
    violations: tuple[str, ...]
    payload_sha256: str

    def unsigned_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "timestamp_utc": self.timestamp_utc,
            "cloud_run": self.cloud_run.to_dict(),
            "spot_teardown": self.spot_teardown.to_dict(),
            "storage_hygiene": self.storage_hygiene.to_dict(),
            "min_replicas": self.min_replicas,
            "orphan_gpu_count": self.orphan_gpu_count,
            "estimated_idle_cost_usd_per_hour": round(self.estimated_idle_cost_usd_per_hour, 6),
            "passed": self.passed,
            "violations": list(self.violations),
        }

    def verify_integrity(self) -> bool:
        if not self.spot_teardown.verify_integrity():
            return False
        expected = compute_payload_sha256(self.unsigned_payload())
        return hmac.compare_digest(self.payload_sha256, expected)

    def to_dict(self) -> dict[str, Any]:
        data = self.unsigned_payload()
        data["payload_sha256"] = self.payload_sha256
        return data

    def write_json(self, output_path: Path) -> Path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return output_path


def run_finops_audit(
    *,
    manifest_path: Path | None = None,
    spot_manager: SpotGpuLifecycleManager | None = None,
    repo_root: Path | None = None,
    offload_root: Path = OFFLOAD_ROOT,
    datasets_dir: Path = DEFAULT_DATASET_DIR,
    benchmarks_dir: Path = DEFAULT_BENCHMARKS_DIR,
    output_path: Path | None = None,
) -> FinOpsAuditReceipt:
    """Execute full offline FinOps verification (Cloud Run + Spot teardown + offload hygiene)."""
    cloud_run = verify_cloud_run_manifest(manifest_path)

    if spot_manager is not None:
        spot_report = spot_manager.verify_zero_orphans()
    else:
        mgr = SpotGpuLifecycleManager(workload_id="finops-standalone-audit")
        with mgr.spot_benchmark_session(gpu_count=1):
            active = mgr.list_leases()
            assert len(active) == 1
        assert mgr.last_teardown_report is not None
        spot_report = mgr.last_teardown_report

    storage = verify_storage_hygiene(
        repo_root=repo_root,
        offload_root=offload_root,
        datasets_dir=datasets_dir,
        benchmarks_dir=benchmarks_dir,
    )

    all_violations = (
        *cloud_run.violations,
        *spot_report.errors,
        *storage.violations,
    )
    idle_cost = (
        cloud_run.estimated_idle_cost_usd_per_hour + spot_report.post_teardown_hourly_burn_usd
    )
    passed = (
        cloud_run.passed
        and spot_report.passed
        and storage.passed
        and cloud_run.min_replicas == SPEC_REQUIRED_MIN_REPLICAS
        and spot_report.orphan_gpu_count == SPEC_REQUIRED_ORPHAN_GPUS
        and idle_cost == SPEC_REQUIRED_IDLE_COST_USD_PER_HOUR
    )

    receipt_id = generate_uuidv7()
    timestamp_utc = dt.datetime.now(tz=dt.UTC).isoformat()
    unsigned = {
        "schema_version": FINOPS_RECEIPT_SCHEMA_VERSION,
        "receipt_id": receipt_id,
        "timestamp_utc": timestamp_utc,
        "cloud_run": cloud_run.to_dict(),
        "spot_teardown": spot_report.to_dict(),
        "storage_hygiene": storage.to_dict(),
        "min_replicas": cloud_run.min_replicas,
        "orphan_gpu_count": spot_report.orphan_gpu_count,
        "estimated_idle_cost_usd_per_hour": round(idle_cost, 6),
        "passed": passed,
        "violations": list(all_violations),
    }
    receipt = FinOpsAuditReceipt(
        schema_version=FINOPS_RECEIPT_SCHEMA_VERSION,
        receipt_id=receipt_id,
        timestamp_utc=timestamp_utc,
        cloud_run=cloud_run,
        spot_teardown=spot_report,
        storage_hygiene=storage,
        min_replicas=cloud_run.min_replicas,
        orphan_gpu_count=spot_report.orphan_gpu_count,
        estimated_idle_cost_usd_per_hour=idle_cost,
        passed=passed,
        violations=all_violations,
        payload_sha256=compute_payload_sha256(unsigned),
    )
    if output_path is not None:
        receipt.write_json(output_path)
    return receipt


def assert_finops_compliant(receipt: FinOpsAuditReceipt) -> None:
    """Fail-closed assertion that a ``FinOpsAuditReceipt`` passes all Rule 01 invariants."""
    if not receipt.verify_integrity():
        raise FinOpsComplianceError("FinOpsAuditReceipt failed SHA-256 integrity verification")
    if not receipt.passed:
        raise FinOpsComplianceError(
            "FinOps compliance failed: " + "; ".join(receipt.violations),
            violations=receipt.violations,
        )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify H-Laya-MoE Cloud Run scale-to-zero (min_replicas=0) & Spot teardown."
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Path to deploy/cloud_run_coordinator.yaml (default: repo manifest).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_FINOPS_RECEIPT_PATH,
        help="Output path for SHA-256 FinOps receipt JSON under offload benchmarks/.",
    )
    args = parser.parse_args(argv)
    receipt = run_finops_audit(manifest_path=args.manifest, output_path=args.output)
    print(json.dumps(receipt.to_dict(), indent=2, sort_keys=True))
    return 0 if receipt.passed else 1


__all__ = [
    "DEFAULT_CLOUD_RUN_MANIFEST_RELPATH",
    "DEFAULT_FINOPS_RECEIPT_PATH",
    "FINOPS_RECEIPT_SCHEMA_VERSION",
    "SPEC_REQUIRED_IDLE_COST_USD_PER_HOUR",
    "SPEC_REQUIRED_MIN_REPLICAS",
    "SPEC_REQUIRED_ORPHAN_GPUS",
    "CloudRunScaleToZeroReport",
    "FinOpsAuditReceipt",
    "FinOpsComplianceError",
    "LiveCloudSpendForbiddenError",
    "ManifestParseError",
    "SpotGpuLease",
    "SpotGpuLifecycleManager",
    "SpotInstanceState",
    "SpotTeardownReport",
    "StorageHygieneReport",
    "assert_finops_compliant",
    "main",
    "parse_cloud_run_yaml_text",
    "parse_yaml_stdlib",
    "run_finops_audit",
    "verify_cloud_run_manifest",
    "verify_cloud_run_manifest_text",
    "verify_storage_hygiene",
]


if __name__ == "__main__":
    raise SystemExit(main())
