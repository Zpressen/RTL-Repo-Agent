"""Host policy for adaptive native generation. No benchmark names or reference RTL."""
from __future__ import annotations

import json
import re
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from zerorepo.rtl_impl.port_contracts import ansi_module_ports, interface_contract_errors
from .schemas.workflow import NativeBlock, NativeSkeleton, NativeTask, FRAGMENT_OBLIGATION_CHECKS
from .utils.artifact_store import atomic_write_json, atomic_write_text
from .utils.compact_planning import dump, fingerprint, frame_symbols
from .utils.compiler_check import check_compiler
from .utils.local_repair import strict_json

ASSEMBLY = {"assembly_structure", "check_assembly_structure", "state_register_assembly", "pin_routing"}
CHECKS = {"fragment": FRAGMENT_OBLIGATION_CHECKS, "assembly": ASSEMBLY}
WHOLE = "__whole_body"


def read(path, default=None):
    return json.loads(path.read_text()) if path.is_file() else default


def risks(candidate, policy):
    distribution = {m["name"]: len(m["responsibility_ids"]) for m in candidate["architecture"]["modules"]}
    total = sum(distribution.values())
    return [f"{name} responsible for {size}/{total} units" for name, size in distribution.items()
            if size > policy.max_units or (total >= 5 and size > total * policy.max_share)]


def precheck(skeleton):
    for item in skeleton.obligations:
        if item.phase in CHECKS and item.check_id not in CHECKS[item.phase]:
            item.phase = "verification"
            item.evidence_required = True


def contract_table(skeleton):
    table = {}
    for b in skeleton.blocks:
        table[b.id] = {
            "responsibilities": b.responsibility_ids,
            "hard": {"writes": b.writes, "clock_events": b.clock_events, "instance_stub": b.instance_stub,
                     "owned_state_ids": b.owned_state_ids},
            "revisable": {"reads": b.reads, "required_reads": b.required_reads,
                          "required_reads_by_macro": dump(b)["required_reads_by_macro"] if b.required_reads_by_macro else {},
                          "goal": b.goal, "origin": "planner_inference"},
            "behavioral": [dump(o) for o in skeleton.obligations if b.id in o.roles and o.phase == "verification"],
            "requirements": b.requirement_refs,
        }
    return table


def ownership(skeleton, group):
    owners = {s: b.id for b in skeleton.blocks for s in b.writes}
    return {"signal_owners": owners,
            "other_blocks": {b.id: b.goal[:220] for b in skeleton.blocks if b.id not in group},
            "forbidden_writes": {bid: sorted(s for s, owner in owners.items() if owner != bid) for bid in group},
            "available_checks": {k: sorted(v) for k, v in CHECKS.items()}}


def deterministic(block):
    if block.kind == "instance" and block.instance_stub:
        return block.instance_stub
    # Only use literal, unambiguous assignment templates. Never infer a value from a name.
    if block.kind in ("constant", "combinational") and block.writes and not block.clock_events:
        if not re.fullmatch(r"(?:\s*(?:assign\s+)?\w+\s*=\s*(?:\d+'[bBoOdDhH][0-9a-fA-F_]+|\w+)\s*[,;]?)+\s*", block.goal):
            return ""
        pairs = re.findall(r"\b([a-zA-Z_]\w*)\s*=\s*([0-9]+'[bBoOdDhH][0-9a-fA-F_]+|[0-9]+|[a-zA-Z_]\w*)\s*(?=;|,|\.|\s|$)", block.goal)
        if len(pairs) == len(block.writes) and {k for k,v in pairs} == set(block.writes) and all(
                v[0].isdigit() or v in block.reads for k,v in pairs):
            return "".join(f"assign {k} = {v};\n" for k,v in pairs)
    return ""


def groups(order, blocks, memberships, edges, max_units, max_blocks, single, limits=None):
    """Make contiguous topological groups. Do not split a strong relation for a soft size limit."""
    ties = [set(s) for s in memberships if len(s) > 1]
    strong = []
    for edge in edges:
        if edge["kind"] == "strong" and not edge.get("split_condition"):
            ids = {edge["producer"], edge["consumer"]}
            strong.append({k for k in order if ids.intersection(blocks[k].responsibility_ids)})
    result = []
    while order:
        if single(order[0]):
            result.append(order[:1])
            order = order[1:]
            continue
        cuts, units = [], set()
        cap = max_blocks
        for i, bid in enumerate(order, 1):
            if single(bid):
                break
            if limits:
                cap = min(cap, limits.get(bid, max_blocks))
                if i > cap:
                    break
            units.update(blocks[bid].responsibility_ids)
            left, right = set(order[:i]), set(order[i:])
            crossing = lambda t: bool(t & left and t & right)
            if (len(units) > max_units or i > max_blocks) and cuts:
                break
            if not any(map(crossing, strong)):
                cuts.append((sum(map(crossing, ties)), -i))
        size = -min(cuts)[1] if cuts else 1
        result.append(order[:size])
        order = order[size:]
    return result


class Boundary(BaseModel):
    header: str = Field(min_length=1)


def qualify_width_macros(header, errors, active):
    """Repair missing Verilog macro markers only on unresolved packed-width identifiers."""
    missing = set(re.findall(r"Can't find definition of variable: '([A-Za-z_]\w*)'", "\n".join(errors))) & active
    if not missing:
        return header

    def qualify(match):
        return re.sub(r"(?<![\w$`])([A-Za-z_]\w*)\b",
                      lambda token: ("`" if token[1] in missing else "") + token[1], match[0])

    return re.sub(r"\[[^\[\]\n]+:[^\[\]\n]+\]", qualify, header)


def whole_skeleton(runner, module, parents, units, analysis, ports):
    ids = set(module.responsibility_ids)
    selected = [u for u in units if u.id in ids]
    fixed = runner.boundary.get("target_interface") if module.name == analysis.top_module else ""
    options = runner._compiler_options({}, f"plan/state/compiler/{module.name}")
    if fixed:
        header = re.sub(r"\bendmodule\s*$", "", fixed.strip()).strip()
    else:
        def inspect(values):
            h = values["output/boundary.json"].header.strip()
            if not re.fullmatch(r"module\s+" + re.escape(module.name) + r"\b[^;]+;", h, re.S):
                return ["Supply just a single ANSI module header ending in a semicolon"]
            frame = h + "\nendmodule"
            actual = ansi_module_ports(frame)
            if not actual or not any(p.direction == "output" for p in actual):
                return ["Expected ANSI input and output ports"]
            if module.name == analysis.top_module and ports:
                if errors := interface_contract_errors(actual, ports, label="Specification top interface"):
                    return errors
            errors = check_compiler(frame, **options)["errors"]
            if errors and runner.coordinated and runner.required_headers:
                corrected = qualify_width_macros(h, errors, runner._active_public_macros())
                if corrected != h:
                    errors = check_compiler(corrected + "\nendmodule", **options)["errors"]
                    if not errors:
                        values["output/boundary.json"].header = corrected
            return errors
        refs = list(dict.fromkeys(s for u in selected for s in u.source_refs))
        context = {"module": dump(module), "parents": [dump(p) for p in parents],
                   "responsibilities": [dump(u) for u in selected], "sources": runner.sources.read(refs),
                   "ports": [asdict(p) for p in ports] if module.name == analysis.top_module else [],
                   "child_interfaces": {child: runner.planned_interfaces[child]
                                        for child in module.children if child in runner.planned_interfaces}}
        if runner.coordinated:
            requirements = [r for r in analysis.requirements if r.id in module.requirement_refs]
            context["requirements"] = [dump(r) for r in requirements]
            context["sources"] = runner.sources.read([*refs, *(s for r in requirements for s in r.source_refs)])
        header = runner._plan_task("stage3_boundary/" + module.name, context, {"boundary": Boundary}, inspect,
            instruction="Design only the exact ANSI module header for this module, no body or endmodule. "
                        "Use the supplied parent and child connections. Preserve every fixed public port. "
                        "Declare procedural outputs as output reg when required by the interface.")["output/boundary.json"].header
    pins = ansi_module_ports(header + "\nendmodule")
    outputs = [p.name for p in pins if p.direction == "output"]
    block = NativeBlock(id=WHOLE, kind="combinational", goal=module.goal,
                        reads=[p.name for p in pins if p.direction != "output"], writes=outputs,
                        required_writes=outputs, responsibility_ids=module.responsibility_ids,
                        requirement_refs=module.requirement_refs,
                        owned_state_ids=[s for u in selected for s in u.owned_state_ids])
    from .schemas.workflow import Obligation
    return NativeSkeleton(header=header, blocks=[block], obligations=[
        Obligation(id=u.id, source_refs=u.source_refs, roles={WHOLE: u.behavior}, behavior=u.behavior,
                   phase="verification", check_id="behavior") for u in selected])


def module_contract(module, skeleton, architecture_module, units):
    """Project the private compatibility skeleton into a module-level contract.

    The projection is deterministic and contains no generation subunits.  It is
    written as the public Stage 3 artifact and is the input used by Stage 5.
    """
    selected = [u for u in units if u.id in architecture_module.responsibility_ids]
    states = {}
    for unit in selected:
        states[unit.id] = list(unit.owned_state_ids)
    temporal = [dump(item) for item in skeleton.obligations]
    ports = ansi_module_ports(skeleton.header + "\nendmodule")
    reads = sorted({signal for block in skeleton.blocks for signal in block.reads})
    writes = sorted({signal for block in skeleton.blocks for signal in block.writes})
    return {
        "schema_version": "rtl_module_contract_v1",
        "module": module,
        "header": skeleton.header,
        "declarations": skeleton.declarations,
        "goal": architecture_module.goal,
        "requirement_refs": list(architecture_module.requirement_refs),
        "source_refs": sorted({ref for unit in selected for ref in unit.source_refs}),
        "child_modules": list(architecture_module.children),
        "child_instances": [block.instance_stub for block in skeleton.blocks if block.instance_stub],
        "state_ownership": states,
        "temporal_rules": temporal,
        "read_signals": reads,
        "write_signals": writes or sorted(p.name for p in ports if p.direction == "output"),
        "assumptions": sorted({assumption for unit in selected
                               for assumption in getattr(unit, "implementation_assumptions", [])}),
        "pending_risks": [],
    }


def classify(message):
    if message.startswith(("Unplanned shared reads", "Missing required reads")):
        return "ambiguous"
    if any(t in message.lower() for t in ("insufficient independent evidence", "unsupported frozen", "extraction is unavailable", "cannot confirm")):
        return "evidence_missing"
    return "implementation_error"


def signature(message):
    return re.sub(r"(?:/[^ ]+)?/candidate\.sv:\d+:\d+|source line \d+", "<location>", message)


def archive(root, module, bid, binding, candidates, errors, rejected=(), keep_best=True):
    folder = root / "generate/metadata/candidates" / module / bid
    previous, entries = set(), []
    for code, attempt in reversed(candidates):
        key = fingerprint(code)
        if key not in errors or key in rejected:
            continue
        issues = errors[key]
        diagnostics = [{"classification": classify(s), "message": s} for s in issues]
        hard = [s for s in issues if classify(s) == "implementation_error"]
        rank = (int(any("compiler rejected" in s or "module body" in s for s in issues)),
                int(bool(hard)), len(hard), sum(classify(s) == "ambiguous" for s in issues), len(issues))
        path = folder / f"{key}.v"
        if path.exists() and fingerprint(path.read_text()) != key:
            raise ValueError("Modified RTL candidate archive")
        if not path.exists():
            atomic_write_text(path, code)
        current = {signature(s) for s in issues}
        entries.append(dict(code_fingerprint=key, binding=binding, source_attempt=attempt, rank=rank,
                            diagnostics=diagnostics, introduced=sorted(current - previous),
                            eliminated=sorted(previous - current), file=path.name))
        previous = current
    if not entries:
        return None
    best = min(entries, key=lambda e:e["rank"]) if keep_best else entries[-1]
    atomic_write_json(folder / "history.json", entries)
    atomic_write_json(folder / "best.json", best)
    equal = len(entries) >= 2 and entries[-1]["rank"] >= entries[-2]["rank"] and not (
        entries[-1]["introduced"] or entries[-1]["eliminated"])
    return {"candidate": (folder / best["file"]).read_text(), "source_attempt": best["source_attempt"],
            "issues": [i["message"] for i in best["diagnostics"]], "diagnostics": best["diagnostics"],
            "previously_fixed_issues": best["eliminated"], "history_size": len(entries),
            "best": best["code_fingerprint"], "stagnant": equal}


def next_budget(records, policy, initial_seconds):
    used = [r for r in records if not (not r.get("outputs_written") and
            (r.get("reason") == "interrupted" or r.get("connection_failure")))]
    if not used:
        return initial_seconds
    if not used[-1].get("outputs_written") and used[-1].get("reason") == "timeout":
        return 0 if any(r.get("recovery") for r in used) else policy.generation.recovery_seconds
    return policy.generation.local_seconds if len([r for r in used[1:] if not r.get("recovery")]) < policy.repair.max_local_repairs else 0


def direct(runner):
    """Control arm: one source file with all modules, no generated architecture or responsibility hints."""
    from .workflow import WorkflowIncomplete, raise_environment_error
    from .agents.global_defines import ensure_header_prefix

    top = runner.task.required_top_module or Path(runner.task.spec_md_files[0]).stem.removesuffix("_system")
    if not re.fullmatch(r"[a-zA-Z_]\w*", top):
        raise WorkflowIncomplete("Invalid top module name")
    path = "output/design.v"
    key = "direct/" + top
    base = {"top": top, "sources": runner.references, "output": path, "headers": list(runner.headers)}
    binding = fingerprint(base)
    previous = None
    errors = []
    past = sorted(runner._past_results(key, binding), key=lambda e:e[0], reverse=True)
    while past or runner._remaining(key) > 0:
        if past:
            _, result, _ = past.pop(0)
        else:
            task = NativeTask(task_id=uuid4().hex, operation="direct", context={**base, "errors": errors,
                "previous_candidate": previous}, outputs=(path,), headers=runner.headers,
                instruction="Read input/task.json. Implement the complete multi-module RTL repository directly "
                "from the public specification. Write all synthesizable Verilog modules to output/design.v, "
                "top module first. Use only public headers, no testbench or reference sources. "
                "The host runs verification. Finish when the file is complete.")
            result, _ = runner._execute(task, runner._reserve(task, [key], input_fingerprint=binding))
        if result.reason == "interrupted":
            raise KeyboardInterrupt
        if result.reason == "environment" and not result.outputs:
            raise_environment_error(result)
        if not (code := result.outputs.get(path)):
            continue
        previous = code
        clean = re.sub(r"//[^\n]*|/\*.*?\*/", "", code, flags=re.S)
        names = re.findall(r"\bmodule\s+(\w+)", clean)
        if not names or names[0] != top:
            errors = ["Place the required top module first: " + top]
            continue
        code = ensure_header_prefix(code, runner.required_headers)
        options = runner._compiler_options({}, "generate/metadata/compiler/direct")
        options["headers"] = []
        report = check_compiler(code, **options)
        errors = report["errors"]
        if errors:
            continue
        plan = {"method": "direct", "module_order": [top], "modules": names, "input": binding}
        rev = fingerprint(plan)
        runner._save(f"plan/revisions/{rev}/plan.json", plan)
        runner._save("plan/stage4/planning_gate_report.json", {"status":"pass", "plan_revision":rev, "plan_fingerprint":rev})
        runner._save("generate/metadata/assembly_report.json", {"compiler":report})
        return runner._publish_handoff(rev, {top:code}, {}, [], [], {})
    raise WorkflowIncomplete("Direct generation exhausted: " + "; ".join(errors))


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid")
    classification: str
    source_refs: list[str]
    quote: str
    reason: str
    changes: dict = Field(default_factory=dict)


def review(runner, module, skeleton, bid, diagnostic, contract):
    """Allow a narrow, evidence-backed change only on this block's ambiguous reads."""
    from .workflow import PlanningCheckExhausted
    key = f"revise/{module}/{bid}"
    if not runner.policy.contract.bidirectional_refinement or runner._remaining(key) <= 0:
        return None
    block = next(b for b in skeleton.blocks if b.id == bid)
    refs = contract["source_refs"]
    sources = runner.sources.read(refs)
    allowed = frame_symbols(skeleton.header + "\n" + skeleton.declarations + "\nendmodule")
    allowed.update(p.name for p in ansi_module_ports(skeleton.header + "\nendmodule"))
    def inspect(values):
        verdict = values["output/review.json"]
        if verdict.classification not in {"implementation_error", "planning_error", "ambiguous", "evidence_missing"}:
            return ["Use an allowed classification"]
        if verdict.classification != "planning_error":
            return []
        if (not verdict.reason.strip() or len(verdict.quote.strip()) < 8 or not verdict.source_refs
                or set(verdict.source_refs) - set(refs)
                or not any(verdict.quote in sources[r] for r in verdict.source_refs)):
            return ["Cite a verbatim requirement excerpt and its supplied source ID"]
        if not verdict.changes or verdict.changes.keys() - {"reads","required_reads","required_reads_by_macro","goal"}:
            return ["Only revise inferred reads, conditional reads and goal"]
        try:
            change = NativeBlock.model_validate({**dump(block), **verdict.changes})
        except ValueError as exc:
            return [str(exc)]
        conditional = {v for c in change.required_reads_by_macro.values() for v in c.when_defined + c.when_undefined}
        if (set(change.reads) - allowed or (set(change.required_reads) | conditional) - set(change.reads)
                or set(block.reads) - set(change.reads) or change == block):
            return ["Keep prior allowed reads and include all mandatory reads in the declared frame"]
        changed = ((set(change.reads) ^ set(block.reads)) | (set(change.required_reads) ^ set(block.required_reads)))
        if not changed and change.required_reads_by_macro == block.required_reads_by_macro:
            return ["Goal-only change cannot resolve the read conflict"]
        for signal in changed - conditional:
            if not any(re.search(r"\b" + re.escape(signal) + r"\b", msg) for msg in diagnostic["issues"]):
                return ["Change only the reads implicated in the diagnostic"]
        return []
    try:
        result = runner._plan_task(key + "/" + diagnostic["best"], {
            "module_id": module, "block": dump(block), "sources": sources, "diagnostic": diagnostic,
            "ownership": ownership(skeleton, [bid]), "active_macros": sorted(runner._active_public_macros()) if runner.headers else []
        }, {"review": Review}, inspect, budget_key=key,
            instruction="Independently classify the read conflict: planning_error, implementation_error, "
            "evidence_missing or ambiguous. Do not infer requirements from the candidate. Only for a planning_error "
            "quote the exact specification and supply minimal replacement fields (whole reads/required_reads lists "
            "or required_reads_by_macro). Never drop an explicit requirement. Preserve signal owners and clock events.")
    except PlanningCheckExhausted:
        return None
    verdict = result["output/review.json"]
    if verdict.classification != "planning_error":
        return None
    return verdict


def revise(runner, module, bid, verdict):
    """Commit an immutable revision. Changed bindings are revalidated from the original durable outputs."""
    from .workflow import _read
    from copy import deepcopy
    base = runner.current_plan
    previous = fingerprint(base)
    plan = deepcopy(base)
    sk = NativeSkeleton.model_validate(plan["skeletons"][module])
    block = next(b for b in sk.blocks if b.id == bid)
    sk.blocks[sk.blocks.index(block)] = NativeBlock.model_validate({**dump(block), **verdict.changes})
    plan["skeletons"][module] = dump(sk)
    plan.setdefault("contracts", {})[module] = contract_table(sk)
    plan["revision_event"] = {"parent":previous,"module":module,"block":bid,"review":dump(verdict)}
    revision = fingerprint(plan)
    runner._save(f"plan/revisions/{revision}/plan.json", plan)
    runner._save(f"plan/state/native/revisions/{revision}.json", plan["revision_event"])
    runner._save(f"plan/stage3/modules/{module}/skeleton.json", dump(sk))
    runner._save(f"plan/stage3/modules/{module}/signal_index.json", {
        "writers": ownership(sk, [])["signal_owners"],
        "readers": {s:[b.id for b in sk.blocks if s in b.reads] for s in sorted({s for b in sk.blocks for s in b.reads})}})
    gate = "plan/stage4/planning_gate_report.json"
    runner._save(gate, {**_read(runner.root / gate, {}), "plan_revision":revision, "plan_fingerprint":revision,
                        "plan_path":f"plan/revisions/{revision}/plan.json"})
    return revision, plan


class Revalidate(Exception):
    def __init__(self, revision, plan):
        self.revision, self.plan = revision, plan


SKILL = """
For whole_module deliver the entire module BODY including private declarations. The header
and ports are fixed. Choose internal storage and logic freely. No module wrapper. Other
dispatches must respect the supplied ownership map and write only assigned signals.
Read only dispatch inputs and public headers. Do not search for reference implementations,
install tools or run a second verifier. Publish RTL first and finish. For repairs start
with the best candidate, preserve fixed issues and edit only the implicated logic.
"""


def validate_whole(skeleton, code, child_ports, options):
    from .agents.stage6_merge_agent import assembly_issues
    module = re.search(r"\bmodule\s+(\w+)", skeleton.header).group(1)
    body = skeleton.header + "\n" + (skeleton.declarations + "\n" if skeleton.declarations else "") + code + "\nendmodule\n"
    issues, report = assembly_issues(body, skeleton, module, child_interfaces=child_ports,
                                     free_body=True, **options)
    if report.structural_status == "checked":
        missing = set(skeleton.blocks[0].writes) - set(report.writes) - set(report.potential_writes)
        if missing:
            issues.append("Missing shared writes: " + ", ".join(sorted(missing)))
        if report.instances:
            issues.append("Unplanned instances inside a leaf module")
    return issues, dump(report)


def pin_routing(obligation, skeleton, accepted, report):
    observed = {(i["module"],i["name"]):i["ports"] for i in report.instances}
    blocks = {b.id:b for b in skeleton.blocks}
    if not obligation.roles:
        return False
    for bid in obligation.roles:
        if bid not in accepted or not blocks[bid].instance_stub:
            return False
        # Instance fragments have already been checked against their compiler-expanded frozen template.
        declared = accepted[bid]["observed"]["instances"]
        if not declared or any(observed.get((i["module"],i["name"])) != i["ports"] for i in declared):
            return False
    return True
