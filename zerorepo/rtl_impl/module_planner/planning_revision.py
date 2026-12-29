"""Bounded routing from evidence to local repair or planning revision."""

from __future__ import annotations

from collections import Counter

from .schemas.context import FailureEvidence, PlanRevisionRequest


def revision_required(evidence: list[FailureEvidence], failed_repairs: int, *, threshold=2) -> bool:
    if failed_repairs < threshold:
        return False
    classes = Counter(item.classification for item in evidence)
    return bool(classes.get("authority_conflict") or classes.get("cross_module_protocol_error")
                or classes.get("planning_partition_error")
                or classes.get("implementation_temporal_error", 0) >= threshold)


def make_revision_request(*, module, plan_revision, evidence, failed_repairs, threshold=2):
    evidence = [item if isinstance(item, FailureEvidence) else FailureEvidence.model_validate(item)
                for item in evidence]
    classifications = sorted({item.classification for item in evidence})
    return PlanRevisionRequest(
        module=module, plan_revision=plan_revision,
        reason="Evidence invalidated the current planning assumption",
        classifications=classifications, evidence=evidence,
        affected_modules=sorted({item.module for item in evidence if item.module}),
        status="pending" if revision_required(evidence, failed_repairs, threshold=threshold) else "rejected",
    )
