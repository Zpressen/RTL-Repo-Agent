"""Explicit, in-place continuation of compact v1 RealBench attempts."""
from pathlib import Path
import time

from zerorepo.rtl_impl.planning_version import PLANNING_VERSION, UPGRADE_FROM

from .common import ROOT, atomic_json, config_fingerprint, digest, protect_config, read_json, tree_fingerprint
from .config import load_config
from .realbench import validate_snapshot


REPO_FRAGMENT_RECOVERY_PREDECESSOR = 'fd2f1d57dcfe735c5cb969c401205eed70d444ae1c4fd06c3b220a84388b4b6d'


def repo_recovery_plan(manifest, states, selected):
    """Validate the exact before-recovery planner and immutable attempt inputs."""
    from hashlib import sha256
    from zerorepo.rtl_impl.module_planner.utils.execution import template_fingerprint

    target = template_fingerprint()
    plan = {}
    waiting = {'queued', 'interrupted', 'cancelled', 'running', 'starting', 'verifying'}
    for state in states:
        run_id = state['run_id']
        if state['ablation_group'] != 'ours_full' or (selected and run_id not in selected):
            continue
        root = Path(state['directory'])
        workspace = root / 'workspace'
        state_dir = workspace / 'plan/state'
        environment = read_json(state_dir / 'module_environment_error.json', {})
        structure_error = (state['execution_status'] == 'error' and state['evaluation_status'] == 'tool_error'
            and state.get('ablation_phase') == 'generation' and not state.get('initial_rtl_fingerprint')
            and environment.get('message', '').startswith('Compiler accepted RTL, but structural extraction is unavailable;'))
        if state['execution_status'] not in waiting and not structure_error:
            continue
        if tree_fingerprint(root / 'input/rtl_dataset' / state['task']) != state['public_input_fingerprint']:
            raise ValueError(f'Frozen public inputs changed: {run_id}')
        descriptor = read_json(Path(state['task_descriptor']))
        if (descriptor['input_fingerprint'] != state['input_fingerprint']
                or tree_fingerprint(Path(descriptor['snapshot'])) != state['input_fingerprint']):
            raise ValueError(f'Frozen task snapshot changed: {run_id}')
        if state.get('plan_fingerprint') and tree_fingerprint(root / 'artifacts/plan') != state['plan_fingerprint']:
            raise ValueError(f'Frozen ablation plan changed: {run_id}')
        for sidecar in (workspace / 'generate/fragments').rglob('*.json'):
            fragment = read_json(sidecar)
            if digest(sidecar.with_suffix('.v').read_text()) != fragment['code_fingerprint']:
                raise ValueError(f'Frozen fragment changed: {sidecar}')
        sources = workspace / 'plan/sources'
        index = read_json(sources / 'index.json', {})
        for entry in (*index.get('documents', []), *index.get('images', [])):
            path = sources / entry['file']
            if path.is_symlink() or sha256(path.read_bytes()).hexdigest() != entry['sha256']:
                raise ValueError(f'Frozen source changed: {path}')
        marker = read_json(state_dir / 'planning_version.json', {})
        prior = read_json(state_dir / 'planner_upgrade.json', {}) if marker else {}
        if prior and (not prior.get('fragment_recovery') or prior.get('target_template_fingerprint') != target):
            raise ValueError(f'Conflicting planner upgrade marker: {run_id}')
        nodes = {}
        for path in sorted((state_dir / 'execution').glob('*.json')):
            value = read_json(path)
            checksum = value.pop('checkpoint_fingerprint', None)
            if checksum != digest(value) or value['input_fingerprint'] != path.stem or (
                    value['policy_version'] != manifest['planning_version']):
                raise ValueError(f'Invalid original planning checkpoint: {path}')
            template = value['template_fingerprint']
            if template == REPO_FRAGMENT_RECOVERY_PREDECESSOR:
                nodes[path.stem] = [value['stage'], value['module'], value['operation']]
            elif template != target:
                raise ValueError(f'Unsupported original planning checkpoint template: {path}')
        if (nodes or state.get('plan_fingerprint')) and marker.get('version') != PLANNING_VERSION:
            raise ValueError(f'Original planning marker is missing or invalid: {run_id}')
        binding = None
        if nodes:
            binding = {'from_version': PLANNING_VERSION, 'to_version': PLANNING_VERSION,
                       'template_fingerprint': REPO_FRAGMENT_RECOVERY_PREDECESSOR,
                       'target_template_fingerprint': target, 'fragment_recovery': True, 'nodes': nodes}
        plan[run_id] = {'directory': str(root), 'checkpoint': binding, 'retained_nodes': len(nodes),
                        'recheck_structure': structure_error}
    return plan


def activate_repo_recovery(batch, manifest, states, plan):
    audit = batch / 'fragment_recovery_upgrade'
    if not (audit / 'manifest.json').is_file():
        atomic_json(audit / 'manifest.json', manifest)
    originals = {state['run_id']: state for state in states}
    for run_id, item in plan.items():
        archive = audit / 'runs' / f'{run_id}.json'
        if not archive.is_file():
            atomic_json(archive, originals[run_id])
        if item['checkpoint']:
            atomic_json(Path(item['directory']) / 'workspace/plan/state/planner_upgrade.json', item['checkpoint'])
    manifest['fragment_recovery_upgrade'] = {
        'from_template': REPO_FRAGMENT_RECOVERY_PREDECESSOR,
        'runs': sorted(set(manifest.get('fragment_recovery_upgrade', {}).get('runs', [])) | set(plan)),
    }
    atomic_json(batch / 'manifest.json', manifest)


def frozen_configuration(args, manifest):
    """Use original experiment parameters and today's credentials."""
    config = load_config(Path(manifest['config']))
    if config_fingerprint(config) != manifest['config_fingerprint']:
        raise ValueError('Frozen experiment configuration fingerprint differs')
    current = load_config(Path(args.config or manifest['config_source']))
    _, credentials = protect_config(current)
    return config, credentials


def original_templates():
    root = ROOT / '.legacy_runtimes/planning_compact_v1_20261128T122904Z/zerorepo/rtl_impl/module_planner'
    if not root.is_dir():
        raise ValueError('The frozen compact v1 planner is required to validate this upgrade')
    return digest({str(path.relative_to(root)): path.read_text(encoding='utf-8')
                   for path in sorted(root.rglob('*.py'))})


def upgrade_plan(manifest, states, selected=None, *, execution_policy=None):
    if manifest.get('planning_version') != UPGRADE_FROM or manifest.get('benchmark') != 'realbench' or (
            manifest.get('rtl_flow') != 'module' or any(s['agent'] != 'zerorepo' for s in states)):
        raise ValueError('This upgrade only supports compact v1 ZeroRepo RealBench module batches')
    eligible = {s['run_id']: s for s in states
                if (s['execution_status'], s['evaluation_status']) != ('completed', 'pass')}
    if selected and set(selected) - eligible.keys():
        raise ValueError('Upgrade selection contains unknown or already passing runs')
    template = original_templates()
    execution_policy = execution_policy or {}
    max_requests = int(execution_policy.get('max_api_attempts', 10))
    node_timeout = float(execution_policy.get('node_timeout_seconds', 1800))
    plan = []
    for state in eligible.values():
        if selected and state['run_id'] not in selected:
            continue
        root = Path(state['directory'])
        workspace = root / 'workspace'
        public = root / 'input/rtl_dataset' / state['task']
        desc = read_json(Path(state['final_task_descriptor']))
        validate_snapshot(desc)
        if tree_fingerprint(public) != desc['input_fingerprint']:
            raise ValueError(f'Original input snapshot changed: {public}')
        marker = read_json(workspace / 'plan/state/planning_version.json')
        nodes = {}
        last = None
        for path in sorted((workspace / 'plan/state/execution').glob('*.json')):
            node = read_json(path)
            checksum = node.pop('checkpoint_fingerprint', None)
            if not (checksum == digest(node) and node['input_fingerprint'] == path.stem
                    and node['policy_version'] == UPGRADE_FROM and node['template_fingerprint'] == template):
                raise ValueError(f'Invalid original planning checkpoint: {path}')
            nodes[path.stem] = [node['stage'], node['module'], node['operation']]
            if last is None or path.stat().st_mtime > last[0]:
                last = (path.stat().st_mtime, node)
        if nodes and (not marker or marker.get('version') != UPGRADE_FROM):
            raise ValueError(f'Original planning marker is missing or invalid: {workspace}')
        for path in (workspace / 'generate/fragments').rglob('*.json'):
            fragment = read_json(path)
            if fragment.get('version') != UPGRADE_FROM or digest(path.with_suffix('.v').read_text()) != fragment['code_fingerprint']:
                raise ValueError(f'Invalid original fragment: {path}')
        budget_root = Path(state['repair_budget_dir'])
        budget = read_json(budget_root / 'budget.json')
        entries = budget['entries']
        latest = entries[-1] if entries else None
        assembled = (workspace / f"generate/state/assembled/{state['task']}.json").is_file()
        seed = None
        phase = 'agent'
        if assembled and latest:
            seed = budget_root / latest['snapshot']
            if tree_fingerprint(seed) != latest['fingerprint']:
                raise ValueError(f'Original RTL candidate changed: {seed}')
            if latest['status'] == 'pass' or len(entries) >= budget['max_repairs'] + 1:
                phase = 'final_verification'
        node = last[1] if last else {}
        plan.append({'run_id': state['run_id'], 'attempt': state['attempt'], 'directory': str(root),
                     'resume_at': 'assembled' if assembled else node.get('stage', 'stage1'),
                     'operation': node.get('operation'), 'phase': phase, 'attempt_started': bool(marker),
                     'reused_fragments': sum(1 for _ in (workspace / 'generate/fragments').rglob('*.v')),
                     'remaining_node_requests': max(0, max_requests - node['api_attempts']) if node else None,
                     'remaining_node_seconds': round(max(0, node_timeout - node['elapsed_seconds']), 1) if node else None,
                     'remaining_repairs': max(0, budget['max_repairs'] - max(0, len(entries) - 1)),
                     'source_rtl': str(seed) if seed else None, 'source_rtl_fingerprint': latest['fingerprint'] if seed else None,
                     'checkpoint': {'from_version': UPGRADE_FROM, 'to_version': PLANNING_VERSION,
                                    'template_fingerprint': template, 'nodes': nodes} if marker else None})
    return plan


def activate_upgrade(batch, manifest, states, plan):
    from .runner import event

    audit = batch / 'planner_upgrade'
    if not (audit / 'manifest.json').is_file():
        atomic_json(audit / 'manifest.json', manifest)
    by_id = {state['run_id']: state for state in states}
    for item in plan:
        root = Path(item['directory'])
        path = root / 'experiment.json'
        state = by_id[item['run_id']]
        archived = audit / 'runs' / (item['run_id'] + '.json')
        if not archived.is_file():
            atomic_json(archived, state)
        if state.get('planning_version') == PLANNING_VERSION:
            continue
        if item['checkpoint']:
            atomic_json(root / 'workspace/plan/state/planner_upgrade.json', item['checkpoint'])
        state.update(planning_version=PLANNING_VERSION, origin_planning_version=UPGRADE_FROM,
                     execution_status='queued', evaluation_status='not_run', reason='',
                     continued_at=time.time(), resume_phase=item['phase'], in_place_resume=item['attempt_started'],
                     elapsed_before_resume=state.get('duration_seconds', 0), resume_count=state.get('resume_count', 0)+1)
        if item['source_rtl']:
            state['upgrade_source_rtl'] = item['source_rtl']
            state['upgrade_source_rtl_fingerprint'] = item['source_rtl_fingerprint']
        for key in ('ended_at', 'worker_identity', 'agent_identity', 'descendants', 'verification_environment_error'):
            state.pop(key, None)
        atomic_json(path, state)
        event(batch, '批次续跑', state, f'Upgraded in original attempt; phase={item["phase"]}')
    manifest.update(planning_version=PLANNING_VERSION, planner_upgrade={'from_version': UPGRADE_FROM,
                    'run_ids': [item['run_id'] for item in plan]})
    atomic_json(batch / 'manifest.json', manifest)
