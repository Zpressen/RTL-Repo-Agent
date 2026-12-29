"""Bounded port evidence from compiler-preprocessed, accepted ASTs only."""
import ast
import json
import re
from collections import defaultdict

from .interface_evidence import width, _observed_values

NAME = r"[A-Za-z_][\w$]*"
LITERAL = re.compile(r"(\d+)'([sS]?)([bBoOdDhH])([a-fA-F0-9_]+)")


def constant(text, constants):
    """Evaluate a conservative subset. Reject ambiguous sizing, overflow and X/Z."""
    if len(text) > 240:
        return None

    # Avoid silently widening self-sized arithmetic. Without an elaborated type
    # we only evaluate an isolated sized literal or plain integer arithmetic.
    if LITERAL.search(text) and not LITERAL.fullmatch(text.strip()):
        return None

    def literal(m):
        size, signed, base, digits = m.groups()
        n = int(size)
        if not 1 <= n <= 256:
            raise ValueError
        value = int(digits.replace("_", ""), dict(b=2, o=8, d=10, h=16)[base.lower()])
        if value.bit_length() > n:
            raise ValueError
        if signed and value >= 1 << (n - 1):
            value -= 1 << n
        return f"({value})"

    def number(node):
        if isinstance(node, ast.Constant) and type(node.value) is int:
            v = node.value
        elif isinstance(node, ast.Name):
            v = constants[node.id]
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            v = number(node.operand) * (-1 if isinstance(node.op, ast.USub) else 1)
        elif isinstance(node, ast.BinOp):
            a, b = number(node.left), number(node.right)
            if isinstance(node.op, ast.Add):
                v = a + b
            elif isinstance(node.op, ast.Sub):
                v = a - b
            elif isinstance(node.op, ast.Mult):
                v = a * b
            elif isinstance(node.op, (ast.LShift, ast.RShift)) and 0 <= b < 32 and a >= 0:
                v = a << b if isinstance(node.op, ast.LShift) else a >> b
            else:
                raise ValueError
        else:
            raise ValueError
        if abs(v).bit_length() > 256 or (not sized and not -(1 << 31) <= v < 1 << 31):
            raise ValueError
        return v

    try:
        sized = bool(LITERAL.fullmatch(text.strip()))
        expr = LITERAL.sub(literal, text.strip())
        if re.fullmatch(r"[\w ()+\-*\n\t<>]+", expr):
            return number(ast.parse(expr, mode="eval").body)
    except (ValueError, KeyError, SyntaxError, RecursionError):
        pass
    return None


def resolve(observed):
    constants, sizes = {}, {}
    for name, row in observed.get("parameters", {}).items():
        expr, typ = row["expression"], row["type"]
        value = constant(expr, constants)
        if value is None:
            continue
        packed = re.search(r"\[([^]]+)\]", typ)
        size = width(re.sub(NAME, lambda m: str(constants.get(m[0], m[0])), packed[1])) if packed else None
        if packed and not size:
            continue
        literal = LITERAL.fullmatch(expr)
        if size is None:
            if typ.strip() in ("logic", "bit", "reg"):
                size = 1
            elif not typ and expr in sizes:
                size = sizes[expr]
            elif not typ and not literal and any(sizes.get(k, 32) != 32 for k in re.findall(NAME, expr)):
                continue
            else:
                size = int(literal[1]) if literal and not typ else 32
        signed = bool(re.search(r"\b(signed|int|integer)\b", typ) or
                      (not typ and (not literal or literal[2])))
        if 0 < size <= 256 and -(1 << (size-1)) * signed <= value < (1 << (size-int(signed))):
            constants[name], sizes[name] = value, size
    for name, decl in observed.get("declarations", {}).items():
        if name not in sizes:
            sizes[name] = width(re.sub(NAME, lambda m: str(constants.get(m[0], m[0])), decl))
    # The boundary normalizer carries ANSI ranges across comma-separated names.
    # Prefer it over a syntax node that omits an inherited packed dimension.
    for port in observed.get("ports", []):
        if (size := width(port["width"])) and size > 0:
            sizes[port["name"]] = size
    return constants, sizes


def layout(expr, size, sizes):
    """Return MSB-first offsets only when every term is self-sized and fits exactly."""
    if not size or not expr.startswith("{") or not expr.endswith("}"):
        return []
    terms = expr[1:-1].split(",")
    if len(terms) > 32:
        return []
    result, pos = [], size
    for term in terms:
        term = term.strip()
        select = re.fullmatch(rf"({NAME})\s*\[(\d+)(?:\s*:\s*(\d+))?\]", term)
        literal = LITERAL.fullmatch(term)
        if select:
            bits = abs(int(select[2]) - int(select[3] or select[2])) + 1
        elif literal:
            bits = int(literal[1])
        else:
            bits = sizes.get(term)
        if not bits or bits > pos:
            return []
        result.append(dict(range=f"{pos-1}:{pos-bits}", source=term))
        pos -= bits
    return result if pos == 0 else []


def _clean(expr):
    return " ".join(re.sub(r"//[^\n]*|/\*.*?\*/", "", expr, flags=re.S).split())


def project(observed, name, direction, *, depth=1):
    """Bound the fan-in walk. Never publish process text, comments or sibling statements."""
    if not observed.get("complete") and (observed.get("analysis_mode") != "ast" or any(
            "AST contains" in d or "AST unavailable" in d for d in observed.get("diagnostics", []))):
        return {}
    constants, sizes = resolve(observed)
    drivers, users = defaultdict(list), defaultdict(list)
    for a in observed["assignments"]:
        if a.get("scope", "module") != "module" or a.get("operator") == "instance_output":
            continue
        for target in a["targets"]:
            drivers[target.split("[")[0]].append(a)
        for source in set(a.get("reads", []) + a.get("control_reads", [])):
            users[source].append(a)
    rows = drivers[name] if direction == "output" else users[name]
    if not rows:
        return {}
    result = dict(origin="observed", coverage="complete" if observed.get("complete") else "partial", fingerprint=observed["code_fingerprint"],
                  width=sizes.get(name), assignments=[], constants={},
                  values=list(_observed_values(rows, name))[:8])
    pending = [(a, 1) for a in rows]
    seen = set()
    for a, distance in pending:
        if id(a) in seen:
            continue
        if len(seen) == 8:
            result["truncated"] = True
            break
        seen.add(id(a))
        expr = _clean(a.get("expression", ""))
        conditions = [_clean(s) for s in a.get("conditions", [])]
        if len(expr) > 480 or sum(map(len, conditions)) > 400 or '"' in expr or any('"' in s for s in conditions):
            result["truncated"] = True
            continue
        sources = sorted(set(a.get("reads", []) + a.get("control_reads", [])))
        if any('"' in s or len(s) > 160 for s in [*a["targets"], *a.get("clock_events", []), *sources]):
            result["truncated"] = True
            continue
        item = dict(targets=a["targets"], expression=expr, conditions=conditions, sources=sources,
                    clock_events=a.get("clock_events", []), line=a["line"], depth=distance)
        if len(drivers[name]) == 1 and a["targets"] == [name] and not conditions:
            fields = layout(expr, sizes.get(name), sizes)
            if fields:
                result["layout"] = fields
        for source in sources:
            if source in constants:
                result["constants"][source] = constants[source]
            elif distance < depth and len(drivers[source]) == 1 and not drivers[source][0].get("clock_events"):
                pending.append((drivers[source][0], distance + 1))
        item["conjunctions"] = [[x.strip() for x in re.split("&&|&", guard)]
                               for guard in [expr, *conditions]
                               if re.fullmatch(rf"{NAME}\s*(?:&&|&)\s*{NAME}", guard)]
        item["slices"] = [dict(source=m[1], range=m[2]) for m in
                          re.finditer(rf"\b({NAME})\s*\[\s*(\d+(?:\s*:\s*\d+)?)\s*\]", expr)]
        if conditions and len(a.get("clock_events", [])) == 2:
            cond = conditions[0].strip()
            for event in a["clock_events"]:
                if m := re.fullmatch(rf"(posedge|negedge) ({NAME})", event):
                    if cond in (m[2], "!" + m[2], "~" + m[2]):
                        item["async_control"] = dict(signal=m[2], edge=m[1], guard=cond)
        result["assignments"].append(item)
    if direction == "output" and not result.get("layout") and not result.get("truncated"):
        fields = []
        for a in result["assignments"]:
            if a["depth"] != 1:
                continue
            target = a["targets"][0] if len(a["targets"]) == 1 else ""
            match = re.fullmatch(rf"{re.escape(name)}\s*\[(\d+)(?::(\d+))?\]", target)
            if not match or a["conditions"]:
                break
            hi, lo = int(match[1]), int(match[2] or match[1])
            if hi < lo or sizes.get(a["expression"]) != hi - lo + 1:
                break
            fields.append((hi, lo, a["expression"]))
        else:
            fields.sort(reverse=True)
            if (fields and fields[0][0] + 1 == sizes.get(name) and fields[-1][1] == 0
                    and all(upper[1] == lower[0]+1 for upper, lower in zip(fields, fields[1:]))):
                result["layout"] = [dict(range=f"{hi}:{lo}", source=s) for hi, lo, s in fields]
    return result if result["assignments"] else {}


def peer_rows(protocols, accepted):
    """Index only exact one-hop instance bindings, in both directions."""
    for record in protocols:
        route = record.get("binding")
        if not route:
            continue
        src = route["producer"]
        for sink in route["consumers"]:
            for local, peer, role in [(sink, src, "producer"), (src, sink, "consumer")]:
                module, port = peer["module"], peer["port"]
                obs = accepted.get(module, {}).get(port, {})
                yield local["module"], dict(module=module, port=port, signal=route["net"], role=role,
                    local_port=local["port"], parent=route["parent"], instance=peer["instance"],
                    local_instance=local["instance"], source_refs=record["source_refs"],
                    declaration=dict(direction="output" if role == "producer" else "input",
                                     width=record.get("width")), **({"origin": "planned"} | obs))


def public_row(row, detail="summary", depth=1):
    out = {k: v for k, v in row.items() if k not in ("assignments", "constants")}
    assignments = [a for a in row.get("assignments", []) if a["depth"] <= depth]
    used = {s for a in assignments for s in a["sources"]}
    out["constants"] = {s: v for s, v in row.get("constants", {}).items() if s in used}
    if assignments:
        out["observed"] = [dict(reads=row["role"] == "consumer", drives=row["role"] == "producer",
                                values=row["values"], fingerprint=row["fingerprint"])]
        if detail == "logic":
            out["assignments"] = assignments
        elif detail == "temporal":
            out["temporal"] = [{k: a[k] for k in ("clock_events", "conditions", "line", "sources", "targets")}
                               for a in assignments]
        out["handshake_conditions"] = [c for a in assignments for c in a.get("conjunctions", [])]
        out["async_controls"] = [a["async_control"] for a in assignments if "async_control" in a]
        out["slices"] = [s for a in assignments for s in a.get("slices", []) if s["source"] == row["port"]]
    return out


def page(rows, limit=8, budget=5700):
    items = []
    for row in rows[:min(limit, 8)]:
        if len(json.dumps([*items, row])) > budget:
            if not items:
                small = {"truncated": True}
                for key in ("module", "port", "local_port", "signal", "origin", "role", "fingerprint", "width",
                            "coverage", "layout", "constants", "assignments", "temporal", "source_refs"):
                    if key not in row:
                        continue
                    value = row[key]
                    if isinstance(value, list) and key in ("assignments", "temporal"):
                        for item in value:
                            selected = [*small.get(key, []), item]
                            if len(json.dumps([{**small, key: selected}])) > budget:
                                break
                            small[key] = selected
                    elif len(json.dumps([{**small, key: value}])) <= budget:
                        small[key] = value
                items.append(small)
            break
        items.append(row)
    return items
