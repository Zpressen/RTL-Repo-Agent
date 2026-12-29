"""Offline regression for the archived SDC/IFU planning and generation requests."""
import argparse
from collections import Counter
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from zerorepo.rtl_impl.kg_agent import interface_evidence
from zerorepo.rtl_impl.kg_agent.planning_graph import NativePlanningGraph
from zerorepo.rtl_impl.kg_agent.task_view import assigned, endpoints, tool_specs, validate_call
from zerorepo.rtl_impl.module_planner.schemas.workflow import GraphPolicy

BATCH = "20261215T080726Z_0302e0fb"
EXPECTED = {
    "e203_ifu": {"stage3_boundary": (5, 33, 10, 31), "stage5": (5, 33, 24, 31)},
    "sdc_controller": {"stage3_boundary": (9, 55, 13, 52), "stage5": (11, 72, 33, 68)},
}


def read(path):
    return json.loads(path.read_text())


class ArchiveGraph(NativePlanningGraph):
    """Verify stored UIDs locally. Derive new contract facts only from frozen public inputs."""
    def __init__(self, scratch, snapshot, current):
        super().__init__(None, scratch, "offline", "required")
        self.available = True
        self.revision = snapshot["revision"]
        self.current = current
        self.stored = snapshot["facts"]
        self.derived = {}
        for strategy in ("retrieval", "semantic"):
            self.policy = GraphPolicy(strategy=strategy)
            self.derived[strategy] = [f for f in super()._facts() if f["kind"] == "signal_contract"]
        self.known = {f["uid"] for f in self.stored + self.derived["retrieval"] + self.derived["semantic"]}

    def _facts(self):
        return self.stored + self.derived.get(self.policy.strategy, [])

    def _query_facts(self, candidates):
        if any(f["uid"] not in self.known or f["revision"] != self.revision for f in candidates):
            raise ValueError("Fact outside archived projection")
        return candidates


def dep_ids(facts):
    return {f["identity"] for f in facts if f["kind"] == "responsibility_dependency"}


def replay(workspace, scratch):
    native = workspace / "plan/state/native"
    metadata = workspace / "generate/metadata"
    handoff = read(metadata / "assembly_handoff.json")
    revision = handoff["plan_revision"]
    plan = read(workspace / "plan/revisions" / revision / "plan.json")
    current = dict(modules=plan["decision"]["selected"]["modules"], dependencies=plan["edges"],
                   responsibilities=plan["units"], ports={})
    snapshots = {}
    for path in sorted((native / "kg/history").glob("*.json")):
        snap = read(path)
        kinds = {f["kind"] for f in snap["facts"]}
        if snap["revision"] == "planning" and "module" in kinds:
            snapshots["stage3_boundary"] = snap
        if snap["revision"] == revision and "fragment" not in kinds:
            snapshots["stage5"] = snap
    ports = {m: interface_evidence.port_map(s["header"]) for m, s in plan["skeletons"].items()}
    generation = dict(current, ports=ports)
    graphs = {stage: ArchiveGraph(scratch, snap, current if stage == "stage3_boundary" else generation)
              for stage, snap in snapshots.items()}
    totals = {stage: Counter() for stage in graphs}
    rows = []
    for path in sorted((native / "attempts").glob("*/attempt.json")):
        parts = read(path)["keys"][0].split("/")
        stage = parts[0]
        if stage not in ("stage3_boundary", "stage5"):
            continue
        context = read(path.with_name("request.json"))["context"]
        if stage == "stage5" and context.get("granularity") != "whole_module":
            continue
        graph, module = graphs[stage], parts[1]
        units = assigned(context)
        goal = dep_ids(f for f in graph.stored if f["kind"] == "responsibility_dependency"
                       and endpoints(f["source"]) & units)
        counts = dict(requests=1, relevant=len(goal))
        for strategy in ("legacy", "retrieval", "semantic"):
            graph.policy = GraphPolicy(strategy=strategy)
            result = graph.task_context(stage, module, context)
            inline = result["graph_context"]
            if strategy == "legacy":
                if [f["uid"] for f in inline] != [f["uid"] for f in context["graph_context"]]:
                    raise ValueError(f"Legacy preload differs at {path}")
            elif dep_ids(inline) | set(result["graph_index"]) != goal:
                raise ValueError(f"Missing or unrelated dependencies at {path}")
            counts[strategy] = len(goal & dep_ids(inline))
        totals[stage].update(counts)
        rows.append(dict(stage=stage, module=module, attempt=path.parent.name, **counts))

    queries = Counter()
    specs = tool_specs(GraphPolicy(strategy="retrieval"))
    for receipt in (native / "kg/receipts").glob("*.json"):
        for query in read(receipt)["queries"]:
            # In the archived implementation an empty string and an omitted kind both meant no filter.
            args = {"kind": query["kind"]} if query["kind"] else {}
            error = validate_call(specs, "planning_facts", args)
            queries[error["status"] if error else "legacy_hit" if query["facts"] else "legacy_empty"] += 1
    codes = {m: (workspace / handoff["snapshot_path"] / f"{m}.v").read_text() for m in plan["module_order"]}
    findings = interface_evidence.audit(list(interface_evidence.interfaces(generation)),
                                       read(metadata / "assembly_report.json")["modules"], codes)
    return dict(coverage=totals, queries=queries, diagnostics=Counter(f["kind"] for f in findings),
                requests=rows, findings=findings)


def check(results):
    for task, expected in EXPECTED.items():
        result = results[task]
        for stage, values in expected.items():
            row = result["coverage"][stage]
            if tuple(row[k] for k in ("requests", "relevant", "legacy", "retrieval")) != values or row["semantic"] != values[-1]:
                raise ValueError(f"Coverage regression in {task}/{stage}: {row}")
        if result["diagnostics"]["binding_width"] != (9 if task == "sdc_controller" else 1):
            raise ValueError(f"Unexpected binding width count for {task}")
    queries = sum((r["queries"] for r in results.values()), Counter())
    if queries != {"invalid_kind": 45, "legacy_hit": 15, "legacy_empty": 1}:
        raise ValueError(f"Query classification changed: {queries}")
    if not any(r["module"] == "bd_queue" and r["stage"] == "stage3_boundary" and r["retrieval"] == 3
               for r in results["sdc_controller"]["requests"]):
        raise ValueError("bd_queue dependency regression")
    signals = {(f["kind"], f["signal"]) for r in results.values() for f in r["findings"]}
    for key in [("selector_polarity", "selected_target"), ("encoding", "access_class")]:
        if key not in signals:
            raise ValueError(f"Missing diagnostic {key}")
    for kind, module in [("missing_payload", "bd_queue"), ("state_source", "e203_ifu_irhold")]:
        if not any(f["kind"] == kind and f["module"] == module and f["status"] == "pending"
                   for r in results.values() for f in r["findings"]):
            raise ValueError(f"Missing review finding in {module}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-root", type=Path, default=ROOT / "rtl_experiments/deepseek-v4-pro")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--details", action="store_true")
    args = parser.parse_args()
    with TemporaryDirectory() as scratch:
        results = {task: replay(args.archive_root / design / "repo" / task / "adaptive_v2" / BATCH
                                / "run_001/attempt_001/workspace", scratch)
                   for design, task in [("sdc", "sdc_controller"), ("e203", "e203_ifu")]}
    if not args.details:
        print(json.dumps({t: {k: r[k] for k in ("coverage", "queries", "diagnostics")}
                          for t, r in results.items()}, indent=2))
    else:
        print(json.dumps(results, indent=2, ensure_ascii=False))
    if args.check:
        check(results)


if __name__ == "__main__":
    main()
