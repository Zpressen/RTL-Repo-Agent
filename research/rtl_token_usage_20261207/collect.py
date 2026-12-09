"""Regenerate the DeepSeek-V4-Pro token tables without modifying experiment runs."""

from __future__ import annotations

from collections import defaultdict
import csv
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from statistics import mean
from zoneinfo import ZoneInfo

from zerorepo.experiments.common import tree_fingerprint
from zerorepo.experiments.realbench import discover


ROOT = Path(__file__).resolve().parents[2]
REPORT = Path(__file__).resolve().parent
EXPERIMENTS = ROOT / "rtl_experiments"
MODEL = "deepseek-v4-pro"
SYSTEM_TASKS = ("aes_cipher_top", "aes_inv_cipher_top", "sdc_controller", "e203_exu_alu", "e203_ifu")
METHODS = ("Ours", "Codex")
SYSTEM_BATCHES = {
    "Ours": ("ours_full", "20261202T101806Z_fff7ee47"),
    "Codex": ("codex_full", "20261201T110655Z_ea283b0b"),
}
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cached_input_tokens", "reasoning_output_tokens")
TZ = ZoneInfo("Asia/Shanghai")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def events(path, invalid=None):
    if not path.is_file():
        return
    with path.open(encoding="utf-8") as stream:
        for lineno, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                if invalid is not None:
                    invalid.append(lineno)
                continue
            if isinstance(row, dict):
                yield row


def relative(path):
    return str(path.relative_to(ROOT) if path.is_relative_to(ROOT) else path)


def token_record(usage):
    values = {k: usage.get(k) for k in TOKEN_FIELDS}
    return {k: v if type(v) is int and v >= 0 else None for k, v in values.items()}


def merge_usage(records):
    if not records:
        return {}
    return {k: sum(r[k] for r in records) if all(r.get(k) is not None for r in records) else None
            for k in TOKEN_FIELDS}


def total(usage):
    if usage.get("input_tokens") is None or usage.get("output_tokens") is None:
        return None
    return usage["input_tokens"] + usage["output_tokens"]


def planner_usage(attempt, row):
    path = attempt / "workspace/plan/state/request_usage.jsonl"
    if not path.is_file():
        row["gaps"].append("missing_planner_request_ledger")
        return {}
    row["usage_sources"].append(relative(path))
    malformed = []
    requests = {(r["request_id"], r["transport_attempt"]): r for r in events(path, malformed)
                if r.get("request_id") and r.get("transport_attempt", 0) > 0}
    if malformed or not requests:
        row["gaps"].append("incomplete_planner_request_ledger")
    usage = []
    for request in requests.values():
        reported = request.get("usage") or {}
        values = token_record({**reported, "cached_input_tokens": reported.get("cache_read_input_tokens"),
                               "reasoning_output_tokens": reported.get("reasoning_tokens")})
        if total(values) is not None:
            usage.append(values)
        elif request.get("status") == "completed" or 200 <= (request.get("http_status") or 0) < 300:
            row["planner_missing_usage_responses"] += 1
        else:
            row["planner_unreported_transport_attempts"] += 1
    if row["planner_missing_usage_responses"]:
        row["gaps"].append("planner_response_without_usage")
    if not usage:
        row["gaps"].append("missing_planner_token_totals")
    return merge_usage(usage)


def rollout_usage(homes):
    snapshots = defaultdict(list)
    sources = defaultdict(set)
    for home in homes:
        for path in sorted((home / "sessions").rglob("*.jsonl")):
            thread = None
            for event in events(path):
                payload = event.get("payload") or {}
                if event.get("type") == "session_meta":
                    thread = payload.get("id")
                if thread and event.get("type") == "event_msg" and payload.get("type") == "token_count":
                    value = token_record((payload.get("info") or {}).get("total_token_usage") or {})
                    if total(value) is not None:
                        snapshots[thread].append((event.get("timestamp", ""), value))
                        sources[thread].add(path)
    return snapshots, sources


def cli_usage(logs):
    snapshots = defaultdict(list)
    sources = defaultdict(set)
    output_limits = set()
    for path in logs:
        thread = None
        for index, event in enumerate(events(path)):
            kind = event.get("type")
            if kind == "thread.started":
                thread = event.get("thread_id")
                if thread:
                    sources[thread].add(path)
            elif thread and kind == "turn.completed":
                record = token_record(event.get("usage") or {})
                if total(record) is not None:
                    snapshots[thread].append((f"{len(snapshots[thread]):08d}-{index:08d}", record))
            elif thread and kind == "turn.failed" and "max_output_tokens" in str(event.get("error", "")):
                if total(token_record(event.get("usage") or {})) is None:
                    output_limits.add(thread)
    return snapshots, sources, output_limits


def final_counter(snapshots, row):
    ordered = [record for _, record in sorted(snapshots, key=lambda pair: pair[0])]
    if any(after["input_tokens"] < before["input_tokens"] or after["output_tokens"] < before["output_tokens"]
           for before, after in zip(ordered, ordered[1:])):
        row["gaps"].append("codex_cumulative_counter_regression")
        return max(ordered, key=total)
    return ordered[-1]


def codex_usage(homes, logs, row, expected=()):
    rollouts, rollout_files = rollout_usage(homes)
    terminal, cli_files, output_limits = cli_usage(logs)
    threads = set(rollouts) | set(cli_files)
    if not threads:
        row["gaps"].append("missing_codex_session")
    if output_limits:
        row["gaps"].append("codex_output_limit_without_reported_usage")
    results = []
    for thread in sorted(threads):
        row["codex_threads"].append(thread)
        if rollouts[thread]:
            counts = final_counter(rollouts[thread], row)
            row["usage_sources"].extend(relative(f) for f in sorted(rollout_files[thread]))
            if terminal[thread] and total(terminal[thread][-1][1]) > total(counts):
                row["gaps"].append("rollout_missing_terminal_usage")
                counts = final_counter(terminal[thread], row)
                row["usage_sources"].extend(relative(f) for f in sorted(cli_files[thread]))
            results.append(counts)
        elif terminal[thread]:
            results.append(final_counter(terminal[thread], row))
            row["usage_sources"].extend(relative(f) for f in sorted(cli_files[thread]))
            row["gaps"].append("codex_rollout_missing_used_cli_counter")
        else:
            row["gaps"].append("codex_session_without_token_counter")
    totals = merge_usage(results)
    if expected and total(totals) != total(merge_usage([token_record(r) for r in expected])):
        row["gaps"].append("codex_stored_usage_disagrees_with_logs")
    return totals


def final_result(path, state):
    source = state.get("evaluation_file")
    if not source or not state.get("ended_at"):
        return None
    file = Path(source)
    if not file.is_relative_to(path.parent / "verification"):
        return None
    result = read_json(file)
    if result.get("status") not in {"pass", "fail"}:
        return None
    under_verification = file.relative_to(path.parent / "verification")
    if any(part == "final" or part.startswith("final-resume-") for part in under_verification.parts[:-1]):
        return file, result
    if state.get("stop_reason") == "manual_stop" and under_verification.parts[0] == "history":
        frozen = path.parent / "artifacts/final_rtl"
        if frozen.is_dir() and result.get("source_fingerprint") == state.get("final_rtl_fingerprint") == tree_fingerprint(frozen):
            return file, result
    return None


def candidates(level, method, task):
    base = EXPERIMENTS / MODEL
    if level == "system":
        arm, batch = SYSTEM_BATCHES[method]
        paths = (base / arm / batch / task).glob("run_*/attempt_*/experiment.json")
    else:
        arm = {"Ours": "zerorepo", "Codex": "codex"}[method]
        paths = (base / arm).glob(f"*/{task}/run_*/attempt_*/experiment.json")
    entries = []
    for path in sorted(paths):
        state = read_json(path)
        if state.get("model") != MODEL or state.get("task") != task:
            continue
        if level == "module" and (state.get("benchmark"), state.get("task_level")) != ("realbench", "module"):
            continue
        if state.get("started_at"):
            entries.append((path, state, final_result(path, state)))
    return entries


def select(entries, level, method):
    terminal = [item for item in entries if item[2]]
    passed = [item for item in terminal if item[2][1]["status"] == "pass"]

    def order(item):
        return item[1]["ended_at"], item[1].get("repeat", 0), str(item[0])

    winners = []
    for item in passed:
        path, state, _ = item
        batch = path.parent.parts[-4]
        summary = read_json(EXPERIMENTS / "_batches" / batch / "summary.json")
        reports = summary.get("ablation_results" if level == "system" else "module_results", [])
        name = SYSTEM_BATCHES[method][0] if level == "system" else state["agent"]
        matching = [r for r in reports if (r.get("group") or r.get("agent")) == name and r["task"] == state["task"]]
        if not matching or matching[0].get("passing_run_id") in (None, state["run_id"]):
            winners.append(item)
    if passed:
        return min(winners or passed, key=order), "first_pass"
    if terminal:
        return max(terminal, key=order), "last_final_fail"
    return None, "no_final_verification" if entries else "unrun"


def audit_row(level, method, task):
    entries = candidates(level, method, task)
    picked, rule = select(entries, level, method)
    row = dict(level=level, task=task, method=method, attempts_started=len(entries), selection=rule,
               coverage="none", gaps=[], usage_sources=[], codex_threads=[],
               planner_missing_usage_responses=0, planner_unreported_transport_attempts=0)
    if picked is None:
        return row
    path, state, (verdict_path, verdict) = picked
    attempt = path.parent
    row.update(batch=attempt.parts[-4], run_id=state["run_id"], repeat=state["repeat"], attempt=state["attempt"],
               experiment=relative(path), final_verification=relative(verdict_path), final_status=verdict["status"],
               execution_status=state["execution_status"], end_time=datetime.fromtimestamp(state["ended_at"], TZ).isoformat(timespec="seconds"),
               resume_count=state.get("resume_count", 0), rtl_flow=state.get("rtl_flow_version"),
               repair_limit=state.get("repair_budget_limit") or state.get("max_repair_rounds"),
               oracle_fingerprint=verdict.get("oracle_fingerprint"),
               verification_basis="verified_baseline_at_manual_stop" if state.get("stop_reason") == "manual_stop"
               else "independent_final_verification")
    spec = attempt / "input/rtl_dataset" / task / state["spec_name"]
    if spec.is_file():
        row["spec_sha256"] = sha256(spec.read_bytes()).hexdigest()
    parent = state.get("resume_from") or state.get("debug_replay") or state.get("upgrade_source_rtl")
    if parent:
        row["upstream_checkpoint"] = parent
        row["gaps"].append("upstream_checkpoint_usage_not_proven")

    if method == "Ours":
        planner = planner_usage(attempt, row)
        private = attempt / "workspace/debug/system" / state["top_module"] / "state/codex_private"
        logs = sorted(private.glob("codex_trace_episode_*.jsonl"))
        home = private / "codex_home"
        if logs or (home / "sessions").is_dir():
            codex = codex_usage([home], logs, row)
        else:
            codex = {}
            if state.get("initial_evaluation_status") != "pass":
                row["gaps"].append("missing_repair_session_usage")
    else:
        planner = {}
        codex = codex_usage([attempt / "runtime/codex_home"], [attempt / "logs/stdout.log"], row,
                            expected=state.get("native_usage") or ())

    # Count available phases for the reported lower bound; gaps remain visible.
    values = merge_usage([phase for phase in (planner, codex) if phase])
    row.update(values)
    row.update(planner_tokens=total(planner), codex_tokens=total(codex), total_tokens=total(values))
    if row["total_tokens"] is not None and values.get("cached_input_tokens") is not None:
        row["uncached_input_plus_output"] = row["total_tokens"] - values["cached_input_tokens"]
    row["coverage"] = "partial" if row["gaps"] else "complete"
    if row["total_tokens"] is None:
        row["coverage"] = "missing"
    row["gaps"] = sorted(set(row["gaps"]))
    row["usage_sources"] = sorted(set(row["usage_sources"]))
    return row


def matching_pairs(rows):
    by_task = defaultdict(list)
    for row in rows:
        if row["level"] == "module" and row["coverage"] == "complete":
            by_task[row["task"]].append(row)
    return {task for task, candidates in by_task.items() if len(candidates) == 2
            and all(candidates[0].get(key) and candidates[0][key] == candidates[1].get(key)
                    for key in ("spec_sha256", "oracle_fingerprint"))}


def write_csv(rows, pairs):
    fields = ("level", "task", "method", "attempts_started", "selection", "final_status", "execution_status", "batch",
              "run_id", "repeat", "attempt", "end_time", "resume_count", "coverage", "paired", "total_tokens",
              *TOKEN_FIELDS, "uncached_input_plus_output", "planner_tokens", "codex_tokens", "rtl_flow", "repair_limit",
              "planner_missing_usage_responses", "planner_unreported_transport_attempts", "gaps", "codex_threads",
              "upstream_checkpoint", "experiment", "verification_basis", "final_verification", "usage_sources",
              "spec_sha256", "oracle_fingerprint")
    with (REPORT / "per_task.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fields)
        writer.writeheader()
        for row in rows:
            data = {**row, "paired": row["level"] == "module" and row["task"] in pairs}
            for key in ("gaps", "usage_sources", "codex_threads"):
                data[key] = " | ".join(data[key])
            writer.writerow(data)


def summary(rows, level, method, pairs=None):
    entries = [r for r in rows if r["level"] == level and r["method"] == method and (pairs is None or r["task"] in pairs)]
    complete = [r for r in entries if r["coverage"] == "complete"]
    cached = [r["uncached_input_plus_output"] for r in complete if "uncached_input_plus_output" in r]
    return dict(started=sum(r["attempts_started"] > 0 for r in entries),
                final=sum(bool(r.get("final_status")) for r in entries),
                passed=sum(r.get("final_status") == "pass" for r in entries),
                resumed=sum(r.get("resume_count", 0) > 0 for r in entries),
                partial=sum(r["coverage"] == "partial" for r in entries),
                complete=len(complete), avg=mean(r["total_tokens"] for r in complete) if complete else None,
                avg_uncached=mean(cached) if len(cached) == len(complete) and cached else None)


def count_label(value):
    return f"{value:,}" if value is not None else "—"


def million(value):
    return f"{value / 1_000_000:.3f}" if value is not None else "—"


def thousand(value):
    return f"{value / 1_000:.1f}" if value is not None else "—"


def system_cells(rows):
    indexed = {(row["task"], row["method"]): row for row in rows if row["level"] == "system"}
    return [(task, *(indexed[task, method] for method in METHODS)) for task in SYSTEM_TASKS]


def write_report(rows, modules, pairs):
    lines = [
        "# DeepSeek-V4-Pro 系统级与 E203 模块级 Token 统计", "",
        f"统计日期为 {datetime.now(TZ).date()}，时区为 Asia/Shanghai。", "",
        "## 系统级 5 项", "",
        "| 任务 | Ours 终验 | Ours token | Codex 终验 | Codex token |",
        "|---|---|---:|---|---:|",
    ]
    for task, ours, codex in system_cells(rows):
        columns = []
        for row in (ours, codex):
            result = row.get("final_status", "—").title()
            if row.get("verification_basis") == "verified_baseline_at_manual_stop":
                result += "（停止时复验）"
            prefix = "≥" if row["coverage"] == "partial" else ""
            columns.extend((result, prefix + count_label(row.get("total_tokens"))))
        lines.append(f"| `{task}` | " + " | ".join(columns) + " |")
    lines.extend([
        "", "`≥` 表示该链路已记录的 token 下界。Ours 的 `sdc_controller` 使用人工停止时独立验证过的最终冻结基线，其指纹与验证记录一致。",
        "", "## RealBench E203 CPU", "",
        f"E203 模块清单共 {len(modules)} 项。均值对纳入的模块等权。", "",
        "| 方法 | 已启动 | 有终验（通过） | 续跑后有终验 | 完整用量 n | 仅有下界 n | 平均总 token（百万） | 平均未命中输入 + 输出（千） |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ])
    for method in METHODS:
        s = summary(rows, "module", method)
        lines.append(f"| {method} | {s['started']} | {s['final']}（{s['passed']}） | {s['resumed']} | {s['complete']} | "
                     f"{s['partial']} | {million(s['avg'])} | {thousand(s['avg_uncached'])} |")
    lines.extend([
        "", "### 同模块配对", "",
        "配对要求双方都有完整用量，且公开规格的 SHA-256 和终验 oracle 指纹一致。", "",
        "| 方法 | 配对 n | 平均总 token（百万） | 平均未命中输入 + 输出（千） |",
        "|---|---:|---:|---:|",
    ])
    for method in METHODS:
        s = summary(rows, "module", method, pairs)
        lines.append(f"| {method} | {s['complete']} | {million(s['avg'])} | {thousand(s['avg_uncached'])} |")
    if pairs:
        ours, codex = (summary(rows, "module", m, pairs) for m in METHODS)
        change = ours["avg"] / codex["avg"] - 1
        lines.extend(["", f"以 Codex 为基准，配对样本上 Ours 的平均总 token 变化为 **{change:+.2%}**。"])
        if ours["avg_uncached"] is not None and codex["avg_uncached"]:
            change = ours["avg_uncached"] / codex["avg_uncached"] - 1
            lines[-1] += f"未命中缓存的输入加输出变化为 **{change:+.2%}**。"
    lines.extend([
        "", "## 统计口径", "",
        "- 系统级 Ours 来自 `20261202T101806Z_fff7ee47` 的 `ours_full`，Codex 来自 `20261201T110655Z_ea283b0b` 的 `codex_full`。模块级使用本地 DeepSeek-V4-Pro RealBench 批次。",
        "- 每任务每方法取一条链路。有终验通过轮时，优先从各批次认定的通过轮中取最早完成的一轮。该方法在该任务上没有通过轮时，取最后完成终验的一轮。样本选择先于用量核算。",
        "- 同一尝试的续跑沿用原链路。Ours 的规划和生成按 `(request_id, transport_attempt)` 去重，再加修复会话用量。Codex 按 thread 读取累计使用量的最后一条记录，`native_usage` 用于交叉核对。未沿用的历史修复分支保持在归档中。",
        "- 总 token 等于模型报告的输入加输出。缓存命中输入计入输入，推理 token 已包含在输出。辅助列等于未命中缓存的输入加输出。",
        "- 已知有成功 HTTP 响应但缺少 token 统计、输出截断而缺少该次用量，或日志链路无法核对时，所记录的部分列为下界。无成功响应的传输尝试单独记录。完整用量均值只使用 `complete` 样本。",
        "- 历史实验的流程版本和修复上限分别记录在 `rtl_flow` 和 `repair_limit`。配对要求同任务、同规格和同一套 oracle；统计范围以本地保存的批次为准。",
        "", "## 可追溯底稿", "",
        "[逐任务 CSV](per_task.csv) 记录每个入选尝试、终验出处、原始 token、会话 ID、缺失项和用量文件。"
        "[论文 LaTeX 表格](tables.tex) 使用 booktabs。", "",
        "在仓库根目录运行以下命令可重新生成报表。", "", "```bash",
        "PYTHONPATH=. .venv-rtl/bin/python research/rtl_token_usage_20261207/collect.py", "```", "",
    ])
    (REPORT / "report.md").write_text("\n".join(lines), encoding="utf-8")


def write_latex(rows, modules, pairs):
    lines = [
        r"% Requires \usepackage{booktabs}. All token counts are in millions.",
        r"\begin{table}[t]", r"\centering",
        r"\caption{DeepSeek-V4-Pro token usage for the five system-level tasks. A lower bound indicates missing usage.}",
        r"\label{tab:system-token-usage}", r"\begin{tabular}{lcrcr}", r"\toprule",
        r"& \multicolumn{2}{c}{Ours} & \multicolumn{2}{c}{Codex} \\",
        r"\cmidrule(lr){2-3}\cmidrule(lr){4-5}", r"Task & Result & Tokens & Result & Tokens \\", r"\midrule",
    ]
    for task, ours, codex in system_cells(rows):
        values = []
        for row in (ours, codex):
            verdict = row.get("final_status", "--").title()
            if row.get("verification_basis") == "verified_baseline_at_manual_stop":
                verdict += r"$^{*}$"
            number = million(row.get("total_tokens")).replace("—", "--")
            if row["coverage"] == "partial":
                number = r"$\geq " + number + "$"
            values.extend((verdict, number))
        lines.append(r"\texttt{" + task.replace("_", r"\_") + "} & " + " & ".join(values) + r" \\")
    lines.extend([
        r"\bottomrule", r"\end{tabular}",
        r"\par\smallskip\footnotesize $^{*}$ Final frozen baseline verified at manual stop.", r"\end{table}", "",
        r"\begin{table*}[t]", r"\centering",
        r"\caption{Mean total tokens in millions per E203 module on DeepSeek-V4-Pro. "
        r"Means use selected chains with complete usage. Matched rows share the same specification and verifier.}",
        r"\label{tab:e203-token-usage}", r"\begin{tabular}{lrrrrr}", r"\toprule",
        rf"& \multicolumn{{3}}{{c}}{{E203 CPU ({len(modules)})}} & \multicolumn{{2}}{{c}}{{Matched E203 CPU}} \\",
        r"\cmidrule(lr){2-4}\cmidrule(lr){5-6}",
        r"Method & Final results & $n$ & Mean tokens & $n$ & Mean tokens \\", r"\midrule",
    ])
    for method in METHODS:
        all_rows, pair_rows = (summary(rows, "module", method, pool) for pool in (None, pairs))
        values = [all_rows["final"], all_rows["complete"], million(all_rows["avg"]),
                  pair_rows["complete"], million(pair_rows["avg"])]
        lines.append(method + " & " + " & ".join(str(v).replace("—", "--") for v in values) + r" \\")
    lines.extend([r"\bottomrule", r"\end{tabular}", r"\end{table*}", ""])
    (REPORT / "tables.tex").write_text("\n".join(lines), encoding="utf-8")


def main():
    family = discover(ROOT / "RealBench")
    modules = [task for task, desc in family.items() if desc["family"] == "e203_hbirdv2"]
    rows = [audit_row(level, method, task) for level, tasks in (("system", SYSTEM_TASKS), ("module", modules))
            for task in tasks for method in METHODS]
    pairs = matching_pairs(rows)
    write_csv(rows, pairs)
    write_report(rows, modules, pairs)
    write_latex(rows, modules, pairs)
    print(f"E203 modules: {len(modules)}. Complete matching pairs: {len(pairs)}.")
    for level in ("system", "module"):
        for method in METHODS:
            print(level, method, summary(rows, level, method))
    for row in rows:
        if row["level"] == "system" or row["coverage"] in {"partial", "missing"}:
            print(row["level"], row["method"], row["task"], row.get("final_status"), row.get("total_tokens"),
                  row["coverage"], row["gaps"])


if __name__ == "__main__":
    main()
