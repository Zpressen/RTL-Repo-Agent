"""Offline replay of frozen SDC and IFU generation evidence and accepted debug counters."""
import argparse
import csv
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.replay_rtl_coordination import replay
from zerorepo.experiments.rtl_behavior_checks import templates, run_checks
from zerorepo.rtl_impl.codex_debug.mismatch import analyze
from zerorepo.rtl_impl.module_planner import behavior
from zerorepo.rtl_impl.module_planner.workflow import ready_snapshot


def inspect(row, scratch, check):
    top = row["task"]
    workspace = Path(row["attempt_directory"]) / "workspace"
    wave = Path(row["accepted_wave"])
    stats = json.loads((wave.parent / "evaluation.json").read_text())["metrics"]
    analysis = analyze(wave, top, stats)
    exact = analysis["metrics"]
    if check:
        assert analysis["precision"] == "exact"
        for key, expected in (("total_samples_mismatch", "accepted_bad_samples"),
                              ("samples", "accepted_samples"), ("signal_mismatch_sum", "accepted_signal_sum")):
            assert exact[key] == int(row[expected]), (top, key, exact[key])
    gate = json.loads((workspace / "plan/stage4/planning_gate_report.json").read_text())
    plan = json.loads((workspace / gate["plan_path"]).read_text())
    records, _ = replay(workspace, scratch, include_protocols=True)
    plan["shared_protocols"] = records
    reports = json.loads((workspace / "generate/metadata/assembly_report.json").read_text())["modules"]
    snapshot = ready_snapshot(workspace, allow_degraded=True)
    files = {f.name: f.read_text() for f in snapshot.iterdir()}
    spec = (ROOT / f"rtl_dataset/{top}/{top}_system.md").read_text()
    tests = run_checks(scratch / "probes", top, files, templates(top, top, spec, []))
    result = dict(task=top, bad_samples=exact["total_samples_mismatch"], samples=exact["samples"],
                  signal_sum=exact["signal_mismatch_sum"], first=exact["first_fail_time"],
                  direct_connections=sum(bool(r.get("binding")) for r in records),
                  first_draft_probes={r["check_id"]: r["status"] for r in tests})
    if top == "sdc_controller":
        src, dst = "host_register_block", "interrupt_formatter"
        peers = behavior.neighbors(dst, records, {src: behavior.ports_for(src, plan, reports[src]["observed"])})
        result["layout"] = next(r["layout"] for r in peers if r["port"] == "interrupt_status_fields")
        result["critical"] = list(behavior.functional_errors(dst, plan, reports[dst]["observed"]))
        result["write"] = analyze(wave, top, stats, "wb_dat_o", "write")["groups"]["write"]
        if check:
            assert [item["range"] for item in result["layout"]] == ["39:24", "23:8", "7:0"]
            assert sum("only unknown" in msg for msg in result["critical"]) == 3
            assert result["write"][0]["errors"] == 384
            assert result["first_draft_probes"]["interrupt-reset"] == "fail"
    else:
        result["common"] = analysis["groups"]["cofailure"][0]
        if check:
            assert result["common"]["errors"] == 42 and all("cmd_addr" in s for s in result["common"]["signals"])
            assert len(tests) == 4 and all(r["status"] != "pending" for r in tests)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=Path, default=ROOT / "docs/rtl_agent_codex_diagnostics.csv")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    seen = set()
    with args.index.open() as stream, TemporaryDirectory() as temp:
        for row in csv.DictReader(stream):
            if row["task"] in seen or row["method"] != "adaptive_v2" or not row["accepted_wave"]:
                continue
            if row["task"] in ("sdc_controller", "e203_ifu"):
                print(json.dumps(inspect(row, Path(temp) / row["task"], args.check), indent=2))
                seen.add(row["task"])
    if args.check and len(seen) != 2:
        raise SystemExit("Two archived cases are required")

