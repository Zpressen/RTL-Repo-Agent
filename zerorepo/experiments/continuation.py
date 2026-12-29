"""Continue unfinished runs without creating new experimental samples."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time

from .common import ACTIVE, atomic_json, config_fingerprint, is_alive, protect_config, read_json, tree_fingerprint
from .config import agent_options, load_config


def codex_session(state: dict) -> str:
    """Resolve only this attempt's persisted thread, never the global --last."""
    root = Path(state["directory"])
    repair = state.get("ablation_phase") == "codex_repair"
    home = root / "runtime" / ("codex_native_repair_home" if repair else "codex_home")
    found = set()
    for path in (home / "sessions").rglob("*.jsonl"):
        if path.is_symlink():
            raise ValueError(f"Session file is a symlink: {path}")
        with path.open() as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("type") == "session_meta":
                    payload = event["payload"]
                    if Path(payload["cwd"]).resolve() == (root / "workspace").resolve():
                        found.add(payload["id"])
                    break
    expected = None if repair else state.get("session_id")
    if expected and expected in found:
        return expected
    if len(found) == 1 and not expected:
        return found.pop()
    raise ValueError(f"Cannot recover this attempt's Codex session: {root}; refusing to regenerate the sample")


def codex_usage(state: dict) -> list[dict] | None:
    """Session totals include interrupted turns; resume events must not double count."""
    try:
        session = codex_session(state)
    except ValueError:
        return None
    totals = None
    for path in (Path(state["directory"]) / "runtime/codex_home/sessions").rglob("*.jsonl"):
        selected = False
        for line in path.read_text().splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            payload = event.get("payload", {})
            if event.get("type") == "session_meta":
                selected = payload.get("id") == session
            if selected and event.get("type") == "event_msg" and payload.get("type") == "token_count":
                info = payload.get("info")
                if info:
                    totals = info["total_token_usage"]
    if totals is None:
        return None
    return [{key: totals.get(key, 0) for key in ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
                                               "output_tokens", "reasoning_output_tokens")}]


def codex_bootstrap_only(state: dict) -> bool:
    """A spawned CLI can be interrupted before it creates its first session.

    Require no observable agent progress. Inspect SQLite's committed WAL too:
    a thread recorded only there must prevent falling back to a fresh launch.
    Read copies so even dry-run cannot create/change the original SHM files.
    """
    root = Path(state["directory"])
    repair = state.get("ablation_phase") == "codex_repair"
    home = root / "runtime" / ("codex_native_repair_home" if repair else "codex_home")
    if any(home.rglob("*.jsonl")) or (not repair and (
            state.get("session_id") or state.get("native_usage") or state.get("verification_calls")
            or state.get("candidate_submissions"))):
        return False
    prefix = "repair_" if repair else ""
    for name in ("stdout.log", "stderr.log", "final_message.txt"):
        path = root / "logs" / (prefix + name)
        if path.exists() and path.stat().st_size:
            return False
    if repair and tree_fingerprint(root / "workspace/rtl") != state.get("initial_rtl_fingerprint"):
        return False
    directories = [root / "verification/history"]
    if not repair:
        directories.append(root / "workspace")
    for directory in directories:
        if any(path.is_file() or path.is_symlink() for path in directory.rglob("*")):
            return False
    if state.get("repair_budget_dir"):
        ledger = read_json(Path(state["repair_budget_dir"]) / "budget.json")
        if not ledger or len(ledger["entries"]) > int(repair):
            return False
    try:
        for path in home.glob("state_*.sqlite"):
            if path.is_symlink():
                return False
            with tempfile.TemporaryDirectory(prefix="codex-bootstrap-check-") as temporary:
                target = Path(temporary) / path.name
                shutil.copy2(path, target)
                wal = path.with_name(path.name + "-wal")
                if wal.exists():
                    if wal.is_symlink():
                        return False
                    shutil.copy2(wal, target.with_name(target.name + "-wal"))
                connection = sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)
                try:
                    table = connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='threads'").fetchone()
                    if not table or connection.execute("SELECT 1 FROM threads LIMIT 1").fetchone():
                        return False
                finally:
                    connection.close()
    except (OSError, sqlite3.Error):
        return False
    return True


def continuation_plan(batch: Path, manifest: dict, states: list[dict], config: dict, selected=None,
                      *, recover_native=False, max_repair_rounds=None) -> list[dict]:
    from .module_attempts import module_key, passed_modules

    repo_recovery = (manifest.get("rtl_flow") == "repo" and manifest.get("benchmark") == "rtl_dataset"
                     and config.get("rtl_debug", {}).get("enabled") is True)
    if recover_native and (manifest.get("planner_runtime") != "codex"
                           or (manifest.get("rtl_flow") != "module" and not repo_recovery)):
        raise ValueError("--recover-native requires a native module batch or repository batch with functional repair enabled")

    extended_id = None
    timed_out_repair = False
    if max_repair_rounds is not None:
        if len(selected or []) != 1:
            raise ValueError("--max-repair-rounds requires exactly one --run-ids entry")
        target = next((state for state in states if state["run_id"] == selected[0]), {})
        previous_limit = target.get("max_repair_rounds", 0)
        module = (manifest.get("rtl_flow") == "module" and target.get("benchmark") == "realbench"
                  and target.get("task_level") == "module")
        repository = (repo_recovery and target.get("rtl_flow") == "repo" and target.get("agent") == "zerorepo"
                      and target.get("task_level") == "system" and target.get("benchmark") == "rtl_dataset"
                      and config["rtl_debug"].get("backend") == "codex" and not manifest.get("ablation"))
        used = target.get("repair_rounds_used") or 0
        if repository and previous_limit and 0 < used < previous_limit:
            report = read_json(Path(target["directory"]) / "verification/native_repair.json", {})
            timed_out_repair = (report.get("status") == "fail" and report.get("debug_trials") == used
                                and report.get("max_repair_rounds") == previous_limit
                                and str(report.get("reason", "")).startswith("Codex debug run timed out after "))
        if not ((module or repository) and target.get("planner_runtime") == "codex"
                and target.get("execution_status") == "completed" and target.get("evaluation_status") == "fail"
                and target.get("native_repair_status") == "fail" and previous_limit
                and (used == previous_limit or timed_out_repair)):
            raise ValueError("Budget extension requires a completed native module or repository with exhausted repairs")
        if max_repair_rounds <= previous_limit or (module and max_repair_rounds > 30):
            raise ValueError(f"The new repair limit must be greater than {previous_limit}" +
                             (" and at most 30" if module else ""))
        extended_id = target["run_id"]

    def recoverable(state):
        if not recover_native or state.get("planner_runtime") != "codex":
            return False
        workspace = Path(state["directory"]) / "workspace"
        handoff = read_json(workspace / "generate/metadata/assembly_handoff.json", {})
        if state["execution_status"] == "completed" and state["evaluation_status"] == "fail":
            return (not repo_recovery and handoff.get("status") in {"ready", "degraded"}
                    and not state.get("native_repair_status"))
        adaptive = state.get("native_method") == "adaptive_v2"
        if repo_recovery and not state.get("native_method"):
            policy = read_json(workspace / "plan/state/native/policy.json", {})
            adaptive = (config.get("rtl_module_planner", {}).get("method") == "adaptive_v2"
                        and policy.get("method") == "adaptive_v2" and policy.get("runtime") == "codex")
        if state["execution_status"] != "error" or not (
                state["evaluation_status"] == "not_run" or
                (adaptive and state["evaluation_status"] == "generation_incomplete")):
            return False
        if adaptive and not repo_recovery and handoff.get("status") in {"ready", "degraded"}:
            from zerorepo.rtl_impl.module_planner.workflow import ready_snapshot
            return ready_snapshot(workspace, allow_degraded=True) is not None
        gate = read_json(workspace / "plan/stage4/planning_gate_report.json", {})
        if (repo_recovery and adaptive and gate.get("status") == "incomplete"
                and gate.get("interface_status") == "conflict"):
            revision = read_json(workspace / "plan/state/native/interface_revision.json", {})
            # Older workers changed the handoff to incomplete after exhausting the fallback.
            fallback_exhausted = handoff.get("status") == "incomplete" and any(
                str(issue).startswith("Interface conflicts remain after bounded revision. Repository recovery exhausted:")
                for issue in handoff.get("unresolved", []))
            if handoff.get("status") == "blocked_contract" or fallback_exhausted:
                return revision.get("status") == "pending" and bool(revision.get("request", {}).get("parent"))
        if gate.get("status") == "incomplete" and handoff.get("status") == "incomplete":
            if repo_recovery:
                stage = str(gate.get("failed_stage", ""))
                revision = read_json(workspace / "plan/state/native/interface_revision.json", {})
                if (adaptive and revision.get("status") == "pending" and gate.get("interface_status") == "revising"
                        and gate.get("parent") and gate["parent"] == revision.get("request", {}).get("parent")
                        and gate.get("issues") == ["An internal interface revision cannot change the public top header"]):
                    return True
                joint_boundary = (stage.startswith("stage3_boundary/") and revision.get("status") == "pending"
                                  and gate.get("parent") == revision.get("request", {}).get("parent")
                                  and stage.split("/", 1)[1] in revision.get("request", {}).get("affected", []))
                return (adaptive and (stage.startswith("stage3/") or joint_boundary)
                        and any("did not pass after bounded attempts" in str(issue)
                                for issue in gate.get("issues", ())))
            recoverable_stages = ("stage1", "stage2", "stage3/")
            return any(str(issue).startswith(recoverable_stages) and "did not pass after bounded attempts" in issue
                       for issue in gate.get("issues", ()))
        return (gate.get("status") == "pass" and handoff.get("status") == "incomplete"
                and gate.get("plan_revision") == handoff.get("plan_revision"))

    passed = passed_modules(states) if manifest.get('module_attempt_limit') else {}
    eligible = {s["run_id"]: s for s in states
                if (s["execution_status"] in ACTIVE | {"interrupted", "cancelled", "queued", "blocked"}
                    or s["run_id"] == extended_id or recoverable(s))
                and (s['execution_status'] != 'blocked' or s['evaluation_status'] == 'not_run')
                and module_key(s) not in passed}
    if selected and set(selected) - eligible.keys():
        raise ValueError("Resume cannot select finished experiments; use retry explicitly to create new samples")
    plan = []
    for record in manifest["runs"]:
        state = eligible.get(record["run_id"])
        if state is None or selected and record["run_id"] not in selected:
            continue
        root = Path(state["directory"])
        descriptor = read_json(Path(record["task_descriptor"]))
        public = root / "input/rtl_dataset" / state["task"]
        if tree_fingerprint(public) != descriptor["input_fingerprint"]:
            raise ValueError(f"Resume input snapshot changed: {public}")
        if descriptor.get("benchmark") == "realbench":
            from .realbench import validate_snapshot
            validate_snapshot(descriptor)
            budget = state.get("repair_budget_dir")
            calls = root / "verification/history/calls.jsonl"
            if not budget and state.get("planner_runtime") != "codex" and calls.exists() and calls.read_text().strip():
                raise ValueError("Existing module verification history has no recoverable hard budget; cannot reset it on resume")
        started = bool(state.get("agent_identity") or state.get("session_id")
                       or any((root / "runtime/codex_home/sessions").rglob("*.jsonl"))
                       or (root / "logs/stdout.log").exists()
                       and (root / "logs/stdout.log").stat().st_size)
        final = state.get("phase") == "final_verification" or (root / "verification/final/rtl").is_dir()
        if state.get("planner_runtime") == "codex":
            from zerorepo.rtl_impl.module_planner.workflow import ready_snapshot
            allow_degraded = repo_recovery or (state.get("task_level") == "module" and state.get("benchmark") == "realbench")
            final = ready_snapshot(root / "workspace", allow_degraded=allow_degraded) is not None
            started = started or (root / "workspace/plan/state/planning_version.json").is_file()
        if state.get("repair_budget_dir"):
            from .repair_budget import stop_required
            final = final or stop_required(Path(state["repair_budget_dir"]))
        item = {"run_id": state["run_id"], "directory": str(root), "phase": "final_verification" if final else "agent",
                "started": started, "session_id": None}
        if state["run_id"] == extended_id:
            private = root / "workspace/debug/system" / state["top_module"] / "state/codex_private"
            counters = read_json(private / "session_state.json", {}).get("counters", {})
            if not final or counters.get("validation_trials") != state["repair_rounds_used"]:
                raise ValueError("Missing frozen assembly or matching persisted repair session for budget extension")
            item.update(previous_repair_limit=state["max_repair_rounds"], previous_repair_trials=state["repair_rounds_used"],
                        max_repair_rounds=max_repair_rounds)
            if repo_recovery:
                # Extend the selected attempt only. The shared batch deadline and other tasks stay fixed.
                from zerorepo.rtl_impl.codex_debug.history import tree_manifest
                accepted = tree_manifest(private / "accepted_baseline/merged")
                if not accepted or accepted != read_json(private / "session_state.json")["accepted_manifest"]:
                    raise ValueError("Accepted RTL baseline checksum mismatch")
                extra = max_repair_rounds - state["repair_rounds_used"]
                timeout = int(config["rtl_debug"].get("codex_timeout", 10800))
                if timeout > 0:
                    if timed_out_repair:
                        # Round up to whole timeout windows at the observed trial rate.
                        prior = state.get("repair_limit_history") or []
                        offset = prior[-1].get("used", prior[-1]["from"]) if prior else 0
                        rate = max(1, state["repair_rounds_used"] - offset)
                        window = state.get("native_repair_timeout") or timeout
                        item["repair_extension_seconds"] = window * ((extra + rate - 1) // rate)
                    else:
                        item["repair_extension_seconds"] = max(timeout, (extra * timeout + 29) // 30)
        if recover_native and started and not final and state.get("planner_runtime") == "codex":
            item["native_recovery"] = True
        if started and not final:
            if state["agent"] == "codex":
                try:
                    item["session_id"] = codex_session(state)
                except ValueError:
                    if not codex_bootstrap_only(state):
                        raise
                    item.update(started=False, recovery="launch_after_bootstrap")
            elif state["agent"] == "zerorepo":
                if not (root / "workspace/plan").is_dir():
                    raise ValueError(f"ZeroRepo checkpoint missing: {root}")
            elif state["agent"] == "claude_code":
                session = state.get("session_id")
                if not session:
                    for line in (root / "logs/stdout.log").read_text().splitlines():
                        try:
                            session = json.loads(line).get("session_id") or session
                        except ValueError:
                            pass
                if not session:
                    raise ValueError(f"Claude Code session missing: {root}; refusing to regenerate the sample")
                item["session_id"] = session
            elif not agent_options(config, state["agent"]).get("resume_command"):
                raise ValueError(f"Custom agent {state['agent']} needs an explicit resume_command; refusing to regenerate the sample")
        plan.append(item)
    return plan


def plan_repair_model(plan, states, config, model):
    """Switch only the debugger for a verified frozen repository before its first validation."""
    from urllib.parse import urlsplit
    from zerorepo.rtl_impl.module_planner.workflow import ready_snapshot
    from .native_module_repair import matching_evaluation
    from .rtl_temporal_checks import required_obligations_fingerprint

    if (urlsplit(config["llm"].get("base_url") or "").hostname != "api.deepseek.com"
            or config.get("rtl_debug", {}).get("backend") != "codex"
            or not config["rtl_debug"].get("enabled")):
        raise ValueError("Repair model switching requires the DeepSeek Codex debugger")
    by_id = {s["run_id"]: s for s in states}
    for item in plan:
        state = by_id[item["run_id"]]
        if model == state.get("repair_model", state["model"]):
            continue
        if (item["phase"] != "final_verification" or state.get("phase") != "repair"
                or state.get("planner_runtime") != "codex" or state.get("rtl_flow") != "repo"
                or state.get("benchmark") != "rtl_dataset" or state["agent"] != "zerorepo"):
            raise ValueError("Switch the model only for interrupted repository repair")
        root = Path(state["directory"])
        workspace = root / "workspace"
        private = workspace / "debug/system" / state["top_module"] / "state/codex_private"
        counters = read_json(private / "session_state.json", {}).get("counters", {})
        if (counters.get("validation_trials") or counters.get("static_rejections") or counters.get("accepted_actions")
                or state.get("repair_rounds_used") or (root / "verification/native_repair.json").exists()):
            raise ValueError("Cannot switch models after repair trials or an accepted patch")
        fingerprint = state["initial_rtl_fingerprint"]
        seed = ready_snapshot(workspace, allow_degraded=True)
        accepted = private / "accepted_baseline/merged"
        if (not seed or tree_fingerprint(seed) != fingerprint or not accepted.is_dir()
                or tree_fingerprint(accepted) != fingerprint):
            raise ValueError("Cannot switch models without the unchanged accepted baseline")
        handoff = read_json(workspace / "generate/metadata/assembly_handoff.json")
        checks = None if state.get("native_method") else required_obligations_fingerprint(handoff)
        if not matching_evaluation(Path(state["initial_evaluation_file"]).parent, fingerprint, checks):
            raise ValueError("Pre-repair verification does not match the frozen RTL")
        item.update(repair_model=model, previous_repair_model=state.get("repair_model", state["model"]),
                    previous_repair_counters=counters, baseline=fingerprint)


def continue_batch(args, batch: Path) -> int:
    from .runner import batch_states, controller_lock, schedule, skip_passed_module_attempts, write_summary
    from zerorepo.rtl_impl.planning_version import MODULE_FLOW_VERSION, require_batch_version
    upgrade_requested = getattr(args, "upgrade_planner", False)
    saved_manifest = read_json(batch / "manifest.json")
    if saved_manifest.get("planner_runtime") == "codex" and upgrade_requested:
        raise ValueError("Native planner checkpoints cannot use legacy planner upgrades")
    if not upgrade_requested or (saved_manifest.get("rtl_flow") == "module"
                                 and saved_manifest.get("rtl_flow_version") != MODULE_FLOW_VERSION):
        require_batch_version(saved_manifest)
    with controller_lock(batch):
        manifest, states = batch_states(batch)
        for state in states:
            if state["agent"] == "zerorepo" and state.get("planner_runtime", "legacy") != manifest.get("planner_runtime", "legacy"):
                raise ValueError("Attempt planner runtime differs from its frozen batch")
            expected = manifest.get("rtl_flow", "repo") if state["agent"] == "zerorepo" else "native"
            if state.get("rtl_flow", "repo" if state["agent"] == "zerorepo" else "native") != expected:
                raise ValueError("Attempt RTL flow differs from its batch; start a new batch for a different flow")
        controller = read_json(batch / "controller.json", {})
        if controller.get("status") == "running" and is_alive(controller.get("identity")):
            raise ValueError("Batch scheduler is still running; monitor it with watch")
        for state in states:
            if any(is_alive(identity) for identity in (state.get("worker_identity"), state.get("agent_identity"),
                                                       *state.get("descendants", []))):
                raise ValueError("Batch still has live experiment processes; wait for shutdown before resume")
        if upgrade_requested or manifest.get("planner_upgrade"):
            from .planner_upgrade import activate_upgrade, frozen_configuration, upgrade_plan
            config, credentials = frozen_configuration(args, manifest)
            if upgrade_requested and not manifest.get("planner_upgrade"):
                policy = config.get("rtl_module_planner", {}).get("execution_policy")
                plan = upgrade_plan(manifest, states, args.run_ids, execution_policy=policy)
                if args.dry_run:
                    print(json.dumps({"batch": manifest["batch_id"], "max_active_runs": manifest["max_active_runs"],
                                      "runs": [{k: v for k, v in item.items() if k != "checkpoint"}
                                               for item in plan]}, ensure_ascii=False, indent=2))
                    return 0
                if not plan:
                    return 0
                activate_upgrade(batch, manifest, states, plan)
                return schedule(batch, credentials, lock_held=True, run_ids={item['run_id'] for item in plan})
        else:
            config = load_config((args.config or Path(manifest["config_source"])).resolve())
            if config_fingerprint(config) != manifest["config_fingerprint"]:
                raise ValueError("Batch resume requires the same model and experiment configuration; only credentials may change")
            _, credentials = protect_config(config)
        recover_native = getattr(args, "recover_native", False)
        max_repair_rounds = getattr(args, "max_repair_rounds", None)
        plan = continuation_plan(batch, manifest, states, config, args.run_ids, recover_native=recover_native,
                                 max_repair_rounds=max_repair_rounds)
        if getattr(args, "repair_model", None):
            plan_repair_model(plan, states, config, args.repair_model)
        if getattr(args, "recover_stage5_singles", False):
            for item in plan:
                if item.get("native_recovery"):
                    item["stage5_single_recovery"] = True
        if args.dry_run:
            print(json.dumps({"batch": manifest["batch_id"], "mode": "continue_batch", "runs": plan,
                              "rtl_flow": manifest.get("rtl_flow", "repo"), "rtl_flow_version": manifest.get("rtl_flow_version", "repo"),
                              "task_order": manifest.get("task_order"), "max_active_runs": manifest.get("max_active_runs"),
                              "preserve_finished_results": not (recover_native or max_repair_rounds),
                              "preserve_attempts_and_budgets": not (recover_native or max_repair_rounds),
                              **({"recover_native": True} if recover_native else {})}, ensure_ascii=False, indent=2))
            return 0
        if manifest.get('module_attempt_limit'):
            skip_passed_module_attempts(batch, states)
            if not plan:
                write_summary(batch)
        if not plan:
            print("No unfinished experiments to resume. Finished results, including failures, are unchanged.")
            return 0
        queue_continuation(batch, states, plan, recover_native=recover_native)
        return schedule(batch, credentials, lock_held=True, run_ids={item["run_id"] for item in plan})


def queue_continuation(batch, states, plan, *, recover_native=False):
    """Queue a validated continuation for the scheduler without creating a second controller."""
    from .runner import event

    # Validate the entire plan before changing any record. No new attempts,
    # descriptor rewrites, baseline recompilation or automatic retries.
    by_id = {s["run_id"]: s for s in states}
    for item in plan:
        state = read_json(Path(item["directory"]) / "experiment.json")
        old = by_id[item["run_id"]]
        if "max_repair_rounds" in item and (
                state.get("execution_status") != "completed" or state.get("evaluation_status") != "fail"
                or state.get("repair_rounds_used") != item["previous_repair_trials"]
                or state.get("max_repair_rounds") != item["previous_repair_limit"]
                or state.get("run_id") != item["run_id"]
                or any(is_alive(state.get(k)) for k in ("worker_identity", "agent_identity"))):
            raise ValueError("Repair budget or attempt status changed since extension was planned")
        if item.get("native_recovery") and old.get("evaluation_status") == "generation_incomplete":
            if (state.get("run_id") != item["run_id"] or state.get("execution_status") != "error"
                    or state.get("evaluation_status") != "generation_incomplete"
                    or any(is_alive(state.get(k)) for k in ("worker_identity", "agent_identity"))):
                raise ValueError("Recovery requires the same stopped generation attempt")
        if state.get("started_at"):
            elapsed = state.get("duration_seconds")
            if elapsed is None:
                elapsed = state.get("elapsed_before_resume", 0) + max(0, (state.get("heartbeat_at") or state["started_at"])
                                                                   - state.get("segment_started_at", state["started_at"]))
            state["elapsed_before_resume"] = elapsed
            state["resume_count"] = state.get("resume_count", 0) + 1
        state.update(execution_status="queued", reason="", resume_phase=item["phase"],
                     in_place_resume=item["started"], continuation_session_id=item["session_id"],
                     continued_at=time.time())
        if item.get("native_recovery"):
            state["native_recovery"] = True
            if state.get("evaluation_status") == "generation_incomplete":
                from .native_comparison import source_digest
                state.update(evaluation_status="not_run", recovery_source_digest=source_digest())
                state.pop("duration_seconds", None)
                state.pop("native_metrics", None)
            state.setdefault("native_recovery_history", []).append({
                "execution_status": old["execution_status"], "reason": old.get("reason", ""),
                "continued_at": state["continued_at"],
            })
            state.pop("failure_phase", None)
            state.pop("stop_reason", None)
        if item.get("stage5_single_recovery"):
            state["stage5_single_recovery"] = True
        if old.get("planner_runtime") == "codex" and item["phase"] == "final_verification" and recover_native:
            state.update(evaluation_status="not_run")
        if "repair_model" in item:
            state["repair_model"] = item["repair_model"]
            state.setdefault("repair_model_history", []).append({
                "from": item["previous_repair_model"], "to": item["repair_model"],
                "baseline": item["baseline"], "counters": item["previous_repair_counters"],
                "continued_at": state["continued_at"], "elapsed": state["elapsed_before_resume"]})
        if "max_repair_rounds" in item:
            if extra := item.get("repair_extension_seconds"):
                state["native_repair_timeout"] = extra
                state["repair_extension_seconds"] = state.get("repair_extension_seconds", 0) + extra
            state.setdefault("repair_limit_history", []).append({
                "from": item["previous_repair_limit"], "to": item["max_repair_rounds"],
                "used": item["previous_repair_trials"],
                "continued_at": state["continued_at"], "extra_seconds": item.get("repair_extension_seconds", 0)})
            state.update(max_repair_rounds=item["max_repair_rounds"],
                         native_repair_limit_override=item["max_repair_rounds"], evaluation_status="not_run")
        if state.pop("verification_environment_error", None) and old.get("planner_runtime") == "codex":
            state.update(evaluation_status="not_run")
            state.pop("failure_phase", None)
        if state.pop("model_connection_failure", None):
            for key in ("stop_reason", "failure_phase"):
                state.pop(key, None)
        for key in ("ended_at", "worker_identity", "agent_identity", "descendants"):
            state.pop(key, None)
        atomic_json(Path(item["directory"]) / "experiment.json", state)
        event(batch, "批次续跑", state, f"Continuing {old['execution_status']} in original attempt; phase={item['phase']}")
