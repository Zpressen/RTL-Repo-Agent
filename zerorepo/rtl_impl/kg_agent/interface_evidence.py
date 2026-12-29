"""Evidence for shared signals. Only concrete contradictions are blocking."""
import ast
from collections import defaultdict
import json
import re

from zerorepo.rtl_impl.port_contracts import ansi_module_ports


def _integer(text):
    """Conservative evaluator for preprocessed packed ranges, never evaluate RTL as Python."""
    if len(text) > 256 or not re.fullmatch(r"[0-9()+*\s-]+", text) or "**" in text:
        return None

    def value(node):
        if isinstance(node, ast.Constant) and type(node.value) is int:
            return node.value
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult)):
            a, b = value(node.left), value(node.right)
            return a + b if isinstance(node.op, ast.Add) else a - b if isinstance(node.op, ast.Sub) else a * b
        raise ValueError

    try:
        return value(ast.parse(text.strip(), mode="eval").body)
    except (ValueError, SyntaxError, RecursionError):
        return None


def width(expr):
    parts = str(expr).strip("[]").split(":")
    if len(parts) == 1:
        return _integer(parts[0])
    if len(parts) == 2:
        a, b = map(_integer, parts)
        if a is not None and b is not None:
            return abs(a - b) + 1
    return None


def port_map(header):
    return {p.name: {"direction": p.direction, "width": width(p.width) or p.width}
            for p in ansi_module_ports(header.split("endmodule")[0] + "\nendmodule")}


def different_clocks(source, destination):
    def name(clock):
        return re.sub(r"\s+\([^()]*\)$", "", clock).strip()

    a, b = name(source), name(destination)
    return a not in ("unknown", "") and b not in ("unknown", "") and a != b


def _observed_values(assignments, name):
    """Only disclose literal values, locations and usage of this port."""
    literal = r"\d+'[bBdDhH][0-9a-fA-F_]+"
    comparison = re.compile(r"\b" + re.escape(name) + r"\s*==\s*(" + literal + r")\b")
    for a in assignments:
        expr = a.get("expression", "").strip()
        if a["targets"] == [name] and re.fullmatch(literal, expr):
            yield dict(use="drive", value=expr, line=a["line"])
        for text in [expr, *a.get("conditions", [])]:
            for match in comparison.finditer(text):
                yield dict(use="compare", value=match[1], line=a["line"])


def _literal(text):
    match = re.fullmatch(r"(?:(\d+)'([bdh]))?([0-9a-f_]+)", text.strip().lower())
    if match:
        try:
            return int(match[3], {"b": 2, "d": 10, "h": 16, None: 2}[match[2]])
        except ValueError:
            pass
    return None


def interfaces(current, *, check=True, compare_peers=True):
    """Project one-hop evidence. Do not expose a peer's body or its unrelated ports."""
    owners = {u: m["name"] for m in current.get("modules", []) for u in m["responsibility_ids"]}
    units = {u["id"]: u for u in current.get("responsibilities", [])}
    ports = current.get("ports", {})
    for edge in current.get("dependencies", []):
        signal = edge["signal"]
        spec = edge.get("semantics") or {}
        source, dest = owners.get(edge["producer"]), owners.get(edge["consumer"])
        if not source or not dest or source == dest:
            continue
        summaries, conflicts, aliases = [], [], set()
        for side, module in (("producer", source), ("consumer", dest)):
            name = spec.get(side + "_port") or signal
            aliases.add(name)
            port = ports.get(module, {}).get(name)
            summary = dict(module=module, role=side, port=name, declaration=port or "unknown")
            if port:
                observations = []
                for bid, f in current.get("fragments", {}).get(module, {}).items():
                    reads, drives = name in f["observed_reads"], name in f["observed_writes"]
                    if reads or drives:
                        observations.append(dict(block=bid, reads=reads, drives=drives,
                                                 values=list(_observed_values(f["assignments"], name))[:8],
                                                 fingerprint=f["code_fingerprint"]))
                summary["observed"] = observations
                if check and isinstance(port["width"], int) and spec.get("width") and spec["width"] != port["width"]:
                    conflicts.append(f"{module}.{name} width {port['width']} expected {spec['width']}")
            summaries.append(summary)
        sizes = {s["declaration"]["width"] for s in summaries if isinstance(s["declaration"], dict)}
        if check and compare_peers and len(sizes) == 2 and all(isinstance(n, int) for n in sizes):
            conflicts.append(f"{signal} endpoint widths differ: {sorted(sizes)}")
        clocks, clock_origins = [], []
        for role, field in (("producer", "source_clock"), ("consumer", "destination_clock")):
            clock = spec.get(field, "unknown")
            if clock not in ("unknown", ""):
                clocks.append(clock)
                clock_origins.append(spec["origin"])
            else:
                inferred = units.get(edge[role], {}).get("clock")
                clocks.append(inferred or "unknown")
                clock_origins.append("responsibility" if inferred else "unknown")
        yield dict(signal=signal, aliases=sorted(aliases), producer=edge["producer"], consumer=edge["consumer"],
                   kind=edge["kind"],
                   source_module=source, destination_module=dest, neighbors=summaries,
                   source_refs=edge["source_refs"], split_condition=edge.get("split_condition", ""),
                   semantics=spec or "unknown", source_clock=clocks[0], destination_clock=clocks[1],
                   clock_origins=dict(source=clock_origins[0], destination=clock_origins[1]),
                   status="conflict" if conflicts else "unverified", conflicts=conflicts)


def endpoint_direction(role, pin, contract, children, public_ports):
    """A parent can source a child's input by forwarding its own public input."""
    peer = contract.get("destination_module" if role == "producer" else "source_module")
    if peer in children and pin in public_ports:
        return public_ports[pin]
    return "output" if role == "producer" else "input"


def boundary_errors(module, header, contracts, *, compare_peers=True, children=(), public_ports=None):
    ports = port_map(header)
    errors = []
    for c in contracts:
        spec = c["semantics"]
        for endpoint in c["neighbors"]:
            if endpoint["module"] != module:
                continue
            name, role = endpoint["port"], endpoint["role"]
            port = ports.get(name)
            explicit = isinstance(spec, dict) and spec.get(role + "_port")
            if not port:
                if explicit:
                    errors.append(f"Missing {role} port {module}.{name} for {c['signal']}")
                continue
            expected = endpoint_direction(role, name, c, children, public_ports or {})
            if explicit and port["direction"] not in (expected, "inout"):
                errors.append(f"{module}.{name} must be {expected}")
            sizes = [p["declaration"]["width"] for p in c["neighbors"] if compare_peers and p["module"] != module
                     and isinstance(p["declaration"], dict)]
            if isinstance(spec, dict):
                sizes.append(spec.get("width"))
            for size in sizes:
                if isinstance(size, int) and isinstance(port["width"], int) and size != port["width"]:
                    errors.append(f"{module}.{name} width {port['width']} expected {size} for {c['signal']}")
    return list(dict.fromkeys(errors))


def _encoding_findings(module, code):
    """Compare repeated selectors against paired branches and named equality tests."""
    clean = re.sub(r"//[^\n]*|/\*.*?\*/", "", code, flags=re.S)
    aliases = dict(re.findall(r"\bwire\s+(\w+)\s*=\s*(\w+)\s*;", clean))
    choices = defaultdict(dict)
    for match in re.finditer(r"\b(\w+)\s*\?\s*(\w+)\s*:\s*(\w+)\b", clean):
        sel, a, b = match.groups()
        a, b = aliases.get(a, a), aliases.get(b, b)
        if a != b:
            choices[sel, tuple(sorted((a, b)))][a] = clean.count("\n", 0, match.start()) + 1
    for (sel, operands), cases in choices.items():
        if len(cases) > 1:
            yield dict(kind="selector_polarity", module=module, signal=sel, branches=list(operands),
                       evidence=cases, status="pending")
    # Infer likely enum meanings from consumer predicate names. Names alone are not a proof.
    meanings = defaultdict(dict)
    constants = dict(re.findall(r"\blocalparam\s+(\w+)\s*=\s*(\d+'[bdh][\da-fA-F]+)", clean))
    for name, sel, literal in re.findall(r"\b(\w+)\s*=\s*\(?\s*(\w+)\s*==\s*(\d+'[bdh][\da-fA-F]+|\w+)\b", clean):
        raw = constants.get(literal, literal)
        match = re.fullmatch(r"\d+'([bdh])([\da-fA-F]+)", raw)
        if not match:
            continue
        try:
            val = int(match[2], {"b": 2, "d": 10, "h": 16}[match[1]])
        except ValueError:
            continue
        words = name.lower().split("_")
        if not {"is", "in", "eq"} & set(words):
            words = words[1:]
        for meaning in sorted(set(words) - {"access", "state", "phase", "seq", "cmd", "rsp",
                                            "valid", "ready", "grant", "master", "slave"}):
            if len(meaning) >= 3:
                meanings[sel, meaning][name] = val
    for (sel, meaning), cases in meanings.items():
        if len(set(cases.values())) > 1:
            yield dict(kind="encoding", module=module, signal=sel, meaning=meaning, evidence=cases, status="pending")


def reported_conflicts(code):
    for line in code.splitlines():
        match = re.fullmatch(r"\s*//\s*KG_CONFLICT\s+(.+)", line)
        if match:
            try:
                row = json.loads(match[1])
                if isinstance(row, dict) and all(isinstance(row.get(k), str) and row[k].strip()
                                                 for k in ("signal", "missing", "requirement")):
                    report = {key: row[key] for key in ("signal", "missing", "requirement", "source_ref", "quote",
                                                            "expected", "observed", "peer")
                              if isinstance(row.get(key), str)}
                    if isinstance(row.get("kind"), str):
                        report["category"] = row["kind"]
                    if isinstance(row.get("evidence_refs"), list):
                        report["evidence_refs"] = [x for x in row["evidence_refs"] if isinstance(x, str)][:8]
                    yield report
                    continue
            except ValueError:
                pass
            yield {"signal": "unknown", "missing": "Malformed KG_CONFLICT", "requirement": "unknown"}


def audit(contracts, reports, codes):
    """Use compiler-expanded declarations for direct bindings. Leave expressions to the compiler."""
    findings = []
    for c in contracts:
        spec = c["semantics"] if isinstance(c["semantics"], dict) else {}
        encodings = {_literal(s) for s in spec.get("encoding", {}).values()}
        for message in c["conflicts"]:
            findings.append(dict(kind="interface", signal=c["signal"], status="conflict", evidence=message))
        if different_clocks(c["source_clock"], c["destination_clock"]):
            findings.append(dict(kind="clock_crossing", signal=c["signal"], status="pending",
                                 evidence=[c["source_clock"], c["destination_clock"]]))
        for peer in c["neighbors"]:
            observed = reports.get(peer["module"], {}).get("observed", {})
            if encodings and None not in encodings:
                for item in _observed_values(observed.get("assignments", []), peer["port"]):
                    if _literal(item["value"]) not in encodings:
                        # A table may omit idle, reset and reserved values.
                        findings.append(dict(kind="unlisted_encoding", signal=c["signal"], module=peer["module"],
                                             source_refs=c["source_refs"], status="pending", evidence=item))
            if peer["declaration"] == "unknown":
                findings.append(dict(kind="unresolved_path", signal=c["signal"], module=peer["module"],
                                     status="pending", evidence=peer["port"]))
    for module, record in reports.items():
        observed = record["observed"]
        for inst in observed.get("instances", []):
            child = reports.get(inst["module"], {}).get("observed", {})
            for pin, net in inst["ports"].items():
                formal = width(child.get("declarations", {}).get(pin))
                actual = width(observed.get("declarations", {}).get(net))
                if formal and actual and formal != actual:
                    findings.append(dict(kind="binding_width", status="conflict", module=module,
                                         instance=inst["name"], port=pin, signal=net,
                                         formal_width=formal, connected_width=actual))
        code = codes[module]
        findings.extend(_encoding_findings(module, code))
        findings.extend(dict(kind="agent_report", status="pending", module=module, **row)
                        for row in reported_conflicts(code))
        ports = port_map(code)
        inputs = {n for n, p in ports.items() if p["direction"] == "input"}
        # A word array with no multi-bit input may be intentionally serialized.
        if re.search(r"\b(?:reg|logic)\s*\[[^]]+\]\s*\w+\s*\[", code) and inputs and all(
                ports[n]["width"] == 1 for n in inputs):
            findings.append(dict(kind="missing_payload", status="pending", module=module, signal="unknown",
                                 evidence="Word memory with scalar inputs only. Verify the serial payload path."))
        for name, p in ports.items():
            if p["direction"] == "output" and re.search(r"(?:^|_)pc$", name, re.I) and not any(
                    re.search(r"(?:^|_)pc(?:_|$)", n, re.I) for n in inputs):
                findings.append(dict(kind="state_source", status="pending", module=module, signal=name,
                                     evidence="Check PC provenance on reset and redirect. No named PC input."))
    return findings
