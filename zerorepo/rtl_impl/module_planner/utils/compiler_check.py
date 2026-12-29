"""Compiler syntax evidence for planning; never compile reference implementations."""
from pathlib import Path
from bisect import bisect_right
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from xml.etree import ElementTree as ET

from .artifact_store import atomic_write_json
from .local_repair import fingerprint
from zerorepo.rtl_impl.planning_version import PlanningEnvironmentError, StructureUnavailable
from zerorepo.rtl_impl import reference_isolation


# Verilator warnings that indicate a deterministic RTL integration risk.  The
# compiler is still invoked with ``-Wno-fatal`` so the host can classify the
# warning and return a useful repair diagnostic instead of losing the report.
DETERMINISTIC_WARNING_KINDS = frozenset({
    "WIDTHTRUNC", "WIDTHEXPAND", "IMPLICIT", "MULTIDRIVEN", "UNDRIVEN",
    "PINMISSING", "PINNOCONNECT", "CASEWITHX", "CASEINCOMPLETE",
})


def compiler_binary():
    from zerorepo.experiments.config import toolchain_bin
    directory = toolchain_bin({})
    tool = shutil.which('verilator') or str(Path(directory) / 'verilator')
    if not directory or not Path(tool).is_file():
        raise PlanningEnvironmentError('Required RTL compiler Verilator is unavailable')
    return tool


def active_header_macros(headers, *, include_dirs, public_headers):
    return set(active_header_definitions(headers, include_dirs=include_dirs, public_headers=public_headers))


def active_header_definitions(headers, *, include_dirs, public_headers):
    """Read only active definitions, including values, from the compiler preprocessor."""
    if not headers:
        return {}
    with tempfile.TemporaryDirectory(prefix='rtl-macros-') as temporary:
        work = Path(temporary)
        source = work / 'headers.sv'
        source.write_text(''.join(f'`include "{name}"\n' for name in headers))
        include_dirs = [str(Path(directory).resolve()) for directory in include_dirs]
        allowed = tuple(Path(directory) / name for directory in include_dirs for name in public_headers
                        if Path(name).name == name and (Path(directory) / name).is_file())
        command = [compiler_binary(), '-E', '--dump-defines', '--sv',
                   *(f'-I{directory}' for directory in include_dirs), str(source)]
        try:
            command = reference_isolation.compiler_command(command, cwd=work, headers=allowed)
            result = subprocess.run(command, cwd=work, capture_output=True, text=True, timeout=30)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            raise PlanningEnvironmentError(f'Frozen RTL macro preprocessing could not complete: {exc}') from exc
        if result.returncode:
            raise PlanningEnvironmentError('Frozen RTL macro preprocessing failed: ' + result.stderr[-2000:])
        return {name: value.strip() for name, value in
                re.findall(r'^`define[ \t]+([A-Za-z_][\w$]*)(.*)$', result.stdout, re.M)}


def check_compiler(code, *, interfaces=None, include_dirs=(), headers=(), evidence_dir=None, timeout=60,
                   first_body_line=1, structure_fallback=False, public_headers=None,
                   warning_policy="advisory", top_module=None):
    """Return real compiler evidence and source-index groups from its XML AST.

    Child bodies are interface-only stubs. Warnings are not failures. Compiler
    crashes, unsupported options, missing resources and deadlines interrupt the
    environment; these must never become requests to rewrite the candidate.

    ``warning_policy`` controls host classification after compilation.  The
    default preserves historical behavior.  Module-context validation requests
    ``deterministic`` and promotes width, connectivity, and driver warnings to
    blocking diagnostics without changing the compiler invocation.
    """
    from zerorepo.experiments.realbench import compile_command
    tool = compiler_binary()
    include_dirs = [str(Path(p).resolve()) for p in include_dirs]
    inputs = {}
    for raw in headers:
        p = next((Path(d) / raw for d in include_dirs if (Path(d) / raw).is_file()), None)
        if p is None or Path(raw).name != raw:
            raise PlanningEnvironmentError(f'Frozen public header unavailable: {raw}')
        inputs[raw] = hashlib.sha256(p.read_bytes()).hexdigest()
    header_prefix = ''.join(f'`include "{h}"\n' for h in headers)
    source = header_prefix + code
    clean = re.sub(r'//[^\n]*|/\*.*?\*/', '', code, flags=re.S)
    match = re.search(r'\bmodule\s+([\w$]+)', clean)
    top = top_module or (match[1] if match else '__missing_top__')
    stubs = '\n'.join(value for name, value in (interfaces or {}).items() if name != top)
    key = fingerprint({'source': source, 'interfaces': stubs, 'headers': inputs,
                       'includes': include_dirs, 'first_body_line': first_body_line,
                       'top_module': top, 'warning_policy': warning_policy,
                       'tool': tool, 'tool_stat': Path(tool).stat().st_mtime_ns})
    temporary = tempfile.TemporaryDirectory(prefix='rtl-compiler-check-') if evidence_dir is None else None
    work = (Path(temporary.name) if temporary else Path(evidence_dir) / key).resolve()
    work.mkdir(parents=True, exist_ok=True)
    # Each directory holds an immutable candidate and compiler invocation. No
    # failed/timeout result is cached as a deterministic functional verdict.
    candidate = work / 'candidate.sv'
    candidate.write_text(source)
    stub = work / 'interfaces.sv'
    stub.write_text(stubs)
    xml = work / 'compiler.xml'
    cmd = [tool, '--xml-only', '--xml-output', str(xml), '--Mdir', str(work / 'obj'),
           '--sv', '--timing', '-Wno-fatal', '--top-module', top,
           *(f'-I{d}' for d in include_dirs), str(candidate)]
    if stubs.strip():cmd.append(str(stub))
    result = {'status': 'tool_error', 'net_select_groups': [], 'source_fingerprint': fingerprint(code),
              'header_fingerprints': inputs, 'evidence_directory': str(work) if not temporary else None}
    try:
        allowed_headers = ()
        isolated = public_headers is not None or reference_isolation.enabled()
        if isolated:
            descriptor = os.environ.get('ZEROREPO_RTL_MODULE_DESCRIPTOR')
            names = public_headers
            if names is None:
                names = json.loads(Path(descriptor).read_text()).get('fixed_headers', headers) if descriptor else headers
            allowed_headers = tuple(Path(directory) / name for directory in include_dirs for name in names
                                    if Path(name).name == name and (Path(directory) / name).is_file())
            cmd = reference_isolation.compiler_command(cmd, cwd=work, headers=allowed_headers)
        try:execution = compile_command(cmd, work, timeout, work / 'compile.log')
        except (OSError, ValueError, RuntimeError) as exc:
            raise PlanningEnvironmentError(f'RTL compiler could not start: {exc}') from exc
        result['execution'] = execution
        text = execution['stderr'] + '\n' + execution['stdout']
        errors = re.findall(r'^%Error(?:-[^:\s]+)?:.*$', text, re.M)
        warning_rows = re.findall(r'^%Warning-([^:\s]+):.*$', text, re.M)
        warning_kinds = list(dict.fromkeys(warning_rows))
        if warning_policy == "all":
            blocking_warning_kinds = set(warning_kinds)
        elif warning_policy == "deterministic":
            blocking_warning_kinds = set(warning_kinds) & DETERMINISTIC_WARNING_KINDS
        else:
            blocking_warning_kinds = set()
        result.update(
            warnings=warning_kinds,
            blocking_warnings=[kind for kind in warning_kinds if kind in blocking_warning_kinds],
            advisory_warnings=[kind for kind in warning_kinds if kind not in blocking_warning_kinds],
        )
        missing_include = '' if isolated else 'Cannot find include|'
        resource_error = re.search(r'(?im)^%Error.*(?:' + missing_include +
            r'Cannot find file (?!containing module)|Unknown option|Invalid option|Internal Error|Internal fault)', text)
        if execution['timed_out'] or execution['exit_code'] < 0 or resource_error:
            raise PlanningEnvironmentError('RTL compiler environment interrupted: ' +
                ('timeout' if execution['timed_out'] else text[-2000:]))
        if execution['exit_code'] != 0 or errors:
            if not errors:
                raise PlanningEnvironmentError('RTL compiler exited without a source diagnostic: ' + text[-2000:])
            result.update(status='fail', errors=errors)
            return result
        try:root = ET.parse(xml).getroot()
        except (OSError, ET.ParseError) as exc:
            raise PlanningEnvironmentError(f'RTL compiler structural evidence unavailable: {exc}') from exc
        if root.tag != 'verilator_xml' or not any(m.get('name') == top for m in root.findall('./netlist/module')):
            raise PlanningEnvironmentError('RTL compiler evidence does not contain the target module')
        try:
            writes = compiler_writes(root, top, candidate, first_body_line + len(headers))
            selects = net_select_groups(root, candidate, source, len(source.encode()) - len(code.encode()))
        except (ValueError, IndexError, KeyError, TypeError) as exc:
            raise PlanningEnvironmentError(f'Unsupported compiler structural evidence: {exc}') from exc
        result.update(status='pass', errors=[], verified_writes=writes, net_select_groups=selects)
        if structure_fallback:
            result['blocking_selects'] = blocking_select_spans(root, candidate, source, len(header_prefix.encode()))
            if '`' in source:
                result['_preprocessed'] = preprocess_structure(
                    tool, work, candidate, include_dirs, len(headers), timeout, allowed_headers, isolated=isolated)
        return result
    except PlanningEnvironmentError as exc:
        result['environment_error'] = str(exc)
        raise
    finally:
        atomic_write_json(work / 'result.json', {k: v for k, v in result.items() if k != '_preprocessed'})
        if temporary:temporary.cleanup()


def preprocess_structure(tool, work, candidate, include_dirs, header_lines, timeout, allowed_headers=(), *, isolated=False):
    """Read Verilator's line directives as provenance and omit them from the AST view."""
    try:
        cmd = [tool, '-E', '--sv', '-Wno-fatal', *(f'-I{d}' for d in include_dirs), str(candidate)]
        if isolated or reference_isolation.enabled():
            cmd = reference_isolation.compiler_command(cmd, cwd=work, headers=allowed_headers)
        proc = subprocess.run(cmd, cwd=work, capture_output=True, timeout=timeout)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        raise PlanningEnvironmentError(f'RTL structural preprocessing could not complete: {exc}') from exc
    if proc.returncode:
        raise PlanningEnvironmentError('RTL structural preprocessing failed: ' +
                                       proc.stderr[-2000:].decode(errors='replace'))
    source, rows = [], []
    path, line = None, 0
    for raw in proc.stdout.splitlines(keepends=True):
        directive = re.fullmatch(rb'`line\s+(\d+)\s+"([^"]+)"\s+\d+\s*', raw)
        if directive:
            line = int(directive[1])
            path = Path(directive[2].decode())
            if not path.is_absolute():
                path = work / path
            continue
        rows.append(line - header_lines if path == candidate else 0)
        source.append(raw)
        line += 1
    if not any(row > 0 for row in rows):
        raise PlanningEnvironmentError('RTL structural preprocessing lost candidate source locations')
    return b''.join(source), rows


def blocking_select_spans(root, candidate, source, prefix_bytes):
    """Use compiler-proven blocking assignments to locate simple bit-select lvalues."""
    raw = source.encode()
    lines = [0, *(m.end() for m in re.finditer(b'\n', raw))]
    file_ids = {n.get('id') for n in root.findall('./files/file') if n.get('filename') == str(candidate)}
    spans = set()
    for node in root.iter('assign'):
        if len(node) != 2 or node[-1].tag not in {'sel', 'arraysel'} or not len(node[-1]):
            continue
        target = node[-1][0]
        if target.tag != 'varref':
            continue
        assign = node.get('loc', '').split(',')
        variable = target.get('loc', '').split(',')
        if len(assign) != 5 or len(variable) != 5 or assign[:2] != variable[:2] or assign[0] not in file_ids:
            continue
        row = lines[int(assign[1]) - 1]
        start, operator = row + int(variable[2]) - 1, row + int(assign[2]) - 1
        lhs = raw[start:operator].rstrip()
        if start >= prefix_bytes and raw[operator:operator+1] == b'=' and re.fullmatch(
                rb'[A-Za-z_][\w$]*\s*\[[^\[\]:\n]+\]', lhs):
            spans.add((start - prefix_bytes, start + len(lhs) - prefix_bytes))
    return sorted(spans)


def preprocessed_locations(original, expanded, rows, net_selects, blocking_selects):
    """Translate compiler locations only when the matching token survives preprocessing."""
    source_rows = original.splitlines(keepends=True)
    source_starts = [0, *(m.end() for m in re.finditer(b'\n', original))]
    offsets, expanded_rows = {}, {}
    cursor = 0
    for row, text in zip(rows, expanded.splitlines(keepends=True)):
        if row > 0:
            expanded_rows.setdefault(row, []).append((cursor, text))
        cursor += len(text)
    def locate(position, token, allow_shift=False):
        row = bisect_right(source_starts, position)
        column = position - source_starts[row - 1]
        matches = expanded_rows.get(row, ())
        if len(matches) != 1:
            return None
        start, text = matches[0]
        if text == source_rows[row - 1]:
            return start + column
        if not allow_shift or text.count(token) != 1:
            return None
        return start + text.index(token)
    groups = [[locate(pos, b'[') for pos in group] for group in net_selects]
    spans = []
    for start, end in blocking_selects:
        token = original[start:end]
        mapped = locate(start, token, allow_shift=True)
        if mapped is not None:
            spans.append((mapped, mapped + len(token)))
    return [group for group in groups if None not in group and len(set(group)) == len(group)], spans


def net_select_groups(root, candidate, source, prefix_bytes):
    """Locations of adjacent array and packed selects from the compiler AST.

    The Tree-sitter view can combine these indices into a concatenation while
    mapping all extracted spans back to the unchanged, compiler-checked RTL.
    No regex infers assignments, reads or write ownership.
    """
    raw = source.encode()
    lines = [0]
    for n, c in enumerate(raw):
        if c == 10:lines.append(n + 1)
    file_ids = {n.get('id') for n in root.findall('./files/file') if n.get('filename') == str(candidate)}
    def location(node):
        fields = node.get('loc', '').split(',')
        if len(fields) != 5 or fields[0] not in file_ids:return None
        position = lines[int(fields[1])-1] + int(fields[2])-1
        if raw[position:position+1] != b'[':
            return None
        if node.tag == 'sel' and not re.match(rb'\[\s*(?:[A-Za-z_][\w$]*|\d+)\s*\]', raw[position:]):
            return None  # Preserve part selects and expressions outside this AST workaround.
        return position
    groups = set()
    parents = {c:p for p in root.iter() for c in p}
    select_tags = {'arraysel', 'sel'}
    for node in root.iter():
        if node.tag not in select_tags:
            continue
        parent = parents.get(node)
        if parent is not None and parent.tag in select_tags and parent[0] is node and location(parent) is not None:
            continue  # Handle the maximal chain once, including read indices.
        starts = []
        while node.tag in select_tags and len(node) >= 2:
            pos = location(node)
            if pos is None:break
            starts.append(pos-prefix_bytes)
            node = node[0]
        if node.tag == 'varref' and len(starts) > 1 and min(starts) >= 0:
            groups.add(tuple(sorted(starts)))
    return [list(g) for g in sorted(groups)]


def compiler_writes(root, top, candidate, first_line):
    """Positive module-scope write facts; never claim complete read coverage."""
    module = next((m for m in root.findall('./netlist/module') if m.get('name') == top), None)
    names = set()
    file_ids = {n.get('id') for n in root.findall('./files/file') if n.get('filename') == str(candidate)}
    def targets(node):
        if node.tag == 'varref':names.add(node.get('name'))
        elif node.tag in {'arraysel', 'sel'} and len(node):targets(node[0])
        elif node.tag == 'concat':
            for c in node:targets(c)
    def walk(node):
        if node.tag in {'func', 'task', 'instance'}:return
        loc = node.get('loc', '').split(',')
        if (node.tag in {'contassign', 'assign', 'assigndly'} and len(node) == 2
                and len(loc) == 5 and loc[0] in file_ids and int(loc[1]) >= first_line):
            targets(node[-1])
        for c in node:walk(c)
    if module is not None:walk(module)
    return sorted(n for n in names if n)


def checked_analysis(code, *, module_frame='', full_module=False, child_interfaces=None,
                     interfaces=None, include_dirs=(), headers=(), evidence_dir=None, public_headers=None):
    """Compile original RTL, then require reliable AST structure for boundaries."""
    from .contract_analysis import analyze_rtl
    report = analyze_rtl(code, module_frame=module_frame, full_module=full_module,
                         child_interfaces=child_interfaces)
    prefix = '' if full_module else module_frame.strip().rsplit('endmodule', 1)[0].rstrip() + '\n'
    source = code if full_module else prefix + code + '\nendmodule\n'
    if interfaces is None:
        # Direct users can supply port contracts. The Runner supplies complete
        # registered headers, preserving parameter and non-ANSI declarations.
        interfaces = {}
        for name, ports in (child_interfaces or {}).items():
            declarations = []
            for p in ports:
                width = str(p.get('width', '1'))
                width = '' if width in {'', '1'} else width if width.startswith('[') else f'[{width}]'
                declarations.append(f'{p["direction"]} {width} {p["name"]}')
            interfaces[name] = f'module {name}(' + ','.join(declarations) + '); endmodule'
    def unavailable(value):
        return value.analysis_mode != 'ast' or any('AST contains ERROR' in d for d in value.diagnostics)

    # A valid source AST can contain both branches of a compiler conditional.
    # Extract driver evidence from the same active source as the compiler.
    structure_fallback = unavailable(report) or bool(re.search(r'`(?:ifdef|ifndef)\b', source))
    result = check_compiler(source, interfaces=interfaces, include_dirs=include_dirs,
                            headers=headers, evidence_dir=evidence_dir, first_body_line=prefix.count('\n')+1,
                            structure_fallback=structure_fallback, public_headers=public_headers)
    if result['status'] == 'pass' and structure_fallback:
        groups = result['net_select_groups']
        spans = result.get('blocking_selects', ())
        preprocessed = result.pop('_preprocessed', None)
        if preprocessed is not None:
            expanded, rows = preprocessed
            groups, spans = preprocessed_locations(source.encode(), expanded, rows, groups, spans)
            preprocessed = expanded, [row - prefix.count('\n') for row in rows]
        report = analyze_rtl(code, module_frame=module_frame, full_module=full_module,
            child_interfaces=child_interfaces, net_select_groups=groups, blocking_selects=spans,
            preprocessed=preprocessed, function_returns=True)
        if preprocessed is not None:
            report.diagnostics.append('Structure checked on the compiler-preprocessed RTL view')
    report.syntax_check = {k:v for k,v in result.items() if k != 'execution'}
    report.structural_status = 'unavailable' if unavailable(report) else 'checked'
    if result['evidence_directory']:
        atomic_write_json(Path(result['evidence_directory']) / 'analysis.json', report.model_dump(mode='json'))
    return report


def require_structure(report):
    if report.syntax_check['status'] == 'pass' and report.structural_status != 'checked':
        raise StructureUnavailable('Compiler accepted RTL, but structural extraction is unavailable. '
                                   + '; '.join(report.diagnostics))
