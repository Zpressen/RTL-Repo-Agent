"""Offline repository coordination tests. Only synthetic model outputs and public stubs."""
import json
from types import SimpleNamespace

import pytest

from test_native_v2 import Repo
from test_rtl_workflow import make_workflow
from zerorepo.rtl_impl.module_planner import adaptive, coordination
from zerorepo.rtl_impl.module_planner.schemas.workflow import NativeResult
from zerorepo.rtl_impl.module_planner.workflow import NativePlannerRunner, WorkflowIncomplete, ready_snapshot


def read(path):
    return json.loads(path.read_text())


class CoordinatedRepo(Repo):
    def __init__(self, mode="normal"):
        super().__init__()
        self.requests = []
        self.mode = mode
        self.revised = False

    def invoke(self, task, attempt, timeout, kg_session=None):
        self.requests.append(task)
        revising = "interface_revision" in task.context
        if task.operation == "stage3_boundary/child":
            self.revised |= revising
            row = {"header": "module child(input captured, output y);"}
            if self.mode == "never" or self.mode == "width" and not revising:
                row["header"] = "module child(input [1:0] captured, output y);"
            if self.mode == "report" and revising:
                row["header"] = "module child(input captured, input en, output y);"
            if self.mode == "pending":
                row["evidence"] = {"paths": [{"signal": "pc", "route": "unknown", "requirement": "R1",
                                              "reason": "Unknown source", "source_refs": ["S1"]}]}
            if self.mode == "normal":
                row["evidence"] = {"protocols": [
                    {"signal": "captured", "width": 1, "source_refs": ["S1"],
                     "symbols": {"CAPTURED_SET": "1'b1", "CAPTURED_CLEAR": "0"}}],
                    "paths": [{"signal": "captured", "route": "direct", "ports": ["captured"],
                               "source_refs": ["S1"], "requirement": "R1", "reason": "Registered input"}]}
            return NativeResult(outputs={task.outputs[0]: json.dumps(row)})
        if task.operation == "stage5" and task.context["module_id"] == "child":
            code = "assign y = ~captured;"
            if self.mode == "report":
                if self.revised:
                    code = "assign y = en ? ~captured : captured;"
                else:
                    code = '// KG_CONFLICT {"signal":"en","missing":"enable","requirement":"R1",' \
                           '"source_ref":"S1","quote":"| en | input | 1 |"}'
            if self.mode == "normal":
                code = "assign y = (captured == CAPTURED_CLEAR);"
            if self.mode == "bad_quote":
                code += '\n// KG_CONFLICT {"signal":"en","missing":"enable","requirement":"R1",' \
                        '"source_ref":"S1","quote":"invented source for en"}\n'
            return NativeResult(outputs={task.outputs[0]: code})
        result = super().invoke(task, attempt, timeout)
        if task.operation == "stage3/dut" and revising and self.mode == "report":
            output = task.outputs[0]
            data = json.loads(result.outputs[output])
            block = data["blocks"][1]
            block["reads"].append("en")
            block["instance_stub"] = "child u_result (.captured(captured), .en(en), .y(y));"
            result.outputs[output] = json.dumps(data)
        return result


def setup_case(tmp_path, mode="normal", **kwargs):
    _, runtime, task = make_workflow(tmp_path, flow="repo", runtime=CoordinatedRepo(mode))
    runner = NativePlannerRunner(output_root=tmp_path / "out", settings={"method": "adaptive_v2", **kwargs},
                                 runtime=runtime)
    return runner, runtime, task


def test_shared_protocol_and_skills_without_graph(tmp_path):
    runner, runtime, task = setup_case(tmp_path)
    runner.run(task)
    requests = [r for r in runtime.requests if r.operation.startswith("stage3")]
    assert len(requests) == 2
    assert all(r.skill_name == "rtl-skeleton-planning" and r.skill for r in requests)
    assert requests[1].context["neighbor_protocols"]["child"][0]["signal"] == "captured"
    runner.run(task, resume=True, end_stage="stage6", run_system_debug=False)
    groups = [r for r in runtime.requests if r.operation == "stage5"]
    assert len(groups) == 2
    assert all("CAPTURED_SET" in r.context["declarations"] for r in groups)
    assert groups[0].context["interface_paths"][0]["ports"] == ["captured"]
    assert len({r.context["shared_protocols"][0]["version"] for r in groups}) == 1
    assert "CAPTURED_CLEAR" in (ready_snapshot(runner.root) / "child.v").read_text()
    (runner.state / "skill/rtl-skeleton-planning/SKILL.md").write_text("changed")
    with pytest.raises(ValueError, match="Skill changed"):
        runner.run(task, resume=True)


@pytest.mark.parametrize("mode", ["width", "report"])
def test_one_internal_revision_before_or_after_freeze(tmp_path, mode):
    runner, runtime, task = setup_case(tmp_path, mode)
    runner.run(task, end_stage="stage6", run_system_debug=False)
    fixes = [t.operation for t in runtime.requests if "interface_revision" in t.context]
    assert fixes == ["stage3_boundary/child", "stage3/dut"]
    gate = read(runner.root / "plan/stage4/planning_gate_report.json")
    plan = read(runner.root / gate["plan_path"])
    assert plan["interface_revision"]["affected"] == ["child", "dut"]
    assert gate["status"] == "pass" and ready_snapshot(runner.root)
    if mode == "report":
        report, = runner.state.glob("attempts/*/interface_conflicts.json")
        assert read(report)["conflicts"][0]["classification"] == "PLAN_CONFLICT"
        assert ".en(en)" in (ready_snapshot(runner.root) / "dut.v").read_text()
        assert len(list((runner.root / "plan/revisions").glob("*/plan.json"))) == 2
    else:
        assert not any(t.operation == "stage5" for t in runtime.requests[:4])
    runtime.requests.clear()
    runner.run(task, resume=True, end_stage="stage6", run_system_debug=False)
    assert not runtime.requests


def test_failed_revision_stays_bounded_after_resume(tmp_path):
    runner, runtime, task = setup_case(tmp_path, "never")
    for resume in (False, True):
        with pytest.raises(WorkflowIncomplete, match="conflicts remain"):
            runner.run(task, resume=resume)
    assert len([t for t in runtime.requests if "interface_revision" in t.context]) == 2
    gate = read(runner.root / "plan/stage4/planning_gate_report.json")
    assert gate["status"] == "incomplete"
    assert gate["interface_checks"][0]["formal_width"] == 2
    assert not list((runner.root / "plan/revisions").glob("*/plan.json"))


def test_disabled_keeps_old_request_format(tmp_path):
    runner, runtime, task = setup_case(tmp_path, "off", repo_coordination=False)
    runner.run(task)
    assert all(not t.skill for t in runtime.requests)
    assert not any("interface_revision" in t.context for t in runtime.requests)
    assert "coordination_version" not in read(runner.root / "plan/state/planning_version.json")


def test_explicit_conversion_and_omitted_input(tmp_path):
    opts = dict(evidence_dir=tmp_path, interfaces={"child": "module child(input [1:0] x); endmodule"})
    sk = dict(header="module dut(input [3:0] x);", blocks=[{"instance_stub": "child u(.x(x[1:0]));"}])
    assert coordination.bindings("dut", sk, opts) == []
    sk["blocks"][0]["instance_stub"] = "child u(.x());"
    assert coordination.bindings("dut", sk, opts)[0]["kind"] == "unconnected_input"


def test_group_recovery_is_bounded_and_local():
    order = list("abcd")
    blocks = {k: SimpleNamespace(responsibility_ids=[k]) for k in order}
    attempt = dict(keys=["stage5/top/" + k for k in order], reason="timeout", outputs=order, delivered_outputs=["a"])
    limits = coordination.retry_limits([attempt], "top")
    assert limits == {"b": 2, "c": 2, "d": 2}
    assert coordination.retry_limits([attempt], "other") == {}
    groups = adaptive.groups(order[1:], blocks, [{"c", "d"}], [], 4, 8, lambda _: False, limits=limits)
    assert groups == [["b"], ["c", "d"]]


def test_path_evidence_keeps_unknown_distinct_from_conflict():
    paths = [dict(signal=k, route=route, requirement="R1", source_refs=["S"], reason="path", ports=ports)
             for k, route, ports in [("payload", "missing", []), ("pc", "unknown", []),
                                     ("base", "equivalent", ["serial"])]]
    plan = dict(edges=[], units=[], decision={"selected": {"modules": [
        dict(name="leaf", children=[], responsibility_ids=["U1"], requirement_refs=["R1"])]}},
        skeletons={"leaf": dict(header="module leaf(input serial, output y);", blocks=[])},
        interface_evidence={"leaf": dict(paths=paths, protocols=[])})
    _, findings = coordination.assess(plan, lambda *_: {})
    assert {r["signal"]: r["status"] for r in findings} == {"payload": "conflict", "pc": "pending"}


def test_symbol_and_polarity_conflicts_are_not_silently_accepted():
    protocol = dict(signal="selected_target", width=1, symbols={"ITCM": "1", "BIU": "0"})
    assert coordination.implementation_errors("assign r = selected_target ? a : b;", [protocol])
    assert coordination.implementation_errors("localparam ITCM = 0;", [protocol])
    assert coordination.implementation_errors("assign r = (selected_target == 1'b0);", [protocol])
    assert not coordination.implementation_errors("assign r = (selected_target == BIU) ? a : b;", [protocol])
    assert not coordination.implementation_errors("// localparam ITCM = 0;", [protocol])


def test_protocol_overflow_and_inconsistent_endpoint_encodings():
    modules = [dict(name=n, responsibility_ids=[u]) for n, u in [("a", "U1"), ("b", "U2")]]
    edges = [dict(producer="U1", consumer="U2", signal=f"op{i}", source_refs=["S"]) for i in range(10)]
    a = dict(signal="op9", width=2, symbols={"ACCESS_TWO": "10"}, polarity="unknown",
             fields={}, handshake="unknown", source_refs=["S"])
    b = dict(a, symbols={"ACCESS_TWO": "01"})
    plan = dict(decision={"selected": {"modules": modules}}, edges=edges,
                interface_evidence={"a": {"protocols": [a]}, "b": {"protocols": [b]}})
    records, issues = coordination.protocols(plan)
    assert len(records) == 10
    assert [(r["field"], r["status"]) for r in issues] == [("symbols", "conflict")]
    b["symbols"] = {"ACCESS_TWO": "2'b10"}
    plan["shared_protocols"], issues = coordination.protocols(plan)
    assert not issues
    block = SimpleNamespace(reads=[], writes=[], responsibility_ids=["U1"])
    assert len(coordination.for_group(plan, "a", [block])) == 10
    assert coordination.constants("a", records) == coordination.constants("b", records)


def test_legacy_case_without_marker_uses_previous_skill(tmp_path):
    runner, runtime, task = setup_case(tmp_path, "off")
    runner.run(task)
    marker = runner.root / "plan/state/planning_version.json"
    identity = read(marker)
    for field in ("coordination_version", "planning_skill_fingerprint", "generation_skill_fingerprint"):
        identity.pop(field)
    marker.write_text(json.dumps(identity))
    runner.run(task, resume=True)
    assert not runner.coordinated


def test_after_smaller_retry_only_unfinished_fragments_are_singletons():
    attempts = [dict(keys=["stage5/top/" + k for k in "abcdef"], reason="timeout",
                     outputs=list("abcdef"), delivered_outputs=["a"]),
                dict(keys=["stage5/top/" + k for k in "bcd"], outputs=list("bcd"), reason="timeout",
                     delivered_outputs=["b"], recovery=True)]
    limits = coordination.retry_limits(attempts, "top")
    assert limits["c"] == limits["d"] == 1
    assert limits["e"] == limits["f"] == 3


def test_contract_source_attribution():
    context = dict(responsibilities=[dict(requirement_ids=["R1"])],
                   requirements=[dict(id="R1", source_refs=["S1"])], sources={"S1": "a", "S2": "b"})
    info = dict(paths=[dict(signal="x", requirement="R1", source_refs=["S2"])], protocols=[])
    assert coordination.path_errors(info, context)
    info["paths"][0]["source_refs"].append("S1")
    assert not coordination.path_errors(info, context)


def test_unconfirmed_report_cannot_replan(tmp_path):
    runner, runtime, task = setup_case(tmp_path, "bad_quote")
    runner.run(task, end_stage="stage6", run_system_debug=False)
    report, = runner.state.glob("attempts/*/interface_conflicts.json")
    assert read(report)["conflicts"][0]["classification"] == "EVIDENCE_MISSING"
    assert not any("interface_revision" in r.context for r in runtime.requests)
    assert read(runner.root / "generate/metadata/assembly_handoff.json")["status"] == "degraded"


def test_pending_path_survives_assembly(tmp_path):
    runner, runtime, task = setup_case(tmp_path, "pending")
    runner.run(task, end_stage="stage6", run_system_debug=False)
    request = next(t for t in runtime.requests if t.operation == "stage5" and t.context["module_id"] == "child")
    assert any(r["signal"] == "pc" for r in request.context["pending_checks"])
    handoff = read(runner.root / "generate/metadata/assembly_handoff.json")
    assert handoff["status"] == "ready"
    review = next(o["review"] for o in handoff["pending_verification_obligations"]
                  if o.get("review", {}).get("signal") == "pc")
    assert review["status"] == "pending" and not review["assembly_observation"]["read"]


def test_only_proven_polarity_mismatch_blocks_freeze():
    modules = [dict(name="a", responsibility_ids=["U"])]
    p = dict(signal="sel", width=1, source_refs=["S"], fields={}, symbols={},
             polarity="active_high", handshake="sample on ready")
    q = dict(p, handshake="accept when ready", polarity="active-low")
    plan = dict(decision={"selected": {"modules": modules}}, edges=[],
                interface_evidence={"a": {"protocols": [p, q]}})
    _, issues = coordination.protocols(plan)
    assert {r["field"]: r["status"] for r in issues} == {"polarity": "conflict", "handshake": "pending"}


def test_symbolic_protocol_width_waits_for_evidence():
    proto = dict(signal="payload", width=32, source_refs=["S"], fields={}, symbols={},
                 polarity="unknown", handshake="unknown")
    plan = dict(edges=[], units=[], decision={"selected": {"modules": [
        dict(name="leaf", children=[], responsibility_ids=["U1"], requirement_refs=["R1"])]}},
        skeletons={"leaf": dict(header="module leaf(input [W-1:0] payload, output y);", blocks=[])},
        interface_evidence={"leaf": dict(paths=[], protocols=[proto])})
    _, findings = coordination.assess(plan, lambda *_: {})
    assert [(r["kind"], r["status"]) for r in findings] == [("unresolved_width", "pending")]


def test_local_revision_preserves_top_and_state_owner():
    from copy import deepcopy
    old = {"module_order": ["dut"], "skeletons": {"dut": {
        "header": "module dut(input a, output q);", "blocks": [{"owned_state_ids": ["q"], "id": "save"}]}}}
    changed = deepcopy(old)
    changed["skeletons"]["dut"]["blocks"][0]["id"] = "other"
    with pytest.raises(WorkflowIncomplete, match="state ownership"):
        coordination.check_preservation(old, changed, ["dut"], WorkflowIncomplete)
    changed["skeletons"]["dut"]["header"] = "module dut(input a, input clk, output q);"
    with pytest.raises(WorkflowIncomplete, match="public top"):
        coordination.check_preservation(old, changed, ["dut"], WorkflowIncomplete)


def test_structural_parent_owns_wiring_only():
    from zerorepo.rtl_impl.module_planner.schemas.workflow import NativeArchitecture, ResponsibilityUnit
    from zerorepo.rtl_impl.kg_agent.task_view import assigned
    units = [ResponsibilityUnit(id=u, behavior=u, requirement_ids=[r], source_refs=[s])
             for u, r, s in [("U1", "R1", "S1"), ("U2", "R2", "S2"), ("U3", "R3", "S3")]]
    architecture = NativeArchitecture(modules=[
        dict(name="dut", goal="connect", children=["a", "b"], responsibility_ids=[], requirement_refs=[]),
        dict(name="a", goal="produce", responsibility_ids=["U1", "U2"], requirement_refs=["R1", "R2"]),
        dict(name="b", goal="consume", responsibility_ids=["U3"], requirement_refs=["R3"])])
    effective, expanded, roles = coordination.integration_roles(architecture, units)
    assert architecture.modules[0].responsibility_ids == []
    assert effective.modules[0].responsibility_ids == ["integrate_dut"]
    assert effective.modules[0].requirement_refs == ["R1", "R2", "R3"]
    assert expanded[-1].owned_state_ids == [] and expanded[:-1] == units
    internal = dict(producer="U1", consumer="U2")
    crossing = dict(producer="U2", consumer="U3")
    assert coordination.integration_edges(roles["dut"], [internal, crossing]) == [crossing]
    assert assigned(dict(integration_role=roles["dut"])) == {"U1","U2","U3"}


def test_field_text_is_not_a_proven_bit_range_conflict():
    modules = [dict(name="a", responsibility_ids=["U"])]
    p = dict(signal="packet", width=4, source_refs=["S"], fields={"a": "type", "b": "[1:0] data"},
             symbols={}, polarity="unknown", handshake="unknown")
    q = dict(p, fields={"a": "[3:2] kind", "b": "[1:0] bits"})
    r = dict(p, fields={"a": "[2:1] kind"})
    plan = dict(decision={"selected": {"modules": modules}}, edges=[],
                interface_evidence={"a": {"protocols": [p, q, r]}})
    records, issues = coordination.protocols(plan)
    assert [(x["name"], x["status"]) for x in issues] == [("a", "pending"), ("a", "conflict")]
    assert records[0]["fields"]["a"] == "[3:2] kind"


def test_wrapper_receives_crossing_contract_and_only_owns_wiring(tmp_path):
    from test_rtl_workflow import DUT_HEADER
    from test_rtl_kg_context import Service

    deliveries = []

    class Wrapper(Repo):
        def invoke(self, task, attempt, timeout, kg_session=None):
            if task.operation == "stage1":
                result = super().invoke(task, attempt, timeout)
                path = "output/responsibility_units.json"
                units = json.loads(result.outputs[path])
                units[0]["source_refs"].append("S2")
                units[0]["requirement_ids"].append("R2")
                result.outputs[path] = json.dumps(units)
                analysis = json.loads(result.outputs[task.outputs[0]])
                analysis["requirements"].append(dict(id="R2", text="Provide stop when reset.", source_refs=["S2"]))
                result.outputs[task.outputs[0]] = json.dumps(analysis)
                return result
            if task.operation == "initial_architecture":
                rows = [dict(name="dut", goal="wrapper", children=["src", "dst"],
                             responsibility_ids=[], requirement_refs=[])]
                for name, uid in (("src", "U1"), ("dst", "U2")):
                    rows.append(dict(name=name, goal=name, responsibility_ids=[uid],
                                     requirement_refs=["R1", "R2"] if name == "src" else ["R1"]))
                data = dict(candidates=[dict(architecture=dict(modules=rows),
                                             functional_modules={"src": ["U1"], "dst": ["U2"]})])
            elif task.operation.startswith("stage3_boundary/"):
                if task.operation.endswith("/src"):
                    data = dict(header="module src(input clk, rst, en, a, output reg captured, output stop_o);",
                                evidence={"protocols": [dict(signal="stop_o", width=1, polarity="active-high level",
                                                             symbols={"STOP": "1'b1"}, source_refs=["S2"])]})
                else:
                    assert "S2" not in task.context["sources"]
                    data = dict(header="module dst(input captured, input cancel_i, output y);",
                                evidence={"protocols": [dict(signal="cancel_i", width=1, source_refs=["S1"],
                                                             polarity="unknown; no local source")]})
            elif task.operation == "stage5":
                ctx = task.context
                if ctx["module_id"] == "src":
                    code = ("assign stop_o = rst; always @(posedge clk or posedge rst) "
                            "if (rst) captured <= 0; else if (en) captured <= a;")
                else:
                    deliveries.append(ctx)
                    code = ("assign y = (cancel_i == 1'b1) ? 0 : ~captured;" if len(deliveries) == 1 else
                            "assign y = (cancel_i == STOP) ? 0 : ~captured;")
                return NativeResult(outputs={task.outputs[0]: code})
            elif task.operation == "stage3/dut":
                ctx = task.context
                assert ctx["module"]["responsibility_ids"] == ["integrate_dut"]
                assert ctx["requirements"][0]["id"] == "R1" and "S1" in ctx["sources"]
                assert ctx["dependencies"][0]["signal"] == ctx["signal_contracts"][0]["signal"] == "captured"
                data = dict(header=DUT_HEADER, declarations="wire captured, stop;", blocks=[
                    dict(id="capture_i", goal="wire capture", kind="instance", responsibility_ids=["integrate_dut"],
                         requirement_refs=["R1", "R2"], reads=["clk", "rst", "en", "a"], writes=["captured", "stop"],
                         instance_stub="src u0(.clk(clk),.rst(rst),.en(en),.a(a),.captured(captured),.stop_o(stop));"),
                    dict(id="result_i", goal="wire result", kind="instance", responsibility_ids=["integrate_dut"],
                         requirement_refs=["R1"], reads=["captured", "stop"], writes=["y"],
                         instance_stub="dst u1(.captured(captured),.cancel_i(stop),.y(y));")],
                    evidence={"paths": [dict(signal="captured", requirement="R1", source_refs=["S1"],
                                             route="direct", ports=["captured"], reason="sibling wire")]})
            else:
                return super().invoke(task, attempt, timeout)
            return NativeResult(outputs={task.outputs[0]: json.dumps(data)})

    _, runtime, task = make_workflow(tmp_path, flow="repo", runtime=Wrapper())
    with (tmp_path / "spec.md").open("a") as spec:
        spec.write("\n# Cancellation\nA high stop signal forces the result low.\n")
    runner = NativePlannerRunner(output_root=tmp_path / "out", runtime=runtime, kg_service=Service(), kg_mode="required",
                                 settings={"method": "adaptive_v2", "knowledge_graph": {"strategy": "semantic"}})
    runner.run(task)
    gate = read(runner.root / "plan/stage4/planning_gate_report.json")
    plan = read(runner.root / gate["plan_path"])
    assert plan["decision"]["integration_roles"]["dut"]["scope"] == ["U1", "U2"]
    assert "dut" not in plan["decision"]["functional_modules"]
    assert plan["shared_protocols"][0]["modules"] == ["dst", "src", "dut"]
    assert not plan["pending_checks"]
    runner.run(task, resume=True, end_stage="stage6", run_system_debug=False)
    assert ready_snapshot(runner.root)
    assert len(deliveries) == 1
    assert any(row["port"] == "stop_o" and row["local_port"] == "cancel_i" and row["origin"] == "observed"
               for row in deliveries[0]["neighbor_evidence"])
    for ctx in deliveries:
        shared, = [p for p in ctx["shared_protocols"] if p["signal"] == "stop"]
        assert shared == plan["shared_protocols"][1] and shared["polarity"] == "active-high level"
        assert "A high stop" in ctx["sources"]["S2"]
        assert "STOP" in ctx["declarations"]
    assert "Use shared protocol symbol STOP for cancel_i" in str([read(p) for p in (runner.root / "generate/metadata/hints").rglob("*.json")])


@pytest.mark.parametrize("field", ["header", "declarations"])
def test_frame_error_is_repaired_at_its_source(tmp_path, field):
    class Frame(Repo):
        repairs = 0

        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            if task.operation == "stage3/dut":
                row = json.loads(result.outputs[task.outputs[0]])
                if task.context.get("diagnostics"):
                    assert task.context["repair_scope"] == [(field,)]
                    self.repairs += 1
                elif field == "header":
                    row["header"] = row["header"].replace(");", "\n+);")
                else:
                    row["declarations"] += "\nwire [BAD_WIDTH-1:0] unused;"
                result.outputs[task.outputs[0]] = json.dumps(row)
            return result

    _, runtime, task = make_workflow(tmp_path, flow="repo", runtime=Frame())
    runner = NativePlannerRunner(output_root=tmp_path / "out", runtime=runtime, settings={"method": "adaptive_v2"})
    runner.run(task)
    assert runtime.repairs == 1


def test_resume_rechecks_discarded_frame_correction(tmp_path, monkeypatch):

    class LegacyFrame(Repo):
        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            if task.operation == "stage3/dut" and not task.context.get("diagnostics"):
                row = json.loads(result.outputs[task.outputs[0]])
                row["declarations"] += "\nwire [BROKEN_WIDTH-1:0] unused;"
                result.outputs[task.outputs[0]] = json.dumps(row)
            return result

    _, runtime, task = make_workflow(tmp_path, flow="repo", runtime=LegacyFrame())
    runner = NativePlannerRunner(output_root=tmp_path / "out", runtime=runtime, settings={"method": "adaptive_v2"})
    runner.run(task)
    # Recreate a historical request where only an instance was authorized despite a faulty frame.
    attempt = next(p for p in runner.state.glob("attempts/*/request.json")
                   if read(p)["context"].get("repair_scope"))
    req = read(attempt)
    req["context"].update(repair_scope=[["blocks", 1]], diagnostics=["blocks.1: RTL compiler rejected fragment"])
    attempt.write_text(json.dumps(req))
    (runner.state / "planning/stage3/dut/accepted.json").unlink()
    (runner.root / "plan/stage4/planning_gate_report.json").unlink()
    monkeypatch.setenv("ZEROREPO_RTL_NATIVE_RECOVERY", "1")
    monkeypatch.setattr(runtime, "invoke", lambda *a, **kw: pytest.fail("should revalidate saved correction"))
    runner.run(task, resume=True)
    gate = read(runner.root / "plan/stage4/planning_gate_report.json")
    assert gate["status"] == "pass"
    assert "BROKEN_WIDTH" not in read(runner.root / gate["plan_path"])["skeletons"]["dut"]["declarations"]


def test_joint_revision_can_cite_peer_without_claiming_peer_function():
    role = dict(id="U1", requirement_ids=["R1"])
    context = dict(responsibilities=[role], requirements=[dict(id="R1",source_refs=["S1"])],
                   sources={"S1": "local"}, dependencies=[dict(source_refs=["S2"])],
                   interface_revision=dict(module="src", protocols=[], conflicts=[
                       dict(module="dst", requirement="R2", source_refs=["S2"]),
                       dict(module="unrelated", requirement="R3", source_refs=["S3"])]))
    plan = dict(analysis=dict(requirements=[dict(id="R2", source_refs=["S2"]),
                                           dict(id="R3", source_refs=["S3"])]))
    info = dict(paths=[dict(signal="data", requirement="R2", source_refs=["S2"])], protocols=[])
    assert coordination.path_errors(info, context)
    extra = coordination.revision_sources(context, plan, {"S2": "peer", "S3": "private"})
    assert extra["sources"] == {"S2": "peer"}
    assert not coordination.path_errors(info, dict(context, revision_evidence=extra))
    assert role["requirement_ids"] == ["R1"]


def test_public_forwarding_and_sibling_direction_are_distinct():
    from zerorepo.rtl_impl.kg_agent.interface_evidence import boundary_errors
    header = "module parent(input clk, output y);"
    contracts = [dict(signal="clk", source_module="parent", destination_module="child",
                      semantics=dict(producer_port="clk"), neighbors=[
                          dict(module="parent", role="producer", port="clk")]),
                 dict(signal="y", source_module="child", destination_module="parent",
                      semantics=dict(consumer_port="y"), neighbors=[
                          dict(module="parent", role="consumer", port="y")])]
    public = {"clk": "input", "y": "output"}
    assert not boundary_errors("parent", header, contracts, children=["child"], public_ports=public)
    assert len(boundary_errors("parent", header, contracts, children=["other"], public_ports=public)) == 2
    assert len(boundary_errors("parent", header, contracts, children=["child"])) == 2


def test_packed_slice_descriptions_survive_schema_validation():
    from zerorepo.rtl_impl.module_planner.schemas.workflow import ProtocolDefinition
    protocol = dict(signal="packet", width=32, source_refs=["S1"])
    p = ProtocolDefinition(**protocol, fields={"15:0": "payload", "[31:16]": "metadata"})
    assert p.fields == {"bits_15_0": "[15:0] payload", "bits_31_16": "[31:16] metadata"}
    with pytest.raises(ValueError, match="exceeds"):
        ProtocolDefinition(**protocol, fields={"32:0": "too wide"})


def test_macro_correction_is_limited_to_active_unresolved_widths():
    header = "module m(input [W-1:0] a, input [OTHER-1:0] b, input [`W-1:0] c, output y);"
    errors = ["Can't find definition of variable: 'W'", "Can't find definition of variable: 'OTHER'"]
    assert adaptive.qualify_width_macros(header, errors, {"W"}) == header.replace("[W-", "[`W-")
    assert adaptive.qualify_width_macros(header, [], {"W"}) == header


def test_one_joint_revision_can_correct_invalid_response_before_freeze(tmp_path):
    class NeedsCorrection(CoordinatedRepo):
        count = 0

        def invoke(self, task, attempt, timeout, kg_session=None):
            result = super().invoke(task, attempt, timeout, kg_session)
            if task.operation == "stage3_boundary/child" and "interface_revision" in task.context:
                self.count += 1
                if self.count == 1:
                    result.outputs[task.outputs[0]] = json.dumps({"header": "not a header"})
                else:
                    assert task.context["diagnostics"] and task.context["previous_candidate"]
            return result

    _, runtime, task = make_workflow(tmp_path, flow="repo", runtime=NeedsCorrection("width"))
    runner = NativePlannerRunner(output_root=tmp_path / "out", runtime=runtime, settings={"method": "adaptive_v2"})
    runner.run(task)
    ledger = read(runner.state / "interface_revision.json")
    assert runtime.count == 2 and ledger["status"] == "applied" and len(ledger["used"]) == 1


def test_revised_wiring_imports_adapter_roles_then_only_corrects_citations(tmp_path):
    class Adapter(CoordinatedRepo):
        count = 0

        def invoke(self, task, attempt, timeout, kg_session=None):
            result = super().invoke(task, attempt, timeout, kg_session)
            if task.operation != "stage3/dut" or "interface_revision" not in task.context:
                return result
            self.count += 1
            output = task.outputs[0]
            row = json.loads(result.outputs[output])
            row.update(declarations="reg captured; wire relay;", obligations=[],
                       evidence={"paths": [dict(signal="relay", requirement="R1", source_refs=["S1"],
                                                route="direct", ports=["relay"], reason="adapter output")]})
            row["blocks"][1].update(reads=["relay"], required_reads=[],
                                    instance_stub="child u_result (.captured(relay), .y(y));")
            if self.count == 2:
                assert "lack planned drivers" in task.context["diagnostics"][0]
                assert task.context["repair_scope"] == [("blocks",), ("declarations",), ("obligations",), ("evidence",)]
                row["blocks"].append(dict(id="adapter", goal="forward captured", kind="combinational",
                                          reads=["captured"], writes=["relay"], responsibility_ids=["U1"],
                                          requirement_refs=["R1"], obligation_ids=["connect"]))
                row["obligations"].append(dict(id="connect", roles={"adapter": "forward the value"},
                                               phase="verification", source_refs=["S1"],
                                               behavior="forward captured", check_id="forward"))
                row["evidence"]["paths"][0]["source_refs"] = ["S999"]
            elif self.count == 3:
                assert task.context["repair_scope"] == [("evidence",)]
                assert "Invalid source IDs" in task.context["diagnostics"][0]
                row["header"] = "ignored"
            result.outputs[output] = json.dumps(row)
            return result

    _, runtime, task = make_workflow(tmp_path, flow="repo", runtime=Adapter("width"))
    runner = NativePlannerRunner(output_root=tmp_path / "out", runtime=runtime, settings={"method": "adaptive_v2"})
    runner.run(task)
    gate = read(runner.root / "plan/stage4/planning_gate_report.json")
    assert runtime.count == 3 and gate["status"] == "pass"
    skeleton = read(runner.root / gate["plan_path"])["skeletons"]["dut"]
    assert skeleton["blocks"][-1]["id"] == "adapter"
    assert skeleton["obligations"][0]["roles"] == {"adapter": "forward the value"}
    assert any(read(f)["keys"][0].startswith("citation_repair/") for f in runner.state.glob("attempts/*/attempt.json"))


def test_encoding_exact_name_wins_over_negative_suffix():
    edge = dict(producer="a", consumer="b", signal="err", source_refs=["S1"],
                semantics=dict(encoding={"fault": "1"}))
    protocol = dict(signal="err", width=1, source_refs=["S1"], fields={}, polarity="unknown",
                    handshake="unknown", symbols={"NO_FAULT": "0", "FAULT": "1"})
    modules = [dict(name=n, responsibility_ids=[n]) for n in "ab"]
    plan = dict(decision={"selected": {"modules": modules}}, edges=[edge],
                interface_evidence={"a": {"protocols": [protocol]}})
    assert not coordination.protocols(plan)[1]
    protocol["symbols"]["FAULT"] = "0"
    assert coordination.protocols(plan)[1][0]["kind"] == "encoding_conflict"


def test_missing_child_needs_both_peer_pins_and_parent_confirmation():
    gap = dict(signal="ack", ports=["ack_i"], route="missing")
    proof = dict(signal="ack", ports=["accepted"], route="direct")
    plan = dict(interface_evidence={"top": {"paths": [proof]}, "a": {"paths": [gap]}, "b": {"paths": []}})
    pins = [("top", "a", "a_i", "ack_i", "input", "accepted"),
            ("top", "b", "b_i", "ack_o", "output", "accepted")]
    assert coordination.resolved_child_routes(plan, pins)
    assert not coordination.resolved_child_routes(plan, pins[:1])
    assert not coordination.resolved_child_routes(plan, pins + [("top", "a", "a_j", "clk", "input", "clk")])
    proof["route"] = "unknown"
    assert not coordination.resolved_child_routes(plan, pins)


def test_peer_report_requires_proven_route_to_requirement_owner():
    report = dict(signal="pc_base", requirement="R1", route="missing", ports=[], source_refs=["S1"])
    route = dict(report, route="equivalent", ports=["pc"])
    modules = [dict(name=name, responsibility_ids=[name]) for name in ("predict", "decode", "pcgen")]
    plan = dict(decision={"selected": {"modules": modules}},
                units=[dict(id="predict", requirement_ids=["R1"]), dict(id="decode", requirement_ids=["R2"])],
                interface_revision={"conflicts": [dict(report, kind="missing_path", module="predict")]},
                interface_evidence={"top": {"paths": [route]}, "predict": {"paths": [route]}})
    pins = [("top", "predict", "b", "pc", "input", "pc"),
            ("top", "pcgen", "p", "pc", "output", "pc"),
            ("top", "decode", "d", "imm", "output", "imm")]
    duplicate = [("decode", report, [])]
    assert coordination.resolved_peer_reports(plan, pins, duplicate)[id(report)]["consumer"] == "predict"
    assert not coordination.resolved_peer_reports(plan, pins[1:], duplicate)
    assert not coordination.resolved_peer_reports(plan, pins + [("top", "predict", "b2", "clk", "input", "clk")],
                                                  duplicate)
    assert not coordination.resolved_peer_reports(plan, pins, [("decode", dict(report, ports=["wrong"]), ["wrong"])])
    plan["units"][1]["requirement_ids"].append("R1")
    assert not coordination.resolved_peer_reports(plan, pins, duplicate)


def test_new_handshake_output_requires_consumer_even_after_rename():
    pins = [("top", "child", "u", "request", "output", "ask")]
    evidence = {"child": {"protocols": [dict(signal="request", handshake="hold until ready")]}}
    frame = SimpleNamespace(header="module top(input a, output b);", blocks=[])
    prior = {"child": "module child(input clk);"}
    assert coordination.unconsumed_handshakes(pins, frame, evidence, prior)
    pins.append(("top", "child", "u", "ack", "input", "ready"))
    frame.blocks.append(SimpleNamespace(kind="combinational", reads=["ask"], writes=["ready"]))
    assert coordination.unconsumed_handshakes(pins, frame, evidence, prior)
    frame.blocks.append(SimpleNamespace(kind="combinational", reads=["ask"], writes=["b"]))
    assert not coordination.unconsumed_handshakes(pins, frame, evidence, prior)


def test_parent_returns_orphan_to_one_leaf_and_reuses_corrected_plan(tmp_path):
    class Orphan(CoordinatedRepo):
        def invoke(self, task, attempt, timeout, kg_session=None):
            result = super().invoke(task, attempt, timeout, kg_session)
            if "interface_revision" not in task.context:
                return result
            out = task.outputs[0]
            row = json.loads(result.outputs[out])
            feedback = task.context.get("endpoint_feedback")
            if feedback:
                assert feedback["child"] == "child"
                assert feedback["pins"] == [{"pin": "ready", "net": "allow", "direction": "input"}]
                if task.operation == "stage3/dut":
                    row["header"] = row["header"].replace("input clk", "input wire clk")
            elif task.operation == "stage3_boundary/child":
                row["header"] = "module child(input captured, input ready, output y);"
            elif task.operation == "stage3/dut":
                row["declarations"] += " wire allow;"
                row["blocks"][1].update(reads=["captured", "allow"], required_reads=["allow"],
                                        instance_stub="child u_result (.captured(captured), .ready(allow), .y(y));")
            result.outputs[out] = json.dumps(row)
            return result

    _, runtime, task = make_workflow(tmp_path, flow="repo", runtime=Orphan("width"))
    runner = NativePlannerRunner(output_root=tmp_path / "out", runtime=runtime, settings={"method": "adaptive_v2"})
    runner.run(task)
    assert [t.operation for t in runtime.requests if t.context.get("endpoint_feedback")] == [
        "stage3_boundary/child", "stage3/dut"]
    gate = read(runner.root / "plan/stage4/planning_gate_report.json")
    assert gate["status"] == "pass"
    plan = read(runner.root / gate["plan_path"])
    assert "ready" not in plan["interfaces"]["child"]
    assert "allow" not in plan["skeletons"]["dut"]["declarations"]
    runtime.requests.clear()
    runner.run(task, resume=True)
    assert not runtime.requests


def _wired_control():
    producer = dict(signal="request_o", width=1, source_refs=["S13"], fields={},
                    symbols={"SRST_ASSERT": "1'b1", "SRST_CLEAR": "1'b0"},
                    polarity="active-high level", handshake="hold until cleared")
    consumer = dict(producer, signal="cancel_i", symbols={}, source_refs=["S157"],
                    polarity="unknown; the supplied behavioral sources do not define assertion polarity",
                    handshake="unknown")
    headers = {"dat": "module dat(input cancel_i);", "dma": "module dma(input reset_i);",
               "host": "module host(output request_o);", "top": "module top();"}
    modules = [dict(name=m, responsibility_ids=[m], requirement_refs=[], children=[]) for m in headers]
    modules[-1]["children"] = ["host", "dat", "dma"]
    frames = {m: dict(header=h, declarations="", blocks=[]) for m, h in headers.items()}
    frames["top"].update(declarations="wire software_reset_request;", blocks=[
        dict(instance_stub=f"{m} u_{m}(.{pin}(software_reset_request));")
        for m, pin in [("host", "request_o"), ("dat", "cancel_i"), ("dma", "reset_i")]])
    info = {m: dict(paths=[], protocols=[]) for m in headers}
    info["host"]["protocols"].append(producer)
    info["dat"]["protocols"].append(consumer)
    return dict(decision={"selected": {"modules": modules}}, skeletons=frames, units=[], edges=[],
                interfaces={m: h + " endmodule" for m, h in headers.items()}, interface_evidence=info)


def test_compiler_recovers_missing_fanout_and_stage5_evidence(tmp_path):
    plan = _wired_control()
    records, checks = coordination.assess(plan, lambda children, _: dict(interfaces=children, evidence_dir=tmp_path))
    assert not checks
    shared, = records
    assert shared["signal"] == "software_reset_request"
    assert shared["polarity"] == "active-high level"
    assert shared["source_refs"] == ["S13", "S157"]
    assert shared["binding"]["producer"]["instance"] == "u_host"
    assert len(shared["binding"]["consumers"]) == 2
    plan.update(shared_protocols=records, pending_checks=[])
    for module, name in (("host", "request_o"), ("dat", "cancel_i"), ("dma", "reset_i")):
        block = SimpleNamespace(reads=[name], writes=[], responsibility_ids=[])
        assert coordination.for_group(plan, module, [block]) == [shared]
        assert "SRST_ASSERT" in plan["skeletons"][module]["declarations"]
        if module != "host":
            assert list(coordination.inherited_controls(plan, module, records)) == [(name, ["S13"])]
        block.reads = ["unrelated"]
        assert not coordination.for_group(plan, module, [block])
    assert coordination.implementation_errors("if (cancel_i == 1'b1) a = 0;", records, module="dat")
    assert not coordination.implementation_errors("if (request_o == 1'b1) a = 0;", records, module="dat")
    reports = {m: {"observed": dict(complete=True, reads=[])} for m in plan["skeletons"]}
    reports["dma"]["observed"]["assignments"] = [dict(clock_events=["posedge reset_i"], targets=[])]
    finding, = coordination.recheck(plan, reports)
    assert (finding["kind"], finding["module"], finding["signal"]) == ("unobserved_consumer", "dat", "cancel_i")
    assert finding["version"] == shared["version"] and finding["status"] == "pending"


def test_route_reconciles_partial_edge_without_copying_its_clock_to_other_sinks():
    plan = _wired_control()
    plan["edges"] = [dict(producer="host", consumer="dat", signal="reset_intent", source_refs=["S1"],
                          semantics=dict(producer_port="request_o", consumer_port="cancel_i",
                                         destination_clock="dat_clk", polarity="unknown"))]
    pins = [("top", "host", "h", "request_o", "output", "n"),
            ("top", "dat", "d", "cancel_i", "input", "n"),
            ("top", "dma", "m", "reset_i", "input", "n")]
    records, issues = coordination.protocols(plan, pins)
    row, = records
    assert not issues and row["modules"] == ["dat", "dma", "host"]
    assert "destination_clock" not in row and row["edge_contracts"][0]["destination_clock"] == "dat_clk"
    assert row["polarity"] == "active-high level" and "S1" in row["source_refs"]
    plan["interface_evidence"]["dat"]["protocols"][0]["polarity"] = "active_low"
    _, issues = coordination.protocols(plan, pins)
    assert [(i["field"], i["status"]) for i in issues] == [("polarity", "conflict")]


@pytest.mark.parametrize("other", [
    ("another_top", "dma", "m", "reset_i", "input", "n"),
    ("top", "dma", "m", "reset_i", "input", "separate"),
    ("top", "dma", "m", "reset_i", "output", "n"),
    ("top", "dat", "d2", "cancel_i", "input", "separate"),
])
def test_no_inference_across_scopes_nets_or_ambiguous_bindings(other):
    plan = _wired_control()
    pins = [("top", "host", "h", "request_o", "output", "n"), other]
    if other[4] == "output" or other[1] == "dat":
        pins.append(("top", "dat", "d", "cancel_i", "input", "n"))
    rows, issues = coordination.protocols(plan, pins)
    assert all(len(r["modules"]) == 1 for r in rows)
    if len(pins) == 3:
        assert issues[0]["kind"] == "ambiguous_binding"
    else:
        assert not issues


def test_expression_does_not_propagate_polarity(tmp_path):
    plan = _wired_control()
    plan["skeletons"]["top"]["blocks"][1]["instance_stub"] = "dat u_dat(.cancel_i(~software_reset_request));"
    records, _ = coordination.assess(plan, lambda children, _: dict(interfaces=children, evidence_dir=tmp_path))
    local, = coordination.local_definitions("dat", records)
    assert local["modules"] == ["dat"] and "symbols" not in local
    assert "SRST_ASSERT" not in plan["skeletons"]["dat"]["declarations"]


def test_identical_pin_names_are_scoped_to_their_parent_net():
    plan = _wired_control()
    for m in ("host", "dat"):
        plan["interface_evidence"][m]["protocols"][0]["signal"] = "reset"
    pins = [("top", "host", "h", "reset", "output", "a"),
            ("top", "dat", "d", "reset", "input", "b")]
    rows, _ = coordination.protocols(plan, pins)
    assert len(rows) == 2 and all(len(r["modules"]) == 1 for r in rows)
    pins[1] = ("top", "dat", "d", "reset", "input", "a")
    rows, issues = coordination.protocols(plan, pins)
    assert not issues and len(rows) == 1 and rows[0]["polarity"] == "active-high level"


def test_explicit_edge_can_use_a_logical_name_for_renamed_ports():
    plan = _wired_control()
    plan["edges"] = [dict(producer="host", consumer="dat", signal="abort", source_refs=["S1"],
                          semantics=dict(producer_port="request_o", consumer_port="cancel_i"))]
    plan["interface_evidence"]["host"]["protocols"][0]["signal"] = "abort"
    pins = [("top", "host", "h", "request_o", "output", "wire_n"),
            ("top", "dat", "d", "cancel_i", "input", "wire_n")]
    rows, issues = coordination.protocols(plan, pins)
    row, = rows
    assert not issues and row["signal"] == "abort" and row["polarity"] == "active-high level"
    assert coordination.protocol_names(row, "dat") == {"cancel_i"}


def test_internal_routes_need_declaration_and_actual_endpoints():
    signals = ["data", "tick", "missing", "unused", "external"]
    blocks = [dict(responsibility_ids=["U1"], writes=signals),
              dict(responsibility_ids=["U2"], reads=["data", "missing", "external"], clock_events=["posedge tick"])]
    leaf = dict(header="module leaf(input x, output y);", declarations="wire data, tick, unused, external;",
                blocks=blocks)
    plan = dict(decision={"selected": {"modules": [
        dict(name="leaf", responsibility_ids=["U1", "U2"]), dict(name="peer", responsibility_ids=["U3"])]}},
        edges=[dict(producer="U1", consumer="U3" if signal == "external" else "U2", signal=signal)
               for signal in signals])
    assert coordination._internal_routes(plan, "leaf", leaf) == {"data", "tick"}


def test_neighbor_source_is_specific_to_protocol_signal():
    context = dict(responsibilities=[], sources={}, protocol_sources={"valid": ["S2"]})
    protocol = dict(signal="valid", source_refs=["S2"], symbols={})
    info = dict(paths=[], protocols=[protocol])
    assert not coordination.path_errors(info, context)
    protocol["signal"] = "other"
    assert coordination.path_errors(info, context)


def test_coverage_fix_survives_new_citation_diagnostics():
    from zerorepo.rtl_impl.module_planner.skeleton_metadata import candidate_rank
    first = ["Missing implementation coverage for responsibility U9, requirement R72"]
    second = [f"Invalid source IDs ['S{i}'] for signal" for i in range(24)]
    assert candidate_rank(second, True) < candidate_rank(first, True)


def test_protocol_label_cannot_emit_reserved_keyword():
    item = dict(signal="stall", width=1, symbols={"wait": "1"}, source_refs=["S2"])
    plan = dict(decision={"selected": {"modules": [dict(name="leaf", responsibility_ids=["U1"])]}},
                edges=[], interface_evidence={"leaf": {"protocols": [item]}})
    records, issues = coordination.protocols(plan)
    assert not issues
    assert coordination.constants("leaf", records) == (["localparam [0:0] KG_stall_wait = 1'd1;"], [])


def test_failed_joint_revision_recovers_compiled_repository_for_verification(tmp_path, monkeypatch):
    from zerorepo.rtl_impl.module_planner.repair_trace import trace_bundle
    from test_rtl_workflow import DUT_HEADER

    runner, runtime, task = setup_case(tmp_path, "never")
    monkeypatch.setenv("ZEROREPO_RTL_REPO_REPAIR", "1")
    original = runtime.invoke
    repairs = []

    def invoke(request, *args, **kwargs):
        if request.operation != "repository_recovery":
            return original(request, *args, **kwargs)
        repairs.append(request)
        assert request.context["conflicts"]
        if len(repairs) == 1:
            return NativeResult(outputs={
                "output/child.v": "module child(input captured, output y); assign y = ~captured; endmodule",
                "output/dut.v": DUT_HEADER + " child u(.bogus(a),.y(y)); endmodule"})
        assert request.context["diagnostics"] and "output/child.v" in request.context["previous_candidate"]
        return NativeResult(outputs={
            "output/dut.v": DUT_HEADER + " child u(.captured(a),.y(y)); endmodule"})

    runtime.invoke = invoke
    result = runner.run(task, end_stage="stage6", run_system_debug=False)
    assert result.module_order == ["child", "dut"]
    assert not ready_snapshot(runner.root)
    seed = ready_snapshot(runner.root, allow_degraded=True)
    assert (seed / "child.v").is_file() and ".captured(a)" in (seed / "dut.v").read_text()
    handoff = read(runner.root / "generate/metadata/assembly_handoff.json")
    trace = trace_bundle(runner.root, handoff, {}, {"contract_preservation": True})
    assert trace["joint_interfaces"] and trace["recovery"]["source"] == "repository_recovery"
    runner.run(task, resume=True, end_stage="stage6", run_system_debug=False)
    assert len(repairs) == 2
