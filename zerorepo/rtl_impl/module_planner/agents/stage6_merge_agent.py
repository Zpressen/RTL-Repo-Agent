"""Legacy fragment assembly for frozen compatibility cases.

Module-context runs validate complete modules directly and do not invoke this
fragment merger.
"""
import re
from pathlib import Path
from pydantic import BaseModel, ConfigDict
from .base import BaseStageAgent
from .stage5_agent import fragment_dependencies, fragment_issues
from ..schemas.compact import Code
from ..utils.compact_planning import Issue, request
from ..utils.contract_analysis import base_signal, overlaps
from ..utils.execution import PlanningBudgetExceeded
from ..utils.compiler_check import checked_analysis, require_structure
from .global_defines import ensure_header_prefix
from zerorepo.rpg_gen.base.llm_client.errors import LLMRequestTimeoutError
from zerorepo.rtl_impl.planning_version import StructureUnavailable


class DeferredFragments(BaseModel):
    model_config = ConfigDict(extra='forbid')
    fragments: dict[str, str]


def assembly_issues(code, skeleton, module, *, integration_proposal=False, free_body=False, combinational_outputs=(), **compiler_options):
    from zerorepo.rtl_impl.port_contracts import ansi_module_ports
    frame = skeleton.header + '\n' + skeleton.declarations + '\nendmodule'
    issues = []
    declarations = re.sub(r'//[^\n]*|/\*.*?\*/', '', code, flags=re.S)
    if re.findall(r'\bmodule\s+([\w$]+)', declarations) != [module]:issues.append('Wrong module boundary')
    if ansi_module_ports(code) != ansi_module_ports(frame):issues.append('Interface changed during assembly')
    report = checked_analysis(code, full_module=True, **compiler_options)
    if report.syntax_check['status'] == 'fail':
        issues.append('RTL compiler rejected assembly: ' + '; '.join(report.syntax_check['errors']))
        if report.structural_status == 'unavailable':return issues, report
    if integration_proposal and report.structural_status != 'checked':
        issues.append('Cannot verify integration proposal structure: ' + ', '.join(report.diagnostics))
        return issues, report
    require_structure(report)
    for name, sites in report.declaration_sites.items():
        if len(sites) > 1:
            # Non-ANSI "output q; reg q;" is one port plus its storage
            # declaration, not two conflicting declarations.
            port = next((p for p in ansi_module_ports(frame) if p.name == name), None)
            storage = re.search(r'\breg\b[^;]*\b' + re.escape(name) + r'\b[^;]*;', skeleton.declarations)
            non_ansi = not re.search(r'\(\s*(?:input|output|inout)\b', skeleton.header)
            if not (len(sites) == 2 and port and port.direction == 'output' and storage and non_ansi):
                issues.append(f'Duplicate shared declaration: {name}')
    owners = []
    clocks = {s: (() if s in combinational_outputs else b.clock_events) for b in skeleton.blocks for s in b.writes}
    for assignment in report.assignments:
        if assignment.scope != 'module':continue
        for target in assignment.targets:
            name = base_signal(target)
            if any(pid != assignment.process_id and overlaps(previous, target) for previous, pid in owners):
                issues.append(f'Multiple drivers: {name}')
            owners.append((target, assignment.process_id))
            if not free_body and name in clocks and set(clocks[name]) != set(assignment.clock_events):
                issues.append(f'Clock/reset events changed: {name}')
    return list(dict.fromkeys(issues)), report


class Stage6MergeAgent(BaseStageAgent):
    stage_name = 'stage6_merge'
    system_role = ('Repair integration of the supplied RTL fragments once. Preserve the exact interface and behavior. '
                   'Return only {"code":"complete module"}. Fixed dependency implementations are forbidden.')

    def run_module(self, module, skeleton, fragments, index, *, continue_partial=False, **compiler_options):
        deferred = {bid: {'status': fragment['status'], 'block': block.model_dump(mode='json'),
                          'diagnostics': fragment['observed'].get('diagnostics', []),
                          'candidate': fragment['code'] or fragment['observed'].get('last_candidate', ''),
                          'timeout_reason': fragment['observed'].get('timeout_reason')}
                    for block in skeleton.blocks if (bid := block.id) in fragments
                    and (fragment := fragments[bid]).get('status')}
        def assemble(bodies):
            return ensure_header_prefix('\n'.join([skeleton.header, skeleton.declarations,
                *(bodies[bid] or f'// Missing fragment {bid}' for bid in index.block_ids), 'endmodule', '']),
                compiler_options.get('headers', ()))

        bodies = {bid: fragments[bid]['code'] for bid in index.block_ids}
        code = assemble(bodies)
        issues, report = assembly_issues(code, skeleton, module, integration_proposal=continue_partial, **compiler_options)
        merge_warranted = any(not issue.startswith('Cannot verify integration proposal structure') for issue in issues)
        missing = [bid for bid, item in deferred.items() if item['status'] == 'missing']
        if missing:
            issues.append('Missing fragments: ' + ', '.join(missing))
        handoff = {'deferred': deferred, 'missing': missing, 'assembly_issues': issues,
                   'compile_status': report.syntax_check['status'], 'structural_status': report.structural_status,
                   'merge_accepted': False}
        if merge_warranted or deferred:
            def validate(proposal):
                nonlocal proposed_report
                if deferred:
                    if set(proposal.fragments) != set(deferred) or any(
                            not text.strip() or '// Missing fragment' in text for text in proposal.fragments.values()):
                        return [Issue(('fragments',), 'Provide nonempty code for exactly the deferred fragment IDs')]
                    replacement = {**bodies, **proposal.fragments}
                    blocks = {block.id: block for block in skeleton.blocks}
                    children = compiler_options.get('child_interfaces')
                    for bid in index.block_ids:
                        if bid not in deferred:
                            continue
                        support = fragment_dependencies(blocks, bid)
                        support_code = '\n'.join(replacement[d] for d in index.block_ids if d in support)
                        options = {k: v for k, v in compiler_options.items() if k != 'child_interfaces'}
                        if options.get('evidence_dir'):
                            options['evidence_dir'] = Path(options['evidence_dir']) / 'deferred' / bid
                        try:
                            violations, observed = fragment_issues(replacement[bid], skeleton, blocks[bid],
                                children, support_code=support_code, **options)
                        except StructureUnavailable as exc:
                            return [Issue(('fragments', bid), str(exc))]
                        if violations:
                            return [Issue(('fragments', bid), violation.message) for violation in violations]
                        if blocks[bid].kind == 'function' and not observed.functions:
                            return [Issue(('fragments', bid), 'Restore the required helper function')]
                    proposed = assemble(replacement)
                else:
                    proposed = ensure_header_prefix(proposal.code, compiler_options.get('headers', ()))
                problems, proposed_report = assembly_issues(
                    proposed, skeleton, module, integration_proposal=True, **compiler_options)
                if missing and not problems:
                    required_writes = {name for bid in missing for name in deferred[bid]['block']['writes']}
                    supplied_writes = {base_signal(name) for name in
                                       proposed_report.writes + proposed_report.potential_writes}
                    if any(f'// Missing fragment {bid}' in proposed for bid in missing):
                        problems.append('Integration still contains missing-fragment placeholders')
                    if required_writes - supplied_writes:
                        problems.append('Integration still lacks planned writes: ' +
                                        ', '.join(sorted(required_writes - supplied_writes)))
                return [Issue(('code',), issue) for issue in problems]

            proposed_report = None
            try:
                result = request(self, DeferredFragments if deferred else Code, {'module': module, 'header': skeleton.header,
                    'declarations': skeleton.declarations, 'candidate': code, 'errors': issues,
                    **({'deferred_fragments': deferred} if deferred else {})},
                    operation='integration_once', module=module, max_api_attempts=1, validate=validate,
                    system_role=('Repair only the deferred RTL fragments. Return a fragments object keyed by '
                                 'their exact IDs. Each value is a module-body fragment obeying its contract.'
                                 if deferred else None))
                code = assemble({**bodies, **result.fragments}) if deferred else ensure_header_prefix(
                    result.code, compiler_options.get('headers', ()))
                issues, report = [], proposed_report
                handoff['merge_accepted'] = True
                handoff['resolved_compile_status'] = report.syntax_check['status']
                handoff['resolved_structural_status'] = report.structural_status
            except (PlanningBudgetExceeded, LLMRequestTimeoutError) as exc:
                if isinstance(exc, LLMRequestTimeoutError) and not continue_partial:
                    raise
                handoff['merge_error'] = str(exc)
                self.logger.warning('Integration did not produce an accepted candidate; proceeding with assembled RTL: %s', exc)
        if continue_partial or deferred or issues or 'merge_error' in handoff:
            from ..utils.artifact_store import atomic_write_json
            atomic_write_json(self.output_root / f'generate/metadata/handoff/{module}.json', handoff)
        return code, issues, report
