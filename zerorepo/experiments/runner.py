"""Durable experiment workers, per-task scheduling and independent monitoring."""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Collection
from contextlib import ExitStack, contextmanager, nullcontext
import csv
import codecs
from datetime import datetime, timezone
import fcntl
import io
import json
import os
from pathlib import Path
import re
import signal
import shutil
import subprocess
import sys
import threading
import tempfile
import time
import uuid

import yaml

from . import adapters
from .common import (ACTIVE, ROOT, SCRIPT, atomic_json, config_fingerprint, descendants, digest, is_alive,
                     process_identity, protect_config, read_json, redact, slug, terminate_tree, tree_fingerprint)
from .config import load_config, module_config, python_binary
from .module_attempts import MAX_ATTEMPTS, module_key, module_results, passed_modules
from .verification import verify
from zerorepo.rtl_impl.codex_debug.provider_bridge import RelayConfigurationError
from zerorepo.rtl_impl.planning_version import MODULE_FLOW_VERSION, NATIVE_PLANNING_VERSION, PLANNING_VERSION

CONNECTION_FAILURE_TASK_LIMIT = 2
CONNECTION_FAILURE_WINDOW_SECONDS = 300


def copy_inputs(source: Path, destination: Path) -> None:
    tree_fingerprint(source)  # Reject symlink escapes before copytree follows one.
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def create_batch(config_path: Path, config: dict, tasks: dict, agents: list[str], repeats: int,
                 concurrency: int, output: Path, preflight: dict, interval: float,
                 stall_seconds: float, timeout: float | None, max_active_runs: int | None = None,
                 task_order: list[str] | None = None, rtl_flow: str = "repo",
                 debug_replays: dict[str, dict] | None = None, *, round_robin: bool = False,
                 ablation: str | None = None) -> tuple[Path, dict]:
    if rtl_flow not in {"repo", "module"}:
        raise ValueError("Unknown RTL flow")
    if rtl_flow == "module" and any(t.get("benchmark") not in {"realbench", "chipverilog"} for t in tasks.values()):
        raise ValueError("Module flow requires RealBench or ChipVerilog module tasks")
    if task_order is not None and (len(task_order) != len(tasks) or set(task_order) != set(tasks)):
        raise ValueError("Sequential task order must contain each selected task exactly once")
    benchmarks = {task.get("benchmark", "rtl_dataset") for task in tasks.values()}
    if len(benchmarks) != 1:
        raise ValueError("A batch must use one benchmark")
    benchmark = next(iter(benchmarks))
    adaptive_modules = benchmark in {'realbench', 'chipverilog'}
    new_module = rtl_flow == "module" and "zerorepo" in agents and debug_replays is None
    effective = module_config(config) if new_module else config
    planner = effective.get("rtl_module_planner", {})
    planner_runtime = planner.get("runtime", "legacy")
    comparison = ablation == "native-v2"
    if comparison:
        if rtl_flow != "repo" or adaptive_modules:
            raise ValueError("The three-way native comparison requires repository tasks")
        from .native_comparison import configure, schedule_rows, source_digest
        configure(config)
        ablation = None
    if ablation and planner_runtime == "codex":
        raise ValueError("Use the legacy planner for the existing repository ablation")
    native_planner = planner_runtime == "codex" and "zerorepo" in agents
    if round_robin:
        if not adaptive_modules:
            raise ValueError("Round-robin scheduling requires module tasks")
        task_order = list(tasks) if task_order is None else task_order
    if adaptive_modules and not 1 <= repeats <= (3 if benchmark == "chipverilog" else MAX_ATTEMPTS):
        limit = 3 if benchmark == "chipverilog" else MAX_ATTEMPTS
        raise ValueError(f'{benchmark} modules support 1 to {limit} attempts per task and agent')
    batch_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_" + uuid.uuid4().hex[:8]
    batch = output / "_batches" / batch_id
    batch.mkdir(parents=True)
    frozen, credentials = protect_config(config)
    (batch / "config.yaml").write_text(yaml.safe_dump(frozen, allow_unicode=True), encoding="utf-8")
    model = config["llm"]["model"]
    descriptors = {}
    for name, task in tasks.items():
        snapshot = batch / "inputs" / name
        module_data = {}
        if benchmark == "realbench":
            from .realbench import snapshot as snapshot_module, calibrate
            try:
                if debug_replays is None:
                    module_data = snapshot_module(task, snapshot, batch / "oracles" / name,
                                                  module_planning=rtl_flow == "module" and "zerorepo" in agents)
                else:
                    from .realbench import validate_snapshot
                    validate_snapshot(task)
                    oracle = batch / "oracles" / name
                    copy_inputs(Path(task["snapshot"]), snapshot)
                    copy_inputs(Path(task["oracle_snapshot"]), oracle)
                    module_data = {"oracle_snapshot": str(oracle)}
            except (OSError, ValueError) as exc:
                preflight["tasks"][name]["errors"].append(f"RealBench snapshot failed: {exc}")
                snapshot.mkdir(parents=True, exist_ok=True)
                (snapshot / Path(task["spec"]).name).touch(exist_ok=True)
        elif benchmark == "chipverilog":
            from .chipverilog import snapshot as chipverilog_snapshot
            module_data = chipverilog_snapshot(task, snapshot, config.get("experiments", {}))
        else:
            copy_inputs(Path(task["directory"]), snapshot)
            if ablation:
                from .ablation import snapshot_headers
                module_data = snapshot_headers(task, preflight["tasks"][name], snapshot)
        desc = {**task, **preflight["tasks"][name], **module_data, "snapshot": str(snapshot),
                "verifier": str(snapshot / "verify_test" / Path(task["verifier"]).name),
                "input_fingerprint": tree_fingerprint(snapshot), "toolchain_bin": preflight["toolchain_bin"]}
        if benchmark == "chipverilog":
            desc["model"] = config["llm"]["model"]
        if benchmark == "realbench" and not preflight["tasks"][name]["errors"]:
            print(f"[原版校准] {name}", flush=True)
            try:
                desc["calibration"] = calibrate(desc, output / "_calibrations/realbench")
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                desc["calibration"] = {"status": "tool_error", "message": str(exc)}
            if desc["calibration"]["status"] != "pass":
                preflight["tasks"][name]["errors"].append("RealBench original baseline blocked: " + desc["calibration"].get("message", ""))
            preflight["tasks"][name]["calibration"] = desc["calibration"]
        descriptor_path = batch / "tasks" / (name + ".json")
        atomic_json(descriptor_path, desc)
        descriptors[name] = str(descriptor_path)
    manifest = {"schema_version": 1, "batch_id": batch_id, "created_at": time.time(),
                "planning_version": NATIVE_PLANNING_VERSION if native_planner else PLANNING_VERSION, "rtl_flow": rtl_flow,
                "rtl_flow_version": MODULE_FLOW_VERSION if rtl_flow == "module" else "repo",
                "retry_reasoning_timeout_once": config.get("rtl_module_planner", {}).get("request_policy", {})
                    .get("stages", {}).get("stage5_codegen", {}).get("retry_reasoning_timeout_once") is True,
                "output_root": str(output), "config_source": str(config_path), "config_fingerprint": config_fingerprint(config),
                "config": str(batch / "config.yaml"), "model": model, "model_directory": slug(model),
                "concurrency_per_task": concurrency, "poll_interval": interval, "stall_seconds": stall_seconds,
                "benchmark": benchmark, "task_level": "module" if benchmark in {"realbench", "chipverilog"} else "system",
                "task_order": task_order,
                "max_active_runs": max_active_runs if max_active_runs is not None else (5 if benchmark in {"realbench", "chipverilog"} else None),
                "timeout_seconds": timeout, "preflight": preflight, "runs": []}
    if native_planner:
        manifest["planner_runtime"] = "codex"
        if new_module and planner["method"] == "adaptive_v2":
            from .native_comparison import source_digest
            manifest.update(module_method="adaptive_v2", source_digest=source_digest(),
                            module_repair_limit=effective["rtl_debug"]["max_trials"])
    if adaptive_modules:
        manifest['module_attempt_limit'] = repeats
    if round_robin:
        manifest['round_robin'] = True
    if ablation:
        from .ablation import GROUPS
        manifest.update(ablation=ablation, ablation_groups=list(GROUPS), ablation_attempt_limit=repeats)
    if comparison:
        manifest.update(native_comparison="native-v2", source_digest=source_digest())
        for name, method, repeat in schedule_rows(tasks, repeats):
            task = tasks[name]
            record = {"run_id": f"{name}--{method}--{repeat:03d}", "task": name, "agent": "zerorepo",
                      "native_method": method, "repeat": repeat, "attempts": [], "task_descriptor": descriptors[name],
                      "spec_name": Path(task["spec"]).name, "verifier_name": Path(task["verifier"]).name}
            make_attempt(batch, manifest, record, config, preflight)
            manifest["runs"].append(record)
        atomic_json(batch / "manifest.json", manifest)
        return batch, credentials
    # Interleave agents/repeats within each task; the scheduler scans every task
    # rather than letting a full task's semaphore block the rest of the queue.
    for repeat in range(1, repeats + 1):
        for agent in agents:
            for name, task in tasks.items():
                method = manifest.get("module_method") if agent == "zerorepo" else None
                record = {"run_id": f"{name}--{method or agent}--{repeat:03d}", "task": name, "agent": agent,
                          "repeat": repeat, "attempts": [], "task_descriptor": descriptors[name],
                          "spec_name": f"{name}.md" if benchmark == "chipverilog" else Path(task["spec"]).name,
                          "verifier_name": Path(task["verifier"]).name}
                if method:
                    record["native_method"] = method
                if ablation:
                    record.update(ablation_group=agent, agent=GROUPS[agent]["agent"])
                if debug_replays is not None and record["run_id"] not in debug_replays:
                    continue
                make_attempt(batch, manifest, record, config, preflight,
                             debug_replay=debug_replays.get(record["run_id"]) if debug_replays else None)
                manifest["runs"].append(record)
    if task_order:
        rank = {name: i for i, name in enumerate(task_order)}
        if round_robin:
            manifest["runs"].sort(key=lambda record: (record["repeat"], rank[record["task"]]))
        else:
            manifest["runs"].sort(key=lambda record: rank[record["task"]])
    atomic_json(batch / "manifest.json", manifest)
    return batch, credentials


def make_attempt(batch: Path, manifest: dict, record: dict, config: dict, preflight: dict,
                 *, resume_from: dict | None = None, config_file: Path | None = None, debug_replay: dict | None = None) -> None:
    attempt = len(record["attempts"]) + 1
    group = record.get("ablation_group")
    directory = (Path(manifest["output_root"]) / manifest["model_directory"] / (record.get("native_method") or group or record["agent"]) /
                 manifest["batch_id"] / record["task"] / f"run_{record['repeat']:03d}" / f"attempt_{attempt:03d}")
    directory.mkdir(parents=True, exist_ok=False)
    for name in ("workspace/rtl", "logs", "runtime", "input/rtl_dataset", "verification"):
        (directory / name).mkdir(parents=True, exist_ok=True)
    descriptor = read_json(Path(record["task_descriptor"]))
    public = directory / "input/rtl_dataset" / record["task"]
    if group:
        from .ablation import copy_public_task
        copy_public_task(descriptor, public)
    else:
        copy_inputs(Path(descriptor["snapshot"]), public)
    if resume_from:
        from .resuming import copy_resume_workspace
        try:
            copy_resume_workspace(Path(resume_from["directory"]) / "workspace", directory / "workspace")
        except BaseException:
            shutil.rmtree(directory)
            raise
    agent_info = preflight["agents"][group or record["agent"]]
    errors = agent_info["errors"] + preflight["tasks"][record["task"]]["errors"]
    state = {key: record[key] for key in ("run_id", "task", "agent", "repeat", "task_descriptor", "spec_name", "verifier_name")}
    state.update({"batch_id": manifest["batch_id"], "model": manifest["model"], "attempt": attempt,
                  "planning_version": manifest.get("planning_version", "legacy") if record["agent"] == "zerorepo" else "native",
                  "retry_reasoning_timeout_once": manifest.get("retry_reasoning_timeout_once", False)
                      if record["agent"] == "zerorepo" else None,
                  "rtl_flow": manifest.get("rtl_flow", "repo") if record["agent"] == "zerorepo" else "native",
                  "rtl_flow_version": manifest.get("rtl_flow_version", "repo") if record["agent"] == "zerorepo" else "native",
                  "benchmark": descriptor.get("benchmark", "rtl_dataset"), "task_level": descriptor.get("task_level", "system"),
                  "family": descriptor.get("family", ""), "top_module": descriptor.get("top_module", ""),
                  "directory": str(directory), "config": str(config_file or batch / "config.yaml"),
                  "config_fingerprint": config_fingerprint(config),
                  "python": python_binary(config), "toolchain_bin": preflight["toolchain_bin"],
                  "input_fingerprint": descriptor["input_fingerprint"],
                  "cli_version": agent_info.get("version"),
                  "agent_binary": agent_info.get("executable"),
                  "execution_status": "blocked" if errors else "queued", "evaluation_status": "not_run",
                  "reason": "; ".join(errors), "created_at": time.time(), "heartbeat_at": None,
                  "verification_calls": 0, "reported_repair_rounds": None})
    if record["agent"] == "zerorepo" and manifest.get("planner_runtime") == "codex":
        state["planner_runtime"] = "codex"
        if record.get("native_method"):
            state.update(native_method=record["native_method"], source_digest=manifest["source_digest"])
            if manifest.get("module_method"):
                state["max_repair_rounds"] = manifest["module_repair_limit"]
            else:
                state["comparison_seconds"] = manifest["timeout_seconds"]
    if group:
        state.update(ablation_group=group, ablation_attempt=record["repeat"],
                     public_input_fingerprint=tree_fingerprint(public))
    if resume_from:
        state.update(resume_from=resume_from["directory"], resume_spec_path=resume_from["spec"])
    if debug_replay is not None:
        seed = directory / "input/replay_seed"
        copy_inputs(Path(debug_replay["seed"]), seed)
        if tree_fingerprint(seed) != debug_replay["fingerprint"]:
            raise ValueError("Initial debug replay RTL changed during snapshot")
        state["debug_replay"] = {**debug_replay, "frozen_seed": str(seed)}
    if descriptor.get("task_level") == "module" and state.get("planner_runtime") != "codex":
        budget_dir = batch / "repair_budgets" / record["run_id"] / f"attempt_{attempt:03d}"
        try:
            attach_module_budget(state, batch)
        except Exception:
            shutil.rmtree(directory)
            shutil.rmtree(budget_dir, ignore_errors=True)
            raise
    atomic_json(directory / "experiment.json", state)
    (directory / "process.md").write_text(f"# {state['model']} / {state['agent']} / {state['task']}\n\n"
        f"Run: {state['repeat']}; attempt: {attempt}.\n\n", encoding="utf-8")
    if resume_from:
        with (directory / "process.md").open("a", encoding="utf-8") as stream:
            stream.write(f"Checkpoint continuation from `{resume_from['directory']}`. Sources are revalidated under the current code and recorded configuration.\n\n")
    record["directory"] = str(directory)
    record["attempts"].append(str(directory))


def attach_module_budget(state: dict, batch: Path):
    """Also bind not-yet-launched attempts from batches created before this policy."""
    from .repair_budget import initialize, summary
    directory = Path(state["directory"])
    budget_dir = batch / "repair_budgets" / state["run_id"] / f"attempt_{state['attempt']:03d}"
    history = directory / "verification/history"
    if not (budget_dir / "budget.json").is_file():
        calls = history / "calls.jsonl"
        if calls.is_file() and calls.read_text().strip():
            raise ValueError("Existing module verification history has no recoverable hard budget; use retry")
        initialize(budget_dir, resume_from=Path(state["resume_from"]) if state.get("resume_from") else None,
                   history=history)
    base = state.get("final_task_descriptor", state["task_descriptor"])
    descriptor = read_json(Path(base))
    budget_descriptor = budget_dir / "descriptor.json"
    queue = directory / "verification/requests"
    queue.mkdir(exist_ok=True)
    atomic_json(budget_descriptor, {**descriptor, "repair_budget_dir": str(budget_dir),
                                   "verification_queue": str(queue)})
    state.update(task_descriptor=str(budget_descriptor), final_task_descriptor=base,
                 repair_budget_dir=str(budget_dir), **summary(budget_dir))


def attach_repo_codex_budget(state: dict, batch: Path, *, initial: tuple[Path, Path] | None = None):
    from .repair_budget import initialize_repo_codex, summary

    budget_dir = batch / "repair_budgets" / state["run_id"] / f"attempt_{state['attempt']:03d}"
    history = Path(state["directory"]) / "verification/history"
    if not (budget_dir / "budget.json").is_file():
        initialize_repo_codex(budget_dir, history, initial=initial)
    base = state.get("final_task_descriptor", state["task_descriptor"])
    descriptor = read_json(Path(base))
    budget_descriptor = budget_dir / "descriptor.json"
    atomic_json(budget_descriptor, {**descriptor, "repair_budget_dir": str(budget_dir)})
    state.update(task_descriptor=str(budget_descriptor), final_task_descriptor=base,
                 repair_budget_dir=str(budget_dir), **summary(budget_dir))


@contextmanager
def controller_lock(batch: Path):
    with (batch / "controller.lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("This batch already has an active scheduler") from exc
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def event(batch: Path, kind: str, state: dict | None, message: str) -> None:
    row = {"time": time.time(), "kind": kind, "message": message}
    if state:
        row.update({key: state[key] for key in ("run_id", "model", "task", "agent", "repeat", "attempt")})
        if state.get("repair_model"):
            row["repair_model"] = state["repair_model"]
        if state.get("ablation_group"):
            row.update(ablation_group=state["ablation_group"], ablation_attempt=state["ablation_attempt"])
    with (batch / "events.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, ensure_ascii=False) + "\n")
    label = (f"model={state['model']} task={state['task']} agent={state.get('ablation_group', state['agent'])} "
             f"repeat={state['repeat']} attempt={state['attempt']} " if state else "")
    if state and state.get("repair_model"):
        label += f"repair_model={state['repair_model']} "
    print(f"[{kind}] {label}{message}", flush=True)


def _hidden_scheduler(batch: Path, controller: dict, now: float, interval: float) -> bool:
    # A monitor may share the results directory but not the scheduler's PID namespace.
    owner = controller.get("identity") or {}
    if (controller.get("status") != "running" or not owner.get("start_ticks")
            or now - (controller.get("heartbeat_at") or 0) > max(15, interval * 3)
            or process_identity(owner["pid"])["state"] != "missing"):
        return False
    try:
        with (batch / "controller.lock").open("rb") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except OSError:
        pass
    return False


def observed_state(state: dict, controller: dict, now: float, interval: float, stall_seconds: float,
                   *, hidden_scheduler=False) -> dict:
    observed = dict(state)
    warnings = []
    if state["execution_status"] in ACTIVE:
        identity = state.get("worker_identity")
        # A starting record without a worker id gets one heartbeat grace period.
        missing = not is_alive(identity) if identity else now - state.get("started_at", now) > max(15, interval * 3)
        if (missing and hidden_scheduler and identity and identity.get("start_ticks")
                and process_identity(identity["pid"])["state"] == "missing"
                and now - (state.get("heartbeat_at") or 0) <= max(15, interval * 3)):
            warnings.append("heartbeat_only")
        elif missing:
            observed.update(execution_status="interrupted", reason="Worker process disappeared; persisted result is incomplete")
        elif now - (state.get("heartbeat_at") or state.get("started_at", now)) > max(15, interval * 3):
            warnings.append("worker_heartbeat_stale")
        last_activity = max(state.get("last_activity_at", state.get("started_at", now)),
                            native_repair_activity(state))
        observed["last_activity_at"] = last_activity
        if now - last_activity >= stall_seconds:
            warnings.append("stalled")
    pending = observed["execution_status"] in ACTIVE | {"queued"}
    if pending and controller and controller.get("status") != "paused":
        if not hidden_scheduler and not is_alive(controller.get("identity")):
            warnings.append("controller_lost")
        elif now - controller.get("heartbeat_at", now) > max(15, interval * 3):
            warnings.append("controller_heartbeat_stale")
    observed["warnings"] = warnings
    return observed


def batch_states(batch: Path) -> tuple[dict, list[dict]]:
    manifest = read_json(batch / "manifest.json")
    if not manifest:
        raise ValueError(f"Not an experiment batch: {batch}")
    controller = read_json(batch / "controller.json", {})
    hidden = _hidden_scheduler(batch, controller, time.time(), manifest["poll_interval"])
    states = []
    for record in manifest["runs"]:
        path = Path(record["directory"]) / "experiment.json"
        state = read_json(path)
        if not state:
            state = {**record, "model": manifest["model"], "attempt": len(record["attempts"]),
                     "execution_status": "error", "evaluation_status": "not_run", "reason": "Missing experiment.json"}
        state.setdefault("rtl_flow", manifest.get("rtl_flow", "repo") if record["agent"] == "zerorepo" else "native")
        state.setdefault("rtl_flow_version", manifest.get("rtl_flow_version", "repo") if record["agent"] == "zerorepo" else "native")
        states.append(observed_state(state, controller, time.time(), manifest["poll_interval"], manifest["stall_seconds"],
                                     hidden_scheduler=hidden))
    return manifest, states


def write_summary(batch: Path) -> list[dict]:
    manifest, states = batch_states(batch)
    summary = {"batch_id": manifest["batch_id"], "updated_at": time.time(), "total": len(states),
               "planning_version": manifest.get("planning_version", "legacy"),
               "retry_reasoning_timeout_once": manifest.get("retry_reasoning_timeout_once", False),
               "rtl_flow": manifest.get("rtl_flow", "repo"), "rtl_flow_version": manifest.get("rtl_flow_version", "repo"),
               "execution_counts": dict(Counter(s["execution_status"] for s in states)),
               "evaluation_counts": dict(Counter(s["evaluation_status"] for s in states)), "runs": states}
    controller = read_json(batch / "controller.json", {})
    if controller.get("status") == "paused":
        summary.update(controller_status="paused", pause_reason=controller["pause_reason"])
    if limit := manifest.get('module_attempt_limit'):
        summary['module_attempt_limit'] = limit
        summary['module_results'] = module_results(states, limit)
    if manifest.get("round_robin"):
        summary["round_robin"] = True
    if manifest.get("ablation"):
        from .ablation import results
        summary.update(ablation=manifest["ablation"], ablation_groups=manifest["ablation_groups"],
                       ablation_attempt_limit=manifest["ablation_attempt_limit"], ablation_results=results(states))
    if manifest.get("module_method"):
        summary.update(module_method=manifest["module_method"], source_digest=manifest["source_digest"])
    if manifest.get("native_comparison"):
        summary.update(native_comparison=manifest["native_comparison"], source_digest=manifest["source_digest"])
    atomic_json(batch / "summary.json", summary)
    fields = ["run_id", "model", "agent", "task", "benchmark", "task_level", "planning_version", "rtl_flow", "rtl_flow_version", "family", "repeat", "attempt", "execution_status", "candidate_status", "handoff_status", "failure_phase", "initial_evaluation_status", "evaluation_status",
              "stop_reason", "max_repair_rounds", "repair_rounds_used", "candidate_submissions", "repair_budget_exhausted",
              "duration_seconds", "exit_code", "reason", "verification_calls", "reported_repair_rounds",
              "planning_api_attempts", "planning_repair_requests", "generation_api_attempts", "fragment_repair_requests",
              "retry_reasoning_timeout_once", "fragment_lookup_requests", "fragment_code_candidates",
              "fragment_compiler_checks", "fragment_reasoning_retries", "origin_planning_version",
              "first_assembly_compile_status", "first_assembly_missing_fragments", "initial_failure_kind",
              "initial_simulation_samples", "initial_simulation_mismatches", "directory"]
    if any(state.get("repair_model") for state in states):
        fields.append("repair_model")
    if manifest.get("ablation"):
        fields.extend(field for field in (
            "ablation_group", "ablation_attempt", "ablation_result", "ablation_phase", "failure_phase",
            "artifact_source_run_id", "artifact_source_attempt", "plan_fingerprint", "initial_rtl_fingerprint",
            "initial_evaluation_file", "initial_evaluation_fingerprint", "final_rtl_fingerprint",
            "initial_contract_status", "deferred_fragment_count", "assembly_handoff_fingerprint",
            "repair_backend", "repair_budget_unit", "repair_budget_limit", "repair_budget_used"
        ) if field not in fields)
        outcomes = {(row["task"], row["group"]): row["status"] for row in summary["ablation_results"]}
        states = [{**state, "ablation_result": outcomes.get((state["task"], state.get("ablation_group")))} for state in states]
    if manifest.get("native_comparison") or manifest.get("module_method"):
        fields.extend(("native_method", "source_digest", "benchmark_status", "native_metrics", "held_out_status"))
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(states)
    fd, temporary = tempfile.mkstemp(prefix=".summary-", dir=batch)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        output.write(stream.getvalue())
    os.replace(temporary, batch / "summary.csv")
    return states


def skip_passed_module_attempts(batch: Path, states: Collection[dict]) -> None:
    passed = passed_modules(states)
    for state in states:
        winner = passed.get(module_key(state))
        if winner and state['execution_status'] in {'queued', 'cancelled', 'blocked'} and not state.get('started_at'):
            reason = f'Module already passed in {winner}'
            state.update(execution_status='skipped', stop_reason='module_passed', reason=reason, ended_at=time.time())
            atomic_json(Path(state['directory']) / 'experiment.json', state)
            event(batch, '跳过后续尝试', state, reason)


def skip_deterministic_module_attempts(batch: Path, states: Collection[dict]) -> None:
    """Stop repeated module attempts after a frozen public-contract failure."""
    blocked: dict[tuple[str, str], str] = {}
    for state in states:
        if state.get("candidate_status") == "contract_incomplete" and state.get("execution_status") not in ACTIVE:
            blocked.setdefault(module_key(state), state.get("run_id", ""))
    for state in states:
        if module_key(state) not in blocked or state["execution_status"] not in {"queued", "cancelled", "blocked"}:
            continue
        if state.get("started_at"):
            continue
        winner = blocked[module_key(state)]
        reason = f"Deterministic public-contract failure already recorded in {winner}"
        state.update(execution_status="skipped", stop_reason="deterministic_contract_failure",
                     reason=reason, ended_at=time.time(), candidate_status="contract_incomplete")
        atomic_json(Path(state["directory"]) / "experiment.json", state)
        event(batch, "跳过确定性失败重试", state, reason)


class AdoptedWorker:
    """Observe an existing worker whose original controller has exited."""

    def __init__(self, identity: dict):
        self.identity = identity
        self.pid = identity["pid"]
        self.returncode = None

    def poll(self):
        if self.returncode is None and not is_alive(self.identity):
            self.returncode = -1  # The worker's persisted state carries its actual outcome.
        return self.returncode

    def send_signal(self, sig):
        if self.poll() is None:
            try:
                os.kill(self.pid, sig)
            except ProcessLookupError:
                pass

    def wait(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        while self.poll() is None:
            if deadline is not None and time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(f"worker {self.pid}", timeout)
            time.sleep(0.05)
        return self.returncode


def schedule(batch: Path, credentials: dict, *, lock_held: bool = False, run_ids: set[str] | None = None,
             adopt_workers: dict[str, dict] | None = None, parallel_ablation: bool = False) -> int:
    with nullcontext() if lock_held else controller_lock(batch):
        manifest = read_json(batch / "manifest.json")
        records = [record for record in manifest["runs"] if run_ids is None or record["run_id"] in run_ids]
        attempt_limit = manifest.get('module_attempt_limit')
        round_robin = manifest.get("round_robin", False)

        def concurrency_key(state):
            return (state["ablation_group"], state["task"]) if parallel_ablation else state["task"]

        interval = manifest["poll_interval"]
        stop = threading.Event()
        previous = {}
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, lambda *_: stop.set())
        controller = {"identity": process_identity(), "heartbeat_at": time.time(), "status": "running"}
        atomic_json(batch / "controller.json", controller)
        active = {}
        warned = set()
        connection_failures = defaultdict(dict)
        affected_modules = set()
        pause_reason = ""
        try:
            for record in records:
                path = Path(record["directory"]) / "experiment.json"
                state = read_json(path)
                if identity := (adopt_workers or {}).get(record["run_id"]):
                    log = (path.parent / "logs/worker.log").open("ab")
                    active[record["run_id"]] = (AdoptedWorker(identity), path, log)
                    event(batch, "接管运行中任务", state, f"worker PID={identity['pid']}")
                if state["execution_status"] == "blocked":
                    event(batch, "启动阻塞", state, state["reason"])
            while True:
                controller["heartbeat_at"] = time.time()
                atomic_json(batch / "controller.json", controller)
                for run_id, (process, path, log) in list(active.items()):
                    state = read_json(path)
                    if process.poll() is not None:
                        log.close()
                        if isinstance(process, AdoptedWorker):
                            state = read_json(path)
                        if state["execution_status"] in ACTIVE:
                            for identity in [state.get("agent_identity"), *state.get("descendants", [])]:
                                if identity:
                                    terminate_tree(identity, grace=0.2)
                            state.update(execution_status="interrupted" if process.returncode < 0 else "error",
                                         reason=f"Worker exited unexpectedly: {process.returncode}", ended_at=time.time())
                            atomic_json(path, state)
                        kind = "实验中断" if state["execution_status"] in {"interrupted", "timed_out", "error"} else "实验结束"
                        event(batch, kind, state, f"execution={state['execution_status']} evaluation={state['evaluation_status']} "
                              f"{state.get('reason', '')} logs={path.parent / 'logs'}")
                        if (isinstance(process, AdoptedWorker) and manifest.get("ours_timeout_disabled")
                                and state.get("ablation_group") == "ours_full"
                                and state["execution_status"] == "timed_out"
                                and state.get("ablation_phase") in {"planning", "generation", "final_verification"}):
                            from .ablation import resume_expired_ours
                            resume_expired_ours(state, path)
                            event(batch, "原尝试续排", state, "Previous worker reached the removed experiment deadline.")
                        if failure := state.get("model_connection_failure"):
                            if not round_robin:
                                affected_modules.add(module_key(state))
                            tasks = connection_failures[failure["kind"]]
                            now = time.monotonic()
                            tasks[state["task"]] = now
                            recent = sorted(task for task, when in tasks.items()
                                            if now - when <= CONNECTION_FAILURE_WINDOW_SECONDS)
                            if manifest.get("task_order") and not round_robin and not pause_reason:
                                pause_reason = f"Ordered task {state['task']} requires resume after model connection failure ({failure['kind']})"
                            elif len(recent) >= CONNECTION_FAILURE_TASK_LIMIT and not pause_reason:
                                pause_reason = f"Repeated Codex model connection failure ({failure['kind']}): {', '.join(recent)}"
                        del active[run_id]
                    elif time.time() - (last_activity := max(state.get("last_activity_at", state.get("started_at", time.time())),
                                                           native_repair_activity(state))) >= manifest["stall_seconds"]:
                        key = (run_id, last_activity)
                        if key not in warned:
                            event(batch, "疑似停滞", state, f"No activity; worker still monitored. logs={path.parent / 'logs'}")
                            warned.add(key)
                state_records = manifest['runs'] if attempt_limit or manifest.get("ablation") else records
                run_states = {row['run_id']: read_json(Path(row['directory']) / 'experiment.json')
                              for row in state_records}
                if attempt_limit:
                    skip_passed_module_attempts(batch, run_states.values())
                    skip_deterministic_module_attempts(batch, run_states.values())
                if manifest.get("ablation"):
                    from .ablation import eligible_runs
                    runnable = eligible_runs(manifest, run_states, run_ids=run_ids, parallel_groups=parallel_ablation)
                if stop.is_set() or pause_reason:
                    shutdown_reason = "Batch paused due to a model connection failure" if pause_reason else "Scheduler cancelled"
                    if pause_reason:
                        event(batch, "批次暂停", None, pause_reason)
                    for process, path, _ in active.values():
                        if process.poll() is None:
                            process.send_signal(signal.SIGTERM)
                    for process, path, log in active.values():
                        try:
                            process.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            terminate_tree(process.identity if isinstance(process, AdoptedWorker) else process_identity(process.pid))
                            process.wait()
                        log.close()
                        state = read_json(path)
                        if state["execution_status"] in ACTIVE:
                            state.update(execution_status="interrupted", reason=shutdown_reason, ended_at=time.time())
                            atomic_json(path, state)
                        event(batch, "实验中断", state, f"{shutdown_reason}; logs={path.parent / 'logs'}")
                    if not pause_reason:
                        for record in records:
                            path = Path(record["directory"]) / "experiment.json"
                            state = read_json(path)
                            if state["execution_status"] == "queued":
                                state.update(execution_status="cancelled", reason="Cancelled before launch")
                                atomic_json(path, state)
                    break
                counts = Counter(concurrency_key(run_states[run_id]) for run_id in active)
                active_modules = {module_key(run_states[run_id]) for run_id in active} if attempt_limit else set()
                eligible_records = records
                if manifest.get("ablation"):
                    eligible_records = [record for record in records if record["run_id"] in runnable]
                if round_robin:
                    # Use the whole batch so a partial resume cannot jump over a queued or active earlier round.
                    current_round = min(
                        (state["repeat"] for run_id, state in run_states.items()
                         if run_id in active or state["execution_status"] in ACTIVE | {"queued"}
                         or (state["execution_status"] == "cancelled" and not state.get("started_at"))),
                        default=None,
                    )
                    eligible_records = [record for record in records if record["repeat"] == current_round]
                ordered_task = None
                if manifest.get("task_order") and not round_robin:
                    unfinished = {run_states[run_id]["task"] for run_id in active} | {
                        record["task"] for record in eligible_records
                        if run_states[record['run_id']]['execution_status'] in ACTIVE | {'queued'}}
                    ordered_task = next((name for name in manifest["task_order"] if name in unfinished), None)
                pending = False
                for record in eligible_records:
                    path = Path(record["directory"]) / "experiment.json"
                    state = run_states[record['run_id']]
                    if state["execution_status"] != "queued":
                        continue
                    key = module_key(state)
                    if key in affected_modules:
                        continue
                    pending = True
                    if key in active_modules:
                        continue
                    if ordered_task is not None and state["task"] != ordered_task:
                        continue
                    if manifest.get("max_active_runs") is not None and len(active) >= manifest["max_active_runs"]:
                        continue
                    slot = concurrency_key(state)
                    if counts[slot] >= manifest["concurrency_per_task"]:
                        continue
                    now = time.time()
                    state.update(execution_status="starting", started_at=state.get("started_at") or now,
                                 segment_started_at=now, last_activity_at=now)
                    atomic_json(path, state)
                    log = (path.parent / "logs/worker.log").open("ab")
                    environment = adapters.clean_environment()
                    environment.update(credentials)
                    environment.update({"PYTHONPATH": str(ROOT), "PYTHONUNBUFFERED": "1"})
                    try:
                        process = subprocess.Popen([state["python"], str(SCRIPT), "_worker", str(path)],
                            cwd=path.parent / "workspace", env=environment, stdin=subprocess.DEVNULL,
                            stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
                    except OSError as exc:
                        log.close()
                        state.update(execution_status="error", reason=f"Worker launch failed: {exc}")
                        atomic_json(path, state)
                        event(batch, "实验中断", state, state["reason"])
                        continue
                    active[state["run_id"]] = (process, path, log)
                    counts[slot] += 1
                    if attempt_limit:
                        active_modules.add(key)
                    event(batch, "实验启动", state, f"workspace={path.parent / 'workspace'}")
                write_summary(batch)
                if not active and not pending:
                    break
                stop.wait(interval)
        except BaseException:
            stop.set()
            for process, _, log in active.values():
                if not isinstance(process, AdoptedWorker) and process.poll() is None:
                    terminate_tree(process_identity(process.pid), grace=1)
                    process.wait()
                log.close()
            raise
        finally:
            controller.update(status="cancelled" if stop.is_set() else "finished", heartbeat_at=time.time())
            if pause_reason:
                controller.update(status="paused", pause_reason=pause_reason)
            atomic_json(batch / "controller.json", controller)
            states = write_summary(batch)
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        if stop.is_set():
            return 130
        if pause_reason or affected_modules:
            return 1
        if attempt_limit:
            return 0 if all(row['status'] == 'pass' for row in module_results(states, attempt_limit)) else 1
        if manifest.get("ablation"):
            from .ablation import results
            return int(any(row["status"] != "pass" for row in results(states)))
        return 0 if all(s["execution_status"] == "completed" and s["evaluation_status"] == "pass" for s in states) else 1


def native_repair_activity(state: dict) -> float:
    if state.get("planner_runtime") != "codex" or state.get("phase") != "repair":
        return 0.0
    private = Path(state["directory"]) / "workspace/debug/system" / state["task"] / "state/codex_private"
    latest = 0.0
    for item in (*private.glob("codex_trace_episode_*.jsonl"), private / "session_state.json"):
        try:
            latest = max(latest, item.stat().st_mtime)
        except FileNotFoundError:
            pass
    return latest


def _activity(directory: Path, *, include_logs: bool = True) -> float:
    paths = [directory / "process.md"]
    if include_logs:
        paths.extend((directory / "logs").glob("*"))
    for extension in ("*.v", "*.sv", "*.vh", "*.svh"):
        paths.extend((directory / "workspace").rglob(extension))
    latest = 0.0
    for path in paths:
        try:
            latest = max(latest, path.stat().st_mtime)
        except FileNotFoundError:
            pass
    return latest


def run_process(command: list[str], *, state: dict, path: Path, environment: dict, stdin: str | None,
                stop: threading.Event, timeout: float | None, prefix: str, secrets: list[str],
                model_connection=None) -> tuple[int, str]:
    directory = Path(state["directory"])
    process = subprocess.Popen(command, cwd=directory / "workspace", env=environment, start_new_session=True,
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    state["agent_identity"] = process_identity(process.pid)
    atomic_json(path, state)
    threads = []
    stream_activity = [time.time()]

    def tee(source, target, observe):
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        carry = ""
        pending_line = ""
        longest = max((len(secret) for secret in secrets), default=1)
        with target.open("a" if state.get("resume_count") else "w", encoding="utf-8") as stream:
            while True:
                chunk = os.read(source.fileno(), 8192)
                if not chunk:
                    break
                decoded = decoder.decode(chunk)
                if model_connection is None:
                    stream_activity[0] = time.time()
                elif observe:
                    lines = (pending_line + decoded).split("\n")
                    pending_line = lines.pop()
                    for line in lines:
                        observe(line)
                carry += decoded
                cut = max(0, len(carry) - longest + 1)
                # Retain a complete secret that overlaps the chunk boundary.
                for secret in secrets:
                    start = carry.find(secret) if secret else -1
                    while 0 <= start < cut:
                        if start + len(secret) > cut:
                            cut = start
                            break
                        start = carry.find(secret, start + 1)
                stream.write(redact(carry[:cut], secrets))
                carry = carry[cut:]
                stream.flush()
            final = decoder.decode(b"", final=True)
            if observe and pending_line:
                observe(pending_line + final)
            stream.write(redact(carry + final, secrets))
        source.close()

    for source, name in ((process.stdout, "stdout"), (process.stderr, "stderr")):
        observe = model_connection.observe_stdout if model_connection is not None and name == "stdout" else None
        thread = threading.Thread(target=tee, args=(source, directory / "logs" / f"{prefix}{name}.log", observe), daemon=True)
        thread.start()
        threads.append(thread)
    if stdin is not None:
        try:
            process.stdin.write(stdin.encode("utf-8"))
            process.stdin.close()
        except BrokenPipeError:
            pass
    started = time.monotonic()
    reason = ""
    known = {}
    native_repair = prefix == "repair_" and state.get("ablation_phase") == "codex_repair"
    budget_dir = Path(state["repair_budget_dir"]) if state.get("repair_budget_dir") and (not prefix or native_repair) else None
    try:
        while process.poll() is None:
            for child in descendants(process.pid):
                known[(child["pid"], child.get("start_ticks"))] = child
            progress, failure = model_connection.snapshot() if model_connection is not None else (stream_activity[0], None)
            state.update(heartbeat_at=time.time(), last_activity_at=max(
                state.get("last_activity_at", 0), _activity(directory, include_logs=model_connection is None),
                native_repair_activity(state), progress),
                         descendants=list(known.values()))
            if budget_dir:
                from .repair_budget import summary as budget_summary, stop_required
                state.update(budget_summary(budget_dir))
                if native_repair:
                    state["repair_budget_used"] = state["repair_rounds_used"]
            atomic_json(path, state)
            environment_error = read_json(directory / "verification/requests/environment_error.json", {}) if state.get("task_level") == "module" else {}
            if environment_error:
                state["verification_environment_error"] = environment_error
                reason = "interrupted"
                terminate_tree(state["agent_identity"])
                break
            if stop.is_set() or timeout is not None and time.monotonic() - started >= timeout:
                reason = "interrupted" if stop.is_set() else "timed_out"
                terminate_tree(state["agent_identity"])
                break
            if failure:
                state["model_connection_failure"] = failure
                reason = "interrupted"
                terminate_tree(state["agent_identity"])
                break
            if budget_dir and stop_required(budget_dir):
                reason = "repair_budget_exhausted"
                terminate_tree(state["agent_identity"])
                break
            stop.wait(min(1, state["poll_interval"]))
        process.wait()
    finally:
        if process.poll() is None:
            terminate_tree(state["agent_identity"])
            process.wait()
        for identity in known.values():
            if is_alive(identity):
                terminate_tree(identity, grace=0.2)
        for thread in threads:
            thread.join(timeout=5)
    if model_connection is not None and not reason:
        progress, failure = model_connection.snapshot(exited_with_error=process.returncode != 0)
        state["last_activity_at"] = max(state.get("last_activity_at", 0), progress)
        if failure:
            state["model_connection_failure"] = failure
            reason = "interrupted"
    if budget_dir:
        from .repair_budget import summary as budget_summary, stop_required
        state.update(budget_summary(budget_dir))
        if native_repair:
            state["repair_budget_used"] = state["repair_rounds_used"]
        if not reason and stop_required(budget_dir):
            reason = "repair_budget_exhausted"
    return process.returncode, reason


def native_result(state: dict, secrets: list[str]) -> None:
    """Preserve final replies/usage and distinguish an API error from completion."""
    directory = Path(state["directory"])
    final_path = directory / "logs/final_message.txt"
    message = final_path.read_text(encoding="utf-8", errors="replace") if final_path.is_file() else ""
    models, usage, status = set(), [], None
    log = directory / "logs/stdout.log"
    if state["agent"] in {"codex", "claude_code"} and log.is_file():
        with log.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                kind = event.get("type")
                if kind == "thread.started":
                    state["session_id"] = event.get("thread_id")
                if kind in {"turn.completed", "turn.failed"}:
                    status = "success" if kind == "turn.completed" else "error"
                    if event.get("usage"):
                        usage.append(event["usage"])
                if kind == "result":
                    message = str(event.get("result", message))
                    status = "error" if event.get("is_error") or event.get("subtype", "success") != "success" else "success"
                    if event.get("usage"):
                        usage.append(event["usage"])
                    models.update(event.get("modelUsage", {}))
                model = event.get("message", {}).get("model") if isinstance(event.get("message"), dict) else None
                if model:
                    models.add(model)
    if message:
        message = redact(message, secrets)
        final_path.write_text(message, encoding="utf-8")
        import re
        rounds = re.search(r"(?:修复轮数|修复次数|repair[_ ]rounds)\s*[:：=]\s*(\d+)", message.replace("*", ""), re.I)
        if rounds:
            state["reported_repair_rounds"] = int(rounds[1])
    if state["agent"] == "codex":
        from .continuation import codex_usage
        usage = codex_usage(state) or usage
    state.update(native_status=status, reported_models=sorted(models), native_usage=usage)
    if state.get("rtl_flow") == "module" or state.get("planning_version") == PLANNING_VERSION:
        metrics_path = Path(state["directory"]) / "workspace/plan/metrics.json"
        metrics = read_json(metrics_path, {}).get("stages", {})
        planning = [v for k, v in metrics.items() if k.startswith(("stage1", "stage2", "stage3", "stage4"))]
        generation = [v for k, v in metrics.items() if k.startswith(("stage5", "stage6"))]
        state.update(stage_metrics_file=str(metrics_path),
            planning_api_attempts=sum(v.get("api_attempts", 0) for v in planning),
            planning_repair_requests=sum(v.get("content_repair_requests", 0) for v in planning),
            generation_api_attempts=sum(v.get("api_attempts", 0) for v in generation),
            fragment_repair_requests=metrics.get("stage5_codegen", {}).get("content_repair_requests", 0))
        if state["agent"] == "zerorepo" and state.get("planning_version") == PLANNING_VERSION:
            counts = Counter()
            for file in (metrics_path.parent / "state/execution").glob("*.json"):
                node = read_json(file, {})
                if node.get("stage") == "stage5_codegen":
                    progress = node.get("fragment_progress", {})
                    for field in ("lookup_requests", "code_candidates", "compiler_checks", "reasoning_retry_used"):
                        counts[field] += progress.get(field, 0)
            state.update(fragment_lookup_requests=counts["lookup_requests"],
                         fragment_code_candidates=counts["code_candidates"],
                         fragment_compiler_checks=counts["compiler_checks"],
                         fragment_reasoning_retries=counts["reasoning_retry_used"])


def elapsed_seconds(state: dict) -> float:
    """Count active segments, retaining time already spent before interruption."""
    return state.get("elapsed_before_resume", 0) + max(
        0, time.time() - state.get("segment_started_at", state["started_at"]))


def attempt_timeout(manifest: dict, state: dict) -> float | None:
    if manifest.get("ours_timeout_disabled") and state.get("ablation_group") == "ours_full":
        return None
    timeout = manifest["timeout_seconds"]
    return None if timeout is None else timeout + state.get("repair_extension_seconds", 0)


def failure_diagnostic(directory: Path, secrets: list[str], log_offsets: dict[str, int] | None = None) -> str:
    """Summarize the current agent segment while retaining earlier log entries."""
    log_offsets = log_offsets or {}
    for name in ("stderr.log", "stdout.log"):
        path = directory / "logs" / name
        if not path.is_file():
            continue
        with path.open("rb") as stream:
            stream.seek(max(log_offsets.get(name, 0), path.stat().st_size - 32768))
            lines = stream.read().decode("utf-8", "replace").splitlines()
        errors = [line.split("[ERROR]", 1)[1].strip() for line in lines if "[ERROR]" in line]
        useful = [line for line in errors if line not in {
            "❌ ZeroRepo execution failed", "ZeroRepo execution failed",
            "RTL pipeline failed; diagnostic and recovery artifacts retained",
        }]
        if useful:
            return redact(useful[0], secrets)[:1000]
        exceptions = [line for line in lines if "Error:" in line or "Exception:" in line]
        if exceptions:
            return redact(exceptions[-1], secrets)[:1000]
    return ""


def _rtl_declares_top(directory: Path, top_module: str) -> bool:
    """Check generated RTL independently of the planner handoff status."""
    if not directory.is_dir():
        return False
    pattern = re.compile(rf"(?m)^\s*module\s+{re.escape(str(top_module or ''))}\b") if top_module else None
    for path in directory.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in {".v", ".sv"}:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if pattern and pattern.search(text):
            return True
        if not pattern and re.search(r"(?m)^\s*module\s+[A-Za-z_][A-Za-z0-9_$]*\b", text):
            return True
    return False


def worker(path: Path) -> int:
    state = read_json(path)
    directory = Path(state["directory"])
    manifest = read_json(Path(state["config"]).parent / "manifest.json")
    state.update(worker_identity=process_identity(), heartbeat_at=time.time(), poll_interval=manifest["poll_interval"])
    atomic_json(path, state)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    secrets = []
    verification_service = None
    try:
        config = load_config(Path(state["config"]))
        _, credentials = protect_config(config)
        secrets = list(credentials.values())
        if state.get("ablation_group"):
            from .ablation import set_repair_budget
            public = directory / "input/rtl_dataset" / state["task"]
            if tree_fingerprint(public) != state["public_input_fingerprint"]:
                raise ValueError("Frozen ablation task inputs changed")
            set_repair_budget(state, config)
        native_planner = state.get("planner_runtime") == "codex"
        native_module = native_planner and state.get("task_level") == "module" and state.get("benchmark") == "realbench"
        native_system_repair = (native_planner and state.get("rtl_flow") == "repo"
                                and state.get("benchmark") == "rtl_dataset"
                                and config.get("rtl_debug", {}).get("enabled") is True)
        repair_assembled_rtl = native_module or native_system_repair
        if native_module:
            from .repair_budget import MODULE_REPAIR_LIMIT
            state["max_repair_rounds"] = (state.get("native_repair_limit_override") or manifest.get("module_repair_limit")
                                          or max(1, min(MODULE_REPAIR_LIMIT, int(
                                              config.get("rtl_debug", {}).get("max_trials", MODULE_REPAIR_LIMIT)))))
        elif native_system_repair:
            state["max_repair_rounds"] = (state.get("native_repair_limit_override") or
                                          max(1, min(30, int(config.get("rtl_debug", {}).get("max_trials", 30)))))
        if repair_assembled_rtl:
            descriptor = read_json(Path(state.get("final_task_descriptor", state["task_descriptor"])))
            native_descriptor = directory / "runtime/native_system_verifier.json"
            atomic_json(native_descriptor, {**descriptor, "independent_probes": bool(state.get("native_method")), "native_assembly_handoff": str(
                directory / "workspace/generate/metadata/assembly_handoff.json")})
            state.update(task_descriptor=str(native_descriptor), final_task_descriptor=str(native_descriptor))
        if state.get("task_level") == "module" and not state.get("repair_budget_dir") and not native_planner:
            attach_module_budget(state, Path(state["config"]).parent)
            atomic_json(path, state)
        elif state.get("ablation_group") == "codex_full" and not state.get("repair_budget_dir"):
            attach_repo_codex_budget(state, Path(state["config"]).parent)
            atomic_json(path, state)
        resume_final = state.get("resume_phase") == "final_verification"
        if state.get("repair_model"):
            if not (resume_final and native_system_repair):
                raise ValueError("Repair model override cannot be used for generation")
            config["llm"]["model"] = state["repair_model"]
        upgrade_source = Path(state["upgrade_source_rtl"]) if state.get("upgrade_source_rtl") else None
        if upgrade_source and (resume_final or not state.get("upgrade_rtl_installed")):
            if tree_fingerprint(upgrade_source) != state["upgrade_source_rtl_fingerprint"]:
                raise ValueError("Original submitted RTL checkpoint changed")
            if not resume_final:
                generated = directory / "workspace/generate/rtl"
                prior = directory / "workspace/generate/rtl_before_upgrade"
                if not prior.exists():
                    generated.rename(prior)
                shutil.copytree(upgrade_source, generated, dirs_exist_ok=True)
                if tree_fingerprint(generated) != state["upgrade_source_rtl_fingerprint"]:
                    raise ValueError("Cannot restore exact original RTL checkpoint")
                state["upgrade_rtl_installed"] = True
                atomic_json(path, state)
        launch = adapters.prepare(state, config)
        from zerorepo.rtl_impl.reference_isolation import ENVIRONMENT_FLAG
        isolation = launch["env"].get(ENVIRONMENT_FLAG)
        if isolation:
            if state.get("reference_isolation") != isolation and (state.get("resume_from") or state.get("in_place_resume")):
                state["inherited_checkpoint_without_isolation"] = True
            state["reference_isolation"] = isolation
        state.update(command=launch["command"], unmapped_parameters=launch["unmapped_parameters"],
                     llm=protect_config(config["llm"])[0], execution_status="running",
                     phase="final_verification" if resume_final else "agent")
        atomic_json(path, state)
        if stop.is_set():
            state.update(execution_status="interrupted", reason="Cancelled before agent launch")
            return 130
        budget = attempt_timeout(manifest, state)
        remaining = None if budget is None else max(0, budget - elapsed_seconds(state))
        if native_planner and remaining is not None:
            reserve = min(240, remaining / 4) if native_module else 240
            launch["env"]["ZEROREPO_RTL_WORKFLOW_DEADLINE"] = str(time.time() + remaining - (reserve if state.get("native_method") else 0))
        if repair_assembled_rtl:
            from zerorepo.rtl_impl.codex_debug.provider_bridge import RECOVERY_ENV
            launch["env"][RECOVERY_ENV] = str(Path(state["config"]).parent / "model_recovery")
        if native_planner and state.get("native_recovery"):
            launch["env"]["ZEROREPO_RTL_NATIVE_RECOVERY"] = "1"
        if native_planner and state.get("stage5_single_recovery"):
            launch["env"]["ZEROREPO_RTL_STAGE5_SINGLE_RECOVERY"] = "1"
        if native_system_repair:
            launch["env"]["ZEROREPO_RTL_REPO_REPAIR"] = "1"
        if remaining == 0:
            state.update(execution_status="timed_out", reason="Time limit reached before agent launch")
            return 1
        if state.get("task_level") == "module" and state.get("repair_budget_dir"):
            from .verification_service import ModuleVerificationService
            verification_service = ModuleVerificationService(state, launch["env"]).start()
        from .repair_budget import stop_required
        log_offsets = {}
        if resume_final:
            code, reason = (0 if upgrade_source else state.get("exit_code", 0)), ""
        elif state.get("repair_budget_dir") and stop_required(Path(state["repair_budget_dir"])):
            code, reason = 0, "repair_budget_exhausted"
        elif state.get("ablation_group") and state["ablation_group"] != "codex_full":
            from .ablation import run_stages
            code, reason = run_stages(state, path, manifest, config, launch, stop, secrets)
        else:
            if state.get("resume_count"):
                for name in ("stderr.log", "stdout.log"):
                    log = directory / "logs" / name
                    if log.is_file():
                        log_offsets[name] = log.stat().st_size
            with ExitStack() as resources:
                command, environment = launch['command'], launch['env']
                model_connection = None
                if state['agent'] == 'codex':
                    from .native_codex import isolated_experiment
                    command, environment, model_connection = resources.enter_context(isolated_experiment(state, config, launch))
                code, reason = run_process(command, state=state, path=path, environment=environment,
                    stdin=launch["stdin"], stop=stop, timeout=remaining, prefix="", secrets=secrets,
                    model_connection=model_connection)
        if verification_service:
            verification_service.close()
            verification_service = None
            if not reason and stop_required(Path(state["repair_budget_dir"])):
                reason = "repair_budget_exhausted"
        if (stop.is_set() or (native_planner and code == 130)) and not reason:
            reason = "interrupted"
        if not resume_final and (native_planner or state.get("task_level") == "module" or state.get("planning_version") == PLANNING_VERSION):
            infrastructure = (read_json(directory / "workspace/plan/state/module_environment_error.json", {}) or
                              read_json(directory / "verification/requests/environment_error.json", {}))
            if infrastructure:
                reason = "interrupted"
                state["verification_environment_error"] = infrastructure
        state.update(exit_code=code)
        native_result(state, secrets)
        if state["agent"] == "zerorepo" and not state.get("ablation_group") and not native_planner:
            generated = directory / "workspace/generate/rtl"
            if generated.is_dir():
                shutil.copytree(generated, directory / "workspace/rtl", dirs_exist_ok=True)
        budget_stop = reason == "repair_budget_exhausted"
        if budget_stop:
            state.update(execution_status="repair_budget_exhausted", stop_reason=reason,
                         reason="Repair budget exhausted; independently verifying the last permitted candidate")
        elif failure := state.get("model_connection_failure"):
            http = f" (HTTP {failure['http_status']})" if failure.get("http_status") is not None else ""
            state.update(execution_status="interrupted", stop_reason="model_connection_failure", failure_phase="model_connection",
                         reason=f"Codex model connection: {failure['kind']}{http}; "
                                f"consecutive failures={failure['consecutive_failures']}. Resume the same attempt.")
        elif reason or code < 0:
            state.update(execution_status=reason or "interrupted", reason=f"Agent stopped: exit={code}")
            if infrastructure := state.get("verification_environment_error"):
                label = {"model_transport": "Model API connection", "model_reasoning_timeout": "Model request"}.get(
                    infrastructure.get("kind"), "Verification environment")
                state.update(evaluation_status="tool_error", reason=f"{label} interrupted: " +
                             infrastructure.get("message", "unknown environment error"))
        else:
            state.update(execution_status="completed" if code == 0 else "error", reason="" if code == 0 else f"Agent exited with code {code}")
            if code != 0:
                diagnostic = failure_diagnostic(directory, secrets, log_offsets)
                if diagnostic:
                    state["reason"] += ": " + diagnostic
            if state.get("native_status") == "error" and not resume_final:
                state.update(execution_status="error", reason="CLI reported a failed model turn; see logs/final_message.txt and stdout.log")
        if state.get("ablation_tool_error"):
            state.update(execution_status="error", evaluation_status="tool_error", reason=state["ablation_tool_error"])
        elif state.get("ablation_design_failure"):
            state.update(execution_status="error", evaluation_status="fail", reason=state["ablation_design_failure"])
        # Never turn a normal CLI exit into a functional PASS without a fresh,
        # independent original-oracle check of a frozen final RTL snapshot.
        rtl_dir = directory / "workspace/rtl"
        if resume_final:
            previous_final = Path(state.get("final_verification_directory", str(directory / "verification/final"))) / "rtl"
            if previous_final.is_dir():
                rtl_dir = previous_final
            elif upgrade_source:
                rtl_dir = upgrade_source
        if budget_stop:
            from .repair_budget import freeze_final
            rtl_dir = freeze_final(Path(state["repair_budget_dir"]), rtl_dir)
        if state.get("ablation_group") and rtl_dir.is_symlink():
            state.update(execution_status="error", evaluation_status="fail", failure_phase="generation",
                         reason="RTL output directory must be part of this attempt")
            return 1
        official_verification_allowed = True
        candidate_rtl_dir = directory / "workspace/generate/rtl"
        if native_planner:
            from zerorepo.rtl_impl.module_planner.workflow import ready_snapshot
            ready_rtl_dir = ready_snapshot(directory / "workspace", allow_degraded=repair_assembled_rtl)
            if state.get("benchmark") == "chipverilog":
                rtl_dir = ready_rtl_dir or candidate_rtl_dir
                has_candidate = _rtl_declares_top(candidate_rtl_dir, state.get("top_module", ""))
                has_rtl = ready_rtl_dir is not None or has_candidate
                if ready_rtl_dir is None and has_candidate:
                    handoff = read_json(directory / "workspace/generate/metadata/assembly_handoff.json", {})
                    candidate_reason = (
                        "Generated RTL exists, but assembly handoff is "
                        f"{handoff.get('status', 'unavailable')}. Official verification will use the generated RTL."
                    )
                    prior_reason = str(state.get("reason", "")).strip()
                    if prior_reason and prior_reason not in {candidate_reason, ""}:
                        candidate_reason = prior_reason + "; " + candidate_reason
                    state.update(
                        candidate_status="generated_degraded",
                        candidate_rtl_directory=str(candidate_rtl_dir),
                        handoff_status=handoff.get("status", "unknown"),
                        failure_phase="assembly",
                        reason=candidate_reason,
                    )
                    # A degraded handoff is a generation diagnostic, not a
                    # reason to suppress the independent ChipVerilog oracle.
                    # The candidate directory is still a valid source of RTL
                    # for the official compile, simulation, or equivalence
                    # check, which determines the actual evaluation status.
                    rtl_dir = candidate_rtl_dir
            else:
                rtl_dir = ready_rtl_dir
                has_rtl = rtl_dir is not None
        else:
            has_rtl = any(p.is_file() for suffix in ("*.v", "*.sv") for p in rtl_dir.rglob(suffix))
        if not has_rtl:
            if not state.get("model_connection_failure") and not state.get("failure_phase"):
                if native_planner:
                    metadata = directory / "workspace/generate/metadata"
                    handoff = read_json(metadata / "assembly_handoff.json", {})
                    if (metadata / "assembly_report.json").is_file():
                        state["failure_phase"] = "assembly"
                    elif handoff.get("plan_revision"):
                        state["failure_phase"] = "generation"
                    else:
                        state["failure_phase"] = "planning"
                else:
                    state["failure_phase"] = "startup" if code != 0 else "generation"
            if state.get("benchmark") == "chipverilog":
                context = read_json(directory / "input/rtl_dataset" / state["task"] / "task_context.json", {})
                gaps = (context.get("public_contract") or {}).get("contract_gaps", [])
                if gaps:
                    state.update(candidate_status="contract_incomplete", failure_phase="preflight",
                                 evaluation_status="contract_incomplete",
                                 reason="ChipVerilog public contract incomplete: " + "; ".join(gaps))
            if state["execution_status"] == "completed" and not state.get("candidate_status"):
                state.update(execution_status="error", reason="Agent exited without producing RTL; verification was not run")
                if state.get("ablation_group"):
                    state["evaluation_status"] = "fail"
        if (not reason or budget_stop) and official_verification_allowed and not stop.is_set() and has_rtl and not (
                state.get("ablation_design_failure") or state.get("ablation_tool_error")):
            if repair_assembled_rtl:
                from .native_module_repair import prepare_final_source

                if not state.get("top_module"):
                    handoff = read_json(directory / "workspace/generate/metadata/assembly_handoff.json")
                    state["top_module"] = handoff["module_order"][-1]

                def execute_native_step(command, environment, prefix, timeout):
                    if state.get("native_method") and timeout is not None and prefix == "native_repair_":
                        timeout = max(0, timeout - (min(150, timeout / 2) if native_module else 150))
                        if not timeout:
                            return 1, "timed_out"
                    return run_process(command, state=state, path=path, environment=environment,
                                       stdin=None, stop=stop, timeout=timeout, prefix=prefix, secrets=secrets)

                execution_status = state["execution_status"]
                rtl_dir = prepare_final_source(
                    rtl_dir, state, path, SCRIPT, launch["env"], execute_native_step,
                    lambda: None if budget is None else max(0, budget - elapsed_seconds(state)),
                )
                if rtl_dir is None:
                    return 1
                state["execution_status"] = execution_status
            state["phase"] = "final_verification"
            final = directory / "verification/final"
            frozen_ablation = directory / "artifacts/final_rtl"
            final_source = frozen_ablation if state.get("ablation_group") and frozen_ablation.is_dir() else rtl_dir
            if resume_final and not native_planner:
                previous_final = Path(state.get("final_verification_directory", str(final))) / "rtl"
                if previous_final.is_dir():
                    final_source = previous_final
            if state.get("repair_budget_dir"):
                from .repair_budget import freeze_final
                final_source = freeze_final(Path(state["repair_budget_dir"]), final_source)
            if final.exists():
                final = Path(tempfile.mkdtemp(prefix="final-resume-", dir=directory / "verification"))
            state["final_verification_directory"] = str(final)
            if native_planner and state.get("benchmark") != "chipverilog":
                from .verification import check_system_submission
                handoff = read_json(directory / "workspace/generate/metadata/assembly_handoff.json")
                descriptor = read_json(Path(state.get("final_task_descriptor", state["task_descriptor"])))
                fixed_headers = descriptor.get("fixed_headers", {})
                if not isinstance(fixed_headers, dict):
                    frozen = read_json(Path(descriptor["snapshot"]) / "task_context.json", {})
                    fixed_headers = frozen.get("header_fingerprints", {})
                problem, _ = check_system_submission(final_source, fixed_headers)
                if problem:
                    state.update(execution_status="error", evaluation_status="fail", failure_phase="submission", reason=problem)
                    return 1
            copy_inputs(final_source, final / "rtl")
            output = final / "result"
            output.mkdir()
            execution_status = state["execution_status"]
            state["execution_status"] = "verifying"
            atomic_json(path, state)
            remaining = None
            if budget is not None:
                remaining = max(0, budget - elapsed_seconds(state))
            _, verification_reason = run_process([state["python"], str(SCRIPT), "_verify", state.get("final_task_descriptor", state["task_descriptor"]),
                str(final / "rtl"), str(output)], state=state, path=path, environment=launch["env"], stdin=None,
                stop=stop, timeout=remaining, prefix="verification_", secrets=secrets)
            evaluation = read_json(output / "evaluation.json", {})
            if native_planner and state.get("benchmark") != "chipverilog" and evaluation:
                handoff = read_json(directory / "workspace/generate/metadata/assembly_handoff.json")
                original = not repair_assembled_rtl or tree_fingerprint(final / "rtl") == state["initial_rtl_fingerprint"]
                if handoff["status"] == "degraded":
                    evaluation.update(initial_snapshot_fingerprint=handoff["snapshot_fingerprint"],
                                      initial_assembly_status="degraded", initial_unresolved=handoff["unresolved"])
                    if original and evaluation.get("status") == "pass":
                        evaluation.update(status="fail", passed=False, benchmark_status="pass",
                                          failure_kind="unresolved_generation",
                                          message="The unchanged provisional candidate still has unresolved assembly items.")
                elif original:
                    from .verification import attach_workflow_evidence
                    evaluation = attach_workflow_evidence(evaluation, handoff, read_json(output / "obligation_results.json", {}))
                else:
                    evaluation["initial_snapshot_fingerprint"] = handoff["snapshot_fingerprint"]
                if state.get("native_method") and native_module:
                    state.update(benchmark_status=evaluation.get("benchmark_status", evaluation.get("status")),
                                 final_rtl_fingerprint=tree_fingerprint(final / "rtl"))
                elif state.get("native_method"):
                    from .native_probes import evaluate
                    held_out = evaluate(state["task"], final / "rtl", output, state["toolchain_bin"], evaluation)
                    state.update(benchmark_status=evaluation.get("benchmark_status", evaluation.get("status")),
                                 held_out_status=held_out.get("status", "not_run"),
                                 final_rtl_fingerprint=tree_fingerprint(final / "rtl"))
                if evaluation.get("failure_kind") == "obligation_pending":
                    evaluation.update(status="verification_pending", passed=False)
                if evaluation.get("status") == "verification_pending" or (
                        state.get("native_method") and evaluation.get("status") == "fail"):
                    state["reason"] = evaluation.get("message", "")[:1500]
                atomic_json(output / "evaluation.json", evaluation)
                if not repair_assembled_rtl:
                    state["initial_evaluation_status"] = evaluation.get("status")
            state.update(execution_status=verification_reason or execution_status,
                         evaluation_status=evaluation.get("status", "tool_error"),
                         evaluation_file=str(output / "evaluation.json"))
            if state.get("ablation_group"):
                state["final_rtl_fingerprint"] = tree_fingerprint(final / "rtl")
                if evaluation.get("status") != "pass":
                    state["failure_phase"] = "final_verification"
                    state["reason"] = evaluation.get("message", state.get("reason", ""))
            if (native_planner or state.get("task_level") == "module") and evaluation.get("status") == "tool_error":
                state.update(execution_status="interrupted", reason="Final verification environment error: " + evaluation.get("message", ""))
            if verification_reason:
                state["reason"] = "Final verification " + verification_reason
            if state.get("repair_budget_dir"):
                from .repair_budget import record_final, summary as budget_summary
                record_final(Path(state["repair_budget_dir"]), output)
                state.update(budget_summary(Path(state["repair_budget_dir"])))
                if state["repair_budget_exhausted"] and not verification_reason and state["execution_status"] in {"completed", "repair_budget_exhausted"}:
                    passed = evaluation.get("status") == "pass"
                    state.update(execution_status="completed" if passed else "repair_budget_exhausted",
                                 stop_reason="repair_budget_exhausted",
                                 reason="Last permitted candidate passed independent verification" if passed
                                        else "Repair budget exhausted; last permitted candidate did not pass independent verification")
        history = directory / "verification/history/calls.jsonl"
        if history.is_file():
            calls = history.read_text().splitlines()
            state["verification_calls"] = len(calls)
            if calls and not native_module and not state.get("native_method") and state.get("ablation_group") in {None, "codex_full"}:
                state["initial_evaluation_status"] = json.loads(calls[0]).get("status")
                if state.get("task_level") == "module":
                    initial = [json.loads(line) for line in calls if json.loads(line).get("candidate_index") == 0]
                    state["initial_evaluation_status"] = next((r["status"] for r in initial if r.get("status") in {"pass", "fail"}),
                                                              state["initial_evaluation_status"])
        handoff = read_json(directory / "workspace/generate/metadata/handoff" / f"{state.get('top_module')}.json", {})
        if handoff:
            state.update(first_assembly_compile_status=handoff["compile_status"],
                         first_assembly_missing_fragments=handoff["missing"])
        if state.get("repair_budget_dir"):
            entries = read_json(Path(state["repair_budget_dir"]) / "budget.json", {}).get("entries", [])
            if entries and entries[0].get("evidence_dir"):
                initial = read_json(Path(entries[0]["evidence_dir"]) / "evaluation.json", {})
                state.update(initial_failure_kind=initial.get("failure_kind"),
                             initial_simulation_samples=initial.get("samples"),
                             initial_simulation_mismatches=initial.get("mismatches"))
    except RelayConfigurationError as exc:
        state.update(execution_status="interrupted", stop_reason="model_connection_failure", failure_phase="model_connection",
                     model_connection_failure={"kind": "local_proxy_configuration"}, reason=str(exc))
    except Exception as exc:
        state.update(execution_status="interrupted" if stop.is_set() else "error",
                     reason=redact(f"{type(exc).__name__}: {exc}", secrets))
    finally:
        if verification_service:
            verification_service.close()
        state.update(ended_at=time.time(), heartbeat_at=time.time())
        if state.get("native_method"):
            from .native_comparison import metrics
            try:
                state["native_metrics"] = metrics(directory)
            except (OSError, ValueError, TypeError, KeyError) as exc:
                state["native_metrics"] = {"error": type(exc).__name__}
            if state.get("evaluation_status") == "not_run" and state.get("execution_status") in {"error","timed_out"}:
                state["evaluation_status"] = "generation_incomplete"
        if state.get("ablation_group"):
            from .ablation import finalize_state
            finalize_state(state)
        state["duration_seconds"] = round(elapsed_seconds(state), 3)
        if state["execution_status"] not in ACTIVE | {"interrupted"}:
            state["phase"] = "finished"
        atomic_json(path, state)
        with (directory / "process.md").open("a", encoding="utf-8") as stream:
            stream.write(f"\n\nExecution: {state['execution_status']}; evaluation: {state['evaluation_status']}.\n"
                         f"Reason: {state.get('reason', '')}\nVerification calls: {state['verification_calls']}\n")
    return 0 if state["execution_status"] == "completed" else 1
