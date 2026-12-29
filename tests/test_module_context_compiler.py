from zerorepo.rtl_impl.module_planner.context_compiler import compile_module_context, context_gate


def test_native_runner_can_use_atomic_module_generation(tmp_path):
    from test_rtl_workflow import FakeRTL, make_workflow, DUT_HEADER
    from zerorepo.rtl_impl.module_planner.schemas.workflow import NativeResult
    from zerorepo.rtl_impl.module_planner.workflow import NativePlannerRunner, ready_snapshot

    class Atomic(FakeRTL):
        def invoke(self, task, attempt, timeout):
            if task.operation == "module_generation":
                self.calls.append(task)
                return NativeResult(outputs={task.outputs[0]: (
                    DUT_HEADER + "\nreg captured;\nalways @(posedge clk or posedge rst) "
                    "if (rst) captured <= 1'b0; else if (en) captured <= a;\nassign y = captured;\nendmodule\n"
                )})
            return super().invoke(task, attempt, timeout)

    _, runtime, task = make_workflow(tmp_path, runtime=Atomic())
    runner = NativePlannerRunner(
        output_root=tmp_path / "atomic", runtime=runtime,
        settings={"method": "module_context_v1", "generation": {"granularity": "module"}},
    )
    runner.run(task, end_stage="stage6", run_system_debug=False)
    snapshot = ready_snapshot(runner.root)
    assert (snapshot / "dut.v").exists()
    assert any(call.operation == "module_generation" for call in runtime.calls)
    assert not any(call.operation == "stage5" for call in runtime.calls)
    context = (runner.root / "plan/stage4/modules/dut/context_spec.json").read_text()
    assert '"schema_version": "rtl_module_context_v1"' in context
    authority = (runner.root / "plan/stage0/authority_facts.json").read_text()
    assert '"source_priority"' in authority and '"top_module": "dut"' in authority
    rollout = (runner.root / "plan/stage2/architecture_rollouts/selected.json").read_text()
    assert '"schema_version": "architecture_rollout_v1"' in rollout
    report = (runner.root / "generate/metadata/modules/dut/attempt_1.json").read_text()
    assert '"observed"' in report and 'observed_module_contract_v1' in report
    runtime.calls.clear()
    runner.run(task, resume=True, end_stage="stage6", run_system_debug=False)
    assert runtime.calls == []


def _context():
    skeleton = {
        "header": "module dut(input logic clk, input logic rst_n, output logic [3:0] q);",
        "declarations": "",
        "blocks": [{"id": "state", "required_writes": ["q"]}],
        "obligations": [{
            "id": "hold_on_stall", "source_refs": ["spec:12"],
            "roles": {"state": "consumer"}, "behavior": "hold q while stall",
            "assumptions": [], "phase": "verification", "check_id": "temporal_hold",
        }],
    }
    plan = {"decision": {"selected": {"modules": [{
        "name": "dut", "goal": "control state", "requirement_refs": ["r1"],
    }]}}}
    return compile_module_context(
        module="dut", plan=plan, skeleton=skeleton, interfaces={},
        requirements=[{"id": "r1", "text": "drive q", "source_refs": ["spec:1"]}],
        graph_context=[{"identity": "fact-1", "kind": "protocol", "value": "stall"}],
        max_items=8,
    )


def test_context_routes_mandatory_facts_before_kg_facts():
    context = _context()
    assert context_gate(context)["status"] == "pass"
    assert context["context_items"][0]["priority"] == "mandatory"
    assert context["temporal_rules"][0]["sample_at"] == "unknown"
    assert context["routing"]["selected_count"] <= 8


def test_context_gate_rejects_authority_header_mismatch():
    context = _context()
    context["authority"]["header"] = context["authority"]["header"].replace("module dut", "module other")
    report = context_gate(context)
    assert report["status"] == "fail"
    assert any("Authority header" in issue for issue in report["issues"])


def test_context_compiler_normalizes_legacy_string_connections_and_facts():
    skeleton = {
        "header": "module leaf(input logic clk, output logic q);",
        "declarations": "",
        "blocks": [{"id": "state", "required_writes": ["q"]}],
        "obligations": [],
    }
    plan = {"decision": {"selected": {"modules": [{
        "name": "leaf", "goal": "control state", "requirement_refs": [],
        "connections": ["request enters on the rising edge", "response is held until ready"],
    }]}}}
    context = compile_module_context(
        module="leaf", plan=plan, skeleton=skeleton, interfaces={}, requirements=[],
        graph_context=["KG fact stored as a legacy string"], risks=["legacy risk"],
        evidence=["legacy evidence"], max_items=8,
    )
    values = [item["value"] for item in context["context_items"]]
    assert any(item.get("value") == "request enters on the rising edge" for item in values)
    assert any(item.get("value") == "KG fact stored as a legacy string" for item in values)
    assert context_gate(context)["status"] == "pending"

