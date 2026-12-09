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


def continuation_plan(batch: Path, manifest: dict, states: list[dict], config: dict, selected=None) -> list[dict]:
    from .module_attempts import module_key, passed_modules

    passed = passed_modules(states) if manifest.get('module_attempt_limit') else {}
    eligible = {s["run_id"]: s for s in states
                if s["execution_status"] in ACTIVE | {"interrupted", "cancelled", "queued", "blocked"}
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
            if not budget and calls.exists() and calls.read_text().strip():
                raise ValueError("Existing module verification history has no recoverable hard budget; cannot reset it on resume")
        started = bool(state.get("agent_identity") or state.get("session_id")
                       or any((root / "runtime/codex_home/sessions").rglob("*.jsonl"))
                       or (root / "logs/stdout.log").exists()
                       and (root / "logs/stdout.log").stat().st_size)
        final = state.get("phase") == "final_verification" or (root / "verification/final/rtl").is_dir()
        if state.get("repair_budget_dir"):
            from .repair_budget import stop_required
            final = final or stop_required(Path(state["repair_budget_dir"]))
        item = {"run_id": state["run_id"], "directory": str(root), "phase": "final_verification" if final else "agent",
                "started": started, "session_id": None}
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


def continue_batch(args, batch: Path) -> int:
    from .runner import batch_states, controller_lock, event, schedule, skip_passed_module_attempts, write_summary
    from zerorepo.rtl_impl.planning_version import MODULE_FLOW_VERSION, require_batch_version
    upgrade_requested = getattr(args, "upgrade_planner", False)
    saved_manifest = read_json(batch / "manifest.json")
    if not upgrade_requested or (saved_manifest.get("rtl_flow") == "module"
                                 and saved_manifest.get("rtl_flow_version") != MODULE_FLOW_VERSION):
        require_batch_version(saved_manifest)
    with controller_lock(batch):
        manifest, states = batch_states(batch)
        for state in states:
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
        plan = continuation_plan(batch, manifest, states, config, args.run_ids)
        if args.dry_run:
            print(json.dumps({"batch": manifest["batch_id"], "mode": "continue_batch", "runs": plan,
                              "rtl_flow": manifest.get("rtl_flow", "repo"), "rtl_flow_version": manifest.get("rtl_flow_version", "repo"),
                              "task_order": manifest.get("task_order"), "max_active_runs": manifest.get("max_active_runs"),
                              "preserve_finished_results": True, "preserve_attempts_and_budgets": True}, ensure_ascii=False, indent=2))
            return 0
        if manifest.get('module_attempt_limit'):
            skip_passed_module_attempts(batch, states)
            if not plan:
                write_summary(batch)
        if not plan:
            print("No unfinished experiments to resume. Finished results, including failures, are unchanged.")
            return 0
        # Validate the entire plan before changing any record. No new attempts,
        # descriptor rewrites, baseline recompilation or automatic retries.
        by_id = {s["run_id"]: s for s in states}
        for item in plan:
            state = read_json(Path(item["directory"]) / "experiment.json")
            old = by_id[item["run_id"]]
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
            state.pop("verification_environment_error", None)
            if state.pop("model_connection_failure", None):
                for key in ("stop_reason", "failure_phase"):
                    state.pop(key, None)
            for key in ("ended_at", "worker_identity", "agent_identity", "descendants"):
                state.pop(key, None)
            atomic_json(Path(item["directory"]) / "experiment.json", state)
            event(batch, "批次续跑", state, f"Continuing {old['execution_status']} in original attempt; phase={item['phase']}")
        return schedule(batch, credentials, lock_held=True, run_ids={item["run_id"] for item in plan})
