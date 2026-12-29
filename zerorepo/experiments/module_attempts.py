"""Results for module experiments that stop after the first verified pass."""

from collections import defaultdict

from .common import ACTIVE

MAX_ATTEMPTS = 5
CHIPVERILOG_MAX_ATTEMPTS = 3
SUCCESSFUL_EVALUATIONS = {'pass', 'compile_pass'}


def module_key(run: dict) -> tuple[str, str]:
    return run['task'], run['agent']


def passed_modules(states) -> dict[tuple[str, str], str]:
    passed = {}
    for state in states:
        if state['evaluation_status'] in SUCCESSFUL_EVALUATIONS and state['execution_status'] not in ACTIVE:
            passed.setdefault(module_key(state), state['run_id'])
    return passed


def module_results(states: list[dict], limit: int) -> list[dict]:
    groups = defaultdict(list)
    for state in states:
        groups[module_key(state)].append(state)
    passed = passed_modules(states)
    results = []
    for (task, agent), attempts in groups.items():
        available = min(limit, len(attempts))
        started = sum(state.get('started_at') is not None for state in attempts)
        winner = passed.get((task, agent))
        if winner:
            status = 'pass'
        elif any(state['execution_status'] in ACTIVE | {'queued'} for state in attempts):
            status = 'pending'
        else:
            status = 'fail' if started >= available else 'incomplete'
        results.append({'task': task, 'agent': agent, 'status': status, 'attempts_started': started,
                        'attempt_limit': available, 'passing_run_id': winner,
                        'skipped_attempts': sum(state['execution_status'] == 'skipped' for state in attempts)})
    return results
