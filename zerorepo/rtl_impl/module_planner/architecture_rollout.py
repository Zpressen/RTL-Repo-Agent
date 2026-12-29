"""Risk scoring and bounded pilot artifacts for architecture candidates."""

from __future__ import annotations

import re

from zerorepo.rtl_impl.port_contracts import ansi_module_ports

def risk_flags(architecture, units, edges, history=None):
    module_by_unit = {unit_id: module.name for module in architecture.modules
                      for unit_id in module.responsibility_ids}
    flags = []
    cross_edges = [edge for edge in edges if module_by_unit.get(edge.producer) != module_by_unit.get(edge.consumer)]
    if cross_edges:
        flags.append({"kind": "cross_module_protocol", "count": len(cross_edges),
                      "signals": sorted({edge.signal for edge in cross_edges})})
    if any(any(token in (unit.behavior + " " + unit.protocol).lower()
              for token in ("stall", "flush", "valid", "ready", "response")) for unit in units):
        flags.append({"kind": "temporal_handshake", "count": 1})
    owners = {}
    for unit in units:
        for state in unit.owned_state_ids:
            owners.setdefault(state, []).append(unit.id)
    duplicate = {state: ids for state, ids in owners.items() if len(ids) > 1}
    if duplicate:
        flags.append({"kind": "state_owner_conflict", "states": duplicate})
    if history:
        flags.extend(history)
    return flags


def score_candidate(architecture, units, edges, history=None):
    flags = risk_flags(architecture, units, edges, history)
    return {
        "risk_score": len(flags) + sum(1 for edge in edges if edge.kind == "strong"),
        "high_risk": bool(flags),
        "flags": flags,
        "modules": [module.name for module in architecture.modules],
    }


def rollout_report(*, candidate_id, architecture, units, edges, plan_revision="", history=None):
    score = score_candidate(architecture, units, edges, history)
    module_by_unit = {unit_id: module.name for module in architecture.modules
                      for unit_id in module.responsibility_ids}
    cross_edges = [edge for edge in edges
                   if module_by_unit.get(edge.producer) != module_by_unit.get(edge.consumer)]
    protocol_clusters = {}
    for edge in cross_edges:
        protocol_clusters.setdefault(edge.signal, set()).update((edge.producer, edge.consumer))
    cluster_sizes = sorted((len(values) for values in protocol_clusters.values()), reverse=True)
    module_clusters = {
        signal: sorted({module_by_unit.get(unit_id, "") for unit_id in values if module_by_unit.get(unit_id)})
        for signal, values in protocol_clusters.items()
    }
    merge_groups = sorted({tuple(modules) for modules in module_clusters.values() if len(modules) > 1})
    recommendation = "keep_boundaries"
    if len(cross_edges) >= 8 or len(architecture.modules) >= 8:
        recommendation = "pilot_protocol_cluster_merge"
    return {
        "schema_version": "architecture_rollout_v1",
        "candidate_id": candidate_id,
        "plan_revision": plan_revision,
        "status": "pilot_pending" if score["high_risk"] else "static_pass",
        "candidate": {"modules": [module.model_dump(mode="json") for module in architecture.modules]},
        "score": score,
        "pilot_input": {
            "module_count": len(architecture.modules),
            "cross_module_edge_count": len(cross_edges),
            "protocol_cluster_count": len(protocol_clusters),
            "protocol_cluster_sizes": cluster_sizes,
            "protocol_clusters": module_clusters,
            "merge_groups": [list(group) for group in merge_groups],
            "recommendation": recommendation,
        },
        "pilot": {"compile": "pending", "protocol": "pending", "simulation": "pending"},
    }


def pilot_selection_key(report):
    """Return a deterministic boundary-risk key for candidate comparison.

    Candidate rollouts happen before concrete module headers exist, so this
    pilot uses the frozen responsibility graph as a conservative proxy.  The
    later Stage 3 pilot replaces the proxy with real header compilation and
    records the measured endpoint and adapter counts.
    """
    score = report.get("score", {})
    input_metrics = report.get("pilot_input", {})
    boundary = report.get("pilot", {}).get("boundary", {})
    if boundary:
        return (
            int(score.get("risk_score", 0)),
            int(boundary.get("unresolved_endpoints", 0)),
            int(boundary.get("parent_adapter_estimate", 0)),
            int(input_metrics.get("cross_module_edge_count", 0)),
        )
    return (
        int(score.get("risk_score", 0)),
        int(input_metrics.get("cross_module_edge_count", 0)),
        int(input_metrics.get("protocol_cluster_count", 0)),
        int(input_metrics.get("module_count", 0)),
    )


def boundary_pilot(*, architecture, units, top_module, fixed_header="", compile_fn=None):
    """Compile empty parent boundaries and child instance stubs for a candidate.

    The pilot intentionally uses inferred one-bit ports for non-top modules.
    It measures whether the proposed hierarchy can close its boundaries before
    a model spends a turn implementing module behavior.  The actual Stage 3
    headers replace these provisional ports later in the workflow.
    """
    by_id = {unit.id: unit for unit in units}
    headers = {}
    for module in architecture.modules:
        if module.name == top_module and fixed_header:
            headers[module.name] = fixed_header.strip()
            continue
        inputs, outputs = set(), set()
        for unit_id in module.responsibility_ids:
            unit = by_id.get(unit_id)
            if unit is None:
                continue
            inputs.update(unit.inputs)
            outputs.update(unit.outputs)
            if unit.clock:
                inputs.add(unit.clock)
            if unit.reset:
                inputs.add(unit.reset)
        outputs -= inputs
        def clean(name):
            value = re.sub(r"[^A-Za-z0-9_$]", "_", str(name)).strip("_")
            return value if re.match(r"^[A-Za-z_]", value) else "sig_" + value
        ports = [f"input logic {clean(name)}" for name in sorted(inputs)]
        ports.extend(f"output logic {clean(name)}" for name in sorted(outputs))
        headers[module.name] = f"module {module.name}({', '.join(ports)});"

    reports = {}
    unresolved = 0
    adapters = 0
    for module in architecture.modules:
        header = headers[module.name]
        parent_ports = {port.name for port in ansi_module_ports(header + "\nendmodule")}
        declarations, instances = [], []
        declared = set(parent_ports)
        child_interfaces = {child: headers[child] + "\nendmodule" for child in module.children if child in headers}
        for child in module.children:
            if child not in headers:
                unresolved += 1
                continue
            child_ports = ansi_module_ports(headers[child] + "\nendmodule")
            bindings = []
            for port in child_ports:
                base = port.name
                net = base if base in declared else f"{child}_{base}"
                if net not in declared:
                    declarations.append(f"logic {net};")
                    declared.add(net)
                if net not in parent_ports:
                    adapters += 1
                bindings.append(f".{base}({net})")
            instances.append(f"{child} u_{child}({', '.join(bindings)});")
        frame = "\n".join([header, *declarations, *instances, "endmodule", ""])
        if compile_fn is None:
            result = {"status": "pending", "errors": []}
        else:
            result = compile_fn(module.name, frame, child_interfaces)
        reports[module.name] = {"compile": result.get("status", "pending"),
                                "errors": list(result.get("errors", [])),
                                "header": headers[module.name],
                                "child_count": len(module.children),
                                "adapter_count": sum(1 for line in declarations if line.startswith("logic "))}
        unresolved += len(result.get("errors", []))
    return {
        "compile": "pass" if reports and all(row["compile"] == "pass" for row in reports.values()) else
                   "fail" if any(row["compile"] == "fail" for row in reports.values()) else "pending",
        "modules": reports,
        "unresolved_endpoints": unresolved,
        "parent_adapter_estimate": adapters,
    }
