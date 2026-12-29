"""Static temporal-rule checks and monitor generation for module candidates."""

from __future__ import annotations

import re


def rule_monitor(rule: dict) -> dict:
    return {
        "id": rule.get("id", ""),
        "state": rule.get("state", ""),
        "trigger": rule.get("trigger", rule.get("behavior", "")),
        "priority": rule.get("priority", 0),
        "assertion": rule.get("assertion") or _assertion(rule),
        "source_refs": rule.get("source_refs", []),
    }


def _assertion(rule):
    trigger = rule.get("trigger") or rule.get("behavior", "")
    holds = rule.get("holds", [])
    if holds and trigger:
        return f"({trigger}) |-> $stable({', '.join(holds)})"
    return trigger or "unknown"


def check_temporal_rules(code: str, rules: list[dict]) -> dict:
    issues = []
    monitors = [rule_monitor(rule) for rule in rules]
    for rule in rules:
        required = set(rule.get("updates", [])) | set(rule.get("holds", []))
        if not required:
            continue
        missing = [signal for signal in required
                   if not re.search(r"(?<![\w$])" + re.escape(signal) + r"(?![\w$])", code)]
        if missing:
            issues.append({"rule_id": rule.get("id", ""), "kind": "missing_temporal_signal",
                           "signals": missing, "source_refs": rule.get("source_refs", [])})
    return {"status": "pass" if not issues else "fail", "issues": issues, "monitors": monitors}
