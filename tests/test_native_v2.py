import json

import pytest
from test_rtl_workflow import FakeRepoRTL, FakeRTL, make_workflow, DUT_HEADER
from zerorepo.rtl_impl.module_planner import adaptive
from zerorepo.rtl_impl.module_planner.workflow import NativePlannerRunner, ready_snapshot
from zerorepo.rtl_impl.module_planner.schemas.workflow import NativeResult, WorkflowSettings
from zerorepo.rtl_impl.module_planner.utils.compact_planning import fingerprint
from zerorepo.experiments.native_comparison import schedule_rows


class Repo(FakeRepoRTL):
    def invoke(self, task, attempt, timeout):
        if task.operation == "initial_architecture":
            result = super().invoke(task.model_copy(update={"operation":"stage2"}), attempt, timeout)
            output = task.outputs[0]
            result.outputs[output] = json.dumps({"candidates":json.loads(result.outputs[output])["candidates"][1:]})
            return result
        if task.operation == "stage3_boundary/child":
            return NativeResult(outputs={task.outputs[0]:json.dumps({"header":"module child(input captured, output y);"})})
        if task.operation == "stage5" and task.context["module_id"] == "child":
            self.calls.append(task)
            assert task.context["granularity"] == "whole_module"
            return NativeResult(outputs={task.outputs[0]:"wire private_bit = captured; assign y = ~private_bit;\n"})
        if task.operation == "direct":
            self.calls.append(task)
            assert not ({"ownership", "graph_context", "plan"} & task.context.keys())
            return NativeResult(outputs={task.outputs[0]:DUT_HEADER + "\nassign y = a;\nendmodule\n"})
        return super().invoke(task, attempt, timeout)


@pytest.mark.parametrize("method", ["direct", "adaptive_v2"])
def test_new_pipeline(tmp_path, method):
    _, runtime, task = make_workflow(tmp_path, flow="repo", runtime=Repo())
    r = NativePlannerRunner(output_root=tmp_path/"v2", runtime=runtime, settings={"method":method})
    r.run(task, end_stage="stage6", run_system_debug=False)
    candidate = ready_snapshot(r.root)
    assert (candidate/"dut.v").exists()
    if method == "direct":
        assert len(runtime.calls) == 1
    else:
        assert "private_bit" in (candidate/"child.v").read_text()
        assert "child u_result" in (candidate/"dut.v").read_text()
        assert not any(c.operation == "stage2/review" for c in runtime.calls)
        assert not any("output/result/fragment.v" in c.outputs for c in runtime.calls)
    runtime.calls.clear()
    r.run(task, resume=True, end_stage="stage6", run_system_debug=False)
    assert not runtime.calls


def test_budget():
    cfg = WorkflowSettings()
    used = [{"outputs_written":1, "elapsed":1800}]
    assert adaptive.next_budget(used,cfg,1800) == 600
    assert adaptive.next_budget(used*3,cfg,1800) == 0
    empty = {"outputs_written":0, "reason":"timeout"}
    assert adaptive.next_budget([empty],cfg,1800) == 900
    assert adaptive.next_budget([empty,dict(empty,recovery=True)],cfg,1800) == 0


def test_schedule():
    rows = list(schedule_rows(["a","b"],1))
    assert len(set(rows)) == 6 and rows[0][1] != rows[1][1]


def test_best_not_latest(tmp_path):
    conflicts = ["Fragment drives another block shared signal: sel"]
    unverified = ["insufficient independent evidence"]
    errors = {fingerprint(k):v for k,v in zip("abc",[conflicts+unverified,unverified,conflicts+unverified])}
    result = adaptive.archive(tmp_path,"dma","fsm","binding",[(k,k) for k in "cba"],errors)
    assert result["candidate"] == "b"
    assert result["previously_fixed_issues"] == conflicts
    assert result["diagnostics"][0]["classification"] == "evidence_missing"


def test_whole_sequential(tmp_path):
    class Whole(FakeRTL):
        def invoke(self, task, attempt, timeout):
            if task.operation == "stage5":
                return NativeResult(outputs={task.outputs[0]:"reg q; always @(posedge clk) if(en) q<=a; assign y=q;"})
            return super().invoke(task, attempt, timeout)
    _, runtime, task = make_workflow(tmp_path, runtime=Whole())
    r = NativePlannerRunner(output_root=tmp_path/"v2", runtime=runtime, settings={"method":"adaptive_v2"})
    r.run(task, end_stage="stage6", run_system_debug=False)
    assert ready_snapshot(r.root)


@pytest.mark.parametrize("fallback", [False, True])
def test_realbench_adaptive_generation_repair_and_resume(tmp_path, fallback):
    from zerorepo.experiments.config import module_config
    from zerorepo.rtl_impl.module_planner.repair_trace import trace_bundle, check_patch

    class Module(FakeRTL):
        def invoke(self, task, attempt, timeout):
            if task.operation == "stage5":
                self.calls.append(task)
                assert task.context["granularity"] == "whole_module"
                return NativeResult(outputs={task.outputs[0]: "reg q; always @(posedge clk) if(en) q<=a; assign y=q;"})
            return super().invoke(task, attempt, timeout)

    _, runtime, task = make_workflow(tmp_path, runtime=Module(invalid="coverage" if fallback else None))
    task["module_task_context"]["benchmark"] = "realbench"
    settings = module_config({})["rtl_module_planner"]
    runner = NativePlannerRunner(output_root=tmp_path/"v2", runtime=runtime, settings=settings)
    runner.run(task, end_stage="stage6", run_system_debug=False)
    seed = ready_snapshot(runner.root, allow_degraded=True)
    assert (seed/"dut.v").read_text().startswith(DUT_HEADER)
    assert not any("architecture" in c.operation or c.operation.startswith("stage2") for c in runtime.calls)
    handoff = json.loads((runner.root/"generate/metadata/assembly_handoff.json").read_text())
    assert handoff["status"] == ("degraded" if fallback else "ready")
    policy = json.loads((runner.state/"policy.json").read_text())
    assert policy["method"] == "adaptive_v2" and policy["independent_probes"]
    evidence = {"message": "Hint: Output 'y' has 1 mismatches. First at time 5", "first_failure_time": 5}
    trace = trace_bundle(runner.root, handoff, evidence, policy["repair"])
    assert trace["initial_failure_time"] == 5
    if not fallback:
        assert trace["initial_suspects"][0]["block"] == adaptive.WHOLE
    candidate = tmp_path/"candidate"
    candidate.mkdir()
    rtl = (seed/"dut.v").read_text()
    (candidate/"dut.v").write_text(rtl.replace("endmodule", "assign y=a; endmodule") if fallback else rtl.replace("y=q", "y=~q"))
    assert not check_patch(seed, candidate, trace)["issues"]
    (candidate/"dut.v").write_text(rtl.replace("output y", "output z"))
    assert any("interface" in message for message in check_patch(seed, candidate, trace)["issues"])
    runtime.calls.clear()
    runner.run(task, resume=True, end_stage="stage6", run_system_debug=False)
    assert not runtime.calls


def test_patch_gate(tmp_path):
    from zerorepo.rtl_impl.module_planner.repair_trace import check_patch
    src, dst = tmp_path/"before", tmp_path/"candidate"
    src.mkdir()
    dst.mkdir()
    trace = {"regions": {"dut/reg":{"writes":["q"]}}}
    original = "module dut(input clk,input d,output reg q); always @(posedge clk) q<=d; endmodule"
    (src/"dut.v").write_text(original)
    for new, issue in [
        (original.replace("q<=d","q<=~d"), ""),
        (original.replace("posedge", "negedge"), "Clock/reset"),
        (original.replace("endmodule", "always @(posedge clk) q<=~d; endmodule"), "Multiple drivers"),
        (original.replace("input clk", "input clk, input b"), "interface")]:
        (dst/"dut.v").write_text(new)
        issues = check_patch(src,dst,trace)["issues"]
        assert any(issue in row for row in issues) if issue else not issues


@pytest.mark.parametrize("status,expected", [("pass","pass"),("pending","verification_pending"),("fail","fail")])
def test_probe_isolation(tmp_path, monkeypatch, status, expected):
    from zerorepo.experiments import native_probes, verification
    from zerorepo.experiments.common import tree_fingerprint
    candidate = tmp_path / "rtl"
    candidate.mkdir()
    (candidate/"dut.v").write_text("module dut; endmodule")
    result = {"status":"pass", "passed":True, "source_fingerprint":tree_fingerprint(candidate)}
    calls = []
    def probe(*args, **kwargs):
        calls.append(args)
        return status, "observed"
    monkeypatch.setattr(native_probes,"_probe",probe)
    verification._required_workflow_checks(result, {"independent_probes":True,"native_assembly_handoff":"missing"}, candidate,tmp_path)
    assert not calls and result["status"] == "pass"
    native_probes.evaluate("e203_ifu",candidate,tmp_path,"",result)
    assert len(calls)==1 and result["status"]==expected and result["benchmark_status"]=="pass"
    (candidate/"dut.v").write_text("modified")
    with pytest.raises(ValueError):
        native_probes.evaluate("e203_ifu",candidate,tmp_path,"",dict(result,status="pass"))


def test_templates_do_not_guess_expressions():
    from types import SimpleNamespace
    b = SimpleNamespace(kind="combinational", writes=["y"], reads=["a","b"], clock_events=[], goal="y = a + b")
    assert not adaptive.deterministic(b)
    b.goal="y = a;"
    assert adaptive.deterministic(b) == "assign y = a;\n"


def test_read_revision_reuses_rtl_and_preserves_writers(tmp_path):
    from zerorepo.rtl_impl.module_planner.repair_trace import trace_bundle

    class IncompleteRead(FakeRTL):
        def invoke(self, task, attempt, timeout):
            if task.operation.startswith("revise/"):
                self.calls.append(task)
                verdict = dict(classification="planning_error", quote="rising clock edge while enabled",
                               reason="The capture must read en", source_refs=["S1"], changes={"reads":["a","en"]})
                return NativeResult(outputs={task.outputs[0]:json.dumps(verdict)})
            result = super().invoke(task, attempt, timeout)
            if task.operation == "stage3/dut":
                row = json.loads(result.outputs[task.outputs[0]])
                row["blocks"][0]["reads"] = ["a"]
                row["obligations"][0]["phase"] = "fragment"
                result.outputs[task.outputs[0]] = json.dumps(row)
            return result
    _, runtime, task = make_workflow(tmp_path,runtime=IncompleteRead())
    runner = NativePlannerRunner(output_root=tmp_path/"case2",runtime=runtime,
                                 settings={"method":"adaptive_v2","generation":{"granularity":"fixed"}})
    runner.run(task,end_stage="stage6",run_system_debug=False)
    assert len([t for t in runtime.calls if t.operation.startswith("revise/")])==1
    assert len([t for t in runtime.calls if t.operation=="stage5"])==1
    handoff = json.loads((runner.root / "generate/metadata/assembly_handoff.json").read_text())
    trace = trace_bundle(runner.root, handoff, {"message":"Output 'y' has 1 mismatches. First at time 42"},
                         {"contract_preservation":True})
    assert trace["initial_failure_time"]==42
    assert trace["regions"]["dut/save"]["writes"]==["captured"]
    assert {s["block"] for s in trace["initial_suspects"]} >= {"save","result"}
    assert handoff["pending_verification_obligations"][0]["check_id"]=="capture_hold"


def test_architecture_review_trigger(tmp_path):
    class RiskyRepo(Repo):
        def invoke(self, task, attempt, timeout):
            if task.operation=="initial_architecture":
                row = FakeRepoRTL.invoke(self, task.model_copy(update={"operation":"stage2"}), attempt,timeout)
                key=task.outputs[0]
                row.outputs[key]=json.dumps({"candidates":json.loads(row.outputs[key])["candidates"][:1]})
                return row
            return super().invoke(task,attempt,timeout)
    _, runtime, task = make_workflow(tmp_path,flow="repo",runtime=RiskyRepo())
    runner = NativePlannerRunner(output_root=tmp_path/"case2", runtime=runtime,settings={"method":"adaptive_v2"})
    runner.run(task,end_stage="stage4")
    assert any(t.operation.startswith("stage2/review") for t in runtime.calls)
    assert json.loads((runner.root/"plan/stage2/initial.json").read_text())["risks"]


def test_partial_group_gets_singleton_recovery(tmp_path):
    class Partial(FakeRTL):
        def invoke(self, task, attempt, timeout):
            if task.operation=="stage5" and len(task.outputs)==1:
                assert task.outputs==("output/save/fragment.v",)
                assert timeout==900
            return super().invoke(task,attempt,timeout)
    _, runtime, task = make_workflow(tmp_path,runtime=Partial(partial=True))
    runner = NativePlannerRunner(output_root=tmp_path/"case2",runtime=runtime,
                                 settings={"method":"adaptive_v2","generation":{"granularity":"fixed"}})
    runner.run(task,end_stage="stage6",run_system_debug=False)
    assert len([t for t in runtime.calls if t.operation=="stage5"])==2
    assert ready_snapshot(runner.root)


def test_stage3_recovers_default_configuration_only_with_active_evidence(tmp_path):
    from types import SimpleNamespace
    from zerorepo.rtl_impl.module_planner import skeleton_metadata as meta
    from zerorepo.rtl_impl.module_planner.utils.compiler_check import active_header_definitions
    (tmp_path / "cfg.vh").write_text(
        "`define BUS_CLK\n`ifdef BUS_CLK\n`define STEP 4\n`else\n`define STEP 8\n`endif\n")
    macros = active_header_definitions(["cfg.vh"], include_dirs=[str(tmp_path)], public_headers=["cfg.vh"])
    req = SimpleNamespace(id="R_cfg", source_refs=["S4"])
    owner = SimpleNamespace(id="clock_select", goal="Select BUS_CLK by default", requirement_refs=["R_clock"])
    defaults = meta.configuration_defaults("The benchmark configuration defaults are: BUS_CLK, STEP=4.")
    assert defaults == {"BUS_CLK": None, "STEP": "4"}
    assert not meta.configuration_defaults("Configuration defaults: BUS_CLK, STEP=4. Hold request until ACK.")
    assert meta.configuration_evidence(req, defaults, {"STEP":"4"}, [owner]) is None
    assert meta.configuration_evidence(req, defaults, dict(macros, STEP="8"), [owner]) is None
    assert owner.requirement_refs == ["R_clock"]
    proof = meta.configuration_evidence(req, defaults, macros, [owner])
    assert proof["definitions"]["STEP"] == "4" and proof["behavior"] == "unverified"
    assert owner.requirement_refs == ["R_clock", "R_cfg"]


def test_stage3_functional_evidence_is_derived_from_implementing_blocks(tmp_path):
    class ExtraWitness(Repo):
        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            if task.operation == "stage3/dut":
                key = task.outputs[0]
                row = json.loads(result.outputs[key])
                row["functional_block_ids"] = ["result", "save", "save"]
                result.outputs[key] = json.dumps(row)
            return result
    _, runtime, task = make_workflow(tmp_path, flow="repo",runtime=ExtraWitness())
    runner = NativePlannerRunner(output_root=tmp_path/"v2", runtime=runtime, settings={"method":"adaptive_v2"})
    runner.run(task, end_stage="stage4")
    accepted = json.loads((runner.state/"planning/stage3/dut/accepted.json").read_text())
    assert accepted["metadata"]["functional_block_ids"]["derived"] == ["save"]
    assert accepted["data"]["output/module_skeleton.json"]["functional_block_ids"] == ["save"]
    assert len([c for c in runtime.calls if c.operation == "stage3/dut"]) == 1


def test_stage3_timeout_keeps_best_candidate_and_repairs_only_references(tmp_path):
    class BrokenRefs(FakeRTL):
        def invoke(self, task, attempt, timeout):
            if task.operation != "stage3/dut":
                return super().invoke(task, attempt, timeout)
            calls = sum(t.operation==task.operation for t in self.calls)
            key = task.outputs[0]
            if calls == 0:
                result = super().invoke(task, attempt, timeout)
                data = json.loads(result.outputs[key])
                data["blocks"][0]["requirement_refs"] = []
                result.outputs[key] = json.dumps(data)
                return result
            self.calls.append(task)
            ctx = task.context
            assert "responsibility U1, requirement R1" in ctx["diagnostics"][0]
            assert json.loads(ctx["previous_candidate"][key])["blocks"][0]["id"] == "save"
            path = ["blocks",0,"requirement_refs"]
            assert list(ctx["repair_scope"][0]) == path
            if calls == 1:
                return NativeResult(outputs={}, reason="timeout")
            return NativeResult(outputs={key:json.dumps({"replacements":[{"path":path,"value":["R1"]}]})})
    _, runtime, task = make_workflow(tmp_path,runtime=BrokenRefs())
    runner = NativePlannerRunner(output_root=tmp_path/"v2",runtime=runtime,
                                 settings={"method":"adaptive_v2","generation":{"granularity":"fixed"}})
    runner.run(task,end_stage="stage4")
    saved = json.loads((runner.root/"plan/stage3/modules/dut/skeleton.json").read_text())
    assert saved["blocks"][0]["requirement_refs"] == ["R1"]
    assert len([c for c in runtime.calls if c.operation=="stage3/dut"]) == 3


def test_stage3_patch_cannot_change_writes():
    from zerorepo.rtl_impl.module_planner.skeleton_metadata import apply_patch
    original = {"blocks":[{"id":"save","writes":["q"],"requirement_refs":[]}]}
    scope = [("blocks",0,"requirement_refs")]
    with pytest.raises(ValueError,match="out-of-scope"):
        apply_patch(original,{"replacements":[{"path":["blocks",0,"writes"],"value":["d"]}]},scope)
    patch = {"blocks":[{"id":"save","writes":["d"],"requirement_refs":["R1"]}]}
    result = apply_patch(original,patch,scope)
    assert result["blocks"][0]["writes"] == ["q"] and result["blocks"][0]["requirement_refs"] == ["R1"]


def test_recover_incomplete_repo_uses_original_attempt_and_budget(tmp_path):
    from zerorepo.experiments.common import atomic_json, read_json, tree_fingerprint
    from zerorepo.experiments.continuation import continuation_plan, queue_continuation
    root = tmp_path / "attempt"
    work = root / "workspace"
    public = root / "input/rtl_dataset/dut"
    public.mkdir(parents=True)
    (public/"spec.md").write_text("public")
    descriptor = tmp_path / "descriptor.json"
    atomic_json(descriptor, {"input_fingerprint": tree_fingerprint(public)})
    atomic_json(work/"plan/state/planning_version.json", {"run_id":"run"})
    atomic_json(work/"generate/metadata/assembly_handoff.json", {"status":"incomplete"})
    atomic_json(work/"plan/stage4/planning_gate_report.json",
                {"status":"incomplete","failed_stage":"stage3/dut",
                 "issues":["stage3/dut did not pass after bounded attempts: missing coverage"]})
    state = dict(run_id="sample", task="dut", agent="zerorepo", model="test", repeat=1, attempt=1,
                 planner_runtime="codex", native_method="adaptive_v2", started_at=1, ended_at=12,
                 duration_seconds=11, execution_status="error", evaluation_status="generation_incomplete",
                 reason="failed gate", directory=str(root))
    path = root/"experiment.json"
    atomic_json(path,state)
    manifest = dict(planner_runtime="codex", rtl_flow="repo", benchmark="rtl_dataset",
                    runs=[dict(run_id="sample",task_descriptor=str(descriptor))])
    cfg = {"rtl_debug":{"enabled":True}}
    assert not continuation_plan(tmp_path,manifest,[state],cfg)
    assert not continuation_plan(tmp_path,manifest,[dict(state,native_method="native_v1")],cfg,recover_native=True)
    ordinary = dict(state, evaluation_status="not_run")
    ordinary.pop("native_method")
    config = dict(cfg, rtl_module_planner={"method":"adaptive_v2"})
    assert not continuation_plan(tmp_path,manifest,[ordinary],config,recover_native=True)
    atomic_json(work/"plan/state/native/policy.json", {"method":"adaptive_v2","runtime":"codex"})
    resumed = continuation_plan(tmp_path,manifest,[ordinary],config,["sample"],recover_native=True)
    assert resumed[0]["native_recovery"] and resumed[0]["directory"] == str(root)
    gate_file = work/"plan/stage4/planning_gate_report.json"
    original_gate = read_json(gate_file)
    atomic_json(gate_file, dict(status="incomplete", interface_status="revising", parent="abc",
                                issues=["An internal interface revision cannot change the public top header"]))
    assert not continuation_plan(tmp_path, manifest, [ordinary], config, recover_native=True)
    atomic_json(work/"plan/state/native/interface_revision.json", dict(status="pending", request={"parent":"abc"}))
    assert continuation_plan(tmp_path, manifest, [ordinary], config, recover_native=True)[0]["native_recovery"]
    handoff_file = work/"generate/metadata/assembly_handoff.json"
    atomic_json(gate_file, dict(status="incomplete", interface_status="conflict"))
    assert not continuation_plan(tmp_path, manifest, [ordinary], config, recover_native=True)
    atomic_json(handoff_file, dict(status="incomplete", unresolved=[
        "Interface conflicts remain after bounded revision. Repository recovery exhausted: Missing output/dut.v"]))
    assert continuation_plan(tmp_path, manifest, [ordinary], config, recover_native=True)[0]["native_recovery"]
    atomic_json(handoff_file, dict(status="incomplete"))
    atomic_json(gate_file, original_gate)
    plan = continuation_plan(tmp_path,manifest,[state],cfg,["sample"],recover_native=True)
    assert plan[0]["started"] and plan[0]["native_recovery"]
    queue_continuation(tmp_path,[state],plan,recover_native=True)
    current = read_json(path)
    assert current["elapsed_before_resume"] == 11 and current["attempt"]==1
    assert current["execution_status"]=="queued" and current["evaluation_status"]=="not_run"
    assert current["native_recovery_history"][0]["reason"] == "failed gate"
    with pytest.raises(ValueError,match="same stopped"):
        queue_continuation(tmp_path,[state],plan,recover_native=True)
