"""Testbench counters. A bad sample may contribute to multiple output counters."""
from __future__ import annotations

import re

_OUTPUT = re.compile(
    r"(?:Hint:\s*)?Output\s+(?:'([\w$.\[\]:-]+)'|([\w$]+))(?:\s+signal)?\s+has\s+"
    r"(no|\d+)\s+mismatches\b(?:\.\s+First(?: mismatch occurred)? at time\s+(\d+))?", re.I)
_TOTAL = re.compile(
    r"(?:Hint:\s*)?Total mismatched samples is\s+(\d+)(?:\s+out of\s+(\d+)\s+samples)?", re.I)
_SUMMARY = re.compile(r"Mismatches:\s*(\d+)\s+in\s+(\d+)\s+samples", re.I)
_FAILURE = re.compile(r"SIMULATION FAILED - \d+\s+MISMATCHES DETECTED.*FIRST AT TIME\s+(\d+)", re.I)


def simulation_metrics(stdout: str) -> dict:
    per_signal = {}
    total = samples = None
    for line in stdout.splitlines():
        line = line.strip().removeprefix("Functional mismatches: ").strip()
        if match := _OUTPUT.match(line):
            name = match[1] or match[2]
            count = 0 if match[3].lower() == "no" else int(match[3])
            per_signal[name] = {"count": count, "first_time": int(match[4]) if count and match[4] else None}
        elif match := _TOTAL.match(line):
            total = int(match[1])
            samples = int(match[2]) if match[2] else None
        elif total is None and (match := _SUMMARY.match(line)):
            total, samples = int(match[1]), int(match[2])
    times = [row["first_time"] for row in per_signal.values() if row["first_time"] is not None]
    if not times and (match := _FAILURE.search(stdout)):
        times.append(int(match[1]))
    return dict(per_signal=per_signal, total_samples_mismatch=total, samples=samples,
                signal_mismatch_sum=sum(row["count"] for row in per_signal.values()) if per_signal else None,
                first_fail_time=min(times, default=None))


def metric_hints(metrics: dict) -> list[str]:
    """Reconstruct only public counters, never arbitrary simulator text or reference values."""
    lines = []
    for name, row in metrics["per_signal"].items():
        count = row["count"] or "no"
        line = f"Hint: Output '{name}' has {count} mismatches."
        if row["first_time"] is not None:
            line += f" First mismatch occurred at time {row['first_time']}."
        lines.append(line)
    if metrics["total_samples_mismatch"] is not None:
        line = f"Hint: Total mismatched samples is {metrics['total_samples_mismatch']}"
        if metrics["samples"] is not None:
            line += f" out of {metrics['samples']} samples"
        lines.append(line)
    return lines
