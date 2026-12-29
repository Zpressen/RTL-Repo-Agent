"""Independent, counterbalanced native runs. Never share plans, candidates or debugger sessions."""
from collections import Counter
import hashlib
import json

from .common import ROOT, read_json

METHODS = ("native_v1", "direct", "adaptive_v2")


def configure(config):
    debug = config.get("rtl_debug", {})
    planner = config.get("rtl_module_planner", {})
    if (planner.get("runtime") != "codex" or not debug.get("enabled") or debug.get("backend") != "codex"
            or debug.get("max_trials", 30) != 30 or planner.get("include_spec_images", True)):
        raise ValueError("native-v2 requires native Codex, text-only input and 30 Codex repair trials")


def schedule_rows(tasks, repeats):
    for repeat in range(1, repeats + 1):
        for step in range(len(METHODS)):
            for idx, name in enumerate(tasks):
                yield name, METHODS[(idx + step + repeat - 1) % len(METHODS)], repeat


def source_digest():
    digest = hashlib.sha256()
    for p in [ROOT / "main.py", ROOT / "scripts/run_rtl_experiments.py",
              ROOT / ".agents/skills/rtl-fragment-generation/SKILL.md",
              *sorted((ROOT / "zerorepo").rglob("*.py"))]:
        digest.update(str(p.relative_to(ROOT)).encode() + b"\0" + hashlib.sha256(p.read_bytes()).digest())
    return digest.hexdigest()


def metrics(directory):
    root = directory / "workspace"
    counters = Counter()
    attempts = root / "plan/state/native/attempts"
    for path in attempts.glob("*/attempt.json"):
        row = read_json(path, {})
        req = read_json(path.with_name("request.json"), {})
        ctx = req.get("context", {})
        name = req.get("operation", "unknown")
        counters["dispatches"] += 1
        counters["dispatch_" + name] += 1
        counters["timeouts"] += int(row.get("reason") == "timeout")
        counters["seconds"] += round(row.get("elapsed", 0), 2)
        counters["graph_chars"] += len(json.dumps(ctx.get("graph_context", []))) if ctx.get("graph_context") else 0
        counters["context_chars"] += len(json.dumps(ctx))
        delivery = read_json(path.with_name("delivery.json"), {})
        if delivery:
            counters["dispatches_with_first_file"] += 1
            counters["first_file_seconds_sum"] += min(delivery.values())
        if name == "stage5":
            counters[ctx.get("granularity") or "fixed_fragment"] += 1
        if not read_json(path.with_name("result.json"), {}).get("usage"):
            counters["dispatches_without_usage"] += 1
    logs = [*attempts.glob("*/events.jsonl"), *(root / "debug").rglob("*events*.jsonl")]
    for log in logs:
        with log.open(errors="replace") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "turn.completed":
                    for k,v in (event.get("usage") or {}).items():
                        if isinstance(v, int):
                            counters[k] += v
                elif event.get("type") == "item.completed":
                    item = event.get("item", {})
                    counters["commands"] += int(item.get("type") == "command_execution")
                    counters["graph_calls"] += int(item.get("server") == "rtl_kg")
    counters["uncached_input_tokens"] = counters["input_tokens"] - counters["cached_input_tokens"]
    meta = root / "generate/metadata"
    counters["contract_revisions"] = len(list((root / "plan/state/native/revisions").glob("*.json")))
    for f in (meta / "candidates").glob("*/*/history.json"):
        history = read_json(f, [])
        counters["candidates"] += len(history)
        counters["regressions"] += sum(bool(i["introduced"]) for i in history[1:])
        for entry in history:
            for item in entry["diagnostics"]:
                counters[item["classification"]] += 1
    return dict(counters)
