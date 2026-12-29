"""Sample attribution from trusted testbench counter transitions, never golden RTL."""
from collections import Counter, defaultdict
from functools import lru_cache
from itertools import combinations
import re

# Public stats1 packed ABI: total/first, output count/first pairs, clocks.
OUTPUTS = {
    "sdc_controller": """wb_dat_o wb_ack_o m_wb_adr_o m_wb_sel_o m_wb_we_o m_wb_dat_o
        m_wb_cyc_o m_wb_stb_o m_wb_cti_o m_wb_bte_o sd_dat_out_o sd_dat_oe_o
        sd_cmd_out_o sd_cmd_oe_o sd_clk_o_pad int_a int_b int_c""".split(),
    "e203_ifu": """inspect_pc ifu_active ifu2itcm_icb_cmd_valid ifu2itcm_icb_cmd_addr
        ifu2itcm_icb_rsp_ready ifu2biu_icb_cmd_valid ifu2biu_icb_cmd_addr ifu2biu_icb_rsp_ready
        ifu_o_ir ifu_o_pc ifu_o_pc_vld ifu_o_misalgn ifu_o_buserr ifu_o_rs1idx ifu_o_rs2idx
        ifu_o_prdt_taken ifu_o_muldiv_b2b ifu_o_valid pipe_flush_ack ifu_halt_ack""".split(),
}
GROUPS = ("reset", "enable", "handshake", "address", "write", "state", "time", "cofailure")


def _category(name):
    if re.search(r"(^|_)(rst|reset|swreset)", name, re.I):
        return "reset"
    if re.search(r"_(valid|ready|req|ack|cyc|stb)(_|$)", name):
        return "handshake"
    if re.search(r"_(en|enable|oe)(_|$)", name):
        return "enable"
    if name == "wb_adr_i":
        return "address"
    if name == "wb_we_i":
        return "write"
    if re.search(r"(^|_)state(_q|_r)?$", name):
        return "state"


@lru_cache(maxsize=2)
def _samples(path, top, identity):
    outputs = OUTPUTS[top]
    nbits = 32 * (3 + len(outputs) * 2)
    counters, keys, scope = None, {}, []
    with path.open(errors="replace") as stream:
        for line in stream:
            parts = line.split()
            if not parts:
                continue
            if parts[0] == "$scope":
                scope.append(parts[2])
            elif parts[0] == "$upscope":
                scope.pop()
            elif parts[0] == "$enddefinitions":
                break
            elif parts[0] == "$var" and scope:
                size, code, name = parts[2:5]
                if scope == ["tb"] and name == "stats1" and int(size) == nbits:
                    counters = code
                elif scope == ["tb"] and not name.endswith("_ref"):
                    pin = name.removesuffix("_dut")
                    if kind := _category(pin):
                        keys[code] = (kind, pin)
                elif scope[:2] == ["tb", "top_module1"] and code not in keys and len(keys) < 48:
                    if (kind := _category(name)) in ("reset", "state") and int(size) <= 16:
                        keys[code] = (kind, ".".join([*scope[2:], name])[:120])
        if not counters:
            raise ValueError("unknown testbench ABI")
        result, values, changes = [], {}, {}
        previous = [0] * (nbits // 32)
        for line in stream:
            if line.startswith("#"):
                values.update(changes)
                changes.clear()
                timestamp = int(line[1:])
                continue
            elif line.startswith("b"):
                val, code = line[1:].split()
                if code == counters:
                    if not val.isdigit() or len(val) > nbits:
                        raise ValueError("ambiguous counters")
                    bits = val.zfill(nbits)
                    words = [int(bits[j:j+32], 2) for j in range(0, nbits, 32)]
                    if words == previous:
                        continue
                    if words[-1] != previous[-1]+1 or words[-1] > 150000:
                        raise ValueError("incomplete sampling")
                    bad = []
                    for j, name in enumerate(outputs, 1):
                        delta = words[2*j] - previous[2*j]
                        if delta not in (0, 1):
                            raise ValueError("counter discontinuity")
                        if delta:
                            bad.append(name)
                    if words[0] - previous[0] != int(bool(bad)):
                        raise ValueError("counter disagreement")
                    result.append((timestamp, tuple(bad), tuple(values.values())))
                    previous = words
                    continue
                if code not in keys:
                    continue
                val = str(int(val, 2)) if val.isdigit() else "unknown"
            elif line[:1] in "01xXzZ":
                code, val = line[1:].strip(), line[0]
                if code not in keys:
                    continue
            else:
                continue
            changes[code] = (*keys[code], val)
    return result


def analyze(path, top, metrics, signal=None, group_by=None, time_range=None, limit=10):
    groups = [group_by] if isinstance(group_by, str) else group_by or GROUPS
    if (not set(groups) <= set(GROUPS) or (time_range is not None and
            (len(time_range) != 2 or time_range[0] > time_range[1])) or not 1 <= limit <= 50):
        return {"status": "invalid_arguments", "groups": GROUPS}
    fallback = {"status": "unknown", "precision": "unknown", "metrics": metrics,
                "reason": "Missing or inconsistent sample counters. Use trace_signal_cause or probe_vcd."}
    try:
        stat = path.stat()
        rows = _samples(path, top, (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
    except (OSError, KeyError, ValueError, IndexError, UnboundLocalError):
        return fallback
    if signal and signal not in OUTPUTS[top]:
        return {"status": "unknown_signal", "signals": OUTPUTS[top]}
    total = sum(bool(bad) for _, bad, _ in rows)
    per = {name: dict(count=0, first_time=None) for name in OUTPUTS[top]}
    for t, bad, _ in rows:
        for name in bad:
            if not per[name]["count"]:
                per[name]["first_time"] = t
            per[name]["count"] += 1
    exact = dict(samples=len(rows), total_samples_mismatch=total, per_signal=per,
                 signal_mismatch_sum=sum(r["count"] for r in per.values()),
                 first_fail_time=next((t for t, bad, _ in rows if bad), None))
    known = (metrics or {}).get("per_signal") or {}
    if (not rows or not known or any(metrics.get(k) not in (None, v) for k, v in exact.items() if k != "per_signal")
            or any(name not in per or any(r.get(k) not in (None, v) for k, v in per[name].items())
                   for name, r in known.items())
            or any(r["count"] and name not in known for name, r in per.items())):
        return fallback
    bins = defaultdict(Counter)
    pairs = Counter()
    interval = max(1, (rows[-1][0] - rows[0][0]) // 10 + 1)
    selected = errors = 0
    first = last = None
    for t, bad, conditions in rows:
        if time_range and not time_range[0] <= t <= time_range[1]:
            continue
        selected += 1
        fail = signal in bad if signal else bool(bad)
        if fail:
            errors += 1
            first = t if first is None else first
            last = t
            pairs.update(pair for pair in combinations(bad, 2) if not signal or signal in pair)
        for kind, pin, value in conditions:
            if kind in groups:
                bins[(kind, pin, value)][fail] += 1
        if "time" in groups:
            start = t // interval * interval
            bins[("time", "time", f"{start}-{start+interval-1}")][fail] += 1
    by_group = {}
    for group in groups:
        if group == "cofailure":
            by_group[group] = [dict(signals=list(pair), errors=count, samples=selected)
                               for pair, count in pairs.most_common(limit)]
        else:
            items = [dict(condition=f"{pin}={val}", errors=c[True], samples=sum(c.values()))
                     for (kind, pin, val), c in bins.items() if kind == group]
            by_group[group] = sorted(items, key=lambda r: (-r["errors"], r["samples"], r["condition"]))[:limit]
    return dict(status="ok", precision="exact", condition_sampling="last VCD values before counter edge",
                metrics=exact, signal=signal, samples=selected, errors=errors, first=first, last=last,
                groups=by_group)

