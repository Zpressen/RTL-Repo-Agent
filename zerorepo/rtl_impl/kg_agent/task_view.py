"""Deterministic task-local KG selection and the read-only planning MCP API."""
from collections import Counter, defaultdict
from . import implementation
from difflib import get_close_matches
import json

from .interface_evidence import different_clocks

KINDS = ("requirement", "responsibility", "responsibility_dependency", "module",
         "contract", "obligation", "revision", "previous", "block", "fragment", "signal", "signal_contract")
GUIDANCE = """
Use the supplied graph_context first. graph_index lists additional relevant dependencies.
If needed, call get_module_dependencies(direction="both"), get_signal_contract(signal="..."),
get_related_requirements(responsibility_id="..."), get_neighbor_implementation(module="..."),
or trace_signal_dependency(signal="...", direction="upstream"). Use planning_facts() for a
catalog. kind is a fact category, never a signal name. Reuse existing answers. Do not guess
missing encodings. Respect signal_contracts and report unresolved interface conflicts.
"""


def tool_specs(policy):
    string = {"type": "string", "minLength": 1}
    direction = {"type": "string", "enum": ["both", "upstream", "downstream"]}
    filters = dict(signal=string, responsibility_id=string, block_id=string)

    def tool(name, description, fields, required=()):
        props = dict(fields, offset={"type": "integer", "minimum": 0})
        return {"name": name, "description": description, "inputSchema": {
            "type": "object", "properties": props, "required": list(required), "additionalProperties": False}}

    return [
        tool("planning_facts", "List available kinds or filter by exact category and optional identifiers.",
             dict(filters, kind={"type": "string", "enum": list(KINDS)}, direction=direction)),
        tool("get_module_dependencies", "Direct producer and consumer edges for assigned responsibilities.",
             dict(direction=direction, responsibility_id=string)),
        tool("get_signal_contract", "Inspect declared endpoints, protocol, evidence and unknowns.", {"signal": string}, ["signal"]),
        tool("get_related_requirements", "Find requirements and authorized source excerpts.", filters),
        tool("get_neighbor_implementation", "Directly connected peer. Request logic for packing or temporal for clocks and guards.",
             dict(module=string, signal=string, detail={"type":"string","enum":["summary","logic","temporal"]},
                  depth={"type":"integer","minimum":1,"maximum":policy.max_trace_depth}), ["module"]),
        tool("trace_signal_dependency", "Trace visible data and control paths (default depth 1).",
             dict(signal=string, direction=direction, depth={"type": "integer", "minimum": 1,
                                                           "maximum": policy.max_trace_depth}), ["signal"]),
    ]


def validate_call(specs, name, args):
    schema = next((s["inputSchema"] for s in specs if s["name"] == name), None)
    if not schema or not isinstance(args, dict):
        return {"status": "invalid_arguments", "tools": [s["name"] for s in specs]}
    props = schema["properties"]
    if args.keys() - props.keys() or set(schema["required"]) - args.keys():
        return {"status": "invalid_arguments", "allowed": list(props), "required": schema["required"]}
    for key, value in args.items():
        rule = props[key]
        if rule["type"] == "integer":
            if type(value) is not int or not rule["minimum"] <= value <= rule.get("maximum", 2**31 - 1):
                return {"status": "invalid_arguments", "parameter": key, "expected": rule}
        elif not isinstance(value, str) or not value.strip() or value not in rule.get("enum", [value]):
            error = {"status": "invalid_arguments", "parameter": key, "expected": rule}
            if key == "kind":
                choices = get_close_matches(str(value), KINDS, n=1)
                error.update(status="invalid_kind", available_kinds=list(KINDS),
                             suggestion=choices[0] if choices else "Omit kind for catalog, use signal for names.")
            return error


def endpoints(edge):
    return {edge["producer"], edge["consumer"]}


def crosses_child_boundary(role, edge):
    """A parent can route sibling/external traffic, not a child's internal links."""
    return any((edge["producer"] in group) != (edge["consumer"] in group)
               for group in role["children"].values())


def assigned(context):
    # Stage 5 module-context calls use the public module name as a compact
    # string, while planning calls carry the full module record. Both are
    # valid host-owned representations and must not make KG routing crash.
    module = context.get("module", {})
    module_record = module if isinstance(module, dict) else {}
    units = set(module_record.get("responsibility_ids", []))
    integration_role = context.get("integration_role", {})
    if not isinstance(integration_role, dict):
        integration_role = {}
    units.update(integration_role.get("scope", []))
    for item in context.get("blocks", []):
        units.update(item["contract"]["block"]["responsibility_ids"])
    return units


def matches(edge, units, direction):
    return ((direction != "downstream" and edge["consumer"] in units)
            or (direction != "upstream" and edge["producer"] in units))


def signal_names(item):
    row = item["source"]
    if item["kind"] == "signal":
        return {row["name"]}
    if "signal" in row:
        return {row["signal"], *row.get("aliases", [])}
    fields = ("inputs", "outputs", "reads", "writes", "observed_reads", "observed_writes")
    return {s for key in fields for s in row.get(key, [])}


class TaskView:
    """Only takes facts authorized by the host. No client-supplied run or revision."""
    def __init__(self, facts, module, context, policy, *, bound_only=False):
        self.bound_only = bound_only
        self.facts = facts
        self.module = module
        self.context = context
        self.policy = policy
        self.by_kind = defaultdict(list)
        for fact in facts:
            self.by_kind[fact["kind"]].append(fact)
        self.units = assigned(context)
        if not self.units:
            for fact in self.by_kind["module"]:
                self.units.update(fact["source"]["responsibility_ids"])
        self.direct = [f for f in self.by_kind["responsibility_dependency"]
                       if endpoints(f["source"]) & self.units]
        self.interfaces = [f for f in self.by_kind["signal_contract"] if endpoints(f["source"]) & self.units]

    def preload(self):
        present = set()
        if self.policy.deduplicate_context:
            for field in ("requirements", "responsibilities", "dependencies"):
                present.update(json.dumps(v, sort_keys=True) for v in self.context.get(field, []) if isinstance(v, dict))
        direct = {f["uid"] for f in self.direct}
        conflicts = {f["identity"] for f in self.interfaces if f["source"]["status"] == "conflict"}
        crossings = {f["identity"] for f in self.interfaces
                     if different_clocks(f["source"]["source_clock"], f["source"]["destination_clock"])}

        def priority(f):
            row = f["source"]
            if f["kind"] == "revision" or (f["uid"] in direct and f["identity"] in conflicts):
                return 0
            if f["uid"] in direct:
                if f["identity"] in crossings or row["kind"] == "strong":
                    return 1
                return 2 if row.get("split_condition") or row.get("semantics") else 3
            if f["kind"] == "fragment":
                return 4
            if f["kind"] == "responsibility" and f["identity"] in self.units:
                return 5
            return 6

        candidates = [f for f in self.facts if json.dumps(f["source"], sort_keys=True) not in present
                      and f["kind"] not in {"peer_port", "block", "contract", "signal", "obligation", "signal_contract"}
                      and (not self.units or f["kind"] != "responsibility_dependency" or f["uid"] in direct)]
        return sorted(candidates, key=lambda f: (priority(f), f["kind"], f["identity"], f["uid"]))[:self.policy.preload_limit]

    def _requirements(self, args):
        ids = set()
        units = self.units
        if "responsibility_id" in args:
            units = units & {args["responsibility_id"]}
        if "signal" in args:
            related = set()
            for f in self.direct + self.interfaces:
                if args["signal"] in signal_names(f):
                    related.update(endpoints(f["source"]))
            for f in self.by_kind["responsibility"]:
                if args["signal"] in signal_names(f):
                    related.add(f["identity"])
            for f in self.by_kind["block"]:
                if args["signal"] in signal_names(f):
                    related.update(f["source"]["responsibility_ids"])
            units = units & related
        if "block_id" in args:
            blocks = [f["source"] for f in self.by_kind["block"] if f["block"] == args["block_id"]]
            units = units & {u for b in blocks for u in b["responsibility_ids"]}
        for f in self.by_kind["responsibility"]:
            if f["identity"] in units:
                ids.update(f["source"]["requirement_ids"])
        return [f for f in self.by_kind["requirement"] if f["identity"] in ids]

    def _trace(self, args):
        links = defaultdict(list)
        observed = {f["block"] for f in self.by_kind["fragment"] if f["source"]["assignments"]}
        for f in self.by_kind["fragment"] + self.by_kind["block"]:
            if f["kind"] == "block" and f["block"] in observed:
                continue
            row = f["source"]
            assignments = row.get("assignments", [])
            for a in assignments or [{"reads": row.get("reads", []), "targets": row.get("writes", [])}]:
                for field in ("reads", "control_reads"):
                    for source in a.get(field, []):
                        for target in a["targets"]:
                            src, dst = source.split("[")[0], target.split("[")[0]
                            info = {"kind": "control" if field == "control_reads" else "data", "line": a.get("line")}
                            links[src].append(("downstream", dst, f, info))
                            links[dst].append(("upstream", src, f, info))
        seen = {args["signal"]}
        frontier = [args["signal"]]
        result = []
        for depth in range(1, args.get("depth", 1) + 1):
            following = []
            for name in frontier:
                for direction, other, f, info in links[name]:
                    if args.get("direction", "both") not in ("both", direction) or name == other:
                        continue
                    result.append((f, dict(info, signal=name, related=other, direction=direction, depth=depth,
                                           block=f["block"], origin="observed" if f["kind"] == "fragment" else "planned")))
                    if other not in seen:
                        seen.add(other)
                        following.append(other)
                for f in self.direct + self.interfaces:
                    if f["kind"] == "signal_contract" and name == f["source"]["signal"]:
                        continue
                    if name in signal_names(f) and matches(f["source"], self.units, args.get("direction", "both")):
                        result.append((f, dict(f["source"], depth=depth)))
            frontier = following
        return result

    def select(self, name, args):
        """Pair each response with its backing fact for projection verification."""
        direction = args.get("direction", "both")
        if name == "trace_signal_dependency":
            return self._trace(args)
        if name == "get_related_requirements":
            rows = []
            for f in self._requirements(args):
                sources = self.context.get("sources", {})
                excerpts = {r: str(sources[r])[:600] for r in f["source"]["source_refs"] if r in sources}
                rows.append((f, dict(f["source"], excerpts=excerpts)))
            return rows
        if name == "get_module_dependencies":
            units = self.units
            if "responsibility_id" in args:
                units = units & {args["responsibility_id"]}
            details = {f["identity"]: f for f in self.interfaces}
            chosen = [details.get(f["identity"], f) for f in self.direct if matches(f["source"], units, direction)]
        elif name == "get_neighbor_implementation":
            peer = args["module"]
            bound = [(f, implementation.public_row(f["source"], args.get("detail", "summary"), args.get("depth", 1)))
                     for f in self.by_kind["peer_port"] if f["source"]["module"] == peer and
                     (not args.get("signal") or args["signal"] in {f["source"][k] for k in ("port","local_port","signal")})]
            if bound or self.bound_only:
                return bound
            return [(f, {"module": peer, "signal": f["source"]["signal"], "origin": "planned",
                         "source_refs": f["source"]["source_refs"], **summary})
                    for f in self.interfaces if not args.get("signal") or args["signal"] in signal_names(f)
                    for summary in f["source"]["neighbors"] if peer != self.module and summary["module"] == peer]
        elif name == "get_signal_contract":
            chosen = [f for f in self.interfaces if args["signal"] in signal_names(f)]
            if not chosen:
                chosen = [f for f in self.direct + self.by_kind["signal"] if args["signal"] in signal_names(f)]
                rows = [(f, f) for f in chosen]
                for f in self.by_kind["block"] + self.by_kind["fragment"]:
                    signal, source = args["signal"], f["source"]
                    if signal not in signal_names(f):
                        continue
                    prefix = "observed_" if f["kind"] == "fragment" else ""
                    rows.append((f, dict(signal=signal, block=f["block"],
                                         origin="observed" if prefix else "planned",
                                         reads=signal in source[prefix + "reads"],
                                         drives=signal in source[prefix + "writes"])))
                return rows
        else:
            chosen = self.by_kind[args["kind"]] if args.get("kind") else [f for f in self.facts if f["kind"] != "peer_port"]
            if "signal" in args:
                chosen = [f for f in chosen if args["signal"] in signal_names(f)]
            if "block_id" in args:
                chosen = [f for f in chosen if f["block"] == args["block_id"]]
            if "direction" in args:
                chosen = [f for f in chosen if f in self.direct and matches(f["source"], self.units, direction)]
            if "responsibility_id" in args:
                unit = args["responsibility_id"]
                chosen = [f for f in chosen if (f["kind"] == "responsibility" and f["identity"] == unit)
                          or unit in f["source"].get("responsibility_ids", [])
                          or (f["kind"] in ("responsibility_dependency", "signal_contract") and unit in endpoints(f["source"]))]
        return [(f, f) for f in chosen]

    def query(self, name, args, verify):
        error = validate_call(tool_specs(self.policy), name, args)
        if error:
            return {**error, "facts": []}
        if name == "planning_facts" and not args.keys() - {"offset"}:
            return {"status": "ok", "module": self.module, "responsibility_ids": sorted(self.units),
                    "available": dict(Counter(f["kind"] for f in self.facts)), "facts": []}
        rows = self.select(name, args)
        offset = args.get("offset", 0)
        page = rows[offset:offset + self.policy.query_limit]
        if name == "get_neighbor_implementation":
            values = implementation.page([v for _, v in page])
            page = [(f, v) for (f, _), v in zip(page, values)]
        verify(list({f["uid"]: f for f, _ in page}.values()))
        end = offset + len(page)
        return {"status": "ok" if page else "no_match", "facts": [v for _, v in page],
                "total": len(rows), "next_offset": end if end < len(rows) else None,
                **({"truncated": end < len(rows) or any(v.get("truncated") for _, v in page)}
                   if name == "get_neighbor_implementation" else {}),
                **({} if page else {"suggestion": "Check planning_facts() and the current task scope."})}
