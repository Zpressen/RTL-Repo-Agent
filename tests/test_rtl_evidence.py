"""Offline checks for the coordinated repository evidence path."""
import json
from types import SimpleNamespace

import pytest

from zerorepo.experiments.rtl_behavior_checks import run_checks, interrupt_probe
from zerorepo.rtl_impl.codex_debug import mismatch, progress
from zerorepo.rtl_impl.kg_agent import implementation as imp, interface_evidence
from zerorepo.rtl_impl.kg_agent.task_view import TaskView
from zerorepo.rtl_impl.module_planner import behavior
from zerorepo.rtl_impl.module_planner.schemas.workflow import GraphPolicy
from zerorepo.rtl_impl.module_planner.utils.contract_analysis import analyze_rtl


def observe(code):
    return analyze_rtl(code, full_module=True).model_dump()


def test_observer_recovers_continuous_writes_next_to_preprocessor_directives():
    obs = observe("""module a(input wire x, output wire y);
`ifdef OPTIONAL
  assign y = x;
`endif
  assign y = 1'b0;
endmodule""")
    assert "y" in obs["writes"]


def protocol(**updates):
    p = dict(signal="bus", modules=["a", "b"], source_refs=["S"], width=32,
             binding=dict(parent="top", net="bus", producer=dict(module="a", port="p", instance="u0"),
                          consumers=[dict(module="b", port="data", instance="u1")]))
    return {**p, **updates}


def test_peer_projection_depth_paging_and_scope():
    obs = observe("""module a(input [15:0] x, output [31:0] p);
        localparam integer N=8+8;
        localparam [N-1:0] BASE=16'h24;
        wire [15:0] z; assign z=x+BASE;
        wire unrelated; assign unrelated=1'b1;
        assign p={z,x[15:0]}; endmodule""")
    fact = imp.project(obs, "p", "output", depth=2)
    assert [f["range"] for f in fact["layout"]] == ["31:16", "15:0"]
    rows = [r for m, r in imp.peer_rows([protocol()], {"a": {"p": fact}}) if m == "b"]
    facts = [dict(kind="peer_port", uid=str(i), source=dict(rows[0], instance=f"u{i}")) for i in range(12)]
    view = TaskView(facts, "b", {}, GraphPolicy(strategy="semantic"))
    verified = []
    def query(**args):
        return view.query("get_neighbor_implementation", dict(module="a", **args), verified.extend)
    page = query(signal="data", detail="logic")
    assert 0 < len(page["facts"]) <= 8 and len(json.dumps(page)) <= 6000 and page["truncated"]
    assert len(verified) == page["next_offset"] and "BASE" not in str(page)
    deep = query(detail="logic", depth=2, offset=page["next_offset"])
    assert deep["facts"][0]["constants"] == {"BASE": 36}
    assert "unrelated" not in str(deep)
    assert query(depth=3)["status"] == "invalid_arguments"
    assert query(signal="unrelated")["status"] == "no_match"
    assert "assignments" not in query()["facts"][0]
    assert not view.query("planning_facts", dict(signal="bus"), verified.extend)["facts"]
    assert imp.constant("2**9999999", {}) is None
    assert imp.constant("4'bx", {}) is None
    assert imp.constant("4'hFF", {}) is None


def test_temporal_control_and_slices():
    obs = observe("""module a(input clk,rst_n,v,r, input [31:0] data, output reg [7:0] p);
      always @(posedge clk or negedge rst_n) if(!rst_n) p<=0; else if(v&&r) p<=data[15:8]; endmodule""")
    row = dict(imp.project(obs, "p", "output"), port="p", role="producer")
    result = imp.public_row(row, "temporal")
    assert ["v", "r"] in result["handshake_conditions"]
    assert result["async_controls"][0]["edge"] == "negedge"
    assert result["temporal"][0]["clock_events"] == ["posedge clk", "negedge rst_n"]
    assert "15:8" in str(imp.project(obs, "data", "input")["assignments"])
    assert not imp.project(dict(obs, complete=False, analysis_mode="unavailable"), "p", "output")


def test_order_and_reports_checked_against_host_evidence():
    p = protocol(fields={"a": "high"}, polarity="active-low")
    plan = dict(module_order=["b", "a", "top"], shared_protocols=[p],
                decision=dict(selected=dict(modules=[dict(name=n, children=["a","b"] if n=="top" else [])
                                                     for n in ("a","b","top")])),
                analysis=dict(requirements=[dict(id="R", source_refs=["S"])]))
    assert behavior.generation_order(plan) == ["a", "b", "top"]
    block = SimpleNamespace(reads=["data"], writes=[], requirement_refs=["R"], responsibility_ids=[])
    src = {"S": "data is active-high and carries fields"}
    def decision(kind, peers=(), quote=src["S"]):
        item = dict(kind=kind, signal="data", missing="not defined", peer="unrelated", requirement="R",
                    source_ref="S", quote=quote, evidence_refs=["S"])
        report, = interface_evidence.reported_conflicts("// KG_CONFLICT " + json.dumps(item))
        return behavior.report_action(report, plan, "b", block, src, peers)
    assert decision("MISSING_FIELD_LAYOUT")[0] == "revise"
    assert decision("MISSING_FIELD_LAYOUT", quote="bogus quote")[0] == "pending"
    assert decision("MISSING_FIELD_LAYOUT", [dict(local_port="data", role="producer",
                                               layout=[dict(range="31:0", source="a")])])[0] == "retry"
    action, proof = decision("RESET_CONFLICT")
    assert action == "revise" and "unrelated" not in str(proof)
    assert decision("UNKNOWN_POLARITY")[0] == "retry"
    for kind in ("TEMPORAL_CONFLICT", "HANDSHAKE_CONFLICT", "ENCODING_CONFLICT", "unknown"):
        assert decision(kind)[0] == "pending"


def test_functional_errors_skip_unproved_and_detect_reset():
    header = "module a(input clk, reset, input d, output reg p, output q);"
    obs = observe(header + """assign q=1'bx; always @(posedge clk or negedge reset)
                              if (!reset) p<=0; else p<=1; endmodule""")
    plan = dict(skeletons={"a": dict(header=header, blocks=[dict(required_reads=["d"])])},
                interface_evidence={"a": {"paths":[]}},
                shared_protocols=[dict(signal="reset", modules=["a"], polarity="active-high")])
    issues = list(behavior.functional_errors("a", plan, obs))
    assert len(issues) == 3
    assert any("RESET_CONFLICT" in msg for msg in issues)
    assert len(list(behavior.functional_errors("a", plan, dict(obs, complete=False)))) == 1


def test_crosscheck_sample_counters_and_pre_edge_conditions(tmp_path, monkeypatch):
    monkeypatch.setitem(mismatch.OUTPUTS, "top", ["p", "q"])
    wave = tmp_path / "wave.vcd"
    bits = lambda words: "".join(f"{n:032b}" for n in words)
    wave.write_text("$scope module tb $end\n$var wire 224 s stats1 $end\n$var wire 1 r rst_n $end\n"
                    "$scope module good1 $end\n$var wire 1 z secret_state $end\n$upscope $end\n"
                    "$enddefinitions $end\n#0\n0r\n1z\n#5\n1r\nb" + bits([1,5,1,5,1,5,1]) +
                    " s\n#15\nb" + bits([1,5,1,5,1,5,2]) + " s\n")
    metrics = dict(per_signal={s:dict(count=1, first_time=5) for s in ("p","q")})
    out = mismatch.analyze(wave, "top", metrics)
    assert out["precision"] == "exact" and out["errors"] == 1 and out["metrics"]["signal_mismatch_sum"] == 2
    assert out["groups"]["reset"][0]["condition"] == "rst_n=0"
    assert "secret" not in str(out) and out["groups"]["cofailure"][0]["errors"] == 1
    assert mismatch.analyze(wave,"top",metrics,time_range=[6,16])["errors"] == 0
    assert mismatch.analyze(wave,"top",dict(metrics,samples=1))["precision"] == "unknown"
    assert mismatch.analyze(wave,"top",metrics,group_by="bogus")["status"] == "invalid_arguments"


def test_persistent_hypothesis_and_stall(tmp_path):
    d = SimpleNamespace(run_id="x", private_root=tmp_path)
    assert progress.end_episode(d, 1, {}, {}, "old") == "investigate"
    assert progress.end_episode(d, 2, {}, {}, "old") == "redirect"
    for i in range(1, 6):
        result = dict(validation_trial=i, reason="flip target", metrics=dict(total_samples_mismatch=1))
        progress.record(d, result, result["metrics"])
        if i == 3:
            assert progress.load(d)[1]["action"] == "change_hypothesis"
    assert progress.end_episode(d, 3, {}, {"budgets":{"validation_trials":5}}, "old") == "restart"
    assert progress.load(d)[1]["switches"] == 1
    for n in range(4, 8):
        action = progress.end_episode(d, n, {}, {}, "new")
    assert action == "stalled"
    assert progress.better(dict(total_samples_mismatch=5), dict(total_samples_mismatch=4))
    assert not progress.better(dict(total_samples_mismatch=5,samples=100), dict(total_samples_mismatch=1,samples=10))


def test_bounded_directed_check(tmp_path):
    import shutil
    if not all(shutil.which(t) for t in ("iverilog", "vvp")):
        pytest.skip("Icarus unavailable")
    fields = [dict(local_port="interrupt_"+port, role="producer", coverage="complete", width=40,
                   layout=[dict(source=f"{s}_interrupt_{suffix}", range=r)
                           for s,r in zip(("normal","error","data"),("39:24","23:8","7:0"))])
              for port, suffix in (("status_fields","status"),("enable_masks","enable"))]
    tb = interrupt_probe(fields)
    assert tb and not interrupt_probe(fields[:1])
    code = """module irq(input [39:0] interrupt_status_fields, interrupt_enable_masks,
            output int_a,int_b,int_c); wire [39:0] x=interrupt_status_fields&interrupt_enable_masks;
            assign int_a=|x[39:24];assign int_b=|x[23:8];assign int_c=|x[7:0];endmodule"""
    def check(code, **kw):
        return run_checks(tmp_path,"irq",{"irq.v":code},{"packing":tb},**kw)[0]["status"]
    assert check(code) == "pass"
    assert check(code.replace("39:24", "23:8")) == "fail"
    assert check(code, budget=0) == "pending"



def test_projection_requires_binding_and_invalidation(tmp_path):
    from test_rtl_kg_context import fixture_graph
    graph, ctx = fixture_graph(tmp_path)
    graph.implementation_evidence = True
    route = dict(parent="top", net="shared", producer=dict(module="b", instance="src", port="p"),
                 consumers=[dict(module="a", instance="dst", port="y")])
    ctx["shared_protocols"] = [protocol(binding=route)]
    graph.current["bound_protocols"] = ctx["shared_protocols"]
    obs = observe("module b(input [7:0] x, output [15:0] p); assign p={x,x}; endmodule")
    graph.publish("implementation", "b", {"p": imp.project(obs, "p", "output")})
    assert graph.task_context("stage5", "a", ctx)["neighbor_evidence"][0]["layout"][0]["range"] == "15:8"
    unrelated = graph.task_context("stage5", "a", dict(ctx,shared_protocols=[]))
    assert "neighbor_evidence" not in unrelated
    graph.publish("invalidate_fragment", "b", "internal", graph.revision, {})
    assert not graph.task_context("stage5", "a", ctx)["neighbor_evidence"]


def test_unconditional_unknown_never_reaches_degraded_handoff(tmp_path):
    from test_rtl_coordination import setup_case
    from zerorepo.rtl_impl.module_planner.workflow import ContractBlocked, ready_snapshot
    runner, runtime, task = setup_case(tmp_path)
    original = runtime.invoke
    def broken(request, *args, **kwargs):
        result = original(request, *args, **kwargs)
        if request.operation == "stage5" and request.context["module_id"] == "child":
            result.outputs[request.outputs[0]] = "assign y = 1'bx;"
        return result
    runtime.invoke = broken
    with pytest.raises(ContractBlocked):
        runner.run(task, end_stage="stage6", run_system_debug=False)
    metadata = runner.root / "generate/metadata"
    assert json.loads((metadata / "assembly_handoff.json").read_text())["status"] == "blocked_contract"
    assert (metadata / "blocked_contract/child.v").exists()
    assert ready_snapshot(runner.root, allow_degraded=True) is None


def test_observations_only_advance_once(tmp_path):
    d = SimpleNamespace(run_id="r", private_root=tmp_path)
    for i in range(1,4):
        progress.observe(d, "trace", dict(status="ok", rows=[{"signal":"out", "time":3}]))
        action = progress.end_episode(d, i, {}, {}, "session")
    assert action == "redirect" and len(progress.load(d)[1]["observations"]) == 1


def test_revised_pin_needs_semantic_resolution():
    issue = dict(module="b", signal="data", category="MISSING_FIELD_LAYOUT", requirement="R")
    assert not behavior.revision_resolved(issue, [protocol()], [])
    assert behavior.revision_resolved(issue, [protocol(fields={"data":"31:0"})], [])
    issue.update(category="RESET_CONFLICT", expected_level="low")
    assert not behavior.revision_resolved(issue, [protocol(polarity="active-high")], [])
    assert behavior.revision_resolved(issue, [protocol(polarity="active-low")], [])


def test_split_assignments_need_complete_disjoint_ranges():
    rtl = "module t(input [7:0] a,b, output [15:0] p); assign p[7:0]=b; assign p[15:8]=a; endmodule"
    fields = imp.project(observe(rtl), "p", "output")["layout"]
    assert fields == [dict(range="15:8",source="a"), dict(range="7:0",source="b")]
    assert "layout" not in imp.project(observe(rtl.replace("15:8","14:7")), "p", "output")
