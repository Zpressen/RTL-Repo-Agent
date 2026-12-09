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

from zerorepo.config.paths import realbench_root
from .adapters import prepare
from .common import ACTIVE, ROOT, config_fingerprint, is_alive, protect_config, read_json, redact, slug, atomic_json
from .config import BUILTINS, discover_tasks, load_config, preflight, python_binary
from .module_attempts import MAX_ATTEMPTS, module_results
from .runner import batch_states, controller_lock, create_batch, event, make_attempt, schedule, worker, write_summary
from .resuming import resume_source, validate_resume_config
from .verification import verify


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description="按模型和 Agent 组织、运行和监测 RTL 批量实验")
    sub = cli.add_subparsers(dest="action", required=True, metavar="{list,run,status,watch,retry,resume,wave}")
    listing = sub.add_parser("list", help="列出任务和 Agent")
    listing.add_argument("--dataset", type=Path)
    listing.add_argument("--benchmark", choices=("rtl_dataset", "realbench"), default="rtl_dataset")
    listing.add_argument("--config", type=Path)
    run = sub.add_parser("run", help="创建并执行新批次")
    run.add_argument("--tasks", nargs="+", help="任务名或 all；仓库消融默认使用五项系统任务；RealBench 支持 module:<模块名>")
    run.add_argument("--agents", nargs="+")
    run.add_argument("--ablation", choices=("repo",), help="顺序执行仓库级 RTL 的四组消融实验")
    run.add_argument("--repeats", type=int, help="仓库消融最多尝试 2 次，首个终验通过后结束；模块实验默认最多 5 次；普通系统实验默认 1 次")
    run.add_argument("--round-robin", action="store_true",
                     help="RealBench 按模块顺序逐轮填充并发位置，每轮完成后才启动下一轮，跳过已通过项")
    run.add_argument("--concurrency-per-task", type=int, default=1, choices=range(1, 6),
                     help="同一任务的并发上限；模块级实验中，同一 Agent 的多次尝试串行")
    run.add_argument("--dataset", type=Path)
    run.add_argument("--benchmark", choices=("rtl_dataset", "realbench"), default="rtl_dataset")
    run.add_argument("--rtl-flow", choices=("repo", "module"), default="repo",
                     help="ZeroRepo 流程；module 保留模块内分块规划，省去仓库架构搜索")
    run.add_argument("--max-active-runs", type=int, help="全批次并发上限；RealBench 默认 5，原系统任务默认不限")
    run.add_argument("--config", type=Path, default=ROOT / "configs/zerorepo_config.yaml")
    run.add_argument("--output-root", type=Path, default=ROOT / "rtl_experiments")
    run.add_argument("--poll-interval", type=float, default=5)
    run.add_argument("--stall-seconds", type=float, default=1800)
    run.add_argument("--timeout-seconds", type=float, default=None, help="整次实验硬时限，默认不设置")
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


def show_status(batch: Path, as_json: bool) -> tuple[dict, list[dict]]:
    from zerorepo.rtl_impl.planning_version import MODULE_FLOW_VERSION, PLANNING_VERSION

    manifest, states = batch_states(batch)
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
        print(f"Batch: {manifest['batch_id']} | model={manifest['model']} | rtl-flow={manifest.get('rtl_flow', 'repo')} | planning={manifest.get('planning_version', 'legacy')} | total={len(states)}", flush=True)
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
                             "worker_heartbeat_stale": "[Worker 心跳过期]", "controller_heartbeat_stale": "[调度器心跳过期]"}
            warning = " ".join(warning_names[w] for w in state.get("warnings", []))
            alert = "[实验中断] " if state["execution_status"] in {"interrupted", "error", "timed_out"} else ""
            budget = (f" repairs={state.get('repair_rounds_used', 0)}/{state['max_repair_rounds']}"
                      if state.get("max_repair_rounds") is not None else "")
            print(f"{alert}{state['run_id']} attempt={state['attempt']} "
                  f"{state['execution_status']} / {state['evaluation_status']}{budget} {warning} {state.get('reason', '')}", flush=True)
            if alert or warning or state["execution_status"] == "blocked":
                print(f"  logs: {Path(state['directory']) / 'logs'}", flush=True)
        summary_path = batch / ('summary.json' if limit else 'summary.csv')
        print(f"Summary: {summary_path}", flush=True)
    return manifest, states


def dry_run(args, config, tasks, report) -> int:
    batch_id = "<batch_id>"
    frozen, credentials = protect_config(config)
    previews = []
    for repeat in range(1, args.repeats + 1):
        for agent in args.agents:
            for name, task in tasks.items():
                directory = args.output_root.resolve() / slug(config["llm"]["model"]) / agent / batch_id / name / f"run_{repeat:03d}" / "attempt_001"
                state = {"directory": str(directory), "task": name, "agent": agent, "batch_id": batch_id,
                         "rtl_flow": args.rtl_flow if agent == "zerorepo" else "native",
                         "benchmark": task.get("benchmark", "rtl_dataset"), "task_level": task.get("task_level", "system"),
                         "top_module": task.get("top_module", ""),
                         "run_id": f"{name}--{agent}--{repeat:03d}", "attempt": 1, "repeat": repeat,
                         "spec_name": Path(task["spec"]).name, "verifier_name": Path(task["verifier"]).name,
                         "python": python_binary(config), "toolchain_bin": report["toolchain_bin"],
                         "agent_binary": report["agents"][agent].get("executable"),
                         "task_descriptor": str(args.output_root.resolve() / "_batches" / batch_id / "tasks" / (name + ".json"))}
                errors = [*report["agents"][agent]["errors"], *report["tasks"][name]["errors"]]
                try:
                    launch = prepare(state, config, dry_run=True)
                    command = launch["command"]
                except (ValueError, KeyError) as exc:
                    command = []
                    errors.append(str(exc))
                previews.append({"run_id": state["run_id"], "task": name, "repeat": repeat, "rtl_flow": state["rtl_flow"], "directory": str(directory), "command": command, "errors": errors})
    if args.task_order:
        rank = {name: i for i, name in enumerate(args.task_order)}
        if args.round_robin:
            previews.sort(key=lambda row: (row["repeat"], rank[row["task"]]))
        else:
            previews.sort(key=lambda row: rank[row["task"]])
    from zerorepo.rtl_impl.planning_version import MODULE_FLOW_VERSION, PLANNING_VERSION
    modules = args.benchmark == 'realbench'
    per_task_parallel = min(args.concurrency_per_task, len(args.agents)) if modules else args.concurrency_per_task
    parallel_tasks = 1 if args.task_order and not args.round_robin else len(tasks)
    result = {"planning_version": PLANNING_VERSION, "model": config["llm"]["model"], "total": len(previews),
              "rtl_flow": args.rtl_flow,
              "rtl_flow_version": MODULE_FLOW_VERSION if args.rtl_flow == 'module' else 'repo',
              "benchmark": args.benchmark, "task_level": "module" if args.benchmark == "realbench" else "system",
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
        eligible = {s["run_id"] for s in states if s["execution_status"] != "completed" or s["evaluation_status"] != "pass"}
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
        report = preflight(preflight_config, tasks, agents)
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
        args.dataset = args.dataset or (realbench_root() if args.benchmark == "realbench" else ROOT / "rtl_dataset")
        if args.action == "run" and args.max_active_runs is None and args.benchmark == "realbench":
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
            if args.ablation:
                from .ablation import configure
                configure(args)
            elif not args.tasks:
                cli.error("run requires --tasks unless --ablation repo is selected")
            args.agents = args.agents or ["zerorepo"]
            if args.round_robin and args.benchmark != "realbench":
                raise ValueError("--round-robin requires --benchmark realbench")
            if args.repeats is None:
                args.repeats = MAX_ATTEMPTS if args.benchmark == 'realbench' else 1
            if args.repeats < 1:
                raise ValueError("--repeats must be >= 1")
            if args.benchmark == 'realbench' and args.repeats > MAX_ATTEMPTS:
                raise ValueError(f'--repeats must be <= {MAX_ATTEMPTS} for module experiments')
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
            if args.rtl_flow == "module" and args.benchmark != "realbench":
                raise ValueError("--rtl-flow module requires --benchmark realbench")
            config = load_config(args.config.resolve())
            _, credentials = protect_config(config)
            secrets = list(credentials.values())
            if args.ablation:
                from .ablation import preflight as ablation_preflight, preview
                report = ablation_preflight(config, tasks)
                if args.dry_run:
                    return preview(args, config, tasks, report)
            else:
                report = preflight(config, tasks, args.agents)
            if args.dry_run:
                return dry_run(args, config, tasks, report)
            batch, credentials = create_batch(args.config.resolve(), config, tasks, args.agents, args.repeats,
                args.concurrency_per_task, args.output_root.resolve(), report, args.poll_interval, args.stall_seconds, args.timeout_seconds,
                max_active_runs=args.max_active_runs, task_order=args.task_order, rtl_flow=args.rtl_flow,
                round_robin=args.round_robin, ablation=args.ablation)
            print(f"Batch: {batch.name}\nMonitor: {shlex.join([sys.executable, str(ROOT / 'scripts/run_rtl_experiments.py'), 'watch', '--batch', str(batch)])}", flush=True)
            return schedule(batch, credentials)
        if args.action in {"retry", "resume"}:
            batch = batch_path(args.batch, args.output_root)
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
