"""Legacy fragment generator retained for frozen compatibility cases.

New ``module_context_v1`` runs use ``NativePlannerRunner``'s atomic module
generator and never enter this agent.
"""
from pathlib import Path
import json
import re

from .base import BaseStageAgent
from ..schemas.compact import Code, PLANNING_VERSION
from ..schemas.observed import ObservedFragmentContract
from ..utils.compact_planning import request, dump, fingerprint, Issue, frame_symbols, frame_constants, boundary_summary
from ..utils.artifact_store import atomic_write_json, atomic_write_text
from ..utils.contract_analysis import base_signal
from ..utils.compiler_check import checked_analysis, require_structure
from ..utils.execution import FragmentNoProgress, FragmentSpecIncomplete, PlanningBudgetExceeded, current_node
from ..utils.module_evidence import macro_definitions
from zerorepo.rpg_gen.base.llm_client.errors import LLMRequestTimeoutError
from zerorepo.rtl_impl.planning_version import StructureUnavailable


def fragment_dependencies(blocks, block_id):
    dependencies = set()
    pending = list(blocks[block_id].depends_on)
    while pending:
        dependency = pending.pop()
        if dependency not in dependencies:
            dependencies.add(dependency)
            pending.extend(blocks[dependency].depends_on)
    return dependencies


def fragment_issues(code, skeleton, block, child_interfaces=None, *, support_code='', retain_unconfirmed=False, required_writes=None, combinational_outputs=(),
                    **compiler_options):
    if re.search(r'\b(?:module|endmodule)\b', re.sub(r'//[^\n]*|/\*.*?\*/', '', code, flags=re.S)):
        issue = 'Return module body fragment only; instantiate fixed dependencies without defining them'
        return [Issue(('code',), issue)], ObservedFragmentContract(
            code_fingerprint=fingerprint(code), syntax_check={'status': 'fail', 'errors': [issue]})
    frame = skeleton.header + '\n' + skeleton.declarations + '\nendmodule\n'
    compile_frame = frame.rsplit('endmodule', 1)[0] + '\n' + support_code + '\nendmodule\n' if support_code else frame
    report = checked_analysis(code, module_frame=compile_frame, child_interfaces=child_interfaces, **compiler_options)
    issues = []
    if report.syntax_check['status'] == 'fail':
        issues.append(Issue(('code',), 'RTL compiler rejected fragment: ' + '; '.join(report.syntax_check['errors'])))
        if report.structural_status == 'unavailable':return issues, report
    shared = frame_symbols(frame) | {p['name'] for p in report.ports}
    shared_lines = frame.rsplit('endmodule', 1)[0].strip().count('\n')
    context_lines = compile_frame.rsplit('endmodule', 1)[0].strip().count('\n')
    shared.update(name for name, sites in report.context_declaration_sites.items()
                  if any(site <= shared_lines - context_lines for site in sites))
    if report.structural_status != 'checked':
        # An independent compiler-proven forbidden driver is actionable even
        # when other AST facts are unknown. Missing writes/reads are not.
        forbidden = set(report.syntax_check.get('verified_writes', ())).intersection(shared) - set(block.writes)
        if forbidden:
            issues.append(Issue(('code',), 'Fragment drives another block shared signal: ' + ', '.join(sorted(forbidden))))
            return issues, report
        if retain_unconfirmed and report.syntax_check['status'] == 'pass':
            return issues, report
        require_structure(report)
    outputs = {base_signal(w) for w in report.writes + report.potential_writes}
    if outputs.intersection(shared) - set(block.writes):
        issues.append(Issue(('code',), 'Fragment drives another block shared signal: ' +
                            ', '.join(sorted(outputs.intersection(shared) - set(block.writes)))))
    expected_writes = set(block.writes if required_writes is None else required_writes)
    if expected_writes - outputs:
        issues.append(Issue(('code',), 'Missing shared writes: ' + ', '.join(sorted(expected_writes - outputs))))
    # Constants are immutable module context. Clock/reset signals already have
    # an explicit boundary in clock_events; no duplicate reads entry is needed.
    implicit_reads = frame_constants(frame) | {event.split()[-1] for event in block.clock_events}
    unexpected_reads = set(report.reads).intersection(shared) - set(block.reads) - set(block.writes) - implicit_reads
    if unexpected_reads:
        issues.append(Issue(('code',), 'Unplanned shared reads: ' + ', '.join(sorted(unexpected_reads))))
    for name in set(report.declarations).intersection(shared):
        issues.append(Issue(('code',), f'Do not redeclare shared signal {name}'))
    clock_conflicts = {}
    for assignment in report.assignments:
        if assignment.scope != 'module':continue
        targets = {base_signal(w) for w in assignment.targets}.intersection(shared)
        actual = tuple(sorted(set(assignment.clock_events)))
        for target in targets:
            expected = () if target in combinational_outputs else tuple(sorted(set(block.clock_events)))
            if expected != actual:
                signals, first_line = clock_conflicts.setdefault((expected, actual), (set(), assignment.line))
                signals.add(target)
                clock_conflicts[expected, actual] = (signals, min(first_line, assignment.line))
    for (expected, actual), (signals, first_line) in clock_conflicts.items():
        issues.append(Issue(('code',), 'Shared assignment clock/reset events differ from block boundary for '
                            f'{sorted(signals)} from source line {first_line}. '
                            f'Expected {list(expected)}, observed {list(actual)}.'))
    return issues, report


class Stage5Agent(BaseStageAgent):
    stage_name = 'stage5_codegen'
    system_role = ('Implement only the requested RTL block. Output {"code":"..."}, no planning metadata. '
                   'Use the fixed header and shared declarations without repeating them. '
                   'Read/write boundaries apply to shared signals. Private local variables and helper functions are allowed. '
                   'Respect requirement priority, reset, hold and latency. Implement this block without redesigning the module. '
                   'Requirement source_refs identify frozen original sections; use read_spec to resolve ambiguous behavior.')

    def run_module(self, task_input, partial_artifacts, module):
        skeleton = partial_artifacts['skeletons'][module]
        index = partial_artifacts['indices'][module]
        blocks = {b.id: b for b in skeleton.blocks}
        sources, requirements = partial_artifacts['sources'], partial_artifacts['requirements']
        completed = {}
        defer = partial_artifacts.get('continue_partial', False)
        frame = {'header': skeleton.header, 'declarations': skeleton.declarations}
        for bid in index.block_ids:
            block = blocks[bid]
            # Immediate dependencies only; other fragments remain available through read_context.
            dependencies = {d: {'block': dump(blocks[d]), 'code': completed[d]['code']}
                            for d in block.depends_on}
            for d, item in dependencies.items():
                if completed[d].get('status'):
                    item['status'] = completed[d]['status']
            # Elaboration needs transitive helpers too; this support code is
            # local compiler input, not extra model-visible planning context.
            support_ids = fragment_dependencies(blocks, bid)
            # A compiler-accepted helper can supply its declaration during
            # local validation. Its users remain provisional until assembly.
            support_code = '\n'.join(v['code'] for d, v in completed.items() if d in support_ids and (
                not v.get('status') or (blocks[d].kind == 'function' and v['status'] == 'structure_unconfirmed')))
            unresolved = [d for d in blocks if d in support_ids and completed[d].get('status')]
            unconfirmed_helpers = [d for d in unresolved if blocks[d].kind == 'function'
                                   and completed[d]['status'] == 'structure_unconfirmed']
            if task_input.rtl_flow == 'module':
                interfaces = partial_artifacts['module_interfaces'] if block.kind == 'instance' else {}
            else:
                interfaces = partial_artifacts['interfaces_for'][module]
            context = {**sources.relevant(requirements, block.requirement_refs, include_original=False), **frame,
                       'block': dump(block), 'direct_dependencies': dependencies,
                       'child_interfaces': interfaces,
                       'fixed_boundary': boundary_summary(partial_artifacts['boundary'])}
            key = fingerprint({'version': PLANNING_VERSION, 'context': context,
                               'model': self.llm_client.executor.model})
            path = Path(self.output_root) / f'generate/fragments/{module}/{bid}.v'
            state_path = path.with_suffix('.json')
            saved = json.loads(state_path.read_text()) if state_path.exists() else None
            upgraded = partial_artifacts.get('upgrade')
            legacy_key = fingerprint({'version': upgraded['from_version'], 'context': context,
                                      'model': self.llm_client.executor.model}) if upgraded else None
            status = None
            if saved and saved['input_fingerprint'] in (key, legacy_key) and saved.get('version') in (
                    PLANNING_VERSION, upgraded['from_version'] if upgraded else PLANNING_VERSION):
                if not path.is_file() or fingerprint(path.read_text()) != saved['code_fingerprint']:
                    raise ValueError(f'Fragment checkpoint modified: {path}')
                code = path.read_text()
                observed = saved['observed']
                status = saved.get('status')
            elif saved and upgraded:
                raise ValueError(f'Cannot reuse verified fragment with changed inputs: {module}/{bid}')
            else:
                evidence = {}
                def repair_context(candidate, scope):
                    original = sources.relevant(requirements, block.requirement_refs)['original']
                    macros = set(re.findall(r'`([A-Za-z_]\w*)', str(candidate.get('code', ''))))
                    definitions = {}
                    module_flow = task_input.rtl_flow == 'module'
                    headers = (partial_artifacts['boundary'].get('fixed_headers', ()) if module_flow else
                               partial_artifacts.get('compiler_headers', ()))
                    for name in headers:
                        for folder in partial_artifacts.get('compiler_include_dirs', ()):
                            path = Path(folder) / name
                            if path.is_file():
                                text = path.read_text()
                                if module_flow:
                                    if values := macro_definitions(text, macros):
                                        definitions[name] = values
                                else:
                                    definitions[name] = [
                                        line.strip() for line in text.splitlines()
                                        if (macro := re.match(r'\s*`define\s+(\w+)', line)) and macro[1] in macros
                                    ]
                                break
                    return {**context, 'original': original, 'referenced_public_macro_definitions': definitions}

                def validate(candidate):
                    issues, report = fragment_issues(candidate.code, skeleton, block,
                            partial_artifacts['child_port_interfaces'],
                            support_code=support_code, retain_unconfirmed=defer,
                            interfaces=partial_artifacts['interfaces_for'][module],
                            include_dirs=partial_artifacts.get('compiler_include_dirs', ()),
                            headers=partial_artifacts.get('compiler_headers', ()),
                            evidence_dir=Path(self.output_root) / f'generate/metadata/compiler/{module}/{bid}')
                    evidence['observed'] = {'reads': report.reads, 'writes': report.writes,
                        'declarations': list(report.declarations), 'syntax_check': report.syntax_check,
                        'structural_status': report.structural_status, 'diagnostics': report.diagnostics}
                    if defer and report.syntax_check['status'] == 'pass' and not issues and (
                            report.structural_status != 'checked' or unconfirmed_helpers):
                        node = current_node()
                        progress = node.state.fragment_progress
                        progress.unconfirmed_candidate = {'code': candidate.code, 'observed': evidence['observed']}
                        node.save()
                        locations = next((d for d in report.diagnostics if d.startswith('AST diagnostics: ')), '')
                        if re.search(r'source line [1-9]\d*', locations) and re.search(r'\bfunction\b', candidate.code):
                            # The parser supplied actionable locations. One
                            # syntactic rewrite may clarify the helper body.
                            if progress.structure_rewrite_at in (None, node.state.api_attempts):
                                progress.structure_rewrite_at = node.state.api_attempts
                                node.save()
                                return [Issue(('code',), locations + ' Re-express the affected helper using '
                                    'straightforward assignments or a single concatenated return. Preserve '
                                    'its signature, bit ordering and shared-signal contract.')]
                        if unconfirmed_helpers:
                            raise StructureUnavailable('Fragment depends on unconfirmed helpers: ' + ', '.join(unconfirmed_helpers))
                        require_structure(report)
                    if defer and report.syntax_check['status'] == 'fail' and unresolved:
                        for diagnostic in report.syntax_check.get('errors', ()):
                            if re.search(r'not found|undefined|can.t find|unresolved|can.t resolve', diagnostic, re.I) and any(
                                    re.search(rf'\b{re.escape(d)}\b', diagnostic) for d in unresolved):
                                raise FragmentNoProgress('Missing dependency during fragment compile: ' + diagnostic)
                    return issues
                operation = f'fragment_{bid}'
                try:
                    result = request(self, Code, context, operation=operation, module=module,
                        validate=validate, code_only=True, repair_context=repair_context, defer_timeout=defer,
                        images=sources.image_paths([sid for r in requirements if r.id in block.requirement_refs for sid in r.source_refs]))
                    code = result.code
                    observed = evidence['observed']
                except (PlanningBudgetExceeded, FragmentSpecIncomplete, LLMRequestTimeoutError, StructureUnavailable) as exc:
                    if not defer:
                        raise
                    node = self.llm_client.executor.operation_checkpoint(self.stage_name, module, operation)
                    candidate = node.candidate if isinstance(node.candidate, dict) else {}
                    last_code = candidate.get('code', '')
                    usable = node.fragment_progress.unconfirmed_candidate
                    status = 'structure_unconfirmed' if usable else 'missing'
                    code = usable.get('code', '')
                    recorded = usable.get('observed', evidence.get('observed', {}))
                    observed = {**recorded, 'diagnostics': [str(exc), *recorded.get('diagnostics', ()), *(
                        issue['message'] for issue in node.issues)], 'last_candidate': last_code,
                        'deferred_dependencies': unresolved}
                    if isinstance(exc, LLMRequestTimeoutError):
                        observed['timeout_reason'] = exc.diagnostics.get('timeout_reason')
                    self.logger.warning('Deferring %s/%s to assembly (%s): %s', module, bid, status, exc)
                atomic_write_text(path, code)
                atomic_write_json(state_path, {'version': PLANNING_VERSION, 'input_fingerprint': key,
                    'code_fingerprint': fingerprint(code), 'block_id': bid, 'observed': observed, 'status': status})
            completed[bid] = {'code': code, 'path': str(path), 'code_fingerprint': fingerprint(code), 'observed': observed}
            if status:
                completed[bid]['status'] = status
            else:
                self.compact_fragment_completed(module, bid, completed[bid])
        return completed
