"""Offline planning gate regression. Reads Stage 4 plans and public headers only."""
import argparse
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from zerorepo.rtl_impl.module_planner.agents.global_defines import read_global_defines_manifest
from zerorepo.rtl_impl.module_planner.coordination import assess
from zerorepo.rtl_impl.module_planner.utils.compact_planning import fingerprint
from zerorepo.rtl_impl.kg_agent.interface_evidence import port_map

BATCH = "20261215T080726Z_0302e0fb"
EXPECTED = {
    "sdc_controller": {
        ("u_wb_slave_regfile", "cmd_status_update", 5, 32),
        ("u_wb_slave_regfile", "timeout_reg", 16, 32),
        ("u_cmd_controller", "cmd_set_reg", 14, 16),
        ("u_cmd_controller", "cmd_status_and_response", 47, 56),
        ("u_bd_queue", "bd_data_and_free_count", 1, 32),
        ("u_bd_queue", "bd_free_counts", 1, 16),
        ("u_transfer_control", "cmd_status_and_response", 32, 56),
        ("u_transfer_control", "start_dat", 1, 2),
        ("u_rx_fifo", "rx_fifo_wdata", 4, 32),
    },
    "e203_ifu": {("u_e203_ifu_irhold", "decode_meta", 32, 59)},
}


def replay(root, scratch, *, include_protocols=False):
    gate = json.loads((root / "plan/stage4/planning_gate_report.json").read_text())
    plan = json.loads((root / gate["plan_path"]).read_text())
    if fingerprint(plan) != gate["plan_fingerprint"]:
        raise ValueError("Archived plan fingerprint mismatch")
    plan.setdefault("interface_evidence", {m: {"paths": [], "protocols": []} for m in plan["module_order"]})
    headers = read_global_defines_manifest(root)["global_define_files"]

    def options(interfaces, location):
        return dict(interfaces=interfaces, headers=[v["name"] for v in headers if v.get("must_include")],
                    public_headers=[v["name"] for v in headers], include_dirs=[str(root / "plan/state/native/headers")],
                    evidence_dir=Path(scratch) / location)

    top = plan["analysis"]["top_module"]
    public = {name: pin["direction"] for name, pin in port_map(plan["skeletons"][top]["header"]).items()}
    records, rows = assess(plan, options, public_ports=public)
    return (records, rows) if include_protocols else rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-root", type=Path, default=ROOT / "rtl_experiments/deepseek-v4-pro")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--details", action="store_true")
    parser.add_argument("--workspace", type=Path, help="Replay one frozen workspace instead of the regression batch")
    parser.add_argument("--signal", help="Show protocols for a signal or parent net in --workspace")
    args = parser.parse_args()
    if args.signal and not args.workspace:
        parser.error("--signal requires --workspace")
    if args.workspace and args.check:
        parser.error("--check compares only the fixed regression batch")
    with TemporaryDirectory() as scratch:
        if args.workspace:
            records, rows = replay(args.workspace, scratch, include_protocols=True)
            direct = [r for r in records if "binding" in r]
            result = dict(direct_nets=len(direct), unmatched_nets=sum(
                not r.get("responsibilities") and not r.get("edge_contracts") for r in direct),
                conflicts=sum(r["status"] == "conflict" for r in rows),
                pending=sum(r["status"] == "pending" for r in rows))
            if args.signal:
                result["protocols"] = [r for r in records if args.signal in
                                       (r["signal"], r.get("binding", {}).get("net"))]
            if args.details:
                result["findings"] = rows
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return
        for design, task in [("sdc", "sdc_controller"), ("e203", "e203_ifu")]:
            rows = replay(args.archive_root / design / "repo" / task / "adaptive_v2" / BATCH
                          / "run_001/attempt_001/workspace", scratch)
            widths = [(r["instance"], r["port"], r["formal_width"], r["connected_width"]) for r in rows
                      if r["kind"] == "binding_width" and r["status"] == "conflict"]
            print(json.dumps(dict(task=task, binding_conflicts=len(widths),
                                  pending=sum(r["status"] == "pending" for r in rows),
                                  findings=rows if args.details else widths), ensure_ascii=False))
            if args.check and sorted(widths) != sorted(EXPECTED[task]):
                raise ValueError(f"Unexpected pre-freeze binding differences in {task}")
            risks = {(r["module"], r["responsibility"], r["signal"]) for r in rows
                     if r["kind"] == "source_review" and r["status"] == "pending"}
            expected = ({("bd_queue", "U4", "payload"), ("sdc_controller", "U6", "base_address"),
                         ("sdc_controller", "U7", "base_address")}
                        if task == "sdc_controller" else {("e203_ifu_irhold", "U5", "pc")})
            if args.check and expected - risks:
                raise ValueError(f"Missing pending evidence checks in {task}: {expected - risks}")


if __name__ == "__main__":
    main()
