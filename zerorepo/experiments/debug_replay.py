"""Fork RealBench runs at the last complete candidate submitted before Codex debug."""

from datetime import datetime
import json
from pathlib import Path
import re

from .common import config_fingerprint, is_alive, read_json, tree_fingerprint
from .config import preflight
from .planner_upgrade import frozen_configuration
from .realbench import validate_snapshot
from .runner import batch_states, controller_lock, create_batch, schedule


def initial_candidate(state: dict, batch: Path) -> dict:
    root = Path(state['directory'])
    budget = batch / 'repair_budgets' / state['run_id'] / f"attempt_{state['attempt']:03d}"
    entries = read_json(budget / 'budget.json', {}).get('entries', [])
    starts = []
    debug = root / 'workspace/debug/system' / state['task']
    for session in debug.glob('state/**/codex_home/sessions/**/*.jsonl'):
        with session.open(encoding='utf-8') as stream:
            starts.append(datetime.fromisoformat(json.loads(stream.readline())['timestamp']).timestamp())
    if starts:
        top = state['top_module']
        for entry in reversed(entries):
            relative = f"candidates/{entry['index']:03d}/rtl"
            seed = budget / relative
            if not (entry['created_at'] < min(starts) and entry['snapshot'] == relative
                    and entry.get('status') in {'pass', 'fail'} and seed.is_dir()
                    and any((seed / f'{top}{suffix}').is_file() for suffix in ('.v', '.sv'))):
                continue
            if seed.resolve() != seed or tree_fingerprint(seed) != entry['fingerprint']:
                raise ValueError(f"Pre-debug RTL submission changed: {state['run_id']}")
            return {'batch': batch.name, 'run_id': state['run_id'], 'attempt': state['attempt'], 'seed': str(seed),
                    'candidate_index': entry['index'], 'fingerprint': entry['fingerprint'], 'initial_status': entry['status']}
    raise ValueError(f"Run has no intact top RTL submission verified as preceding Codex: {state['run_id']}")


def _apply_credentials(value, credentials):
    if isinstance(value, dict):
        return {k: _apply_credentials(v, credentials) for k, v in value.items()}
    if isinstance(value, list):
        return [_apply_credentials(item, credentials) for item in value]
    if isinstance(value, str):
        match = re.fullmatch(r'\$\{(RTL_EXPERIMENT_SECRET_[A-Z0-9]+)\}', value)
        if match:
            secret = credentials.get(match[1])
            if not secret or secret.startswith('${'):
                raise ValueError(f'Credential unavailable for frozen replay: {match[1]}')
            return secret
    return value


def replay(args, source: Path) -> int:
    with controller_lock(source):
        manifest, states = batch_states(source)
        if manifest.get('benchmark') != 'realbench' or manifest.get('rtl_flow') != 'module':
            raise ValueError('Debug replay requires a RealBench module batch')
        selected = set(args.run_ids or ())
        if not selected or selected - {s['run_id'] for s in states}:
            raise ValueError('Pass the RealBench ZeroRepo sample IDs explicitly with --run-ids')
        controller = read_json(source / 'controller.json', {})
        if controller.get('status') == 'running' and is_alive(controller.get('identity')):
            raise ValueError('Source batch is still running')
        chosen = [s for s in states if s['run_id'] in selected]
        for state in chosen:
            if state['agent'] != 'zerorepo' or any(is_alive(identity) for identity in (
                    state.get('worker_identity'), state.get('agent_identity'), *state.get('descendants', []))):
                raise ValueError(f"Source run must be a stopped ZeroRepo sample: {state['run_id']}")
        seeds = {state['run_id']: initial_candidate(state, source) for state in chosen}
        tasks = {}
        for state in chosen:
            desc = read_json(Path(state['final_task_descriptor']))
            validate_snapshot(desc)
            previous = tasks.get(state['task'])
            if previous and any(previous[k] != desc[k] for k in ('input_fingerprint', 'oracle_fingerprint')):
                raise ValueError(f"Selected samples use different frozen inputs: {state['task']}")
            tasks[state['task']] = desc
        if args.dry_run:
            print(json.dumps({'source_batch': source.name, 'max_active_runs': manifest['max_active_runs'],
                              'sample_count': len(seeds), 'samples': list(seeds.values())}, indent=2))
            return 0
        import yaml
        _, credentials = frozen_configuration(args, manifest)
        config = _apply_credentials(yaml.safe_load(Path(manifest['config']).read_text()), credentials)
        if config_fingerprint(config) != manifest['config_fingerprint']:
            raise ValueError('Replay must retain the source batch model and experiment configuration')
        report = preflight(config, tasks, ['zerorepo'])
        errors = [*report['agents']['zerorepo']['errors'],
                  *(error for row in report['tasks'].values() for error in row['errors'])]
        if errors:
            raise ValueError('Debug replay preflight failed: ' + '; '.join(errors))
        order = [name for name in manifest['task_order'] if name in tasks] if manifest['task_order'] else None
        batch, credentials = create_batch(
            Path(args.config or manifest['config_source']).resolve(), config, tasks, ['zerorepo'],
            max(s['repeat'] for s in chosen), manifest['concurrency_per_task'], Path(manifest['output_root']),
            report, manifest['poll_interval'], manifest['stall_seconds'], manifest['timeout_seconds'],
            max_active_runs=manifest['max_active_runs'], task_order=order, rtl_flow='module', debug_replays=seeds,
        )
    return schedule(batch, credentials)
