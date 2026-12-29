"""Trusted-case working-baseline policy; custom HDL keeps its own rules."""
from __future__ import annotations

import json
import re

from zerorepo.rtl_impl.simulation_metrics import simulation_metrics


def run_budget(descriptor, persisted=None):
    if descriptor.verification_backend != 'trusted_case':
        return descriptor.max_validation_trials
    if descriptor.validation_limit_override is not None:
        return descriptor.validation_limit_override
    saved = (persisted or {}).get('max_validation_trials', descriptor.max_validation_trials)
    return max(1, min(int(saved), 30))


def functional_result_available(output):
    """A missing waveform need not invalidate a completed verifier result."""
    try:
        value = json.loads(output)
    except (ValueError, TypeError):
        value = {'stdout': output}
    if not isinstance(value, dict):
        return False
    text = str(value.get('stdout', '')) + '\n' + str(value.get('stderr', ''))
    if re.search(r'timeout|timed out|compilation failed|%Error|no .*summary found', text, re.I):
        return False
    if simulation_metrics(str(value.get("stdout", "")))["total_samples_mismatch"] is not None:
        return True
    return bool(re.search(r'\b(?:PASS|FAIL)\b|Hint:\s+Output\s+.+?\s+has\s+\d+\s+mismatches', text))


def verification(result):
    metrics = bool(result.get('sim_completed'))
    status = ('pass' if result.get('is_pass') else 'fail') if metrics else (
        'fail' if result.get('lint_pass') is False else 'unavailable')
    return {'verification_status': status, 'metrics_available': metrics}
