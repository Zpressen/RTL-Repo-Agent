"""Offline regression cases for repository repair evidence and coordinated interfaces."""
import json
from pathlib import Path
import shutil

import pytest

from test_codex_debug_mcp import EDITED_RTL, FakeReviewer, run_descriptor
from zerorepo.experiments.cli import _repair_progress, _sample_progress
from zerorepo.experiments.verification import load_verifier, public_system_evaluation
from zerorepo.rtl_impl.codex_debug.session import CodexDebugSession
from zerorepo.rtl_impl.debug_agent.sim_reviewer import sim_review_mismatch_cnt
from zerorepo.rtl_impl.module_planner.repair_trace import check_patch
from zerorepo.rtl_impl.repo_react.tools import _extract_first_fail_time, _metric_delta, _parse_sim_metrics


@pytest.mark.parametrize("task", ["e203_ifu", "sdc_controller", "e203_exu_alu", "aes_cipher_top", "aes_inv_cipher_top"])
def test_complete_public_counters_and_verdict(task):
    path = Path(__file__).resolve().parents[1] / "rtl_dataset" / task / "verify_test"
    verifier = load_verifier(next(path.glob("*system_verify.py")))
    lines = [f"Hint: Output 'o{i}' has 2 mismatches. First mismatch occurred at time {20-i}."
             for i in range(12)]
    lines += ["Hint: Output 'clean' has no mismatches.", "Hint: Total mismatched samples is 7 out of 31 samples",
              "Mismatches: 7 in 31 samples", "private trace detail"]
    passed, message = verifier.parse_realbench_result("\n".join(lines))
    assert not passed
    public = public_system_evaluation({"status": "fail", "message": message + "\nprivate trace detail"})
    assert "private" not in str(public)
    log = json.dumps({"stdout": public["message"]})
    metrics = _parse_sim_metrics(log)
    assert metrics == public["metrics"]
    assert metrics["per_signal"]["o11"] == {"count": 2, "first_time": 9}
    assert metrics["per_signal"]["clean"] == {"count": 0, "first_time": None}
    assert metrics["signal_mismatch_sum"] == public["mismatches"] == sim_review_mismatch_cnt(public["message"]) == 24
    assert metrics["total_samples_mismatch"] == 7 and metrics["samples"] == 31
    assert _extract_first_fail_time(log) == public["first_fail_time"] == 9
    passed, message = verifier.parse_realbench_result(
        "Hint: Output 'clean' has no mismatches.\nHint: Total mismatched samples is 0 out of 31 samples")
    assert passed and public_system_evaluation({"status": "pass", "message": message})["metrics"]["samples"] == 31
    assert not verifier.parse_realbench_result("TIMEOUT\n" + message)[0]
    assert not verifier.parse_realbench_result(lines[0] + "\nHint: Total mismatched samples is 0 out of 31 samples")[0]


def test_legacy_metrics_do_not_invent_samples_or_regressions():
    old = _parse_sim_metrics("Hint: Output 'old' has 4 mismatches")
    new = _parse_sim_metrics("Hint: Output 'out' has 1 mismatches. First at time 0")
    assert old["total_samples_mismatch"] is old["first_fail_time"] is None
    assert new["first_fail_time"] == 0
    delta = _metric_delta(old, new)
    assert delta["per_signal"]["old"]["direction"] == delta["per_signal"]["out"]["direction"] == "unknown"
    assert _parse_sim_metrics("Mismatches: 4 in 20 samples")["total_samples_mismatch"] == 4


TRACE = {"regions": {}, "modules": ["child", "top"], "top_module": "top", "joint_interfaces": True, "protect": True}
requires_verilator = pytest.mark.skipif(not shutil.which("verilator"), reason="Verilator required")


@pytest.fixture
def trees(tmp_path):
    before, after = tmp_path / "old", tmp_path / "new"
    before.mkdir()
    (before / "child.v").write_text("module child(input a,output y); assign y=a; endmodule")
    (before / "top.v").write_text("module top(input a,input b,output y); wire t; "
                                "child x(.a(a),.y(t)); child z(.a(t),.y(y)); endmodule")
    shutil.copytree(before, after)
    return before, after


@requires_verilator
@pytest.mark.parametrize("problem", ["none", "missing", "open", "width", "constant", "deleted", "undriven"])
def test_joint_ports_are_checked_on_every_instance(trees, problem):
    before, after = trees
    (after / "child.v").write_text("module child(input a,input ready,output y); assign y=a & ready; endmodule")
    top = (before / "top.v").read_text().replace(".a(a)", ".a(a),.ready(b)").replace(".a(t)", ".a(t),.ready(b)")
    if problem == "missing":
        top = top.replace(".a(t),.ready(b)", ".a(t)")
    elif problem == "open":
        top = top.replace(".ready(b)", ".ready()", 1)
    elif problem == "width":
        top = top.replace("wire t;", "wire [1:0] bb={a,b}; wire t;").replace(".ready(b)", ".ready(bb)")
    elif problem == "constant":
        top = top.replace(".ready(b)", ".ready(1'b0)")
    elif problem == "deleted":
        top = top.replace("child z(.a(t),.ready(b),.y(y));", "assign y=t;")
    elif problem == "undriven":
        top = top.replace("wire t;", "wire t; wire bb;").replace(".ready(b)", ".ready(bb)")
    (after / "top.v").write_text(top)
    gate = check_patch(before, after, TRACE)
    assert gate["revised_ports"] == {"child": ["ready"]}
    assert bool(gate["issues"]) == (problem != "none"), gate


@requires_verilator
def test_internal_width_revision_and_top_freeze(trees):
    before, after = trees
    (after / "child.v").write_text("module child(input [1:0] a,output y); assign y=^a; endmodule")
    top = (before / "top.v").read_text().replace("wire t;", "wire t; wire [1:0] ab={a,b}; wire [1:0] tb={t,b};")
    top = top.replace(".a(a)", ".a(ab)").replace(".a(t)", ".a(tb)")
    (after / "top.v").write_text(top)
    assert not check_patch(before, after, TRACE)["issues"]
    (after / "top.v").write_text(top.replace("input b", "input signed b"))
    assert any("fixed module interface" in issue for issue in check_patch(before, after, TRACE)["issues"])


@requires_verilator
def test_only_new_combinational_feedback_blocks(trees):
    before, after = trees
    loop = (before / "top.v").read_text().replace(".a(a)", ".a(y & a)")
    (after / "top.v").write_text(loop)
    assert check_patch(before, after, TRACE)["new_combinational_loops"]
    (before / "top.v").write_text("\n" + loop)
    assert not check_patch(before, after, TRACE)["issues"]


def test_static_rejection_cache_resume_and_metrics(run_descriptor, monkeypatch):
    monkeypatch.setattr("zerorepo.rtl_impl.codex_debug.session.check_syntax", lambda *a, **k: (True, "ok"))
    desc = run_descriptor.model_copy(update={"contract_json": json.dumps({"responsibility_trace": TRACE}),
        "initial_sim_output": "Hint: Output 'out' has 2 mismatches. First at time 5\n"
                              "Hint: Total mismatched samples is 2 out of 8 samples\nSummary: FAIL"})
    reviewer = FakeReviewer(desc.debug_workdir, [(False, 1, "Hint: Output 'out' has 1 mismatches. First at time 15\n"
                                             "Hint: Total mismatched samples is 1 out of 8 samples\nSummary: FAIL")])
    session = CodexDebugSession(desc, reviewer=reviewer)
    try:
        desc.top_rtl.write_text(EDITED_RTL.replace("input wire clk", "input wire clk,input b"))
        bad = session.validate_rtl_changes("evaluate")
        assert bad["static_rejection"] == 1 and bad["validation_trial"] is None and not reviewer.calls
        assert session.validate_rtl_changes("evaluate")["cached"]
        assert session.validate_rtl_changes("accept", bad["candidate_id"])["status"] == "candidate_not_acceptable"
        session.validate_rtl_changes("rollback", bad["candidate_id"])
    finally:
        session.close()
    session = CodexDebugSession(desc, reviewer=reviewer)
    try:
        assert session.static_rejections == 1 and session.validation_trials == 0
        desc.top_rtl.write_text(EDITED_RTL)
        result = session.validate_rtl_changes("evaluate")
        assert result["validation_trial"] == reviewer.calls == 1
        assert result["metric_delta"]["total_samples_mismatch"] == "2 -> 1"
        assert result["metric_delta"]["per_signal"]["out"]["first_time_before"] == 5
        session.validate_rtl_changes("accept", result["candidate_id"])
        progress = _repair_progress(json.loads(session.session_state_path.read_text()))
        assert progress["static_rejections"] == 1
        assert _sample_progress(progress["accepted_metrics"]) == " 错误采样=1/8 首错=15"
    finally:
        session.close()


@pytest.mark.parametrize("mutation", ["change_direction", "drop_port", "change_sign", "suppress", "change_parameter"])
def test_internal_port_revision_does_not_relax_other_invariants(trees, mutation):
    before, after = trees
    src = "module child #(parameter W=1)(input a,output y); assign y=a; endmodule"
    (before / "child.v").write_text(src)
    src = src.replace("input a", "input a,input ready")
    if mutation == "change_direction":
        src = src.replace("input a", "output a")
    elif mutation == "drop_port":
        src = src.replace("input a,", "")
    elif mutation == "change_sign":
        src = src.replace("input a", "input signed a")
    elif mutation == "suppress":
        src += " /* verilator lint_off UNOPTFLAT */"
    elif mutation == "change_parameter":
        src = src.replace("W=1", "W=2")
    (after / "child.v").write_text(src)
    gate = check_patch(before, after, TRACE)
    assert any("fixed module interface" in issue or "suppress" in issue for issue in gate["issues"])


def test_static_budget_is_bounded_and_persistent(run_descriptor, monkeypatch):
    monkeypatch.setattr("zerorepo.rtl_impl.codex_debug.session.check_syntax", lambda *a, **k: (False, "bad lint"))
    desc = run_descriptor.model_copy(update={"contract_json": json.dumps({"responsibility_trace": TRACE}),
                                             "max_validation_trials": 1})
    reviewer = FakeReviewer(desc.debug_workdir)
    with CodexDebugSession(desc, reviewer=reviewer) as session:
        desc.top_rtl.write_text(EDITED_RTL)
        rejected = session.validate_rtl_changes("evaluate")
        assert rejected["static_rejection"] == 1
        assert session.validate_rtl_changes("accept", rejected["candidate_id"])["status"] == "candidate_not_acceptable"
    with CodexDebugSession(desc, reviewer=reviewer) as session:
        desc.top_rtl.write_text(EDITED_RTL + "// another edit")
        assert session.validate_rtl_changes("evaluate")["status"] == "static_budget_exhausted"
        assert not session.validation_trials and not reviewer.calls
