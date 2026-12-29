"""Host-side decisions for coordinated repository RTL. A report is a lead, not proof."""
from collections import defaultdict
import re

from zerorepo.rtl_impl.kg_agent import implementation, interface_evidence
from . import coordination
from .utils.local_repair import fingerprint

CATEGORIES = {"MISSING_PATH", "MISSING_FIELD_LAYOUT", "UNKNOWN_POLARITY", "ENCODING_CONFLICT",
              "HANDSHAKE_CONFLICT", "RESET_CONFLICT", "TEMPORAL_CONFLICT"}


def generation_order(plan):
    """Prefer ready producers. Within a feedback loop keep frozen child-before-parent order."""
    order = plan["module_order"]
    children = {m["name"]: set(m["children"]) for m in plan["decision"]["selected"]["modules"]}
    dependencies = defaultdict(set)
    for p in plan.get("shared_protocols", []):
        if route := p.get("binding"):
            for sink in route["consumers"]:
                dependencies[sink["module"]].add(route["producer"]["module"])
    # Remove only the cyclic preferences. A downstream consumer must still wait for
    # the entire producer component, even when it precedes that cycle in the plan.
    upstream = {m: dependencies[m] | children[m] for m in order}
    for mid in order:
        for m in order:
            if mid in upstream[m]:
                upstream[m].update(upstream[mid])
    external = {m: {p for p in upstream[m] if m not in upstream[p]} for m in order}
    remaining = set(order)
    result = []
    while remaining:
        ready = [m for m in order if m in remaining and not children[m] & remaining]
        chosen = next(m for m in ready if not external[m] & remaining)
        result.append(chosen)
        remaining.remove(chosen)
    return result


def ports_for(module, plan, observed):
    names = {name for p in plan["shared_protocols"] if p.get("binding")
             for name in coordination.protocol_names(p, module)}
    return {pin: item for pin, decl in interface_evidence.port_map(plan["skeletons"][module]["header"]).items()
            if pin in names and (item := implementation.project(observed, pin, decl["direction"], depth=2))}


def neighbors(module, protocols, accepted):
    rows = [implementation.public_row(row) for local, row in implementation.peer_rows(protocols, accepted)
            if local == module and row["origin"] == "observed"]
    return sorted(rows, key=lambda r: (r["role"] != "producer", not r.get("layout"), not r["constants"]))


def report_action(report, plan, module, block, sources, peers):
    """Return (decision, host-derived evidence). Never trust model-provided peer names."""
    category = report.get("category", "MISSING_PATH")
    if "category" not in report and re.search(r"\b(layout|bit offsets?|field ranges?|packing)\b",
                                              report.get("missing", ""), re.I):
        category = "MISSING_FIELD_LAYOUT"
    if category == "MISSING_PATH":
        return ("revise" if coordination.confirmed_report(report, plan, module, block, sources)
                else "pending"), {}
    signal = report["signal"]
    req = next((r for r in plan["analysis"]["requirements"] if r["id"] == report["requirement"]), None)
    if (not req or req["id"] not in block.requirement_refs or category not in CATEGORIES
            or not re.fullmatch(implementation.NAME, signal)):
        return "pending", {}
    candidates = [p for p in coordination.for_group(plan, module, [block])
                  if signal in coordination.protocol_names(p, module)]
    if len(candidates) != 1:
        return "pending", {}
    p = candidates[0]
    peer = next((v for v in peers if v["local_port"] == signal and v["role"] == "producer"), {})
    evidence = dict(modules=p["modules"], source_refs=p["source_refs"], protocol=p.get("version"),
                    binding=p.get("binding"), category=category)
    ref, quote = report.get("source_ref"), report.get("quote", "")
    source = sources.get(ref)
    cited = (ref in req["source_refs"] and isinstance(source, str) and len(quote.strip()) >= 8
             and quote in source and ref in p["source_refs"])
    if category == "MISSING_FIELD_LAYOUT":
        fields = p.get("fields", {})
        ranges = [coordination._field_range(x) for x in fields.values()]
        answered = bool(peer.get("layout") or (ranges and all(ranges)))
        absent = bool((p.get("width") or 0) > 1 and fields and not any(ranges))
        if peer.get("coverage") == "complete":
            for f in peer.get("layout", []):
                planned = coordination._field_range(fields.get(f["source"], ""))
                if planned and planned != coordination._field_range(f["range"]):
                    return "revise", dict(evidence, expected_range=planned, observed_field=f)
    elif category == "UNKNOWN_POLARITY":
        answered = bool(coordination._active_level(p.get("polarity")))
        absent = coordination._unknown(p.get("polarity"))
    else:
        keys = {"ENCODING_CONFLICT": ("symbols", "encoding"), "HANDSHAKE_CONFLICT": ("handshake",),
                "RESET_CONFLICT": ("polarity",), "TEMPORAL_CONFLICT": ("sample", "hold")}[category]
        answered = any(not coordination._unknown(p.get(k)) for k in keys)
        absent = False
        # Machine-readable opposites in a cited public requirement can disprove a frozen convention.
        if cited and signal in quote and len(p["modules"]) > 1:
            if category == "RESET_CONFLICT" and (level := coordination._active_level(p.get("polarity"))):
                opposite = "low" if level == "high" else "high"
                if re.search(rf"\b{re.escape(signal)}\b\W+(?:is\s+)?active[- ]{opposite}\b", quote, re.I):
                    return "revise", dict(evidence, expected_level=opposite, frozen_level=level)
            if category == "ENCODING_CONFLICT":
                for symbol, value in p.get("symbols", {}).items():
                    match = re.search(rf"\b{re.escape(symbol)}\s*=\s*(\d+'[bdh][0-9a-f_]+)\b", quote, re.I)
                    if match and interface_evidence._literal(match[1]) != interface_evidence._literal(value):
                        return "revise", dict(evidence, symbol=symbol, expected_value=match[1], frozen_value=value)
            if category in ("HANDSHAKE_CONFLICT", "TEMPORAL_CONFLICT"):
                for key in keys:
                    if (match := re.search(rf"\b{re.escape(signal)}\s+{key}\s*=\s*([\w! &|]+)", quote)):
                        actual = str(p.get(key, "")).replace(" ", "")
                        expected = match[1].replace(" ", "")
                        if actual and set((actual, expected)) in ({"posedge", "negedge"},
                                {"valid&&ready", "valid||ready"}, {"valid&&ready", "valid&&!ready"}):
                            return "revise", dict(evidence, expected_rule=expected, frozen_rule=actual)
    if answered:
        return "retry", dict(evidence, answer=peer if peer.get("layout") and category == "MISSING_FIELD_LAYOUT" else p)
    if absent and cited and len(p["modules"]) > 1:
        return "revise", evidence
    return "pending", evidence


def functional_errors(module, plan, observed):
    """Only hard failures with structural proof. Do not infer mandatory use from a port name."""
    ports = interface_evidence.port_map(plan["skeletons"][module]["header"])
    by_output = defaultdict(list)
    for a in observed["assignments"]:
        for target in a["targets"]:
            by_output[target.split("[")[0]].append(a)
    mandatory = {s for block in plan["skeletons"][module]["blocks"]
                 for s in (block.get("required_reads") or []) + (block.get("required_writes") or [])}
    for path in plan["interface_evidence"][module]["paths"]:
        if path["route"] == "direct" and len(path["ports"]) == 1:
            mandatory.update(path["ports"])
    reads = set(observed["reads"]) | {s.split()[-1] for a in observed["assignments"]
                                      for s in a["clock_events"] if s.split()}
    yield from protocol_errors(module, plan, observed, by_output)
    for pin, port in ports.items():
        assignments = by_output[pin]
        if port["direction"] == "output":
            if (pin in mandatory and not assignments and observed["complete"]
                    and pin not in observed.get("potential_writes", [])):
                yield f"MISSING_PATH: required output {pin} is undriven"
            if (assignments and observed.get("analysis_mode") == "ast" and all(a["targets"] == [pin] and not a.get("conditions") and
                                    re.fullmatch(r"(?i)(?:\d*)'(?:[bhd])?[xz_]+", a["expression"].strip())
                                    for a in assignments)
                    and not re.search(r"(?i)reserved|unused|dont_care", pin)):
                yield f"MISSING_PATH: output {pin} has only unknown assignments"
        elif port["direction"] == "input" and pin in mandatory and pin not in reads and observed["complete"]:
            if not any(pin in p["ports"] and p["route"] == "equivalent"
                       for p in plan["interface_evidence"][module]["paths"]):
                yield f"MISSING_PATH: required input {pin} has no behavioral use"


def protocol_errors(module, plan, observed, drivers):
    """Use only structurally complete, single-driver expressions and explicit frozen rules."""
    if not observed.get("complete"):
        return
    for p in coordination.local_definitions(module, plan.get("shared_protocols", [])):
        if p.get("symbols"):
            resolved, _ = implementation.resolve(observed)
            for symbol, literal in p["symbols"].items():
                expected = interface_evidence._literal(literal)
                if symbol in resolved and expected is not None and resolved[symbol] != expected:
                    yield f"ENCODING_CONFLICT: {symbol} is {resolved[symbol]}, expected {literal} for {p['signal']}"
        for pin in coordination.protocol_names(p, module):
            level = coordination._active_level(p.get("polarity"))
            if level and re.search(r"(?:^|_)(?:rst|reset)(?:_|$)", pin, re.I):
                for a in observed["assignments"]:
                    events = a["clock_events"]
                    if len(events) != 2 or not a["conditions"]:
                        continue
                    edge = "posedge" if level == "low" else "negedge"
                    if (f"{edge} {pin}" in events and a["conditions"][0] in (pin, "!"+pin, "~"+pin)):
                        yield f"RESET_CONFLICT: {pin} is active-{level} but {edge} controls {a['targets']}"
                        break
            rows = drivers.get(pin, [])
            if len(rows) != 1 or rows[0]["targets"] != [pin] or rows[0]["conditions"]:
                continue
            expr = rows[0]["expression"].strip()
            if expr.startswith("{"):
                fact = implementation.project(observed, pin, "output")
                for field in fact.get("layout", []):
                    expected = coordination._field_range(p.get("fields", {}).get(field["source"], ""))
                    if expected and expected != coordination._field_range(field["range"]):
                        yield f"MISSING_FIELD_LAYOUT: {pin} packs {field['source']} at {field['range']}, expected {expected}"
            rule = (p.get("handshake") or "").replace(" ", "")
            if rule.startswith(pin+"=") and rule.count("=") == 1:
                expected = rule.split("=")[1]
                match = re.fullmatch(r"(\w+)&&(\w+)", expected)
                if match and expr.replace(" ", "") in (f"{match[1]}||{match[2]}", f"{match[1]}&&!{match[2]}"):
                    yield f"HANDSHAKE_CONFLICT: {pin} uses {expr}, expected {expected}"


def group_ids(conflicts):
    result = set()
    for c in conflicts:
        route = c.get("binding") or {}
        scope = route.get("parent") or sorted(c.get("modules", [c["module"]]))
        result.add(fingerprint([c["category"], scope, route.get("net", c["signal"])]))
    return sorted(result)



def revision_resolved(issue, records, paths):
    """A preserved physical pin cannot by itself resolve a behavioral contradiction."""
    category = issue["category"]
    pin, module = issue["signal"], issue["module"]
    local = [p for p in coordination.local_definitions(module, records)
             if pin in coordination.protocol_names(p, module)]
    if not local:
        return any(r["signal"] == pin and r["requirement"] == issue["requirement"] and r["ports"]
                   and r["route"] in ("direct", "equivalent") and pin not in r["ports"] for r in paths)
    if len(local) != 1:
        return False
    p = local[0]
    if category == "MISSING_FIELD_LAYOUT":
        fields = p.get("fields", {})
        return bool(fields and all(coordination._field_range(f) for f in fields.values()))
    if category in ("RESET_CONFLICT", "UNKNOWN_POLARITY"):
        level = coordination._active_level(p.get("polarity"))
        return bool(level and level == issue.get("expected_level", level))
    if category == "ENCODING_CONFLICT":
        value = p.get("symbols", {}).get(issue.get("symbol"), "")
        return bool(value and interface_evidence._literal(value) == interface_evidence._literal(issue["expected_value"]))
    return any(issue.get("expected_rule") == str(p.get(k, "")).replace(" ", "")
               for k in ("handshake", "sample", "hold"))
