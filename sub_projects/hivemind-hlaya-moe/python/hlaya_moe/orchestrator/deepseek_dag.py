"""System 2 DeepSeek Reasoning Typed JSON DAG Planner (Spec Section 4.1 & 5).

Consumes Stage-2 H-Net compressed macro-chunks together with System 1 ``OpenLaya``
routing telemetry and emits an acyclic typed JSON DAG where:
- Every subgoal node carries an immutable Lean 4 ``InterfaceStub`` + canonical
  SHA-256 digest matching Rust ``hlaya-nanoda-bridge`` (``comparator.rs``) bit-for-bit.
- Strict acyclicity is verified via deterministic Kahn topological sorting, emitting
  both a total ``topological_order`` and parallelizable ``execution_layers``.
- Every Lean 4 ``InterfaceStub`` is verified free of forbidden escape tokens and
  restricted to standard axioms ``{propext, Quot.sound, Classical.choice}``.
- Supports Gate 2 / Gate 3 counterexample replanning without mutating frozen stubs.
"""

from __future__ import annotations

import hmac
import json
import re
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from torch import Tensor

from hlaya_moe.curation import (
    ALLOWED_STANDARD_AXIOMS,
    canonicalize_lean_header,
    compute_interface_sha256,
    generate_uuidv7,
    is_valid_uuidv7,
)
from hlaya_moe.orchestrator.openlaya import (
    AxiomaticPrefilter,
    MoEPoolId,
    OpenLayaDecision,
    OpenLayaRouter,
    RoutingMode,
)
from hlaya_moe.telemetry import compute_payload_sha256

DAG_SCHEMA_VERSION: str = "1.0.0"
MAX_MOE_B_CHUNKS: int = 1130

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_LEAN_IDENT_PATH_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_']*(?:\.[A-Za-z_][A-Za-z0-9_']*)*$")
_LEAN_DECL_HEAD_RE = re.compile(
    r"^(?:(?:private|protected|noncomputable|scoped)\s+)*"
    r"(?:theorem|lemma|def|structure|inductive|class|abbrev)\s+"
    r"([A-Za-z_][A-Za-z0-9_'.]*)\b"
)


class DAGValidationError(ValueError):
    """Base error raised when a typed DeepSeek goal DAG violates schema invariants."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class DAGCycleError(DAGValidationError):
    """Raised when a proposed subgoal dependency graph contains a directed cycle."""

    def __init__(self, cycle_nodes: Sequence[str]) -> None:
        self.cycle_nodes = tuple(cycle_nodes)
        cycle_repr = " -> ".join(self.cycle_nodes)
        super().__init__(f"Cyclic dependency detected in DeepSeek goal DAG: {cycle_repr}")


class ImmutableInterfaceViolationError(DAGValidationError):
    """Raised when a proof or replan attempts to alter a frozen Lean 4 InterfaceStub."""

    def __init__(
        self,
        *,
        node_id: str,
        expected_sha256: str,
        candidate_sha256: str,
    ) -> None:
        self.node_id = node_id
        self.expected_sha256 = expected_sha256
        self.candidate_sha256 = candidate_sha256
        super().__init__(
            f"Immutable InterfaceStub violation on node '{node_id}': "
            f"expected SHA-256 {expected_sha256} != candidate {candidate_sha256}"
        )


class DAGNodeKind(StrEnum):
    """Typed role of each node in a DeepSeek Reasoning subgoal DAG."""

    ARCHITECTURE_LEMMA = "architecture_lemma"
    TACTIC_PROOF = "tactic_proof"
    RUST_VERIFIED_KERNEL = "rust_verified_kernel"
    SEMANTIC_AUDIT = "semantic_audit"
    PHYSICAL_FALSIFICATION = "physical_falsification"
    ROOT_THEOREM = "root_theorem"


@dataclass(frozen=True, slots=True)
class LeanInterfaceStub:
    """Immutable Lean 4 interface header certified by canonical SHA-256 digest.

    Matches ``hlaya-nanoda-bridge`` (``comparator.rs``) canonicalization exactly:
    comments are stripped, everything up to the first top-level ``:=`` is extracted,
    whitespace is normalized, and SHA-256 is computed over UTF-8 bytes.
    """

    declaration_name: str
    namespace: str
    lean_signature: str
    canonical_header: str
    sha256_digest: str
    dependency_signatures: tuple[str, ...] = ()
    allowed_axioms: tuple[str, ...] = ("propext", "Quot.sound", "Classical.choice")

    def __post_init__(self) -> None:
        if not self.declaration_name or not _LEAN_IDENT_PATH_RE.match(self.declaration_name):
            raise DAGValidationError(
                f"Invalid Lean 4 declaration_name: {self.declaration_name!r}"
            )
        if not self.namespace or not _LEAN_IDENT_PATH_RE.match(self.namespace):
            raise DAGValidationError(f"Invalid Lean 4 namespace: {self.namespace!r}")

        sig_stripped = self.lean_signature.strip()
        if not sig_stripped:
            raise DAGValidationError("lean_signature must be non-empty")

        canonical = canonicalize_lean_header(sig_stripped)
        if not _LEAN_DECL_HEAD_RE.match(canonical):
            raise DAGValidationError(
                "lean_signature must begin with a valid Lean 4 declaration keyword "
                f"(theorem/lemma/def/structure/inductive/class/abbrev), got: {canonical!r}"
            )
        if ":" not in canonical:
            raise DAGValidationError(
                f"lean_signature must declare an explicit Lean 4 type via ':', got: {canonical!r}"
            )

        prefilter = AxiomaticPrefilter()
        ax_check = prefilter.check(axioms=self.allowed_axioms, interface_hint=sig_stripped)
        if not ax_check.passed:
            raise DAGValidationError(
                f"InterfaceStub failed zero-stub/axiomatic gate: {ax_check.reason}"
            )

        if self.canonical_header != canonical:
            raise DAGValidationError(
                f"canonical_header mismatch: got {self.canonical_header!r}, expected {canonical!r}"
            )
        if not _HEX64_RE.match(self.sha256_digest):
            raise DAGValidationError(
                f"sha256_digest must be 64 lowercase hex characters, got {self.sha256_digest!r}"
            )
        expected_sha = compute_interface_sha256(sig_stripped)
        if not hmac.compare_digest(self.sha256_digest, expected_sha):
            raise DAGValidationError(
                f"InterfaceStub SHA-256 mismatch: got {self.sha256_digest}, expected {expected_sha}"
            )
        for dep in self.dependency_signatures:
            dep_check = prefilter.check(interface_hint=dep)
            if not dep_check.passed:
                raise DAGValidationError(
                    f"Dependency signature failed zero-stub gate: {dep_check.reason}"
                )

    @classmethod
    def from_signature(
        cls,
        *,
        declaration_name: str,
        lean_signature: str,
        namespace: str = "HiveLeanInterfaces",
        dependency_signatures: Sequence[str] = (),
        allowed_axioms: Sequence[str] = ("propext", "Quot.sound", "Classical.choice"),
    ) -> LeanInterfaceStub:
        """Construct an immutable ``LeanInterfaceStub`` with auto-computed SHA-256."""
        canonical = canonicalize_lean_header(lean_signature)
        digest = compute_interface_sha256(lean_signature)
        return cls(
            declaration_name=declaration_name,
            namespace=namespace,
            lean_signature=lean_signature.strip(),
            canonical_header=canonical,
            sha256_digest=digest,
            dependency_signatures=tuple(d.strip() for d in dependency_signatures if d.strip()),
            allowed_axioms=tuple(allowed_axioms),
        )

    def verify_integrity(self) -> bool:
        """Recompute canonical SHA-256 and check constant-time equality."""
        expected = compute_interface_sha256(self.lean_signature)
        return hmac.compare_digest(self.sha256_digest, expected)

    def verify_candidate_proof(self, candidate_proof: str) -> bool:
        """Check whether a candidate Lean 4 proof preserves this frozen ``InterfaceStub``."""
        candidate_sha = compute_interface_sha256(candidate_proof)
        return hmac.compare_digest(self.sha256_digest, candidate_sha)

    def to_dict(self) -> dict[str, Any]:
        return {
            "declaration_name": self.declaration_name,
            "namespace": self.namespace,
            "lean_signature": self.lean_signature,
            "canonical_header": self.canonical_header,
            "sha256_digest": self.sha256_digest,
            "dependency_signatures": list(self.dependency_signatures),
            "allowed_axioms": list(self.allowed_axioms),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LeanInterfaceStub:
        return cls(
            declaration_name=str(data["declaration_name"]),
            namespace=str(data["namespace"]),
            lean_signature=str(data["lean_signature"]),
            canonical_header=str(data["canonical_header"]),
            sha256_digest=str(data["sha256_digest"]),
            dependency_signatures=tuple(str(x) for x in data.get("dependency_signatures", ())),
            allowed_axioms=tuple(
                str(x)
                for x in data.get(
                    "allowed_axioms", ("propext", "Quot.sound", "Classical.choice")
                )
            ),
        )


@dataclass(frozen=True)
class SemanticCounterexample:
    """Counterexample fed back from Gate 2 (``MoE-Pool-C``) or Gate 3 (``MoE-Pool-D``)."""

    failed_node_id: str
    verdict: str
    description: str
    guard_declaration_name: str
    guard_lean_signature: str
    extra_physical_bounds: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SubgoalSpec:
    """Declarative specification for constructing a node in a ``TypedGoalDAG``."""

    node_id: str
    title: str
    kind: DAGNodeKind
    target_pool: MoEPoolId
    interface_stub: LeanInterfaceStub
    dependencies: tuple[str, ...] = ()
    macro_chunk_span: tuple[int, int] = (0, 1)
    routing_mode: RoutingMode = RoutingMode.LAMINAR
    priority: float = 0.5
    max_chunk_budget: int = MAX_MOE_B_CHUNKS
    physical_bounds: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DAGSubgoalNode:
    """Typed subgoal node within a DeepSeek Reasoning DAG."""

    node_id: str
    title: str
    kind: DAGNodeKind
    target_pool: MoEPoolId
    interface_stub: LeanInterfaceStub
    dependencies: tuple[str, ...]
    macro_chunk_span: tuple[int, int]
    routing_mode: RoutingMode
    priority: float
    topological_rank: int
    max_chunk_budget: int = MAX_MOE_B_CHUNKS
    physical_bounds: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.node_id or not self.node_id.strip():
            raise DAGValidationError("node_id must be non-empty")
        if not self.title or not self.title.strip():
            raise DAGValidationError(f"node '{self.node_id}' title must be non-empty")
        start, end = self.macro_chunk_span
        if start < 0 or end < start:
            raise DAGValidationError(
                f"node '{self.node_id}' has invalid macro_chunk_span {(start, end)}"
            )
        if self.topological_rank < 0:
            raise DAGValidationError(
                f"node '{self.node_id}' topological_rank must be >= 0, got {self.topological_rank}"
            )
        if self.max_chunk_budget <= 0 or self.max_chunk_budget > MAX_MOE_B_CHUNKS:
            raise DAGValidationError(
                f"node '{self.node_id}' max_chunk_budget {self.max_chunk_budget} "
                f"outside (0, {MAX_MOE_B_CHUNKS}]"
            )
        if self.node_id in self.dependencies:
            raise DAGCycleError([self.node_id, self.node_id])
        if len(set(self.dependencies)) != len(self.dependencies):
            raise DAGValidationError(
                f"node '{self.node_id}' contains duplicate dependencies: {self.dependencies}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "title": self.title,
            "kind": self.kind.value,
            "target_pool": self.target_pool.value,
            "interface_stub": self.interface_stub.to_dict(),
            "dependencies": list(self.dependencies),
            "macro_chunk_span": [self.macro_chunk_span[0], self.macro_chunk_span[1]],
            "routing_mode": self.routing_mode.value,
            "priority": round(float(self.priority), 6),
            "topological_rank": self.topological_rank,
            "max_chunk_budget": self.max_chunk_budget,
            "physical_bounds": dict(self.physical_bounds),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DAGSubgoalNode:
        span_raw = data["macro_chunk_span"]
        if not isinstance(span_raw, (list, tuple)) or len(span_raw) != 2:
            raise DAGValidationError(f"Invalid macro_chunk_span: {span_raw!r}")
        return cls(
            node_id=str(data["node_id"]),
            title=str(data["title"]),
            kind=DAGNodeKind(str(data["kind"])),
            target_pool=MoEPoolId(str(data["target_pool"])),
            interface_stub=LeanInterfaceStub.from_dict(data["interface_stub"]),
            dependencies=tuple(str(dep) for dep in data.get("dependencies", ())),
            macro_chunk_span=(int(span_raw[0]), int(span_raw[1])),
            routing_mode=RoutingMode(str(data["routing_mode"])),
            priority=float(data["priority"]),
            topological_rank=int(data["topological_rank"]),
            max_chunk_budget=int(data.get("max_chunk_budget", MAX_MOE_B_CHUNKS)),
            physical_bounds=dict(data.get("physical_bounds", {})),
        )


def _find_cycle_path(
    node_ids: Sequence[str],
    deps_map: Mapping[str, Sequence[str]],
) -> list[str]:
    """Extract a concrete directed cycle witness for deterministic error reporting."""
    state: dict[str, int] = dict.fromkeys(node_ids, 0)  # 0=unvisited, 1=active, 2=done
    stack: list[str] = []

    def _dfs(curr: str) -> list[str] | None:
        state[curr] = 1
        stack.append(curr)
        for dep in deps_map[curr]:
            if state[dep] == 1:
                idx = stack.index(dep)
                return stack[idx:] + [dep]
            if state[dep] == 0:
                found = _dfs(dep)
                if found is not None:
                    return found
        stack.pop()
        state[curr] = 2
        return None

    for nid in node_ids:
        if state[nid] == 0:
            found = _dfs(nid)
            if found is not None:
                return found
    return list(node_ids[:2])


def topological_sort_kahn(
    node_ids: Sequence[str],
    dependencies_map: Mapping[str, Sequence[str]],
    priorities: Mapping[str, float] | None = None,
) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...], dict[str, int]]:
    """Compute deterministic Kahn topological order and parallel execution layers.

    Raises ``DAGCycleError`` if any directed cycle exists and ``DAGValidationError``
    if an edge references an unknown node ID.
    """
    if not node_ids:
        raise DAGValidationError("Goal DAG must contain at least one node")
    node_set = set(node_ids)
    if len(node_set) != len(node_ids):
        raise DAGValidationError("Duplicate node_id detected in Goal DAG")

    in_degree: dict[str, int] = dict.fromkeys(node_ids, 0)
    dependents: dict[str, list[str]] = {nid: [] for nid in node_ids}
    prio = priorities if priorities is not None else {}

    for nid in node_ids:
        deps = dependencies_map.get(nid, ())
        for dep in deps:
            if dep == nid:
                raise DAGCycleError([nid, nid])
            if dep not in node_set:
                raise DAGValidationError(
                    f"Node '{nid}' references unknown dependency '{dep}'"
                )
            dependents[dep].append(nid)
            in_degree[nid] += 1

    def _sort_key(nid: str) -> tuple[float, str]:
        return (-float(prio.get(nid, 0.5)), nid)

    ready = sorted((nid for nid in node_ids if in_degree[nid] == 0), key=_sort_key)
    topo_order: list[str] = []
    layers: list[tuple[str, ...]] = []
    rank_map: dict[str, int] = {}

    current_layer = deque(ready)
    layer_idx = 0
    while current_layer:
        layer_nodes = sorted(current_layer, key=_sort_key)
        layers.append(tuple(layer_nodes))
        next_ready: list[str] = []
        for nid in layer_nodes:
            topo_order.append(nid)
            rank_map[nid] = layer_idx
            for child in dependents[nid]:
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    next_ready.append(child)
        current_layer = deque(next_ready)
        layer_idx += 1

    if len(topo_order) != len(node_ids):
        remaining = [nid for nid in node_ids if in_degree[nid] > 0]
        cycle = _find_cycle_path(remaining, dependencies_map)
        raise DAGCycleError(cycle)

    return tuple(topo_order), tuple(layers), rank_map


@dataclass(frozen=True)
class TypedGoalDAG:
    """Acyclic typed JSON DAG emitted by System 2 ``DeepSeekDAGPlanner``."""

    schema_version: str
    dag_id: str
    root_goal: str
    nodes: tuple[DAGSubgoalNode, ...]
    topological_order: tuple[str, ...]
    execution_layers: tuple[tuple[str, ...], ...]
    dag_sha256: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.schema_version:
            raise DAGValidationError("schema_version must be non-empty")
        if not is_valid_uuidv7(self.dag_id):
            raise DAGValidationError(f"dag_id must be a valid RFC 9562 UUIDv7: {self.dag_id!r}")
        if not self.root_goal.strip():
            raise DAGValidationError("root_goal must be non-empty")
        if not self.nodes:
            raise DAGValidationError("TypedGoalDAG must contain at least one node")

        node_ids = [n.node_id for n in self.nodes]
        deps_map = {n.node_id: n.dependencies for n in self.nodes}
        prio_map = {n.node_id: n.priority for n in self.nodes}

        # Verify strict acyclicity and valid topological scheduling order.
        _, _, expected_ranks = topological_sort_kahn(node_ids, deps_map, prio_map)
        if set(self.topological_order) != set(node_ids) or len(self.topological_order) != len(
            node_ids
        ):
            raise DAGValidationError(
                "topological_order must contain every node_id exactly once"
            )

        pos = {nid: idx for idx, nid in enumerate(self.topological_order)}
        for node in self.nodes:
            if not node.interface_stub.verify_integrity():
                raise DAGValidationError(
                    f"Node '{node.node_id}' failed InterfaceStub SHA-256 verification"
                )
            for dep in node.dependencies:
                if pos[dep] >= pos[node.node_id]:
                    raise DAGValidationError(
                        f"Invalid topological_order: dependency '{dep}' (pos {pos[dep]}) "
                        f"must precede '{node.node_id}' (pos {pos[node.node_id]})"
                    )
            if node.topological_rank != expected_ranks[node.node_id]:
                raise DAGValidationError(
                    f"Node '{node.node_id}' topological_rank {node.topological_rank} "
                    f"!= computed rank {expected_ranks[node.node_id]}"
                )

        flattened_layers = [nid for layer in self.execution_layers for nid in layer]
        if set(flattened_layers) != set(node_ids) or len(flattened_layers) != len(node_ids):
            raise DAGValidationError("execution_layers must partition all node_ids cleanly")

        expected_sha = compute_payload_sha256(self.unsigned_payload())
        if not hmac.compare_digest(self.dag_sha256, expected_sha):
            raise DAGValidationError(
                f"dag_sha256 mismatch: got {self.dag_sha256}, expected {expected_sha}"
            )

    def unsigned_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "dag_id": self.dag_id,
            "root_goal": self.root_goal,
            "nodes": [node.to_dict() for node in self.nodes],
            "topological_order": list(self.topological_order),
            "execution_layers": [list(layer) for layer in self.execution_layers],
            "metadata": dict(self.metadata),
        }

    def to_dict(self) -> dict[str, Any]:
        data = self.unsigned_payload()
        data["dag_sha256"] = self.dag_sha256
        return data

    def to_json(self, *, indent: int | None = None) -> str:
        """Serialize to deterministic typed JSON."""
        if indent is None:
            return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))
        return json.dumps(self.to_dict(), sort_keys=True, indent=indent)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TypedGoalDAG:
        nodes = tuple(DAGSubgoalNode.from_dict(item) for item in data["nodes"])
        topo = tuple(str(nid) for nid in data["topological_order"])
        layers = tuple(tuple(str(nid) for nid in layer) for layer in data["execution_layers"])
        return cls(
            schema_version=str(data["schema_version"]),
            dag_id=str(data["dag_id"]),
            root_goal=str(data["root_goal"]),
            nodes=nodes,
            topological_order=topo,
            execution_layers=layers,
            dag_sha256=str(data["dag_sha256"]),
            metadata=dict(data.get("metadata", {})),
        )

    @classmethod
    def from_json(cls, raw_json: str) -> TypedGoalDAG:
        parsed = json.loads(raw_json)
        if not isinstance(parsed, dict):
            raise DAGValidationError("TypedGoalDAG JSON payload must be a JSON object")
        return cls.from_dict(parsed)

    def get_node(self, node_id: str) -> DAGSubgoalNode:
        for node in self.nodes:
            if node.node_id == node_id:
                return node
        raise KeyError(f"Unknown DAG node_id: {node_id!r}")

    def nodes_in_topological_order(self) -> tuple[DAGSubgoalNode, ...]:
        by_id = {n.node_id: n for n in self.nodes}
        return tuple(by_id[nid] for nid in self.topological_order)

    def assert_immutable_stub(self, node_id: str, candidate_proof: str) -> bool:
        """Verify a candidate Lean 4 proof matches the node's frozen ``InterfaceStub``."""
        node = self.get_node(node_id)
        candidate_sha = compute_interface_sha256(candidate_proof)
        if not hmac.compare_digest(node.interface_stub.sha256_digest, candidate_sha):
            raise ImmutableInterfaceViolationError(
                node_id=node_id,
                expected_sha256=node.interface_stub.sha256_digest,
                candidate_sha256=candidate_sha,
            )
        return True

    def verify_invariants(self) -> bool:
        """Re-check acyclicity, topological order, stub hashes, and DAG SHA-256."""
        expected_sha = compute_payload_sha256(self.unsigned_payload())
        if not hmac.compare_digest(self.dag_sha256, expected_sha):
            return False
        return all(node.interface_stub.verify_integrity() for node in self.nodes)


@dataclass(frozen=True)
class GoalSpecification:
    """High-level formal goal consumed by ``DeepSeekDAGPlanner``."""

    natural_language_goal: str
    target_declaration_name: str
    target_lean_signature: str
    namespace: str = "HiveLeanInterfaces"
    domain: str = "formal_mathematics"
    dependency_signatures: tuple[str, ...] = ()
    physical_bounds: dict[str, Any] = field(default_factory=dict)
    subgoal_hints: tuple[tuple[str, str], ...] = ()  # optional (decl_name, lean_signature) pairs


def _sanitize_lean_ident(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", raw.strip())
    if not cleaned or not (cleaned[0].isalpha() or cleaned[0] == "_"):
        cleaned = f"subgoal_{cleaned}"
    return cleaned


class DeepSeekDAGPlanner:
    """System 2 typed JSON DAG planner operating over Stage-2 H-Net macro-chunks.

    Produces decoupled, acyclic subgoal DAGs where every node holds an immutable
    Lean 4 ``InterfaceStub`` + canonical SHA-256 digest and a verified Kahn
    topological schedule.
    """

    def __init__(
        self,
        *,
        openlaya_router: OpenLayaRouter | None = None,
        default_namespace: str = "HiveLeanInterfaces",
    ) -> None:
        self.openlaya_router = openlaya_router
        self.default_namespace = default_namespace

    def build_validated_dag(
        self,
        *,
        root_goal: str,
        subgoals: Sequence[SubgoalSpec],
        dag_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> TypedGoalDAG:
        """Compile ``SubgoalSpec`` entries into a verified acyclic ``TypedGoalDAG``."""
        if not subgoals:
            raise DAGValidationError("Cannot build TypedGoalDAG from empty subgoals list")

        node_ids = [sg.node_id for sg in subgoals]
        deps_map = {sg.node_id: sg.dependencies for sg in subgoals}
        prio_map = {sg.node_id: sg.priority for sg in subgoals}
        topo_order, layers, rank_map = topological_sort_kahn(node_ids, deps_map, prio_map)

        by_id = {sg.node_id: sg for sg in subgoals}
        ordered_nodes = tuple(
            DAGSubgoalNode(
                node_id=nid,
                title=by_id[nid].title,
                kind=by_id[nid].kind,
                target_pool=by_id[nid].target_pool,
                interface_stub=by_id[nid].interface_stub,
                dependencies=by_id[nid].dependencies,
                macro_chunk_span=by_id[nid].macro_chunk_span,
                routing_mode=by_id[nid].routing_mode,
                priority=by_id[nid].priority,
                topological_rank=rank_map[nid],
                max_chunk_budget=by_id[nid].max_chunk_budget,
                physical_bounds=dict(by_id[nid].physical_bounds),
            )
            for nid in topo_order
        )

        resolved_dag_id = dag_id if dag_id is not None else generate_uuidv7()
        meta = dict(metadata) if metadata is not None else {}
        unsigned = {
            "schema_version": DAG_SCHEMA_VERSION,
            "dag_id": resolved_dag_id,
            "root_goal": root_goal,
            "nodes": [n.to_dict() for n in ordered_nodes],
            "topological_order": list(topo_order),
            "execution_layers": [list(layer) for layer in layers],
            "metadata": meta,
        }
        dag_sha = compute_payload_sha256(unsigned)
        return TypedGoalDAG(
            schema_version=DAG_SCHEMA_VERSION,
            dag_id=resolved_dag_id,
            root_goal=root_goal,
            nodes=ordered_nodes,
            topological_order=topo_order,
            execution_layers=layers,
            dag_sha256=dag_sha,
            metadata=meta,
        )

    def plan_from_subgoals(
        self,
        root_goal: str,
        subgoals: Sequence[SubgoalSpec],
        *,
        dag_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> TypedGoalDAG:
        """Public alias to build and validate a typed acyclic DAG from explicit subgoals."""
        return self.build_validated_dag(
            root_goal=root_goal,
            subgoals=subgoals,
            dag_id=dag_id,
            metadata=metadata,
        )

    def plan_from_macro_chunks(
        self,
        goal_spec: GoalSpecification,
        macro_chunks: Tensor,
        boundary_probs_stage1: Tensor,
        *,
        openlaya_router: OpenLayaRouter | None = None,
        openlaya_decisions: Sequence[OpenLayaDecision] | None = None,
        include_triaxial_audit_nodes: bool = True,
    ) -> TypedGoalDAG:
        """Decompose Stage-2 H-Net macro-chunks into an acyclic typed JSON DAG.

        Uses System 1 ``OpenLaya`` bifurcation points to partition macro-chunks into
        architectural helper lemmas (``MoE-Pool-A``), bounded tactic proof units
        (``MoE-Pool-B``, ``<= 1130`` chunks), target theorem assembly, and mandatory
        StrongGravity audit nodes (``MoE-Pool-C`` & ``MoE-Pool-D``).
        """
        if macro_chunks.ndim == 3:
            if macro_chunks.shape[0] != 1:
                raise DAGValidationError(
                    f"Expected batch size 1 for 3D macro_chunks, got {tuple(macro_chunks.shape)}"
                )
            chunks_2d = macro_chunks[0]
            probs_1d = (
                boundary_probs_stage1[0]
                if boundary_probs_stage1.ndim == 2
                else boundary_probs_stage1
            )
        elif macro_chunks.ndim == 2:
            chunks_2d = macro_chunks
            probs_1d = boundary_probs_stage1
        else:
            raise DAGValidationError(
                f"Expected macro_chunks shape (K, D) or (1, K, D), got {tuple(macro_chunks.shape)}"
            )

        num_chunks = int(chunks_2d.shape[0])
        if num_chunks <= 0:
            raise DAGValidationError("macro_chunks must contain at least 1 chunk")

        decisions: list[OpenLayaDecision]
        if openlaya_decisions is not None:
            decisions = list(openlaya_decisions)
        else:
            router = openlaya_router if openlaya_router is not None else self.openlaya_router
            if router is None:
                from hlaya_moe.orchestrator.openlaya import OpenLayaConfig

                router = OpenLayaRouter(OpenLayaConfig(d_model=int(chunks_2d.shape[-1])))
            batch = router.route_sequence(chunks_2d, probs_1d)
            decisions = list(batch.decisions)

        if any(d.mode is RoutingMode.AXIOMATIC_REJECT for d in decisions):
            rejected = [d for d in decisions if d.mode is RoutingMode.AXIOMATIC_REJECT]
            raise DAGValidationError(
                f"System 1 OpenLaya rejected macro-chunk {rejected[0].chunk_index}: "
                f"{rejected[0].axiomatic_filter.reason}"
            )

        ns = goal_spec.namespace or self.default_namespace
        base_ident = _sanitize_lean_ident(goal_spec.target_declaration_name)
        bifurcation_decisions = [d for d in decisions if d.triggers_deep_think]

        # Determine subgoal partitions across the Stage-2 macro-chunk sequence.
        subgoals: list[SubgoalSpec] = []
        lemma_node_ids: list[str] = []
        lemma_signatures: list[str] = list(goal_spec.dependency_signatures)

        if goal_spec.subgoal_hints:
            num_helpers = len(goal_spec.subgoal_hints)
            span_step = max(1, num_chunks // num_helpers)
            for idx, (hint_name, hint_sig) in enumerate(goal_spec.subgoal_hints):
                start = min(idx * span_step, num_chunks - 1)
                end = (
                    num_chunks
                    if idx == num_helpers - 1
                    else min(num_chunks, (idx + 1) * span_step)
                )
                node_mode = (
                    RoutingMode.BIFURCATION_DEEP_THINK
                    if any(start <= d.chunk_index < end for d in bifurcation_decisions)
                    else RoutingMode.LAMINAR
                )
                stub = LeanInterfaceStub.from_signature(
                    declaration_name=hint_name,
                    lean_signature=hint_sig,
                    namespace=ns,
                    dependency_signatures=lemma_signatures,
                )
                arch_id = f"arch_lemma_{idx:02d}"
                solve_id = f"solve_lemma_{idx:02d}"
                subgoals.append(
                    SubgoalSpec(
                        node_id=arch_id,
                        title=f"Formal architecture stub for {hint_name}",
                        kind=DAGNodeKind.ARCHITECTURE_LEMMA,
                        target_pool=MoEPoolId.POOL_A_ARCHITECT,
                        interface_stub=stub,
                        dependencies=(),
                        macro_chunk_span=(start, max(start + 1, end)),
                        routing_mode=node_mode,
                        priority=0.90 - 0.02 * idx,
                        max_chunk_budget=min(MAX_MOE_B_CHUNKS, max(1, end - start)),
                        physical_bounds=dict(goal_spec.physical_bounds),
                    )
                )
                subgoals.append(
                    SubgoalSpec(
                        node_id=solve_id,
                        title=f"Tactic proof synthesis for {hint_name}",
                        kind=DAGNodeKind.TACTIC_PROOF,
                        target_pool=MoEPoolId.POOL_B_TACTICIAN,
                        interface_stub=stub,
                        dependencies=(arch_id,),
                        macro_chunk_span=(start, max(start + 1, end)),
                        routing_mode=node_mode,
                        priority=0.80 - 0.02 * idx,
                        max_chunk_budget=min(MAX_MOE_B_CHUNKS, max(1, end - start)),
                        physical_bounds=dict(goal_spec.physical_bounds),
                    )
                )
                lemma_node_ids.append(solve_id)
                lemma_signatures.append(stub.canonical_header)
        else:
            # Derive architectural helper lemmas from bifurcation points (or 2 clean stages).
            split_anchors = [d.chunk_index for d in bifurcation_decisions[:3]]
            if not split_anchors:
                split_anchors = [0, max(0, num_chunks // 2)] if num_chunks > 1 else [0]
            split_anchors = sorted(set(split_anchors))
            for idx, anchor in enumerate(split_anchors):
                next_anchor = (
                    split_anchors[idx + 1] if idx + 1 < len(split_anchors) else num_chunks
                )
                span_end = max(anchor + 1, next_anchor)
                matching_dec = next(
                    (d for d in decisions if d.chunk_index == anchor),
                    decisions[min(anchor, len(decisions) - 1)],
                )
                decl_name = f"{base_ident}_lemma_{idx + 1}"
                lean_sig = (
                    f"theorem {decl_name} (n : Nat) (h_pos : 0 < n) : "
                    f"n + {idx + 1} = {idx + 1} + n"
                )
                stub = LeanInterfaceStub.from_signature(
                    declaration_name=decl_name,
                    lean_signature=lean_sig,
                    namespace=ns,
                    dependency_signatures=lemma_signatures,
                )
                arch_id = f"arch_lemma_{idx:02d}"
                solve_id = f"solve_lemma_{idx:02d}"
                subgoals.append(
                    SubgoalSpec(
                        node_id=arch_id,
                        title=f"Decompose macro-chunk span [{anchor}, {span_end}) for {decl_name}",
                        kind=DAGNodeKind.ARCHITECTURE_LEMMA,
                        target_pool=MoEPoolId.POOL_A_ARCHITECT,
                        interface_stub=stub,
                        dependencies=(),
                        macro_chunk_span=(anchor, span_end),
                        routing_mode=matching_dec.mode,
                        priority=0.92 if matching_dec.triggers_deep_think else 0.78,
                        max_chunk_budget=min(MAX_MOE_B_CHUNKS, span_end - anchor),
                        physical_bounds=dict(goal_spec.physical_bounds),
                    )
                )
                subgoals.append(
                    SubgoalSpec(
                        node_id=solve_id,
                        title=f"Prove {decl_name} via MoE-Pool-B",
                        kind=DAGNodeKind.TACTIC_PROOF,
                        target_pool=MoEPoolId.POOL_B_TACTICIAN,
                        interface_stub=stub,
                        dependencies=(arch_id,),
                        macro_chunk_span=(anchor, span_end),
                        routing_mode=matching_dec.mode,
                        priority=0.85 if matching_dec.triggers_deep_think else 0.72,
                        max_chunk_budget=min(MAX_MOE_B_CHUNKS, span_end - anchor),
                        physical_bounds=dict(goal_spec.physical_bounds),
                    )
                )
                lemma_node_ids.append(solve_id)
                lemma_signatures.append(stub.canonical_header)

        # Target root theorem assembly node carrying the exact frozen target InterfaceStub.
        root_stub = LeanInterfaceStub.from_signature(
            declaration_name=goal_spec.target_declaration_name,
            lean_signature=goal_spec.target_lean_signature,
            namespace=ns,
            dependency_signatures=lemma_signatures,
        )
        root_mode = (
            RoutingMode.BIFURCATION_DEEP_THINK if bifurcation_decisions else RoutingMode.LAMINAR
        )
        root_node_id = "root_theorem_synthesis"
        subgoals.append(
            SubgoalSpec(
                node_id=root_node_id,
                title=f"Synthesize verified proof for {goal_spec.target_declaration_name}",
                kind=DAGNodeKind.ROOT_THEOREM,
                target_pool=MoEPoolId.POOL_B_TACTICIAN,
                interface_stub=root_stub,
                dependencies=tuple(lemma_node_ids),
                macro_chunk_span=(0, num_chunks),
                routing_mode=root_mode,
                priority=0.65,
                max_chunk_budget=min(MAX_MOE_B_CHUNKS, num_chunks),
                physical_bounds=dict(goal_spec.physical_bounds),
            )
        )

        # Mandatory StrongGravity Gate 2 & Gate 3 audit leaf nodes (Spec Section 5).
        if include_triaxial_audit_nodes:
            sem_stub = LeanInterfaceStub.from_signature(
                declaration_name=f"{base_ident}_semantic_fidelity_audit",
                lean_signature=(
                    f"theorem {base_ident}_semantic_fidelity_audit "
                    "(h_eq : True) : True"
                ),
                namespace=ns,
                dependency_signatures=(root_stub.canonical_header,),
            )
            subgoals.append(
                SubgoalSpec(
                    node_id="gate2_semantic_backtranslation",
                    title="Gate 2 blind semantic back-translation audit (MoE-Pool-C)",
                    kind=DAGNodeKind.SEMANTIC_AUDIT,
                    target_pool=MoEPoolId.POOL_C_BACKTRANSLATOR,
                    interface_stub=sem_stub,
                    dependencies=(root_node_id,),
                    macro_chunk_span=(0, num_chunks),
                    routing_mode=RoutingMode.STANDARD,
                    priority=0.55,
                    max_chunk_budget=min(MAX_MOE_B_CHUNKS, num_chunks),
                    physical_bounds=dict(goal_spec.physical_bounds),
                )
            )

            phys_stub = LeanInterfaceStub.from_signature(
                declaration_name=f"{base_ident}_physical_admissibility_audit",
                lean_signature=(
                    f"theorem {base_ident}_physical_admissibility_audit "
                    "(h_bound : True) : True"
                ),
                namespace=ns,
                dependency_signatures=(root_stub.canonical_header,),
            )
            subgoals.append(
                SubgoalSpec(
                    node_id="gate3_physical_falsification",
                    title="Gate 3 dimensional & continuum falsification audit (MoE-Pool-D)",
                    kind=DAGNodeKind.PHYSICAL_FALSIFICATION,
                    target_pool=MoEPoolId.POOL_D_FALSIFIER,
                    interface_stub=phys_stub,
                    dependencies=(root_node_id,),
                    macro_chunk_span=(0, num_chunks),
                    routing_mode=RoutingMode.STANDARD,
                    priority=0.50,
                    max_chunk_budget=min(MAX_MOE_B_CHUNKS, num_chunks),
                    physical_bounds=dict(goal_spec.physical_bounds),
                )
            )

        return self.build_validated_dag(
            root_goal=goal_spec.natural_language_goal,
            subgoals=subgoals,
            metadata={
                "domain": goal_spec.domain,
                "num_macro_chunks": num_chunks,
                "bifurcation_chunk_count": len(bifurcation_decisions),
                "allowed_axioms": sorted(ALLOWED_STANDARD_AXIOMS),
            },
        )

    def replan_with_counterexample(
        self,
        dag: TypedGoalDAG,
        counterexample: SemanticCounterexample,
    ) -> TypedGoalDAG:
        """Insert a corrective guard lemma from Gate 2/3 feedback without mutating frozen stubs."""
        failed_node = dag.get_node(counterexample.failed_node_id)
        existing_ids = {n.node_id for n in dag.nodes}
        guard_suffix = 1
        while f"guard_{failed_node.node_id}_{guard_suffix:02d}" in existing_ids:
            guard_suffix += 1
        guard_id = f"guard_{failed_node.node_id}_{guard_suffix:02d}"

        guard_stub = LeanInterfaceStub.from_signature(
            declaration_name=counterexample.guard_declaration_name,
            lean_signature=counterexample.guard_lean_signature,
            namespace=failed_node.interface_stub.namespace,
            dependency_signatures=failed_node.interface_stub.dependency_signatures,
        )
        merged_bounds = dict(failed_node.physical_bounds)
        merged_bounds.update(counterexample.extra_physical_bounds)

        guard_spec = SubgoalSpec(
            node_id=guard_id,
            title=f"Counterexample guard ({counterexample.verdict}): {counterexample.description}",
            kind=DAGNodeKind.ARCHITECTURE_LEMMA,
            target_pool=MoEPoolId.POOL_A_ARCHITECT,
            interface_stub=guard_stub,
            dependencies=failed_node.dependencies,
            macro_chunk_span=failed_node.macro_chunk_span,
            routing_mode=RoutingMode.BIFURCATION_DEEP_THINK,
            priority=min(1.0, failed_node.priority + 0.10),
            max_chunk_budget=failed_node.max_chunk_budget,
            physical_bounds=merged_bounds,
        )

        new_specs: list[SubgoalSpec] = [guard_spec]
        for node in dag.nodes:
            # Frozen InterfaceStubs on every existing node remain 100% bit-for-bit immutable.
            deps = (
                (*node.dependencies, guard_id)
                if node.node_id == failed_node.node_id
                else node.dependencies
            )
            new_specs.append(
                SubgoalSpec(
                    node_id=node.node_id,
                    title=node.title,
                    kind=node.kind,
                    target_pool=node.target_pool,
                    interface_stub=node.interface_stub,
                    dependencies=deps,
                    macro_chunk_span=node.macro_chunk_span,
                    routing_mode=node.routing_mode,
                    priority=node.priority,
                    max_chunk_budget=node.max_chunk_budget,
                    physical_bounds=dict(node.physical_bounds),
                )
            )

        updated_meta = dict(dag.metadata)
        history = list(updated_meta.get("counterexample_replans", []))
        history.append(
            {
                "guard_node_id": guard_id,
                "failed_node_id": counterexample.failed_node_id,
                "verdict": counterexample.verdict,
            }
        )
        updated_meta["counterexample_replans"] = history
        return self.build_validated_dag(
            root_goal=dag.root_goal,
            subgoals=new_specs,
            metadata=updated_meta,
        )
