"""Public CLI plus internal worker/verifier subprocess entrypoints."""
from __future__ import annotations

import argparse
from copy import deepcopy
import json
import math
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time
import uuid

from zerorepo.config.paths import chipverilog_root, realbench_root
from .adapters import prepare
from .common import ACTIVE, ROOT, config_fingerprint, is_alive, protect_config, read_json, redact, slug, atomic_json
from .config import BUILTINS, discover_tasks, load_config, module_config, preflight, python_binary
from .module_attempts import CHIPVERILOG_MAX_ATTEMPTS, MAX_ATTEMPTS, module_results
from .runner import batch_states, controller_lock, create_batch, event, make_attempt, schedule, worker, write_summary
from .resuming import resume_source, validate_resume_config
from .verification import verify


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description="按模型和 Agent 组织、运行和监测 RTL 批量实验")
    sub = cli.add_subparsers(dest="action", required=True, metavar="{list,run,status,watch,retry,resume,wave}")
    listing = sub.add_parser("list", help="列出任务和 Agent")
    listing.add_argument("--dataset", type=Path)
    listing.add_argument("--benchmark", choices=("rtl_dataset", "realbench", "chipverilog"), default="rtl_dataset")
    listing.add_argument("--config", type=Path)
    run = sub.add_parser("run", help="创建并执行新批次")
    run.add_argument("--tasks", nargs="+", help="任务名或 all；仓库消融默认使用五项系统任务；RealBench 支持 module:<模块名>")
    run.add_argument("--agents", nargs="+")
    run.add_argument("--ablation", choices=("repo", "native-v2"), help="旧版四组消融或原生三组等时对照")
    run.add_argument("--repeats", type=int, help="仓库消融最多尝试 2 次，首个终验通过后结束；模块实验默认最多 5 次；普通系统实验默认 1 次")
    run.add_argument("--round-robin", action="store_true",
                     help="RealBench 按模块顺序逐轮填充并发位置，每轮完成后才启动下一轮，跳过已通过项")
    run.add_argument("--concurrency-per-task", type=int, default=1, choices=range(1, 6),
                     help="同一任务的并发上限；模块级实验中，同一 Agent 的多次尝试串行")
    run.add_argument("--dataset", type=Path)
    run.add_argument("--benchmark", choices=("rtl_dataset", "realbench", "chipverilog"), default="rtl_dataset")
    run.add_argument("--rtl-flow", choices=("repo", "module"),
                     help="RealBench 的 ZeroRepo 任务默认走 module，固定接口并使用 adaptive_v2。其他任务默认走 repo")
    run.add_argument("--max-active-runs", type=int, help="全批次并发上限；RealBench 默认 5，原系统任务默认不限")
    run.add_argument("--config", type=Path, default=ROOT / "configs/zerorepo_config.yaml")
    run.add_argument("--output-root", type=Path, default=ROOT / "rtl_experiments")
    run.add_argument("--poll-interval", type=float, default=5)
    run.add_argument("--stall-seconds", type=float, default=1800)
    run.add_argument("--timeout-seconds", "--timeout", type=float, default=None, help="整次实验硬时限，默认不设置")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--json", action="store_true", help="dry-run 输出 JSON")
    wave = sub.add_parser("wave", help="只读查询本轮验证波形")
    wave.add_argument("--check-dir", type=Path, required=True)
    wave.add_argument("--mode", choices=("signals", "probe", "first-divergence"), required=True)
    wave.add_argument("--signals", nargs="+", default=[])
    wave.add_argument("--time-range", nargs=2, type=int)
    wave.add_argument("--pattern", default="")
    wave.add_argument("--limit", type=int, default=100)
    for action in ("status", "watch", "retry", "resume"):
        command = sub.add_parser(action, help={"status": "查看批次状态和结果", "watch": "持续监测批次", "retry": "显式重做实验，创建新 attempt", "resume": "按原顺序继续未完成项，保留已结束结果、attempt 和预算"}[action])
        command.add_argument("--batch", required=True, help="批次 ID 或 _batches 下的批次目录")
        command.add_argument("--output-root", type=Path, default=ROOT / "rtl_experiments")
        if action in {"retry", "resume"}:
            command.add_argument("--run-ids", nargs="+", help="resume 默认仅继续未完成项；retry 默认重做所有未通过项")
            command.add_argument("--config", type=Path, help="默认重读原 YAML；批次继续和 retry 须保持配置一致，resume --checkpoint 可调整生成/请求预算")
            if action == "resume":
                command.add_argument("--parallel-ablation", action="store_true", help="并行调度 --run-ids 选中的仓库消融任务，组内重试仍按顺序")
                command.add_argument("--checkpoint", action="store_true", help="显式使用旧 ZeroRepo 检查点复制模式，在新 attempt 中继续")
                command.add_argument("--upgrade-planner", action="store_true", help="在原 attempt 和预算内升级受支持的 ZeroRepo 批次，包括仓库消融的片段兜底升级")
                command.add_argument("--recover-native", action="store_true", help="在原 attempt 接续失败的原生模块实验或启用功能修复的仓库实验")
                command.add_argument("--repair-model", choices=("deepseek-v4-pro", "deepseek-flash"),
                                     help="配合 --recover-native，仅切换已组装仓库的修复模型，保留原生成结果和预算")
                command.add_argument("--recover-stage5-singles", action="store_true", help="为已耗尽预算的必需片段各补一次单块派发，配合 --recover-native 使用")
                command.add_argument("--max-repair-rounds", type=int, metavar="TOTAL",
                                     help="配合单个 --run-ids，提高耗尽预算的原生任务累计修复上限。模块最多 30 轮，仓库级按新增轮数同步延长时间预算")
                command.add_argument("--no-ours-timeout", action="store_true", help="取消仓库消融中 ours_full 的整次实验限时，继续可恢复的超时 attempt")
                command.add_argument("--replay-debug", action="store_true", help="从调试前最后一份含目标模块的 RTL 创建独立批次，仅重跑调试和复验")
                command.add_argument("--dry-run", action="store_true", help="仅检查续跑来源和配置，展示计划；不复制工件或调用模型")
        else:
            command.add_argument("--json", action="store_true")
        if action == "watch":
            command.add_argument("--interval", type=float, default=5)
    internal = sub.add_parser("_worker", help=argparse.SUPPRESS)
    internal.add_argument("state", type=Path)
    internal = sub.add_parser("_verify", help=argparse.SUPPRESS)
    internal.add_argument("descriptor", type=Path)
    internal.add_argument("rtl", type=Path)
    internal.add_argument("output", type=Path)
    internal = sub.add_parser("_ablation_repair", help=argparse.SUPPRESS)
    internal.add_argument("state", type=Path)
    internal = sub.add_parser("_native_module_repair", help=argparse.SUPPRESS)
    internal.add_argument("state", type=Path)
    sub._choices_actions = [choice for choice in sub._choices_actions if not choice.dest.startswith("_")]
    return cli


def batch_path(value: str, output: Path) -> Path:
    candidate = Path(value).expanduser()
    if (candidate / "manifest.json").is_file():
        return candidate.resolve()
    if Path(value).name != value or value in {".", ".."}:
        raise ValueError("--batch must be a batch ID or an existing batch directory")
    return output.resolve() / "_batches" / value


def positive(value: float | None, name: str) -> None:
    if value is not None and (not math.isfinite(value) or value <= 0):
        raise ValueError(f"{name} must be positive and finite")


def _sample_progress(metrics: dict | None) -> str:
    if not metrics or metrics.get("total_samples_mismatch") is None:
        return ""
    samples = metrics.get("samples")
    first = metrics.get("first_fail_time")
    return (f" 错误采样={metrics['total_samples_mismatch']}" + (f"/{samples}" if samples is not None else "")
            + (f" 首错={first}" if first is not None else ""))


def _repair_progress(session: dict) -> dict:
    counters = session.get("counters", {})
    accepted = session.get("accepted_sim") or {}
    verification = session.get("accepted_verification") or {}
    last = session.get("last_validation") or {}
    # A trial can improve the score before the agent accepts or rolls it back.
    progress = {
        "stage": "repair",
        "repair_rounds_used": counters.get("validation_trials", 0),
        "diagnostic_calls": counters.get("readonly_calls", 0),
        "mismatch_count": accepted.get("mismatch_count") if verification.get("metrics_available", True) else None,
    }
    if counters.get("static_rejections"):
        progress["static_rejections"] = counters["static_rejections"]
    if verification.get("metrics_available", True):
        progress["accepted_metrics"] = session.get("accepted_metrics") or {}
    if last.get("validation_trial") is not None or last.get("static_rejection") is not None:
        progress["last_trial_status"] = last.get("status")
        measured = last.get("sim_completed") and last.get("metrics_available", True)
        progress["last_trial_mismatch_count"] = last.get("mismatch_count") if measured else None
        if measured:
            progress["trial_metrics"] = last.get("metrics") or {}
    return progress


def _active_planning_task(plan: Path) -> dict:
    # A restarted worker can leave an older attempt marked running.
    records = (read_json(path, {}) for path in (plan / "state/native/attempts").glob("*/attempt.json"))
    latest = max(records, key=lambda row: row.get("started_at", 0), default={})
    if latest.get("status") == "running" and latest.get("keys"):
        key = latest["keys"][0]
        operation = key.partition("/")[0]
        if operation == "repository_recovery":
            return {"stage": "stage5", "planning_task": key}
        # Module-context runs use an atomic module generation operation rather
        # than the legacy ``stage5/...`` fragment key.  Treat its live attempt
        # as Stage 5 so the terminal status reflects the actual worker phase.
        if operation == "module-generation" or key.startswith("module-generation-"):
            return {"stage": "stage5", "planning_task": key}
        if operation in {"interface_revision", "endpoint_repair"}:
            return {"stage": "stage4", "planning_task": operation + "/" + key.rsplit("/", 1)[-1]}
        stage = "stage2" if operation == "initial_architecture" else operation.partition("_")[0]
        if stage in {"stage1", "stage2", "stage3", "stage4"}:
            return {"stage": stage, "planning_task": key}
    return {}


def _planning_progress(plan: Path) -> dict:
    if (plan / "stage3/interfaces.json").is_file():
        return {"stage": "stage4"}
    if (plan / "stage2/architecture.json").is_file():
        return {"stage": "stage3"}
    if (plan / "stage1/responsibility_graph.json").is_file():
        return {"stage": "stage2"}
    if (plan / "sources/index.json").is_file():
        return {"stage": "stage1"}
    return {}


def _module_atomic_progress(workspace: Path, plan: dict, planning_task: str = "") -> dict:
    """Summarize module-granularity generation without using fragment counters."""
    modules = list(plan.get("module_order", []))
    metadata = workspace / "generate/metadata/modules"
    reports = {}
    history_size = 0
    for module in modules:
        rows = []
        for path in sorted((metadata / module).glob("attempt_*.json")):
            row = read_json(path, {})
            if row:
                rows.append(row)
        history_size += len(rows)
        if rows:
            reports[module] = rows[-1]
    accepted_modules = [module for module, row in reports.items() if row.get("status") == "pass"]
    current_module = ""
    if planning_task.startswith("module-generation-"):
        current_module = planning_task.removeprefix("module-generation-").rsplit("-", 1)[0]
    best = next((reports[module].get("code_fingerprint", "")[:8]
                 for module in accepted_modules if reports[module].get("code_fingerprint")), "-")
    return {
        "stage": "stage5", "modules": len(modules),
        "completed_modules": len(accepted_modules), "module": current_module,
        "granularity": "module", "history_size": history_size, "best": best,
        "revisions": 0, "pending": 0,
        "accepted": len(accepted_modules), "total": len(modules),
    }


def _stage_text(progress: dict) -> str:
    stage = progress.get("stage")
    if not stage:
        return ""
    labels = {"stage1": "规格分析", "stage2": "架构规划", "stage3": "骨架规划",
              "stage4": "计划冻结", "stage5": "代码生成", "stage6": "组装验收"}
    planning_task = progress.get("planning_task", "")
    if stage == "stage5" and planning_task.startswith("module-generation-"):
        return f" stage5(代码生成) {planning_task}"
    operation, _, target = planning_task.partition("/")
    if operation == "stage3_boundary":
        labels["stage3"] = "接口规划"
    elif operation == "stage3_integration":
        labels["stage3"] = "集成规划"
    elif operation == "initial_architecture":
        labels["stage2"] = "初始架构规划"
    elif operation in {"interface_revision", "endpoint_repair"}:
        labels["stage4"] = "接口联合修订"
    elif operation == "publish_plan":
        labels["stage4"] = "计划已生成，正在同步知识图谱"
    elif operation == "repository_recovery":
        labels["stage5"] = "整仓联合恢复"
    if stage not in labels:
        return f" {stage}"
    return f" {stage}({labels[stage]})" + (f" {target}" if target else "")


def native_module_progress(state: dict) -> dict:
    if state.get("planner_runtime") != "codex" or state.get("rtl_flow") not in {"module", "repo"}:
        return {}
    workspace = Path(state["directory"]) / "workspace"
    metadata = workspace / "generate/metadata"
    handoff = read_json(metadata / "assembly_handoff.json", {})
    if handoff.get("status") in {"ready", "degraded"}:
        handoff_progress = {"degraded_assembly": True} if handoff["status"] == "degraded" else {}
        if state.get("phase") in {"initial_verification", "repair"}:
            if state["phase"] == "repair":
                private = workspace / "debug/system" / (state.get("top_module") or state["task"]) / "state/codex_private"
                session = read_json(private / "session_state.json", {})
                return {**handoff_progress, **_repair_progress(session)}
            return {**handoff_progress, "stage": state["phase"]}
        verifying = state.get("phase") == "final_verification" or state.get("evaluation_status") != "not_run"
        return {**handoff_progress, "stage": "verification" if verifying else "rtl_ready"}
    if state.get("execution_status") in ACTIVE:
        if active := _active_planning_task(workspace / "plan"):
            if active.get("stage") == "stage5" and active.get("planning_task", "").startswith("module-generation-"):
                gate = read_json(workspace / "plan/stage4/planning_gate_report.json", {})
                plan = read_json(workspace / "plan/revisions" / gate.get("plan_revision", "") / "plan.json", {})
                return {**active, **_module_atomic_progress(workspace, plan, active["planning_task"])}
            return active
        # The immutable revision is written before publication. An older gate
        # can still show the previous failure while Neo4j is synchronizing.
        plan_dir = workspace / "plan"
        gate_path = plan_dir / "stage4/planning_gate_report.json"
        current = plan_dir / "state/native/kg/current.json"
        if current.is_file() and (not gate_path.exists() or current.stat().st_mtime_ns > gate_path.stat().st_mtime_ns):
            revision = read_json(current, {}).get("revision", "")
            if (isinstance(revision, str) and len(revision) == 64 and revision.isalnum()
                    and (plan_dir / "revisions" / revision / "plan.json").is_file()
                    and read_json(gate_path, {}).get("plan_revision") != revision):
                return {"stage": "stage4", "planning_task": "publish_plan"}
    adaptive_progress = {}
    method = state.get("native_method")
    if not method and state.get("rtl_flow") == "repo":
        method = read_json(workspace / "plan/state/native/policy.json", {}).get("method")
    if method:
        gate = read_json(workspace / "plan/stage4/planning_gate_report.json", {})
        plan = read_json(workspace / "plan/revisions" / gate.get("plan_revision","") / "plan.json", {})
        indices = plan.get("indices", {})
        granularity = plan.get("policy", {}).get("generation", {}).get("granularity")
        if granularity == "module":
            return _module_atomic_progress(workspace, plan)
        if indices:
            rows_by_module = {m:read_json(metadata / "fragments" / f"{m}.json", {}) for m in indices}
            completed = {m:sum(v.get("status") == "accepted" for v in rows.values()) for m,rows in rows_by_module.items()}
            native = workspace / "plan/state/native"
            current = read_json(native / "progress.json", {})
            adaptive_progress = {"stage":"stage5", "total":sum(map(len,indices.values())), "accepted":sum(completed.values()),
                                 "modules":len(indices), "completed_modules":sum(completed[m]==len(indices[m]) for m in indices),
                                 "revisions":len(list((native / "revisions").glob("*.json"))), **current}
            if state["rtl_flow"] == "repo":
                return adaptive_progress
        if method == "direct" and state.get("execution_status") in ACTIVE:
            return {"stage":"direct"}
    rows = read_json(metadata / "fragments" / f"{state['task']}.json", {})
    if rows:
        accepted = sum(row.get("status") == "accepted" for row in rows.values())
        failures = [row["dispatch_failure"] for row in rows.values() if row.get("dispatch_failure")]
        def dispatch_time(failure):
            if "started_at" in failure:
                return failure["started_at"]
            record = workspace / "plan/state/native/attempts" / failure["attempt_id"] / "attempt.json"
            return read_json(record, {}).get("started_at", 0)

        blocked = [block for block, row in rows.items() if row.get("budget_exhausted")]
        unconfirmed = [block for block, row in rows.items() if row.get("status") == "structure_unconfirmed"]
        total = adaptive_progress.get("total", len(rows))
        return {**adaptive_progress, "stage": "stage6" if accepted == total else "stage5", "accepted": accepted, "total": total,
                **({"last_dispatch_failure": max(failures, key=dispatch_time)} if failures else {}),
                **({"structure_unconfirmed": unconfirmed} if unconfirmed else {}),
                **({"budget_blocked": blocked} if blocked else {})}
    if adaptive_progress:
        return adaptive_progress
    if state.get("rtl_flow") == "repo" and any((metadata / "fragments").glob("*.json")):
        return {"stage": "stage5"}
    gate = read_json(workspace / "plan/stage4/planning_gate_report.json", {})
    if gate:
        failed_stage = gate.get("failed_stage") or str(next(iter(gate.get("issues", [])), "")).split(" ", 1)[0]
        if failed_stage.split("/", 1)[0] in {"stage1", "stage2", "stage3"}:
            return {"stage": failed_stage.split("/", 1)[0]}
        return {"stage": "stage4"}
    return _planning_progress(workspace / "plan")


def show_status(batch: Path, as_json: bool) -> tuple[dict, list[dict]]:
    from zerorepo.rtl_impl.planning_version import MODULE_FLOW_VERSION, PLANNING_VERSION

    manifest, states = batch_states(batch)
    for state in states:
        if progress := native_module_progress(state):
            state["native_progress"] = progress
    controller = read_json(batch / "controller.json", {})
    paused = controller.get("status") == "paused"
    limit = manifest.get('module_attempt_limit')
    results = module_results(states, limit) if limit else []
    ablation_results = []
    if manifest.get("ablation"):
        from .ablation import results as summarize_ablation
        ablation_results = summarize_ablation(states)
    # Workers survive a lost scheduler; regenerate reports from their latest
    # records so an independent watch also keeps JSON/CSV results up to date.
    if manifest.get('planning_version') == PLANNING_VERSION and (
            manifest.get('rtl_flow') != 'module' or manifest.get('rtl_flow_version') == MODULE_FLOW_VERSION):
        write_summary(batch)
    if as_json:
        report = {"batch_id": manifest["batch_id"], "runs": states}
        if manifest.get("module_method"):
            report["module_method"] = manifest["module_method"]
        if manifest.get("round_robin"):
            report["round_robin"] = True
        if paused:
            report.update(controller_status="paused", pause_reason=controller["pause_reason"])
        if limit:
            report.update(module_attempt_limit=limit, module_results=results)
        if ablation_results:
            report.update(ablation=manifest["ablation"], ablation_groups=manifest["ablation_groups"],
                          ablation_attempt_limit=manifest["ablation_attempt_limit"], ablation_results=ablation_results)
        print(json.dumps(report, ensure_ascii=False), flush=True)
    else:
        method = f" | method={manifest['module_method']}" if manifest.get("module_method") else ""
        label = "generation_model" if any(s.get("repair_model") for s in states) else "model"
        print(f"Batch: {manifest['batch_id']} | {label}={manifest['model']} | rtl-flow={manifest.get('rtl_flow', 'repo')} | planning={manifest.get('planning_version', 'legacy')}{method} | total={len(states)}", flush=True)
        if manifest.get("round_robin"):
            print("Schedule: ordered rounds", flush=True)
        if paused:
            print(f"[批次暂停] {controller['pause_reason']}", flush=True)
        for result in ablation_results:
            print(f"[消融结果] {result['group']} / {result['task']} {result['status']} "
                  f"尝试 {result['attempts_started']}/{result['attempt_limit']}", flush=True)
        for result in results:
            print(f"[模块结果] {result['task']} / {result['agent']} {result['status']} "
                  f"尝试 {result['attempts_started']}/{result['attempt_limit']} 跳过 {result['skipped_attempts']}", flush=True)
        for state in states:
            warning_names = {"controller_lost": "[调度器失联]", "stalled": "[疑似停滞]",
                             "heartbeat_only": "[进程不可见，心跳正常]",
                             "worker_heartbeat_stale": "[Worker 心跳过期]", "controller_heartbeat_stale": "[调度器心跳过期]"}
            warning = " ".join(warning_names[w] for w in state.get("warnings", []))
            alert = "[实验中断] " if state["execution_status"] in {"interrupted", "error", "timed_out"} else ""
            progress = state.get("native_progress", {})
            rounds = progress.get("repair_rounds_used", state.get("repair_rounds_used", 0))
            budget = f" repairs={rounds}/{state['max_repair_rounds']}" if state.get("max_repair_rounds") is not None else ""
            progress_text = _stage_text(progress)
            if state.get("repair_model"):
                progress_text += f" repair_model={state['repair_model']}"
            if "modules" in progress:
                progress_text += (f" 模块 {progress['completed_modules']}/{progress['modules']} "
                                  f"{progress.get('module','')} {progress.get('granularity','')} "
                                  f"候选 {progress.get('history_size',0)} 最佳 {progress.get('best','-')[:8]} "
                                  f"契约修订 {progress['revisions']} 待验 {progress.get('pending',0)}")
            if state.get("comparison_seconds"):
                from .runner import elapsed_seconds
                elapsed = elapsed_seconds(state) if state.get("started_at") and state["execution_status"] in ACTIVE else state.get("duration_seconds", 0)
                budget += f" 用时 {elapsed:.0f}/{state['comparison_seconds']:.0f}s"
                if state.get("held_out_status"):
                    budget += f" 基准 {state.get('benchmark_status')} 独立测试 {state['held_out_status']}"
            if progress.get("degraded_assembly"):
                progress_text += " 降级候选"
            if progress.get("diagnostic_calls"):
                progress_text += f" 诊断调用 {progress['diagnostic_calls']}"
            if "mismatch_count" in progress:
                count = progress["mismatch_count"]
                progress_text += f" 保留版 mismatch={count if count is not None else '暂无'}"
                progress_text += _sample_progress(progress.get("accepted_metrics"))
            if "last_trial_mismatch_count" in progress:
                trial = progress["last_trial_mismatch_count"]
                if trial is not None:
                    progress_text += f" 试修 mismatch={trial}" + _sample_progress(progress.get("trial_metrics"))
                else:
                    progress_text += f" 试修无指标({progress['last_trial_status'] or 'unknown'})"
            if progress.get("static_rejections"):
                progress_text += f" 静态驳回={progress['static_rejections']}"
            if "accepted" in progress and progress.get("granularity") != "module":
                progress_text += f" 片段 {progress['accepted']}/{progress['total']}"
            if failure := progress.get("last_dispatch_failure"):
                progress_text += f" 上次派发超时 {failure['seconds']:.0f}s，0 片段"
            if blocked := progress.get("budget_blocked"):
                progress_text += " 预算耗尽 " + ", ".join(blocked)
            if unconfirmed := progress.get("structure_unconfirmed"):
                progress_text += " 结构待确认 " + ", ".join(unconfirmed)
            print(f"{alert}{state['run_id']} attempt={state['attempt']} "
                  f"{state['execution_status']} / {state['evaluation_status']}{progress_text}{budget} "
                  f"{warning} {state.get('reason', '')}", flush=True)
            if alert or warning or state["execution_status"] == "blocked":
                print(f"  logs: {Path(state['directory']) / 'logs'}", flush=True)
        summary_path = batch / ('summary.json' if limit else 'summary.csv')
        print(f"Summary: {summary_path}", flush=True)
    return manifest, states


def dry_run(args, config, tasks, report) -> int:
    batch_id = "<batch_id>"
    frozen, credentials = protect_config(config)
    previews = []
    planner = config.get("rtl_module_planner", {})
    native_planner = planner.get("runtime") == "codex" and "zerorepo" in args.agents
    for repeat in range(1, args.repeats + 1):
        for agent in args.agents:
            for name, task in tasks.items():
                module_v2 = (agent == "zerorepo" and native_planner and args.rtl_flow == "module"
                             and planner.get("method") == "adaptive_v2")
                label = "adaptive_v2" if module_v2 else agent
                directory = args.output_root.resolve() / slug(config["llm"]["model"]) / label / batch_id / name / f"run_{repeat:03d}" / "attempt_001"
                state = {"directory": str(directory), "task": name, "agent": agent, "batch_id": batch_id,
                         "rtl_flow": args.rtl_flow if agent == "zerorepo" else "native",
                         "benchmark": task.get("benchmark", "rtl_dataset"), "task_level": task.get("task_level", "system"),
                         "top_module": task.get("top_module", ""),
                         "run_id": f"{name}--{label}--{repeat:03d}", "attempt": 1, "repeat": repeat,
                         "spec_name": f"{name}.md" if args.benchmark == "chipverilog" else Path(task["spec"]).name,
                         "verifier_name": Path(task["verifier"]).name,
                         "python": python_binary(config), "toolchain_bin": report["toolchain_bin"],
                         "agent_binary": report["agents"][agent].get("executable"),
                         "task_descriptor": str(args.output_root.resolve() / "_batches" / batch_id / "tasks" / (name + ".json"))}
                if native_planner and agent == "zerorepo":
                    state["planner_runtime"] = "codex"
                method_info = {"native_method": label, "max_repair_rounds": config["rtl_debug"]["max_trials"]} if module_v2 else {}
                state.update(method_info)
                errors = [*report["agents"][agent]["errors"], *report["tasks"][name]["errors"]]
                try:
                    launch = prepare(state, config, dry_run=True)
                    command = launch["command"]
                except (ValueError, KeyError) as exc:
                    command = []
                    errors.append(str(exc))
                previews.append({"run_id": state["run_id"], "task": name, "repeat": repeat, "rtl_flow": state["rtl_flow"], "directory": str(directory), "command": command, "errors": errors, **method_info})
    if args.task_order:
        rank = {name: i for i, name in enumerate(args.task_order)}
        if args.round_robin:
            previews.sort(key=lambda row: (row["repeat"], rank[row["task"]]))
        else:
            previews.sort(key=lambda row: rank[row["task"]])
    from zerorepo.rtl_impl.planning_version import MODULE_FLOW_VERSION, NATIVE_PLANNING_VERSION, PLANNING_VERSION
    modules = args.benchmark in {'realbench', 'chipverilog'}
    per_task_parallel = min(args.concurrency_per_task, len(args.agents)) if modules else args.concurrency_per_task
    parallel_tasks = 1 if args.task_order and not args.round_robin else len(tasks)
    result = {"planning_version": NATIVE_PLANNING_VERSION if native_planner else PLANNING_VERSION,
              "planner_runtime": "codex" if native_planner else "legacy",
              "model": config["llm"]["model"], "total": len(previews),
              "rtl_flow": args.rtl_flow,
              "rtl_flow_version": MODULE_FLOW_VERSION if args.rtl_flow == 'module' else 'repo',
              "benchmark": args.benchmark, "task_level": "module" if args.benchmark in {"realbench", "chipverilog"} else "system",
              "concurrency_per_task": args.concurrency_per_task,
              "task_order": args.task_order,
              "max_active_runs": args.max_active_runs,
              "maximum_total_concurrency": min(len(previews), parallel_tasks * per_task_parallel,
                                               args.max_active_runs or len(previews)),
              "preflight": report, "runs": previews}
    if modules:
        result.update(module_attempt_limit=args.repeats, stop_after_first_pass=True)
    if args.round_robin:
        result["round_robin"] = True
    text = json.dumps(result, ensure_ascii=False, indent=2) if args.json else (
        f"Dry run: model={result['model']} experiments={len(previews)} "
        f"concurrency-per-task={args.concurrency_per_task}\n"
        + (f"Module attempt limit: {args.repeats}; stop after first final verification pass\n" if modules else "")
        + ("Schedule: ordered rounds\n" if args.round_robin else "")
        + ("Module order: " + " -> ".join(args.task_order) + "\n" if args.task_order else "") + "\n".join(
            f"{row['run_id']}\n  output: {row['directory']}\n  command: {shlex.join(row['command'])}\n"
            + ("  BLOCKED: " + "; ".join(row["errors"]) if row["errors"] else "  READY") for row in previews))
    print(redact(text, credentials.values()))
    return 1 if any(row["errors"] for row in previews) else 0


def retry(args) -> int:
    resuming = args.action == "resume"
    batch = batch_path(args.batch, args.output_root)
    from zerorepo.rtl_impl.planning_version import require_batch_version
    require_batch_version(read_json(batch / "manifest.json"))
    with controller_lock(batch):
        manifest, states = batch_states(batch)
        if limit := manifest.get('module_attempt_limit'):
            if not resuming and not args.run_ids and all(row['status'] == 'pass' for row in module_results(states, limit)):
                print('All module and agent combinations have a verified pass.')
                return 0
            raise ValueError('This batch uses a fixed module attempt limit. Use resume to continue its remaining attempts.')
        controller = read_json(batch / "controller.json", {})
        if is_alive(controller.get("identity")) and controller.get("status") == "running":
            raise ValueError("Batch scheduler is still running; monitor it with watch")
        if any(s["execution_status"] in ACTIVE and is_alive(s.get("worker_identity")) for s in states):
            raise ValueError("Batch still has live workers; watch them until they finish before retrying")
        config_path = (args.config or Path(manifest["config_source"])).resolve()
        config = load_config(config_path)
        frozen, credentials = protect_config(config)
        if resuming:
            validate_resume_config(Path(manifest["config"]), config)
        elif config_fingerprint(config) != manifest["config_fingerprint"]:
            raise ValueError("Retry requires the same model and experiment configuration; start a new batch for changed settings")
        eligible = {s["run_id"] for s in states if s["execution_status"] != "completed" or
                    s["evaluation_status"] not in {"pass", "compile_pass"}}
        selected = set(args.run_ids) if args.run_ids else eligible
        if not selected:
            print("No failed/interrupted experiments to retry.")
            return 0
        if selected - eligible:
            raise ValueError("Unknown or already successful run IDs: " + ", ".join(sorted(selected - eligible)))
        sources = {r["run_id"]: resume_source(r) for r in manifest["runs"] if r["run_id"] in selected} if resuming else {}
        if resuming and args.dry_run:
            print(json.dumps({"batch": manifest["batch_id"], "model": manifest["model"],
                "concurrency_per_task": manifest["concurrency_per_task"],
                "max_active_runs": manifest.get("max_active_runs"), "task_order": manifest.get("task_order"),
                "runs": [{"run_id": r["run_id"], "resume_from": sources[r["run_id"]]["directory"],
                          "spec": sources[r["run_id"]]["spec"], "next_attempt": len(r["attempts"])+1}
                         for r in manifest["runs"] if r["run_id"] in selected],
                "config_source": str(config_path), "config_fingerprint": config_fingerprint(config),
                "preflight": "Dependencies will be checked before actual resume; no models were called."}, ensure_ascii=False, indent=2))
            return 0
        tasks = {}
        preflight_config = deepcopy(config)
        for record in manifest["runs"]:
            if record["run_id"] not in selected:
                continue
            desc = read_json(Path(record["task_descriptor"]))
            name = record["task"]
            tasks[name] = {**desc, "name": name, "directory": desc["snapshot"], "verifier": desc["verifier"],
                           "spec": str(Path(desc["snapshot"]) / record["spec_name"])}
            preflight_config.setdefault("experiments", {}).setdefault("tasks", {}).setdefault(name, {})["reference_dir"] = desc.get("reference_dir")
        agents = list(dict.fromkeys(s["agent"] for s in states if s["run_id"] in selected))
        report = preflight(module_config(preflight_config) if manifest.get("module_method") else preflight_config, tasks, agents)
        for record in manifest["runs"]:
            if record["run_id"] not in selected or tasks[record["task"]].get("benchmark") != "realbench":
                continue
            from .realbench import calibrate
            desc = {**tasks[record["task"]], "toolchain_bin": report["toolchain_bin"]}
            if not report["tasks"][record["task"]]["errors"]:
                try:
                    desc["calibration"] = calibrate(desc, Path(manifest["output_root"]) / "_calibrations/realbench")
                except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                    desc["calibration"] = {"status": "tool_error", "message": str(exc)}
                if desc["calibration"]["status"] != "pass":
                    report["tasks"][record["task"]]["errors"].append("RealBench baseline blocked: " + desc["calibration"].get("message", ""))
            descriptor_path = batch / "tasks" / (record["run_id"] + "_" + uuid.uuid4().hex + ".json")
            atomic_json(descriptor_path, desc)
            record["task_descriptor"] = str(descriptor_path)
        import yaml
        # Resume has a separate frozen configuration. Never rewrite the original
        # batch settings or make historical attempts appear to use new budgets.
        config_file = batch / ("config_resume_" + uuid.uuid4().hex + ".yaml" if resuming else "config.yaml")
        config_file.write_text(yaml.safe_dump(frozen, allow_unicode=True), encoding="utf-8")
        for record in manifest["runs"]:
            if record["run_id"] in selected:
                make_attempt(batch, manifest, record, config, report,
                             resume_from=sources.get(record["run_id"]), config_file=config_file)
                atomic_json(batch / "manifest.json", manifest)
                if resuming:
                    state = read_json(Path(record["directory"]) / "experiment.json")
                    event(batch, "resumed", state, "Checkpoint continuation from " + state["resume_from"])
        manifest["preflight"] = report
        atomic_json(batch / "manifest.json", manifest)
        return schedule(batch, credentials, lock_held=True)


def main(argv=None) -> int:
    cli = parser()
    args = cli.parse_args(argv)
    if args.action in {"list", "run"}:
        args.dataset = args.dataset or (realbench_root() if args.benchmark == "realbench" else
                                        chipverilog_root() if args.benchmark == "chipverilog" else ROOT / "rtl_dataset")
        if args.action == "run" and args.max_active_runs is None and args.benchmark in {"realbench", "chipverilog"}:
            args.max_active_runs = 5
    secrets = []
    try:
        if args.action == "wave":
            from .wave import query
            if args.limit < 1 or args.limit > 1000:
                raise ValueError("--limit must be between 1 and 1000")
            answer = query(args.check_dir.resolve(), args.mode, args.signals, args.time_range, args.pattern, args.limit)
            print(json.dumps(answer, ensure_ascii=False))
            return 0 if answer.get("status") not in {"missing_vcd", "missing_rtl", "error", "signal_not_found", "too_many_signals"} else 1
        if args.action == "_worker":
            return worker(args.state.resolve())
        if args.action == "_ablation_repair":
            from .ablation import repair
            return repair(args.state.resolve())
        if args.action == "_native_module_repair":
            from .native_module_repair import repair
            return repair(args.state.resolve())
        if args.action == "_verify":
            output, rtl, descriptor = args.output.resolve(), args.rtl.resolve(), args.descriptor.resolve()
            output.mkdir(parents=True, exist_ok=True)
            os.chdir(output)
            result = verify(descriptor, rtl, output)
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result["status"] == "pass" else 1
        if args.action == "list":
            available = discover_tasks(args.dataset.resolve(), args.benchmark)
            for name, task in available.items():
                print(f"{name}: {task['spec']}")
            if args.benchmark == "realbench":
                from .realbench import task_groups
                for name, members in task_groups(available).items():
                    print(f"Group {name} ({len(members)} modules, sequential): " + " -> ".join(members))
                print("Use --tasks module:<name> to select only the named module, including a system top.")
            agents = list(BUILTINS)
            if args.config:
                agents.extend(name for name in load_config(args.config).get("experiments", {}).get("agents", {}) if name not in agents)
            print("Agents: " + ", ".join(agents))
            return 0
        if args.action == "run":
            if args.rtl_flow is None:
                use_module = args.benchmark in {"realbench", "chipverilog"} and "zerorepo" in (args.agents or ["zerorepo"])
                args.rtl_flow = "module" if use_module else "repo"
            if args.ablation == "native-v2":
                if (args.benchmark != "rtl_dataset" or args.rtl_flow != "repo" or args.agents
                        or args.round_robin or args.concurrency_per_task != 1):
                    cli.error("native-v2 requires native repository tasks and one slot per task")
                args.tasks = args.tasks or ["sdc_controller", "e203_ifu"]
                args.timeout_seconds = args.timeout_seconds if args.timeout_seconds is not None else 28800
                args.max_active_runs = args.max_active_runs if args.max_active_runs is not None else 2
            elif args.ablation:
                from .ablation import configure
                configure(args)
            elif not args.tasks:
                cli.error("run requires --tasks unless --ablation repo is selected")
            args.agents = args.agents or ["zerorepo"]
            if args.round_robin and args.benchmark != "realbench":
                raise ValueError("--round-robin requires --benchmark realbench")
            if args.repeats is None:
                args.repeats = (MAX_ATTEMPTS if args.benchmark == 'realbench' else
                                CHIPVERILOG_MAX_ATTEMPTS if args.benchmark == 'chipverilog' else 1)
            if args.repeats < 1:
                raise ValueError("--repeats must be >= 1")
            if args.benchmark == 'realbench' and args.repeats > MAX_ATTEMPTS:
                raise ValueError(f'--repeats must be <= {MAX_ATTEMPTS} for RealBench module experiments')
            if args.benchmark == 'chipverilog' and args.repeats > CHIPVERILOG_MAX_ATTEMPTS:
                raise ValueError(f'--repeats must be <= {CHIPVERILOG_MAX_ATTEMPTS} for ChipVerilog tasks')
            if args.max_active_runs is not None and args.max_active_runs < 1:
                raise ValueError("--max-active-runs must be >= 1")
            for value, name in ((args.poll_interval, "--poll-interval"), (args.stall_seconds, "--stall-seconds"),
                                (args.timeout_seconds, "--timeout-seconds")):
                positive(value, name)
            args.agents = list(dict.fromkeys(args.agents))
            available = discover_tasks(args.dataset.resolve(), args.benchmark)
            args.task_order = None
            if args.benchmark == "realbench":
                from .realbench import select_tasks
                tasks, args.task_order = select_tasks(available, args.tasks)
                if args.round_robin and args.task_order is None:
                    args.task_order = list(tasks)
            else:
                if "all" in args.tasks and args.tasks != ["all"]:
                    raise ValueError("Use --tasks all by itself")
                unknown = set(args.tasks) - available.keys() - {"all"}
                if unknown:
                    raise ValueError("Unknown tasks: " + ", ".join(sorted(unknown)))
                tasks = available if args.tasks == ["all"] else {name: available[name] for name in dict.fromkeys(args.tasks)}
            if not tasks:
                raise ValueError("No tasks discovered")
            if args.rtl_flow == "module" and args.benchmark not in {"realbench", "chipverilog"}:
                raise ValueError("--rtl-flow module requires --benchmark realbench or chipverilog")
            config = load_config(args.config.resolve())
            _, credentials = protect_config(config)
            secrets = list(credentials.values())
            if args.ablation == "native-v2":
                from .native_comparison import configure, schedule_rows
                configure(config)
                report = preflight(config, tasks, args.agents)
                if args.dry_run:
                    print(json.dumps({"methods": list(schedule_rows(tasks, args.repeats)),
                                      "seconds": args.timeout_seconds, "max_active_runs": args.max_active_runs,
                                      "preflight": report}, ensure_ascii=False, default=str))
                    return int(any(v["errors"] for k in ("tasks", "agents") for v in report[k].values()))
            elif args.ablation:
                from .ablation import preflight as ablation_preflight, preview
                report = ablation_preflight(config, tasks)
                if args.dry_run:
                    return preview(args, config, tasks, report)
            else:
                effective = module_config(config) if args.rtl_flow == "module" and "zerorepo" in args.agents else config
                report = preflight(effective, tasks, args.agents)
            if args.dry_run:
                return dry_run(args, effective, tasks, report)
            batch, credentials = create_batch(args.config.resolve(), config, tasks, args.agents, args.repeats,
                args.concurrency_per_task, args.output_root.resolve(), report, args.poll_interval, args.stall_seconds, args.timeout_seconds,
                max_active_runs=args.max_active_runs, task_order=args.task_order, rtl_flow=args.rtl_flow,
                round_robin=args.round_robin, ablation=args.ablation)
            print(f"Batch: {batch.name}\nMonitor: {shlex.join([sys.executable, str(ROOT / 'scripts/run_rtl_experiments.py'), 'watch', '--batch', str(batch)])}", flush=True)
            return schedule(batch, credentials)
        if args.action in {"retry", "resume"}:
            batch = batch_path(args.batch, args.output_root)
            if getattr(args, "repair_model", None) and not args.recover_native:
                raise ValueError("--repair-model requires --recover-native")
            if getattr(args, "max_repair_rounds", None) is not None and (
                    args.checkpoint or args.upgrade_planner or args.replay_debug or args.recover_native
                    or read_json(batch / "manifest.json", {}).get("ablation")):
                raise ValueError("--max-repair-rounds requires ordinary in-place resume of a native experiment")
            if getattr(args, "recover_stage5_singles", False) and not args.recover_native:
                raise ValueError("--recover-stage5-singles requires --recover-native")
            if getattr(args, "recover_native", False) and (
                    args.checkpoint or args.upgrade_planner or args.replay_debug
                    or read_json(batch / "manifest.json", {}).get("ablation")):
                raise ValueError("--recover-native requires ordinary in-place resume of a native batch")
            if read_json(batch / "manifest.json", {}).get("ablation") == "repo":
                from .ablation import continue_ablation
                return continue_ablation(args, batch)
            if getattr(args, "parallel_ablation", False):
                raise ValueError("--parallel-ablation requires a repository ablation batch")
            if getattr(args, "no_ours_timeout", False):
                raise ValueError("--no-ours-timeout requires a repository ablation batch")
            if args.action == "resume" and args.replay_debug:
                if args.checkpoint or args.upgrade_planner:
                    raise ValueError("--replay-debug cannot be combined with another resume mode")
                from .debug_replay import replay
                return replay(args, batch_path(args.batch, args.output_root))
            if args.action == "resume" and args.checkpoint and args.upgrade_planner:
                raise ValueError("--checkpoint and --upgrade-planner are mutually exclusive")
            if args.action == "resume" and not args.checkpoint:
                from .continuation import continue_batch
                return continue_batch(args, batch_path(args.batch, args.output_root))
            return retry(args)
        batch = batch_path(args.batch, args.output_root)
        if args.action == "status":
            manifest, states = show_status(batch, args.json)
            if manifest.get("ablation"):
                from .ablation import results
                return int(any(row["status"] in {"fail", "blocked", "tool_error", "interrupted"} for row in results(states)))
            if limit := manifest.get('module_attempt_limit'):
                return int(any(row['status'] in {'fail', 'incomplete'} for row in module_results(states, limit)))
            return 1 if any(s["execution_status"] in {"interrupted", "error", "timed_out", "blocked"} for s in states) else 0
        positive(args.interval, "--interval")
        while True:
            manifest, states = show_status(batch, args.json)
            active = any(s["execution_status"] in ACTIVE for s in states)
            controller = read_json(batch / "controller.json", {})
            queued = any(s["execution_status"] == "queued" for s in states)
            if not active and (not queued or not is_alive(controller.get("identity"))):
                if manifest.get("ablation"):
                    from .ablation import results
                    return int(any(row["status"] != "pass" for row in results(states)))
                if limit := manifest.get('module_attempt_limit'):
                    return int(any(row['status'] != 'pass' for row in module_results(states, limit)))
                return 1 if any(s["execution_status"] != "completed" or s["evaluation_status"] != "pass" for s in states) else 0
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 130
    except (ValueError, OSError, KeyError) as exc:
        print("Error: " + redact(str(exc), secrets), file=sys.stderr)
        return 2
