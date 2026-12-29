"""Host-owned module planning, generation, and verification for native Codex.

The module-context method uses complete modules as its only active generation
unit.  Fragment helpers remain below for frozen legacy cases.
"""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, replace
import fcntl
import hashlib
from itertools import groupby
import json
import logging
import os
from pathlib import Path
import re
import time
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError, create_model

from zerorepo.experiments.rtl_temporal_checks import E203_TEMPORAL_CHECKS
from zerorepo.rtl_impl.artifact_layout import ArtifactLayout
from zerorepo.rtl_impl.codex_debug.provider_bridge import TRANSIENT_FAILURES
from zerorepo.rtl_impl.kg_agent import implementation, interface_evidence
from zerorepo.rtl_impl.kg_agent.task_view import GUIDANCE
from zerorepo.rtl_impl.planning_version import (
    MODULE_FLOW_VERSION, NATIVE_PLANNING_VERSION, PlanningEnvironmentError, StructureUnavailable, require_case_version,
)
from zerorepo.rtl_impl.port_contracts import MarkdownPort, ansi_module_ports, interface_contract_errors, specification_ports

from . import adaptive, behavior, coordination, skeleton_metadata
from .context_compiler import compact_module_context, compile_module_context, context_gate, estimate_context_tokens
from .planning_consistency import authority_ledger, compile_spec_facts, hard_conflicts
from .architecture_rollout import boundary_pilot, pilot_selection_key, rollout_report
from .temporal_verifier import check_temporal_rules
from .failure_evidence import make_failure_evidence
from .planning_revision import make_revision_request
from .schemas.workflow import InitialArchitecture, NativeBlock, ScopedResponsibility
from .agents.global_defines import ensure_header_prefix, read_global_defines_manifest
from .agents.stage5_agent import fragment_dependencies, fragment_issues
from .agents.stage6_merge_agent import assembly_issues
from .runtime import MODULE_SKILL_PATH, PLANNING_SKILL_PATH, SKILL_PATH, CodexRuntime, import_outputs
from .schemas.common import PlannerTaskInput
from .schemas.compact import ModuleResult, PipelineResult, TaskIndex
from .schemas.observed import ObservedModuleContract
from .schemas.context import ModuleCandidate
from .schemas.workflow import (
    FRAGMENT_OBLIGATION_CHECKS, AcceptedFragment, ArchitectureProposals, ArchitectureReview, AssemblyHandoff,
    ExpectedContract, FunctionalSkeleton, ModuleEvidence,
    GenerationDispatch, NativeArchitecture, NativeModule, NativeResult, NativeSkeleton, NativeTask, ResponsibilityEdge,
    ResponsibilityUnit, SemanticEdge, SpecificationAnalysis, WorkflowSettings, ModuleContract, ModulePlan,
)
from .utils.artifact_store import atomic_write_json, atomic_write_text
from .utils.compact_planning import (
    Issue, SourceIndex, apply_replacements, architecture_issues, at_path, coupled_handshake_edges, dump,
    fingerprint, frame_constants, frame_symbols, group_fragments, order_graph, repair_scope, skeleton_issues,
)
from .utils.compiler_check import active_header_definitions, active_header_macros, check_compiler
from .utils.contract_analysis import analyze_rtl, driven_net_signals
from .utils.local_repair import strict_json
from .verification_interface import (
    build_verification_interface_manifest,
    preprocess_verilog_conditionals,
    probe_verification_interface,
)


class WorkflowIncomplete(RuntimeError):
    """A controller gate failed or its bounded repairs were exhausted."""


class RetryProducer(Exception):
    """Repeat assembly after invalidating the confirmed child driver of a failed check."""


class ContractBlocked(WorkflowIncomplete):
    """A confirmed functional contradiction survived bounded retries."""


class InterfaceConflict(ContractBlocked):
    def __init__(self, conflicts):
        super().__init__("Frozen interface cannot implement an assigned requirement")
        self.conflicts = conflicts


class PlanningCheckExhausted(WorkflowIncomplete):
    def __init__(self, stage, issues):
        self.stage = stage
        self.issues = issues
        super().__init__(f"{stage} did not pass after bounded attempts: " + "; ".join(issues))


CHECK_REPAIR_LIMIT = 2
MIN_REPO_FUNCTIONAL_MODULES = 2


def _source_excerpts(sources, chars=1800):
    """Keep planning JSON small while preserving full sections on disk."""
    limit = max(0, int(chars))
    return {str(ref): (str(text)[:limit] if limit else "")
            for ref, text in sorted((sources or {}).items())}

MODULE_HARD_GATE_KINDS = frozenset({
    "schema", "fixed_interface", "port_direction", "protocol_width",
    "protocol_declaration", "duplicate_declaration", "multiple_driver",
    "undeclared_shared_signal", "clock_reset_structure", "compile_error",
})


def _module_gate_hard(row):
    """Classify only deterministic structural failures as planning blockers."""
    kind = str(row.get("kind", ""))
    if kind in MODULE_HARD_GATE_KINDS:
        return True
    text = " ".join(str(row.get(key, "")) for key in ("message", "evidence", "reason")).lower()
    return any(token in text for token in (
        "duplicate shared declaration", "multiple driver", "undeclared shared",
        "clock/reset", "compiler rejected", "cannot bind child",
    ))


class ModelEndpointError(PlanningEnvironmentError):
    def __init__(self, result):
        self.failure = result.connection_failure
        super().__init__(result.diagnostics["runtime"])


def raise_environment_error(result):
    if result.connection_failure:
        raise ModelEndpointError(result)
    raise PlanningEnvironmentError(result.diagnostics.get("runtime", "Codex environment unavailable"))


class GenerationExhausted(WorkflowIncomplete):
    def __init__(self, module, accepted, provisional):
        self.accepted = accepted
        self.provisional = provisional
        super().__init__(f"{module}: required fragments could not be accepted: " + ", ".join(provisional))


class AssemblyRejected(WorkflowIncomplete):
    def __init__(self, module, issues):
        self.module = module
        self.issues = issues
        super().__init__(f"{module}: " + "; ".join(issues))


def _read(path, default=None):
    return json.loads(path.read_text()) if path.is_file() else default


@contextmanager
def _exclusive(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Another controller owns this RTL workflow") from exc
        yield


def _require_unique(values, label):
    duplicates = [value for value, count in Counter(values).items() if count > 1]
    return [f"Duplicate {label}: {value}" for value in duplicates]


def _effective_required_reads(block, macros):
    required = list(block.required_reads)
    for name, rule in block.required_reads_by_macro.items():
        required.extend(rule.when_defined if name in macros else rule.when_undefined)
    return list(dict.fromkeys(required))


def _file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _instance_bindings(report):
    return sorted((instance["module"], instance["name"], sorted(
        (pin, re.sub(r"\s+", "", expr)) for pin, expr in instance["ports"].items()
    )) for instance in report.instances)


ASSEMBLY_STRUCTURE_CHECKS = {"assembly_structure", "check_assembly_structure"}


def _host_assembly_block(block, skeleton):
    obligations = [item for item in skeleton.obligations if block.id in item.roles]
    return (block.kind == "combinational" and not (block.reads or block.writes or block.owned_state_ids)
            and block.depends_on and obligations
            and all(item.phase == "assembly" and item.check_id in ASSEMBLY_STRUCTURE_CHECKS
                    for item in obligations))


def _assembly_evidence(obligation, skeleton, accepted, observed):
    if obligation.check_id in ASSEMBLY_STRUCTURE_CHECKS:
        return True
    if obligation.check_id != "state_register_assembly":
        return False
    blocks = [block for block in skeleton.blocks if block.kind == "instance" and block.id in obligation.roles]
    merged = {(item["module"], item["name"]): item["ports"] for item in observed.instances}
    for block in blocks:
        instances = accepted[block.id]["observed"]["instances"]
        if not instances:
            return False
        for item in instances:
            ports = item["ports"]
            if (not {"lden", "dnxt", "qout", "clk", "rst_n"} <= ports.keys()
                    or ports["clk"].strip() != "clk" or ports["rst_n"].strip() != "rst_n"
                    or merged.get((item["module"], item["name"])) != ports):
                return False
    return bool(blocks)


def _clock_events(events):
    aliases = {
        "rising edge": "posedge",
        "falling edge": "negedge",
        "asynchronous active-high": "posedge",
        "asynchronous active-low": "negedge",
    }
    canonical = []
    for item in events:
        event = " ".join(item.split())
        labeled = re.fullmatch(r"([A-Za-z_][\w$]*)\s*:\s*(.+)", event)
        if labeled and (edge := aliases.get(labeled[2].lower())):
            canonical.append(f"{edge} {labeled[1]}")
            continue
        wrapper = re.fullmatch(r"@\s*\((.+)\)", event)
        combined = [" ".join(part.split()) for part in re.split(r"\s+or\s+|,", wrapper[1] if wrapper else event)]
        if all(re.fullmatch(r"(?:posedge|negedge) [A-Za-z_][\w$]*", part) for part in combined):
            canonical.extend(combined)
        else:
            canonical.append(event)
    return list(dict.fromkeys(canonical))


def _skeleton_repair(previous, diagnostics):
    """Scope unambiguous diagnostics to an existing field or block."""
    if not previous or not diagnostics:
        return None
    raw = previous.get("output/module_skeleton.json")
    if raw is None:
        return None
    locations = [re.match(r"^(header|declarations|(?:blocks|obligations)(?:\.\d+)?): ", issue)
                 for issue in diagnostics]
    if not all(locations):
        return None
    candidate = strict_json(raw)
    issues = [Issue(tuple(int(part) if part.isdigit() else part for part in match[1].split(".")), issue)
              for match, issue in zip(locations, diagnostics)]
    scope = repair_scope(candidate, issues)
    return candidate, scope


def ready_snapshot(root, *, allow_degraded=False):
    """Resolve and verify the immutable, host-published first RTL candidate."""
    root = Path(root).resolve()
    report = _read(root / "generate/metadata/assembly_handoff.json", {})
    status = report.get("status")
    if status != "ready" and not (allow_degraded and status == "degraded"):
        return None
    report = dump(AssemblyHandoff.model_validate(report))
    if bool(report["unresolved"]) != (status == "degraded"):
        raise ValueError("RTL handoff has inconsistent unresolved diagnostics")
    gate = _read(root / "plan/stage4/planning_gate_report.json", {})
    marker = _read(root / "plan/state/planning_version.json", {})
    revision = report["plan_revision"]
    expected_snapshot = root / "generate/snapshots" / revision / ("degraded" if status == "degraded" else "first") / "rtl"
    snapshot = root / report["snapshot_path"]
    planning_fallback = gate.get("status") == "degraded" and status == "degraded"
    if (not re.fullmatch(r"[0-9a-f]{64}", revision) or snapshot.resolve() != snapshot or snapshot != expected_snapshot
            or report.get("schema_version") != NATIVE_PLANNING_VERSION or marker.get("run_id") != report.get("run_id")
            or (gate.get("status") not in {"pass", "pending"} and not planning_fallback)
            or gate.get("plan_fingerprint") != revision
            or report.get("plan_fingerprint") != revision):
        raise ValueError("Invalid RTL snapshot location or workflow identity")
    frozen_plan = _read(root / "plan/revisions" / revision / "plan.json", {})
    if fingerprint(frozen_plan) != revision or (planning_fallback and not frozen_plan.get("planning_fallback")):
        raise ValueError("Frozen RTL planning fingerprint mismatch")
    files = {}
    for path in snapshot.rglob("*"):
        if path.is_symlink() or (not path.is_file() and not path.is_dir()):
            raise ValueError("Invalid entry in frozen RTL snapshot")
        if path.is_file():
            files[path.relative_to(snapshot).as_posix()] = _file_hash(path)
    if not files or files != report["files"] or fingerprint(files) != report["snapshot_fingerprint"]:
        raise ValueError("Frozen RTL snapshot fingerprint mismatch")
    return snapshot


class NativePlannerRunner:
    def __init__(self, *, output_root, settings, llm_config=None, debug_config=None,
                 kg_service=None, kg_mode="disabled", runtime=None, binary="codex", logger=None):
        self.root = Path(output_root).resolve()
        self.layout = ArtifactLayout(self.root)
        self.policy = WorkflowSettings.from_config(settings)
        self.v2 = self.policy.method in {"adaptive_v2", "module_context_v1"}
        self.settings = self.policy.native_runtime
        self.current_plan = {}
        self.integration_roles = {}
        self.coordinated = self.feedback = self.use_peers = False
        self.accepted_ports = {}
        self.interface_request = None
        self.endpoint_feedback = None
        self.runtime = runtime or CodexRuntime(llm_config, binary=binary)
        self.state = self.root / "plan/state/native"
        self.debug_config = debug_config
        self.graph = None
        self.kg_service = kg_service
        self.kg_mode = kg_mode
        self.logger = logger or logging.getLogger(__name__)
        self.deadline = None
        self.stage5_recovery = {}
        self.active_public_macros = None
        self.stage5_single_recovery = {}
        self.module_generation_skill = ""
        self.verification_interface_manifest = {}
        self.fast_module = False

    def _save(self, relative, value):
        atomic_write_json(self.root / relative, value)

    def _attempts(self):
        records = []
        for path in sorted((self.state / "attempts").glob("*/attempt.json")):
            record = _read(path)
            if record.get("reason") == "environment" and "connection_failure" not in record:
                result = _read(path.parent / "result.json", {})
                failure = result.get("connection_failure")
                if failure is None:
                    # Older checkpoints saved relay failures as text only.
                    match = re.fullmatch(r"Codex model connection failed: (\w+) \(HTTP (\d+|None)\)",
                                         result.get("diagnostics", {}).get("runtime", ""))
                    if match:
                        failure = {"kind": match[1], "http_status": None if match[2] == "None" else int(match[2])}
                record["connection_failure"] = failure
            records.append(record)
        return records

    def _remaining(self, key, *, check_repair=False):
        records = [entry for entry in self._attempts() if key in entry["keys"]
                   and bool(entry.get("check_repair")) == check_repair]
        # A module-context turn edits the same candidate workspace.  Its
        # budget is therefore counted as bounded repair turns instead of the
        # legacy one-shot attempt limit.
        if self.v2 and not check_repair and key.startswith("module_generation/"):
            maximum = self.policy.generation.module_max_turns
            if len(records) >= maximum:
                return 0
            seconds = self.policy.generation.module_turn_timeout_seconds
            return max(0, min(seconds, self.deadline - time.time())) if self.deadline else seconds
        if self.v2 and key.startswith(("stage5/", "revise/", "assembly/")):
            if check_repair and key.startswith("revise/"):
                return 0
            records.sort(key=lambda row: row["started_at"])
            if key.startswith("stage5/"):
                output = f"output/{key.rsplit('/', 1)[-1]}/fragment.v"
                records = [{**r, "outputs_written": int(output in r["delivered_outputs"])}
                           if "delivered_outputs" in r else r for r in records]
                seconds = adaptive.next_budget(records, self.policy, self.settings.task_timeout_seconds)
                if self.coordinated and records and records[-1].get("reason") == "timeout" and not records[-1].get("outputs_written"):
                    # Reserve part of the same recovery budget for a singleton if the smaller group times out.
                    recoveries = [r for r in records if r.get("recovery")]
                    if not recoveries and len(records[-1]["keys"]) > 2:
                        seconds /= 2
                    elif len(recoveries) == 1 and len(recoveries[0]["keys"]) > 1:
                        seconds = max(0, self.policy.generation.recovery_seconds - recoveries[0]["elapsed"])
            else:
                maximum = self.policy.contract.max_refinement_rounds if key.startswith("revise/") else 2
                seconds = self.policy.generation.local_seconds if len(records) < maximum else 0
            return max(0, min(seconds, self.deadline - time.time())) if self.deadline else seconds
        if check_repair:
            return self._time_left(records, self.settings.task_timeout_seconds, CHECK_REPAIR_LIMIT,
                                   waive_empty_interruptions=False)
        if key in self.stage5_single_recovery.get("keys", ()):
            recovered = [entry for entry in records if entry.get("single_block_recovery")]
            return self._time_left(recovered, self.stage5_single_recovery["seconds"], 1)
        extra = self.stage5_recovery.get("extra_seconds", 0) if key in self.stage5_recovery.get("keys", ()) else 0
        return self._time_left(records, self.settings.task_timeout_seconds + extra, self.settings.max_attempts_per_task,
                               waive_empty_interruptions=key.startswith("stage5/"))

    def _time_left(self, records, seconds, max_attempts, *, waive_empty_interruptions=True):
        seconds -= sum(entry["elapsed"] for entry in records)
        if self.deadline is not None:
            seconds = min(seconds, self.deadline - time.time())
        used = 0
        for entry in records:
            if entry.get("outputs_written") == 0:
                if (entry.get("connection_failure") or {}).get("kind") in TRANSIENT_FAILURES:
                    continue
                if waive_empty_interruptions and entry.get("reason") == "interrupted":
                    continue
            used += 1
        if used >= max_attempts:
            return 0
        return max(0, seconds)

    def _reserve(self, task, keys, *, input_fingerprint=None, check_repair=False):
        timeout = min(self._remaining(key, check_repair=check_repair) for key in keys)
        if not self.v2 and task.operation == "stage5" and len(keys) > 1:
            timeout = min(timeout, self.settings.task_timeout_seconds / 3)
        if timeout <= 0:
            raise WorkflowIncomplete(f"Agent budget exhausted for {', '.join(keys)}")
        attempt = self.state / "attempts" / uuid4().hex
        record = {
            "keys": keys, "input_fingerprint": input_fingerprint or fingerprint(task.context),
            "outputs": list(task.outputs), "started_at": time.time(), "elapsed": timeout,
            "timeout": timeout, "status": "running",
        }
        if task.context.get("interface_revision"):
            record["interface_parent"] = task.context["interface_revision"]["parent"]
        if self.v2 and task.operation == "stage5":
            prior = sorted((a for a in self._attempts() if keys[0] in a["keys"]), key=lambda a:a["started_at"])
            if prior and prior[-1].get("reason") == "timeout":
                last = prior[-1]
                if not last.get("outputs_written") or ("delivered_outputs" in last and task.outputs[0] not in last["delivered_outputs"]):
                    record["recovery"] = True
        if check_repair:
            record["check_repair"] = True
        if len(keys) == 1 and keys[0] in self.stage5_single_recovery.get("keys", ()):
            record["single_block_recovery"] = True
        if task.operation == "stage5" and task.context.get("blocks"):
            diag = task.context["blocks"][0].get("diagnostic") or {}
            self._save("plan/state/native/progress.json", {"module":task.context["module_id"],
                "granularity":task.context.get("granularity","fixed_fragment"), "keys":keys,
                "history_size":diag.get("history_size",0), "best":diag.get("best","-"),
                "pending":sum(o["phase"]=="verification" for o in task.context.get("obligations", ()))})
        atomic_write_json(attempt / "attempt.json", record)
        self._save(attempt.relative_to(self.root) / "request.json", task.model_dump(exclude={"images", "headers", "skill"}))
        return attempt, record

    def _empty_stage5_timeouts(self, module=None, *, grouped_only=True):
        for path in (self.state / "attempts").glob("*/attempt.json"):
            record = _read(path)
            keys = record["keys"]
            prefix = f"stage5/{module}/" if module else "stage5/"
            if not keys or (grouped_only and len(keys) < 2) or not all(key.startswith(prefix) for key in keys):
                continue
            result = _read(path.with_name("result.json"), {})
            if result.get("reason") == "timeout" and not result.get("outputs"):
                yield path.parent.name, record

    def _load_stage5_recovery(self):
        path = self.state / "stage5_recovery.json"
        self.stage5_recovery = _read(path, {})
        if self.stage5_recovery or os.environ.get("ZEROREPO_RTL_NATIVE_RECOVERY") != "1":
            return
        exhausted = [(attempt, record) for attempt, record in self._empty_stage5_timeouts()
                     if record["timeout"] >= self.settings.task_timeout_seconds]
        self.stage5_recovery = {
            "keys": sorted({key for _, record in exhausted for key in record["keys"]}),
            "attempts": sorted(attempt for attempt, _ in exhausted),
            "extra_seconds": max(1, self.settings.task_timeout_seconds // 2),
            "max_fragments_per_dispatch": 3,
        }
        atomic_write_json(path, self.stage5_recovery)

    def _load_single_block_recovery(self):
        path = self.state / "stage5_single_recovery.json"
        self.stage5_single_recovery = _read(path, {})
        if self.stage5_single_recovery or os.environ.get("ZEROREPO_RTL_STAGE5_SINGLE_RECOVERY") != "1":
            return
        blockers = {}
        for report in (self.root / "generate/metadata/fragments").glob("*.json"):
            for block, row in _read(report, {}).items():
                if row.get("budget_exhausted"):
                    blockers[f"stage5/{report.stem}/{block}"] = {
                        "dispatch_failure": row.get("dispatch_failure"), "issues": row.get("issues", []),
                    }
        if blockers:
            self.stage5_single_recovery = {"keys": sorted(blockers), "blockers": blockers,
                                           "seconds": max(1, self.settings.task_timeout_seconds // 2)}
            atomic_write_json(path, self.stage5_single_recovery)

    def _execute(self, task, reservation, kg_session=None, workspace=None):
        attempt, record = reservation
        start = time.monotonic()
        try:
            # Test runtimes and legacy adapters do not accept the optional
            # workspace parameter.  Only the native Codex runtime receives it.
            native_workspace = workspace if isinstance(self.runtime, CodexRuntime) else None
            if kg_session is None and native_workspace is None:
                result = self.runtime.invoke(task, attempt, record["timeout"])
            elif native_workspace is None:
                result = self.runtime.invoke(task, attempt, record["timeout"], kg_session=kg_session)
            elif kg_session is None:
                result = self.runtime.invoke(task, attempt, record["timeout"], workspace=native_workspace)
            else:
                result = self.runtime.invoke(task, attempt, record["timeout"],
                                            kg_session=kg_session, workspace=native_workspace)
        except PlanningEnvironmentError as exc:
            work = Path(workspace) if workspace is not None else attempt / "work"
            outputs, diagnostics = import_outputs(work, task.outputs)
            result = NativeResult(outputs=outputs, diagnostics={**diagnostics, "runtime": str(exc)}, reason="environment")
        if result.reason != "exited" or result.exit_code:
            self.logger.warning("Codex task %s ended with %s (%s); diagnostics in %s",
                                task.task_id, result.reason, result.exit_code, attempt)
        if task.operation == "stage5" and (self.coordinated or (
                self.graph and self.graph.semantic and self.graph.policy.generation)):
            conflicts = [dict(output=name, **row) for name, code in result.outputs.items()
                         for row in interface_evidence.reported_conflicts(code)]
            if conflicts:
                if self.coordinated:
                    module = task.context["module_id"]
                    blocks = {b["id"]: NativeBlock.model_validate(b)
                              for b in self.current_plan["skeletons"][module]["blocks"]}
                    outputs = {b["output"]: blocks[b["id"]] for b in task.context["blocks"]}
                    for row in conflicts:
                        if self.feedback:
                            action, proof = self._report_decision(row, module, outputs[row["output"]])
                            row["classification"] = {"revise": "PLAN_CONFLICT", "retry": "LOCAL_RETRY",
                                                     "pending": "EVIDENCE_MISSING"}[action]
                            row["host_evidence"] = proof
                            continue
                        confirmed = coordination.confirmed_report(
                            row, self.current_plan, module, outputs[row["output"]], self.references)
                        row["classification"] = "PLAN_CONFLICT" if confirmed else "EVIDENCE_MISSING"
                atomic_write_json(attempt / "interface_conflicts.json", {
                    "module": task.context["module_id"], "revision": task.context["plan_revision"],
                    "conflicts": conflicts})
        value = result.model_dump()
        atomic_write_json(attempt / "result.json", value)
        atomic_write_json(attempt / "attempt.json", {**record, "elapsed": time.monotonic() - start, "status": "ended",
                          "reason": result.reason, "outputs_written": len(result.outputs),
                          "delivered_outputs": sorted(result.outputs), "connection_failure": result.connection_failure})
        if kg_session and self.graph and self.graph.enhanced and self.kg_mode == "required" and not self.graph.available:
            raise PlanningEnvironmentError("Required planning knowledge graph failed during task execution")
        return result, attempt

    def _recover_attempts(self):
        from zerorepo.experiments.common import is_alive, terminate_tree

        for path in (self.state / "attempts").glob("*/attempt.json"):
            record = _read(path)
            if record["status"] != "running":
                continue
            identity = _read(path.parent / "process.json")
            if identity and is_alive(identity):
                terminate_tree(identity)
            result = _read(path.parent / "result.json")
            if result is None:
                outputs, diagnostics = import_outputs(path.parent / "work", record["outputs"])
                result = NativeResult(outputs=outputs, diagnostics=diagnostics, reason="interrupted").model_dump()
                atomic_write_json(path.parent / "result.json", result)
            elapsed = max(0, min(record["timeout"], time.time() - record["started_at"]))
            atomic_write_json(path, {**record, "status": "ended", "elapsed": elapsed, "reason": result["reason"],
                                     "outputs_written": len(result["outputs"]), "delivered_outputs": sorted(result["outputs"])})

    def _past_results(self, key, input_fingerprint):
        for path in (self.state / "attempts").glob("*/attempt.json"):
            record = _read(path)
            if key in record["keys"] and record["input_fingerprint"] == input_fingerprint:
                result = _read(path.parent / "result.json")
                if result:
                    yield record["started_at"], NativeResult.model_validate(result), path.parent

    def _plan_task(self, stage, context, schema, validate, *, instruction, images=False, fallback=None, budget_key=None,
                   metadata=None):
        adaptive_skeleton = self.v2 and stage.startswith("stage3/")
        budget_key = budget_key or stage
        coordinated = self.coordinated and stage.startswith(("stage3/", "stage3_boundary/"))
        models = schema
        if coordinated:
            module = self._kg_module(context)
            models = {key: create_model("Planned" + model.__name__, __base__=model,
                                        evidence=(ModuleEvidence, ModuleEvidence())) for key, model in schema.items()}
            ids = set(context["module"]["responsibility_ids"])
            edges = [e for e in self.planning_edges if {e["producer"], e["consumer"]} & ids]
            if role := context.get("integration_role"):
                edges = coordination.integration_edges(role, self.planning_edges)
                instruction += (
                    " This module integrates children. Use only " + role["id"] + " in every block's "
                    "responsibility_ids. The child groups are context, never parent-owned behavior. "
                    "Cite the connected child requirements on instance blocks and the relevant requirements "
                    "on adapters. Cover the integration requirements across the blocks. Use no new storage. "
                    "For paths, ports may name declared interconnect nets as well as public ports.")
            neighbors = {u for e in edges for u in (e["producer"], e["consumer"])} - ids
            adjacent = [m for m, units in self.module_units.items() if neighbors.intersection(units)]
            shared_names = {e["signal"] for e in edges}
            for e in edges:
                spec = e.get("semantics") or {}
                shared_names.update((spec.get("producer_port"), spec.get("consumer_port")))
            context = {**context, "dependencies": edges, "skill_fingerprint": fingerprint(self.planning_skill),
                       "neighbor_protocols": {n: [p for p in self.module_evidence[n]["protocols"]
                                                  if p["signal"] in shared_names]
                                              for n in adjacent if n in self.module_evidence}}
            if self.interface_request:
                request = self.interface_request
                # A revised boundary is a new task. The per-group ledger still allows only one launch.
                budget_key = f"interface_revision/{request['parent']}/{stage}"
                previous_plan = request["base"]
                instruction += (
                    " This is a joint interface revision. You may add internal data or handshake ports beyond "
                    "the original connection list to close the reported gaps. Keep the public top unchanged. "
                    "Use the same names as already revised neighbors, preserve payload formats and give "
                    "separate control signals their own ports. Record a path with the original signal and "
                    "requirement for each local missing_path or agent_report, including equivalent routes.")
                context["interface_revision"] = {
                    "parent": request["parent"], "conflicts": request["conflicts"], "module": module,
                    "previous": dict(previous_plan["skeletons"][module],
                                     declarations=previous_plan["original_declarations"][module]),
                    "protocols": coordination.local_definitions(module, previous_plan["shared_protocols"]),
                    "endpoints": {n: self.planned_interfaces.get(n, previous_plan["interfaces"][n])
                                  for n in request["affected"]}}
            instruction = "Use $rtl-skeleton-planning from .agents/skills/rtl-skeleton-planning/SKILL.md. " + instruction
        files = {f"output/{name}.json": TypeAdapter(model) for name, model in models.items()}
        base = {**context, "outputs": {name: adapter.json_schema() for name, adapter in files.items()}}
        allowed_sources = context.get("sources", context.get("_source_files", {}))
        if isinstance(allowed_sources, dict):
            base["allowed_source_refs"] = sorted(allowed_sources)
            if context.get("_source_files"):
                base["source_lookup"] = {
                    "catalog": "input/source_catalog.json",
                    "directory": "input/sources/",
                    "instruction": "Read only the source section needed for the current decision.",
                }
                instruction += (
                    " Full source sections are available under input/sources/<ref>.md. "
                    "Use the short sources excerpts for orientation and open only the relevant full section "
                    "when a required fact is not present in the excerpt. Do not print the entire source bundle."
                )
            if stage.startswith("stage3/"):
                instruction += (
                    " Cite only source IDs listed in allowed_source_refs. Do not infer or copy a source ID "
                    "from a neighboring responsibility. If a required fact is absent, report it as unresolved "
                    "and request the host to route that evidence through the dependency protocol."
                )
        if self.graph is not None and (not self.v2 or self.policy.knowledge_graph.planning):
            base.update(self.graph.task_context(stage, self._kg_module(context), context))
            if self.graph.enhanced and self.graph.available and stage.startswith("stage3"):
                instruction += GUIDANCE
        accepted_path = self.state / "planning" / stage / "accepted.json"
        if coordinated and self.endpoint_feedback:
            feedback = self.endpoint_feedback
            budget_key = f"endpoint_repair/{self.interface_request['parent']}/{stage}"
            accepted_path = self.state / "planning" / "endpoint_repair" / stage / "accepted.json"
            base["endpoint_feedback"] = feedback
            instruction += (
                " The parent could not connect a newly proposed handshake. The actual revised peer headers "
                "are in interface_revision.endpoints. Preserve unrelated pins and routes. In the leaf, "
                "withdraw unsupported extra pins and their protocol definitions if the required behavior "
                "is carried by existing controls. Use only real sources of failure/completion in the spec. "
                "Do not require a peer to add ports or invent a new completion code. Document any equivalent "
                "route under the original conflict signal and requirement. In the parent, adapt the supplied "
                "parent_candidate to the corrected leaf, remove obsolete nets and update evidence and roles. "
                "Use only parent-assigned requirements on blocks. Cite child requirements on paths only.")
        key = fingerprint(base)
        if coordinated and context["neighbor_protocols"]:
            # The fingerprint already covers these peer protocols and the case binds the
            # frozen source index. Revalidate old candidates against the same excerpts.
            protocol_sources = {}
            for group in context["neighbor_protocols"].values():
                for protocol in group:
                    for ref in protocol["source_refs"]:
                        if ref in self.references and ref not in context["sources"]:
                            protocol_sources.setdefault(protocol["signal"], set()).add(ref)
            if protocol_sources:
                base["protocol_sources"] = {signal: sorted(ids) for signal, ids in protocol_sources.items()}
                context = {**context, "protocol_sources": base["protocol_sources"]}
                base["protocol_excerpts"] = {ref: self.references[ref]
                                             for ref in sorted(set.union(*protocol_sources.values()))}
                instruction += (" You may also cite protocol_excerpts for the matching signal listed "
                                "in protocol_sources. Keep path citations linked to their requirements.")
        joint_parent = bool(coordinated and self.interface_request and adaptive_skeleton
                            and context["module"]["children"])
        if coordinated and self.interface_request:
            # The parent digest already binds the dependency/requirement table and the case marker
            # binds source contents. Retain that identity so a stopped revision can be revalidated.
            supplement = coordination.revision_sources(context, self.interface_request["base"], self.references)
            context = {**context, "revision_evidence": supplement}
            base["revision_evidence"] = supplement
            if any(issue["kind"] == "missing_path" for issue in request["conflicts"]):
                # A missing dependency may have no edge to its producer yet. Include
                # the available sibling outputs without granting new edit permissions.
                siblings = {child for parent in context.get("parents", []) for child in parent["children"]}
                siblings.update(context["module"]["children"])
                base["available_outputs"] = {
                    name: {pin: port["width"] for pin, port in interface_evidence.port_map(
                        self.planned_interfaces.get(name, previous_plan["interfaces"][name])).items()
                           if port["direction"] == "output"}
                    for name in sorted(siblings - {module})}
                instruction += (" Check available_outputs for a real source before adding a producer port. "
                                "Route any new consumer pin in the parent and record its binding. "
                                "Record a path on a leaf only when that leaf produces or consumes the signal. "
                                "A sibling mentioned in the joint request should report only its own endpoints.")
            if joint_parent:
                # The previous parent fingerprint commits to the original plan. These
                # hints describe the current child decisions, not the old conflicts.
                base["child_routes"] = {
                    child: [p for p in self.module_evidence[child]["paths"]
                            if p["route"] in ("missing", "equivalent") or
                            any(x["module"] == child and x.get("signal") == p["signal"]
                                for x in request["conflicts"])]
                    for child in context["module"]["children"]}
                base["child_handshakes"] = {
                    child: [p for p in self.module_evidence[child]["protocols"]
                            if p["handshake"] and p["handshake"] != "unknown"
                            and any(p["signal"] in row["ports"] for row in routes)]
                    for child, routes in base["child_routes"].items()}
                instruction += (
                    " Read child_routes for the revised endpoints' intended adapters and handshakes. "
                    "Close each missing child route with named peer bindings and a parent path under the "
                    "same signal name. Old conflicts describe the prior revision, not current endpoints. "
                    "Use real consumers for payloads and requests. Reroute an existing child output to a "
                    "private net and add a combinational selection block when a public port is shared. "
                    "Do not omit required reads, drop events or tie handshake inputs to constants to pass "
                    "validation. Explain cancellation/acceptance timing from the sources. Cite each local "
                    "conflict with its exact signal and requirement, adding paths for multiple requirements.")
            instruction += (" For joint paths you may cite revision_evidence.requirements and "
                            "revision_evidence.sources. Keep your block assignments local.")
        frozen_header = None
        if joint_parent and module == self.interface_request["base"]["analysis"]["top_module"]:
            frozen_header = self.interface_request["base"]["skeletons"][module]["header"]
            instruction += (" The host restores the original public header before validation. A request "
                            "payload must reach its real destination, not just its own ready logic.")
        saved = _read(accepted_path)
        if saved and saved.get("data_fingerprint") and saved["input"] == key:
            if saved["data_fingerprint"] != fingerprint(saved["data"]):
                raise ValueError(f"Frozen planning task was modified: {stage}")
            if "metadata_fingerprint" in saved and fingerprint(saved.get("metadata")) != saved["metadata_fingerprint"]:
                raise ValueError(f"Frozen planning evidence was modified: {stage}")
            values = {name: adapter.validate_python(saved["data"][name]) for name, adapter in files.items()}
            if frozen_header is None or values["output/module_skeleton.json"].header == frozen_header:
                if coordinated:
                    self.module_evidence[module] = dump(next(iter(values.values())).evidence)
                return values

        def inspect(result, validator):
            errors = [message for key, message in result.diagnostics.items() if key != "runtime"]
            values = {}
            for name, adapter in files.items():
                if name not in result.outputs:
                    errors.append(f"Missing {name}")
                    continue
                try:
                    data = strict_json(result.outputs[name])
                    if frozen_header is not None and isinstance(data, dict) and "header" in data:
                        # The original top header is host-owned. Recompile every binding
                        # against it, including candidates replayed from older checkpoints.
                        data["header"] = frozen_header
                    if adaptive_skeleton and schema.get("module_skeleton") is FunctionalSkeleton and isinstance(data, dict):
                        data.setdefault("functional_block_ids", [])
                    values[name] = adapter.validate_python(data)
                except (ValueError, ValidationError) as exc:
                    errors.append(f"{name}: {exc}")
            if not errors:
                errors = validator(values)
            if coordinated and values and len(values) == len(files):
                evidence = dump(next(iter(values.values())).evidence)
                if joint_parent and all(skeleton_metadata.wiring_issue(e) for e in errors):
                    errors.extend(coordination.parent_route_errors(evidence, context))
                errors.extend(coordination.path_errors(evidence, context))
            if not errors and base.get("signal_contracts") and stage.startswith(("stage3/", "stage3_boundary/")):
                output = values.get("output/boundary.json") or values["output/module_skeleton.json"]
                errors = interface_evidence.boundary_errors(
                    self._kg_module(context), output.header, base["signal_contracts"], compare_peers=not coordinated,
                    children=context["module"]["children"] if coordinated else (),
                    public_ports={p["name"]: p["direction"] for p in context.get("ports", [])})
            return values, errors

        def accept(values, *, method="validated"):
            if coordinated:
                self.module_evidence[module] = dump(next(iter(values.values())).evidence)
            outputs = {name: adapter.dump_python(values[name], mode="json") for name, adapter in files.items()}
            atomic_write_json(accepted_path, {"input": key, "data": outputs,
                                              "data_fingerprint": fingerprint(outputs), "method": method,
                                              **({"metadata": metadata, "metadata_fingerprint": fingerprint(metadata),
                                                  "source_attempt": attempt.name}
                                                 if adaptive_skeleton else {})})
            return values

        previous = None
        errors = []
        # Any durable result can be rechecked before spending another launch.
        past = sorted(self._past_results(budget_key, key), key=lambda item: item[0], reverse=True)
        frame_recovery = (coordinated and adaptive_skeleton and not self.interface_request
                          and os.environ.get("ZEROREPO_RTL_NATIVE_RECOVERY") == "1")
        recovery_key = f"frame_repair/{module}" if frame_recovery else None
        if frame_recovery:
            past = [*self._past_results(recovery_key, key), *past]
        wiring_key = f"wiring_repair/{budget_key}"
        citation_key = f"citation_repair/{budget_key}"
        legacy_wiring = False
        if joint_parent:
            past = [*self._past_results(wiring_key, key), *self._past_results(citation_key, key), *past]
        misattributed_frame = False
        candidates = [(result, attempt) for _, result, attempt in past]
        best_rank = None
        if adaptive_skeleton:
            def prior_rank(item):
                result, attempt_dir = item
                issues = _read(attempt_dir / "gate.json", {}).get("issues")
                return skeleton_metadata.candidate_rank(issues or [], bool(result.outputs) and issues is not None)
            candidates.sort(key=prior_rank)
        fallback_candidates = []
        while True:
            recovered = bool(candidates)
            if recovered:
                result, attempt = candidates.pop(0)
            else:
                # One joint revision per conflict group. A rejected payload can still use the
                # normal validation-only repairs before a revised endpoint has been accepted.
                revising = coordinated and self.interface_request is not None
                launched = False
                if revising:
                    launched = any(a.get("interface_parent") == self.interface_request["parent"]
                                   and budget_key in a["keys"] for a in self._attempts())
                    if launched and not (errors and previous):
                        break
                check_repair = (budget_key == recovery_key or (revising and launched)
                                or self._remaining(budget_key) <= 0)
                citations_only = (coordinated and adaptive_skeleton and previous and errors and
                                  all(skeleton_metadata.citation_issue(e) for e in errors))
                if joint_parent and citations_only:
                    budget_key = citation_key
                    check_repair = True
                if check_repair and self._remaining(budget_key, check_repair=True) <= 0:
                    if frame_recovery and misattributed_frame and budget_key != recovery_key:
                        budget_key = recovery_key
                    elif (legacy_wiring and budget_key not in (wiring_key, citation_key)
                          and os.environ.get("ZEROREPO_RTL_NATIVE_RECOVERY") == "1"):
                        budget_key = wiring_key
                    else:
                        break
                    if self._remaining(budget_key, check_repair=True) <= 0:
                        break
                repair = _skeleton_repair(previous, errors) if stage.startswith("stage3/") else None
                patch_instruction = ""
                if previous and best_rank and not best_rank[0] and (
                        citations_only or joint_parent and any(skeleton_metadata.wiring_issue(e) for e in errors)):
                    original = strict_json(previous["output/module_skeleton.json"])
                    fields = [("evidence",)] if citations_only else skeleton_metadata.wiring_scope(original)
                    repair = original, fields
                    patch_instruction = (
                        ' Return the full corrected skeleton or {"replacements":[{"path":["evidence"],'
                        '"value":{...}}]} with complete values for changed fields in repair_scope. '
                        'Preserve the header, all valid connections and existing working routes. '
                        'Keep block roles and evidence synchronized with any adapter changes.')
                if adaptive_skeleton and previous and not repair:
                    original = strict_json(previous["output/module_skeleton.json"])
                    fields = skeleton_metadata.annotation_scope(original, errors)
                    if fields and not check_repair:
                        repair = original, fields
                        patch_instruction = (' For this metadata repair the output file may instead contain '
                                             '{"replacements":[{"path":["blocks",0,"requirement_refs"],"value":["R1"]}]}. '
                                             'Use only paths in repair_scope. Keep valid references and all other fields.')
                task = NativeTask(
                    task_id=stage, operation=stage, instruction=instruction + (
                        "\nRead input/task.json. Write exactly its declared JSON files, matching each schema. "
                        "Keep accepted entities intact when applying diagnostics. Work only with these inputs; "
                        "the host performs verification. Finish once the JSON files are ready.") + patch_instruction,
                    context={**base, "diagnostics": errors, "previous_candidate": previous,
                             **({"repair_scope": repair[1]} if repair else {})},
                    outputs=tuple(files), images=self.images if images else {}, headers=self.headers,
                    skill=self.planning_skill if coordinated else None,
                    skill_name="rtl-skeleton-planning" if coordinated else None,
                )
                result, attempt = self._execute(task, self._reserve(task, [budget_key], input_fingerprint=key,
                                                check_repair=check_repair),
                                                self._kg_for(stage, task.context, []))
            if result.reason == "environment" and not result.outputs:
                if not recovered:
                    raise_environment_error(result)
                continue
            request = _read(attempt / "request.json", {}).get("context", {})
            if request.get("repair_scope") and "output/module_skeleton.json" in result.outputs:
                path = "output/module_skeleton.json"
                original = strict_json(request["previous_candidate"][path])
                scope = [tuple(parts) for parts in request["repair_scope"]]
                try:
                    repaired = strict_json(result.outputs[path])
                    if adaptive_skeleton:
                        if (joint_parent and recovered and scope == [("blocks",)]
                                and any(skeleton_metadata.wiring_issue(e) for e in request.get("diagnostics", []))
                                and isinstance(repaired, dict) and "blocks" in repaired):
                            scope = [p for p in skeleton_metadata.wiring_scope(original) if p[0] in repaired]
                            legacy_wiring = True
                        if (coordinated and recovered and isinstance(repaired, dict)
                                and not any(parts[0] in {"header", "declarations"} for parts in scope if parts)
                                and any("RTL compiler rejected fragment" in d for d in request.get("diagnostics", []))):
                            # Older checkpoints attributed a shared frame failure to every instance.
                            # Reproduce it independently before admitting the corrected declarations.
                            frame = original["header"] + "\n" + original.get("declarations", "") + "\nendmodule"
                            options = self._compiler_options(context["interfaces"], f"plan/state/compiler/{module}/frame")
                            if check_compiler(frame, **options)["status"] == "fail":
                                misattributed_frame = True
                                header = check_compiler(original["header"] + "\nendmodule", **options)
                                field = "header" if header["status"] == "fail" else "declarations"
                                if field in repaired:
                                    scope.append((field,))
                        scoped = skeleton_metadata.apply_patch(original, repaired, scope)
                    else:
                        replacement = {"replacements": [{"path": parts, "value": at_path(repaired, parts)} for parts in scope]}
                        scoped = apply_replacements(original, replacement, scope)
                    result.outputs[path] = json.dumps(scoped, ensure_ascii=False)
                except (KeyError, IndexError, TypeError, ValueError):
                    result.outputs[path] = json.dumps(original, ensure_ascii=False)
            values, candidate_errors = inspect(result, validate)
            gate_path = attempt / "gate.json"
            prior_gate = _read(gate_path, {})
            prior_issues = prior_gate.get("issues")
            history = prior_gate.get("previous_issues", [])
            if prior_issues is not None and prior_issues != candidate_errors:
                history = [*history, prior_issues]
            atomic_write_json(gate_path, {"issues": candidate_errors, "previous_issues": history})
            if not candidate_errors:
                if result.reason == "interrupted" and not recovered:
                    raise KeyboardInterrupt
                return accept(values)
            if fallback and result.outputs:
                fallback_candidates.append((_read(attempt / "attempt.json")["started_at"], result, attempt))
            if adaptive_skeleton:
                rank = skeleton_metadata.candidate_rank(candidate_errors, len(values) == len(files))
                if coordinated:
                    rank = (rank[0], any(i.startswith(("header:", "declarations:")) for i in candidate_errors), *rank[1:])
                if result.outputs and (best_rank is None or rank < best_rank or rank == best_rank and not recovered):
                    best_rank = rank
                    previous, errors = result.outputs, candidate_errors
                elif not previous:
                    errors = candidate_errors
            elif not recovered or (not previous and result.outputs):
                previous, errors = result.outputs, candidate_errors
            elif not errors:
                errors = candidate_errors
            if result.reason == "environment" and not recovered:
                raise_environment_error(result)
            if result.reason == "interrupted" and not recovered:
                raise KeyboardInterrupt
        fallback_candidates.sort(key=lambda entry: entry[0], reverse=True)
        if adaptive_skeleton:
            fallback_candidates.sort(key=lambda entry: prior_rank(entry[1:]))
        for _, result, attempt in fallback_candidates:
            values, fallback_errors = inspect(result, fallback)
            if not fallback_errors:
                return accept(values, method="validated_fallback")
        failure = PlanningCheckExhausted(stage, errors or ["No valid candidate was delivered"])
        if (joint_parent and not self.endpoint_feedback and previous and best_rank and not best_rank[0]
                and any(skeleton_metadata.wiring_issue(e) for e in errors)):
            candidate = strict_json(previous["output/module_skeleton.json"])
            if frozen_header:
                candidate["header"] = frozen_header
            pins = []
            options = self._compiler_options(context["interfaces"], f"plan/state/compiler/{module}/feedback")
            coordination.bindings(module, candidate, options, connections=pins)
            eligible = [n for n in context["module"]["children"] if n in self.interface_request["affected"]
                        and previous_plan["indices"][n] == [adaptive.WHOLE]]
            endpoint = coordination.orphan_endpoint(pins, errors, previous_plan["interfaces"], eligible)
            if endpoint:
                failure.endpoint_feedback = dict(endpoint, parent_candidate=candidate)
        raise failure

    def _analysis(self, required_top):
        names = ("spec_analysis", "responsibility_units", "responsibility_graph")
        references = set(self.references)

        def inspect(values):
            analysis, units, edges = [values[f"output/{name}.json"] for name in names]
            requirements = {item.id: set(item.source_refs) for item in analysis.requirements}
            issues = _require_unique([item.id for item in analysis.requirements], "requirement")
            issues += _require_unique([unit.id for unit in units], "responsibility")
            issues += _require_unique([state for unit in units for state in unit.owned_state_ids], "state owner")
            if required_top and analysis.top_module != required_top:
                issues.append(f"Required top is {required_top}, got {analysis.top_module}")
            if any(not item.text.strip() or not item.source_refs for item in analysis.requirements):
                issues.append("Every requirement must have text and a source reference")
            covered = set().union(*requirements.values())
            excluded = set(analysis.excluded_sources)
            if (missing := references - covered - excluded):
                issues.append(f"Source sections without a requirement or exclusion: {sorted(missing)}")
            if (unknown := (covered | excluded) - references):
                issues.append(f"Unknown source references: {sorted(unknown)}")
            if any(not reason.strip() for reason in analysis.excluded_sources.values()) or covered & excluded:
                issues.append("Exclusions must explain unused sections and cannot exclude a covered section")
            unit_ids = {unit.id for unit in units}
            for unit in units:
                if set(unit.requirement_ids) - requirements.keys() or set(unit.source_refs) - references:
                    issues.append(f"Invalid requirement or source reference in responsibility {unit.id}")
                else:
                    requirement_sources = set().union(*(requirements[ref] for ref in unit.requirement_ids))
                    if not requirement_sources.intersection(unit.source_refs):
                        issues.append(f"Responsibility {unit.id} needs a source linked to an assigned requirement")
            assigned = {ref for unit in units for ref in unit.requirement_ids}
            if (missing := requirements.keys() - assigned):
                issues.append(f"Requirements with no responsibility: {sorted(missing)}")
            for edge in edges:
                if {edge.producer, edge.consumer} - unit_ids or set(edge.source_refs) - references:
                    issues.append(f"Invalid dependency {edge.producer} -> {edge.consumer}")
            issues += _require_unique([(e.producer, e.consumer, e.kind, e.signal) for e in edges], "responsibility edge")
            return issues

        repo = self.task.rtl_flow == "repo"
        semantic = self.graph and self.graph.semantic and self.graph.policy.planning and self.graph.available
        edge_model = SemanticEdge if semantic else ResponsibilityEdge
        result = self._plan_task(
            "stage1", {"sources": _source_excerpts(self.references, chars=0), "_source_files": self.references,
                       "boundary": self.boundary, "top": required_top,
                       **({"minimum_functional_modules": self.policy.architecture.min_functional_modules if self.v2 else MIN_REPO_FUNCTIONAL_MODULES} if repo else {})},
            dict(zip(names, (SpecificationAnalysis, list[ScopedResponsibility if self.v2 else ResponsibilityUnit], list[edge_model]))),
            inspect, images=True, instruction=(
                ("Separate source-backed mandatory_behavior from implementation_assumptions. Defer speculative internal "
                 "register names, local FSM encoding and inferred read sets. " if self.v2 else "") +
                ("For each concrete shared signal supply semantics. Distinguish specification and planned choices "
                 "with origin and cite source_refs. Coordinate encoding, widths, fields, polarity, clocks, sample, "
                 "hold and handshake. Leave unknowns unspecified. Set producer_port and consumer_port only for "
                 "required endpoint names, never for abstract dependencies. " if semantic else "") +
                "Analyze the RTL specification and assign concise stable IDs R1, U1, etc. "
                "Extract mandatory functional requirements with source IDs, roles, reset, hold, latency and dependencies. "
                "A source can be excluded only with a concrete reason. When a public interface is fixed, preserve it. "
                "Assign owned_state_ids only to clocked or latched storage, with one owner per state. "
                "A combinational next-state value or other combinational signal is a dependency, even if declared reg. "
                "For a strong dependency requiring co-location leave split_condition empty. "
                "For a safe split specify the shared protocol and timing required across the boundary. "
                "Keep bidirectional ready/valid, flush/replay, stall/hold and same-cycle replacement "
                "responsibilities in one generated module unless the split is independently verifiable "
                "with a complete state-transition contract." + (
                    " For repository planning, identify independent functional responsibilities wherever supported "
                    "by the specification so real module boundaries can be evaluated. Keep integration duties "
                    "separate from the behavior they connect." if repo else "")
            ),
        )
        return tuple(result[f"output/{name}.json"] for name in names)

    def _architecture(self, analysis, units, edges):
        top = analysis.top_module
        if self.task.rtl_flow == "module":
            architecture = NativeArchitecture(modules=[NativeModule(
                name=top, goal="Implement the fixed module boundary", responsibility_ids=[u.id for u in units],
                requirement_refs=[r.id for r in analysis.requirements],
            )])
            return architecture, {"fixed_boundary": True, "reason": "One externally fixed module interface"}

        forbidden = {*self.boundary.get("external_modules", ()), *self.boundary.get("dependency_interfaces", {}),
                     *(Path(header).stem for header in self.headers)}
        by_id = {unit.id: unit for unit in units}

        def evaluate(proposals):
            rows, signatures, eligible_signatures = [], set(), set()
            for index, proposal in enumerate(proposals, 1):
                candidate = proposal.architecture
                errors = [issue.message for issue in architecture_issues(
                    candidate, top=top, requirements=analysis.requirements, forbidden=forbidden)]
                placements = {unit_id: module.name for module in candidate.modules for unit_id in module.responsibility_ids}
                errors += _require_unique([uid for m in candidate.modules for uid in m.responsibility_ids], "responsibility placement")
                if placements.keys() != by_id.keys():
                    errors.append("Responsibility placement must cover exactly the frozen responsibility IDs")
                for module in candidate.modules:
                    if self.coordinated and not module.responsibility_ids and not module.children:
                        errors.append(f"Leaf {module.name} has no responsibility or child to integrate")
                    refs = {ref for uid in module.responsibility_ids if uid in by_id for ref in by_id[uid].requirement_ids}
                    if refs != set(module.requirement_refs):
                        errors.append(f"Module {module.name} requirement references differ from its assigned responsibilities")
                for edge in edges:
                    if (edge.kind == "strong" and not edge.split_condition
                            and placements.get(edge.producer) != placements.get(edge.consumer)):
                        errors.append(f"Unresolved strong coupling: {edge.producer} -> {edge.consumer}")
                # A bidirectional ready/valid protocol has a same-cycle state
                # dependency. Keeping its producer and consumer in separate
                # generated modules makes the boundary responsible for both
                # sides of the handshake and repeatedly causes temporal
                # coverage failures during Stage 3. Force the architecture
                # proposal to co-locate these responsibilities or emit an
                # explicit reviewable fallback.
                if self.policy.architecture.co_locate_high_risk_handshakes:
                    handshake_pairs = coupled_handshake_edges([dump(edge) for edge in edges])
                else:
                    handshake_pairs = []
                for pair, left, right in handshake_pairs:
                    if placements.get(pair[0]) != placements.get(pair[1]):
                        errors.append(
                            f"High-risk bidirectional handshake {pair[0]} <-> {pair[1]} must be co-located; "
                            f"signals {left.get('signal', '')!r} and {right.get('signal', '')!r} share "
                            "same-cycle valid/ready, flush, replay or hold behavior")
                groups = {m.name: tuple(sorted(m.responsibility_ids)) for m in candidate.modules}
                signature = fingerprint(sorted((m.name == top, groups[m.name],
                    sorted(groups.get(child, ()) for child in m.children)) for m in candidate.modules))
                signatures.add(signature)
                for name, ids in proposal.functional_modules.items():
                    if not ids or len(set(ids)) != len(ids) or not set(ids) <= set(groups.get(name, ())):
                        errors.append(f"Functional responsibilities for {name} must be distinct and assigned to that module")
                if len(proposal.functional_modules) < (self.policy.architecture.min_functional_modules if self.v2 else MIN_REPO_FUNCTIONAL_MODULES):
                    errors.append(f"Repository architecture requires at least {MIN_REPO_FUNCTIONAL_MODULES} functional modules")
                if not errors:
                    if signature in eligible_signatures:
                        errors.append("Duplicate architecture")
                    eligible_signatures.add(signature)
                rows.append({"id": f"C{index}", **dump(proposal), "issues": errors})
            return rows, len(signatures)

        def inspect_proposals(values):
            rows, distinct = evaluate(values["output/architecture_candidates.json"].candidates)
            errors = []
            if distinct < (self.policy.architecture.fallback_candidates if self.v2 else 2):
                errors.append("Provide at least two distinct responsibility groupings or hierarchies")
            if all(row["issues"] for row in rows):
                errors.extend(f"{row['id']}: {issue}" for row in rows for issue in row["issues"])
            return errors

        context = {"top": top, "analysis": dump(analysis), "units": [dump(u) for u in units],
                   "dependencies": [dump(edge) for edge in edges], "boundary": self.boundary,
                   "sources": _source_excerpts(self.references, chars=0), "_source_files": self.references,
                   "minimum_functional_modules": self.policy.architecture.min_functional_modules if self.v2 else MIN_REPO_FUNCTIONAL_MODULES}
        feedback = []
        if self.v2 and self.policy.architecture.mode == "adaptive":
            try:
                first = self._plan_task("initial_architecture", context, {"architecture_candidates": InitialArchitecture},
                    lambda values: [], instruction="Design ONE hierarchy. Each responsibility occurs once. "
                    "List each module's exact union of requirements, named children, and connections. "
                    "functional_modules maps at least two modules to their own functional responsibility IDs, "
                    "excluding wrappers. Co-locate inseparable responsibilities.")["output/architecture_candidates.json"]
                rows, _ = evaluate(first.candidates)
                item = rows[0]
                risk = item["issues"] + adaptive.risks(item, self.policy.architecture)
                self._save("plan/stage2/initial.json", {"proposal": item, "risks": risk})
                if not risk:
                    return first.candidates[0].architecture, {"selection_method": "single_checked",
                        "selection": item["id"], "functional_modules": item["functional_modules"]}
                feedback = [{"candidate": item, "reason": "; ".join(risk)}]
            except PlanningCheckExhausted as exc:
                feedback = [{"reason": str(exc)}]
                self._save("plan/stage2/initial.json", {"risks": feedback})
        for round_number in (1, 2):
            suffix = "" if round_number == 1 else "/2"
            proposals = self._plan_task(
                f"stage2{suffix}", {**context, "round": round_number, "review_feedback": feedback},
                {"architecture_candidates": ArchitectureProposals}, inspect_proposals, budget_key="stage2",
                instruction=("Propose at least two implementable RTL module hierarchies with distinct responsibility "
                             "groupings or parent-child structure. Use the review feedback when present. Allocate every "
                             "frozen responsibility exactly once. Each module's requirement_refs are exactly the union "
                             "for its responsibilities. Preserve required externally specified modules and keep fixed "
                             "dependencies external. For each proposal, functional_modules maps generated module names "
                             "to assigned responsibility IDs that implement real stateful or combinational behavior "
                             "in that module. Include at least minimum_functional_modules such modules. A top can count "
                             "when it implements behavior. Exclude wiring, instance-only wrappers and constants."),
            )["output/architecture_candidates.json"]
            rows, _ = evaluate(proposals.candidates)
            eligible = {row["id"]: row for row in rows if not row["issues"]}
            review_path = f"plan/stage2/rounds/{round_number}.json"
            review_input = {**context, "round": round_number, "candidates": list(eligible.values())}
            candidate_pilots = {}
            candidate_pilot_keys = {}
            if (self.policy.method == "module_context_v1" or self.policy.generation.granularity == "module") \
                    and self.policy.architecture_rollout.mode != "off":
                for candidate_id, row in eligible.items():
                    pilot = rollout_report(candidate_id=candidate_id,
                                           architecture=NativeArchitecture.model_validate(row["architecture"]),
                                           units=units, edges=edges)
                    candidate_pilot_keys[candidate_id] = pilot_selection_key(pilot)
                    should_pilot = (self.policy.architecture_rollout.mode == "always"
                                    or pilot.get("score", {}).get("high_risk"))
                    if should_pilot:
                        candidate_architecture = NativeArchitecture.model_validate(row["architecture"])
                        def compile_boundary(module_name, frame, child_interfaces, *, candidate_id=candidate_id):
                            options = self._compiler_options(
                                child_interfaces,
                                f"plan/stage2/architecture_rollouts/candidates/{candidate_id}/{module_name}",
                            )
                            return check_compiler(frame, **options)
                        pilot["pilot"]["boundary"] = boundary_pilot(
                            architecture=candidate_architecture, units=units, top_module=top,
                            fixed_header=self.boundary.get("target_interface", ""),
                            compile_fn=compile_boundary,
                        )
                        pilot["pilot_input"]["boundary_compiled"] = pilot["pilot"]["boundary"]["compile"]
                        pilot["pilot_input"]["unresolved_endpoints"] = pilot["pilot"]["boundary"]["unresolved_endpoints"]
                        pilot["pilot_input"]["parent_adapter_estimate"] = pilot["pilot"]["boundary"]["parent_adapter_estimate"]
                        candidate_pilot_keys[candidate_id] = pilot_selection_key(pilot)
                        candidate_pilots[candidate_id] = pilot
                        self._save(f"plan/stage2/architecture_rollouts/candidate_{candidate_id}.json", pilot)
                if candidate_pilots:
                    review_input["architecture_pilots"] = {
                        candidate_id: {
                            "selection_key": pilot_selection_key(pilot),
                            "score": pilot["score"], "pilot_input": pilot["pilot_input"],
                            "recommendation": pilot["pilot_input"]["recommendation"],
                        } for candidate_id, pilot in candidate_pilots.items()
                    }
            candidate_fingerprint = fingerprint(review_input["candidates"])

            def inspect_review(values):
                review = values["output/architecture_review.json"]
                reviewed_ids = [entry.candidate_id for entry in review.candidates]
                errors = _require_unique(reviewed_ids, "reviewed candidate")
                if eligible.keys() != set(reviewed_ids):
                    errors.append("Review each eligible candidate ID exactly once")
                acceptable = set()
                for entry in review.candidates:
                    if entry.candidate_id not in eligible:
                        continue
                    claimed = eligible[entry.candidate_id]["functional_modules"]
                    if not entry.reason.strip():
                        errors.append(f"{entry.candidate_id}: Give a reason grounded in the responsibilities and interfaces")
                    for name, ids in entry.functional_modules.items():
                        if not ids or len(set(ids)) != len(ids) or not set(ids) <= set(claimed.get(name, ())):
                            errors.append(f"{entry.candidate_id}: Invalid verified functional responsibilities for {name}")
                    if entry.disposition == "acceptable":
                        acceptable.add(entry.candidate_id)
                        if len(entry.functional_modules) < MIN_REPO_FUNCTIONAL_MODULES:
                            errors.append(f"{entry.candidate_id}: Acceptable candidates require at least "
                                          f"{MIN_REPO_FUNCTIONAL_MODULES} verified functional modules")
                errors += _require_unique(review.ranking, "ranked candidate")
                if set(review.ranking) != acceptable:
                    errors.append("Rank all and only the acceptable candidate IDs")
                return errors

            round_report = {"candidates": rows, "candidate_fingerprint": candidate_fingerprint,
                            **({"candidate_pilots": candidate_pilots} if candidate_pilots else {})}
            if _read(self.root / review_path, {}).get("candidate_fingerprint") != candidate_fingerprint:
                self._save(review_path, round_report)
            review = self._plan_task(
                f"stage2/review{suffix}", review_input, {"architecture_review": ArchitectureReview}, inspect_review,
                budget_key="stage2/review",
                instruction=("Independently review the supplied candidates against the frozen requirements, "
                             "responsibilities and dependency evidence. Keep candidate IDs and designs intact. For each "
                             "candidate, confirm only claimed modules and responsibilities that implement actual stateful "
                             "or combinational behavior, such as protocol control, decoding or datapath computation. "
                             "Exclude wiring, pass-through, constants and pure integration. Reject candidates below "
                             "minimum_functional_modules or with unsuitable boundaries. Explain each decision using the "
                             "specific responsibilities, interfaces, clock domains and logic concentration. Rank the "
                             "acceptable candidates best first using those qualities. An empty ranking means all were "
                             "rejected. Apply the same standard to a sole eligible candidate. When an architecture "
                             "pilot reports protocol merge_groups or unresolved endpoints, treat them as boundary "
                             "risk evidence and favor a candidate that closes the same protocol cluster with fewer "
                             "cross-module handshakes and adapters."),
            )["output/architecture_review.json"]
            round_report["review"] = dump(review)
            self._save(review_path, round_report)
            if review.ranking:
                ranking = list(review.ranking)
                if candidate_pilots:
                    review_rank = {candidate_id: index for index, candidate_id in enumerate(ranking)}
                    chosen_id = min(ranking, key=lambda candidate_id: (
                        candidate_pilot_keys.get(candidate_id, (10**9, 10**9, 10**9, 10**9)),
                        review_rank[candidate_id],
                    ))
                else:
                    chosen_id = ranking[0]
                chosen = eligible[chosen_id]
                verified = next(entry for entry in review.candidates if entry.candidate_id == chosen["id"])
                return NativeArchitecture.model_validate(chosen["architecture"]), {
                    "selection_method": "llm_review_with_host_pilot" if candidate_pilots else "llm_review",
                    "selection": chosen["id"], "review_round": round_number,
                    "functional_modules": verified.functional_modules,
                    **({"pilot_selection_key": pilot_selection_key(candidate_pilots[chosen["id"]])}
                       if chosen["id"] in candidate_pilots else {}),
                    **round_report,
                }
            feedback = [{"candidate": eligible[entry.candidate_id], "reason": entry.reason}
                        for entry in review.candidates]
        raise PlanningCheckExhausted("stage2/review", [f"{row['candidate']['id']}: {row['reason']}" for row in feedback])

    def _skeleton(self, module, parents, units, edges, registry, analysis, described_ports, functional_ids=()):
        boundary = self.boundary
        interface = boundary.get("target_interface", "") if module.name == analysis.top_module else ""
        unit_map = {unit.id: unit for unit in units if unit.id in module.responsibility_ids}
        role = self.integration_roles.get(module.name) if self.coordinated else None
        if self.coordinated and not unit_map:
            raise WorkflowIncomplete(f"Stage 2 assigned no implementable responsibility to {module.name}")
        state_owners = {state: unit.id for unit in unit_map.values() for state in unit.owned_state_ids}
        allowed_requirements = {item.id: item for item in analysis.requirements if item.id in module.requirement_refs}
        child_interfaces = {**boundary.get("dependency_interfaces", {}), **{child: registry[child] for child in module.children}}
        child_ports = self._child_ports(child_interfaces)
        options = self._compiler_options(child_interfaces, f"plan/state/compiler/{module.name}")
        metadata = {}
        definitions = None

        def inspect(values, *, reconcile=False):
            nonlocal definitions
            metadata.clear()
            skeleton = values["output/module_skeleton.json"]
            for block in skeleton.blocks:
                block.clock_events = _clock_events(block.clock_events)
            if self.v2:
                adaptive.precheck(skeleton)
            expected_owners = state_owners.copy()
            if reconcile:
                sources = "\n".join(self.sources.documents.values())
                writers = Counter(signal for block in skeleton.blocks for signal in block.writes)
                for block in skeleton.blocks:
                    combinational = block.writes if block.kind == "combinational" else block.combinational_writes
                    for signal in set(combinational) & expected_owners.keys():
                        name = re.escape(signal)
                        explicit_in_spec = re.search(
                            rf"(?i)\b{name}\b`?\s+is\s+(?:combinational\b|"
                            rf"(?:determined|computed|driven|generated) by[^.\n]*\bcombinational\b)|"
                            rf"\bcombinational\b[^.\n]*\b(?:computes|drives|generates|determines)\s+`?{name}\b",
                            sources,
                        )
                        if (writers[signal] != 1 or expected_owners[signal] not in block.responsibility_ids
                                or not explicit_in_spec):
                            continue
                        expected_owners.pop(signal)
                        if signal in block.owned_state_ids:
                            block.owned_state_ids.remove(signal)
            issues = [f"{'.'.join(map(str, issue.path))}: {issue.message}" for issue in skeleton_issues(
                skeleton, name=module.name, requirement_ids=allowed_requirements, interface=interface,
                repair_shared_declarations=True)]
            frame = skeleton.header + "\n" + skeleton.declarations + "\nendmodule\n"
            if described_ports and module.name == analysis.top_module and not interface:
                issues.extend(interface_contract_errors(ansi_module_ports(frame), described_ports, label="Specification top interface"))
            if self.coordinated and module.children:
                # The same declaration error would otherwise be reported once per child and
                # restrict the repair to instance blocks while keeping the broken frame.
                compiled = check_compiler(frame, **options)
                if compiled["status"] == "fail":
                    header_check = check_compiler(skeleton.header + "\nendmodule", **options)
                    field = "header" if header_check["status"] == "fail" else "declarations"
                    return [*issues, *(f"{field}: {message}" for message in compiled["errors"])]
            constants = frame_constants(frame)
            macros = self._active_public_macros() if any(block.required_reads_by_macro for block in skeleton.blocks) else set()
            drivers = constants | {port.name for port in ansi_module_ports(frame)
                                   if port.direction in {"input", "inout"}}
            drivers.update(signal for block in skeleton.blocks for signal in block.writes)
            if functional_ids:
                logic = [block for block in skeleton.blocks if block.writes and (
                    block.kind == "sequential" or (block.kind == "combinational" and set(block.reads) - constants)
                )]
                used_helpers = {dependency for block in logic for dependency in block.depends_on}
                logic.extend(block for block in skeleton.blocks if block.kind == "function" and block.id in used_helpers)
                implementing_blocks = {block.id for block in logic if set(functional_ids).intersection(block.responsibility_ids)}
                witnesses = skeleton.functional_block_ids
                if self.v2:
                    derived = [b.id for b in skeleton.blocks if b.id in implementing_blocks]
                    if witnesses != derived:
                        metadata["functional_block_ids"] = {"original": witnesses, "derived": derived}
                    witnesses = skeleton.functional_block_ids = derived
                if not witnesses or set(witnesses) - implementing_blocks or len(set(witnesses)) != len(witnesses):
                    issues.append(f"{module.name} must plan functional logic for at least one of "
                                  f"{', '.join(functional_ids)}. List unique functional_block_ids identifying "
                                  "implementing sequential or combinational blocks with a write, or functions used "
                                  "by such blocks. Omit wiring, aliases, instance and constant blocks.")
            coverage = {item: set() for item in unit_map}
            owned = [state for block in skeleton.blocks for state in block.owned_state_ids]
            issues += _require_unique(owned, "block state owner")
            state_refinements = {}
            unresolved_states = set(owned)
            for abstract in expected_owners:
                candidates = [actual for actual in unresolved_states
                              if actual == abstract or actual.startswith(abstract + "_")
                              or abstract.startswith(actual + "_")]
                if candidates:
                    for actual in candidates:
                        state_refinements[actual] = abstract
                        unresolved_states.discard(actual)
            if state_refinements:
                metadata["state_refinements"] = state_refinements
            missing = sorted(set(expected_owners) - set(state_refinements.values()))
            extra = sorted(unresolved_states)
            if missing or extra:
                issues.append(f"Block state ownership differs from Stage 1: missing {missing}, extra {extra}. "
                              "Use a state_refinement-compatible name or identify a combinational writer.")
            obligations = {item.id: item for item in skeleton.obligations}
            obligation_indices = {item.id: index for index, item in enumerate(skeleton.obligations)}
            issues += _require_unique([item.id for item in skeleton.obligations], "obligation")
            block_ids = {b.id for b in skeleton.blocks}
            blocks_by_id = {block.id: block for block in skeleton.blocks}
            connected_children = set()
            for index, obligation in enumerate(skeleton.obligations):
                participants = {block.id for block in skeleton.blocks if obligation.id in block.obligation_ids}
                # Models occasionally invert block → role into role → block.
                # Normalize only when the explicit block back-references agree exactly.
                if obligation.roles.keys().isdisjoint(block_ids) and participants:
                    inverse = {bid: ", ".join(role for role, owner in obligation.roles.items() if owner == bid)
                               for bid in participants}
                    role_metadata = {"clock", "reset", "signal", "state", "enable", "output", "next_state"}
                    if all(inverse.values()) and all(owner in participants or role in role_metadata
                                                     for role, owner in obligation.roles.items()):
                        obligation.roles = inverse
                if (obligation.roles.keys() - block_ids or set(obligation.source_refs) - self.references.keys()
                        or (obligation.phase == "fragment" and len(obligation.roles) != 1)):
                    issues.append(f"obligations.{index}: invalid participants, phase or provenance for {obligation.id}. "
                                  "roles maps block IDs to role descriptions, e.g. {sample: producer, compute: consumer}.")
                if any(not role.strip() for role in obligation.roles.values()):
                    issues.append(f"obligations.{index}: empty role in {obligation.id}")
                if obligation.phase == "fragment" and obligation.check_id not in FRAGMENT_OBLIGATION_CHECKS:
                    if reconcile:
                        obligation.phase = "verification"
                        obligation.evidence_required = True
                    else:
                        supported = ", ".join(sorted(FRAGMENT_OBLIGATION_CHECKS))
                        issues.append(f"obligations.{index}: unsupported fragment check {obligation.check_id}. "
                                      f"Use {supported} for fragment checks, or place temporal behavior in "
                                      "verification and set evidence_required to true.")
                elif obligation.phase == "fragment" and len(obligation.roles) == 1:
                    block = blocks_by_id.get(next(iter(obligation.roles)))
                    if block is not None:
                        fields = {"required_reads": block.required_reads or block.required_reads_by_macro,
                                  "required_writes": block.required_writes or block.writes,
                                  "clock_events": block.clock_events}
                        if not fields[obligation.check_id]:
                            issues.append(f"obligations.{index}: {obligation.check_id} needs a corresponding "
                                          f"planned signal or event on {block.id}")
                if (not self.policy.independent_probes and analysis.top_module == "e203_ifu" and obligation.phase == "verification"
                        and obligation.check_id in E203_TEMPORAL_CHECKS):
                    obligation.evidence_required = True
            for index, block in enumerate(skeleton.blocks):
                if role and (block.kind == "sequential" or block.clock_events or block.owned_state_ids):
                    issues.append(f"blocks.{index}: integration cannot introduce storage or clocked behavior")
                if (set(block.responsibility_ids) - unit_map.keys()) or not block.responsibility_ids:
                    if self.v2:
                        issues.append(f"blocks.{index}.responsibility_ids: Invalid responsibility assignment in block "
                                      f"{block.id}: {block.responsibility_ids}. Assign only parent responsibilities "
                                      f"{sorted(unit_map)}. Child instances belong to the parent's integration role.")
                    else:
                        issues.append(f"Invalid responsibility assignment in block {block.id}")
                for unit in set(block.responsibility_ids) & unit_map.keys():
                    coverage[unit].update(block.requirement_refs)
                if any(expected_owners.get(state_refinements.get(state, state)) not in block.responsibility_ids
                       for state in block.owned_state_ids):
                    issues.append(f"Invalid state owner in block {block.id}")
                conditional_reads = {name for rule in block.required_reads_by_macro.values()
                                     for name in [*rule.when_defined, *rule.when_undefined]}
                extra_reads = sorted((set(block.required_reads) | conditional_reads) - set(block.reads))
                extra_writes = sorted(set(block.required_writes or ()) - set(block.writes))
                if extra_reads or extra_writes:
                    issues.append(f"blocks.{index}: {block.id} lists required_reads {extra_reads} or required_writes "
                                  f"{extra_writes} outside reads/writes. Only include module-scope signals and "
                                  "keep each required list a subset of its corresponding shared signal list.")
                elif undriven := set(_effective_required_reads(block, macros)) - drivers:
                    issues.append(f"blocks: required reads in {block.id} lack planned drivers: {sorted(undriven)}")
                role_ids = [oid for oid, ob in obligations.items() if block.id in ob.roles]
                if unmatched := set(block.obligation_ids) - set(role_ids):
                    issues.append(f"blocks.{index}: {block.id} references obligations without a role for that block")
                    for oid in sorted(unmatched & obligation_indices.keys()):
                        issues.append(f"obligations.{obligation_indices[oid]}: add a role for {block.id} "
                                      f"if it participates in {oid}, or remove the block's reference")
                else:
                    block.obligation_ids = role_ids
                combinational = set(block.combinational_writes)
                outside = sorted(combinational - set(block.writes))
                overlap = sorted(combinational.intersection(block.owned_state_ids))
                if outside or overlap:
                    issues.append(f"blocks.{index}: {block.id} has combinational_writes outside writes {outside} "
                                  f"or overlapping owned state {overlap}. Keep clocked storage and combinational writes separate.")
                elif block.kind == "combinational" and block.owned_state_ids:
                    issues.append(f"blocks.{index}: combinational block {block.id} cannot own storage {block.owned_state_ids}")
                elif block.kind != "sequential":
                    block.combinational_writes = []
                if bool(block.instance_stub.strip()) != (block.kind == "instance"):
                    issues.append(f"blocks.{index}: provide a named-port instance_stub for each instance block only")
                if block.kind == "instance" and block.instance_stub.strip():
                    try:
                        problems, observed = fragment_issues(
                            block.instance_stub, skeleton, block, child_ports, required_writes=block.required_writes,
                            **options,
                        )
                    except StructureUnavailable as exc:
                        issues.append(f"blocks.{index}: cannot verify the instance binding: {exc}")
                        continue
                    issues.extend(f"blocks.{index}: {problem.message}" for problem in problems)
                    connected_children.update(instance["module"] for instance in observed.instances)
                    if (not observed.instances or observed.declarations or observed.functions or observed.processes
                            or any(item.operator not in {"instance_input", "instance_output"}
                                   for item in observed.assignments)):
                        issues.append(f"blocks.{index}: instance_stub must consist of named-port instances only")
                    if absent_reads := set(block.required_reads) - set(observed.reads):
                        issues.append(f"blocks.{index}: required inputs absent from instance bindings: {sorted(absent_reads)}")
                    if self.coordinated and self.interface_request:
                        # Validate actual pins even if the reply demotes a read to optional.
                        if dangling := (set(observed.reads) & set(block.reads)) - drivers - set(
                                _effective_required_reads(block, macros)):
                            issues.append(f"blocks: required reads in {block.id} lack planned drivers: {sorted(dangling)}")
            if self.coordinated and self.interface_request and module.children and not issues:
                pins = []
                coordination.bindings(module.name, dump(skeleton), options, connections=pins)
                issues.extend(coordination.unconsumed_handshakes(
                    pins, skeleton, self.module_evidence, self.interface_request["base"]["interfaces"]))
            if not issues and (missing := set(module.children) - connected_children):
                issues.append(f"blocks: planned child modules without an instance binding: {sorted(missing)}")
            for uid, refs in coverage.items():
                missing_refs = set(unit_map[uid].requirement_ids) - refs
                if not self.v2:
                    if missing_refs:
                        issues.append(f"Missing implementation coverage for responsibility {uid}")
                    continue
                assigned = [b for b in skeleton.blocks if uid in b.responsibility_ids]
                for rid in sorted(missing_refs):
                    requirement = allowed_requirements[rid]
                    defaults = skeleton_metadata.configuration_defaults(requirement.text)
                    if assigned and defaults and self.required_headers:
                        if definitions is None:
                            definitions = active_header_definitions(self.required_headers,
                                include_dirs=[str(self.state / "headers")], public_headers=list(self.headers))
                        proof = skeleton_metadata.configuration_evidence(requirement, defaults, definitions, assigned)
                        if proof:
                            metadata.setdefault("configuration", {}).setdefault(uid, {})[rid] = proof
                            continue
                    issues.append(skeleton_metadata.missing_coverage(uid, requirement, assigned))
                # Temporal requirements need a witness on the state-owning
                # block. A combinational adapter referring to R8 cannot prove
                # that valid/hold/flush behavior is implemented by the state
                # that actually stores the instruction.
                for rid in sorted(set(unit_map[uid].requirement_ids) & set(allowed_requirements)):
                    requirement = allowed_requirements[rid]
                    if not re.search(r"(?i)\b(?:valid|hold|flush|replay|stall|ready|transfer|backpressure)\b",
                                     requirement.text):
                        continue
                    owners = [block for block in assigned if block.owned_state_ids]
                    if owners and not any(rid in block.requirement_refs for block in owners):
                        issues.append(
                            f"Temporal requirement {rid} for responsibility {uid} must be referenced by "
                            f"a state-owning block. Current owners are {[block.id for block in owners]}. "
                            "Put the set/clear/hold behavior on the block that owns the valid state.")
            observed = analyze_rtl(frame, full_module=True)
            if observed.instances or observed.assignments:
                issues.append("declarations: remove continuous assignments, procedural logic and instances. "
                              "Place them in blocks and include their actual signals in reads and writes.")
            if not issues and not (self.coordinated and module.children):
                compiled = check_compiler(frame, **options)
                issues.extend(compiled["errors"] if compiled["status"] != "pass" else ())
            return issues

        refs = list(dict.fromkeys(ref for item in allowed_requirements.values() for ref in item.source_refs))
        if role:
            refs = list(dict.fromkeys([*refs, *unit_map[role["id"]].source_refs]))
        routed_sources = self.sources.read(refs)
        result = self._plan_task(
            f"stage3/{module.name}",
            {"module": dump(module), "parents": [dump(parent) for parent in parents],
             "responsibilities": [dump(u) for u in unit_map.values()],
             "dependencies": [dump(edge) for edge in edges if {edge.producer, edge.consumer} & unit_map.keys()],
             "requirements": [dump(r) for r in allowed_requirements.values()],
             "sources": _source_excerpts(routed_sources), "_source_files": routed_sources,
             "interface": interface, "ports": [asdict(port) for port in described_ports] if module.name == analysis.top_module else [],
             "interfaces": child_interfaces, "public_headers": self.headers,
             **({"integration_role": role,
                 "child_requirements": {u.id: u.requirement_ids for u in units if u.id in role["scope"]}}
                if role else {}),
             **({"verified_functional_responsibilities": functional_ids} if functional_ids else {}),
             **({"assembly_replan": replan} if (replan := _read(self.state / "assembly_replan.json", {}).get(module.name)) else {})},
            {"module_skeleton": FunctionalSkeleton if functional_ids else NativeSkeleton},
            inspect, fallback=lambda values: inspect(values, reconcile=True), metadata=metadata,
            budget_key=f"stage3_integration/{module.name}" if role else None,
            instruction=("Produce a module skeleton with header, shared declarations and ordered body blocks. "
                         "Preserve authoritative ports. Shared declarations contain only wire, register and parameter "
                         "declarations. Even a simple alias such as assign a = b must be implemented by a block. "
                         "Use planned parent connections to define a child boundary. When instantiating a child, "
                         "use its exact accepted interface. In each instance block, include the proposed Verilog "
                         "instance statements with named port bindings in instance_stub. The host compiles these "
                         "bindings before freezing the skeleton. Account for each required pin signal in reads or writes. "
                         "Keep shared wire and register declarations in the skeleton and block-local helpers in blocks. "
                         "reads, writes, required_reads and required_writes describe only module-scope signals. "
                         "For a pure function all four lists are empty. Describe the function name, arguments and return "
                         "in the block goal. Its callers list their own reads and writes and depend on the function block. "
                         "Keep required_reads a subset of reads and required_writes a subset of writes. "
                         "Put a read required in only one public macro configuration in required_reads_by_macro. "
                         "Map the macro name to when_defined and when_undefined lists. Keep both lists within reads. "
                         "Declare state ownership and reference all assigned requirements. "
                         "Emit real code-generation prerequisites only in depends_on; represent timing, sampling, "
                         "feedback, and handshake in obligations. In each obligation, roles is a dictionary "
                         "of block ID to role description, e.g. {sample: producer, compute: consumer}. "
                         "Use one common event set for all planned state writes in a block. Internal and output nets "
                         "can continuously alias its owned state. Put combinational variable writes in a separate "
                         "combinational block or list those signals explicitly in combinational_writes for a mixed "
                         "sequential block. Keep storage writes out of combinational_writes. If Stage 1 misclassified a "
                         "combinational value as storage, clearly list its unique writer and its combinational write "
                         "for host review. Use one clock/reset event "
                         "per string. Keep blocks cohesive. "
                         "For free-form temporal and cross-block behavior use the verification phase. "
                         "Every verification obligation must also state sample_at, hold_until, latency, "
                         "event_priority, reset_value, validity_window, and state_transition. Use 'unknown' "
                         "only when the specification truly leaves that field unspecified. "
                         "For stateful rules also provide state, trigger, priority, next_state, updates, holds, "
                         "and outputs when applicable. "
                         "The controller automatically checks each block's required reads, writes and clock events. "
                         "If an explicit fragment obligation is needed, list exactly one block in its roles and use "
                         "required_reads, required_writes or clock_events. If correcting an unsupported fragment "
                         "check by moving it to verification, set evidence_required to true. Use assembly_structure for structural "
                         "assembly obligations only." + (
                             " Materialize at least one verified_functional_responsibility in this module's own "
                             "functional logic. List the implementing block IDs in functional_block_ids and show "
                             "their computation or state transition in the block goals. Wiring, aliases and "
                             "instance or constant blocks do not satisfy this requirement." if functional_ids else "")),
        )
        skeleton = result["output/module_skeleton.json"]
        if functional_ids:
            return NativeSkeleton(header=skeleton.header, declarations=skeleton.declarations,
                                  blocks=skeleton.blocks, obligations=skeleton.obligations)
        return NativeSkeleton.model_validate(dump(skeleton)) if self.coordinated else skeleton

    def _compiler_options(self, interfaces, location):
        return {
            "interfaces": interfaces,
            "headers": self.required_headers,
            "public_headers": list(self.headers),
            "include_dirs": [str(self.state / "headers")],
            "evidence_dir": self.root / location,
        }

    def _active_public_macros(self):
        if self.active_public_macros is None:
            self.active_public_macros = active_header_macros(
                self.required_headers, include_dirs=[str(self.state / "headers")], public_headers=list(self.headers))
        return self.active_public_macros

    @staticmethod
    def _child_ports(interfaces):
        return {name: [asdict(port) for port in ansi_module_ports(frame)] for name, frame in interfaces.items()}

    @staticmethod
    def _frozen_analysis(plan):
        return (SpecificationAnalysis.model_validate(plan["analysis"]),
                [ScopedResponsibility.model_validate(unit) if "mandatory_behavior" in unit else ResponsibilityUnit.model_validate(unit) for unit in plan["units"]],
                [(SemanticEdge if "semantics" in edge else ResponsibilityEdge).model_validate(edge)
                 for edge in plan["edges"]])

    def _report_decision(self, report, module, block):
        protocols = coordination.for_group(self.current_plan, module, [block])
        peers = behavior.neighbors(module, protocols, self.accepted_ports)
        return behavior.report_action(report, self.current_plan, module, block, self.references, peers)

    def _repair_interfaces(self, plan, conflicts):
        affected, groups = coordination.revision_scope(plan, conflicts)
        if self.feedback and all(c.get("category") for c in conflicts):
            groups = behavior.group_ids(conflicts)
        ledger = self.state / "interface_revision.json"
        prior = _read(ledger, {})
        used = set(prior.get("used", []))
        if used.intersection(groups):
            self._save("plan/stage4/planning_gate_report.json", {
                "status": "incomplete", "interface_status": "conflict", "interface_checks": conflicts})
            raise (ContractBlocked if self.feedback else WorkflowIncomplete)("Repeated interface conflict; per-group revision limit reached")
        request = {"parent": fingerprint(plan), "base": plan, "affected": affected,
                   "groups": groups, "conflicts": conflicts}
        atomic_write_json(ledger, {"status": "pending", "request": request, "digest": fingerprint(request),
                                   "used": sorted(used.union(groups))})
        return self._apply_interface_request(request)

    def _apply_interface_request(self, request):
        plan = request["base"]
        if fingerprint(plan) != request["parent"]:
            raise ValueError("Interface revision source changed")
        self._save("plan/stage4/planning_gate_report.json", {
            "status": "incomplete", "interface_status": "revising", "interface_checks": request["conflicts"],
            "parent": request["parent"], "affected": request["affected"]})
        return self._planning(self._frozen_analysis(plan), decision=plan["decision"], request=request)

    def _resume_plan(self):
        gate_path = self.root / "plan/stage4/planning_gate_report.json"
        gate = _read(gate_path, {})
        if self.coordinated:
            ledger = _read(self.state / "interface_revision.json", {})
            if ledger.get("status") == "pending":
                if fingerprint(ledger["request"]) != ledger["digest"]:
                    raise ValueError("Interface revision request changed")
                return self._apply_interface_request(ledger["request"])
            if ledger and gate.get("interface_status") == "conflict":
                raise (ContractBlocked if self.feedback else WorkflowIncomplete)(
                    "Repeated interface conflict; per-group revision limit reached")
        if gate.get("status") not in {"pass", "pending"}:
            return None
        revision = gate.get("plan_revision", "")
        if not re.fullmatch(r"[a-f0-9]{64}", revision) or gate.get("plan_fingerprint") != revision:
            raise ValueError("Invalid frozen native plan identity")
        plan = _read(self.root / "plan/revisions" / revision / "plan.json")
        if plan is None or fingerprint(plan) != revision:
            raise ValueError("Frozen native planning artifacts were modified")
        replan_path = self.state / "assembly_replan.json"
        replan = _read(replan_path)
        applied_replan = gate.get("assembly_replan_fingerprint")
        if (replan is not None and applied_replan != fingerprint(replan)
                and (applied_replan is not None or replan_path.stat().st_mtime_ns >= gate_path.stat().st_mtime_ns)):
            return self._planning(self._frozen_analysis(plan), decision=plan["decision"])
        revision, plan = self._apply_recovery_contract_amendment(revision, plan)
        self._publish_graph("stage1", *self._frozen_analysis(plan))
        self._publish_graph("stage2", NativeArchitecture.model_validate(plan["decision"]["selected"]))
        self._publish_graph("stage4", plan, revision)
        return revision, plan

    def _apply_recovery_contract_amendment(self, revision, plan):
        if os.environ.get("ZEROREPO_RTL_STAGE5_SINGLE_RECOVERY") != "1":
            return revision, plan
        amendment = _read(self.state / "recovery_contract_amendment.json")
        if not amendment or plan.get("recovery_contract_amendment") == amendment:
            return revision, plan
        if amendment["base_revision"] != revision or not amendment["reason"].strip():
            raise ValueError("Stage 5 contract amendment does not match the frozen plan")
        module = amendment["module"]
        skeleton = NativeSkeleton.model_validate(plan["skeletons"][module])
        blocks = {block.id: block for block in skeleton.blocks}
        names = frame_symbols(skeleton.header + "\n" + skeleton.declarations + "\nendmodule")
        for key, updates in amendment["blocks"].items():
            if updates.keys() - {"goal", "reads", "required_reads", "required_reads_by_macro"}:
                raise ValueError("Stage 5 recovery may amend block goals and reads only")
            block = blocks[key]
            candidate = type(block).model_validate({**dump(block), **updates})
            conditional = {name for rule in candidate.required_reads_by_macro.values()
                           for name in [*rule.when_defined, *rule.when_undefined]}
            if set(candidate.reads) - names or (set(candidate.required_reads) | conditional) - set(candidate.reads):
                raise ValueError(f"Invalid read contract amendment for {module}/{key}")
            skeleton.blocks[skeleton.blocks.index(block)] = candidate
        deferred = set(amendment.get("defer_obligations", ()))
        supported = {item.id for item in skeleton.obligations
                     if item.phase == "fragment" and item.check_id not in FRAGMENT_OBLIGATION_CHECKS}
        if not deferred <= supported:
            raise ValueError("Recovery may defer only fragment obligations without an implemented check")
        for item in skeleton.obligations:
            if item.id in deferred:
                item.phase = "verification"
                item.evidence_required = True
            if item.id in amendment.get("obligation_roles", {}):
                roles = amendment["obligation_roles"][item.id]
                if roles.keys() != item.roles.keys() or any(not value.strip() for value in roles.values()):
                    raise ValueError(f"Stage 5 amendment must preserve roles for {item.id}")
                item.roles = roles
        plan["skeletons"][module] = dump(skeleton)
        plan["recovery_contract_amendment"] = amendment
        updated = fingerprint(plan)
        frozen = self.root / "plan/revisions" / updated / "plan.json"
        self._save(frozen.relative_to(self.root), plan)
        self._save(f"plan/stage3/modules/{module}/skeleton.json", dump(skeleton))
        self._save(f"plan/stage3/modules/{module}/signal_index.json", {
            "writers": {signal: block.id for block in skeleton.blocks for signal in block.writes},
            "readers": {signal: [block.id for block in skeleton.blocks if signal in block.reads]
                        for signal in sorted({signal for block in skeleton.blocks for signal in block.reads})},
        })
        gate_path = "plan/stage4/planning_gate_report.json"
        self._save(gate_path, {**_read(self.root / gate_path, {}), "version": NATIVE_PLANNING_VERSION,
                   "status": "pass", "plan_revision": updated, "plan_fingerprint": updated,
                   "plan_path": frozen.relative_to(self.root).as_posix(), "recovery_parent_revision": revision})
        return updated, plan

    def _planning(self, analysis_result=None, *, decision=None, request=None):
        self.interface_request = request
        analysis, units, edges = analysis_result or self._analysis(self.task.required_top_module)
        order_state = {"top_module": analysis.top_module}
        self._save("plan/stage1/target.json", order_state)
        self._save("plan/stage1/requirements.json", [dump(item) for item in analysis.requirements])
        self._save("plan/stage1/spec_analysis.json", dump(analysis))
        self._save("plan/stage1/responsibility_units.json", [dump(item) for item in units])
        self._save("plan/stage1/responsibility_graph.json", [dump(item) for item in edges])
        self._publish_graph("stage1", analysis, units, edges)
        if decision is None:
            architecture, selection = self._architecture(analysis, units, edges)
            decision = {**selection, "selected": dump(architecture)}
        else:
            architecture = NativeArchitecture.model_validate(decision["selected"])
        module_mode = self.fast_module or self.policy.method == "module_context_v1" or self.policy.generation.granularity == "module"
        if module_mode and not self.fast_module and self.policy.architecture_rollout.mode != "off":
            rollout = rollout_report(candidate_id=decision.get("selection", "selected"),
                                     architecture=architecture, units=units, edges=edges)
            self._save("plan/stage2/architecture_rollouts/selected.json", rollout)
            decision = {**decision, "architecture_rollout": rollout}
        self.integration_roles = decision.get("integration_roles", {})
        if self.coordinated and not self.integration_roles:
            architecture, units, self.integration_roles = coordination.integration_roles(architecture, units)
            if self.integration_roles:
                decision = {**decision, "selected": dump(architecture), "integration_roles": self.integration_roles}
                self._publish_graph("stage1", analysis, units, edges)
        self._save("plan/stage2/architecture.json", decision)
        self._publish_graph("stage2", architecture)
        order = order_graph({item.name: item.children for item in architecture.modules})
        module_map = {item.name: item for item in architecture.modules}
        registry = dict(self.boundary.get("dependency_interfaces", {}))
        self.planned_interfaces = registry
        skeletons, indices, module_contracts = {}, {}, {}
        refinements = {}
        self.planning_edges = [dump(e) for e in edges]
        self.module_units = {name: m.responsibility_ids for name, m in module_map.items()}
        self.module_evidence = {}
        original = request["base"] if request else None
        for name in order:
            # Derived wiring roles are private to the integrator. Preserve the original child task inputs.
            parents = [module.model_copy(update={"responsibility_ids": [], "requirement_refs": []})
                       if module.name in self.integration_roles else module
                       for module in architecture.modules if name in module.children]
            m = module_map[name]
            clocks = {u.clock for u in units if u.id in m.responsibility_ids and u.clock}
            # Module-context runs always plan one complete module.  The private
            # one-block skeleton remains only as a validator frame and is never
            # exposed as a generation dispatch.
            whole = module_mode or (self.v2 and self.policy.generation.granularity == "adaptive" and not m.children
                     and not self.boundary.get("dependency_interfaces") and len(clocks) <= 1
                     and len(m.responsibility_ids) <= self.policy.generation.whole_module_max_responsibilities
                     and name not in _read(self.state / "assembly_replan.json", {}))
            if original and name not in request["affected"]:
                skeletons[name] = dict(original["skeletons"][name])
                skeletons[name]["declarations"] = original["original_declarations"][name]
                indices[name] = original["indices"][name]
                if module_mode and original.get("module_contracts", {}).get(name):
                    module_contracts[name] = original["module_contracts"][name]
                self.module_evidence[name] = original["interface_evidence"][name]
                registry[name] = original["interfaces"][name]
                if self.graph and self.graph.enhanced and self.graph.policy.planning:
                    self._publish_graph("boundary", name, skeletons[name]["header"])
                continue
            self.module_evidence[name] = dump(ModuleEvidence())
            if original and not module_mode:
                whole = original["indices"][name] == [adaptive.WHOLE]
            if whole:
                try:
                    skeleton = adaptive.whole_skeleton(self, m, parents, units, analysis, self.ports)
                except PlanningCheckExhausted:
                    if request or module_mode:
                        raise
                    whole = False
            if not whole:
                def plan_parent():
                    return self._skeleton(m, parents, units, edges, registry, analysis, self.ports,
                                          functional_ids=decision.get("functional_modules", {}).get(name, ()))
                try:
                    skeleton = plan_parent()
                except PlanningCheckExhausted as failure:
                    feedback = getattr(failure, "endpoint_feedback", None)
                    if not feedback or name != analysis.top_module:
                        raise
                    # One return to the unique leaf responsible for an orphan pin.
                    # Keep the first-pass cache intact so replay rebuilds identical inputs.
                    child = feedback["child"]
                    self.endpoint_feedback = feedback
                    try:
                        revised = adaptive.whole_skeleton(self, module_map[child], [m], units, analysis, self.ports)
                        skeletons[child] = dump(revised)
                        if module_mode:
                            module_contracts[child] = dump(ModuleContract.model_validate(
                                adaptive.module_contract(child, revised, module_map[child], units)))
                            self._save(f"plan/stage3/modules/{child}/module_contract.json", module_contracts[child])
                        registry[child] = revised.header + "\nendmodule\n"
                        if self.graph and self.graph.enhanced and self.graph.policy.planning:
                            self._publish_graph("boundary", child, revised.header)
                        if module_mode:
                            self._save(f"plan/state/native/module_frames/{child}.json", dump(revised))
                        else:
                            self._save(f"plan/stage3/modules/{child}/skeleton.json", dump(revised))
                        self._save(f"plan/stage3/modules/{child}/signal_index.json", {
                            "writers": {s: b.id for b in revised.blocks for s in b.writes},
                            "readers": {s: [b.id] for b in revised.blocks for s in b.reads}})
                        skeleton = plan_parent()
                    finally:
                        self.endpoint_feedback = None
            owned = {signal for block in skeleton.blocks for signal in block.owned_state_ids}
            for unit in units:
                if unit.id in module_map[name].responsibility_ids and (removed := sorted(set(unit.owned_state_ids) - owned)):
                    refinements[unit.id] = removed
            skeletons[name] = dump(skeleton)
            registry[name] = skeleton.header + "\nendmodule\n"
            if self.graph and self.graph.enhanced and self.graph.policy.planning:
                self._publish_graph("boundary", name, skeleton.header)
            if module_mode:
                contract = dump(ModuleContract.model_validate(adaptive.module_contract(name, skeleton, m, units)))
                module_contracts[name] = contract
                self._save(f"plan/stage3/modules/{name}/module_contract.json", contract)
                self._save(f"plan/state/native/module_frames/{name}.json", dump(skeleton))
            else:
                self._save(f"plan/stage3/modules/{name}/skeleton.json", dump(skeleton))
            if module_mode:
                self._save(f"plan/stage3/modules/{name}/signal_index.json", {
                    "generation_unit": "module",
                    "writers": {signal: name for signal in skeleton.blocks[0].writes},
                    "readers": {signal: [name] for signal in sorted(skeleton.blocks[0].reads)},
                })
                indices[name] = []
            else:
                self._save(f"plan/stage3/modules/{name}/signal_index.json", {
                    "writers": {signal: b.id for b in skeleton.blocks for signal in b.writes},
                    "readers": {signal: [b.id for b in skeleton.blocks if signal in b.reads]
                                for signal in sorted({signal for b in skeleton.blocks for signal in b.reads})},
                })
                indices[name] = order_graph({block.id: block.depends_on for block in skeleton.blocks})
            if module_mode:
                self._save(f"plan/stage4/modules/{name}/module_plan.json", dump(ModulePlan(
                    module=name,
                    contract_path=f"plan/stage3/modules/{name}/module_contract.json",
                    context_path=f"plan/stage4/modules/{name}/context_spec.json",
                    validation_path=f"plan/stage4/modules/{name}/planning_gate_report.json",
                )))
            else:
                self._save(f"plan/stage4/modules/{name}/tasks.json", dump(TaskIndex(module=name, block_ids=indices[name])))
        if refinements:
            units = [unit.model_copy(update={"owned_state_ids": [signal for signal in unit.owned_state_ids
                     if signal not in refinements.get(unit.id, ())]}) for unit in units]
            self._save("plan/stage3/state_ownership_refinements.json", refinements)
            self._save("plan/stage1/responsibility_units.json", [dump(unit) for unit in units])
            self._publish_graph("stage1", analysis, units, edges)
        payload = {
            "analysis": dump(analysis), "units": [dump(unit) for unit in units], "edges": [dump(edge) for edge in edges],
            "decision": decision, "module_order": order, "skeletons": skeletons, "indices": indices, "interfaces": registry,
            **({"module_contracts": module_contracts} if module_mode else {}),
            **({"state_ownership_refinements": refinements} if refinements else {}),
        }
        gate_details = {}
        if self.coordinated:
            payload["interface_evidence"] = self.module_evidence
            if request:
                coordination.check_preservation(original, payload, request["affected"], WorkflowIncomplete)
                payload["interface_revision"] = {k: request[k] for k in ("parent", "affected", "groups", "conflicts")}
            payload["original_declarations"] = {n: sk["declarations"] for n, sk in skeletons.items()}
            records, checks = coordination.assess(payload, self._compiler_options,
                                                  public_ports={p.name: p.direction for p in self.ports})
            if request:
                for issue in request["conflicts"]:
                    if issue["kind"] not in ("agent_report", "missing_path"):
                        continue
                    module, signal = issue["module"], issue["signal"]
                    routes = self.module_evidence[module]["paths"]
                    if self.feedback and issue.get("category", "MISSING_PATH") != "MISSING_PATH":
                        if not behavior.revision_resolved(issue, records, routes):
                            checks.append(issue)
                        continue
                    resolved = signal in interface_evidence.port_map(skeletons[module]["header"]) or any(
                        r["signal"] == signal and r["requirement"] == issue["requirement"]
                        and r["route"] in ("direct", "equivalent") for r in routes)
                    if not resolved and not any(
                            c["kind"] == "connected_child_path" and c["module"] == module
                            and c["signal"] == signal and c["requirement"] == issue["requirement"]
                            for c in checks):
                        checks.append(issue)
            payload["shared_protocols"] = records
            payload["pending_checks"] = [r for r in checks if r["status"] == "pending"]
            conflicts = [r for r in checks if r["status"] == "conflict"]
            hard_gate_conflicts = [r for r in conflicts if _module_gate_hard(r)] if module_mode else conflicts
            pending_conflicts = [r for r in conflicts if r not in hard_gate_conflicts]
            for row in pending_conflicts:
                row["status"] = "pending"
                row["gate_class"] = "pending_risk"
            if module_mode:
                for name in order:
                    risks = [row for row in checks if row.get("module") == name and row.get("status") == "pending"]
                    if risks and name in module_contracts:
                        module_contracts[name]["pending_risks"] = risks
                        self._save(f"plan/stage3/modules/{name}/module_contract.json", module_contracts[name])
            gate_details = {"interface_checks": checks, "interface_status":
                            "conflict" if hard_gate_conflicts else "pending" if checks else "pass",
                            "hard_failures": hard_gate_conflicts, "pending_risks": pending_conflicts}
            if hard_gate_conflicts:
                self._save("plan/stage4/planning_gate_report.json", {"status": "incomplete", **gate_details})
                if request:
                    raise (ContractBlocked if self.feedback else WorkflowIncomplete)("Interface conflicts remain after bounded revision")
                return self._repair_interfaces(payload, hard_gate_conflicts)
            if module_mode and pending_conflicts:
                gate_details["interface_status"] = "pending"
            for name in order:
                if module_mode and name in module_contracts:
                    module_contracts[name]["declarations"] = skeletons[name].get("declarations", "")
                    self._save(f"plan/stage3/modules/{name}/module_contract.json", module_contracts[name])
                elif not module_mode:
                    self._save(f"plan/stage3/modules/{name}/skeleton.json", skeletons[name])
        planning_consistency = {}
        for name in order:
            children = set(module_map[name].children)
            child_interfaces = {child: registry[child] for child in children if child in registry}
            issues = hard_conflicts(
                module=name, skeleton_header=skeletons[name]["header"],
                authority_header=self.boundary.get("target_interface") if name == analysis.top_module else skeletons[name]["header"],
                planned_interfaces=child_interfaces,
            )
            planning_consistency[name] = {"status": "pass" if not issues else "fail", "issues": issues}
        self._save("plan/stage3/planning_consistency.json", planning_consistency)
        if any(row["status"] == "fail" for row in planning_consistency.values()):
            issues = [f"{module}: {issue}" for module, row in planning_consistency.items()
                      for issue in row["issues"]]
            raise PlanningCheckExhausted("stage3/planning_consistency", issues)
        if module_mode and self.policy.architecture_rollout.mode != "off":
            rollout_path = self.root / "plan/stage2/architecture_rollouts/selected.json"
            rollout = _read(rollout_path, {})
            pilot = rollout.setdefault("pilot", {})
            pilot_reports = {}
            unresolved_endpoints = 0
            adapter_estimate = 0
            for name in order:
                interfaces = {child: registry[child] for child in module_map[name].children if child in registry}
                frame = skeletons[name]["header"] + "\n" + skeletons[name].get("declarations", "") + "\nendmodule\n"
                result = check_compiler(frame, **self._compiler_options(
                    interfaces, f"plan/stage2/architecture_rollouts/{name}"))
                pilot_reports[name] = {"compile": result["status"], "errors": result["errors"]}
                unresolved_endpoints += len(result.get("errors", []))
                adapter_estimate += max(0, len(module_map[name].children) - 1)
            pilot["compile"] = "pass" if all(row["compile"] == "pass" for row in pilot_reports.values()) else "fail"
            pilot["modules"] = pilot_reports
            pilot["unresolved_endpoints"] = unresolved_endpoints
            pilot["cross_module_handshakes"] = rollout.get("pilot_input", {}).get("cross_module_edge_count", len(edges))
            pilot["parent_adapter_estimate"] = adapter_estimate
            pilot["architecture_action"] = (
                "request_protocol_cluster_merge" if rollout.get("pilot_input", {}).get("recommendation")
                == "pilot_protocol_cluster_merge" else "continue_selected_architecture"
            )
            if pilot["architecture_action"] == "request_protocol_cluster_merge":
                self._save("plan/stage2/architecture_revision_request.json", {
                    "status": "pending", "reason": "High cross-module protocol boundary count",
                    "merge_groups": rollout.get("pilot_input", {}).get("merge_groups", []),
                    "cross_module_handshakes": pilot["cross_module_handshakes"],
                    "parent_adapter_estimate": pilot["parent_adapter_estimate"],
                })
            pilot["protocol"] = "pending"
            pilot["simulation"] = "pending"
            rollout["status"] = "pilot_compile_pass" if pilot["compile"] == "pass" else "pilot_compile_fail"
            self._save("plan/stage2/architecture_rollouts/selected.json", rollout)
            decision = {**decision, "architecture_rollout": rollout}
        if self.graph and self.graph.semantic and self.graph.available:
            payload["signal_contracts"] = list(interface_evidence.interfaces({
                "modules": decision["selected"]["modules"], "dependencies": payload["edges"],
                "responsibilities": payload["units"],
                "ports": {name: interface_evidence.port_map(s["header"]) for name, s in skeletons.items()},
            }, compare_peers=not self.coordinated))
        if self.v2:
            if not module_mode:
                payload["contracts"] = {n: adaptive.contract_table(NativeSkeleton.model_validate(s))
                                         for n, s in skeletons.items()}
            payload["policy"] = dump(self.policy)
            evidence = {name: row["metadata"] for name in skeletons if indices[name] != [adaptive.WHOLE]
                        and (row := _read(self.state / "planning/stage3" / name / "accepted.json", {})).get("metadata")}
            if evidence:
                payload["skeleton_metadata"] = evidence
        revision = fingerprint(payload)
        frozen = self.root / "plan/revisions" / revision / "plan.json"
        previous = _read(frozen)
        if previous is not None and fingerprint(previous) != revision:
            raise ValueError("Frozen native planning artifacts were modified")
        if previous is None:
            atomic_write_json(frozen, payload)
        self._save("plan/stage3/interfaces.json", registry)
        self._save("plan/stage4/module_plans.json", {
            "version": NATIVE_PLANNING_VERSION, "module_order": order,
            "generation_unit": "module" if module_mode else "legacy_fragment",
            "module_plan_files": [{"module": name, "plan_file":
                f"plan/stage4/modules/{name}/module_plan.json" if module_mode else
                f"plan/stage4/modules/{name}/tasks.json"} for name in order],
        })
        self._publish_graph("stage4", payload, revision)
        replan = _read(self.state / "assembly_replan.json")
        module_pending = {}
        if module_mode:
            for name in order:
                report = _read(self.root / f"plan/stage4/modules/{name}/planning_gate_report.json", {})
                if report.get("status") == "pending" or report.get("pending_risks"):
                    module_pending[name] = report
        # Pending evidence does not block module generation.  Keep the top-level
        # gate compatible with existing snapshot consumers while exposing all
        # pending items in module_reports and interface_checks.
        overall_status = "pass"
        self._save("plan/stage4/planning_gate_report.json", {"version": NATIVE_PLANNING_VERSION,
                   "status": overall_status, "plan_revision": revision, "plan_fingerprint": revision,
                   "generation_unit": "module" if module_mode else "legacy_fragment",
                   "module_reports": module_pending, **gate_details,
                   "plan_path": frozen.relative_to(self.root).as_posix(),
                   **({"assembly_replan_fingerprint": fingerprint(replan)} if replan is not None else {})})
        if request:
            ledger = self.state / "interface_revision.json"
            atomic_write_json(ledger, {"status": "applied", "revision": revision, "used": _read(ledger)["used"]})
            self.interface_request = None
        return revision, payload

    def _candidate_files(self, module):
        """Recover candidates from durable per-dispatch results, including partial attempts."""
        found = {}
        for path in (self.state / "attempts").glob("*/request.json"):
            request = _read(path)
            if request.get("operation") != "stage5" or request["context"]["module_id"] != module:
                continue
            result = _read(path.parent / "result.json")
            if not result:
                continue
            record = _read(path.parent / "attempt.json")
            for member in request["context"]["blocks"]:
                code = result["outputs"].get(member["output"])
                if code is not None:
                    found.setdefault(member["id"], []).append(
                        (record["started_at"], member["binding"], code, path.parent.name))
        return {block: sorted(values, reverse=True) for block, values in found.items()}

    def _dispatch_jobs(self, revision, module, skeleton, block_order, accepted, needed, contracts, diagnostics, registry, blocked):
        by_id = {b.id: b for b in skeleton.blocks}
        active_order = []
        available = set(accepted) | (blocked if self.v2 else set())
        structural_repairs = {bid for bid in needed if diagnostics.get(bid, {}).get("status") == "structure_unconfirmed"}
        unsupported = {
            bid: [item.check_id for item in skeleton.obligations
                  if item.id in block.obligation_ids and item.phase == "fragment"
                  and item.check_id not in FRAGMENT_OBLIGATION_CHECKS]
            for bid, block in by_id.items()
        }
        for bid in block_order:
            if bid not in needed:
                continue
            if self.v2 and diagnostics.get(bid, {}).get("stagnant"):
                blocked.add(bid)
                continue
            if checks := unsupported[bid]:
                diagnostics[bid] = {**diagnostics.get(bid, {}), "status": "contract_blocked",
                                    "issues": [f"Unsupported frozen fragment checks: {', '.join(checks)}. "
                                               "Revise the obligation phase before regenerating."]}
                continue
            prefix = "assembly" if self.v2 and diagnostics.get(bid, {}).get("assembly_repair") else "stage5"
            if self._remaining(f"{prefix}/{module}/{bid}", check_repair=not self.v2 and bid in structural_repairs) <= 0:
                blocked.add(bid)
                continue
            if set(by_id[bid].depends_on) <= available:
                active_order.append(bid)
                available.add(bid)
        memberships = [set(obligation.roles) for obligation in skeleton.obligations]
        max_group = self.stage5_recovery.get("max_fragments_per_dispatch", self.settings.max_fragments_per_dispatch)
        max_group = min(max_group, self.settings.max_fragments_per_dispatch)
        for _, record in self._empty_stage5_timeouts(module):
            if not self.coordinated:
                max_group = min(max_group, len(record["keys"]) // 2)
        def singleton(bid):
            block = by_id[bid]
            return (bid in structural_repairs
                    or f"stage5/{module}/{bid}" in self.stage5_single_recovery.get("keys", ())
                    or (block.kind == "sequential" and len(block.obligation_ids) >= 4))

        groups = []
        for is_single, members in groupby(active_order, singleton):
            if is_single:
                groups.extend([bid] for bid in members)
            else:
                groups.extend(group_fragments(list(members), memberships, max_group))
        if self.v2 and self.policy.generation.granularity == "adaptive":
            partial = {key for row in self._attempts() if row.get("reason") == "timeout" and "delivered_outputs" in row
                       for key, path in zip(row["keys"], row.get("outputs", ())) if path not in row["delivered_outputs"]}
            limits = None
            if self.coordinated:
                limits = coordination.retry_limits(self._attempts(), module)
                for protocol in coordination.local_definitions(module, self.current_plan.get("shared_protocols", [])):
                    names = coordination.protocol_names(protocol, module)
                    roles = {bid for bid in active_order if names.intersection(by_id[bid].reads + by_id[bid].writes)}
                    if len(roles) > 1:
                        memberships.extend([roles, roles])
            groups = adaptive.groups(active_order, by_id, memberships, self.current_plan.get("edges", []),
                self.policy.generation.max_group_responsibilities, max_group,
                lambda bid: bool(diagnostics.get(bid, {}).get("candidate")) or (not self.coordinated and (
                    f"stage5/{module}/{bid}" in partial or any(f"stage5/{module}/{bid}" in row["keys"]
                        for _,row in self._empty_stage5_timeouts(module, grouped_only=False)))), limits=limits)
        jobs = []
        for group in groups:
            peers = set(group)
            dependencies = set().union(*(fragment_dependencies(by_id, bid) for bid in group)) - peers
            if not dependencies <= (accepted.keys() | blocked if self.v2 else accepted.keys()):
                continue
            keys = [f"stage5/{module}/{bid}" for bid in group]
            check_repair = not self.v2 and bool(peers & structural_repairs)
            if self.v2 and any(diagnostics.get(b, {}).get("assembly_repair") for b in group):
                keys = [f"assembly/{module}/{b}" for b in group]
            relevant = list(dict.fromkeys(ref for bid in group for ref in contracts[bid]["source_refs"]))
            dispatch_id = uuid4().hex
            context = {
                "dispatch_id": dispatch_id, "module_id": module, "plan_revision": revision,
                "skill_fingerprint": fingerprint(self.skill), "header": skeleton.header, "declarations": skeleton.declarations,
                "blocks": [{"id": bid, "output": f"output/{bid}/fragment.v", "binding": fingerprint(contracts[bid]),
                            "contract": contracts[bid], "diagnostic": diagnostics.get(bid)} for bid in group],
                "obligations": [dump(ob) for ob in skeleton.obligations if ob.roles.keys() & peers],
                "split_obligations": [ob.id for ob in skeleton.obligations if ob.roles.keys() & peers and ob.roles.keys() - peers],
                "group_reason": ("all remaining blocks fit" if peers == set(block_order)
                                 else "bounded topological group with a minimal shared-obligation cut"),
                "dependencies": {bid: {"code": accepted[bid]["code"], "fingerprint": accepted[bid]["code_fingerprint"]}
                                 for bid in block_order if bid in dependencies and bid in accepted},
                "interfaces": registry, "sources": self.sources.read(relevant),
                "requirements": [item for item in self.design_requirements
                                 if any(item["id"] in by_id[bid].requirement_refs for bid in group)],
            }
            if self.coordinated:
                context["skill_fingerprint"] = fingerprint(self.generation_skill)
                if role := self.current_plan["decision"].get("integration_roles", {}).get(module):
                    context["integration_role"] = role
                context["shared_protocols"] = coordination.for_group(
                    self.current_plan, module, [by_id[b] for b in group])
                if self.use_peers and not (self.graph and self.graph.enhanced and self.graph.available):
                    peers = behavior.neighbors(module, context["shared_protocols"], self.accepted_ports)
                    if peers:
                        context["neighbor_evidence"] = implementation.page(peers)
                requirements = {r for bid in group for r in by_id[bid].requirement_refs}
                context["interface_paths"] = [p for p in self.current_plan["interface_evidence"][module]["paths"]
                                              if p["requirement"] in requirements]
                context["pending_checks"] = [r for r in self.current_plan.get("pending_checks", [])
                                             if module in (r["module"], r.get("peer"))]
            if self.v2:
                context["granularity"] = ("whole_module" if group == [adaptive.WHOLE] else
                    "local_fragment" if any(diagnostics.get(b, {}).get("candidate") for b in group) else "responsibility_group")
                if self.policy.contract.enabled:
                    context["ownership"] = adaptive.ownership(skeleton, group)
                else:
                    for item in context["blocks"]:
                        item["contract"] = {**item["contract"], "block": {k:v for k,v in item["contract"]["block"].items()
                            if k not in {"required_reads","required_writes","required_reads_by_macro"}}}
            if self.graph is not None and (not self.v2 or self.policy.knowledge_graph.generation):
                context.update(self.graph.task_context("stage5", module, context))
            task = NativeTask(
                task_id=dispatch_id, operation="stage5", context=dump(GenerationDispatch.model_validate(context)),
                instruction=("Use $rtl-fragment-generation from .agents/skills/rtl-fragment-generation/SKILL.md. "
                             "Read input/dispatch.json and generate its assigned block files. "
                             "Preserve the frozen interface and shared obligations. Publish each completed fragment "
                             "to its declared path before continuing to the next block."
                             + (" The candidate compiled. Rewrite the construct cited in the structural diagnostic "
                                "using simpler equivalent syntax and preserve its behavior." if check_repair else "")),
                outputs=tuple(block["output"] for block in context["blocks"]),
                headers=self.headers, skill=self.skill,
                images={item["file"]: self.images[item["file"]] for item in self.sources.manifest["images"]
                        if item["id"] in relevant},
            )
            if self.v2:
                task = task.model_copy(update={"skill": self.generation_skill if self.coordinated else self.skill + adaptive.SKILL,
                    "instruction": task.instruction + ("" if self.coordinated else adaptive.SKILL)})
            if self.graph and self.graph.enhanced and self.graph.policy.generation and self.graph.available:
                guidance = GUIDANCE
                if self.graph.semantic and not self.coordinated:
                    guidance += (
                        ' If the frozen boundary cannot implement a requirement, do not invent behavior. '
                        'Record the conflict on its own line in the declared RTL output as '
                        '// KG_CONFLICT {"signal":"...","missing":"...","requirement":"..."}.')
                task = task.model_copy(update={"instruction": task.instruction + guidance})
            jobs.append((task, keys, check_repair))
            if len(jobs) >= self.settings.max_active_tasks:
                break
        return jobs

    def _validate_fragment(self, skeleton, block, code, support, options):
        child_ports = options.pop("child_interfaces")
        if self.v2 and block.id == adaptive.WHOLE:
            return adaptive.validate_whole(skeleton, code, child_ports, options)
        issues, report = fragment_issues(
            code, skeleton, block, child_ports, support_code=support,
            required_writes=block.required_writes, **options,
        )
        issues = [issue.message for issue in issues]
        if block.kind == "function" and not report.functions:
            issues.append("Missing function implementation for this block")
        if block.instance_stub:
            if report.syntax_check["status"] == "pass":
                expected_options = {**options, "evidence_dir": options["evidence_dir"] / "frozen_binding"}
                expected_issues, expected = fragment_issues(
                    block.instance_stub, skeleton, block, child_ports, support_code=support,
                    required_writes=block.required_writes, **expected_options,
                )
                if expected_issues:
                    raise StructureUnavailable("Cannot confirm frozen instance template: " +
                                               "; ".join(issue.message for issue in expected_issues))
                if _instance_bindings(report) != _instance_bindings(expected):
                    issues.append("Instance port bindings differ from the frozen skeleton")
        elif report.instances:
            issues.append("Instance emitted outside its planned instance block")
        observed_reads = set(report.reads) | {event.split()[-1] for assignment in report.assignments
                                             for event in assignment.clock_events if event.split()}
        if self.v2 and not self.policy.contract.enabled:
            return [i for i in issues if not i.startswith("Unplanned shared reads")], dump(report)
        if missing := set(block.required_reads) - observed_reads:
            issues.append(f"Missing required reads: {sorted(missing)}")
        for obligation in skeleton.obligations:
            if obligation.id not in block.obligation_ids or obligation.phase != "fragment":
                continue
            if obligation.check_id not in FRAGMENT_OBLIGATION_CHECKS:
                issues.append(f"Unsupported frozen fragment check {obligation.check_id} for {obligation.id}; "
                              "revise the obligation phase before regenerating")
                continue
            if obligation.check_id == "required_reads" and block.required_reads:
                continue
            if obligation.check_id == "required_writes" and (block.required_writes or block.writes):
                continue
            if obligation.check_id == "clock_events" and block.clock_events and report.assignments:
                continue
            issues.append(f"Block obligation {obligation.id} has insufficient independent evidence ({obligation.check_id})")
        return issues, dump(report)

    def _generate_module(self, revision, module, skeleton, ordered, interfaces, requirements, amendment=None):
        macros = self._active_public_macros() if any(block.required_reads_by_macro for block in skeleton.blocks) else set()
        blocks = {}
        for block in skeleton.blocks:
            if not block.required_reads_by_macro:
                blocks[block.id] = block
                continue
            blocks[block.id] = block.model_copy(update={"required_reads": _effective_required_reads(block, macros)})
        self.design_requirements = requirements
        contract = {}
        driven_nets = driven_net_signals(skeleton.header + "\n" + skeleton.declarations + "\nendmodule")
        for bid in ordered:
            block = blocks[bid]
            protocol_fingerprint = None
            refs = [ref for req in requirements if req["id"] in block.requirement_refs for ref in req["source_refs"]]
            if self.coordinated:
                definitions = coordination.for_group(self.current_plan, module, [block])
                for _, sources in coordination.inherited_controls(self.current_plan, module, definitions):
                    refs.extend(sources)
                protocol_fingerprint = fingerprint({
                    "definitions": definitions,
                    **({"peer_evidence": behavior.neighbors(module, definitions, self.accepted_ports)}
                       if self.use_peers else {}),
                    "paths": [p for p in self.current_plan["interface_evidence"][module]["paths"]
                              if p["requirement"] in block.requirement_refs],
                    "pending": [p for p in self.current_plan["pending_checks"]
                                if module in (p["module"], p.get("peer")) and
                                set(block.requirement_refs).intersection(p.get("requirements", []))],
                })
            contract[bid] = dump(ExpectedContract(
                protocol_fingerprint=protocol_fingerprint,
                block=block, frame=fingerprint([skeleton.header, skeleton.declarations]),
                interfaces=fingerprint(interfaces), headers=fingerprint(self.headers),
                source_refs=list(dict.fromkeys(refs)),
                obligations=[ob for ob in skeleton.obligations if bid in ob.roles],
                combinational_outputs=sorted(driven_nets.intersection(block.writes) | set(block.combinational_writes)),
                workflow_version=NATIVE_PLANNING_VERSION,
            ))
        previous_bindings = {}
        if amendment and amendment["module"] == module:
            base = amendment["base_revision"]
            old_plan = _read(self.root / "plan/revisions" / base / "plan.json")
            if old_plan is None or fingerprint(old_plan) != base:
                raise ValueError("Contract amendment base plan changed")
            old = old_plan["skeletons"][module]
            for block in old["blocks"]:
                bid = block["id"]
                original_obligations = [item for item in old["obligations"] if bid in item["roles"]]
                if bid in amendment["blocks"] or original_obligations != contract[bid]["obligations"]:
                    original = {**contract[bid], "block": block, "obligations": original_obligations}
                    previous_bindings[bid] = fingerprint(original)
        old_bindings = {}
        if self.v2:
            parent = self.current_plan
            while event := parent.get("revision_event"):
                parent = _read(self.root / "plan/revisions" / event["parent"] / "plan.json")
                if fingerprint(parent) != event["parent"]:
                    raise ValueError("Revised plan ancestor changed")
                if event["module"] == module:
                    bid = event["block"]
                    old_block = next(b for b in parent["skeletons"][module]["blocks"] if b["id"] == bid)
                    original = NativeBlock.model_validate(old_block)
                    normalized = original.model_copy(update={"required_reads": _effective_required_reads(original, macros)})
                    old_bindings.setdefault(bid, set()).add(fingerprint({**contract[bid], "block": dump(normalized)}))
        child_ports = self._child_ports(interfaces)
        repairs = _read(self.state / "assembly_repairs" / f"{module}.json", {})
        diagnostics = {bid: {"status": "structure_unconfirmed" if entry.get("structure_check") else "rejected",
                             "issues": entry["issues"], "candidate": entry["code"]}
                       for bid, entry in repairs.items()}
        blocked = set()
        timeout_by_key = {}
        unconfirmed_checks = {}
        while True:
            for attempt, record in self._empty_stage5_timeouts(module, grouped_only=False):
                for key in record["keys"]:
                    if record["started_at"] > timeout_by_key.get(key, {}).get("started_at", 0):
                        timeout_by_key[key] = {"kind": "dispatch_timeout", "attempt_id": attempt,
                                               "started_at": record["started_at"], "seconds": record["elapsed"],
                                               "outputs": 0}
            accepted, needed, considered = {}, set(), {}
            unconfirmed = {}
            all_candidates = self._candidate_files(module)
            for bid in ordered:
                by_id = blocks[bid]
                deps = fragment_dependencies(blocks, bid)
                output = self.root / f"generate/fragments/{module}/{bid}.v"
                state = self.state / "fragments" / module / f"{bid}.json"
                binding = fingerprint(contract[bid])
                matching = [(code, attempt) for _, fp, code, attempt in all_candidates.get(bid, [])
                            if fp in {binding, previous_bindings.get(bid), *old_bindings.get(bid, set())}]
                if self.v2 and (template := adaptive.deterministic(by_id)) and not matching:
                    matching = [(template, "deterministic:" + revision)]
                considered[bid] = matching
                if _host_assembly_block(by_id, skeleton):
                    matching = [("// Checked by the host during module assembly.\n", f"host-assembly:{revision}")]
                saved = _read(state, {})
                if not deps <= accepted.keys() and not (self.v2 and deps - accepted.keys() <= blocked):
                    if saved.get("status") == "accepted":
                        self._publish_graph("invalidate_fragment", module, bid, revision, saved)

                    if not matching:
                        needed.add(bid)
                    diagnostics[bid] = {"status": "dependency_blocked", "waiting_on": sorted(deps - accepted.keys())}
                    continue
                support = "\n".join(accepted[dep]["code"] if dep in accepted else diagnostics.get(dep, {}).get("candidate", "")
                                    for dep in ordered if dep in deps)
                inputs = fingerprint({"contract": contract[bid], "dependencies":
                    {dep: accepted[dep]["code_fingerprint"] if dep in accepted else fingerprint(support) for dep in sorted(deps)}})
                rejected = repairs.get(bid, {})
                rejected_digests = rejected.get("code_fingerprints", [rejected.get("code_fingerprint")])
                if (saved.get("input_fingerprint") == inputs and saved.get("status") == "accepted"
                        and saved.get("code_fingerprint") not in rejected_digests):
                    code = output.read_text()
                    if fingerprint(code) != saved["code_fingerprint"]:
                        raise ValueError(f"Accepted fragment was modified: {module}/{bid}")
                    accepted[bid] = {**dump(AcceptedFragment.model_validate(saved)), "code": code}
                    self._publish_graph("fragment", module, bid, revision, saved)
                    continue
                if saved.get("status") == "accepted":
                    self._publish_graph("invalidate_fragment", module, bid, revision, saved)
                if not matching:
                    needed.add(bid)
                    continue
                failed = saved.get("rejected", {}) if (saved.get("input_fingerprint") == inputs
                                                     and saved.get("validator_version") == 2) else {}
                if self.v2 and self.policy.generation.retain_best_candidate:
                    matching = list(reversed(matching))
                for code, attempt in matching:
                    digest = fingerprint(code)
                    if digest in failed or digest in rejected_digests:
                        continue
                    if self.coordinated:
                        reports = list(interface_evidence.reported_conflicts(code))
                        confirmed, retry = [], []
                        for report in reports:
                            if self.feedback:
                                action, proof = self._report_decision(report, module, by_id)
                            else:
                                action = "revise" if coordination.confirmed_report(
                                    report, self.current_plan, module, by_id, self.references) else "pending"
                                proof = {}
                            if action == "retry":
                                retry.append("Resolve from confirmed evidence: " + json.dumps(proof)[:3500])
                            elif action == "revise":
                                row = dict(report, module=module, block=bid, kind="agent_report", status="conflict",
                                           source_refs=[report["source_ref"]] if report.get("source_ref")
                                           else contract[bid]["source_refs"])
                                row.pop("peer", None)
                                if self.feedback:
                                    row.setdefault("category", "MISSING_PATH")
                                confirmed.append({**row, **proof})
                        if confirmed:
                            raise InterfaceConflict(confirmed)
                        issues = coordination.implementation_errors(
                            code, coordination.for_group(self.current_plan, module, [by_id]), module=module)
                        if self.feedback:
                            hints = [s for s in issues if s.startswith("Use shared protocol symbol ")]
                            if hints:
                                self._save(f"generate/metadata/hints/{module}/{bid}.json",
                                           {"fingerprint": digest, "hints": hints})
                            issues = retry + [s for s in issues if s not in hints]
                        if issues:
                            failed[digest] = issues
                            diagnostics[bid] = {"status": "rejected", "issues": issues, "candidate": code}
                            continue
                    identity = (bid, inputs, digest)
                    if identity not in unconfirmed_checks:
                        self._publish_graph("candidate", module, bid, revision,
                                            {"code_fingerprint": digest, "source_refs": contract[bid]["source_refs"]})
                        options = self._compiler_options(interfaces, f"generate/metadata/compiler/{module}/{bid}")
                        try:
                            issues, observed = self._validate_fragment(skeleton, by_id, code, support,
                                {**options, "child_interfaces": child_ports,
                                 "combinational_outputs": contract[bid]["combinational_outputs"]})
                        except StructureUnavailable as exc:
                            unconfirmed_checks[identity] = str(exc)
                    if identity in unconfirmed_checks:
                        unconfirmed.setdefault(bid, {
                            "status": "structure_unconfirmed", "issues": [unconfirmed_checks[identity]],
                            "candidate": code, "source_attempt": attempt, "code_fingerprint": digest,
                        })
                        continue
                    if issues:
                        failed[digest] = issues
                        diagnostics[bid] = {"status": "rejected", "issues": issues, "candidate": code}
                        continue
                    if self.v2:
                        adaptive.archive(self.root, module, bid, inputs, considered[bid], {**failed, digest: []}, rejected_digests)
                    row = dump(AcceptedFragment(input_fingerprint=inputs, expected=contract[bid],
                                                code_fingerprint=digest, observed=observed, attempt_id=attempt))
                    canonical = self.root / f"generate/revisions/{revision}/fragments/{module}/{bid}/{digest}.v"
                    if canonical.exists() and fingerprint(canonical.read_text()) != digest:
                        raise ValueError(f"Frozen fragment was modified: {module}/{bid}")
                    if not canonical.exists():
                        atomic_write_text(canonical, code)
                    atomic_write_text(output, code)
                    atomic_write_json(output.with_suffix(".json"), row)
                    atomic_write_json(state, row)
                    accepted[bid] = {**row, "code": code}
                    self._publish_graph("fragment", module, bid, revision, row)
                    break
                if bid not in accepted:
                    if bid in unconfirmed:
                        diagnostics[bid] = unconfirmed[bid]
                    elif diagnostics.get(bid, {}).get("status") not in {"rejected", "structure_unconfirmed"}:
                        latest = matching[0][0]
                        diagnostics[bid] = {"status": "rejected", "issues": failed.get(fingerprint(latest), []),
                                            "candidate": latest}
                    if self.v2:
                        unknown = {key[2]:[msg] for key,msg in unconfirmed_checks.items() if key[:2] == (bid, inputs)}
                        best = adaptive.archive(self.root, module, bid, inputs, considered[bid],
                            {**failed, **unknown}, rejected_digests, self.policy.generation.retain_best_candidate)
                        if best:
                            diagnostics[bid] = {**best, "status":"structure_unconfirmed" if best["best"] in unknown else "rejected"}
                            ambiguous = any(i["classification"] == "ambiguous" for i in best["diagnostics"])
                            if ambiguous and self.current_plan and not any(i["classification"] == "implementation_error" for i in best["diagnostics"]):
                                verdict = adaptive.review(self, module, skeleton, bid, best, contract[bid])
                                if verdict:
                                    raise adaptive.Revalidate(*adaptive.revise(self, module, bid, verdict))
                        if bid in repairs:
                            diagnostics[bid]["assembly_repair"] = True
                    atomic_write_json(state, {"input_fingerprint": inputs, "rejected": failed,
                                              "status": diagnostics[bid]["status"], "validator_version": 2})
                    needed.add(bid)
            if self.v2:
                for bid in repairs.keys() - accepted.keys():
                    diagnostics.setdefault(bid, {})["assembly_repair"] = True
            prior_blocked = set(blocked)
            jobs = self._dispatch_jobs(revision, module, skeleton, ordered, accepted, needed - blocked,
                                       contract, diagnostics, interfaces, blocked)
            summary = {
                bid: ({"status": "accepted", "fingerprint": accepted[bid]["code_fingerprint"]} if bid in accepted
                      else {**diagnostics.get(bid, {"status": "missing"}),
                            **({"dispatch_failure": failure} if (failure := timeout_by_key.get(f"stage5/{module}/{bid}")) else {}),
                            **({"budget_exhausted": True} if bid in blocked else {})})
                for bid in ordered
            }
            self._save(f"generate/metadata/fragments/{module}.json", summary)
            if len(accepted) == len(ordered):
                return accepted
            if not jobs and self.v2 and prior_blocked != blocked:
                continue
            if not jobs:
                provisional = {}
                for bid in ordered:
                    if bid in accepted:
                        continue
                    record = {key: value for key, value in summary[bid].items() if key != "candidate"}
                    if _host_assembly_block(blocks[bid], skeleton):
                        record["host_assembly_only"] = True
                    preferred = []
                    if self.v2 and any(("another block shared signal" in issue or "clock/reset events differ" in issue
                                        or "Multiple drivers" in issue) for issue in record.get("issues", ())):
                        provisional[bid] = {**record, "status":"missing"}
                        continue
                    if self.v2 and diagnostics.get(bid, {}).get("best"):
                        preferred.append((diagnostics[bid]["candidate"], diagnostics[bid]["source_attempt"]))
                        record["status"] = "provisional"
                    elif bid in unconfirmed:
                        preferred.append((unconfirmed[bid]["candidate"], unconfirmed[bid]["source_attempt"]))
                    elif (prior := repairs.get(bid, {})).get("structure_check"):
                        preferred.append((prior["code"], prior["source_attempt"]))
                    for code, attempt in preferred + considered[bid]:
                        body = re.sub(r"//[^\n]*|/\*.*?\*/", "", code, flags=re.S)
                        if not re.search(r"\b(?:module|endmodule)\b", body):
                            record.update(code=code, source_attempt=attempt, code_fingerprint=fingerprint(code))
                            break
                    provisional[bid] = record
                raise GenerationExhausted(module, accepted, provisional)
            with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
                active = [
                    pool.submit(self._execute, task, self._reserve(task, keys, check_repair=check_repair),
                                self._kg_for("stage5", task.context, [entry["id"] for entry in task.context["blocks"]]))
                    for task, keys, check_repair in jobs
                ]
                try:
                    results = [future.result()[0] for future in active]
                except KeyboardInterrupt:
                    if isinstance(self.runtime, CodexRuntime):
                        self.runtime.cancelled.set()
                    raise
            for result in results:
                if result.reason == "environment" and not (self.v2 and result.outputs):
                    raise_environment_error(result)
                if result.reason == "interrupted":
                    raise KeyboardInterrupt

    def _directed(self, module, plan, assembled, code):
        from zerorepo.experiments.rtl_behavior_checks import templates, run_checks
        peers = behavior.neighbors(module, plan["shared_protocols"], self.accepted_ports)
        tests = templates(plan["module_order"][-1], module, "\n".join(self.sources.documents.values()), peers)
        if not tests:
            return []
        files = {**self.headers, **{name + ".v": source for name, source in assembled.items()},
                 module + ".v": ensure_header_prefix(code, self.required_headers)}
        root = self.root / "generate/metadata/directed"
        records = run_checks(root, module, files, tests)
        self._save(f"generate/metadata/directed/{module}.json", records)
        return records

    def _retry_driver(self, observed, failures, accepted_modules):
        # Use compiler-resolved outputs of actual instances only. Never guess an owner by module name.
        for inst in observed.instances:
            name = inst["module"]
            if name not in accepted_modules:
                continue
            pins = {pin for pin, net in inst["ports"].items() if re.fullmatch(implementation.NAME, net)
                    and any(re.search(r"\b" + re.escape(net) + r"\b", msg) for msg in failures)}
            if not pins:
                continue
            path = self.state / "assembly_repairs" / f"{name}.json"
            ledger = _read(path, {})
            for bid, entry in accepted_modules[name].items():
                writes = set(entry["observed"]["writes"])
                if not pins.intersection(writes):
                    continue
                history = ledger.get(bid, {}).get("code_fingerprints", [])
                digest = entry["code_fingerprint"]
                if len(history) >= CHECK_REPAIR_LIMIT or digest in history:
                    continue
                ledger[bid] = dict(code=entry["code"], code_fingerprint=digest,
                                   code_fingerprints=[*history, digest], source_attempt=entry["attempt_id"],
                                   issues=[*failures, f"Recheck producer outputs {sorted(pins & writes)}"])
                atomic_write_json(path, ledger)
                raise RetryProducer()

    def _module_context(self, revision, module, skeleton, interfaces, requirements, plan):
        """Build and gate the single-module generation context.

        All routing decisions are persisted.  This is intentionally host-owned
        so a model cannot silently change the public boundary or omit a required
        temporal obligation from its prompt.
        """
        module_contract = plan.get("module_contracts", {}).get(module)
        base = {"module": module, "module_id": module, "plan_revision": revision,
                "generation_unit": "module" if module_contract else "legacy_fragment",
                "dependencies": {}, "obligations": []}
        graph_context = []
        if self.graph is not None and self.policy.knowledge_graph.generation:
            try:
                graph_context = self.graph.task_context("stage5", module, base).get("graph_context", [])
            except PlanningEnvironmentError:
                if self.kg_mode == "required":
                    raise
        # Keep both architecture children and frozen external dependencies in
        # the module context.  Filtering only by ``children`` made the model
        # blind to fixed dependency interfaces even though the compiler saw
        # them.
        routed_interfaces = dict(sorted(interfaces.items()))
        evidence = []
        for path in sorted((self.root / "generate/evidence/modules" / module).glob("*.json")):
            evidence.append(_read(path, {}))
        consistency_issues = hard_conflicts(
            module=module, skeleton_header=skeleton.header,
            authority_header=self.boundary.get("target_interface") if module == self.task.required_top_module else skeleton.header,
            planned_interfaces=routed_interfaces,
        )
        self._save(f"plan/stage4/modules/{module}/planning_consistency.json",
                   {"status": "pass" if not consistency_issues else "fail", "issues": consistency_issues})
        if consistency_issues:
            raise PlanningCheckExhausted(f"stage4/consistency/{module}", consistency_issues)
        full_context = compile_module_context(
            module=module, plan=plan, skeleton=skeleton, interfaces=routed_interfaces,
            requirements=requirements, graph_context=graph_context,
            dependencies=[{"module": name, "interface": frame} for name, frame in sorted(routed_interfaces.items())],
            risks=plan.get("architecture_risks", []), evidence=evidence,
            max_items=self.policy.generation.context_max_items,
            authority_header=self.boundary.get("target_interface") if module == self.task.required_top_module else None,
            module_contract=module_contract,
            references=self.references,
            context_budget_tokens=self.policy.generation.context_budget_tokens,
            source_excerpt_chars=self.policy.generation.context_source_excerpt_chars,
        )
        full_context["plan_revision"] = revision
        if module == self.task.required_top_module and self.verification_interface_manifest.get("status") == "available":
            full_context["verification_interface"] = {
                "manifest_path": "plan/stage0/verification_interface_manifest.json",
                "required_port_names": self.verification_interface_manifest.get("required_port_names", []),
                "ports": self.verification_interface_manifest.get("ports", []),
                "branch_union": True,
                "instruction": "Preserve every listed public port. Conditional macros may change behavior, but may not remove an unverified public port.",
            }
        full_context["output_contract"] = {
            "path": f"output/{module}.v", "must_contain_one_module": module,
            "must_preserve_authority_ports": True, "must_compile": True,
        }
        # Compile a small model view after routing.  The full routed object is
        # retained as an audit receipt and never placed in the Codex prompt.
        context = compact_module_context(full_context)
        # Attach the final estimate and fingerprint together.  Two short
        # iterations remove the previous off-by-metadata discrepancy where the
        # estimate was taken before receipts were added.
        for _ in range(3):
            context["routing"]["estimated_tokens"] = estimate_context_tokens(context)
            context["context_fingerprint"] = fingerprint({key: value for key, value in context.items()
                                                           if key not in {"context_fingerprint", "receipts"}})
            context["receipts"] = {
                "context_fingerprint": context["context_fingerprint"],
                "selected_items": len(full_context.get("context_items", [])),
                "candidate_items": full_context.get("routing", {}).get("candidate_count", 0),
                "token_budget": self.policy.generation.context_budget_tokens,
                "kg_revision": getattr(self.graph, "revision", "unavailable"),
            }
        gate = context_gate(context)
        self._save(f"plan/stage4/modules/{module}/context_spec.json", context)
        self._save(f"plan/stage4/modules/{module}/context_gate.json", gate)
        self._save(f"plan/stage4/modules/{module}/context_receipt.json", {
            "schema_version": "rtl_module_context_receipt_v1",
            "module": module,
            "context_fingerprint": context["context_fingerprint"],
            "kg_revision": getattr(self.graph, "revision", "unavailable"),
            "routing": full_context.get("routing", {}),
            "context_items": full_context.get("context_items", []),
            "context_requirements": full_context.get("context_requirements", []),
            "source_provenance": full_context.get("source_provenance", {}),
            "source_catalog": full_context.get("source_catalog", []),
            "model_view_estimated_tokens": context.get("routing", {}).get("estimated_tokens", 0),
            "audit_estimated_tokens": full_context.get("routing", {}).get("estimated_tokens", 0),
        })
        if self.graph is not None:
            self._publish_graph("module_context", context)
        if gate["status"] == "fail":
            if self.graph is not None:
                self._publish_graph("context_conflict", {
                    "module": module, "identity": f"context_gate:{module}",
                    "kind": "context_gate", "issues": gate["issues"],
                })
            raise PlanningCheckExhausted(f"stage4/context/{module}", gate["issues"])
        if gate.get("status") == "pending":
            report = {
                "status": "pending", "module": module,
                "hard_failures": [], "pending_risks": gate.get("pending_risks", []),
                "context_gate": gate,
            }
            self._save(f"plan/stage4/modules/{module}/planning_gate_report.json", report)
            overall_path = self.root / "plan/stage4/planning_gate_report.json"
            overall = _read(overall_path, {})
            overall.setdefault("module_reports", {})[module] = report
            overall.setdefault("pending_risks", []).extend(gate.get("pending_risks", []))
            self._save("plan/stage4/planning_gate_report.json", overall)
        return context

    def _validate_atomic_module(self, module, skeleton, interfaces, code, location, temporal_rules=()):
        issues = []
        cleaned = re.sub(r"//[^\n]*|/\*.*?\*/", "", code, flags=re.S)
        declarations = re.findall(r"\bmodule\s+([A-Za-z_][A-Za-z0-9_$]*)", cleaned)
        if declarations != [module]:
            issues.append(f"Wrong module boundary: expected [{module!r}], got {declarations!r}")
        authority_header = self.boundary.get("target_interface") if module == self.task.required_top_module else None
        frame = (authority_header or skeleton.header) + "\n" + skeleton.declarations + "\nendmodule"
        issues.extend(interface_contract_errors(
            ansi_module_ports(code), ansi_module_ports(frame), label="Frozen module interface"))
        options = self._compiler_options(interfaces, location)
        options["warning_policy"] = self.policy.generation.warning_policy
        compiled = check_compiler(code, **options)
        if compiled["status"] != "pass":
            issues.extend(f"RTL compiler rejected module: {error}" for error in compiled["errors"])
        for warning in compiled.get("blocking_warnings", []):
            issues.append(f"RTL compiler blocking warning: {warning}")
        if module == self.task.required_top_module and self.verification_interface_manifest.get("status") == "available":
            required = set(self.verification_interface_manifest.get("required_port_names", ()))
            actual = {port.name for port in ansi_module_ports(code)}
            missing = sorted(required - actual)
            if missing:
                issues.append(f"Verification interface is missing required public ports: {missing}")
            probe_options = dict(options)
            probe_options["evidence_dir"] = self.root / "generate/metadata/compiler" / module / "verification_interface"
            probe = probe_verification_interface(code, self.verification_interface_manifest, probe_options, top_module=module)
            self._save(f"generate/metadata/compiler/{module}/verification_interface.json", {
                "status": probe.get("status"), "errors": probe.get("errors", []),
                "warnings": probe.get("warnings", []), "required_port_names": sorted(required),
                "actual_port_names": sorted(actual),
            })
            if probe.get("status") != "pass":
                issues.extend(f"Verification interface compiler rejected module: {error}"
                              for error in probe.get("errors", [])
                              if error)
        # Module-context generation deliberately has no module-level AST
        # observer.  The ANSI port parser is used only for the frozen public
        # interface check above.  The remaining observed-contract object is a
        # compatibility receipt for downstream artifact readers and contains
        # no inferred reads, writes, assignments or child-instance verdicts.
        observed = ObservedModuleContract(
            code_fingerprint=fingerprint(code), analysis_mode="unavailable",
            structural_status="unavailable", diagnostics=["module_level_ast_disabled"],
            ports=[{"name": port.name, "direction": port.direction, "width": str(port.width)}
                   for port in ansi_module_ports(code)],
        )
        temporal = check_temporal_rules(code, list(temporal_rules)) if self.policy.generation.enable_temporal_checks else {
            "status": "disabled", "issues": [], "monitors": []}
        return issues, observed, compiled, temporal

    def _generate_module_atomic(self, revision, module, skeleton, interfaces, requirements, plan):
        context = self._module_context(revision, module, skeleton, interfaces, requirements, plan)
        output = f"output/{module}.v"
        key = f"module_generation/{module}/{revision}"
        session_root = self.root / "generate/modules" / module / "session" / revision
        session_input = session_root / "input"
        session_output = session_root / "output"
        session_input.mkdir(parents=True, exist_ok=True)
        session_output.mkdir(parents=True, exist_ok=True)
        # The context pack and KG receipt are immutable inputs for all turns of
        # this module session.  Runtime dispatch files are refreshed per turn,
        # while these files make the provenance inspectable after a run.
        atomic_write_json(session_input / "context_pack.json", context)
        receipt_path = self.root / f"plan/stage4/modules/{module}/context_receipt.json"
        receipt = _read(receipt_path, {})
        atomic_write_json(session_input / "context_receipt.json", receipt or {
            **context.get("receipts", {}), "routing": context.get("routing", {}),
            "context_fingerprint": context.get("context_fingerprint", ""),
        })
        atomic_write_json(session_input / "authority.json", context.get("authority", {}))
        if self.verification_interface_manifest:
            atomic_write_json(session_input / "verification_interface_manifest.json",
                              self.verification_interface_manifest)
        # Give the agent an inexpensive exploration path.  The prompt carries
        # only selected excerpts, while the persistent workspace contains the
        # indexed source sections that can be opened when a selected excerpt is
        # insufficient.  These files are host-created inputs, not generated RTL.
        source_dir = session_input / "sources"
        source_dir.mkdir(parents=True, exist_ok=True)
        source_index = []
        for ref, source_text in sorted(self.references.items()):
            safe_ref = re.sub(r"[^A-Za-z0-9_.-]", "_", str(ref))
            relative = f"sources/{safe_ref}.md"
            atomic_write_text(session_input / relative, str(source_text))
            source_index.append({
                "ref": str(ref), "path": relative,
                "char_count": len(str(source_text)),
                "initial_excerpt_in_context": str(ref) in context.get("sources", {}),
            })
        atomic_write_json(session_input / "source_catalog.json", {
            "schema_version": "rtl_module_source_catalog_v1",
            "module": module, "sources": source_index,
            "lookup_instruction": "Open sources/<ref>.md when the initial context excerpt is insufficient.",
        })
        atomic_write_text(session_input / "specification.md", "\n\n".join(
            str(document) for document in self.sources.documents.values()
        ))
        session_state_path = self.state / "module_sessions" / f"{module}.json"
        session_state = _read(session_state_path, {})
        if session_state.get("plan_revision") != revision:
            session_state = {}

        def _hard_issue(text):
            lowered = str(text).lower()
            return any(token in lowered for token in (
                "wrong module boundary", "frozen module interface", "rtl compiler rejected",
                "blocking warning", "missing planned child", "undeclared", "multiple driver",
                "cannot bind child", "clock/reset", "duplicate declaration",
            ))

        def _archive(code, report, turn, status):
            digest = fingerprint(code)
            candidate_id = f"{status}-{turn}-{digest[:16]}"
            candidate_dir = self.root / f"generate/modules/{module}/candidates/{candidate_id}"
            candidate_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_json(candidate_dir / "input.json", context)
            atomic_write_json(candidate_dir / "context_receipt.json", _read(
                self.root / f"plan/stage4/modules/{module}/context_receipt.json",
                {"routing": context.get("routing", {})},
            ))
            atomic_write_json(candidate_dir / "static_report.json", report)
            candidate_record = ModuleCandidate(
                candidate_id=candidate_id, module=module, plan_revision=revision,
                code_fingerprint=digest, context_fingerprint=context.get("context_fingerprint", ""),
                status="selected" if status == "accepted" else "provisional",
                static_report=report, verification_report=report.get("temporal", {}),
                observed_contract=report.get("observed", {}), session_id=session_root.name,
                turn=turn, failure_class="; ".join(report.get("issues", [])[:3]),
            )
            atomic_write_json(candidate_dir / "candidate.json", candidate_record.model_dump(mode="json"))
            atomic_write_text(candidate_dir / f"{module}.v", code)
            canonical = self.root / f"generate/revisions/{revision}/modules/{module}/{digest}.v"
            if canonical.exists() and fingerprint(canonical.read_text()) != digest:
                raise ValueError(f"Frozen module candidate was modified: {module}")
            if not canonical.exists():
                atomic_write_text(canonical, code)
            atomic_write_text(self.root / f"generate/modules/{module}.v", code)
            return digest, canonical

        saved = _read(self.state / "atomic_modules" / f"{module}.json", {})
        if saved.get("plan_revision") == revision and saved.get("path"):
            frozen = self.root / saved["path"]
            if frozen.is_file() and fingerprint(frozen.read_text()) == saved.get("code_fingerprint"):
                code = frozen.read_text()
                issues, observed, compiled, temporal = self._validate_atomic_module(
                    module, skeleton, interfaces, code, f"generate/metadata/compiler/{module}/atomic/resume",
                    context.get("temporal_rules", []))
                if not issues:
                    report = {**saved, "observed": dump(observed), "compiler": compiled, "temporal": temporal,
                              "issues": [], "resumed": True}
                    if self.graph is not None:
                        self._publish_graph("module_candidate", module, revision, report)
                    return code, report
        failures = list(session_state.get("failures", []))
        last_code = ""
        last_report = None
        start_turn = int(session_state.get("turn", 0))
        current_candidate = session_output / f"{module}.v"
        if current_candidate.is_file():
            last_code = current_candidate.read_text()
            try:
                issues, observed, compiled, temporal = self._validate_atomic_module(
                    module, skeleton, interfaces, last_code,
                    f"generate/metadata/compiler/{module}/atomic/resume_session",
                    context.get("temporal_rules", []))
                last_report = {
                    "status": "pass" if not issues else "rejected", "attempt": start_turn,
                    "attempt_id": "persistent-session", "code_fingerprint": fingerprint(last_code),
                    "issues": issues, "observed": dump(observed), "compiler": compiled,
                    "temporal": temporal, "context_fingerprint": context.get("context_fingerprint", ""),
                    "context_gate": f"plan/stage4/modules/{module}/context_gate.json",
                }
                if not issues:
                    digest, canonical = _archive(last_code, last_report, start_turn, "accepted")
                    self._save(f"plan/state/native/atomic_modules/{module}.json", {
                        "status": "accepted", "plan_revision": revision,
                        "path": canonical.relative_to(self.root).as_posix(),
                        "code_fingerprint": digest, "attempt": start_turn,
                        "attempt_id": "persistent-session",
                    })
                    return last_code, last_report
            except PlanningEnvironmentError:
                raise
        max_turns = self.policy.generation.module_max_turns
        for turn in range(start_turn + 1, max_turns + 1):
            diagnostics = failures[-8:]
            task_context = {**context, "session_id": session_root.name, "turn": turn,
                            "dispatch_id": f"module/{module}/{revision}/{turn}",
                            "current_candidate_fingerprint": fingerprint(last_code) if last_code else "",
                            "diagnostics": diagnostics,
                            "repair_policy": {"same_workspace": True, "do_not_regenerate_from_scratch": True}}
            atomic_write_json(session_input / "diagnostics.json", {
                "module": module, "turn": turn, "context_fingerprint": context.get("context_fingerprint", ""),
                "kg_revision": context.get("receipts", {}).get("kg_revision", "unavailable"),
                "failures": diagnostics, "candidate_fingerprint": task_context["current_candidate_fingerprint"],
            })
            task = NativeTask(
                task_id=f"module-generation-{module}-turn-{turn}", operation="module_generation",
                instruction=(
                    "Work on one complete synthesizable SystemVerilog module in the persistent workspace. "
                    "Read input/dispatch.json and input/diagnostics.json, then inspect the existing "
                    f"candidate at {output} before editing it. "
                    f"Write exactly one file to {output}. The file must contain the complete module "
                    f"`{module}`, preserve the authority header ports and declarations, implement every "
                    "planned responsibility and temporal rule, and compile without undeclared signals. "
                    "Do not write fragments, explanations, markdown, or additional output files. "
                    "Repair the existing candidate in place and preserve behavior that is unrelated to "
                    "the reported diagnostics."
                ), context=task_context, outputs=(output,), headers=self.headers,
                skill=self.module_generation_skill, skill_name="rtl-module-generation",
            )
            try:
                reservation = self._reserve(task, [key])
                result, attempt_path = self._execute(
                    task, reservation, kg_session=self._kg_for("stage5", task_context, []),
                    workspace=session_root,
                )
            except WorkflowIncomplete as exc:
                failures.append(str(exc))
                self._save(session_state_path.relative_to(self.root), {
                    "status": "running", "plan_revision": revision, "module": module,
                    "session_path": session_root.relative_to(self.root).as_posix(), "turn": turn,
                    "context_fingerprint": context.get("context_fingerprint", ""), "failures": failures[-16:],
                })
                continue
            code = result.outputs.get(output, "")
            if not code and current_candidate.is_file():
                code = current_candidate.read_text()
            if code:
                atomic_write_text(current_candidate, code)
            location = f"generate/metadata/compiler/{module}/atomic/{turn}"
            if not code:
                failures.append(f"No declared output {output}: {result.diagnostics}")
                self._save(session_state_path.relative_to(self.root), {
                    "status": "running", "plan_revision": revision, "module": module,
                    "session_path": session_root.relative_to(self.root).as_posix(), "turn": turn,
                    "context_fingerprint": context.get("context_fingerprint", ""), "failures": failures[-16:],
                })
                continue
            issues, observed, compiled, temporal = self._validate_atomic_module(
                module, skeleton, interfaces, code, location, context.get("temporal_rules", []))
            digest = fingerprint(code)
            report = {
                "status": "pass" if not issues else "rejected", "attempt": turn,
                "turn": turn, "session_id": session_root.name, "attempt_id": attempt_path.name,
                "code_fingerprint": digest, "issues": issues,
                "observed": dump(observed), "compiler": compiled, "temporal": temporal,
                "context_fingerprint": context.get("context_fingerprint", ""),
                "context_gate": "plan/stage4/modules/%s/context_gate.json" % module,
            }
            self._save(f"generate/metadata/modules/{module}/attempt_{turn}.json", report)
            atomic_write_json(session_root / "turn_receipt.json", {
                "module": module, "turn": turn, "session_id": session_root.name,
                "context_fingerprint": context.get("context_fingerprint", ""),
                "kg_revision": context.get("receipts", {}).get("kg_revision", "unavailable"),
                "candidate_fingerprint": digest, "status": report["status"],
                "diagnostics": result.diagnostics, "attempt_id": attempt_path.name,
            })
            last_code, last_report = code, report
            if issues:
                evidence = make_failure_evidence(
                    test="module_static_validation", module=module,
                    message="; ".join(issues), temporal=bool(temporal["issues"]),
                    confidence=0.75, temporal_rules=[item.get("rule_id", "") for item in temporal["issues"]],
                )
                self._save(f"generate/evidence/modules/{module}/attempt_{turn}.json",
                           evidence.model_dump(mode="json"))
                if self.graph is not None:
                    self._publish_graph("failure_evidence", evidence.model_dump(mode="json"))
            if not issues:
                digest, canonical = _archive(code, report, turn, "accepted")
                self._save(f"plan/state/native/atomic_modules/{module}.json", {
                    "status": "accepted", "plan_revision": revision,
                    "path": canonical.relative_to(self.root).as_posix(),
                    "code_fingerprint": digest, "attempt": turn,
                    "attempt_id": attempt_path.name,
                })
                self._save(session_state_path.relative_to(self.root), {
                    "status": "accepted", "plan_revision": revision, "module": module,
                    "session_path": session_root.relative_to(self.root).as_posix(), "turn": turn,
                    "context_fingerprint": context.get("context_fingerprint", ""),
                    "code_fingerprint": digest, "failures": failures[-16:],
                })
                if self.graph is not None:
                    self._publish_graph("module_candidate", module, revision, report)
                return code, report
            failures.extend(issues)
            self._save(session_state_path.relative_to(self.root), {
                "status": "repairing", "plan_revision": revision, "module": module,
                "session_path": session_root.relative_to(self.root).as_posix(), "turn": turn,
                "context_fingerprint": context.get("context_fingerprint", ""),
                "code_fingerprint": digest, "failures": failures[-16:], "last_report": report,
            })
        # A compiler-clean candidate can be handed to the downstream debug
        # agent with explicit unresolved diagnostics.  This avoids discarding
        # useful RTL solely because a bounded semantic repair budget expired.
        if (self.policy.generation.allow_provisional_handoff and last_code and last_report
                and last_report.get("compiler", {}).get("status") == "pass"
                and not any(_hard_issue(issue) for issue in last_report.get("issues", []))):
            digest, canonical = _archive(last_code, last_report, max_turns, "provisional")
            provisional = {**last_report, "status": "provisional", "provisional": True,
                           "issues": last_report.get("issues", []) or ["Semantic validation remains pending"]}
            self._save(session_state_path.relative_to(self.root), {
                "status": "provisional", "plan_revision": revision, "module": module,
                "session_path": session_root.relative_to(self.root).as_posix(), "turn": max_turns,
                "context_fingerprint": context.get("context_fingerprint", ""),
                "code_fingerprint": digest, "failures": failures[-16:],
            })
            if self.graph is not None:
                self._publish_graph("module_candidate", module, revision, provisional)
            return last_code, provisional
        evidence_rows = []
        for path in sorted((self.root / "generate/evidence/modules" / module).glob("*.json")):
            evidence_rows.append(_read(path, {}))
        if self.policy.planning_revision.enabled and evidence_rows:
            request = make_revision_request(
                module=module, plan_revision=revision, evidence=evidence_rows,
                failed_repairs=len(failures),
                threshold=self.policy.planning_revision.trigger_after_failed_repairs,
            )
            self._save("plan/plan_revision_request.json", request.model_dump(mode="json"))
        raise AssemblyRejected(module, ["Persistent module generation exhausted", *failures[-8:]])

    def _assemble(self, revision, plan):
        self.current_plan = plan
        order = plan["module_order"]
        code_by_module = {}
        conservative_code = {}
        reports = {}
        evidence = {}
        pending = []
        accepted_module_records = {}
        accepted_fragments = {}
        degraded_fragments = {}
        module_status = {}
        unresolved = []
        self.accepted_ports = {}
        accepted_modules = {}
        for module in (behavior.generation_order(plan) if self.use_peers else order):
            skeleton = NativeSkeleton.model_validate(plan["skeletons"][module])
            index = plan["indices"][module]
            modules = {item["name"]: item for item in plan["decision"]["selected"]["modules"]}
            interfaces = {**self.boundary.get("dependency_interfaces", {}),
                          **{child: plan["interfaces"][child] for child in modules[module]["children"]}}
            if self.policy.method == "module_context_v1" or self.policy.generation.granularity == "module":
                try:
                    code, atomic_report = self._generate_module_atomic(
                        revision, module, skeleton, interfaces, plan["analysis"]["requirements"], plan)
                except AssemblyRejected as exc:
                    # A module-context run may hand a compilable interface
                    # skeleton to the downstream debug agent when all bounded
                    # repair turns were spent without a candidate.  The
                    # unresolved reason remains explicit in the handoff.
                    if not self.policy.generation.allow_provisional_handoff:
                        raise
                    code = ensure_header_prefix(
                        "\n".join([skeleton.header, skeleton.declarations,
                                  "// Provisional body. Functional repair is required.", "endmodule", ""]),
                        self.required_headers,
                    )
                    atomic_report = {
                        "status": "recovery_stub", "provisional": True, "attempt": 0,
                        "issues": list(exc.issues), "observed": {},
                        "compiler": {"status": "pending", "errors": []},
                        "temporal": {"status": "pending", "issues": []},
                        "context_fingerprint": "",
                    }
                    unresolved.extend(f"{module}: {item}" for item in exc.issues)
                if atomic_report.get("status") == "provisional" or atomic_report.get("provisional"):
                    module_status[module] = {
                        "status": atomic_report.get("status", "provisional"),
                        "session_id": atomic_report.get("session_id", ""),
                        "turn": atomic_report.get("turn", atomic_report.get("attempt", 0)),
                        "code_fingerprint": fingerprint(code),
                        "issues": atomic_report.get("issues", []),
                        "downstream_debug_required": True,
                    }
                    unresolved.extend(f"{module}: {item}" for item in atomic_report.get("issues", [])
                                      if f"{module}: {item}" not in unresolved)
                code = ensure_header_prefix(code, self.required_headers)
                code_by_module[module] = code
                reports[module] = {
                    "issues": atomic_report["issues"], "observed": atomic_report["observed"],
                    "generation_unit": "module",
                    "code_fingerprint": fingerprint(code), "attempt": atomic_report["attempt"],
                }
                if not atomic_report.get("provisional"):
                    accepted_modules[module] = {"code": code, "code_fingerprint": fingerprint(code),
                                                "observed": atomic_report["observed"]}
                    accepted_module_records[module] = {
                        "code_fingerprint": fingerprint(code),
                        "context_fingerprint": atomic_report.get("context_fingerprint", ""),
                        "generation_unit": "module",
                    }
                accepted_fragments[module] = {}
                if self.use_peers:
                    self.accepted_ports[module] = behavior.ports_for(module, plan, atomic_report["observed"])
                    if self.graph and self.graph.enhanced:
                        self._publish_graph("implementation", module, self.accepted_ports[module])
                for obligation in skeleton.obligations:
                    if obligation.phase == "verification" and obligation.evidence_required:
                        pending.append({"module": module, "id": obligation.id,
                                        "obligation_id": obligation.id, "phase": obligation.phase,
                                        "check_id": obligation.check_id, "evidence_required": True,
                                        "source_refs": obligation.source_refs, "generation_unit": "module"})
                for temporal_issue in atomic_report.get("temporal", {}).get("issues", []):
                    pending.append({"module": module, "id": temporal_issue.get("rule_id", "temporal"),
                                    "obligation_id": temporal_issue.get("rule_id", "temporal"),
                                    "phase": "verification", "check_id": "temporal",
                                    "evidence_required": False, "status": "pending",
                                    "evidence": temporal_issue, "generation_unit": "module"})
                self._save("generate/metadata/assembly_report.json", {"modules": reports,
                           "module_status": module_status, "obligation_results": evidence})
                continue
            verification_frame = self._compiler_options(interfaces, f"generate/metadata/compiler/{module}/assembly")
            child_ports = self._child_ports(interfaces)
            repair_path = self.state / "assembly_repairs" / f"{module}.json"
            while True:
                provisional = {}
                exhaustion = None
                try:
                    accepted = self._generate_module(revision, module, skeleton, index, interfaces,
                                                     plan["analysis"]["requirements"], plan.get("recovery_contract_amendment"))
                except GenerationExhausted as exc:
                    if not self._allows_degraded_handoff():
                        if not self.feedback:
                            raise
                        exhaustion = exc
                    accepted, provisional = exc.accepted, exc.provisional
                    if self.task.rtl_flow == "repo":
                        for block in skeleton.blocks:
                            if block.id in provisional and block.instance_stub:
                                provisional[block.id]["code"] = block.instance_stub
                                provisional[block.id]["code_fingerprint"] = fingerprint(block.instance_stub)
                                provisional[block.id]["source_attempt"] = "frozen_instance_binding"
                    unresolved.append(str(exc))
                    degraded_fragments[module] = {
                        bid: {**{key: value for key, value in row.items() if key != "code"}, "included": "code" in row}
                        for bid, row in provisional.items()
                    }
                bodies = [accepted[bid]["code"] if bid in accepted else
                          provisional[bid].get("code", f"// Unresolved fragment: {bid}") for bid in index]
                code = "\n".join([skeleton.header, skeleton.declarations,
                                  *bodies, "endmodule", ""])
                combinational = driven_net_signals(skeleton.header + "\n" + skeleton.declarations + "\nendmodule")
                combinational.update(signal for block in skeleton.blocks for signal in block.combinational_writes)
                structurally_unconfirmed = False
                structural_blocks = set()
                try:
                    issues, observed = assembly_issues(code, skeleton, module, child_interfaces=child_ports,
                                                       free_body=self.v2 and index == [adaptive.WHOLE],
                                                       combinational_outputs=combinational, **verification_frame)
                except StructureUnavailable as exc:
                    if not self._allows_degraded_handoff():
                        raise
                    structurally_unconfirmed = True
                    issues = [str(exc)]
                    observed = analyze_rtl(code, full_module=True, child_interfaces=child_ports)
                    observed.structural_status = "unavailable"
                    error_lines = {int(line) for line in re.findall(r"\bsource line (\d+)\b", str(exc))}
                    first = skeleton.header.count("\n") + skeleton.declarations.count("\n") + 3
                    for bid, body in zip(index, bodies, strict=True):
                        after = first + body.count("\n") + 1
                        if any(first <= line < after for line in error_lines):
                            structural_blocks.add(bid)
                        first = after
                instance_modules = {instance.get("module") for instance in observed.instances}
                missing_children = set(modules[module]["children"]) - instance_modules
                if missing_children and not structurally_unconfirmed:
                    issues.append(f"Missing planned child instances: {sorted(missing_children)}")
                critical = (list(behavior.functional_errors(module, plan, dump(observed)))
                            if self.feedback and not structurally_unconfirmed else [])
                directed = (self._directed(module, plan, code_by_module, code)
                            if self.feedback and not critical and not issues else [])
                failures = [f"{r['check_id']}: {r['evidence']}" for r in directed if r["status"] == "fail"]
                critical.extend(failures)
                issues.extend(critical)
                module_pending = []
                for item in directed:
                    if item["status"] == "pending":
                        module_pending.append(dict(item, id=item["check_id"], obligation_id=item["check_id"],
                                                   phase="verification", evidence_required=False,
                                                   fragments={k: v["code_fingerprint"] for k, v in accepted.items()}))
                    else:
                        evidence[f"{module}/{item['check_id']}"] = item
                for obligation in skeleton.obligations:
                    if (provisional and obligation.phase == "fragment"
                            and obligation.check_id not in FRAGMENT_OBLIGATION_CHECKS):
                        obligation = obligation.model_copy(update={"phase": "verification", "evidence_required": True})
                    required_verification = obligation.phase == "verification" and obligation.evidence_required
                    if not required_verification and (structurally_unconfirmed
                                                     or any(bid not in accepted for bid in obligation.roles)):
                        continue
                    identities = {bid: accepted[bid]["code_fingerprint"] for bid in obligation.roles if bid in accepted}
                    identity = {"module": module, "obligation_id": obligation.id, "fragments": identities}
                    if obligation.phase == "verification":
                        module_pending.append({**identity, **dump(obligation)})
                    elif obligation.phase == "assembly":
                        if not issues and (adaptive.pin_routing(obligation, skeleton, accepted, observed)
                                if self.v2 and obligation.check_id == "pin_routing" else
                                _assembly_evidence(obligation, skeleton, accepted, observed)):
                            evidence[f"{module}/{obligation.id}"] = {**identity, "status": "pass", "check_id": obligation.check_id}
                        else:
                            issues.append(f"Insufficient assembly evidence for obligation {obligation.id}")
                reports[module] = {"issues": issues, "observed": dump(observed), "fragments": index,
                                   **({"degraded_fragments": degraded_fragments[module]} if provisional else {})}
                self._save("generate/metadata/assembly_report.json", {"modules": reports, "obligation_results": evidence})
                if provisional:
                    if exhaustion and not critical:
                        raise exhaustion
                    unresolved.extend(f"{module}: {item}" for item in issues)
                    break
                if not issues:
                    break
                atomic_write_text(self.root / f"generate/metadata/partial/{module}.v", code)
                repairs = _read(repair_path, {})
                affected = []
                failed_roles = {bid for obligation in skeleton.obligations
                                if f"Insufficient assembly evidence for obligation {obligation.id}" in issues
                                for bid in obligation.roles}
                for block in skeleton.blocks:
                    prior = repairs.get(block.id, {})
                    history = prior.get("code_fingerprints", [prior["code_fingerprint"]] if prior else [])
                    digest = accepted[block.id]["code_fingerprint"]
                    if len(history) >= CHECK_REPAIR_LIMIT or digest in history or _host_assembly_block(block, skeleton):
                        continue
                    writes = set(block.writes) | set(accepted[block.id]["observed"]["writes"])
                    affected_by_check = (block.id in structural_blocks if structurally_unconfirmed else
                                         block.id in failed_roles or (critical and any(
                                             pin in issue for pin in block.reads for issue in critical)) or any(
                                             re.search(r"(?<![\w$])" + re.escape(signal) + r"(?![\w$])", issue)
                                             for issue in issues for signal in writes))
                    if affected_by_check:
                        affected.append((block.id, [*history, digest]))
                if not affected:
                    if critical:
                        if failures:
                            self._retry_driver(observed, failures, accepted_modules)
                        break
                    if self._allows_degraded_handoff():
                        unresolved.extend(f"{module}: {item}" for item in issues)
                        break
                    raise AssemblyRejected(module, issues)
                for bid, history in affected:
                    repairs[bid] = {"code_fingerprint": accepted[bid]["code_fingerprint"],
                                    "code_fingerprints": history, "code": accepted[bid]["code"], "issues": issues,
                                    "structure_check": structurally_unconfirmed,
                                    "source_attempt": accepted[bid]["attempt_id"]}
                atomic_write_json(repair_path, repairs)
            if critical:
                atomic_write_text(self.root / f"generate/metadata/blocked_contract/{module}.v", code)
                raise ContractBlocked(f"{module}: " + "; ".join(critical))
            code_by_module[module] = ensure_header_prefix(code, self.required_headers)
            if provisional:
                blocks = {block.id: block for block in skeleton.blocks}
                bodies = [accepted[bid]["code"] if bid in accepted else
                          blocks[bid].instance_stub or f"// Unresolved fragment: {bid}" for bid in index]
                conservative_code[module] = ensure_header_prefix(
                    "\n".join([skeleton.header, skeleton.declarations, *bodies, "endmodule", ""]),
                    self.required_headers,
                )
            if not provisional and not issues:
                accepted_modules[module] = accepted
            if self.use_peers and not provisional and not issues:
                ports = behavior.ports_for(module, plan, dump(observed))
                self.accepted_ports[module] = ports
                if self.graph and self.graph.enhanced:
                    self._publish_graph("implementation", module, ports)
            pending.extend(module_pending)
            accepted_fragments[module] = {bid: {
                "code_fingerprint": entry["code_fingerprint"], "contract_fingerprint": fingerprint(entry["expected"])
            } for bid, entry in accepted.items()}

        if self.coordinated or ("signal_contracts" in plan and self.policy.knowledge_graph.generation):
            findings = interface_evidence.audit(plan.get("signal_contracts", []), reports, code_by_module)
            if self.coordinated:
                reviews = coordination.recheck(plan, reports)
                findings.extend(reviews)
                if self.feedback:
                    reviews.extend(row for row in findings if row["kind"] == "agent_report" and row["status"] == "pending")
                for review in reviews:
                    module = review["module"]
                    identity = "interface_" + fingerprint(review)[:20]
                    pending.append(dict(module=module, id=identity, obligation_id=identity, phase="verification",
                                        check_id=review["kind"], evidence_required=False, review=review,
                                        fragments={bid: b["code_fingerprint"]
                                                   for bid, b in accepted_fragments[module].items()}))
            target = "interface_consistency" if "signal_contracts" in plan else "protocol_checks"
            self._save(f"generate/metadata/{target}.json", {
                "revision": revision, "contracts": plan.get("signal_contracts", []), "findings": findings})
            unresolved.extend("Interface: " + json.dumps(item, ensure_ascii=False) for item in findings
                              if item["status"] == "conflict" or item["kind"] == "agent_report")

        if self.task.rtl_flow == "repo" and code_by_module:
            top = order[-1]
            generated_names = set(code_by_module)
            external_interfaces = {name: frame for name, frame in self.boundary.get("dependency_interfaces", {}).items()
                                   if name not in generated_names}
            repository_source = "\n".join(code_by_module[module] for module in order if module in code_by_module)
            repository_options = self._compiler_options(
                external_interfaces, "generate/metadata/compiler/repository")
            repository_options.update({"headers": [], "top_module": self.task.required_top_module,
                                       "warning_policy": self.policy.generation.warning_policy})
            repository_compiled = check_compiler(repository_source, **repository_options)
            repository_report = {
                "status": repository_compiled["status"],
                "errors": repository_compiled.get("errors", []),
                "warnings": repository_compiled.get("warnings", []),
                "blocking_warnings": repository_compiled.get("blocking_warnings", []),
                "source_fingerprint": repository_compiled.get("source_fingerprint", ""),
            }
            self._save("generate/metadata/compiler/repository.json", repository_report)
            repository_blocking = repository_compiled.get("blocking_warnings", [])
            if repository_blocking:
                unresolved.extend(f"Repository compiler blocking warning: {warning}"
                                  for warning in repository_blocking)
            if repository_compiled["status"] != "pass" or repository_blocking:
                unresolved.extend(f"Repository compile: {error}" for error in repository_compiled.get("errors", []))
                if not self.policy.generation.allow_provisional_handoff:
                    raise AssemblyRejected(top, [*repository_compiled.get("errors", []), *repository_blocking])
            attempts = {"retained": code_by_module}
            conservative = {**code_by_module, **conservative_code}
            if conservative != code_by_module:
                attempts["accepted_only"] = conservative
            compile_reports = {}
            for label, candidate in attempts.items():
                options = self._compiler_options(
                    external_interfaces,
                    f"generate/metadata/compiler/repo_degraded/{label}",
                )
                options["headers"] = []  # Assembled bodies already include their required headers.
                compiled = check_compiler("\n".join(candidate[module] for module in order if module in candidate),
                                          top_module=self.task.required_top_module, **options)
                compile_reports[label] = {"status": compiled["status"], "errors": compiled["errors"],
                                         "blocking_warnings": compiled.get("blocking_warnings", [])}
                if compiled["status"] == "pass" and not compiled.get("blocking_warnings"):
                    if label == "accepted_only":
                        for module, records in degraded_fragments.items():
                            for bid, record in records.items():
                                if record.get("source_attempt") != "frozen_instance_binding":
                                    record["included"] = False
                    break
                unresolved.extend(compiled["errors"])
                unresolved.extend(f"Repository compiler blocking warning: {warning}"
                                 for warning in compiled.get("blocking_warnings", []))
                for module, source in candidate.items():
                    atomic_write_text(self.root / f"generate/metadata/partial/{label}/{module}.v", source)
            else:
                self._save("generate/metadata/assembly_report.json", {"modules": reports, "obligation_results": evidence,
                           "repository_compile": compile_reports})
                if any(re.search(r"/candidate\.sv:\d+", issue) for issue in compiled["errors"]):
                    raise AssemblyRejected(top, compiled["errors"])
                raise AssemblyRejected(top, ["Repository assembly requires compile repair", *unresolved])
            self._save("generate/metadata/assembly_report.json", {"modules": reports,
                       "module_status": module_status, "obligation_results": evidence,
                       "repository_compile": compile_reports, "selected_draft": label})
            code_by_module = candidate
        return self._publish_handoff(revision, {m: code_by_module[m] for m in order},
                                     accepted_fragments, pending, unresolved, degraded_fragments,
                                     accepted_modules=accepted_module_records, module_status=module_status)

    def _publish_handoff(self, revision, code_by_module, accepted_fragments, pending, unresolved, degraded_fragments,
                         accepted_modules=None, module_status=None):
        import shutil

        status = "degraded" if unresolved else "ready"
        kind = "degraded" if unresolved else "first"
        published = self.root / f"generate/snapshots/{revision}/{kind}/rtl"
        files = {**self.headers, **{f"{name}.v": code for name, code in code_by_module.items()}}
        hashes = {name: hashlib.sha256(value.encode()).hexdigest() for name, value in files.items()}
        if published.exists():
            actual = {path.name: _file_hash(path) for path in published.iterdir() if path.is_file() and not path.is_symlink()}
            if actual != hashes or len(list(published.iterdir())) != len(actual):
                raise ValueError("Previously frozen first candidate differs from assembled RTL")
        else:
            temporary = published.parent / f".rtl-{uuid4().hex}"
            temporary.mkdir(parents=True)
            for name, code in files.items():
                atomic_write_text(temporary / name, code)
            temporary.rename(published)
        # The mutable RTL view serves the existing standalone debug entry point.
        # The handoff always points at the immutable snapshot.
        self.layout.rtl.mkdir(parents=True, exist_ok=True)
        for name in files:
            destination = self.layout.rtl / name
            if not destination.exists() or not ready_snapshot(self.root):
                shutil.copyfile(published / name, destination)
        handoff = {
            "schema_version": NATIVE_PLANNING_VERSION, "run_id": self.run_id, "plan_revision": revision,
            "plan_fingerprint": revision, "status": status, "module_order": list(code_by_module),
            "accepted_modules": accepted_modules or {},
            "accepted_fragments": accepted_fragments, "report_path": "generate/metadata/assembly_report.json",
            "generation_unit": "module" if (self.policy.method == "module_context_v1"
                                               or self.policy.generation.granularity == "module") else "legacy_fragment",
            "snapshot_path": published.relative_to(self.root).as_posix(), "files": hashes,
            "snapshot_fingerprint": fingerprint(hashes), "pending_verification_obligations": pending,
            "unresolved": unresolved, "degraded_fragments": degraded_fragments,
            "module_status": module_status or {},
        }
        self._save("generate/metadata/assembly_handoff.json", dump(AssemblyHandoff.model_validate(handoff)))
        return published

    def _planning_fallback(self, failure):
        top = self.task.required_top_module
        frame = self.boundary["target_interface"]
        code = re.sub(r"\bendmodule\b\s*$", "// Implement the module body during functional repair.\nendmodule\n",
                      frame.rstrip())
        details = {"stage": failure.stage, "issues": failure.issues, "source": "fixed_public_interface"}
        plan = {"module_order": [top], "boundary": self.boundary, "planning_fallback": details}
        revision = fingerprint(plan)
        path = Path("plan/revisions") / revision / "plan.json"
        self._save(path, plan)
        self._save("plan/stage4/planning_gate_report.json", {"status": "degraded", "plan_revision": revision,
                   "plan_fingerprint": revision, "plan_path": path.as_posix(), "planning_fallback": details})
        self._save("generate/metadata/assembly_report.json", {"modules": {top: {"issues": failure.issues}},
                                                              "planning_fallback": details})
        return self._publish_handoff(revision, {top: ensure_header_prefix(code, self.required_headers)},
                                     {top: {}}, [], [str(failure)], {})

    def _allows_planning_fallback(self):
        return self.task.rtl_flow == "module" and self.task.module_task_context.get("benchmark") == "realbench"

    def _allows_degraded_handoff(self):
        provisional = self.policy.generation.allow_provisional_handoff and (
            self.task.rtl_flow == "module" or self.policy.method == "module_context_v1"
        )
        return self._allows_planning_fallback() or provisional or (
            self.task.rtl_flow == "repo" and os.environ.get("ZEROREPO_RTL_REPO_REPAIR") == "1"
        )

    def _load_inputs(self, task_input, resume, force_rebuild):
        task = PlannerTaskInput.model_validate(task_input)
        docs = []
        for filename in task.spec_md_files:
            path = Path(filename).expanduser()
            docs.extend(sorted(path.rglob("*.md")) if path.is_dir() else [path])
        boundary_top = task.module_task_context.get("top_module", "")
        if boundary_top and task.required_top_module and task.required_top_module != boundary_top:
            raise ValueError("Required top differs from the frozen module boundary")
        self.task = task = task.model_copy(update={
            "spec_md_files": list(dict.fromkeys(str(p.resolve()) for p in docs)),
            "required_top_module": boundary_top or task.required_top_module,
        })
        self.fast_module = (
            task.rtl_flow == "module"
            and task.module_task_context.get("benchmark") == "chipverilog"
            and self.policy.module_mode == "module_fast_v1"
        )
        if not docs or (task.rtl_flow == "module" and not (boundary_top and task.module_task_context.get("target_interface"))):
            raise ValueError("A specification and valid public task boundary are required")
        self.boundary = {key: value for key, value in task.module_task_context.items()
                         if key in {"top_module", "target_interface", "external_modules", "dependency_interfaces",
                                    "fixed_headers", "header_fingerprints", "public_contract", "interface_mode"}}
        self.sources = SourceIndex(self.root, task)
        self.ports, conflicts = specification_ports(self.sources.documents.values())
        public_contract = self.boundary.get("public_contract") or {}
        if task.module_task_context.get("benchmark") == "chipverilog" and public_contract.get("ports"):
            self.ports = [MarkdownPort(
                name=str(port.get("name", "")),
                direction=str(port.get("direction", "")),
                width=str(port.get("width", "1")),
            ) for port in public_contract["ports"] if port.get("name")]
            conflicts = []
            self._save("plan/stage0/public_contract.json", public_contract)
            if public_contract.get("contract_gaps"):
                raise PlanningEnvironmentError(
                    "ChipVerilog public contract is incomplete: "
                    + "; ".join(public_contract["contract_gaps"])
                )
        if interface := self.boundary.get("target_interface"):
            active_mode = self.boundary.get("interface_mode") == "active_preprocessed"
            active_macros = set(public_contract.get("active_macros", ()))
            interface_for_ports = (preprocess_verilog_conditionals(interface, active_macros)
                                   if active_mode else interface)
            fixed_ports = ansi_module_ports(interface_for_ports)
            if self.ports:
                conflicts.extend(interface_contract_errors(fixed_ports, self.ports,
                                                           label="Fixed top interface versus specification"))
            if task.rtl_flow == "module" and task.module_task_context.get("benchmark") == "realbench":
                # RealBench publishes a frozen target declaration alongside prose
                # that can include partial tables and dependency port descriptions.
                if conflicts:
                    self.logger.warning("Using the RealBench target declaration for %s. Markdown interface diagnostics: %s",
                                        task.required_top_module, "; ".join(conflicts))
                self.ports = fixed_ports
                conflicts = []
        if conflicts:
            raise WorkflowIncomplete("; ".join(conflicts))
        self.images = {i["file"]: i["original_path"] for i in self.sources.manifest["images"]}
        self.references = self.sources.read([*self.sources.sections, *(i["id"] for i in self.sources.manifest["images"])])
        descriptor = (_read(Path(os.environ["ZEROREPO_RTL_MODULE_DESCRIPTOR"])) or {}) if os.environ.get("ZEROREPO_RTL_MODULE_DESCRIPTOR") else {}
        reference_dir = descriptor.get("reference_dir")
        skill = self.state / "skill/SKILL.md"
        marker = self.root / "plan/state/planning_version.json"
        require_case_version(self.root, NATIVE_PLANNING_VERSION)
        existing = _read(marker)
        if existing and (force_rebuild or not resume):
            raise ValueError("Existing native case requires --resume; use a fresh case to rebuild")
        repo = Path(__file__).resolve().parents[3]
        self.skill = (skill if existing else repo / SKILL_PATH).read_text()
        self.coordinated = (self.v2 and task.rtl_flow == "repo" and self.policy.repo_coordination
                            and (not existing or "coordination_version" in existing))
        self.coordination_version = existing.get("coordination_version", 0) if existing else 2
        enabled = self.coordinated and self.coordination_version >= 2
        self.use_peers = enabled and self.policy.implementation_evidence
        self.feedback = enabled and self.policy.behavior_feedback
        planning_skill = self.state / "skill/rtl-skeleton-planning/SKILL.md"
        generation_skill = self.state / "skill/rtl-fragment-generation/SKILL.md"
        module_generation_skill = self.state / "skill/rtl-module-generation/SKILL.md"
        module_enabled = (task.rtl_flow == "module" or self.policy.method == "module_context_v1"
                          or self.policy.generation.granularity == "module")
        module_skill_source = module_generation_skill if module_generation_skill.is_file() else repo / MODULE_SKILL_PATH
        if self.coordinated:
            self.planning_skill = (planning_skill if existing else repo / PLANNING_SKILL_PATH).read_text()
            self.generation_skill = generation_skill.read_text() if existing else self.skill + adaptive.SKILL
        elif not existing:
            self.skill = self.skill.partition("\n## Coordinated repository dispatches only")[0]
        self.module_generation_skill = module_skill_source.read_text() if module_enabled else ""
        from zerorepo.rtl_impl.module_planner.agents.global_defines import (
            E203_CANONICAL_DEFINE_FILES, copy_e203_canonical_define_files, copy_official_define_file,
        )
        manifest = read_global_defines_manifest(self.root).get("global_define_files", [])
        staged_names = {entry["name"] for entry in manifest}
        if self.debug_config is not None and not task.module_task_context and not existing:
            if not set(E203_CANONICAL_DEFINE_FILES) <= staged_names:
                copy_e203_canonical_define_files(top_module=task.required_top_module, oracle_root=self.debug_config.oracle_root,
                                               workspace_root=self.root, output_root=self.root)
            if task.required_top_module.startswith(("sdc", "sd_")) and "sd_defines.v" not in staged_names:
                copy_official_define_file(task=task, module_name="sd_defines", workspace_root=self.root, output_root=self.root)
            manifest = read_global_defines_manifest(self.root).get("global_define_files", [])
        self.required_headers = [h["name"] for h in manifest if h.get("must_include")]
        public_contract = self.boundary.get("public_contract") or {}
        self.active_public_macros = set(public_contract.get("active_macros", ())) or None
        names = set(self.boundary.get("fixed_headers", [])) | {h["name"] for h in manifest}
        self.headers = {}
        for name in sorted(names):
            if Path(name).name != name:
                raise ValueError("Fixed header must be a basename")
            source = self.layout.rtl / name
            if not source.is_file() or source.is_symlink():
                raise PlanningEnvironmentError(f"Frozen public header unavailable: {name}")
            self.headers[name] = source.read_bytes().decode("utf-8")
        authority_header = self.boundary.get("target_interface", "")
        active_mode = self.boundary.get("interface_mode") == "active_preprocessed"
        active_macros = set(public_contract.get("active_macros", ()))
        authority_header = (preprocess_verilog_conditionals(authority_header, active_macros)
                            if active_mode else authority_header)
        authority_ports = [port.__dict__ for port in ansi_module_ports(authority_header)] if authority_header else []
        self.verification_interface_manifest = build_verification_interface_manifest(
            top_module=task.required_top_module,
            reference_dir=reference_dir,
            specification_ports=self.ports,
            authority_ports=authority_ports,
            active_macros=active_macros,
            active_only=active_mode,
        )
        self._save("plan/stage0/verification_interface_manifest.json", self.verification_interface_manifest)
        identity = {
            "version": NATIVE_PLANNING_VERSION, "runtime": "codex", "rtl_flow": task.rtl_flow,
            "rtl_flow_version": MODULE_FLOW_VERSION if task.rtl_flow == "module" else "repo",
            "input_fingerprint": fingerprint({"task": dump(task), "sources": self.sources.manifest, "headers": self.headers,
                                               "verification_interface": self.verification_interface_manifest}),
            "config_fingerprint": fingerprint({"limits": dump(self.policy if self.policy.method != "native_v1" else self.settings), "provider": getattr(self.runtime, "config", {}),
                                               "binary": getattr(self.runtime, "binary", "")}),
            "skill_fingerprint": fingerprint(self.skill),
        }
        if module_enabled:
            identity["module_generation_skill_fingerprint"] = fingerprint(self.module_generation_skill)
        if self.coordinated:
            identity.update(coordination_version=self.coordination_version, planning_skill_fingerprint=fingerprint(self.planning_skill),
                            generation_skill_fingerprint=fingerprint(self.generation_skill))
        if existing:
            self.run_id = existing["run_id"]
            candidate_identity = {**identity, "run_id": self.run_id}
            if candidate_identity != existing:
                # A repair-only resume must be able to consume an already
                # frozen handoff after the scheduler has rebuilt its runtime
                # descriptor.  That descriptor can change the Stage 0 input
                # digest even though the generated snapshot and all planning
                # artifacts are unchanged.  Keep the normal resume guard
                # strict, and allow only this explicit, handoff-backed path to
                # ignore that one digest.
                mismatches = {
                    key for key in set(candidate_identity) | set(existing)
                    if candidate_identity.get(key) != existing.get(key)
                }
                repair_only = os.environ.get("ZEROREPO_RTL_REPAIR_ONLY", "").strip().lower() in {
                    "1", "true", "yes", "on"
                }
                handoff_ready = ready_snapshot(
                    self.root, allow_degraded=self._allows_degraded_handoff()
                ) is not None
                if not (repair_only and handoff_ready and mismatches <= {"input_fingerprint"}):
                    raise ValueError("Native case input, runtime, configuration, or Skill changed; start a new case")
                self.logger.warning(
                    "Repair-only resume accepted frozen handoff despite input fingerprint drift"
                )
        else:
            self.run_id = uuid4().hex
            atomic_write_text(skill, self.skill)
            if self.coordinated:
                atomic_write_text(planning_skill, self.planning_skill)
                atomic_write_text(generation_skill, self.generation_skill)
            if module_enabled:
                atomic_write_text(module_generation_skill, self.module_generation_skill)
            atomic_write_json(marker, {**identity, "run_id": self.run_id})
        self._save("plan/stage0/authority_facts.json", {
            "schema_version": "rtl_authority_facts_v1",
            "source_priority": ["task_boundary", "frozen_headers", "specification", "planning", "implementation"],
            "top_module": task.required_top_module,
            "target_interface": authority_header,
            "ports": authority_ports,
            "specification_ports": [port.__dict__ for port in self.ports],
            "verification_interface_manifest": "plan/stage0/verification_interface_manifest.json",
            "fixed_headers": sorted(self.boundary.get("fixed_headers", {})),
            "fingerprint": fingerprint({"module": task.required_top_module, "header": authority_header,
                                         "ports": authority_ports}),
        })
        spec_facts = compile_spec_facts(task=task, boundary=self.boundary, ports=self.ports,
                                        references=self.references)
        self._save("plan/stage0/spec_facts.json", spec_facts)
        self._save("plan/stage0/authority_ledger.json",
                   authority_ledger(spec_facts, task=task, boundary=self.boundary))
        if self.v2:
            self._save("plan/state/native/policy.json", dump(self.policy))
        self.sources.freeze(task)
        for name, content in self.headers.items():
            atomic_write_text(self.state / "headers" / name, content)
        if self.boundary.get("target_interface"):
            compiled = check_compiler(self.boundary["target_interface"], **self._compiler_options(
                self.boundary.get("dependency_interfaces"), "plan/state/compiler/frozen_interface"))
            if compiled["status"] != "pass":
                raise PlanningEnvironmentError("Fixed module interface failed preflight: " + "; ".join(compiled["errors"]))

    def _publish_graph(self, stage, *args):
        if self.graph is not None:
            self.graph.publish(stage, *args)

    def _kg_module(self, context):
        module = context.get("module", {})
        module_name = module.get("name") if isinstance(module, dict) else module
        return context.get("module_id") or module_name or self.task.required_top_module

    def _kg_for(self, stage, context, blocks):
        if self.graph is None or (self.v2 and not (self.policy.knowledge_graph.generation
                                                    if stage == "stage5" else self.policy.knowledge_graph.planning)):
            return None
        return self.graph.session(stage, self._kg_module(context), blocks, context)

    def _plan_and_assemble(self, resume, end_stage):
        try:
            saved_plan = self._resume_plan() if resume else None
            revision, plan = saved_plan or self._planning()
        except PlanningCheckExhausted as exc:
            if end_stage != "stage6" or not self._allows_planning_fallback():
                raise
            self._planning_fallback(exc)
        else:
            if end_stage == "stage4":
                return {name: TaskIndex(module=name, block_ids=ids) for name, ids in plan["indices"].items()}
            while True:
                try:
                    self._assemble(revision, plan)
                    break
                except RetryProducer:
                    self._publish_graph("stage4", plan, revision)
                    continue
                except InterfaceConflict as exc:
                    revision, plan = self._repair_interfaces(plan, exc.conflicts)
                except adaptive.Revalidate as change:
                    revision, plan = change.revision, change.plan
                    self._publish_graph("stage4", plan, revision)
                except AssemblyRejected as exc:
                    replan = self.state / "assembly_replan.json"
                    if replan.exists():
                        raise
                    atomic_write_json(replan, {exc.module: exc.issues})
                    revision, plan = self._planning(self._frozen_analysis(plan), decision=plan["decision"])

    def run(self, task_input, resume=False, end_stage="stage4", force_rebuild=False, run_system_debug=True):
        from zerorepo.rtl_impl.kg_agent.planning_graph import NativePlanningGraph

        if end_stage not in {"stage4", "stage6"}:
            raise ValueError("Native workflow supports Stage 4 and Stage 6 completion targets")
        with _exclusive(self.root / "plan/state/native.lock"):
            error_path = self.root / "plan/state/module_environment_error.json"
            error_path.unlink(missing_ok=True)
            self.deadline = float(os.environ["ZEROREPO_RTL_WORKFLOW_DEADLINE"]) if "ZEROREPO_RTL_WORKFLOW_DEADLINE" in os.environ else None
            try:
                if isinstance(self.runtime, CodexRuntime):
                    self.runtime.cancelled.clear()
                self._load_inputs(task_input, resume, force_rebuild)
                self.graph = (NativePlanningGraph(self.kg_service, self.state / "kg", self.run_id, self.kg_mode)
                              if self.kg_mode != "disabled" else None)
                if self.fast_module:
                    self.graph = None
                elif self.policy.method == "direct" or (self.v2 and not (
                        self.policy.knowledge_graph.planning or self.policy.knowledge_graph.generation)):
                    self.graph = None
                elif self.v2 and self.graph:
                    policy = self.policy.knowledge_graph
                    self.graph.implementation_evidence = self.use_peers and policy.generation
                    if self.graph.implementation_evidence and "strategy" not in policy.model_fields_set:
                        policy = policy.model_copy(update={"strategy": "retrieval"})
                    self.graph.policy = (policy if self.task.rtl_flow == "repo" else
                                         policy.model_copy(update={"strategy": "legacy"}))
                self._recover_attempts()
                self._load_stage5_recovery()
                self._load_single_block_recovery()
                if self.graph is not None:
                    self.graph.preflight()
                    self._publish_graph("stage0", _read(self.root / "plan/stage0/spec_facts.json", {}),
                                        _read(self.root / "plan/stage0/authority_ledger.json", {}))
                handoff_path = self.root / "generate/metadata/assembly_handoff.json"
                prior = ready_snapshot(self.root, allow_degraded=self._allows_degraded_handoff()) if end_stage == "stage6" else None
                if prior is None and self.policy.method == "direct":
                    adaptive.direct(self)
                elif prior is None:
                    if end_stage == "stage4":
                        return self._plan_and_assemble(resume, end_stage)
                    try:
                        self._plan_and_assemble(resume, end_stage)
                    except (PlanningCheckExhausted, ContractBlocked, AssemblyRejected, GenerationExhausted) as exc:
                        if not (self.coordinated and self._allows_degraded_handoff()):
                            raise
                        from .repository_recovery import recover
                        self.logger.warning("Local repairs exhausted, starting joint repository recovery: %s", exc)
                        recover(self, exc)
                handoff = _read(handoff_path)
                order = handoff["module_order"]
                result = PipelineResult(schema_version=NATIVE_PLANNING_VERSION, task_id=self.task.task_id,
                                        module_order=order, module_files=[
                    ModuleResult(module=name, fragment_file=str(self.layout.rtl / f"{name}.v"),
                                 merged_file=str(self.layout.rtl / f"{name}.v")) for name in order
                ])
                saved = _read(self.layout.artifact("stage6_merge.json"), {})
                if saved.get("system_debug"):
                    return PipelineResult.model_validate(saved)
                self._save("generate/metadata/stage6_merge.json", dump(result))
                if run_system_debug and self.debug_config is not None:
                    from zerorepo.rtl_impl.debug_agent.system_debug_runner import SystemDebugRunner
                    debug_config = self.debug_config
                    if self.task.module_task_context:
                        debug_config = replace(debug_config, max_trials=min(15, debug_config.max_trials))
                    if self.kg_service is not None and self.kg_service.is_enabled():
                        # System repair queries the structural graph for module,
                        # block, signal, and instance evidence.  Native planner
                        # runs can arrive here through a resume path that skips
                        # planning, so refresh the actual merged RTL explicitly
                        # before opening the Codex debug session.
                        try:
                            kg_sync = self.kg_service.refresh_repo_files(
                                changed_paths=[str(record.merged_file) for record in result.module_files],
                                stage="post_codegen", filter_to_planned_skeleton=False,
                            )
                            self._save("debug/kg_sync.json", {
                                "status": "available", "stage": "post_codegen", **kg_sync,
                            })
                        except Exception as exc:
                            self._save("debug/kg_sync.json", {
                                "status": "error", "stage": "post_codegen",
                                "error": f"{type(exc).__name__}: {exc}",
                            })
                            if getattr(self.kg_service, "mode", "required") == "required":
                                raise PlanningEnvironmentError(
                                    f"Required KG refresh before system repair failed: {exc}"
                                ) from exc
                    runner = SystemDebugRunner(config=debug_config, workspace_root=self.root, output_root=self.root,
                                               repo_root=Path.cwd(), logger=self.logger, kg_service=self.kg_service)
                    outcome = runner.run_system(top_module=self.task.required_top_module or order[-1], task=self.task,
                        spec_text="\n\n".join(self.sources.documents.values()),
                        contract_json=json.dumps(handoff), merged_records=result.module_files,
                        **({"force_repair": True} if handoff["status"] == "degraded" else {}))
                    result.system_debug = asdict(outcome)
                    result.latest_system_debug = result.system_debug
                    if str(getattr(outcome, "status", "")).lower() not in {"pass", "passed", "ok"}:
                        trace = _read(Path(outcome.trace_report_path), {}) if outcome.trace_report_path else {}
                        divergence = trace.get("first_divergence", {}) if isinstance(trace, dict) else {}
                        evidence = make_failure_evidence(
                            test="system_debug", module=self.task.required_top_module or order[-1],
                            message=outcome.reason or str(outcome.status),
                            signal=divergence.get("signal", "") if isinstance(divergence, dict) else "",
                            expected=str(divergence.get("expected", "")) if isinstance(divergence, dict) else "",
                            actual=str(divergence.get("actual", "")) if isinstance(divergence, dict) else "",
                            first_divergence_cycle=divergence.get("cycle") if isinstance(divergence, dict) else None,
                            confidence=0.8 if divergence else 0.45,
                            temporal=bool(divergence),
                        )
                        self._save("generate/evidence/system_debug.json", evidence.model_dump(mode="json"))
                        if self.graph is not None:
                            self._publish_graph("failure_evidence", evidence.model_dump(mode="json"))
                        if self.policy.planning_revision.enabled:
                            request = make_revision_request(
                                module=self.task.required_top_module or order[-1],
                                plan_revision=handoff["plan_revision"], evidence=[evidence],
                                failed_repairs=int(result.system_debug.get("debug_trials", 0)),
                                threshold=self.policy.planning_revision.trigger_after_failed_repairs,
                            )
                            self._save("plan/plan_revision_request.json", request.model_dump(mode="json"))
                    self._save("generate/metadata/stage6_merge.json", dump(result))
                return result
            except (PlanningEnvironmentError, WorkflowIncomplete) as exc:
                status = "blocked" if isinstance(exc, PlanningEnvironmentError) else "incomplete"
                if status == "blocked":
                    details = {"kind": "model_transport", "connection_failure": exc.failure} if isinstance(exc, ModelEndpointError) else {}
                    atomic_write_json(error_path, {"status": "tool_error", "message": str(exc),
                                                   "version": NATIVE_PLANNING_VERSION, **details})
                gate_path = self.root / "plan/stage4/planning_gate_report.json"
                gate = _read(gate_path, {})
                if end_stage == "stage6":
                    if _read(self.root / "generate/metadata/assembly_handoff.json", {}).get("status") not in {"ready", "degraded"}:
                        self._save("generate/metadata/assembly_handoff.json", {"schema_version": NATIVE_PLANNING_VERSION,
                                   "status": "blocked_contract" if self.feedback and isinstance(exc, ContractBlocked) else status,
                                   "plan_revision": gate.get("plan_revision"), "unresolved": [str(exc)]})
                if gate.get("status") not in {"pass", "pending"}:
                    self._save("plan/stage4/planning_gate_report.json", {**gate, "status": status, "issues": [str(exc)],
                               **({"failed_stage": exc.stage} if isinstance(exc, PlanningCheckExhausted) else {})})
                raise
