"""V2 repair localization and deterministic checks on deltas to the accepted tree."""
from collections import defaultdict, deque
import json
import re

from zerorepo.rtl_impl.port_contracts import ansi_module_ports
from .repair_interfaces import check_bindings, compatible_signature, loop_warnings
from zerorepo.rtl_impl.simulation_metrics import simulation_metrics
from .utils.contract_analysis import analyze_rtl, base_signal, overlaps


def trace_bundle(workspace, handoff, evidence, policy):
    plan = json.loads((workspace / "plan/revisions" / handoff["plan_revision"] / "plan.json").read_text())
    if plan.get("planning_fallback", {}).get("source") == "repository_recovery":
        modules = handoff["module_order"]
        return dict(revision=handoff["plan_revision"], protect=policy["contract_preservation"],
                    top_module=modules[-1], modules=modules, joint_interfaces=len(modules) > 1,
                    initial_suspects=[], regions={}, recovery=plan["planning_fallback"],
                    initial_failure_time=evidence.get("first_failure_time", evidence.get("first_fail_time")))
    if plan.get("planning_fallback"):
        # A declaration-only RealBench seed has neither owners nor observed drivers.
        # Permit implementation of the fixed top while still guarding the interface.
        return dict(revision=handoff["plan_revision"], protect=policy["contract_preservation"],
                    boundary_only=plan["boundary"]["top_module"], initial_suspects=[], regions={},
                    initial_failure_time=evidence.get("first_failure_time", evidence.get("first_fail_time")))
    reports = json.loads((workspace / "generate/metadata/assembly_report.json").read_text())["modules"]
    requirements = {row["id"]: row["source_refs"] for row in plan["analysis"]["requirements"]}
    index, links, owners = {}, defaultdict(list), {}
    for module, rows in plan.get("contracts", {}).items():
        for bid, row in rows.items():
            for signal in row["hard"]["writes"]:
                owners[module, base_signal(signal)] = bid
            index[module + "/" + bid] = dict(
                responsibilities=row["responsibilities"], requirements=row["requirements"],
                sources=sorted({s for rid in row["requirements"] for s in requirements.get(rid, [])}),
                **row["hard"])
    for module, report in reports.items():
        observed = report["observed"]
        for a in observed["assignments"]:
            if a["scope"] != "module":
                continue
            for target in a["targets"]:
                key = module, base_signal(target)
                links[key].extend((module, base_signal(s), a["line"]) for s in a["reads"] + a["control_reads"])
        for instance in observed["instances"]:
            for port, wire in instance["ports"].items():
                if re.fullmatch(r"[\w$]+", wire):
                    links[module, wire].append((instance["module"], port, instance["line"]))
    text = str(evidence.get("message", ""))
    metrics = simulation_metrics(text)
    failures = [(row["first_time"], name) for name, row in metrics["per_signal"].items() if row["count"]]
    seeds = [name for _, name in sorted(failures, key=lambda pair: (pair[0] is None, pair[0]))]
    if not metrics["per_signal"]:
        seeds = re.findall(r"(?i)output\s+['\x60\"]?([\w$]+)", text)
    queue = deque((handoff["module_order"][-1], name, 0) for name in dict.fromkeys(seeds))
    seen, path = set(), []
    while queue and len(path) < 24:
        module, name, depth = queue.popleft()
        if (module, name) in seen or depth > 4:
            continue
        seen.add((module, name))
        edges = links[module, name]
        path.append(dict(module=module, signal=name, block=owners.get((module, name)),
                         upstream=edges[:12]))
        queue.extend((m, s, depth+1) for m,s,_ in edges[:12])
    first = metrics["first_fail_time"]
    return dict(revision=handoff["plan_revision"], protect=policy["contract_preservation"],
                top_module=handoff["module_order"][-1], modules=handoff["module_order"],
                joint_interfaces=len(handoff["module_order"]) > 1,
                initial_failure_time=first if first is not None else evidence.get("first_failure_time", evidence.get("first_fail_time")),
                initial_suspects=path,
                regions=index)


def _facts(code):
    report = analyze_rtl(code, full_module=True)
    drivers, clocks, conflicts = defaultdict(list), defaultdict(set), set()
    for a in report.assignments:
        if a.scope != "module":
            continue
        for target in a.targets:
            name = base_signal(target)
            if any(pid != a.process_id and overlaps(old, target) for old,pid in drivers[name]):
                conflicts.add(name)
            drivers[name].append((target, a.process_id))
            clocks[name].add(tuple(sorted(a.clock_events)))
    return conflicts, clocks, report.complete


def _header(code):
    text = re.sub(r"//[^\n]*|/\*.*?\*/", "", code, flags=re.S)
    match = re.search(r"\bmodule\b[^;]*;", text)
    return re.findall(r"[\w$]+|[^\s]", match[0]) if match else []


def check_patch(previous, candidate, trace, *, lint_output=None):
    """Compare against the accepted baseline. Unknown AST coverage is never a counterexample."""
    old = {p.relative_to(previous):p.read_bytes() for p in previous.rglob("*") if p.is_file()}
    new = {p.relative_to(candidate):p.read_bytes() for p in candidate.rglob("*") if p.is_file()}
    issues, uncertain = [], []
    top = trace.get("top_module") or trace.get("boundary_only")
    revised, edited, new_loops = {}, set(), []
    protected = defaultdict(set)
    for module in trace.get("modules", []):
        protected[module] = set()
    if trace.get("boundary_only"):
        protected[trace["boundary_only"]] = set()
    for region, row in trace["regions"].items():
        protected[region.split("/")[0]].update(map(base_signal, row["writes"]))
    for path in sorted(old.keys() | new.keys()):
        if old.get(path) == new.get(path):
            continue
        if path not in old or path not in new or path.suffix not in {".v", ".sv"} or path.stem not in protected:
            issues.append(f"Changed fixed header or module set: {path}")
            continue
        before, after = old[path].decode(errors="replace"), new[path].decode(errors="replace")
        modules = lambda code: re.findall(r"\bmodule\s+([\w$]+)", re.sub(r"//[^\n]*|/\*.*?\*/", "", code, flags=re.S))
        edited.add(path.stem)
        old_ports = {p.name: p for p in ansi_module_ports(before)}
        new_ports = {p.name: p for p in ansi_module_ports(after)}
        suppress = r"(?i)verilator\s+lint_off\s+UNOPTFLAT\b"
        if len(re.findall(suppress, after)) > len(re.findall(suppress, before)):
            issues.append(f"Cannot suppress combinational loop diagnostics: {path}")
        if modules(before) != modules(after) or modules(after) != [path.stem]:
            issues.append(f"Changed module identity: {path}")
        elif _header(before) != _header(after) or old_ports != new_ports:
            changed = sorted(n for n, p in new_ports.items() if p != old_ports.get(n))
            if (not trace.get("joint_interfaces") or not top or path.stem == top or not changed
                    or not compatible_signature(before, after)
                    or [n for n in new_ports if n in old_ports] != list(old_ports)
                    or any(new_ports[n].direction != p.direction for n, p in old_ports.items() if n in new_ports)
                    or any(new_ports[n].direction not in ("input", "output") for n in changed)):
                issues.append(f"Changed fixed module interface: {path}")
            else:
                revised[path.stem] = changed
        try:
            prev, a, complete_a = _facts(before)
            post, b, complete_b = _facts(after)
        except (ValueError, RuntimeError, IndexError):
            uncertain.append(str(path))
            continue
        if not (complete_a and complete_b):
            uncertain.append(str(path))
        issues.extend(f"Multiple drivers: {path}/{s}" for s in sorted(post - prev))
        for name in sorted(protected[path.stem] & a.keys()):
            if name in b and b[name] - a[name]:
                issues.append(f"Clock/reset events changed: {path}/{name}")
            elif complete_a and complete_b and name not in b:
                issues.append(f"Removed required driver: {path}/{name}")
    if revised and not issues:
        issues.extend(check_bindings(previous, candidate, top, revised, edited))
    if top and edited and not issues and (lint_output is not None or trace.get("joint_interfaces")):
        from zerorepo.rtl_impl.debug_agent.sim_reviewer import check_syntax
        top_path = next((f for f in old if f.stem == top and f.suffix in {".v", ".sv"}), None)
        if top_path is not None:
            if lint_output is None:
                _, lint_output = check_syntax(str(candidate / top_path), top_module=top)
            current = loop_warnings(lint_output)
            if current:
                _, baseline_output = check_syntax(str(previous / top_path), top_module=top)
                prior = loop_warnings(baseline_output)
                new_loops = [current[key] for key in current if key not in prior]
                issues.extend("New combinational loop (UNOPTFLAT): " + " -> ".join(path) for path in new_loops)
    return {"issues": issues, "partial_analysis": uncertain,
            "revised_ports": revised, "new_combinational_loops": new_loops}
