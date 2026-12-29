"""Versioned payloads for tasks performed by the native RTL planner."""

from pathlib import PurePosixPath
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .compact import Architecture, Block, Module, Name, Requirement, Skeleton


class WorkflowModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExecutionLimits(WorkflowModel):
    max_active_tasks: int = Field(1, ge=1, strict=True)
    max_fragments_per_dispatch: int = Field(8, ge=1, strict=True)
    max_attempts_per_task: int = Field(3, ge=1, strict=True)
    task_timeout_seconds: int = Field(1800, ge=1, strict=True)


class ArchitecturePolicy(WorkflowModel):
    mode: Literal["adaptive", "review"] = "adaptive"
    min_functional_modules: int = Field(2, ge=2)
    fallback_candidates: int = Field(2, ge=2)
    max_share: float = Field(.70, gt=0, le=1)
    max_units: int = Field(8, ge=1)
    co_locate_high_risk_handshakes: bool = Field(True, strict=True, exclude_if=lambda value: value)


class GenerationPolicy(WorkflowModel):
    granularity: Literal["adaptive", "fixed", "module", "legacy_fragment"] = "adaptive"
    whole_module_max_responsibilities: int = Field(3, ge=1)
    max_group_responsibilities: int = Field(4, ge=1)
    module_max_attempts: int = Field(3, ge=1, le=8)
    # Module-context generation uses a persistent workspace.  Attempts remain
    # as a compatibility name in old artifacts, while new runs count repair
    # turns against the same candidate workspace.
    module_max_turns: int = Field(5, ge=1, le=16)
    module_turn_timeout_seconds: int = Field(900, ge=1)
    allow_provisional_handoff: bool = True
    warning_policy: Literal["deterministic", "advisory", "all"] = "deterministic"
    context_max_items: int = Field(32, ge=4, le=128)
    context_budget_tokens: int = Field(24000, ge=1000, le=200000)
    context_source_excerpt_chars: int = Field(2400, ge=256, le=12000)
    enable_context_gate: bool = True
    enable_temporal_checks: bool = True
    retain_best_candidate: bool = True
    local_seconds: int = Field(600, ge=1)
    recovery_seconds: int = Field(900, ge=1)


class ContractPolicy(WorkflowModel):
    enabled: bool = True
    bidirectional_refinement: bool = True
    max_refinement_rounds: int = Field(2, ge=0, le=2)
    preserve_write_ownership: Literal[True] = True


class GraphPolicy(WorkflowModel):
    # Omit new defaults from serialized policies to preserve frozen case fingerprints.
    strategy: Literal["legacy", "retrieval", "semantic"] = Field("legacy", exclude_if=lambda v: v == "legacy")
    preload_limit: int = Field(8, ge=1, le=30, strict=True, exclude_if=lambda v: v == 8)
    query_limit: int = Field(30, ge=1, le=30, strict=True, exclude_if=lambda v: v == 30)
    max_trace_depth: int = Field(2, ge=1, le=2, strict=True, exclude_if=lambda v: v == 2)
    planning: bool = True
    generation: bool = True
    debugging: bool = True
    incremental_update: bool = True
    deduplicate_context: bool = True


class RepairPolicy(WorkflowModel):
    responsibility_guided: bool = True
    contract_preservation: bool = True
    max_local_repairs: int = Field(2, ge=0, le=2)


class ArchitectureRolloutPolicy(WorkflowModel):
    mode: Literal["off", "risk_triggered", "always"] = "risk_triggered"
    max_candidates: int = Field(3, ge=1, le=8)
    pilot_timeout_seconds: int = Field(900, ge=1)
    max_high_risk_rollouts: int = Field(2, ge=0, le=8)


class PlanningRevisionPolicy(WorkflowModel):
    enabled: bool = True
    max_revisions: int = Field(2, ge=0, le=8)
    trigger_after_failed_repairs: int = Field(2, ge=1, le=8)


def module_planner_settings(settings):
    """Resolve the module-context method while retaining explicit legacy modes."""
    planner = dict(settings or {})
    if planner.setdefault("runtime", "codex") == "codex":
        # Keep unversioned historical experiment configs on adaptive_v2. New
        # runs should opt into module_context_v1 explicitly in YAML so the
        # baseline fingerprint remains reproducible.
        planner.setdefault("method", "adaptive_v2")
        if planner["method"] in {"module_context_v1", "adaptive_v2"}:
            if planner["method"] == "module_context_v1":
                generation = dict(planner.get("generation", {}))
                generation.setdefault("granularity", "module")
                planner["generation"] = generation
            planner.setdefault("include_spec_images", False)
            # RealBench supplies the independent, private functional verifier.
            planner["independent_probes"] = True
    return planner


class WorkflowSettings(WorkflowModel):
    # The case marker distinguishes pre-coordination runs without changing their config fingerprint.
    implementation_evidence: bool = Field(True, strict=True, exclude_if=lambda v: v)
    behavior_feedback: bool = Field(True, strict=True, exclude_if=lambda v: v)
    evidence_debug: bool = Field(True, strict=True, exclude_if=lambda v: v)
    repo_coordination: bool = Field(True, strict=True, exclude_if=lambda v: v)
    method: Literal["native_v1", "direct", "adaptive_v2", "module_context_v1"] = "native_v1"
    # Opt-in ChipVerilog module route.  It reuses module-context generation
    # while disabling repository-only rollout and graph coordination.
    module_mode: Literal["module_context_v1", "module_fast_v1"] = "module_context_v1"
    independent_probes: bool = False
    architecture: ArchitecturePolicy = Field(default_factory=ArchitecturePolicy)
    generation: GenerationPolicy = Field(default_factory=GenerationPolicy)
    contract: ContractPolicy = Field(default_factory=ContractPolicy)
    knowledge_graph: GraphPolicy = Field(default_factory=GraphPolicy)
    repair: RepairPolicy = Field(default_factory=RepairPolicy)
    architecture_rollout: ArchitectureRolloutPolicy = Field(default_factory=ArchitectureRolloutPolicy)
    planning_revision: PlanningRevisionPolicy = Field(default_factory=PlanningRevisionPolicy)
    runtime: Literal["legacy", "codex"] = "legacy"
    include_spec_images: bool = Field(True, strict=True)
    native_runtime: ExecutionLimits = Field(default_factory=ExecutionLimits)

    @classmethod
    def from_config(cls, config):
        if config is None:
            return cls()
        return cls.model_validate({key: config[key] for key in cls.model_fields if key in config})


def artifact_path(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or not path.parts or str(path) != value:
        raise ValueError(f"Invalid artifact path: {value}")
    return path


class NativeTask(WorkflowModel):
    task_id: str
    operation: str
    instruction: str
    context: dict
    outputs: tuple[str, ...]
    images: dict[str, str] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    skill: str | None = None
    skill_name: Literal["rtl-fragment-generation", "rtl-skeleton-planning", "rtl-module-generation"] | None = Field(
        None, exclude_if=lambda v: v is None)


class NativeResult(WorkflowModel):
    outputs: dict[str, str]
    diagnostics: dict[str, str] = Field(default_factory=dict)
    exit_code: int = 0
    reason: Literal["exited", "timeout", "interrupted", "environment"] = "exited"
    connection_failure: dict | None = None
    session_id: str | None = None
    usage: dict = Field(default_factory=dict)


class ResponsibilityUnit(WorkflowModel):
    id: Name
    behavior: str = Field(min_length=1)
    requirement_ids: list[str] = Field(min_length=1)
    source_refs: list[str] = Field(min_length=1)
    inputs: list[str] = Field(default_factory=list)
    outputs: list[str] = Field(default_factory=list)
    owned_state_ids: list[str] = Field(default_factory=list)
    clock: str = ""
    reset: str = ""
    protocol: str = ""


class ScopedResponsibility(ResponsibilityUnit):
    mandatory_behavior: list[str] = Field(default_factory=list)
    implementation_assumptions: list[str] = Field(default_factory=list)


class ResponsibilityEdge(WorkflowModel):
    producer: Name
    consumer: Name
    kind: Literal["strong", "control", "data"]
    signal: str
    source_refs: list[str] = Field(min_length=1)
    split_condition: str = ""


class SignalSemantics(WorkflowModel):
    origin: Literal["specification", "planned"]
    producer_port: Name | None = None
    consumer_port: Name | None = None
    width: int | None = Field(None, ge=1)
    data_type: str = "unknown"
    fields: dict[str, str] = Field(default_factory=dict)
    encoding: dict[str, str] = Field(default_factory=dict, description="Meaning to binary string or sized RTL literal")
    polarity: str = "unknown"
    source_clock: str = "unknown"
    destination_clock: str = "unknown"
    sample: str = "unknown"
    hold: str = "unknown"
    handshake: str = "unknown"


class SemanticEdge(ResponsibilityEdge):
    semantics: SignalSemantics | None = Field(None, exclude_if=lambda v: v is None)


class PathEvidence(WorkflowModel):
    signal: str = Field(min_length=1)
    requirement: str = Field(min_length=1)
    source_refs: list[str] = Field(min_length=1)
    route: Literal["direct", "equivalent", "missing", "unknown"]
    ports: list[Name] = Field(default_factory=list)
    reason: str = Field(min_length=1)


class ProtocolDefinition(WorkflowModel):
    signal: Name
    width: int = Field(ge=1, le=65536, strict=True)
    symbols: dict[Name, str] = Field(default_factory=dict, description="Shared constant name to binary or sized RTL literal")
    polarity: str = "unknown"
    fields: dict[Name, str] = Field(default_factory=dict)
    handshake: str = "unknown"
    source_refs: list[str] = Field(min_length=1)

    @field_validator("fields", mode="before")
    @classmethod
    def normalize_slices(cls, fields, info):
        """Accept Stage 1's slice-to-description form without treating slices as RTL identifiers."""
        if not isinstance(fields, dict):
            return fields
        result = {}
        for key, value in fields.items():
            parts = re.fullmatch(r"(\d+)(?:\s*:\s*(\d+))?", str(key).strip().removeprefix("[").removesuffix("]"))
            if parts and isinstance(value, str):
                bounds = [int(v) for v in parts.groups() if v is not None]
                if max(bounds) >= info.data.get("width", 0):
                    raise ValueError(f"Field {key} exceeds protocol width")
                key = "bits_" + "_".join(map(str, bounds))
                value = "[" + ":".join(map(str, bounds)) + "] " + value
            if key in result:
                raise ValueError(f"Duplicate protocol field {key}")
            result[key] = value
        return result


class ModuleEvidence(WorkflowModel):
    paths: list[PathEvidence] = Field(default_factory=list)
    protocols: list[ProtocolDefinition] = Field(default_factory=list)


class SpecificationAnalysis(WorkflowModel):
    top_module: Name
    requirements: list[Requirement] = Field(min_length=1)
    excluded_sources: dict[str, str] = Field(default_factory=dict)


class Obligation(WorkflowModel):
    id: Name
    source_refs: list[str] = Field(min_length=1)
    roles: dict[Name, str] = Field(min_length=1)
    behavior: str = Field(min_length=1)
    assumptions: list[str] = Field(default_factory=list)
    phase: Literal["fragment", "assembly", "verification"]
    check_id: str = Field(min_length=1)
    evidence_required: bool = Field(False, exclude_if=lambda value: not value)
    # Temporal semantics are first-class planning facts.  Unknown is explicit
    # so the context gate can distinguish an omitted value from a stated one.
    sample_at: str = Field("unknown", exclude_if=lambda value: value == "unknown")
    hold_until: str = Field("unknown", exclude_if=lambda value: value == "unknown")
    latency: str = Field("unknown", exclude_if=lambda value: value == "unknown")
    event_priority: str = Field("unknown", exclude_if=lambda value: value == "unknown")
    reset_value: str = Field("unknown", exclude_if=lambda value: value == "unknown")
    validity_window: str = Field("unknown", exclude_if=lambda value: value == "unknown")
    state_transition: str = Field("unknown", exclude_if=lambda value: value == "unknown")
    state: str = Field("", exclude_if=lambda value: not value)
    trigger: str = Field("", exclude_if=lambda value: not value)
    priority: int = Field(0, ge=0, exclude_if=lambda value: value == 0)
    next_state: str = Field("", exclude_if=lambda value: not value)
    updates: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)
    holds: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)
    outputs: dict[str, str] = Field(default_factory=dict, exclude_if=lambda value: not value)


FRAGMENT_OBLIGATION_CHECKS = frozenset({"required_reads", "required_writes", "clock_events"})


class NativeModule(Module):
    responsibility_ids: list[Name]


class NativeArchitecture(Architecture):
    modules: list[NativeModule] = Field(min_length=1)


class ArchitectureProposal(WorkflowModel):
    architecture: NativeArchitecture
    functional_modules: dict[Name, list[Name]]


class InitialArchitecture(WorkflowModel):
    candidates: list[ArchitectureProposal] = Field(min_length=1, max_length=1)


class ArchitectureProposals(WorkflowModel):
    candidates: list[ArchitectureProposal] = Field(min_length=2)


class ArchitectureReviewEntry(WorkflowModel):
    candidate_id: Name
    disposition: Literal["acceptable", "reject"]
    functional_modules: dict[Name, list[Name]]
    reason: str = Field(min_length=1)


class ArchitectureReview(WorkflowModel):
    candidates: list[ArchitectureReviewEntry]
    ranking: list[Name]


class ConditionalReads(WorkflowModel):
    when_defined: list[Name] = Field(default_factory=list)
    when_undefined: list[Name] = Field(default_factory=list)


class NativeBlock(Block):
    responsibility_ids: list[Name]
    required_reads: list[Name] = Field(default_factory=list)
    required_reads_by_macro: dict[Name, ConditionalReads] = Field(default_factory=dict, exclude_if=lambda value: not value)
    required_writes: list[Name] | None = None
    combinational_writes: list[Name] = Field(default_factory=list)
    instance_stub: str = ""
    owned_state_ids: list[str] = Field(default_factory=list)
    obligation_ids: list[Name] = Field(default_factory=list)


class NativeSkeleton(Skeleton):
    blocks: list[NativeBlock] = Field(min_length=1)
    obligations: list[Obligation] = Field(default_factory=list)


class ModuleContract(WorkflowModel):
    """The public planning unit for module-context runs.

    The host may retain a private compatibility skeleton for static checks, but
    this DTO deliberately has no fragment, block, or dispatch fields.  It is the
    only planning artifact presented to module generation.
    """
    schema_version: str = "rtl_module_contract_v1"
    module: Name
    header: str = Field(min_length=1)
    declarations: str = ""
    goal: str = Field(min_length=1)
    requirement_refs: list[str] = Field(default_factory=list)
    source_refs: list[str] = Field(default_factory=list)
    child_modules: list[Name] = Field(default_factory=list)
    child_instances: list[str] = Field(default_factory=list)
    state_ownership: dict[str, list[str]] = Field(default_factory=dict)
    temporal_rules: list[dict] = Field(default_factory=list)
    read_signals: list[Name] = Field(default_factory=list)
    write_signals: list[Name] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    pending_risks: list[dict] = Field(default_factory=list)


class ModulePlan(WorkflowModel):
    """One implementation plan per complete module."""
    schema_version: str = "rtl_module_plan_v1"
    module: Name
    contract_path: str
    context_path: str
    validation_path: str
    generation_unit: Literal["module"] = "module"


class FunctionalSkeleton(NativeSkeleton):
    functional_block_ids: list[Name]


class ExpectedContract(WorkflowModel):
    protocol_fingerprint: str | None = Field(None, exclude_if=lambda v: v is None)
    block: NativeBlock
    frame: str
    interfaces: str
    headers: str
    source_refs: list[str]
    obligations: list[Obligation]
    combinational_outputs: list[Name] = Field(default_factory=list)
    workflow_version: str


class DispatchBlock(WorkflowModel):
    id: Name
    output: str
    binding: str
    contract: ExpectedContract
    diagnostic: dict | None = None


class GenerationDispatch(WorkflowModel):
    dispatch_id: str
    module_id: Name
    plan_revision: str
    skill_fingerprint: str
    header: str
    declarations: str
    blocks: list[DispatchBlock] = Field(min_length=1)
    obligations: list[Obligation]
    split_obligations: list[Name]
    group_reason: str
    dependencies: dict[Name, dict[str, str]]
    interfaces: dict[Name, str]
    sources: dict
    requirements: list[Requirement]
    graph_context: list[dict] = Field(default_factory=list)
    neighbor_evidence: list[dict] = Field(default_factory=list, exclude_if=lambda v: not v)
    graph_index: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    signal_contracts: list[dict] = Field(default_factory=list, exclude_if=lambda v: not v)
    shared_protocols: list[dict] = Field(default_factory=list, exclude_if=lambda v: not v)
    interface_paths: list[PathEvidence] = Field(default_factory=list, exclude_if=lambda v: not v)
    integration_role: dict | None = Field(None, exclude_if=lambda v: v is None)
    pending_checks: list[dict] = Field(default_factory=list, exclude_if=lambda v: not v)
    granularity: str | None = Field(None, exclude_if=lambda v: v is None)
    ownership: dict | None = Field(None, exclude_if=lambda v: v is None)


class AcceptedFragment(WorkflowModel):
    status: Literal["accepted"] = "accepted"
    input_fingerprint: str
    expected: ExpectedContract
    code_fingerprint: str
    observed: dict
    attempt_id: str


class AssemblyHandoff(WorkflowModel):
    schema_version: str
    run_id: str
    plan_revision: str
    plan_fingerprint: str
    status: Literal["ready", "degraded"] = "ready"
    module_order: list[Name]
    generation_unit: Literal["module", "legacy_fragment"] = "legacy_fragment"
    accepted_modules: dict[Name, dict[str, str]] = Field(default_factory=dict)
    # Fragment records remain for explicit legacy_fragment runs.  Module runs
    # use module_status and accepted_modules instead.
    accepted_fragments: dict[Name, dict[Name, dict[str, str]]] = Field(default_factory=dict)
    module_status: dict[Name, dict] = Field(default_factory=dict)
    report_path: str
    snapshot_path: str
    snapshot_fingerprint: str
    files: dict[str, str]
    pending_verification_obligations: list[dict]
    unresolved: list[str] = Field(default_factory=list)
    degraded_fragments: dict[Name, dict[Name, dict]] = Field(default_factory=dict)
