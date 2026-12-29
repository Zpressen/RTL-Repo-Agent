"""Schemas for authority facts, temporal behavior, context routing and evidence."""

from typing import Literal

from pydantic import Field

from .workflow import WorkflowModel


AuthorityKind = Literal["spec_fact", "compiler_fact", "planner_decision", "hypothesis"]


class AuthorityFact(WorkflowModel):
    id: str
    kind: str
    value: dict | str | int | float | bool | None = None
    authority: AuthorityKind
    source_refs: list[str] = Field(default_factory=list)
    fingerprint: str = ""


class TemporalRule(WorkflowModel):
    id: str
    state: str = ""
    trigger: str = ""
    priority: int = Field(0, ge=0)
    sample_at: str = "unknown"
    hold_until: str = "unknown"
    latency: str = "unknown"
    next_state: str = ""
    updates: list[str] = Field(default_factory=list)
    holds: list[str] = Field(default_factory=list)
    outputs: dict[str, str] = Field(default_factory=dict)
    authority: AuthorityKind = "planner_decision"
    source_refs: list[str] = Field(default_factory=list)
    verification_targets: list[str] = Field(default_factory=list)


class TemporalTransition(WorkflowModel):
    rule_id: str
    current_state: str
    trigger: str
    next_state: str
    priority: int = Field(0, ge=0)
    updates: list[str] = Field(default_factory=list)
    holds: list[str] = Field(default_factory=list)


class ModuleContextRequirement(WorkflowModel):
    kind: str
    query: str
    mandatory: bool = False
    authority: AuthorityKind = "planner_decision"
    source_refs: list[str] = Field(default_factory=list)
    graph_path: list[str] = Field(default_factory=list)
    reason: str = ""
    risk: float = Field(0.0, ge=0)
    token_budget: int = Field(0, ge=0)


class ContextItem(WorkflowModel):
    kind: str
    identity: str
    value: dict | list | str | int | float | bool | None = None
    mandatory: bool = False
    score: float = 0.0
    source_refs: list[str] = Field(default_factory=list)
    authority: AuthorityKind = "planner_decision"


class ModuleContextPack(WorkflowModel):
    schema_version: str = "module_context_pack_v1"
    module: str
    plan_revision: str
    context_fingerprint: str
    requirements: list[dict] = Field(default_factory=list)
    authority_facts: list[AuthorityFact] = Field(default_factory=list)
    temporal_rules: list[TemporalRule] = Field(default_factory=list)
    items: list[ContextItem] = Field(default_factory=list)
    receipts: dict = Field(default_factory=dict)


class ContextConflict(WorkflowModel):
    kind: str
    identity: str
    left: dict | str | None = None
    right: dict | str | None = None
    source_refs: list[str] = Field(default_factory=list)
    severity: Literal["soft", "hard"] = "hard"
    resolution: str = ""


class ContextGateReport(WorkflowModel):
    schema_version: str = "context_gate_report_v1"
    module: str
    plan_revision: str
    status: Literal["pass", "fail"]
    missing: list[str] = Field(default_factory=list)
    conflicts: list[ContextConflict] = Field(default_factory=list)
    recommended_queries: list[str] = Field(default_factory=list)
    authority_violations: list[str] = Field(default_factory=list)


class FailureEvidence(WorkflowModel):
    schema_version: str = "failure_evidence_v1"
    test: str
    module: str = ""
    first_divergence_cycle: int | None = Field(None, ge=0)
    signal: str = ""
    expected: str = ""
    actual: str = ""
    driver_ast: str = ""
    fanin: list[str] = Field(default_factory=list)
    related_requirements: list[str] = Field(default_factory=list)
    related_temporal_rules: list[str] = Field(default_factory=list)
    classification: str = "unknown"
    confidence: float = Field(0.0, ge=0, le=1)
    source_refs: list[str] = Field(default_factory=list)
    evidence_fingerprint: str = ""


class ModuleCandidate(WorkflowModel):
    schema_version: str = "module_candidate_v1"
    candidate_id: str
    module: str
    plan_revision: str
    code_fingerprint: str
    context_fingerprint: str
    status: Literal["generated", "static_pass", "verification_pass", "rejected", "selected", "provisional"] = "generated"
    static_report: dict = Field(default_factory=dict)
    verification_report: dict = Field(default_factory=dict)
    observed_contract: dict = Field(default_factory=dict)
    evidence_fingerprints: list[str] = Field(default_factory=list)
    session_id: str = ""
    turn: int = 0
    failure_class: str = ""


class PlanRevisionRequest(WorkflowModel):
    schema_version: str = "plan_revision_request_v1"
    module: str
    plan_revision: str
    reason: str
    classifications: list[str] = Field(default_factory=list)
    evidence: list[FailureEvidence] = Field(default_factory=list)
    affected_modules: list[str] = Field(default_factory=list)
    status: Literal["pending", "accepted", "rejected", "applied"] = "pending"
