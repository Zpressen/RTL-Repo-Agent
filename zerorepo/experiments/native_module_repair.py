"""Functional repair of a frozen native-planner candidate."""
from dataclasses import asdict, replace
import json
import logging
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace

from .common import atomic_json, read_json, tree_fingerprint
from .repair_budget import MODULE_REPAIR_LIMIT
from .rtl_temporal_checks import required_obligations_fingerprint


def matching_evaluation(output: Path, fingerprint: str, checks_fingerprint=None) -> dict:
    result = read_json(output / "evaluation.json", {})
    if (result.get("status") in {"pass", "fail"} and result.get("source_fingerprint") == fingerprint
            and result.get("required_obligations_fingerprint") == checks_fingerprint):
        return result
    return {}


def prepare_final_source(seed, state, path, script, environment, execute, remaining):
    """Reuse initial evidence, run the debugger on failure, and select final RTL."""
    root = Path(state["directory"])
    verification = root / "verification"
    handoff = read_json(root / "workspace/generate/metadata/assembly_handoff.json", {})
    degraded = handoff.get("status") == "degraded"
    checks = None if state.get("native_method") else required_obligations_fingerprint(handoff)
    fingerprint = tree_fingerprint(seed)
    initial = verification / "initial" / "result"
    initial.parent.mkdir(parents=True, exist_ok=True)
    previous = state.get("initial_evaluation_file") or state.get("evaluation_file")
    # Historical native runs evaluated this very assembly as their final result.
    for output in dict.fromkeys([Path(previous).parent if previous else initial, initial]):
        evaluation = matching_evaluation(output, fingerprint, checks)
        if evaluation:
            initial = output
            break
    else:
        if initial.exists():
            initial = Path(tempfile.mkdtemp(prefix="initial-result-", dir=initial.parent))
        initial.mkdir(exist_ok=True)
        state.update(phase="initial_verification", execution_status="verifying",
                     initial_evaluation_file=str(initial / "evaluation.json"))
        atomic_json(path, state)
        _, reason = execute([state["python"], str(script), "_verify", state["task_descriptor"],
                             str(seed), str(initial)], environment, "initial_", remaining())
        evaluation = matching_evaluation(initial, fingerprint, checks)
        if reason or not evaluation:
            detail = read_json(initial / "evaluation.json", {}).get("message", "")
            state.update(execution_status=reason or "interrupted", evaluation_status="tool_error",
                         reason="Initial verification interrupted" + (f": {detail}" if detail else ""))
            return None

    state.update(initial_evaluation_file=str(initial / "evaluation.json"),
                 initial_evaluation_status=evaluation["status"], initial_rtl_fingerprint=fingerprint,
                 initial_failure_kind=evaluation.get("failure_kind"),
                 initial_simulation_mismatches=evaluation.get("mismatches"),
                 initial_simulation_samples=evaluation.get("samples"),
                 assembly_handoff_status=handoff.get("status", "ready"),
                 max_repair_rounds=state.get("max_repair_rounds") or MODULE_REPAIR_LIMIT)
    if evaluation["status"] == "pass" and not degraded:
        state.update(repair_rounds_used=0, native_repair_status="initial_pass")
        return seed
    if evaluation.get("failure_kind") == "obligation_pending" and not degraded:
        state.update(repair_rounds_used=0, native_repair_status="verification_pending")
        return seed

    saved = verification / "native_repair.json"
    limit_override = state.get("native_repair_limit_override")

    def repair_finished(report):
        return report.get("status") in {"fixed", "fail"} and (
            limit_override is None or report.get("max_repair_rounds") == limit_override)

    report = read_json(saved, {})
    if not repair_finished(report):
        state.update(phase="repair", execution_status="running", evaluation_status="not_run", native_repair_status="running")
        atomic_json(path, state)
        code, reason = execute([state["python"], str(script), "_native_module_repair", str(path)],
                               environment, "native_repair_", remaining())
        report = read_json(saved, {})
        if reason == "timed_out" and state.get("native_method"):
            private = root / "workspace/debug/system" / state["top_module"] / "state/codex_private"
            counters = read_json(private / "session_state.json", {}).get("counters", {})
            state.update(native_repair_status="deadline", repair_rounds_used=counters.get("validation_trials", 0))
            baseline = private / "accepted_baseline/merged"
            return baseline if baseline.is_dir() and any(baseline.glob("*.v")) else seed
        if reason or code or not repair_finished(report):
            state.update(execution_status=reason or "interrupted", evaluation_status="tool_error",
                         reason=report.get("reason") or "Functional repair interrupted")
            return None
    if report.get("initial_rtl_fingerprint") != fingerprint:
        raise ValueError("Repair report belongs to a different assembled candidate")
    candidate = Path(report["generated_dir"]).resolve()
    if not candidate.is_relative_to(root / "workspace/debug") or tree_fingerprint(candidate) != report["rtl_fingerprint"]:
        raise ValueError("Functional repair candidate changed after publication")
    state.update(repair_rounds_used=report["debug_trials"], native_repair_status=report["status"],
                 native_repair_file=str(saved))
    return candidate


def repair(path: Path) -> int:
    """Run the configured debugger in a worker-owned, resumable subprocess."""
    from zerorepo.config.checkpoint_config import CheckpointManager
    from zerorepo.rpg_gen.base.llm_client import LLMConfig
    from zerorepo.rtl_impl.debug_agent.adapters import debug_openai_config_from_planner_config
    from zerorepo.rtl_impl.debug_agent.debug_runner import RtlDebugConfig
    from zerorepo.rtl_impl.debug_agent.system_debug_runner import SystemDebugRunner
    from zerorepo.rtl_impl.module_planner.workflow import ready_snapshot
    from zerorepo.rtl_impl.rtl_kg import RTLKgService
    from .common import protect_config, redact
    from .config import load_config
    from .realbench import public_evaluation

    state = read_json(path)
    root = Path(state["directory"])
    workspace = root / "workspace"
    output = root / "verification/native_repair.json"
    config = load_config(root / "runtime/config.yaml")
    _, credentials = protect_config(config)
    logging.basicConfig(level=logging.INFO)
    logger = logging.getLogger(__name__)
    try:
        top = state["top_module"]
        seed = ready_snapshot(workspace, allow_degraded=True)
        fingerprint = state["initial_rtl_fingerprint"]
        if seed is None or tree_fingerprint(seed) != fingerprint:
            raise ValueError("Frozen native assembly changed before repair")
        initial = Path(state["initial_evaluation_file"]).parent
        handoff = read_json(workspace / "generate/metadata/assembly_handoff.json")
        evaluation = matching_evaluation(initial, fingerprint, None if state.get("native_method") else required_obligations_fingerprint(handoff))
        degraded = handoff["status"] == "degraded"
        if evaluation.get("status") not in ({"pass", "fail"} if degraded else {"fail"}):
            raise ValueError("Pre-repair evidence no longer matches the frozen assembly")
        evidence = root / "verification/repair_initial_evidence"
        module_level = state.get("benchmark") == "realbench"
        if module_level:
            public_result = public_evaluation(evaluation, initial)
        else:
            from .verification import public_system_evaluation

            submitted = {**evaluation, "submitted_files": [p.name for p in seed.iterdir() if p.is_file()]}
            public_result = public_system_evaluation(submitted)
        atomic_json(evidence / "evaluation.json", public_result)
        for name in ("wave.vcd", "trace_report.json"):
            if (initial / name).is_file() and not (evidence / name).is_file():
                shutil.copyfile(initial / name, evidence / name)

        debug_config = RtlDebugConfig.from_mapping(config["rtl_debug"], openai_config=
            debug_openai_config_from_planner_config(LLMConfig.from_dict(config["llm"])))
        debug_config = replace(debug_config, enabled=True, max_trials=state["max_repair_rounds"],
                               codex_timeout=state.get("native_repair_timeout", debug_config.codex_timeout))
        graph = None
        kg_config = config.get("rtl_kg", {})
        policy = read_json(workspace / "plan/state/native/policy.json", {})
        if kg_config.get("enabled") and policy.get("knowledge_graph", {}).get("debugging", True):
            graph = RTLKgService(repo_path=workspace / "generate/rtl",
                                 checkpoint_manager=CheckpointManager(workspace / "plan/state/kg"),
                                 repo_data={}, config=kg_config, logger=logger)
            graph.initialize()
        spec = root / "input/rtl_dataset" / state["task"] / state["spec_name"]
        boundary = read_json(spec.with_name("task_context.json"), {}) if module_level else {}
        task = SimpleNamespace(spec_md_files=[str(spec)], module_task_context=boundary,
                               codex_validation_limit_override=state.get("native_repair_limit_override"),
                               retain_candidate_on_debug_timeout=True)
        contract = {"boundary": boundary, "requirements": read_json(workspace / "plan/stage1/requirements.json", []),
                    "assembly_handoff": handoff}
        spec_text = spec.read_text(encoding="utf-8")
        extend_repo = not module_level and state.get("native_repair_limit_override") is not None
        if extend_repo:
            # Use the exact prompt and trace bound to this session, including older trace formats.
            # DebugHistory.select independently checks source, prompt, contract, verifier and provider hashes.
            private = workspace / "debug/system" / top / "state/codex_private"
            saved = read_json(private / "run_descriptor.json")
            original = json.loads(saved["contract_json"])
            if any(original.get(key) != value for key, value in contract.items()):
                raise ValueError("Frozen assembly or requirements changed since repair")
            spec_text, contract = saved["spec_text"], original
        elif policy.get("method") == "adaptive_v2" and policy["repair"]["responsibility_guided"]:
            from zerorepo.rtl_impl.module_planner.repair_trace import trace_bundle
            trace = trace_bundle(workspace, handoff, public_result, policy["repair"])
            atomic_json(evidence / "responsibility_trace.json", trace)
            contract["responsibility_trace"] = trace
            spec_text += ("\nUse the initial responsibility trace as hypotheses only. Start at the first "
                          "observed divergence, check the relevant owners, control and upstream signals against "
                          "the current RTL, then make a localized fix. Freeze the public top, headers, module set, "
                          "clock/reset events and write owners. Only if joint_interfaces is true, you may add "
                          "or resize internal ports with all parent bindings in one patch. Use exact-width "
                          "direct nets and preserve directions and existing port order. Avoid combinational loops.\n"
                          + json.dumps(trace, ensure_ascii=False))
        if degraded and not extend_repo:
            revision = handoff["plan_revision"]
            plan = read_json(workspace / "plan/revisions" / revision / "plan.json")
            if planning_fallback := plan.get("planning_fallback"):
                contract["planning_fallback"] = planning_fallback
                if planning_fallback.get("source") == "repository_recovery":
                    spec_text += ("\n\nThe repository was generated jointly after local repairs failed. "
                                  "Verify the reported issues against the current RTL and simulation evidence.")
                else:
                    spec_text += ("\n\nThe initial RTL is a declaration-only module from the fixed public interface. "
                                  "Implement the complete module using the specification and the diagnostics below.")
            contract["degraded_block_contracts"] = {
                module: [block for block in plan.get("skeletons", {}).get(module, {}).get("blocks", [])
                         if block["id"] in blocks and not blocks[block["id"]].get("host_assembly_only")]
                for module, blocks in handoff["degraded_fragments"].items()
            }
            spec_text += ("\n\n## Recovery from a partial assembly\n"
                          "Complete missing logic and resolve the retained fragment or assembly diagnostics. "
                          "Use the frozen block requirements below and preserve the public interface. "
                          "Host assembly checks are performed by the controller. "
                          "Validate a complete candidate with the trusted verifier.\n"
                          + json.dumps({"unresolved": handoff["unresolved"], "blocks": contract["degraded_block_contracts"]},
                                       ensure_ascii=False))
        runner = SystemDebugRunner(config=debug_config, workspace_root=workspace,
                                   output_root=workspace, repo_root=workspace, kg_service=graph, logger=logger)
        private = runner.debug_root / top / "state/codex_private"
        counters = read_json(private / "session_state.json", {}).get("counters", {})
        resume = debug_config.backend == "codex" and counters.get("validation_trials", 0) > 0
        if state.get("native_repair_limit_override") is not None and not resume:
            raise ValueError("Cannot extend budget without an existing Codex repair session")
        candidate = private / "accepted_baseline/merged" if resume else seed
        report = runner.run_system(top_module=top, task=task, spec_text=spec_text,
                                   contract_json=json.dumps(contract, ensure_ascii=False),
                                   merged_records=[], candidate_root=candidate, initial_evidence=evidence,
                                   require_codex_resume=resume, force_repair=degraded)
        result = asdict(report)
        if report.status in {"fixed", "fail"}:
            result["max_repair_rounds"] = state["max_repair_rounds"]
            result["rtl_fingerprint"] = tree_fingerprint(Path(report.generated_dir))
            result["initial_rtl_fingerprint"] = fingerprint
            if debug_config.backend == "codex":
                result["debug_trials"] = runner.codex_validation_trials
        atomic_json(output, result)
        return int(report.status not in {"fixed", "fail"})
    except Exception as exc:
        reason = redact(f"{type(exc).__name__}: {exc}", credentials.values())
        atomic_json(output, {"status": "error", "reason": reason})
        print(reason, flush=True)
        return 1
