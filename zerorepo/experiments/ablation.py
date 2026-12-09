"""Ordered repository ablations with reusable, immutable stage artifacts."""
from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256
import json
import logging
from pathlib import Path
import re
import shutil
import tempfile
import time
from types import SimpleNamespace

from .common import ACTIVE, SCRIPT, atomic_json, config_fingerprint, is_alive, protect_config, read_json, redact, tree_fingerprint


PILOT_TASKS = ("aes_cipher_top", "aes_inv_cipher_top", "sdc_controller", "e203_ifu", "e203_exu_alu")
GROUPS = {
    "ours_full": {"agent": "zerorepo", "phases": ("planning", "generation", "initial_verification", "repair")},
    "ours_pg_codex_r": {"agent": "zerorepo", "phases": ("reuse_plan_and_rtl", "codex_repair")},
    "ours_p_codex_gr": {"agent": "codex", "phases": ("reuse_plan", "codex_generation", "initial_verification", "codex_repair")},
    "codex_full": {"agent": "codex", "phases": ("codex_full",)},
}
NATIVE_REPAIR_GROUPS = {"ours_pg_codex_r", "ours_p_codex_gr"}
FIXED_HEADERS = {"sdc_controller": ("sd_defines.v",),
                 "e203_ifu": ("config.v", "e203_defines.v"), "e203_exu_alu": ("config.v", "e203_defines.v")}
RTL_SUFFIXES = {".v", ".sv", ".vh", ".svh"}
PLAN_FILES = ("stage1/target.json", "stage1/requirements.json", "stage2/architecture.json", "stage3/interfaces.json",
              "stage4/module_plans.json", "stage4/planning_gate_report.json")
WAITING = ACTIVE | {"queued", "interrupted", "cancelled"}
PLANNER_TRANSPORT_FAILURE = re.compile(
    r"ZeroRepo execution failed: API request failed: \{'error_type': "
    r"'(APIConnectionError|RemoteProtocolError|ConnectError|ReadError|WriteError|ProxyError|ConnectTimeout)'"
)
STAGE5_REASONING_TIMEOUT = re.compile(
    r"ZeroRepo execution failed: API request stopped: reasoning_timeout; "
    r"phase=reasoning; stage=stage5_codegen;"
)


def configure(args):
    if args.benchmark != "rtl_dataset" or args.rtl_flow != "repo" or args.round_robin or args.agents:
        raise ValueError("Repository ablation uses rtl_dataset system tasks and its four fixed groups")
    args.tasks = args.tasks or list(PILOT_TASKS)
    args.agents = list(GROUPS)
    args.repeats = 2 if args.repeats is None else args.repeats
    if args.repeats not in (1, 2):
        raise ValueError("Repository ablation supports --repeats 1 or 2")
    args.max_active_runs = 4 if args.max_active_runs is None else args.max_active_runs
    args.concurrency_per_task = 1


def debug_backend(group, config):
    if group == "ours_full":
        return str(config.get("rtl_debug", {}).get("backend") or "repo_react").strip().lower()
    return "codex"


def preflight(config, tasks):
    from .config import preflight as check, executable_info
    from zerorepo.rtl_spec_reader import public_testbench_top

    planner_config = deepcopy(config)
    planner_config.setdefault("rtl_debug", {}).update(enabled=True, backend=debug_backend("ours_full", config))
    report = check(planner_config, tasks, ["zerorepo", "codex"])
    ours, codex = (report["agents"][agent] for agent in ("zerorepo", "codex"))
    debug_binary = config.get("rtl_debug", {}).get("codex_bin") or codex.get("executable")
    debug = executable_info([debug_binary or "codex"])
    codex_errors = list(dict.fromkeys([*codex["errors"], *debug["errors"]]))
    report["agents"] = {
        "ours_full": ours,
        "ours_pg_codex_r": {**ours, "errors": list(dict.fromkeys([*ours["errors"], *codex_errors]))},
        "ours_p_codex_gr": {**codex, "errors": list(dict.fromkeys([*ours["errors"], *codex_errors]))},
        "codex_full": codex,
    }
    for name, task in tasks.items():
        info = report["tasks"][name]
        task["top_module"] = name if name in PILOT_TASKS else public_testbench_top(Path(task["spec"]))
        if not task["top_module"]:
            info["errors"].append("Cannot determine the DUT top module from the system testbench")
        for header in FIXED_HEADERS.get(name, ()):
            if not (Path(info.get("reference_dir", task["directory"])) / header).is_file():
                info["errors"].append(f"Missing canonical header: {header}")
    report["codex_debug_binary"] = debug.get("executable")
    return report


def preview(args, config, tasks, report):
    runs = [{"task": task, "group": group, "phases": [*details["phases"], "final_verification"],
             "errors": [*report["tasks"][task]["errors"], *report["agents"][group]["errors"]]}
            for group, details in GROUPS.items() for task in tasks]
    for run in runs:
        if run["group"] == "ours_full":
            run["phases"][-2] = "codex_debug" if debug_backend("ours_full", config) == "codex" else "repo_react"
    data = {"ablation": "repo", "model": config["llm"]["model"], "groups": list(GROUPS), "total": len(runs),
            "attempt_limit": args.repeats, "maximum_attempts": len(runs) * args.repeats,
            "maximum_total_concurrency": min(len(tasks), args.max_active_runs), "preflight": report, "runs": runs}
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(f"Repository ablation: {len(runs)} combinations, up to {data['maximum_attempts']} attempts")
        for run in runs:
            status = "; ".join(run["errors"]) if run["errors"] else "READY"
            print(f"{run['group']} / {run['task']} | {' -> '.join(run['phases'])} | {status}")
    return int(any(row["errors"] for row in runs))


def snapshot_headers(task, preflight_report, snapshot):
    names = FIXED_HEADERS.get(task["name"], ())
    headers = {}
    for name in names:
        source = Path(preflight_report.get("reference_dir", task["directory"])) / name
        if source.is_file():
            frozen = snapshot / "fixed_headers" / name
            frozen.parent.mkdir(exist_ok=True)
            shutil.copyfile(source, frozen)
            headers[name] = sha256(frozen.read_bytes()).hexdigest()
    return {"repo_ablation": True, "fixed_headers": headers}


def copy_public_task(descriptor, target):
    source = Path(descriptor["snapshot"])
    target.mkdir(parents=True)
    shutil.copyfile(source / Path(descriptor["spec"]).name, target / Path(descriptor["spec"]).name)
    for folder in ("figures", "fixed_headers"):
        if (source / folder).is_dir():
            shutil.copytree(source / folder, target / folder)
    (target / "verify_test").mkdir()


def install_headers(workspace, headers):
    from zerorepo.rtl_impl.artifact_layout import ArtifactLayout
    from zerorepo.rtl_impl.module_planner.agents.global_defines import write_global_defines_manifest

    layout = ArtifactLayout(workspace)
    layout.rtl.mkdir(parents=True, exist_ok=True)
    entries = []
    for file in sorted(headers.glob("*")):
        if not file.is_file() or file.suffix not in RTL_SUFFIXES:
            continue
        target = (layout.rtl / file.name).absolute()
        shutil.copyfile(file, target)
        entries.append({"name": file.name, "module": file.stem, "source": str(file), "workspace_path": str(target),
                        "mode": "frozen_system_header", "must_include": file.name != "config.v"})
    if entries:
        write_global_defines_manifest(workspace_root=workspace, output_root=workspace, entries=entries)
    return [entry["workspace_path"] for entry in entries]


def _by_combination(states):
    grouped = defaultdict(list)
    for state in states:
        grouped[state["ablation_group"], state["task"]].append(state)
    return {key: sorted(rows, key=lambda row: row["repeat"]) for key, rows in grouped.items()}


def results(states):
    rows = []
    for (group, task), attempts in _by_combination(states).items():
        started = [row for row in attempts if row.get("started_at") is not None]
        winner = next((row for row in started if row["execution_status"] not in WAITING and row["evaluation_status"] == "pass"), None)
        evaluations = {row["evaluation_status"] for row in attempts}
        execution = {row["execution_status"] for row in attempts}
        if winner:
            status = "pass"
        elif execution == {"skipped"}:
            status = "skipped"
        elif "interrupted" in execution:
            status = "interrupted"
        elif execution & WAITING:
            status = "pending"
        elif "tool_error" in evaluations:
            status = "tool_error"
        elif "fail" in evaluations:
            status = "fail"
        else:
            status = "blocked" if "blocked" in execution else "fail"
        rows.append({"task": task, "group": group, "status": status, "attempts_started": len(started),
                     "attempt_limit": len(attempts), "passing_run_id": winner["run_id"] if winner else None})
    return rows


def _persist(state):
    atomic_json(Path(state["directory"]) / "experiment.json", state)


def resume_expired_ours(state, path):
    """Requeue an adopted worker that was launched before timeout opt-out."""
    end = state.get("ended_at") or time.time()
    state["elapsed_before_resume"] = state.get("elapsed_before_resume", 0) + max(
        0, end - state.get("segment_started_at", state["started_at"]))
    final = state.get("ablation_phase") == "final_verification" and bool(state.get("final_verification_directory"))
    state.update(execution_status="queued", evaluation_status="not_run", reason="",
                 resume_count=state.get("resume_count", 0) + 1, continued_at=time.time(),
                 resume_phase="final_verification" if final else "agent", in_place_resume=final)
    for key in ("ended_at", "worker_identity", "agent_identity", "descendants", "failure_phase", "stop_reason"):
        state.pop(key, None)
    atomic_json(path, state)


def _source_for(state, sources):
    required = ("plan_fingerprint", "initial_rtl_fingerprint", "initial_evaluation_fingerprint") if (
        state["ablation_group"] == "ours_pg_codex_r") else ("plan_fingerprint",)
    for source in sorted(sources, key=lambda row: row["repeat"] != state["repeat"]):
        if all(source.get(key) for key in required) and (
                "initial_evaluation_fingerprint" not in required or source.get("initial_evaluation_status") in {"pass", "fail"}):
            return source
    return None


def eligible_runs(manifest, states, *, run_ids=None, parallel_groups=False):
    groups = _by_combination(states.values())
    runnable = set()
    for group in manifest["ablation_groups"]:
        waiting = False
        for (label, task), attempts in groups.items():
            if label != group:
                continue
            previous = None
            for state in attempts:
                if run_ids is not None and state["run_id"] not in run_ids:
                    previous = state
                    continue
                status = state["execution_status"]
                if status == "queued":
                    if previous and previous["execution_status"] in WAITING:
                        waiting = True
                        break
                    if previous and previous["evaluation_status"] != "fail" and not previous.get("ablation_retryable"):
                        state.update(execution_status="skipped", reason="First attempt passed or has no design failure to retry")
                        _persist(state)
                        continue
                    if label in {"ours_pg_codex_r", "ours_p_codex_gr"} and not state.get("artifact_source_run_id"):
                        source = _source_for(state, groups["ours_full", task])
                        if source is None:
                            state.update(execution_status="blocked", reason="No completed Ours artifact for this phase",
                                         failure_phase="artifact_handoff")
                            _persist(state)
                            continue
                        state.update(artifact_source_run_id=source["run_id"], artifact_source_attempt=source["repeat"],
                                     artifact_source_dir=source["directory"])
                        _persist(state)
                    runnable.add(state["run_id"])
                if state["execution_status"] in WAITING:
                    waiting = True
                previous = state
        if waiting and not parallel_groups:
            break
    return runnable


@contextmanager
def _new_snapshot(destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".snapshot-", dir=destination.parent) as temp:
        staging = Path(temp) / "files"
        staging.mkdir()
        yield staging
        staging.rename(destination)


def _copy_snapshot(source, target, fingerprint):
    if not fingerprint or not source.is_dir() or tree_fingerprint(source) != fingerprint:
        raise ValueError(f"Frozen ablation artifact changed: {source}")
    if not target.exists():
        with _new_snapshot(target) as staging:
            shutil.copytree(source, staging, dirs_exist_ok=True)
    if tree_fingerprint(target) != fingerprint:
        raise ValueError(f"Copied ablation artifact changed: {target}")


def _export_plan(workspace, destination, top):
    plan = workspace / "plan"
    gate = read_json(plan / "stage4/planning_gate_report.json", {})
    modules = read_json(plan / "stage4/module_plans.json", {}).get("module_order", [])
    if gate.get("status") != "pass" or top not in modules:
        raise ValueError("Ours did not complete the planning gate for the required DUT top")
    if not destination.exists():
        with _new_snapshot(destination) as staging:
            files = list(PLAN_FILES)
            for module in modules:
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", module):
                    raise ValueError(f"Invalid planned module name: {module}")
                files.extend((f"stage3/modules/{module}/skeleton.json", f"stage3/modules/{module}/signal_index.json",
                              f"stage4/modules/{module}/tasks.json"))
            for name in files:
                target = staging / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(plan / name, target)
    return tree_fingerprint(destination)


def _capture_rtl(source, target):
    if source.is_symlink():
        raise ValueError("Ablation RTL must be submitted as files in its own output directory")
    tree_fingerprint(source)
    if not target.exists():
        with _new_snapshot(target) as staging:
            for path in sorted(source.iterdir()):
                if path.is_file() and path.suffix in RTL_SUFFIXES:
                    shutil.copyfile(path, staging / path.name)
    return tree_fingerprint(target)


def _initial_paths(root):
    return root / "artifacts/initial_rtl", root / "verification/initial/public"


def _assembly_handoff(root):
    return root / "artifacts/assembly_handoff.json"


def _freeze_assembly_handoff(root, state):
    reports = {path.stem: read_json(path) for path in sorted(
        (root / "workspace/generate/metadata/handoff").glob("*.json"))}
    if not reports:
        return
    handoff = {name: report for name, report in reports.items() if not report.get("merge_accepted")
               and (report.get("deferred") or report.get("assembly_issues"))}
    target = _assembly_handoff(root)
    if target.exists():
        if read_json(target) != handoff:
            raise ValueError("Frozen assembly handoff changed")
    else:
        atomic_json(target, handoff)
    state.update(assembly_handoff_fingerprint=sha256(target.read_bytes()).hexdigest(),
                 initial_contract_status="unconfirmed" if handoff else "checked",
                 deferred_fragment_count=sum(len(report["deferred"]) for report in handoff.values()))


def _read_assembly_handoff(root, state):
    fingerprint = state.get("assembly_handoff_fingerprint")
    if not fingerprint:
        return {}
    path = _assembly_handoff(root)
    if not path.is_file() or sha256(path.read_bytes()).hexdigest() != fingerprint:
        raise ValueError("Frozen assembly handoff changed")
    return read_json(path)


def _phase(state, phase):
    state["ablation_phase"] = phase
    _persist(state)


def set_repair_budget(state, config):
    group = state["ablation_group"]
    if group == "codex_full" or group in NATIVE_REPAIR_GROUPS:
        from .repair_budget import REPO_CODEX_REPAIR_LIMIT
        backend, unit, limit = "codex", "validated_revisions", REPO_CODEX_REPAIR_LIMIT
        if group == "codex_full":
            state.setdefault("ablation_phase", "codex_full")
    else:
        limit = int(config.get("rtl_debug", {}).get("max_trials", 30))
        if debug_backend(group, config) == "repo_react":
            backend, unit = "repo_react", "repair_actions"
        else:
            backend, unit, limit = "codex_debug", "validated_candidates", min(limit, 30)
            if group == "ours_full" and state.get("codex_repair_validation_limit") is not None:
                limit = state["codex_repair_validation_limit"]
                if type(limit) is not int or limit < 1:
                    raise ValueError("The Codex repair validation limit must be a positive integer")
    state.update(repair_backend=backend, repair_budget_unit=unit, repair_budget_limit=limit)


def _adopt_artifacts(state, root):
    source = Path(state["artifact_source_dir"])
    original = read_json(source / "experiment.json")
    if original["run_id"] != state["artifact_source_run_id"] or original["task"] != state["task"]:
        raise ValueError("Ablation artifact source does not match the selected attempt")
    target_plan = root / "input/ours_plan"
    _copy_snapshot(source / "artifacts/plan", target_plan, original["plan_fingerprint"])
    state["plan_fingerprint"] = original["plan_fingerprint"]
    if state["ablation_group"] == "ours_pg_codex_r":
        for upstream, local, field in zip(_initial_paths(source), _initial_paths(root),
                                          ("initial_rtl_fingerprint", "initial_evaluation_fingerprint")):
            _copy_snapshot(upstream, local, original[field])
            state[field] = original[field]
        state["initial_evaluation_status"] = original["initial_evaluation_status"]
        state["initial_evaluation_file"] = str(_initial_paths(root)[1] / "evaluation.json")
        if original.get("assembly_handoff_fingerprint"):
            handoff = _read_assembly_handoff(source, original)
            target = _assembly_handoff(root)
            if not target.is_file():
                atomic_json(target, handoff)
            for key in ("assembly_handoff_fingerprint", "initial_contract_status", "deferred_fragment_count"):
                state[key] = original[key]
            _read_assembly_handoff(root, state)
    _persist(state)


def _record_initial(state, seed, public, output):
    from .verification import public_system_evaluation

    evaluation = read_json(output / "evaluation.json", {"status": "tool_error", "message": "Initial verifier did not publish a result"})
    if evaluation.get("status") in {"pass", "fail"} and evaluation.get("source_fingerprint") != tree_fingerprint(seed):
        raise ValueError("Initial verifier evaluated a different RTL snapshot")
    if not public.exists():
        with _new_snapshot(public) as staging:
            safe = public_system_evaluation(evaluation)
            atomic_json(staging / "evaluation.json", safe)
            for name in ("wave.vcd", "trace_report.json"):
                if (output / name).is_file():
                    shutil.copyfile(output / name, staging / name)
    state.update(initial_evaluation_status=evaluation["status"], initial_evaluation_fingerprint=tree_fingerprint(public),
                 initial_evaluation_file=str(public / "evaluation.json"))
    _persist(state)
    if evaluation["status"] == "tool_error":
        state.update(ablation_tool_error=evaluation.get("message") or "Initial verification could not complete",
                     failure_phase="initial_verification")


def run_stages(state, path, manifest, config, launch, stop, secrets):
    from . import adapters
    from .native_codex import isolated_experiment
    from .runner import attach_repo_codex_budget, attempt_timeout, elapsed_seconds, run_process
    from .realbench import MODULE, clean_code

    root = Path(state["directory"])
    workspace = root / "workspace"
    group = state["ablation_group"]
    seed, public = _initial_paths(root)
    limit = attempt_timeout(manifest, state)
    log_offsets = {}

    def execute(command, environment, prefix, stdin=None, model_connection=None):
        remaining = None if limit is None else limit - elapsed_seconds(state)
        if stop.is_set() or remaining is not None and remaining <= 0:
            return 1, "interrupted" if stop.is_set() else "timed_out"
        if group == "ours_full" and prefix in {"planning_", "generation_"}:
            stderr = root / "logs" / f"{prefix}stderr.log"
            log_offsets[stderr] = stderr.stat().st_size if state.get("resume_count") and stderr.is_file() else 0
        return run_process(command, state=state, path=path, environment=environment, stdin=stdin,
                           stop=stop, timeout=remaining, prefix=prefix, secrets=secrets, model_connection=model_connection)

    def stage_failure(phase, code):
        state["failure_phase"] = phase
        stderr = root / "logs" / f"{phase}_stderr.log"
        if code and stderr in log_offsets and stderr.is_file():
            with stderr.open("rb") as stream:
                stream.seek(log_offsets[stderr])
                segment = stream.read().decode("utf-8", "replace")
            diagnostic = PLANNER_TRANSPORT_FAILURE.search(segment)
            if diagnostic:
                state["verification_environment_error"] = {
                    "status": "tool_error", "kind": "model_transport",
                    "message": f"{diagnostic[1]} after model request retries",
                }
                return code, "interrupted"
            if phase == "generation" and STAGE5_REASONING_TIMEOUT.search(segment):
                state["verification_environment_error"] = {
                    "status": "tool_error", "kind": "model_reasoning_timeout",
                    "message": "Stage 5 reached the reasoning timeout before producing RTL",
                }
                return code, "interrupted"
        infrastructure = read_json(workspace / "plan/state/module_environment_error.json", {})
        if infrastructure:
            state["ablation_tool_error"] = infrastructure["message"]
        else:
            state["ablation_design_failure"] = f"{phase} did not produce a complete handoff (exit {code})"
        return 1, ""

    if group == "ours_full":
        destination = root / "artifacts/plan"
        base = [arg for arg in launch["command"] if arg != "--resume"]
        if not state.get("plan_fingerprint"):
            _phase(state, "planning")
            resume = ["--resume"] if (workspace / "plan/state/planning_version.json").is_file() else []
            code, reason = execute([*base, *resume, "--plan"], launch["env"], "planning_")
            if reason:
                return code, reason
            if code:
                return stage_failure("planning", code)
            try:
                state["plan_fingerprint"] = _export_plan(workspace, destination, state["top_module"])
            except (OSError, ValueError):
                return stage_failure("planning", code)
            from zerorepo.config.checkpoint_config import CheckpointManager
            from zerorepo.rtl_impl.artifact_layout import ArtifactLayout
            projection = CheckpointManager(ArtifactLayout(workspace).checkpoint).get_path("rtl_kg_planning_projection")
            if projection.is_file():
                frozen = root / "artifacts/plan_projection.json"
                atomic_json(frozen, read_json(projection))
                state["plan_projection_sha256"] = sha256(frozen.read_bytes()).hexdigest()
            _persist(state)
        elif tree_fingerprint(destination) != state["plan_fingerprint"]:
            raise ValueError("Ours plan changed after publication")
        if not state.get("initial_rtl_fingerprint"):
            _phase(state, "generation")
            code, reason = execute([*base, "--resume", "--generate"], launch["env"], "generation_")
            if reason:
                return code, reason
            if code:
                return stage_failure("generation", code)
            _freeze_assembly_handoff(root, state)
            state["initial_rtl_fingerprint"] = _capture_rtl(workspace / "generate/rtl", seed)
            _persist(state)
    else:
        _adopt_artifacts(state, root)
        if group == "ours_p_codex_gr" and not state.get("initial_rtl_fingerprint"):
            _phase(state, "codex_generation")
            with isolated_experiment(state, config, launch) as (command, environment, connection):
                code, reason = execute(command, environment, "", launch["stdin"], connection)
            if reason:
                return code, reason
            if code:
                return stage_failure("generation", code)
            state["initial_rtl_fingerprint"] = _capture_rtl(workspace / "rtl", seed)
            # The native repair stage uses a separate Codex home and session.
            state["in_place_resume"] = False
            state.pop("continuation_session_id", None)
            state.pop("output_limit_resume", None)
            _persist(state)
    if not seed.is_dir() or tree_fingerprint(seed) != state["initial_rtl_fingerprint"]:
        raise ValueError("Initial RTL changed after publication")
    top = state["top_module"]
    if not any(top in MODULE.findall(clean_code(file.read_text(encoding="utf-8")))
               for file in seed.iterdir() if file.suffix in {".v", ".sv"}):
        return stage_failure("generation", 0)
    if not state.get("initial_evaluation_fingerprint"):
        _phase(state, "initial_verification")
        output = root / "verification/initial/result"
        code, reason = execute([state["python"], str(SCRIPT), "_verify", state["task_descriptor"], str(seed), str(output)],
                               launch["env"], "initial_")
        if reason:
            return code, reason
        _record_initial(state, seed, public, output)
    if state["initial_evaluation_status"] == "tool_error":
        state.setdefault("ablation_tool_error", "Initial verification could not complete")
        return 1, ""
    if tree_fingerprint(public) != state["initial_evaluation_fingerprint"]:
        raise ValueError("Initial verification evidence changed after publication")
    chosen = seed
    code, reason = 0, ""
    state.setdefault("repair_budget_used", 0)
    if state["initial_evaluation_status"] == "fail" and group in NATIVE_REPAIR_GROUPS:
        from .repair_budget import freeze_final
        from zerorepo.rtl_impl.debug_agent.system_debug_runner import SystemDebugRunner

        if not state.get("repair_budget_dir"):
            SystemDebugRunner._copy_rtl_tree(seed, workspace / "rtl", replace=True)
            atomic_json(root / "input/initial_evaluation.json", read_json(public / "evaluation.json"))
            attach_repo_codex_budget(state, Path(state["config"]).parent, initial=(seed, public))
        _phase(state, "codex_repair")
        repair_launch = adapters.prepare(state, config, native_repair=True)
        with isolated_experiment(state, config, repair_launch) as (command, environment, connection):
            code, reason = execute(command, environment, "repair_", repair_launch["stdin"], connection)
        if code and not reason and _native_repair_output_limit(root):
            return code, "interrupted"
        if reason and reason != "repair_budget_exhausted":
            return code, reason
        chosen = freeze_final(Path(state["repair_budget_dir"]), workspace / "rtl")
    elif state["initial_evaluation_status"] == "fail":
        _phase(state, "repair")
        repair_launch = adapters.prepare(state, config, repair=True) if state["agent"] == "codex" else launch
        environment = {**repair_launch["env"], "CODEX_HOME": str(root / "runtime/codex_repair_home")}
        if state.get("codex_repair_timeout_seconds") is not None:
            environment["ZEROREPO_CODEX_TIMEOUT"] = str(state["codex_repair_timeout_seconds"])
        repair_result = root / "verification/repair.json"
        if not repair_result.is_file():
            repair_code, repair_reason = execute([state["python"], str(SCRIPT), "_ablation_repair", str(path)], environment, "repair_")
            if repair_reason:
                return repair_code, repair_reason
        result = read_json(repair_result, {})
        if result.get("status") not in {"fixed", "fail"}:
            state.update(ablation_tool_error=result.get("reason") or "System repair did not complete", failure_phase="repair")
            return 1, ""
        state["repair_budget_used"] = result["debug_trials"]
        chosen = Path(result["generated_dir"])
        if not chosen.is_dir() or tree_fingerprint(chosen) != result["rtl_fingerprint"]:
            raise ValueError("Repair candidate changed after publication")
    final = root / "artifacts/final_rtl"
    _copy_snapshot(chosen, final, tree_fingerprint(chosen))
    shutil.copytree(final, workspace / "rtl", dirs_exist_ok=True)
    # The generator may have left files which the repairer removed.
    for file in (workspace / "rtl").iterdir():
        if file.is_file() and not (final / file.name).is_file():
            file.unlink()
    _phase(state, "final_verification")
    return code, reason


def finalize_state(state):
    root = Path(state["directory"])
    group = state["ablation_group"]
    if group == "codex_full":
        calls = root / "verification/history/calls.jsonl"
        if calls.is_file() and (entries := calls.read_text().splitlines()):
            first = json.loads(entries[0])
            state.update(initial_rtl_fingerprint=first.get("source_fingerprint"),
                         initial_evaluation_file=str(Path(first["output"]) / "evaluation.json"))
            evaluation = Path(state["initial_evaluation_file"])
            if evaluation.is_file():
                state["initial_evaluation_fingerprint"] = sha256(evaluation.read_bytes()).hexdigest()
        state["repair_budget_used"] = state.get("repair_rounds_used", state.get("reported_repair_rounds"))
    if state["execution_status"] in {"interrupted", "timed_out", "error"}:
        state.setdefault("failure_phase", state.get("ablation_phase", "codex_full"))
    if state["evaluation_status"] == "not_run" and state["execution_status"] == "error" and group == "codex_full":
        state["evaluation_status"] = "fail"


def _repair_state_root(state):
    return Path(state["directory"]) / "workspace/debug/system" / state["top_module"] / "state/codex_private"


def _debug_graph(config, workspace, source, state, logger):
    settings = config.get("rtl_kg", {})
    if not settings.get("enabled", False):
        return None
    from zerorepo.config.checkpoint_config import CheckpointManager
    from zerorepo.rtl_impl.artifact_layout import ArtifactLayout
    from zerorepo.rtl_impl.codex_debug.session import CodexDebugSession
    from zerorepo.rtl_impl.rtl_kg import RTLKgService

    layout = ArtifactLayout(workspace)
    service = RTLKgService(repo_path=layout.rtl, checkpoint_manager=CheckpointManager(layout.checkpoint),
                           repo_data={}, config=settings, logger=logger)
    try:
        service.refresh_repo_files(stage="ablation_repair", filter_to_planned_skeleton=False)
        projection = source / "artifacts/plan_projection.json"
        if projection.is_file():
            if sha256(projection.read_bytes()).hexdigest() != state.get("plan_projection_sha256"):
                raise ValueError("Frozen planning graph changed")
            data = read_json(projection)
            mapped = CodexDebugSession._remap_projection_value(data, data["repo_uid"], service.repo_uid)
            atomic_json(service.planning_projection_path, mapped)
            service.upsert_planning_projection(mapped["nodes"], mapped["edges"])
    except Exception as exc:
        if str(settings.get("mode", "required")).lower() == "required":
            raise
        logger.warning("Optional repair KG unavailable: %s", exc)
        return None
    return service


def repair(path):
    from dataclasses import asdict

    from .config import load_config
    from zerorepo.rpg_gen.base.llm_client import LLMConfig
    from zerorepo.rtl_impl.artifact_layout import ArtifactLayout
    from zerorepo.rtl_impl.debug_agent.adapters import debug_openai_config_from_planner_config
    from zerorepo.rtl_impl.debug_agent.debug_runner import RtlDebugConfig
    from zerorepo.rtl_impl.debug_agent.system_debug_runner import SystemDebugRunner
    from zerorepo.rtl_impl.planning_version import PLANNING_VERSION

    state = read_json(path)
    root = Path(state["directory"])
    workspace = root / "workspace"
    source = Path(state.get("artifact_source_dir", root))
    seed, evidence = _initial_paths(root)
    repair_output = root / "verification/repair.json"
    config = load_config(root / "runtime/config.yaml")
    _, credentials = protect_config(config)
    logging.basicConfig(level=logging.INFO)
    logger = logging.getLogger(__name__)
    try:
        group = state["ablation_group"]
        plan = (root / "artifacts/plan") if group == "ours_full" else root / "input/ours_plan"
        if tree_fingerprint(plan) != state["plan_fingerprint"]:
            raise ValueError("Frozen repair plan changed")
        if group != "ours_full":
            for stage in plan.iterdir():
                shutil.copytree(stage, workspace / "plan" / stage.name, dirs_exist_ok=True)
            atomic_json(workspace / "plan/state/planning_version.json", {"version": PLANNING_VERSION})
        settings = RtlDebugConfig.from_mapping(config["rtl_debug"], openai_config=debug_openai_config_from_planner_config(
            LLMConfig.from_dict(config["llm"])))
        if group == "ours_full" and settings.backend != debug_backend(group, load_config(Path(state["config"]))):
            raise ValueError("The worker's repair backend differs from the batch configuration. Resume with a new worker.")
        spec_path = root / "input/rtl_dataset" / state["task"] / state["spec_name"]
        initial = seed
        require_resume = bool(state.get("ablation_resume_codex_repair"))
        if require_resume:
            initial = _repair_state_root(state) / "accepted_baseline/merged"
            if not initial.is_dir():
                raise ValueError("Accepted Codex repair checkpoint is missing")
        layout = ArtifactLayout(workspace)
        SystemDebugRunner._copy_rtl_tree(initial, layout.rtl, replace=True)
        graph = _debug_graph(config, workspace, source, read_json(source / "experiment.json"), logger)
        runner = SystemDebugRunner(config=settings, workspace_root=workspace, output_root=workspace,
                                   repo_root=workspace, kg_service=graph, logger=logger)
        contract = {"requirements": read_json(plan / "stage1/requirements.json"),
                    "fixed_boundary": {"top_module": state["top_module"]}}
        specification = spec_path.read_text(encoding="utf-8")
        if handoff := _read_assembly_handoff(root, state):
            contract["assembly_handoff"] = handoff
            specification += ("\n\n## Incomplete RTL assembly\n"
                              "Resolve the deferred blocks and contract diagnostics in the assembly handoff.\n"
                              + json.dumps(handoff, ensure_ascii=False))
        task = SimpleNamespace(spec_md_files=[str(spec_path)])
        if group == "ours_full":
            task.codex_validation_limit_override = state.get("codex_repair_validation_limit")
        report = runner.run_system(top_module=state["top_module"], task=task,
            spec_text=specification, contract_json=json.dumps(contract, ensure_ascii=False),
            merged_records=[], candidate_root=initial, initial_evidence=evidence, require_codex_resume=require_resume)
        data = asdict(report)
        if report.status in {"fixed", "fail"}:
            data["rtl_fingerprint"] = tree_fingerprint(Path(report.generated_dir))
            if settings.backend == "codex":
                data["debug_trials"] = runner.codex_validation_trials
        atomic_json(repair_output, data)
        return int(report.status not in {"fixed", "fail"})
    except Exception as exc:
        error = redact(f"{type(exc).__name__}: {exc}", credentials.values())
        atomic_json(repair_output, {"status": "error", "reason": error})
        print(error, flush=True)
        return 1


def _native_repair_output_limit(root):
    from zerorepo.rtl_impl.codex_debug.runner import hit_output_limit

    log = root / "logs/repair_stdout.log"
    if not log.is_file():
        return False
    with log.open() as stream:
        return hit_output_limit(stream)


def _codex_turn_hit_output_limit(state):
    if state.get("ablation_phase") == "codex_repair" and state["execution_status"] in {"error", "interrupted"}:
        return _native_repair_output_limit(Path(state["directory"]))
    generation = state.get("ablation_group") == "ours_p_codex_gr" and state.get("ablation_phase") == "codex_generation"
    if ((state.get("ablation_group") != "codex_full" and not generation) or state["execution_status"] != "error"
            or state.get("native_status") != "error" or state.get("final_verification_directory")):
        return False
    log = Path(state["directory"]) / "logs/stdout.log"
    if not log.is_file():
        return False
    from zerorepo.rtl_impl.codex_debug.runner import hit_output_limit

    with log.open() as stream:
        return hit_output_limit(stream)


def continue_ablation(args, batch):
    from .config import load_config
    from .continuation import codex_bootstrap_only, codex_session
    from .repair_budget import native_history, REPO_CODEX_REPAIR_LIMIT, stop_required
    from .runner import batch_states, controller_lock, event, schedule, write_summary
    from zerorepo.rtl_impl.planning_version import require_batch_version

    if any(getattr(args, flag, False) for flag in ("checkpoint", "replay_debug")):
        raise ValueError("Repository ablation resumes its frozen attempts in place")
    with controller_lock(batch):
        manifest, states = batch_states(batch)
        require_batch_version(manifest)
        adopted = {}
        for state in states:
            worker = state.get("worker_identity")
            if state["execution_status"] in ACTIVE and is_alive(worker):
                adopted[state["run_id"]] = worker
            elif any(is_alive(identity) for identity in (worker, state.get("agent_identity"), *state.get("descendants", []))):
                raise ValueError("Batch has a live agent without a running worker; wait for shutdown before continuing")
        config = load_config((args.config or Path(manifest["config_source"])).resolve())
        if config_fingerprint(config) != manifest["config_fingerprint"]:
            raise ValueError("Ablation continuation requires the original model and experiment configuration")
        _, credentials = protect_config(config)
        selected = set(args.run_ids or ())
        parallel_groups = getattr(args, "parallel_ablation", False)
        if parallel_groups and not selected:
            raise ValueError("--parallel-ablation requires explicit --run-ids")
        remove_timeout = args.action == "resume" and getattr(args, "no_ours_timeout", False)
        resume_deadlines = args.action == "resume" and (remove_timeout or manifest.get("ours_timeout_disabled"))
        expired = {row["run_id"] for row in states if resume_deadlines and row["ablation_group"] == "ours_full"
                   and row["execution_status"] == "timed_out"}
        legacy_repairs = {row["run_id"] for row in states if args.action == "resume"
                          and row.get("ablation_group") == "ours_full" and row.get("repair_backend") == "repo_react"
                          and debug_backend("ours_full", config) == "codex" and row.get("ablation_phase") == "repair"
                          and row["execution_status"] in ACTIVE | {"interrupted", "cancelled", "timed_out", "error"}}
        mcp_repairs = {row["run_id"] for row in states if row.get("ablation_group") in NATIVE_REPAIR_GROUPS
                       and row.get("repair_backend") == "codex_debug"
                       and row.get("ablation_phase") in {"repair", "final_verification"}
                       and row["execution_status"] in WAITING | {"timed_out", "error"}
                       and (not selected or row["run_id"] in selected)}
        if mcp_repairs & adopted.keys():
            raise ValueError("Stop the previous MCP repair workers before switching to native Codex")
        upgrading = args.action == "resume" and getattr(args, "upgrade_planner", False)
        upgrades = {}
        if upgrading:
            from .planner_upgrade import activate_repo_recovery, repo_recovery_plan
            if adopted:
                raise ValueError("Stop the repository ablation before upgrading its planner")
            upgrades = repo_recovery_plan(manifest, states, selected)
        structural_retry = {run_id for run_id, item in upgrades.items() if item["recheck_structure"]}
        truncated = {row["run_id"] for row in states if args.action == "resume" and _codex_turn_hit_output_limit(row)}
        if selected - ({row["run_id"] for row in states if row["execution_status"] in WAITING}
                       | truncated | structural_retry | expired | legacy_repairs | mcp_repairs):
            raise ValueError("Only pending attempts can be selected. Finished samples keep their two-attempt limit.")
        actions = []
        updates = []
        archives = []
        for state in states:
            status = state["execution_status"]
            run_id = state["run_id"]
            recover_turn = run_id in truncated
            if run_id in adopted or selected and run_id not in selected:
                continue
            recheck = run_id in structural_retry
            expired_deadline = run_id in expired
            switch_repair = run_id in legacy_repairs
            native_restart = run_id in mcp_repairs
            if not (status in ACTIVE | {"interrupted", "cancelled"} or recover_turn or recheck or expired_deadline
                    or switch_repair or native_restart):
                continue
            root = Path(state["directory"])
            public = root / "input/rtl_dataset" / state["task"]
            if tree_fingerprint(public) != state["public_input_fingerprint"]:
                raise ValueError(f"Frozen public inputs changed: {public}")
            phase = state.get("ablation_phase")
            final = not native_restart and (state.get("phase") == "final_verification" or (
                expired_deadline and phase == "final_verification" and state.get("final_verification_directory")))
            repair_done = (root / "verification/repair.json").is_file()
            started = state.get("started_at") is not None
            session_id, resume_repair, problem = None, False, None
            capped = False
            if started and not final and state["ablation_group"] == "codex_full":
                budget = state.get("repair_budget_dir")
                capped = (stop_required(Path(budget)) if budget else
                          len(native_history(root / "verification/history")) > REPO_CODEX_REPAIR_LIMIT)
            if switch_repair or native_restart:
                seed, evidence = _initial_paths(root)
                if (not seed.is_dir() or tree_fingerprint(seed) != state.get("initial_rtl_fingerprint")
                        or not evidence.is_dir() or tree_fingerprint(evidence) != state.get("initial_evaluation_fingerprint")
                        or state.get("initial_evaluation_status") != "fail"
                        or (switch_repair and (root / "artifacts/final_rtl").exists())):
                    problem = "Cannot restart repair with the frozen initial RTL and verification evidence"
            elif capped:
                phase = "repair_budget_exhausted"
            elif started and not final and (phase in {"codex_generation", "codex_full", "codex_repair"}
                                             or state["ablation_group"] == "codex_full"):
                try:
                    session_id = codex_session(state)
                except ValueError as exc:
                    if not codex_bootstrap_only(state):
                        problem = str(exc)
            elif started and not final and phase == "repair" and not repair_done:
                private = _repair_state_root(state)
                if debug_backend(state["ablation_group"], config) == "repo_react":
                    if (root / "logs/repair_stdout.log").exists():
                        problem = "RepoReAct has no resumable live repair session"
                elif (private / "active_runtime.json").is_file() or (private / "debug_status.json").is_file():
                    resume_repair = True
                elif (private / "session_state.json").is_file():
                    problem = "Codex repair state exists without a recoverable session"
            action = "resume"
            if problem:
                action = "use_next_attempt" if args.action == "retry" else "blocked"
            actions.append({"run_id": state["run_id"], "phase": "final_verification" if final else phase,
                            "action": action, "reason": problem or ("Restart repair from frozen initial RTL with native Codex" if native_restart else
                                      "Restart repair from frozen initial RTL with Codex + MCP" if switch_repair else
                                      "Resume with no attempt timeout" if expired_deadline else
                                      "Recheck retained Stage 5 RTL" if recheck else
                                      "Codex response reached max_output_tokens" if recover_turn else None)})
            if getattr(args, "dry_run", False) or action == "blocked":
                continue
            if switch_repair or native_restart:
                archives.append(state)
            state = dict(state)
            if action == "use_next_attempt":
                state.update(execution_status="error", ablation_retryable=True, reason=problem)
            else:
                if started:
                    state["elapsed_before_resume"] = state.get("elapsed_before_resume", 0) + max(0,
                        (state.get("ended_at") or state.get("heartbeat_at") or state["started_at"])
                        - state.get("segment_started_at", state["started_at"]))
                    state["resume_count"] = state.get("resume_count", 0) + 1
                state.update(execution_status="queued", reason="", continued_at=time.time(),
                             in_place_resume=bool(session_id) or final, continuation_session_id=session_id,
                             ablation_resume_codex_repair=resume_repair,
                             resume_phase="final_verification" if final else "agent")
                if recover_turn:
                    state.update(evaluation_status="not_run", output_limit_resume=True)
                    if phase == "codex_generation":
                        state.pop("ablation_design_failure", None)
                        state.pop("ablation_tool_error", None)
                if expired_deadline:
                    state["evaluation_status"] = "not_run"
                if switch_repair or native_restart:
                    set_repair_budget(state, config)
                    state.update(evaluation_status="not_run", repair_budget_used=0)
                    state.pop("ablation_tool_error", None)
                if native_restart:
                    state["ablation_phase"] = "codex_repair"
                    state["elapsed_before_resume"] = 0
                    for key in ("started_at", "final_verification_directory", "final_rtl_fingerprint", "evaluation_file",
                                "verification_calls"):
                        state.pop(key, None)
                if recheck:
                    state.update(evaluation_status="not_run")
                    state.pop("ablation_tool_error", None)
                    state.pop("ablation_design_failure", None)
                if state.get("verification_environment_error", {}).get("kind") in {
                    "model_transport", "model_reasoning_timeout"
                }:
                    state["evaluation_status"] = "not_run"
                for key in ("ended_at", "worker_identity", "agent_identity", "descendants", "model_connection_failure",
                            "verification_environment_error", "stop_reason", "failure_phase"):
                    state.pop(key, None)
            updates.append(state)
        if upgrading and not getattr(args, "dry_run", False):
            activate_repo_recovery(batch, manifest, states, upgrades)
        if remove_timeout and not manifest.get("ours_timeout_disabled") and not getattr(args, "dry_run", False):
            manifest["ours_timeout_disabled"] = True
            atomic_json(batch / "manifest.json", manifest)
            event(batch, "取消 ours_full 限时", None, "Disabled the cumulative experiment deadline for ours_full.")
        for state in archives:
            root = Path(state["directory"])
            native_restart = state["run_id"] in mcp_repairs
            archive = root / "artifacts" / ("legacy_codex_mcp" if native_restart else "legacy_repo_react")
            if not (archive / "experiment.json").exists():
                atomic_json(archive / "experiment.json", state)
            paths = ["logs/repair_stdout.log", "logs/repair_stderr.log", "workspace/debug", "verification/repair.json"]
            if native_restart:
                paths.extend(["runtime/codex_repair_home", "verification/history", "verification/final", "artifacts/final_rtl"])
                paths.extend(path.relative_to(root) for path in (root / "verification").glob("final-resume-*"))
            for relative in paths:
                source = root / relative
                if source.exists():
                    target = archive / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    source.rename(target)
            backend = "Native Codex" if native_restart else "Codex + MCP"
            event(batch, "切换修复后端", state, f"Archived previous repair at {archive}; {backend} starts from the frozen initial RTL.")
        for state in updates:
            _persist(state)
        restored = structural_retry | {s["run_id"] for s in updates if s["run_id"] in expired | legacy_repairs}
        if restored and not getattr(args, "dry_run", False):
            # These slots were skipped because the old classifier ended the
            # first sample as a tool error. Restore only unused retry slots.
            tasks = {s["task"] for s in states if s["run_id"] in restored and s["repeat"] == 1}
            for state in states:
                if (state["ablation_group"] == "ours_full" and state["task"] in tasks and state["repeat"] == 2
                        and state["execution_status"] == "skipped" and not state.get("started_at")):
                    state.update(execution_status="queued", reason="")
                    _persist(state)
        if getattr(args, "dry_run", False):
            print(json.dumps({"batch": manifest["batch_id"], "ablation": "repo", "adopted": list(adopted),
                              "runs": actions, **({"ours_timeout_seconds": None} if remove_timeout else {}),
                              **({"planner_upgrade": {
                                  key: {"retained_nodes": item["retained_nodes"], "recheck_structure": item["recheck_structure"]}
                                  for key, item in upgrades.items()}} if upgrading else {})}, ensure_ascii=False, indent=2))
            return int(any(row["action"] == "blocked" for row in actions))
        for row in actions:
            if row["action"] == "blocked":
                print(f"{row['run_id']}: {row['reason']}", flush=True)
        if adopted or any(row["execution_status"] == "queued" and (not selected or row["run_id"] in selected)
                          for row in (*states, *updates)):
            return schedule(batch, credentials, lock_held=True, run_ids=selected | adopted.keys() if selected else None,
                            adopt_workers=adopted, parallel_ablation=parallel_groups)
        return int(any(row["status"] != "pass" for row in results(write_summary(batch))))
