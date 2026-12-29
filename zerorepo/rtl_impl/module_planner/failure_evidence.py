"""Normalize debug and simulation findings into versioned failure evidence."""

from __future__ import annotations

import hashlib
import json

from .schemas.context import FailureEvidence


def evidence_fingerprint(value: dict) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def classify_failure(*, message="", signal="", first_divergence_cycle=None,
                     authority_conflict=False, cross_module=False, temporal=False):
    if authority_conflict:
        return "authority_conflict"
    if cross_module:
        return "cross_module_protocol_error"
    if temporal or first_divergence_cycle is not None:
        return "implementation_temporal_error"
    if "syntax" in message.lower() or "compile" in message.lower():
        return "implementation_syntax_error"
    return "unknown"


def make_failure_evidence(*, test, module="", message="", signal="", expected="", actual="",
                          first_divergence_cycle=None, fanin=(), requirements=(), temporal_rules=(),
                          source_refs=(), confidence=0.0, **flags):
    payload = {
        "test": test, "module": module, "first_divergence_cycle": first_divergence_cycle,
        "signal": signal, "expected": expected, "actual": actual, "fanin": list(fanin),
        "related_requirements": list(requirements), "related_temporal_rules": list(temporal_rules),
        "source_refs": list(source_refs), "classification": classify_failure(
            message=message, signal=signal, first_divergence_cycle=first_divergence_cycle, **flags),
        "confidence": confidence,
    }
    payload["evidence_fingerprint"] = evidence_fingerprint(payload)
    return FailureEvidence.model_validate(payload)
