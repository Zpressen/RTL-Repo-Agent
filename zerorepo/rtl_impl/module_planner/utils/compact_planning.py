"""Shared compact planning operations, not a second pipeline or runner."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
import hashlib
from pathlib import Path
import re

from pydantic import ValidationError
from ..schemas.compact import PLANNING_VERSION
from .artifact_store import atomic_write_json, atomic_write_text
from .local_repair import fingerprint, strict_json
from .execution import FragmentNoProgress, FragmentSpecIncomplete, PlanningBudgetExceeded
from zerorepo.rpg_gen.base.llm_client import SystemMessage, UserMessage
from zerorepo.rpg_gen.base.llm_client.errors import LLMRequestTimeoutError


from zerorepo.rtl_impl.planning_version import PlanningEnvironmentError


@dataclass
class Issue:
    path: tuple
    message: str

    def to_dict(self):
        return {"path": list(self.path), "message": self.message}


def dump(value):
    return value.model_dump(mode="json") if hasattr(value, "model_dump") else value


def json_text(value):
    return json.dumps(dump(value), ensure_ascii=False, separators=(",", ":"))


def boundary_summary(boundary):
    return {key: boundary[key] for key in ('top_module', 'external_modules', 'fixed_headers') if key in boundary}


def record_payload(root, *, stage, module, operation, category, payload, raw):
    """Offline character accounting; hashes never enter model context."""
    root = Path(root)
    path = root / 'plan/payload_usage.jsonl'
    path.parent.mkdir(parents=True, exist_ok=True)
    components = {key: value for key, value in payload.items() if key != 'context'}
    components.update({'context.' + key: value for key, value in payload.get('context', {}).items()})
    row = {'version': PLANNING_VERSION, 'stage': stage, 'module': module, 'operation': operation,
           'category': category, 'input_chars': len(json_text(payload)),
           'output_chars': len(raw) if isinstance(raw, str) else len(json_text(raw)),
           'input_components': {key: {'chars': len(json_text(value)), 'fingerprint': fingerprint(value)}
                                for key, value in components.items()}}
    with path.open('a') as stream:stream.write(json_text(row) + '\n')
    seen, totals = set(), {'input_chars': 0, 'output_chars': 0, 'repeated_component_chars': 0,
                           'responses': 0, 'correction_responses': 0, 'categories': {}}
    for line in path.read_text().splitlines():
        item = json.loads(line)
        totals['responses'] += 1
        totals['correction_responses'] += item['category'] == 'correction'
        totals['input_chars'] += item['input_chars']
        totals['output_chars'] += item['output_chars']
        totals['categories'][item['category']] = totals['categories'].get(item['category'], 0) + 1
        for name, component in item.get('input_components', {}).items():
            key = name, component['fingerprint']
            if key in seen:totals['repeated_component_chars'] += component['chars']
            seen.add(key)
    atomic_write_json(root / 'plan/payload_metrics.json', {'version': PLANNING_VERSION, **totals,
        'scope': 'Completed response bodies; exact repeated named JSON components only. Includes RTL text. '
                 'Not tokens or billing. Failed requests and provider usage remain in request_usage.jsonl.'})


class SourceIndex:
    """One frozen original per input, with small, stable source locations."""
    def __init__(self, root, task, chunk_chars=6000):
        self.root = Path(root) / "plan/sources"
        self.documents, self.sections = {}, {}
        roles = task.module_task_context.get("planning_sources") if task.rtl_flow == "module" else None
        entries = []
        for index, source in enumerate(task.spec_md_files, 1):
            text = Path(source).read_bytes().decode("utf-8")
            doc_id = f"D{index}"
            self.documents[doc_id] = text
            locations = [m.start() for m in re.finditer(r"(?m)^#{1,6}\s", text)]
            typed_source = roles and Path(source).name == roles.get("file")
            if typed_source:
                behavior_end, configuration_end = roles["behavior_end"], roles["configuration_end"]
                if not 0 < behavior_end <= configuration_end <= len(text):
                    raise ValueError("Invalid module planning source boundaries")
                locations.extend((behavior_end, configuration_end))
            locations = sorted(set([0, *locations, len(text)]))
            for start, end in zip(locations, locations[1:]):
                # Split only at line boundaries; original bytes are never summarized away.
                position = start
                while position < end:
                    stop = min(position + chunk_chars, end)
                    if stop < end:
                        newline = text.rfind("\n", position + 1, stop)
                        if newline > position:
                            stop = newline + 1
                    sid = f"S{len(self.sections)+1}"
                    section = {"document": doc_id, "start": position, "end": stop}
                    if typed_source:
                        section["kind"] = ("behavior" if position < behavior_end else
                                           "configuration" if position < configuration_end else "interfaces")
                    self.sections[sid] = section
                    position = stop
            entries.append({"id": doc_id, "original_path": str(Path(source).resolve()),
                            "sha256": hashlib.sha256(text.encode()).hexdigest(), "file": f"{doc_id}.md"})
        self.manifest = {"version": PLANNING_VERSION, "documents": entries, "sections": self.sections,
                         "images": [{"id": f"I{i}", "file": f"I{i}{Path(p).suffix}", "original_path": str(Path(p).resolve()),
                                     "sha256": __import__('hashlib').sha256(Path(p).read_bytes()).hexdigest()}
                                    for i, p in enumerate(task.spec_images, 1)]}

    def freeze(self, task, *, upgrade=None):
        self.root.mkdir(parents=True, exist_ok=True)
        marker = self.root / 'index.json'
        if marker.exists():
            saved = json.loads(marker.read_text())
            if upgrade and saved.get('version') == upgrade['from_version']:
                saved['version'] = PLANNING_VERSION
            if saved != self.manifest:
                raise ValueError('Frozen source index modified')
            for entry in [*self.manifest['documents'], *self.manifest['images']]:
                path = self.root / entry['file']
                if not path.is_file() or path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != entry['sha256']:
                    raise ValueError(f'Frozen source modified: {entry["file"]}')
            return
        for doc_id, text in self.documents.items():
            atomic_write_text(self.root / f"{doc_id}.md", text)
        for item, source in zip(self.manifest["images"], task.spec_images):
            (self.root / item["file"]).write_bytes(Path(source).read_bytes())
        atomic_write_json(self.root / "index.json", self.manifest)

    def read(self, refs):
        result = {}
        for sid in dict.fromkeys(refs):
            loc = self.sections.get(sid)
            if loc is None:
                # Coordination may qualify a frozen source ID with a module
                # scope, for example ``ifu:S12`` or ``S12@ifu``.  The source
                # index is repository-wide, so the unqualified evidence ID is
                # the canonical lookup key.
                aliases = [str(sid).split(":", 1)[-1], str(sid).split("@", 1)[0]]
                alias = next((candidate for candidate in aliases if candidate in self.sections), None)
                if alias:
                    loc = self.sections[alias]
            if loc is None:
                image = next((i for i in self.manifest['images'] if i['id'] == sid), None)
                if image:
                    result[sid] = {'image': sid}
                    continue
                raise ValueError(f"Unknown source ID: {sid}")
            result[sid] = self.documents[loc["document"]][loc["start"]:loc["end"]]
        return result

    def image_paths(self, refs):
        return [str(self.root / i['file']) if (self.root / i['file']).exists() else i['original_path']
                for i in self.manifest['images'] if i['id'] in refs]

    def relevant(self, requirements, refs, *, include_original=True):
        chosen = [r for r in requirements if r.id in refs]
        result = {"requirements": [dump(r) for r in chosen]}
        if include_original:
            result['original'] = self.read([sid for r in chosen for sid in r.source_refs])
        return result


def order_graph(dependencies):
    """Stable dependency order, with explicit missing-reference and cycle diagnostics."""
    ordered, active = [], set()
    def visit(name):
        if name in active:
            raise ValueError(f"Dependency cycle at {name}")
        if name in ordered:
            return
        if name not in dependencies:
            raise ValueError(f"Unknown dependency: {name}")
        active.add(name)
        for child in dependencies[name]:
            visit(child)
        active.remove(name)
        ordered.append(name)
    for name in dependencies:
        visit(name)
    return ordered


def architecture_issues(architecture, *, top, requirements, forbidden=()):
    issues, modules = [], architecture.modules
    names = [m.name for m in modules]
    valid_refs = {r.id for r in requirements}
    for i, module in enumerate(modules):
        from zerorepo.rtl_impl.debug_agent.trace_slicer import _get_ts_parser, _KEYWORDS
        try:invalid_name = module.name in _KEYWORDS or _get_ts_parser().parse(f'module {module.name}; endmodule'.encode()).root_node.has_error
        except Exception as exc:raise PlanningEnvironmentError(f'RTL identifier parser unavailable: {exc}') from exc
        if invalid_name:
            issues.append(Issue(('modules', i), f'Invalid Verilog module name: {module.name}'))
        if names.count(module.name) > 1 or module.name in forbidden:
            issues.append(Issue(("modules", i), f"Duplicate/fixed module: {module.name}"))
        if set(module.requirement_refs) - valid_refs:
            issues.append(Issue(("modules", i), "Unknown requirement reference"))
        if set(module.children) - set(names):
            issues.append(Issue(("modules", i), "Unknown generated child; fixed dependencies are external"))
    if top not in names:
        issues.append(Issue(("modules",), f"Required top module is {top}"))
    if not issues:
        try:
            order_graph({m.name: m.children for m in modules})
            reachable = set()
            def walk(name):
                if name in reachable:return
                reachable.add(name)
                for child in next(m for m in modules if m.name == name).children:walk(child)
            walk(top)
            for i, module in enumerate(modules):
                if module.name not in reachable:
                    issues.append(Issue(("modules", i), "Module is disconnected from the required top"))
        except ValueError as exc:
            issues.append(Issue(("modules",), str(exc)))
    return issues


_HANDSHAKE_TERMS = re.compile(
    r"(?i)(?:same[- ]cycle\s+(?:replacement|clearing|priority|transfer)|"
    r"execution[- ]facing\s+holding|valid(?:ity)?\s+state|"
    r"flush(?:ing|es)?\s+.*(?:clear|suppress|discard)|"
    r"replay\s+.*(?:suppress|discard)|stall\s+.*(?:hold|stable))"
)


def coupled_handshake_edges(edges):
    """Return bidirectional protocol pairs whose timing should stay co-located.

    A pair is high risk when both directions carry ready/valid or state-clearing
    behavior. Splitting such a pair creates a combinational timing loop or makes
    one side own a state transition that the other side must observe in the same
    cycle. The caller can use this as an architecture review gate.
    """
    rows = list(edges or ())
    result = []
    for left in rows:
        for right in rows:
            if left is right:
                continue
            if left.get("producer") != right.get("consumer") or left.get("consumer") != right.get("producer"):
                continue
            key = tuple(sorted((left.get("producer", ""), left.get("consumer", ""))))
            if any(tuple(item[0]) == key for item in result):
                continue
            text = " ".join(str(left.get(field, "")) + " " + str(right.get(field, ""))
                            for field in ("signal", "split_condition"))
            if _HANDSHAKE_TERMS.search(text):
                result.append((key, left, right))
    return result


def diff_marker_lines(text):
    """Find unified-diff markers accidentally copied into RTL planning text."""
    if not isinstance(text, str):
        return []
    return [index for index, line in enumerate(text.splitlines(), 1)
            if re.match(r"^[+-][ \t]+", line)]


def skeleton_issues(skeleton, *, name, requirement_ids, interface="", repair_shared_declarations=False):
    from zerorepo.rtl_impl.port_contracts import ansi_module_ports
    issues = []
    if markers := diff_marker_lines(skeleton.header):
        issues.append(Issue(("header",),
                            "Header contains unified-diff markers on lines "
                            f"{markers}. Return the complete header text without leading '+' or '-' patch markers."))
    if markers := diff_marker_lines(skeleton.declarations):
        issues.append(Issue(("declarations",),
                            "Shared declarations contain unified-diff markers on lines "
                            f"{markers}. Return declarations without patch markers."))
    frame = skeleton.header + "\n" + skeleton.declarations + "\nendmodule\n"
    declared = re.findall(r"\bmodule\s+([\w$]+)", skeleton.header)
    if declared != [name] or re.search(r"\bendmodule\b", skeleton.header):
        issues.append(Issue(("header",), f"Header must open only module {name}; do not include endmodule"))
    if re.search(r'\b(?:module|endmodule)\b', re.sub(r'//[^\n]*|/\*.*?\*/', '', skeleton.declarations, flags=re.S)):
        issues.append(Issue(('declarations',), 'Shared declarations cannot contain module boundaries'))
    ports = ansi_module_ports(frame)
    if interface and ports != ansi_module_ports(interface):
        issues.append(Issue(("header",), "Port names, order, directions and widths must match the trusted interface"))
    blocks = skeleton.blocks
    ids = [b.id for b in blocks]
    known = frame_symbols(frame)
    constants = frame_constants(frame)
    # A localparam has no later initialization phase. An empty ROM placeholder
    # cannot be completed by a body fragment without redeclaring the constant.
    from .contract_analysis import descendants, ancestor
    from zerorepo.rtl_impl.debug_agent.trace_slicer import _get_ts_parser
    source = frame.encode()
    for node in descendants(_get_ts_parser().parse(source).root_node):
        if (node.type == 'param_assignment'
                and ancestor(node, {'local_parameter_declaration'}) is not None
                and not any(child.type == '=' for child in node.children)):
            param = next((n for n in node.named_children if n.type == 'parameter_identifier'), None)
            label = source[param.start_byte:param.end_byte].decode() if param else 'localparam'
            path = 'header' if node.start_byte < len(skeleton.header.encode()) else 'declarations'
            issues.append(Issue((path,), f'Localparam {label} needs its value in the shared declaration; '
                                'a fragment cannot initialize it later. Use a private lookup function '
                                'inside its implementation block for a deferred ROM table.'))
    owners = {}
    missing_signal_uses = {}
    for i, block in enumerate(blocks):
        if ids.count(block.id) != 1:
            issues.append(Issue(("blocks", i), f"Duplicate block ID {block.id}"))
        if set(block.requirement_refs) - set(requirement_ids):
            issues.append(Issue(("blocks", i), "Unknown requirement reference"))
        if set(block.depends_on) - set(ids):
            issues.append(Issue(("blocks", i), "Unknown block dependency"))
        for signal in block.reads + block.writes:
            if signal not in known:
                if repair_shared_declarations:
                    missing_signal_uses.setdefault(signal, set()).add(i)
                else:
                    issues.append(Issue(("blocks", i), f"Shared signal {signal} must be declared in the skeleton; private locals need no planning entry"))
        for signal in block.writes:
            if signal in constants:
                issues.append(Issue(("blocks", i), f"Cannot drive parameter constant {signal}"))
            if signal in owners and owners[signal] != i:
                issues.extend([Issue(("blocks", j), f"Signal {signal} has multiple writers") for j in [owners[signal], i]])
            owners[signal] = i
            if any(p.name == signal and p.direction == "input" for p in ports):
                issues.append(Issue(("blocks", i), f"Cannot drive input {signal}"))
        if block.kind == "sequential" and not block.clock_events:
            issues.append(Issue(("blocks", i), "Sequential block needs clock_events (including asynchronous reset edges)"))
        if block.kind != "sequential" and block.clock_events:
            issues.append(Issue(("blocks", i), "Only sequential blocks have clock events"))
        for event in block.clock_events:
            if not re.fullmatch(r"(?:posedge|negedge)\s+[A-Za-z_][\w$]*", event):
                issues.append(Issue(("blocks", i), "Clock event must be posedge/negedge followed by a signal"))
            elif event.split()[-1] not in known:
                issues.append(Issue(("blocks", i), f"Undeclared clock/reset: {event}"))
    for signal, uses in missing_signal_uses.items():
        if len(uses) == 1:
            index = next(iter(uses))
            issues.append(Issue(("blocks", index), f"Shared signal {signal} is undeclared; "
                                "if private or a typo, remove it from reads, writes, required_reads "
                                "and required_writes wherever it appears"))
            continue
        readers = ', '.join(blocks[i].id for i in sorted(uses) if signal in blocks[i].reads)
        writers = ', '.join(blocks[i].id for i in sorted(uses) if signal in blocks[i].writes)
        issues.append(Issue(("declarations",), f"Declare shared signal {signal}; "
                            f"read by {readers or 'none'}, written by {writers or 'none'}"))
    if not issues:
        try:order_graph({b.id: b.depends_on for b in blocks})
        except ValueError as exc:issues.append(Issue(("blocks",), str(exc)))
    return issues


def frame_constants(frame):
    """All parameter/localparam names, including comma-separated declarations."""
    from .contract_analysis import descendants
    from zerorepo.rtl_impl.debug_agent.trace_slicer import _get_ts_parser
    source = frame.encode()
    try:root = _get_ts_parser().parse(source).root_node
    except Exception as exc:raise PlanningEnvironmentError(f'RTL constant parser unavailable: {exc}') from exc
    return {source[node.start_byte:node.end_byte].decode() for node in descendants(root)
            if node.type == 'parameter_identifier' and node.parent.type == 'param_assignment'
            and node.end_byte > node.start_byte}


def frame_symbols(frame):
    from .contract_analysis import analyze_rtl
    from zerorepo.rtl_impl.port_contracts import ansi_module_ports
    report = analyze_rtl(frame, full_module=True)
    if report.analysis_mode != 'ast':
        raise PlanningEnvironmentError('RTL AST parser unavailable while checking shared declarations')
    return set(report.declarations) | {p.name for p in ansi_module_ports(frame)} | frame_constants(frame)


def repair_scope(candidate, issues):
    """Smallest replaceable entities, including a single block in a skeleton."""
    selected = []
    for issue in issues:
        path = issue.path
        target = path[:1]
        for index, part in enumerate(path):
            if isinstance(part, int) and path[index-1] in {
                'candidates', 'modules', 'blocks', 'requirements', 'responsibilities', 'obligations',
            }:
                target = path[:index+1]
        if not target or not isinstance(candidate, dict):
            return [()]  # A missing top-level key has no existing entity to preserve.
        if target not in selected:selected.append(target)
    # A whole-list target supersedes its individual entries.
    return [p for p in selected if not any(len(q) < len(p) and p[:len(q)] == q for q in selected)]


def at_path(candidate, path):
    for key in path:candidate = candidate[key]
    return candidate


def entity_schema(model, path):
    """Give a correction only the shape of the entity being replaced."""
    root = model.model_json_schema()
    def resolve(value):
        return root['$defs'][value['$ref'].rsplit('/', 1)[-1]] if '$ref' in value else value
    current = root
    for item in path:
        current = resolve(current)
        current = current.get('items', {}) if isinstance(item, int) else current.get('properties', {}).get(item, {})
    def inline(value):
        if isinstance(value, list):return [inline(v) for v in value]
        if isinstance(value, dict):return {k: inline(v) for k, v in resolve(value).items() if k not in {'title', '$defs'}}
        return value
    return inline(current)


def apply_replacements(candidate, response, scope):
    if scope == [()]:return response
    if not isinstance(response, dict) or set(response) != {"replacements"}:
        raise ValueError("Return replacements only for the requested paths")
    replacements = response["replacements"]
    if len(replacements) != len(scope) or {tuple(r["path"]) for r in replacements} != set(scope):
        raise ValueError("Replacement paths must match the requested scope exactly")
    result = deepcopy(candidate)
    for item in replacements:
        path = item["path"]
        parent = at_path(result, path[:-1])
        parent[path[-1]] = item["value"]
    return result


def planning_response(raw):
    """Normalize a single vendor XML tool call; design artifacts stay strict JSON."""
    try:return strict_json(raw)
    except ValueError:
        if not isinstance(raw, str) or not raw.lstrip().startswith(('<tool_call>', '<tool_calls>')):
            raise
    from xml.etree import ElementTree as ET
    try:root = ET.fromstring(raw.strip())
    except ET.ParseError as exc:raise ValueError(f'Invalid planning tool call: {exc}') from exc
    children = list(root)
    if len(children) != 1 or children[0].tag != 'invoke':
        raise ValueError('Return one planning tool call per response')
    invocation = children[0]
    name = invocation.attrib.get('name')
    if name not in {'read_spec', 'read_context', 'read_header', 'read_dependency_interface', 'query_rtl_kg'}:
        raise ValueError('Unknown planning tool')
    result = {'tool': name}
    for parameter in invocation:
        key = parameter.attrib.get('name')
        if parameter.tag != 'parameter' or not key or key in result or list(parameter):
            raise ValueError('Invalid or duplicate planning tool parameter')
        text = parameter.text or ''
        try:result[key] = strict_json(text)
        except ValueError:result[key] = text.strip()
    return result


def fragment_lookup_keys(call):
    ids = call.get('ids')
    if call['tool'] == 'read_spec' and isinstance(ids, list) and ids and all(isinstance(s, str) for s in ids):
        return [f'spec:{sid}' for sid in dict.fromkeys(ids)]
    return [f'{call["tool"]}:{fingerprint(call)}']


def fragment_tool_context(progress, context):
    original = context.get('original', {})
    return {key: value for key, value in progress.lookups.items()
            if not (key.startswith('spec:') and key.removeprefix('spec:') in original)}


def project_module_payload(payload, system, limit, *, preserve_original=False):
    """Fit optional evidence without truncating declarations, feedback or source sections."""
    projected = {**payload, 'context': dict(payload['context'])}

    def fits():
        return len(system) + len(json_text(projected)) <= limit

    for key in ('retrieved_context', 'original'):
        if fits():
            return projected
        if key != 'original' or not preserve_original:
            projected['context'].pop(key, None)
    if fits():
        return projected
    if 'tool_results' in projected:
        results = projected['tool_results'] = dict(projected['tool_results'])
        if results:
            projected['omitted_tool_results'] = 'Some lookups were omitted. Request only the evidence needed now.'
            for key in tuple(results):
                if fits():
                    break
                del results[key]
    if not fits() and 'tool_result' in projected:
        projected['tool_result'] = {'error': 'Lookup exceeded the remaining context. Request fewer source IDs, '
                                              'specific macro symbols, or a line range.'}
    return projected


def request(agent, model, context, *, operation, module="", validate=None, repair_context=None, images=None, max_api_attempts=None,
            code_only=False, defer_timeout=False, system_role=None):
    """Use existing request executor/journal; correct one entity without replaying the design."""
    executor = agent.llm_client.executor
    system_role = system_role or agent.system_role
    module_flow = getattr(agent, 'rtl_flow', 'repo') == 'module'
    supplied = agent.context_provider.get_stage_context(agent.stage_name, agent.compact_task,
        {'module': module, 'operation': operation, 'current': context})
    if supplied:context = {**context, 'retrieved_context': supplied}
    with executor.node(agent.stage_name, module, operation,
                       {"version": PLANNING_VERSION, "context": context, "schema": model.model_json_schema(),
                        'system_role': system_role}) as node:
        candidate = node.state.candidate
        if code_only and node.state.legacy_checkpoint and node.state.status == 'failed':
            error = node.state.last_error
            if ('reasoning_timeout' in error or 'planning budget exhausted' in error.casefold()
                    or node.state.api_attempts >= executor.max_attempts):
                raise FragmentNoProgress(f'Deferred from original planner: {error}',
                                         stage=agent.stage_name, module=module, operation=operation)
        issues = [Issue(tuple(i["path"]), i["message"]) for i in node.state.issues]
        fragment = node.state.fragment_progress if code_only else None
        retry_timeout = code_only and not defer_timeout and agent.llm_client.request_policy.get('stages', {}).get(
            agent.stage_name, {}).get('retry_reasoning_timeout_once') is True
        if candidate is not None:
            try:
                parsed = model.model_validate(candidate)
                if fragment is not None and validate is not None:
                    fragment.compiler_checks += 1
                    node.save()
                issues = validate(parsed) if validate else []
                if not issues:
                    executor.reuse(agent.stage_name, module, operation)
                    return parsed
            except ValidationError as exc:
                issues = [Issue(tuple(e["loc"]), e["msg"]) for e in exc.errors()]
        tool_result = None
        recovery_request = False
        limit = min(executor.max_attempts, max_api_attempts or executor.max_attempts)
        while node.state.api_attempts < limit and node.remaining > 0:
            scope = repair_scope(candidate, issues) if candidate is not None and issues else [()]
            code_correction = code_only and candidate is not None and issues and scope == [('code',)]
            if code_correction:
                # Code is already the entire replaceable entity. Keep the same
                # code-only protocol on initial generation and correction.
                payload = {"operation": operation, "context": repair_context(candidate, scope) if repair_context else context,
                           "candidate": candidate, "errors": [i.to_dict() for i in issues],
                           "schema": model.model_json_schema()}
                category = "correction"
            elif candidate is not None and issues and scope != [()]:
                entities = [{"path": list(p), "value": at_path(candidate, p) if p[0] in candidate else None,
                             "schema": entity_schema(model, p)} for p in scope]
                payload = {"operation": "replace_entities", "entities": entities,
                           "errors": [i.to_dict() for i in issues],
                           "context": repair_context(candidate, scope) if repair_context else context,
                           "response": {"replacements": [{"path": "same path array", "value": "corrected entity"}]}}
                category = "correction"
            else:
                payload = {"operation": operation, "context": context, "schema": model.model_json_schema()}
                if issues:payload["errors"] = [i.to_dict() for i in issues]
                category = "correction" if issues else ("tool_followup" if tool_result is not None else "initial")
            if tool_result is not None:payload["tool_result"] = tool_result
            if fragment is not None:
                collected = fragment_tool_context(fragment, payload['context'])
                if len(collected) > 1 or (collected and tool_result is None):
                    payload['tool_results'] = collected
                    if tool_result is not None and not {'error', 'format_error', 'replacement_error'}.intersection(tool_result):
                        payload.pop('tool_result', None)
                if code_correction or fragment.submit_only:
                    payload['response_mode'] = 'submit_code' if fragment.submit_only else 'correct_code'
                if recovery_request:
                    payload['request_recovery'] = 'The previous response timed out before any code. Answer directly and concisely.'
                    category = 'reasoning_retry'
            memory = agent._create_stage_memory()
            system = system_role + (
                '\nReturn JSON only. No runtime metadata, confidence or formal obligations. '
                'Use read_spec/source IDs or read_context/module/block IDs on demand: '
                '{"tool":"read_spec","ids":["S1"]} or {"tool":"read_context","module":"name","block":"id"}. '
                'List source locations with {"tool":"read_spec","ids":[]}; read a frozen public header '
                'with {"tool":"read_header","name":"config.v"}. '
                'Query the scoped graph with {"tool":"query_rtl_kg","module":"name"}.')
            if code_correction:
                system += ('\nCorrect the reported issue and return the entire fragment as {"code":"..."}. '
                           'If the frozen inputs omit a necessary design value, return '
                           '{"missing_spec":"state the exact missing condition or value"}.')
            if fragment is not None and fragment.submit_only:
                system += '\nSubmit your response now using the evidence already provided. No further tool requests.'
            if module_flow:
                system += ('\nRead a single frozen interface with {"tool":"read_dependency_interface","module":"name"}. '
                           'For a long interface use start_line and line_count. Read only needed macro definitions '
                           'with {"tool":"read_header","name":"config.v","symbols":["MACRO"]}.')
                payload = project_module_payload(payload, system, executor.max_prompt_chars,
                                                 preserve_original=agent.stage_name == 'stage1_contracts')
                node.state.prompt_budget.update(
                    components={key: len(json_text(value)) for key, value in payload.items() if key != 'context'},
                    context_sections={key: len(json_text(value)) for key, value in payload['context'].items()})
            memory.add_message(SystemMessage(content=system))
            prompt = json_text(payload)
            memory.add_message(UserMessage(content=prompt))
            node.state.content_rounds += 1
            node.state.targets = {'paths': [list(p) for p in scope], 'full': bool(issues and scope == [()])}
            node.save()
            try:
                raw = agent._complete_public(memory=memory, images=images, module=module, attempt=node.state.content_rounds)
            except LLMRequestTimeoutError as exc:
                if (not retry_timeout or fragment.reasoning_retry_used or node.state.api_attempts >= limit
                        or exc.diagnostics.get('timeout_reason') != 'reasoning_timeout'
                        or exc.diagnostics.get('content_chars') != 0):
                    raise
                deadline = agent.llm_client.request_options(stage=agent.stage_name, module=module).reasoning_timeout_seconds
                if deadline is None or node.remaining <= deadline:
                    raise
                fragment.reasoning_retry_used = True
                recovery_request = True
                node.save()
                agent.logger.info('Retrying %s/%s after a reasoning timeout with no body', module, operation)
                continue
            recovery_request = False
            record_payload(agent.output_root, stage=agent.stage_name, module=module, operation=operation,
                           category=category, payload=payload, raw=raw)
            try:
                output = planning_response(raw)
            except (ValueError, TypeError) as exc:
                # A truncated/malformed response does not replace an existing
                # design, and the next request retains the same entity scope.
                tool_result = {"format_error": str(exc)}
                issues = issues or [Issue((), 'Malformed JSON: ' + str(exc))]
                node.inspect(candidate, issues)
                node.state.last_error = str(exc)
                node.save()
                continue
            for key in ("_public_start", "_public_progress"):
                if isinstance(output, dict):output.pop(key, None)
            if code_correction and isinstance(output, dict) and set(output) == {'missing_spec'}:
                detail = output['missing_spec']
                if isinstance(detail, str) and detail.strip():
                    raise FragmentSpecIncomplete(f'Incomplete fragment specification for {module}/{operation}: {detail.strip()[:1000]}',
                                                 stage=agent.stage_name, module=module, operation=operation)
            if isinstance(output, dict) and "tool" in output:
                # Valid tool requests are not malformed design candidates.
                if candidate is None:issues = []
                if fragment is not None:
                    fragment.lookup_requests += 1
                    if fragment.submit_only:
                        raise FragmentNoProgress(f'Fragment {module}/{operation} requested another lookup after being asked to submit code',
                                                 stage=agent.stage_name, module=module, operation=operation)
                    keys = fragment_lookup_keys(output)
                    available = fragment.lookups
                    if module_flow:
                        tool_evidence = payload.get('tool_result', {})
                        available = {key for key, value in fragment.lookups.items()
                                     if key in payload.get('tool_results', {}) or value == tool_evidence
                                     or (key.startswith('spec:') and key.removeprefix('spec:') in tool_evidence)}
                    already_available = all(key in available or
                        (key.startswith('spec:') and key.removeprefix('spec:') in payload['context'].get('original', {}))
                        for key in keys)
                    if already_available:
                        fragment.submit_only = True
                        tool_result = {'error': 'This information is already in the supplied evidence. Submit the code now.'}
                        node.inspect(candidate, issues, node.state.targets)
                        continue
                    if code_correction:
                        fragment.submit_only = True
                    if all(key.startswith('spec:') for key in keys):
                        output = {**output, 'ids': [key.removeprefix('spec:') for key in keys
                                                   if key not in available
                                                   and key.removeprefix('spec:') not in payload['context'].get('original', {})]}
                try:tool_result = agent.compact_tools(output)
                except (ValueError, KeyError, TypeError) as exc:tool_result = {'error': str(exc)}
                if '_images' in tool_result:
                    images = tool_result.pop('_images')
                if fragment is not None:
                    for key in keys:
                        if key.startswith('spec:') and key.removeprefix('spec:') in tool_result:
                            fragment.lookups[key] = {key.removeprefix('spec:'): tool_result[key.removeprefix('spec:')]}
                        elif not key.startswith('spec:') or 'error' in tool_result:
                            fragment.lookups[key] = tool_result
                node.inspect(candidate, issues, node.state.targets)
                continue
            try:
                proposed = output if code_correction else apply_replacements(candidate, output, scope)
                parsed = model.model_validate(proposed)
                if fragment is not None:
                    tool_result = None
                    fragment.code_candidates += 1
                    current = fingerprint(dump(parsed))
                    if code_correction and current == fragment.validated_fingerprint:
                        raise FragmentNoProgress(f'Fragment {module}/{operation} returned the same rejected code',
                                                 stage=agent.stage_name, module=module, operation=operation)
                    fragment.compiler_checks += validate is not None
                    fragment.validated_fingerprint = current
                # A validator/tool interruption must retain the response which
                # was actually paid for, so resume can recheck it without I/O.
                node.inspect(dump(parsed), issues, node.state.targets)
                proposed_issues = validate(parsed) if validate else []
                if fragment is not None and proposed_issues:
                    if code_correction:
                        node.inspect(dump(parsed), proposed_issues)
                        raise FragmentNoProgress(f'Local correction did not resolve {module}/{operation}',
                                                 stage=agent.stage_name, module=module, operation=operation)
                candidate, issues = dump(parsed), proposed_issues
            except ValidationError as exc:
                candidate = proposed
                issues = [Issue(tuple(e["loc"]), e["msg"]) for e in exc.errors()]
            except (ValueError, KeyError, TypeError) as exc:
                # Keep accepted entities when the replacement envelope is malformed.
                issues = issues or [Issue((), str(exc))]
                tool_result = {"replacement_error": str(exc)}
            node.inspect(candidate, issues, {"paths": [list(p) for p in repair_scope(candidate, issues)]})
            if not issues:
                node.state.status = "completed"
                node.save()
                agent.artifact_sink.record_stage_output(agent.stage_name, parsed, agent.compact_task)
                return parsed
        raise PlanningBudgetExceeded("Compact planning budget exhausted; accepted entities and request ledger retained",
                                     stage=agent.stage_name, module=module, operation=operation)


def group_fragments(ordered, obligation_members, limit):
    """Split the stable topological order at boundaries with minimal shared obligations."""
    groups = []
    pending = list(ordered)
    while pending:
        if len(pending) <= limit:
            groups.append(pending)
            break

        def boundary_cost(size):
            left, right = set(pending[:size]), set(pending[size:])
            return sum(bool(members & left and members & right) for members in obligation_members), -size

        size = min(range(1, limit + 1), key=boundary_cost)
        groups.append(pending[:size])
        pending = pending[size:]
    return groups
