"""Repository skeleton checks and protocol bindings shared by planning and generation."""
from collections import defaultdict
from pathlib import Path
import re
from xml.etree import ElementTree as ET

from zerorepo.rtl_impl.kg_agent import interface_evidence as evidence
from zerorepo.rtl_impl.kg_agent.task_view import crosses_child_boundary
from .schemas.workflow import ResponsibilityUnit
from .utils.compact_planning import frame_symbols, order_graph
from .utils.compiler_check import check_compiler
from .utils.local_repair import fingerprint


def integration_roles(architecture, units):
    """Give structural parents their own wiring role without reassigning any child behavior."""
    modules = {m.name: m for m in architecture.modules}
    by_id = {u.id: u for u in units}
    descendants, roles = {}, {}
    for name in order_graph({n: m.children for n, m in modules.items()}):
        m = modules[name]
        children = {c: descendants[c] for c in m.children}
        scope = list(dict.fromkeys(uid for group in children.values() for uid in group))
        descendants[name] = list(dict.fromkeys([*m.responsibility_ids, *scope]))
        if m.responsibility_ids or not m.children:
            continue
        role = "integrate_" + name
        while role in by_id:
            role += "_"
        refs = list(dict.fromkeys(r for uid in scope for r in by_id[uid].requirement_ids))
        sources = list(dict.fromkeys(s for uid in scope for s in by_id[uid].source_refs))
        by_id[role] = ResponsibilityUnit(
            id=role, behavior="Connect child instances to the public boundary and each other. "
            "Preserve packet layouts, control polarity and handshake conditions. No new state.",
            requirement_ids=refs, source_refs=sources)
        roles[name] = dict(id=role, children=children, scope=scope)
        modules[name] = m.model_copy(update={"responsibility_ids": [role], "requirement_refs": refs})
    return architecture.model_copy(update={"modules": list(modules.values())}), list(by_id.values()), roles


def integration_edges(role, edges):
    """Include sibling and external connections, excluding edges internal to a single child."""
    return [e for e in edges if crosses_child_boundary(role, e)]


def bindings(module, skeleton, options, *, connections=None):
    """Elaborate only the frozen frame and instance stubs, never generated module bodies."""
    stubs = [b["instance_stub"] for b in skeleton["blocks"] if b.get("instance_stub")]
    if not stubs:
        return []
    code = "\n".join([skeleton["header"], skeleton.get("declarations", ""), *stubs, "endmodule"])
    result = check_compiler(code, **options)
    if result["status"] != "pass":
        return [dict(module=module, kind="binding_compile", status="conflict", evidence=e)
                for e in result["errors"]]
    xml = ET.parse(Path(result["evidence_directory"]) / "compiler.xml")
    modules = {m.get("name"): m for m in xml.findall("./netlist/module")}
    top = modules[module]
    widths = {t.get("id"): abs(int(t.get("left", "0")) - int(t.get("right", "0"))) + 1
              for t in xml.findall(".//typetable/basicdtype") if t.get("name") in ("logic", "bit")}
    nets = {v.get("name"): widths.get(v.get("dtype_id")) for v in top.findall("var")}
    warnings = {}
    for line in result["execution"]["stderr"].splitlines():
        hit = re.search(r"^%Warning-WIDTH\w*: .*candidate\.sv:(\d+):\d+: .*port connection '(\w+)'", line)
        if hit:
            warnings[hit[1], hit[2]] = line.split("candidate.sv:")[-1]
    findings = []
    for inst in top.iter("instance"):
        child = modules.get(inst.get("defName"))
        if child is None:
            findings.append(dict(kind="unresolved_instance", status="pending", module=module,
                                 instance=inst.get("name"), evidence=inst.get("defName")))
            continue
        name = child.get("origName", child.get("name"))
        pins = {p.get("name"): p for p in inst.findall("port")}
        for formal in child.findall("var"):
            if not formal.get("dir"):
                continue
            pin = formal.get("name")
            port = pins.get(pin)
            row = dict(module=module, peer=name, instance=inst.get("name"), port=pin)
            if port is None or not len(port):
                if formal.get("dir") in ("input", "inout"):
                    findings.append(dict(row, kind="unconnected_input", signal=pin, status="conflict"))
                continue
            line = port.get("loc").split(",")[1]
            warning = warnings.get((line, pin))
            expected = widths.get(formal.get("dtype_id"))
            ref = port[0].get("name") if port[0].tag == "varref" else None
            actual = nets.get(ref)
            if warning:
                sizes = re.search(r"expects (\d+) bits?.*generates (\d+) bits?", warning)
                net = re.search(r"VARREF '([^']+)'", warning)
                if sizes:
                    expected, actual = map(int, sizes.groups())
                if net:
                    ref = net[1]
            if warning or (actual and expected and actual != expected):
                findings.append(dict(row, kind="binding_width", signal=ref or pin,
                                     status="conflict" if expected and actual and expected != actual else "pending",
                                     formal_width=expected, connected_width=actual, line=int(line),
                                     evidence=warning or "Elaborated net and port widths differ"))
            elif not expected or (ref and not actual):
                findings.append(dict(row, kind="unresolved_width", signal=ref or pin, status="pending"))
            if connections is not None and ref and not warning and expected and actual == expected:
                connections.append((module, name, inst.get("name"), pin, formal.get("dir"), ref))
    return findings


def unconsumed_handshakes(pins, skeleton, child_evidence, previous):
    """Require a sink for a new protocol output even when the parent renames its net."""
    public = {name for name, port in evidence.port_map(skeleton.header).items()
              if port["direction"] in ("output", "inout")}
    def delivered(net, origin):
        reachable = {net}
        for _ in skeleton.blocks:
            before = len(reachable)
            for block in skeleton.blocks:
                if block.kind != "instance" and reachable.intersection(block.reads):
                    reachable.update(block.writes)
            if len(reachable) == before:
                break
        return bool(public & reachable) or any(
            sink != origin and direction == "input" and name in reachable
            for _, _, sink, _, direction, name in pins)
    errors = []
    for _, child, instance, pin, direction, net in pins:
        if direction != "output" or child not in previous:
            continue
        if pin in evidence.port_map(previous[child]):
            continue
        for protocol in child_evidence.get(child, {}).get("protocols", []):
            if (protocol["signal"] == pin and not _unknown(protocol["handshake"])
                    and not delivered(net, instance)):
                errors.append(f"blocks: incomplete interface route {instance}.{pin} drives {net} but has "
                              "no downstream consumer beyond its own feedback. Acknowledge only when "
                              "delivering the payload to another child or the public destination. "
                              f"Implement the receiving path: {protocol['handshake']}")
    return errors


def orphan_endpoint(pins, issues, previous, eligible):
    """Return just one unambiguous, newly introduced pin lacking a peer."""
    broken = {}
    for _, child, instance, pin, direction, net in pins:
        if child not in eligible or pin in evidence.port_map(previous[child]):
            continue
        undriven = direction == "input" and any(
            "lack planned drivers:" in msg and repr(net) in msg for msg in issues)
        unused = direction == "output" and any(
            msg.startswith(f"blocks: incomplete interface route {instance}.{pin} drives ") for msg in issues)
        if undriven or unused:
            broken.setdefault(child, []).append(dict(pin=pin, direction=direction, net=net))
    if len(broken) == 1:
        child, ports = next(iter(broken.items()))
        return dict(child=child, pins=ports, diagnostics=issues)


def resolved_child_routes(plan, connections):
    """Confirm a provisional child gap only through a parent route and actual peer pins."""
    resolved = {}
    for parent, info in plan["interface_evidence"].items():
        pins = [p for p in connections if p[0] == parent]
        if not pins:
            continue
        for child in {p[1] for p in pins}:
            for path in plan["interface_evidence"].get(child, {}).get("paths", []):
                if path["route"] != "missing" or not path["ports"]:
                    continue
                matches = [p for p in pins if p[1] == child and p[3] in path["ports"]]
                instances = {p[2] for p in pins if p[1] == child}
                if len(matches) != len(instances) * len(set(path["ports"])):
                    continue
                if not all(any(q[2] != p[2] and q[5] == p[5] and {p[4], q[4]} == {"output", "input"}
                               for q in pins) for p in matches):
                    continue
                nets = {p[5] for p in matches}
                if any(r["signal"] == path["signal"] and r["route"] in ("direct", "equivalent")
                       and nets.intersection(r["ports"]) for r in info["paths"]):
                    resolved[id(path)] = dict(parent=parent, connected_nets=sorted(nets))
    return resolved


def resolved_peer_reports(plan, connections, gaps):
    """Identify a sibling's duplicate report after verifying the owning module's route."""
    owners = participants(plan)
    evidence_by_module = plan["interface_evidence"]
    resolved = {}
    for issue in plan.get("interface_revision", {}).get("conflicts", []):
        if issue["kind"] != "missing_path" or not issue.get("requirement"):
            continue
        consumer = issue["module"]
        signal, requirement = issue["signal"], issue["requirement"]
        requirement_owners = {owners[unit["id"]] for unit in plan["units"]
                              if requirement in unit["requirement_ids"]}
        if consumer not in requirement_owners:
            continue
        for parent, info in evidence_by_module.items():
            pins = [pin for pin in connections if pin[0] == parent]
            instances = {pin[2] for pin in pins if pin[1] == consumer}
            if not instances:
                continue
            parent_nets = {net for row in info["paths"] if row["signal"] == signal
                           and row["requirement"] == requirement and row["route"] in ("direct", "equivalent")
                           for net in row["ports"]}
            for route in evidence_by_module[consumer]["paths"]:
                if (route["signal"], route["requirement"]) != (signal, requirement):
                    continue
                if route["route"] not in ("direct", "equivalent") or not route["ports"]:
                    continue
                expected = {(instance, port) for instance in instances for port in route["ports"]}
                matches = [pin for pin in pins if pin[1] == consumer
                           and (pin[2], pin[3]) in expected and pin[4] == "input" and pin[5] in parent_nets]
                if {(pin[2], pin[3]) for pin in matches} != expected:
                    continue
                nets = {pin[5] for pin in matches}
                drivers = {net: [pin for pin in pins if pin[4] == "output" and pin[5] == net] for net in nets}
                if any(len(found) != 1 or found[0][1] == consumer for found in drivers.values()):
                    continue
                participants_on_route = {pin[1] for pin in pins if pin[5] in nets}
                siblings = {pin[1] for pin in pins} - participants_on_route - requirement_owners
                for module, path, _ in gaps:
                    if (module in siblings and (path["signal"], path["requirement"]) == (signal, requirement)
                            and set(path["ports"]) <= nets
                            and set(path["source_refs"]) & set(route["source_refs"])):
                        resolved[id(path)] = dict(parent=parent, consumer=consumer, connected_nets=sorted(nets))
    return resolved


def revision_sources(context, plan, references):
    """Authorize citations from the revised boundary, independently of functional ownership."""
    revision = context["interface_revision"]
    refs = {s for row in [*context["dependencies"], *revision["protocols"]] for s in row["source_refs"]}
    refs.update(s for group in context.get("neighbor_protocols", {}).values() for p in group for s in p["source_refs"])
    local = {revision["module"], *context.get("module", {}).get("children", [])}
    affected = {c["requirement"] for c in revision["conflicts"] if "requirement" in c and
                (c["module"] in local or refs.intersection(c.get("source_refs", [])))}
    requirements = [r for r in plan["analysis"]["requirements"] if r["id"] in affected]
    refs.update(s for r in requirements for s in r["source_refs"])
    return {"requirements": requirements, "sources": {s: references[s] for s in sorted(refs) if s in references}}


def path_errors(info, context):
    errors = []
    supplement = context.get("revision_evidence", {})
    refs = set(context.get("sources", {})) | set(supplement.get("sources", {}))
    requirements = {r for u in context["responsibilities"] for r in u["requirement_ids"]}
    requirements.update(r["id"] for r in supplement.get("requirements", []))
    for p in info["paths"] + info["protocols"]:
        # Neighbor citations belong to the supplied signal, not every path in the module.
        permitted = refs | set(context.get("protocol_sources", {}).get(p["signal"], {}))
        if extra := sorted(set(p["source_refs"]) - permitted):
            errors.append(
                f"Invalid source IDs {extra} for {p['signal']}. Cite only excerpts in sources. "
                f"Allowed source IDs for this context are {sorted(permitted)}.")
        if p.get("requirement", "") not in requirements | {""}:
            errors.append(f"Invalid requirement {p['requirement']} for {p['signal']}")
    sources = {r["id"]: set(r["source_refs"]) for r in
               [*context.get("requirements", []), *supplement.get("requirements", [])]}
    for path in info["paths"]:
        if path["requirement"] in sources and not sources[path["requirement"]].intersection(path["source_refs"]):
            errors.append(f"Path {path['signal']} needs a source linked to {path['requirement']}: "
                          f"{sorted(sources[path['requirement']] & refs)}")
    for p in info["protocols"]:
        for symbol, literal in p["symbols"].items():
            n = evidence._literal(literal)
            size = re.fullmatch(r"(\d+)'[bBdDhH][\da-fA-F_]+", literal)
            if (not re.fullmatch(r"[01]+", literal) and not size or n is None
                    or n.bit_length() > p["width"] or size and size[1] != str(p["width"])):
                errors.append(f"Invalid encoding {symbol} for {p['signal']} width {p['width']}. "
                              "Use a separate protocol for a narrower field's symbols.")
    return errors


def parent_route_errors(info, context):
    """Give the parent a chance to fix missing routes before freezing its response."""
    revision = context["interface_revision"]
    required = {(row["signal"], row["requirement"]) for row in revision["conflicts"]
                if row["module"] == revision["module"] and row["kind"] in ("missing_path", "agent_report")}
    paths = info["paths"]
    resolved = {(p["signal"], p["requirement"]) for p in paths
                if p["route"] in ("direct", "equivalent") and p["ports"]}
    missing = {(p["signal"], p["requirement"]) for p in paths if p["route"] == "missing"}
    return [f"blocks: incomplete interface route {signal} for {rid}. Provide the actual producer, "
            "consumer and adapter in the blocks and a direct or equivalent evidence path with this "
            "exact signal and requirement. Reconcile any stale missing entries."
            for signal, rid in sorted(missing | (required - resolved))]


def participants(plan):
    return {u: m["name"] for m in plan["decision"]["selected"]["modules"] for u in m["responsibility_ids"]}


def _active_level(value):
    match = re.fullmatch(r"active[-_ ]?(high|low)(?:[-_ ]level)?", (value or "").strip(), re.I)
    return match[1].lower() if match else None


def _protocol_difference(field, old, value):
    if field == "handshake":
        return "pending"
    if field == "polarity":
        levels = {_active_level(v) for v in (old, value)}
        if None in levels:
            return "pending"
        if len(levels) == 1:
            return None
    return "conflict"


def _field_range(text):
    """Only compare literal slices. Symbolic expressions and field prose need review."""
    match = re.match(r"^\s*(?:\[\s*(\d+)\s*(?::\s*(\d+))?\s*\]|(\d+)\s*:\s*(\d+)\s*$)", text)
    if match:
        high = int(match[1] or match[3])
        return high, int(match[2] or match[4] or high)


def _direct_routes(connections, issues):
    """Module contracts cannot distinguish two instances wired to different nets."""
    def endpoint(pin):
        return dict(module=pin[0], instance=pin[1], port=pin[2])

    nets, locations = defaultdict(list), defaultdict(set)
    for parent, module, instance, pin, direction, net in connections:
        nets[parent, net].append((module, instance, pin, direction))
        locations[module, pin].add((parent, net))
    for (parent, net), pins in sorted(nets.items()):
        drivers = [p for p in pins if p[3] == "output"]
        sinks = [p for p in pins if p[3] == "input"]
        if not drivers or not sinks:
            continue
        if (len(drivers) != 1 or len(sinks) + 1 != len(pins)
                or any(len(locations[m, pin]) > 1 for m, _, pin, _ in pins)):
            issues.append(dict(kind="ambiguous_binding", module=parent, signal=net, status="pending"))
            continue

        consumers = [endpoint(p) for p in sorted(sinks) if p[1] != drivers[0][1]]
        if consumers:
            yield dict(parent=parent, net=net, producer=endpoint(drivers[0]), consumers=consumers)


def _route_protocols(records, owners, connections, issues):
    """Bind exact formal pins. Preserve edge-specific timing for different sinks."""
    edges = defaultdict(list)
    for key, row in records.items():
        source, dest, signal = key
        edges[owners[source], row.get("producer_port") or signal,
              owners[dest], row.get("consumer_port") or signal].append(key)
    for route in _direct_routes(connections, issues):
        src, sinks = route["producer"], route["consumers"]
        matched = [key for dst in sinks for key in edges[
            src["module"], src["port"], dst["module"], dst["port"]]]
        matched = list(dict.fromkeys(matched))
        if len(matched) == 1 and len(sinks) == 1:
            row = records[matched[0]]
        else:
            modules = sorted({p["module"] for p in [src, *sinks]})
            row = dict(signal=route["net"], modules=modules, source_refs=[])
            if matched:
                # Do not apply one consumer's clock, hold or split condition to another.
                row["edge_contracts"] = [records.pop(key) for key in matched]
                for edge in row["edge_contracts"]:
                    modules.extend(m for m in edge["modules"] if m not in modules)
            records[route["parent"], route["net"]] = row
        row["binding"] = route


def protocol_names(row, module):
    """Names visible in this module's RTL, independent of the abstract edge name."""
    if route := row.get("binding"):
        names = {p["port"] for p in [route["producer"], *route["consumers"]] if p["module"] == module}
        if module == route["parent"]:
            names.add(route["net"])
        return names
    return {row["signal"], row.get("producer_port"), row.get("consumer_port")} - {None}


def _unknown(value):
    return not value or (isinstance(value, str) and bool(re.match(r"^\s*unknown\b", value, re.I)))


def protocols(plan, connections=()):
    """Combine planned dependencies with compiler-confirmed sibling connections."""
    owners = participants(plan)
    records, issues = {}, []
    for edge in plan["edges"]:
        modules = sorted({owners[edge[k]] for k in ("producer", "consumer")})
        spec = edge.get("semantics") or {}
        key = (edge["producer"], edge["consumer"], edge["signal"])
        for parent, role in plan["decision"].get("integration_roles", {}).items():
            if crosses_child_boundary(role, edge):
                modules.append(parent)
        records[key] = dict(signal=edge["signal"], modules=modules, source_refs=edge["source_refs"],
                            responsibilities=[edge["producer"], edge["consumer"]],
                            split_condition=edge.get("split_condition", ""), **spec)
    _route_protocols(records, owners, connections, issues)
    by_pin, aliases, drivers = defaultdict(list), defaultdict(list), set()
    for row in records.values():
        for module in row["modules"]:
            for name in protocol_names(row, module):
                by_pin[module, name].append(row)
        if route := row.get("binding"):
            src = route["producer"]
            drivers.add((src["module"], src["port"]))
            if route["parent"] not in row["modules"]:
                by_pin[route["parent"], route["net"]].append(row)
            # Evidence may cite the logical edge even when both formal ports were renamed.
            for edge in row.get("edge_contracts", [row]):
                if not edge.get("responsibilities"):
                    continue
                for module in edge["modules"]:
                    group = aliases[module, edge["signal"]]
                    if row not in group:
                        group.append(row)
                drivers.add((src["module"], edge["signal"]))
        for edge in row.get("edge_contracts", []):
            _merge_protocol(row, owners[edge["responsibilities"][0]], edge, issues, wire_only=True)

    # Prefer the driver for wire conventions, independent of architecture traversal order.
    items = [(m, item) for m, info in plan["interface_evidence"].items() for item in info["protocols"]]
    for module, item in sorted(items, key=lambda pair: (pair[0], pair[1]["signal"]) not in drivers):
        signal = item["signal"]
        matching = by_pin[module, signal] or aliases[module, signal]
        if not matching:
            row = dict(signal=signal, modules=[module])
            records[(module,), signal] = row
            matching.append(row)
        for row in matching:
            if module not in row["modules"]:
                row["modules"].append(module)
            _merge_protocol(row, module, item, issues)
            if ((route := row.get("binding")) and route["producer"]["module"] == module
                    and _active_level(item.get("polarity"))):
                route["producer"]["polarity_source_refs"] = item["source_refs"]
    for row in records.values():
        if "binding" in row and not row.get("source_refs"):
            issues.append(dict(kind="missing_protocol", module=row["binding"]["parent"],
                               signal=row["signal"], modules=row["modules"], status="pending"))
        for edge in row.get("edge_contracts", [row]):
            _check_encoding(row, edge, issues)
        # Lowercase semantic labels such as "wait" can be HDL keywords or port
        # names. Give them one wire-specific RTL name at both endpoints.
        if symbols := row.get("symbols"):
            identifiers = {}
            for name, value in symbols.items():
                identifier = name
                if name.islower():
                    signal = re.sub(r"[^A-Za-z0-9_$]", "_", row["signal"])
                    identifier = f"KG_{signal}_{name}"
                    while identifier in symbols:
                        identifier = "KG_" + identifier
                identifiers[identifier] = value
            row["symbols"] = identifiers
    return list(records.values()), issues


def _merge_protocol(row, module, item, issues, *, wire_only=False):
    signal = item["signal"]
    row["source_refs"] = sorted(set(row.get("source_refs", [])) | set(item["source_refs"]))
    for field in ("width", "polarity", "handshake", "symbols", "fields"):
        value = item.get(field)
        old = row.get(field)
        if _unknown(value) or (wire_only and field == "handshake"):
            continue
        if field == "fields" and old:
            merged = dict(old)
            for key, description in value.items():
                previous = old.get(key)
                left, right = _field_range(previous or ""), _field_range(description)
                if previous and previous != description and not (left and left == right):
                    issues.append(dict(kind="protocol_mismatch", module=module, modules=row["modules"],
                                       signal=signal, field=field, name=key, expected=previous,
                                       actual=description, source_refs=row["source_refs"],
                                       status="conflict" if left and right else "pending"))
                if not previous or (not left and right):
                    merged[key] = description
            row[field] = merged
            continue
        if field == "symbols" and old:
            if all(evidence._literal(old[k]) == evidence._literal(value[k]) for k in old.keys() & value.keys()):
                row[field] = {**old, **value}
                continue
        if not _unknown(old) and old != value:
            if status := _protocol_difference(field, old, value):
                issues.append(dict(kind="protocol_mismatch", signal=signal, module=module,
                                   modules=row["modules"], field=field, expected=old, actual=value,
                                   source_refs=row["source_refs"], status=status))
        else:
            row[field] = value


def _check_encoding(row, edge, issues):
    # A specification may use a descriptive key instead of an RTL identifier.
    def field_width(description):
        match = re.search(r"\[(\d+)\s*:\s*(\d+)\]", str(description))
        return abs(int(match.group(1)) - int(match.group(2))) + 1 if match else None

    bus_width = row.get("width")
    for key, literal in edge.get("encoding", {}).items():
        symbols = row.get("symbols", {})
        field_match = re.match(r"([^.:]+)[.:]([^.:]+)$", str(key))
        field = row.get("fields", {}).get(field_match.group(1)) if field_match else None
        width = field_width(field) if field else bus_width
        exact = [s for s in symbols if s.lower() == key.lower()]
        qualified = [s for s in symbols if s.lower().endswith("_" + key.lower())]
        # FAULT must never match NO_FAULT when both symbols are present.
        for symbol in exact or (qualified if len(qualified) == 1 else []):
            value = symbols[symbol]
            if width and evidence._literal(value) is not None:
                literal_value = evidence._literal(value)
                if literal_value.bit_length() > width:
                    issues.append(dict(kind="encoding_width", module=row["modules"][0], modules=row["modules"],
                                       signal=row["signal"], symbol=symbol, expected_width=width,
                                       actual=value, source_refs=row["source_refs"], status="pending"))
                    continue
            if evidence._literal(literal) is not None and evidence._literal(value) != evidence._literal(literal):
                issues.append(dict(kind="encoding_conflict", module=row["modules"][0], modules=row["modules"],
                                   signal=row["signal"], symbol=symbol, expected=literal, actual=value,
                                   source_refs=row["source_refs"], status="conflict"))


def source_risks(plan, ports):
    """Conservative prompts for omitted flows, including plans predating path evidence."""
    owners = participants(plan)
    requirements = {r["id"]: r["text"] for r in plan.get("analysis", {}).get("requirements", [])}
    for unit in plan["units"]:
        module = owners[unit["id"]]
        summary = " ".join([unit["behavior"], *(requirements.get(i, "") for i in unit["requirement_ids"])])
        inputs = {k: v for k, v in ports[module].items() if v["direction"] == "input"}
        if by_unit := [b for b in plan["skeletons"][module]["blocks"] if unit["id"] in b["responsibility_ids"]]:
            reads = {s for b in by_unit for s in b["reads"]}
        else:
            reads = set(inputs)
        paths = plan["interface_evidence"][module]["paths"]
        tests = [
            ("payload", bool(inputs) and all(v["width"] == 1 for v in inputs.values())
             and re.search(r"\b(?:queue|memory|RAM|FIFO)\b", summary, re.I)
             and re.search(r"\b\d+[- ]bit\b", summary, re.I)),
            ("pc", any(re.search(r"(?:^|_)pc$", s, re.I) for s in unit["outputs"])
             and not any(re.search(r"(?:^|_)pc(?:_|$)", s, re.I) for s in reads)),
            ("base_address", re.search(r"\bDMA\b", summary, re.I)
             and any(re.search("adr|addr", s, re.I) for s in unit["outputs"])
             and not any(re.search("adr|addr|base|descriptor", s, re.I) for s in unit["inputs"])),
        ]
        for signal, risk in tests:
            if risk and not any(p["route"] in ("direct", "equivalent") and p["signal"] == signal for p in paths):
                yield dict(kind="source_review", signal=signal, module=module, status="pending",
                           responsibility=unit["id"], requirements=unit["requirement_ids"],
                           source_refs=unit["source_refs"], evidence="Verify origin or equivalent data path")


def local_definitions(module, records):
    return [r for r in records if module in r["modules"]]


def constants(module, records):
    symbols, issues = {}, []
    for row in local_definitions(module, records):
        for name, literal in row.get("symbols", {}).items():
            value = (row["width"], evidence._literal(literal))
            if name in symbols and symbols[name] != value:
                issues.append(dict(module=module, signal=row["signal"], kind="symbol_collision",
                                   evidence=name, status="conflict"))
            symbols[name] = value
    return [f"localparam [{size-1}:0] {name} = {size}'d{value};"
            for name, (size, value) in sorted(symbols.items())], issues


def _internal_routes(plan, module, skeleton):
    """Identify local dependency nets with a planned writer and every required reader."""
    owners = participants(plan)
    edges = defaultdict(list)
    for edge in plan["edges"]:
        if module in (owners[edge["producer"]], owners[edge["consumer"]]):
            edges[edge["signal"]].append(edge)
    if not edges:
        return set()
    writes, reads = defaultdict(set), defaultdict(set)
    for block in skeleton["blocks"]:
        for uid in block.get("responsibility_ids", []):
            writes[uid].update(block.get("writes", []))
            reads[uid].update(block.get("reads", []))
            for event in block.get("clock_events", []):
                if match := re.fullmatch(r"(?:posedge|negedge) (\w+)", event):
                    reads[uid].add(match[1])
    local = {name for name, links in edges.items()
             if all(name in writes[e["producer"]] and name in reads[e["consumer"]]
                    and owners[e["producer"]] == owners[e["consumer"]] == module for e in links)}
    if not local:
        return set()
    frame = skeleton["header"] + "\n" + skeleton.get("declarations", "") + "\nendmodule"
    return local & frame_symbols(frame)


def assess(plan, compiler_options, *, public_ports=None):
    """Collect independent plan-time evidence. No assembly reports or implementation files."""
    modules = plan["decision"]["selected"]["modules"]
    connections, findings, options = [], [], {}
    for item in modules:
        name = item["name"]
        skeleton = plan["skeletons"][name]
        if name in plan.get("original_declarations", {}):
            skeleton["declarations"] = plan["original_declarations"][name]
        children = {child: plan["interfaces"][child] for child in item["children"]}
        options[name] = compiler_options(children, f"plan/state/compiler/{name}/freeze")
        findings.extend(bindings(name, skeleton, options[name], connections=connections))
    records, protocol_issues = protocols(plan, connections)
    findings.extend(protocol_issues)
    ports = {m: evidence.port_map(s["header"]) for m, s in plan["skeletons"].items()}
    by_module = {m["name"]: m for m in modules}
    findings.extend(source_risks(plan, ports))
    gaps = []
    for module, info in plan["interface_evidence"].items():
        signals = ports[module].keys()
        local = set()
        if by_module[module]["children"]:
            sk = plan["skeletons"][module]
            signals = frame_symbols(sk["header"] + "\n" + sk["declarations"] + "\nendmodule")
        elif any(set(p["ports"]) - signals for p in info["paths"]):
            local = _internal_routes(plan, module, plan["skeletons"][module])
        for path in info["paths"]:
            missing = sorted(set(path["ports"]) - signals)
            if path["signal"] in local:
                missing = [pin for pin in missing if pin != path["signal"]]
            # A direct route with no public ports is valid when the host has
            # proved that both responsibilities are local to the same module.
            # It remains a gap only when that proof is absent.
            if path["route"] == "missing" or missing or (
                    path["route"] == "direct" and not path["ports"] and path["signal"] not in local):
                gaps.append((module, path, missing))
            elif path["route"] == "unknown":
                findings.append(dict(path, kind="unresolved_path", module=module, status="pending"))
    for item in modules:
        name = item["name"]
        skeleton = plan["skeletons"][name]
        declarations, errors = constants(name, records)
        findings.extend(errors)
        if declarations:
            existing = set(re.findall(r"\blocalparam\s+(?:\[[^\]]+\]\s+)?([A-Za-z_]\w*)",
                                      skeleton.get("declarations", "")))
            declarations = [line for line in declarations
                            if (match := re.search(r"\blocalparam\s+(?:\[[^\]]+\]\s+)?([A-Za-z_]\w*)", line))
                            and match.group(1) not in existing]
            if declarations:
                skeleton["declarations"] = "\n".join([skeleton["declarations"], *declarations])
            stubs = [b["instance_stub"] for b in skeleton["blocks"] if b.get("instance_stub")]
            frame = "\n".join([skeleton["header"], skeleton["declarations"], *stubs, "endmodule"])
            check = check_compiler(frame, **options[name])
            findings.extend(dict(kind="protocol_declaration", module=name, evidence=e, status="conflict")
                            for e in check["errors"])
    resolved = resolved_child_routes(plan, connections) if plan.get("interface_revision") else {}
    peer_reports = resolved_peer_reports(plan, connections, gaps)
    for module, path, missing in gaps:
        if not missing and id(path) in resolved:
            findings.append(dict(path, kind="connected_child_path", module=module,
                                 status="pending", **resolved[id(path)]))
        elif id(path) in peer_reports:
            findings.append(dict(path, kind="connected_peer_path", module=module,
                                 status="pending", **peer_reports[id(path)]))
        else:
            findings.append(dict(path, kind="missing_path", module=module, status="conflict",
                                 missing_ports=missing))
    edges = list(evidence.interfaces(dict(modules=modules, responsibilities=plan["units"],
                                          dependencies=plan["edges"], ports=ports)))
    for edge in edges:
        for endpoint in edge["neighbors"]:
            module = endpoint["module"]
            paths = plan["interface_evidence"][module]["paths"]
            mapped = any(p["signal"] in edge["aliases"] and p["route"] in ("direct", "equivalent") for p in paths)
            spec = edge["semantics"] if isinstance(edge["semantics"], dict) else {}
            required = spec.get(endpoint["role"] + "_port")
            if endpoint["declaration"] == "unknown" and not mapped:
                findings.append(dict(kind="unresolved_path", module=module, signal=edge["signal"],
                                     status="conflict" if required else "pending", evidence=endpoint["port"],
                                     source_refs=edge["source_refs"]))
            elif required and isinstance(endpoint["declaration"], dict):
                public = public_ports if public_ports and module == plan.get("analysis", {}).get("top_module") else {}
                expected = evidence.endpoint_direction(endpoint["role"], required, edge,
                                                       by_module[module]["children"], public)
                actual = endpoint["declaration"]["direction"]
                if actual not in (expected, "inout"):
                    findings.append(dict(kind="port_direction", module=module, signal=edge["signal"],
                                         status="conflict", port=required, expected=expected, actual=actual,
                                         source_refs=edge["source_refs"]))
        if evidence.different_clocks(edge["source_clock"], edge["destination_clock"]):
            findings.append(dict(kind="clock_crossing", module=edge["source_module"], peer=edge["destination_module"],
                                 signal=edge["signal"], status="pending", source_refs=edge["source_refs"]))
    for row in records:
        for module in row["modules"]:
            for name in sorted(protocol_names(row, module)):
                width = ports[module].get(name, {}).get("width")
                if row.get("width") and isinstance(width, int) and width != row["width"]:
                    findings.append(dict(kind="protocol_width", module=module, signal=name, status="conflict",
                                         expected=row["width"], actual=width, source_refs=row["source_refs"]))
                elif row.get("width") and width is not None and not isinstance(width, int):
                    findings.append(dict(kind="unresolved_width", module=module, signal=name, status="pending",
                                         expected=row["width"], actual=width, source_refs=row["source_refs"]))
    for f in findings:
        f.setdefault("requirements", [f["requirement"]] if "requirement" in f else
                     by_module[f["module"]]["requirement_refs"])
    for row in records:
        row["version"] = fingerprint(row)
    return records, findings


def inherited_controls(plan, module, records):
    """Attach driver evidence only where the receiving endpoint lacks a polarity."""
    local = {p["signal"]: p for p in plan["interface_evidence"][module]["protocols"]}
    for row in records:
        route = row.get("binding")
        if not route or not route["producer"].get("polarity_source_refs"):
            continue
        for sink in route["consumers"]:
            pin = sink["port"]
            if sink["module"] == module and _unknown(local.get(pin, {}).get("polarity")):
                yield pin, route["producer"]["polarity_source_refs"]


def for_group(plan, module, blocks):
    names = {s for b in blocks for s in b.reads + b.writes}
    units = {u for b in blocks for u in b.responsibility_ids}
    return [p for p in local_definitions(module, plan.get("shared_protocols", []))
            if (not p.get("responsibilities") and not p.get("binding"))
            or names & protocol_names(p, module)
            or any(units.intersection(e.get("responsibilities", [])) for e in p.get("edge_contracts", [p]))]


def implementation_errors(code, records, *, module=None):
    """Enforce the frozen symbol convention for declarations and simple selectors."""
    clean = re.sub(r"//[^\n]*|/\*.*?\*/", "", code, flags=re.S)
    issues = []
    for p in records:
        symbols = {}
        for key, value in p.get("symbols", {}).items():
            symbols.setdefault(evidence._literal(value), key)
        if not symbols:
            continue
        for pin in sorted(protocol_names(p, module) if module and p.get("binding") else {p["signal"]}):
            name = re.escape(pin)
            for match in re.finditer(rf"\b{name}\s*(?:===?|!==?|<=|=)\s*(\d+'[bBdDhH][0-9a-fA-F_]+)\s*(?=[;)&|?:,])", clean):
                if symbol := symbols.get(evidence._literal(match[1])):
                    issues.append(f"Use shared protocol symbol {symbol} for {pin} instead of {match[1]}")
            if p["width"] == 1 and len(symbols) == 2 and re.search(rf"\b{name}\s*\?", clean):
                issues.append(f"Select {pin} with an explicit comparison to a frozen target symbol")
        for symbol in p.get("symbols", {}):
            if re.search(r"\b(?:localparam|parameter)\b[^;]*\b" + re.escape(symbol) + r"\s*=", clean):
                issues.append(f"Shared protocol symbol {symbol} must use the frozen declaration")
    return issues


def revision_scope(plan, conflicts):
    """Restrict edits to the cited boundary, its immediate participants and integrating ancestors."""
    owners = participants(plan)
    modules = plan["decision"]["selected"]["modules"]
    affected, groups = set(), set()
    for issue in conflicts:
        direct = {issue["module"], *issue.get("modules", [])}
        if issue.get("peer"):
            direct.add(issue["peer"])
        target = issue["module"]
        local = {u["id"] for u in plan["units"] if owners[u["id"]] == target
                 and issue.get("requirement") in u["requirement_ids"]}
        for edge in plan["edges"]:
            ends = {owners[edge["producer"]], owners[edge["consumer"]]}
            if issue.get("signal") == edge["signal"] and target in ends:
                direct.update(ends)
            elif (issue["kind"] in ("agent_report", "missing_path") and edge["consumer"] in local
                  and (edge["kind"] == "data" or set(edge["source_refs"]) & set(issue.get("source_refs", [])))):
                direct.update(ends)
        affected.update(direct)
        groups.add(fingerprint([sorted(direct), issue.get("requirement") or issue.get("signal", issue["kind"])]))
    for name in plan["module_order"]:
        if any(name == m["name"] and affected.intersection(m["children"]) for m in modules):
            affected.add(name)
    return sorted(affected), sorted(groups)


def check_preservation(old, new, affected, error):
    top = old["module_order"][-1]
    if old["skeletons"][top]["header"].strip() != new["skeletons"][top]["header"].strip():
        raise error("An internal interface revision cannot change the public top header")
    for name in affected:
        def owners(plan):
            return {state: b["id"] for b in plan["skeletons"][name]["blocks"] for state in b["owned_state_ids"]}
        if owners(old) != owners(new):
            raise error(f"Internal revision changed state ownership in {name}")


def confirmed_report(report, plan, module, block, sources):
    """A model comment alone cannot authorize replanning."""
    req = next((r for r in plan["analysis"]["requirements"] if r["id"] == report["requirement"]), None)
    if not req or req["id"] not in block.requirement_refs:
        return False
    signal = report["signal"]
    if not re.fullmatch(r"[a-zA-Z_][\w$]*", signal):
        return False
    paths = plan["interface_evidence"][module]["paths"]
    if any(p["requirement"] == req["id"] and p["signal"] == signal and
           p["route"] in ("direct", "equivalent") for p in paths):
        return False
    ports = evidence.port_map(plan["skeletons"][module]["header"])
    if signal in ports:
        return False
    refs = req["source_refs"]
    quote, ref = report.get("quote", ""), report.get("source_ref", "")
    if ref or quote:
        if ref not in refs or len(quote.strip()) < 8 or quote not in sources.get(ref, ""):
            return False
    # Only confirm an absent explicitly named dependency, or a cited payload in the actual specification.
    return (any(r["signal"] == signal and len(r["modules"]) > 1
                and not {r.get("producer_port"), r.get("consumer_port")}.intersection(ports)
                for r in for_group(plan, module, [block]))
            or bool(quote and any(r["kind"] == "source_review" and r["module"] == module and
                                    r["signal"] == signal and req["id"] in r["requirements"]
                                    for r in plan["pending_checks"]))
            or bool(quote and re.search(r"\b" + re.escape(signal) + r"\b", quote, re.I)))


def retry_limits(attempts, module):
    """Shrink only the unfinished part of each timed-out group, preserving unrelated groups."""
    limits = {}
    for row in attempts:
        if row.get("reason") != "timeout":
            continue
        delivered = set(row.get("delivered_outputs", []))
        for key, path in zip(row["keys"], row.get("outputs", [])):
            if key.startswith(f"stage5/{module}/") and path not in delivered:
                bid = key.rsplit("/", 1)[-1]
                limit = 1 if row.get("recovery") else max(1, (len(row["keys"]) + 1) // 2)
                limits[bid] = min(limits.get(bid, limit), limit)
    return limits


def recheck(plan, reports):
    """Record structural evidence separately from any still-unverified timing obligation."""
    rows = []
    for check in plan["pending_checks"]:
        observed = reports[check["module"]]["observed"]
        signal = check.get("signal")
        use = {"read": signal in observed.get("reads", []), "driven": signal in observed.get("writes", []),
               "complete": observed.get("complete", False)}
        rows.append(dict(check, assembly_observation=use))
    for module, record in reports.items():
        observed = record["observed"]
        if not observed.get("complete"):
            rows.append(dict(module=module, kind="incomplete_structure", status="pending"))
        reads = set(observed.get("reads", []))
        reads.update(event.split()[-1] for a in observed.get("assignments", [])
                     for event in a.get("clock_events", []) if event.split())
        for p in local_definitions(module, plan["shared_protocols"]):
            if route := p.get("binding"):
                for sink in route["consumers"]:
                    if sink["module"] == module and sink["port"] not in reads:
                        rows.append(dict(kind="unobserved_consumer", module=module, signal=sink["port"],
                                         binding=route, version=p["version"], source_refs=p["source_refs"],
                                         complete=observed.get("complete", False), status="pending"))
            allowed = {evidence._literal(v) for v in p.get("symbols", {}).values()}
            if not allowed:
                continue
            names = protocol_names(p, module) if p.get("binding") else [p["signal"]]
            for name in sorted(names):
                for item in evidence._observed_values(observed.get("assignments", []), name):
                    if evidence._literal(item["value"]) not in allowed:
                        rows.append(dict(module=module, signal=name, kind="unlisted_encoding",
                                         evidence=item, status="pending", source_refs=p["source_refs"]))
    return rows
