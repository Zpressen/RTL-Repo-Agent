import pytest


def test_candidate_import_checks_path_and_size(tmp_path):
    from zerorepo.rtl_impl.module_planner.runtime import import_outputs

    output = tmp_path / "output"
    output.mkdir()
    (output / "good.v").write_text("assign y = a;")
    (output / "extra.v").touch()
    (output / "alias.v").symlink_to(output / "good.v")
    result, diagnostics = import_outputs(tmp_path, ("output/good.v", "output/alias.v", "output/missing.v"))
    assert result == {"output/good.v": "assign y = a;"}
    assert set(diagnostics) == {"output/alias.v", "output/missing.v", "output/extra.v"}
    with pytest.raises(ValueError, match="path"):
        import_outputs(tmp_path, ("output/../outside",))


def test_resume_refuses_legacy_case(tmp_path):
    from zerorepo.rtl_impl.planning_version import NATIVE_PLANNING_VERSION, require_case_version

    state = tmp_path / "plan/state"
    state.mkdir(parents=True)
    (state / "planning_version.json").write_text('{"version":"planning_compact_v3"}')
    with pytest.raises(ValueError):
        require_case_version(tmp_path, NATIVE_PLANNING_VERSION)


def test_configuration_is_opt_in_and_strict():
    from zerorepo.rtl_impl.module_planner.schemas.workflow import WorkflowSettings

    assert WorkflowSettings.from_config({}).runtime == "legacy"
    assert WorkflowSettings.from_config(None).runtime == "legacy"
    settings = WorkflowSettings.from_config({"runtime": "codex"})
    assert settings.native_runtime.max_fragments_per_dispatch == 8
    assert settings.include_spec_images
    assert not WorkflowSettings.from_config({"runtime": "codex", "include_spec_images": False}).include_spec_images
    with pytest.raises(ValueError):
        WorkflowSettings.from_config({"runtime": "codex", "native_runtime": {"max_active_tasks": 0}})


@pytest.mark.parametrize("initial_pass", [False, True])
@pytest.mark.parametrize("existing_evidence", [False, True])
@pytest.mark.parametrize("degraded", [False, True])
def test_native_module_repair_selects_final_candidate(tmp_path, initial_pass, existing_evidence, degraded):
    from zerorepo.experiments.common import atomic_json, tree_fingerprint
    from zerorepo.experiments.native_module_repair import prepare_final_source

    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "dut.v").write_text("module dut; endmodule\n")
    initial = tmp_path / ("verification/final/result" if existing_evidence else "verification/initial/result")
    verdict = {"status": "pass" if initial_pass else "fail", "source_fingerprint": tree_fingerprint(seed)}
    state = {"directory": str(tmp_path), "python": "python", "task_descriptor": "descriptor"}
    if degraded:
        atomic_json(tmp_path / "workspace/generate/metadata/assembly_handoff.json", {"status": "degraded"})
    if existing_evidence:
        atomic_json(initial / "evaluation.json", verdict)
        state["evaluation_file"] = str(initial / "evaluation.json")
    calls = []

    def execute(command, environment, prefix, timeout):
        calls.append(command[2])
        if command[2] == "_verify":
            assert command[-2:] == [str(seed), str(initial)]
            atomic_json(initial / "evaluation.json", verdict)
            return 0, ""
        repaired = tmp_path / "workspace/debug/repaired"
        repaired.mkdir(parents=True)
        (repaired / "dut.v").write_text("module dut; wire done; endmodule\n")
        atomic_json(tmp_path / "verification/native_repair.json", {
            "status": "fixed", "debug_trials": 2, "generated_dir": str(repaired),
            "rtl_fingerprint": tree_fingerprint(repaired), "initial_rtl_fingerprint": tree_fingerprint(seed),
        })
        return 0, ""

    args = (seed, state, tmp_path / "experiment.json", "script", {}, execute, lambda: None)
    final = prepare_final_source(*args)
    needs_repair = degraded or not initial_pass
    assert state["initial_evaluation_file"] == str(initial / "evaluation.json")
    assert state["max_repair_rounds"] == 15
    assert state["repair_rounds_used"] == (2 if needs_repair else 0)
    assert final == (tmp_path / "workspace/debug/repaired" if needs_repair else seed)
    expected = ([] if existing_evidence else ["_verify"]) + (["_native_module_repair"] if needs_repair else [])
    assert calls == expected
    assert prepare_final_source(*args) == final
    assert calls == expected


def test_native_module_budget_extension_runs_repair_again(tmp_path):
    from zerorepo.experiments.common import atomic_json, read_json, tree_fingerprint
    from zerorepo.experiments.native_module_repair import prepare_final_source

    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "dut.v").write_text("module dut; endmodule\n")
    fingerprint = tree_fingerprint(seed)
    initial = tmp_path / "verification/initial/result/evaluation.json"
    atomic_json(initial, {"status": "fail", "source_fingerprint": fingerprint})
    repaired = tmp_path / "workspace/debug/repaired"
    repaired.mkdir(parents=True)
    (repaired / "dut.v").write_text("module dut; wire done; endmodule\n")
    saved = tmp_path / "verification/native_repair.json"
    report = {"status": "fail", "debug_trials": 15, "generated_dir": str(repaired),
              "rtl_fingerprint": tree_fingerprint(repaired), "initial_rtl_fingerprint": fingerprint}
    atomic_json(saved, report)
    state = {"directory": str(tmp_path), "python": "python", "task_descriptor": "descriptor",
             "max_repair_rounds": 20, "native_repair_limit_override": 20}
    calls = []

    def execute(command, environment, prefix, timeout):
        calls.append(command[2])
        assert read_json(tmp_path / "experiment.json")["phase"] == "repair"
        atomic_json(saved, {**report, "status": "fixed", "debug_trials": 16, "max_repair_rounds": 20})
        return 0, ""

    args = (seed, state, tmp_path / "experiment.json", "script", {}, execute, lambda: None)
    assert prepare_final_source(*args) == repaired
    assert state["repair_rounds_used"] == 16
    assert prepare_final_source(*args) == repaired
    assert calls == ["_native_module_repair"]


class FakeRTL:
    def __init__(self, *, partial=False, invalid=None):
        self.calls = []
        self.partial = partial
        self.invalid = invalid

    def invoke(self, task, attempt, timeout):
        import json
        from zerorepo.rtl_impl.module_planner.schemas.workflow import NativeResult

        self.calls.append(task)
        if task.operation == "stage1":
            refs = ["S1"]
            units = [{"id": "U1", "behavior": "Capture a while en", "requirement_ids": ["R1"],
                      "source_refs": refs, "owned_state_ids": ["captured"]},
                     {"id": "U2", "behavior": "Drive y with captured state", "requirement_ids": ["R1"],
                      "source_refs": refs}]
            if self.invalid == "owners":
                units[1]["owned_state_ids"] = ["captured"]
            analysis = {"top_module": "dut", "requirements": [
                {"id": "R1", "text": "Capture input while enabled and otherwise hold", "source_refs": refs}
            ]}
            if self.invalid == "coverage":
                analysis["requirements"].append({"id": "R2", "text": "R2 has no implementing unit", "source_refs": refs})
            values = (analysis, units, [
                {"producer": "U1", "consumer": "U2", "kind": "strong", "signal": "captured", "source_refs": refs}
            ])
        elif task.operation == "stage3/dut":
            header = DUT_HEADER if self.invalid != "ports" else DUT_HEADER.replace("output y", "output typo")
            values = ({
                "header": header, "declarations": "reg captured;",
                "blocks": [
                    {"id": "save", "kind": "sequential", "goal": "Capture a", "reads": ["a", "en"], "writes": ["captured"],
                     "clock_events": ["posedge clk", "posedge rst"], "responsibility_ids": ["U1"],
                     "owned_state_ids": ["captured"], "requirement_refs": ["R1"], "obligation_ids": ["hold"]},
                    {"id": "result", "kind": "combinational", "goal": "Output", "reads": ["captured"], "writes": ["y"],
                     "depends_on": ["save"], "responsibility_ids": ["U2"], "requirement_refs": ["R1"],
                     "obligation_ids": ["hold"]},
                ],
                "obligations": [{"id": "hold", "source_refs": ["S1"], "roles": {"save": "sample", "result": "consume"},
                                 "behavior": "Hold captured data when en is low",
                                 "phase": "verification", "check_id": "capture_hold"}],
            },)
        elif task.operation == "stage5":
            by_file = {"output/save/fragment.v": "always @(posedge clk or posedge rst) "
                       "if (rst) captured <= 0; else if (en) captured <= a;\n",
                       "output/result/fragment.v": "assign y = captured;\n"}
            paths = task.outputs
            status = "exited"
            if self.partial and len(paths) == 2:
                paths = tuple(path for path in paths if "result" in path)
                status = "timeout"
            return NativeResult(outputs={path: by_file[path] for path in paths}, reason=status)
        else:
            raise AssertionError(task.operation)
        return NativeResult(outputs={path: json.dumps(value) for path, value in zip(task.outputs, values, strict=True)})


class FakeRepoRTL(FakeRTL):
    def invoke(self, task, attempt, timeout):
        import json
        from zerorepo.rtl_impl.module_planner.schemas.workflow import NativeResult

        if task.operation == "stage1":
            result = super().invoke(task, attempt, timeout)
            graph = "output/responsibility_graph.json"
            edges = json.loads(result.outputs[graph])
            edges[0]["split_condition"] = "The registered value is a combinational input to the child."
            result.outputs[graph] = json.dumps(edges)
            units_path = "output/responsibility_units.json"
            units = json.loads(result.outputs[units_path])
            units[1]["behavior"] = "Invert the captured bit to produce y."
            result.outputs[units_path] = json.dumps(units)
            return result

        self.calls.append(task)
        if task.operation in {"stage2", "stage2/2"}:
            whole = {"name": "dut", "goal": "Capture and invert", "requirement_refs": ["R1"],
                     "responsibility_ids": ["U1", "U2"]}
            parent = {**whole, "goal": "Capture", "children": ["child"], "responsibility_ids": ["U1"]}
            child = {"name": "child", "goal": "Invert the captured bit", "requirement_refs": ["R1"],
                     "responsibility_ids": ["U2"]}
            output = {"candidates": [
                {"architecture": {"modules": [whole]}, "functional_modules": {"dut": ["U1", "U2"]}},
                {"architecture": {"modules": [parent, child]}, "functional_modules": {"dut": ["U1"], "child": ["U2"]}},
            ]}
        elif task.operation.startswith("stage2/review"):
            candidates = [{"candidate_id": row["id"], "disposition": "acceptable", "reason": "Independent behavior",
                           "functional_modules": row["functional_modules"]} for row in task.context["candidates"]]
            output = {"candidates": candidates, "ranking": [row["candidate_id"] for row in candidates]}
        elif task.operation == "stage3/child":
            output = {"header": "module child(input captured, output y);", "functional_block_ids": ["invert"], "blocks": [
                {"id": "invert", "goal": "Invert captured to drive y", "kind": "combinational", "reads": ["captured"],
                 "writes": ["y"], "responsibility_ids": ["U2"], "requirement_refs": ["R1"]},
            ]}
        elif task.operation == "stage3/dut":
            header = DUT_HEADER if self.invalid != "ports" else DUT_HEADER.replace("output y", "output typo")
            output = {"header": header, "declarations": "reg captured;", "functional_block_ids": ["save"], "blocks": [
                {"id": "save", "goal": "Capture a", "kind": "sequential", "reads": ["a", "en"], "writes": ["captured"],
                 "clock_events": ["posedge clk", "posedge rst"], "responsibility_ids": ["U1"],
                 "owned_state_ids": ["captured"], "requirement_refs": ["R1"]},
                {"id": "result", "goal": "Connect the child inverter", "kind": "instance", "reads": ["captured"],
                 "writes": ["y"], "responsibility_ids": ["U1"], "requirement_refs": ["R1"],
                 "instance_stub": "child u_result (.captured(captured), .y(y));"},
            ]}
        elif task.operation == "stage5":
            fragments = {"output/invert/fragment.v": "assign y = ~captured;\n",
                         "output/save/fragment.v": "always @(posedge clk or posedge rst) "
                         "if (rst) captured <= 0; else if (en) captured <= a;\n",
                         "output/result/fragment.v": "child u_result (.captured(captured), .y(y));\n"}
            return NativeResult(outputs={path: fragments[path] for path in task.outputs})
        else:
            raise AssertionError(task.operation)
        return NativeResult(outputs={task.outputs[0]: json.dumps(output)})


def test_native_resume_releases_legacy_connection_attempt_without_resetting_time(tmp_path):
    from zerorepo.rtl_impl.module_planner.utils.artifact_store import atomic_write_json

    runner, _, _ = make_workflow(tmp_path, flow="module", max_attempts_per_task=1)
    folder = runner.state / "attempts" / "previous"
    key = "stage3/dut"
    record = {"keys": [key], "status": "ended", "reason": "environment", "elapsed": 12,
              "outputs_written": 0}
    atomic_write_json(folder / "attempt.json", record)
    atomic_write_json(folder / "result.json", {"diagnostics": {
        "runtime": "Codex model connection failed: upstream_unavailable (HTTP None)"}})
    assert runner._remaining(key) == runner.settings.task_timeout_seconds - 12
    atomic_write_json(folder / "attempt.json", {**record, "outputs_written": 1})
    assert runner._remaining(key) == 0
    atomic_write_json(folder / "attempt.json", {**record, "connection_failure": {"kind": "upstream_auth_failed"}})
    assert runner._remaining(key) == 0


def test_planning_checks_allow_two_extra_dispatches(tmp_path):
    import json

    class FixOnLastRound(FakeRTL):
        def invoke(self, task, attempt, timeout):
            if task.operation == "stage3/dut":
                self.invalid = "ports" if sum(call.operation == task.operation for call in self.calls) < 2 else None
            return super().invoke(task, attempt, timeout)

    runner, runtime, task = make_workflow(tmp_path, flow="module", runtime=FixOnLastRound(), max_attempts_per_task=1)
    assert runner.run(task)["dut"].block_ids == ["save", "result"]
    attempts = [json.loads(p.read_text()) for p in runner.state.glob("attempts/*/attempt.json")]
    assert sum(a.get("check_repair", False) for a in attempts if a["keys"] == ["stage3/dut"]) == 2
    runtime.calls.clear()
    runner.run(task, resume=True)
    assert runtime.calls == []


@pytest.mark.parametrize("invalid, stage", [("owners", "stage1"), ("ports", "stage3/dut")])
def test_realbench_planning_exhaustion_publishes_declaration_only_handoff(tmp_path, invalid, stage):
    import json
    from zerorepo.rtl_impl.module_planner.workflow import ready_snapshot

    runner, runtime, task = make_workflow(tmp_path, flow="module", runtime=FakeRTL(invalid=invalid), max_attempts_per_task=1)
    task["module_task_context"]["benchmark"] = "realbench"
    runner.run(task, end_stage="stage6", run_system_debug=False)
    gate = json.loads((runner.root / "plan/stage4/planning_gate_report.json").read_text())
    assert gate["status"] == "degraded"
    assert gate["planning_fallback"]["stage"] == stage
    assert sum(call.operation == stage for call in runtime.calls) == 3
    assert all(call.operation != "stage5" for call in runtime.calls)
    assert ready_snapshot(runner.root) is None
    candidate = ready_snapshot(runner.root, allow_degraded=True) / "dut.v"
    assert "output y" in candidate.read_text()
    assert "assign" not in candidate.read_text()
    runtime.calls.clear()
    runner.run(task, resume=True, end_stage="stage6", run_system_debug=False)
    assert runtime.calls == []


def test_skeleton_fallback_reconciles_combinational_ownership_with_spec(tmp_path):
    import json

    class MisclassifiedSignal(FakeRTL):
        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            if task.operation == "stage1":
                path = "output/responsibility_units.json"
                units = json.loads(result.outputs[path])
                units[1]["owned_state_ids"] = ["y"]
                result.outputs[path] = json.dumps(units)
            if task.operation == "stage3/dut":
                path = "output/module_skeleton.json"
                data = json.loads(result.outputs[path])
                data["blocks"][1].update(owned_state_ids=["y"], combinational_writes=["y"])
                result.outputs[path] = json.dumps(data)
            return result

    runner, runtime, task = make_workflow(tmp_path, flow="module", runtime=MisclassifiedSignal(), max_attempts_per_task=1)
    spec = tmp_path / "spec.md"
    spec.write_text(SPECIFICATION + "\nThe output y is combinational.\n")
    runner.run(task)
    assert sum(call.operation == "stage3/dut" for call in runtime.calls) == 3
    refinements = json.loads((runner.root / "plan/stage3/state_ownership_refinements.json").read_text())
    assert refinements == {"U2": ["y"]}
    units = json.loads((runner.root / "plan/stage1/responsibility_units.json").read_text())
    assert units[0]["owned_state_ids"] == ["captured"]
    assert units[1]["owned_state_ids"] == []


def test_architecture_with_no_eligible_candidate_exhausts_repairs(tmp_path):
    import json
    from zerorepo.rtl_impl.module_planner.workflow import PlanningCheckExhausted

    class NoArchitecture(FakeRepoRTL):
        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            if task.operation == "stage2":
                path = "output/architecture_candidates.json"
                proposals = json.loads(result.outputs[path])
                proposals["candidates"][1]["functional_modules"].pop("child")
                result.outputs[path] = json.dumps(proposals)
            return result

    runner, runtime, task = make_workflow(tmp_path, flow="repo", runtime=NoArchitecture(), max_attempts_per_task=1)
    with pytest.raises(PlanningCheckExhausted, match="at least 2 functional modules"):
        runner.run(task, end_stage="stage6")
    gate = json.loads((runner.root / "plan/stage4/planning_gate_report.json").read_text())
    assert gate["status"] == "incomplete"
    assert gate["failed_stage"] == "stage2"
    assert [call.operation for call in runtime.calls] == ["stage1", "stage2", "stage2", "stage2"]
    assert not (runner.root / "plan/stage2/architecture.json").exists()


@pytest.mark.parametrize("invalid", ["unknown_id", "duplicate_rank", "unassigned_duty"])
def test_architecture_review_repairs_invalid_references(tmp_path, invalid):
    import json

    class InvalidReview(FakeRepoRTL):
        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            if task.operation == "stage2/review" and not task.context["diagnostics"]:
                path = task.outputs[0]
                review = json.loads(result.outputs[path])
                if invalid == "unknown_id":
                    review["candidates"][0]["candidate_id"] = "C1"
                elif invalid == "duplicate_rank":
                    review["ranking"].append("C2")
                else:
                    review["candidates"][0]["functional_modules"]["child"] = ["U1"]
                result.outputs[path] = json.dumps(review)
            return result

    runner, runtime, task = make_workflow(tmp_path, flow="repo", runtime=InvalidReview(), max_attempts_per_task=1)
    assert "child" in runner.run(task)
    calls = [call for call in runtime.calls if call.operation == "stage2/review"]
    assert len(calls) == 2
    assert calls[1].context["diagnostics"]


@pytest.mark.parametrize("accept_second_round", [True, False])
def test_architecture_review_rejection_feeds_one_bounded_redesign(tmp_path, accept_second_round):
    import json
    from zerorepo.rtl_impl.module_planner.workflow import PlanningCheckExhausted

    class Reject(FakeRepoRTL):
        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            if task.operation.startswith("stage2/review") and (task.context["round"] == 1 or not accept_second_round):
                path = task.outputs[0]
                review = json.loads(result.outputs[path])
                review["candidates"][0].update(disposition="reject", reason="Refine the datapath boundary")
                review["ranking"] = []
                result.outputs[path] = json.dumps(review)
            return result

    runner, runtime, task = make_workflow(tmp_path, flow="repo", runtime=Reject(), max_attempts_per_task=1)
    if accept_second_round:
        assert "child" in runner.run(task)
        decision = json.loads((runner.root / "plan/stage2/architecture.json").read_text())
        assert decision["review_round"] == 2
    else:
        with pytest.raises(PlanningCheckExhausted, match="stage2/review.*Refine the datapath boundary"):
            runner.run(task, end_stage="stage6")
        assert all(not call.operation.startswith(("stage3", "stage5")) for call in runtime.calls)
    proposals = [call for call in runtime.calls if call.operation in {"stage2", "stage2/2"}]
    assert [call.context["round"] for call in proposals] == [1, 2]
    assert proposals[1].context["review_feedback"][0]["candidate"]["id"] == "C2"
    assert proposals[1].context["review_feedback"][0]["reason"] == "Refine the datapath boundary"
    assert (runner.root / "plan/stage2/rounds/1.json").is_file()
    assert (runner.root / "plan/stage2/rounds/2.json").is_file()
    assert {tuple(record["keys"]) for record in runner._attempts() if record.get("check_repair")} == {
        ("stage2",), ("stage2/review",),
    }


def test_interrupted_architecture_review_is_recovered(tmp_path):
    class InterruptedReview(FakeRepoRTL):
        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            if task.operation == "stage2/review":
                result.reason = "interrupted"
            return result

    runner, runtime, task = make_workflow(tmp_path, flow="repo", runtime=InterruptedReview())
    with pytest.raises(KeyboardInterrupt):
        runner.run(task)
    runtime.calls.clear()
    assert "child" in runner.run(task, resume=True)
    assert [call.operation for call in runtime.calls] == ["stage3/child", "stage3/dut"]


def test_resumed_skeleton_repair_keeps_the_frozen_architecture(tmp_path):
    from zerorepo.rtl_impl.module_planner.utils.artifact_store import atomic_write_json

    runner, runtime, task = make_workflow(tmp_path, flow="repo")
    expected = runner.run(task)
    decision = runner.root / "plan/stage2/architecture.json"
    before = decision.read_bytes()
    atomic_write_json(runner.state / "assembly_replan.json", {"child": ["Recheck the child skeleton"]})
    runtime.calls.clear()
    assert runner.run(task, resume=True) == expected
    assert [call.operation for call in runtime.calls] == ["stage3/child"]
    assert decision.read_bytes() == before
    runtime.calls.clear()
    assert runner.run(task, resume=True) == expected
    assert runtime.calls == []


def test_reviewed_repository_skeleton_reaches_assembly(tmp_path):
    from zerorepo.rtl_impl.module_planner.workflow import ready_snapshot

    runner, _, task = make_workflow(tmp_path, flow="repo")
    result = runner.run(task, end_stage="stage6", run_system_debug=False)
    assert result.module_order == ["child", "dut"]
    snapshot = ready_snapshot(runner.root)
    assert "assign y = ~captured;" in (snapshot / "child.v").read_text()
    assert "child u_result" in (snapshot / "dut.v").read_text()


def test_repository_degraded_handoff_compiles_the_complete_hierarchy(tmp_path, monkeypatch):
    import json
    from zerorepo.rtl_impl.module_planner.workflow import ready_snapshot

    class InvalidChildFragment(FakeRepoRTL):
        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            if "output/invert/fragment.v" in result.outputs:
                result.outputs["output/invert/fragment.v"] = "assign y = ;"
            return result

    monkeypatch.setenv("ZEROREPO_RTL_REPO_REPAIR", "1")
    runner, _, task = make_workflow(tmp_path, flow="repo", runtime=InvalidChildFragment(), max_attempts_per_task=1)
    runner.run(task, end_stage="stage6", run_system_debug=False)
    handoff = json.loads((runner.root / "generate/metadata/assembly_handoff.json").read_text())
    assert handoff["status"] == "degraded"
    assert handoff["module_order"] == ["child", "dut"]
    assert handoff["degraded_fragments"]["child"]["invert"]["included"] is False
    assert ready_snapshot(runner.root) is None
    draft = ready_snapshot(runner.root, allow_degraded=True)
    assert "Unresolved fragment: invert" in (draft / "child.v").read_text()
    assert "child u_result" in (draft / "dut.v").read_text()
    assert (runner.root / "generate/metadata/partial/retained/child.v").is_file()


def test_unimplemented_fragment_check_is_retried_then_deferred(tmp_path):
    import json

    class UnimplementedCheck(FakeRTL):
        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            if task.operation == "stage3/dut":
                path = task.outputs[0]
                skeleton = json.loads(result.outputs[path])
                skeleton["obligations"].append({
                    "id": "result_hold", "source_refs": ["S1"], "roles": {"result": "consumer"},
                    "behavior": "Hold y across cycles while disabled", "phase": "fragment",
                    "check_id": "hold_across_cycles",
                })
                result.outputs[path] = json.dumps(skeleton)
            return result

    runner, runtime, task = make_workflow(tmp_path, runtime=UnimplementedCheck(), max_attempts_per_task=1)
    runner.run(task, end_stage="stage6", run_system_debug=False)
    calls = [call for call in runtime.calls if call.operation == "stage3/dut"]
    assert len(calls) == 3
    assert "unsupported fragment check hold_across_cycles" in calls[1].context["diagnostics"][0]
    handoff = json.loads((runner.root / "generate/metadata/assembly_handoff.json").read_text())
    obligation = next(item for item in handoff["pending_verification_obligations"] if item["id"] == "result_hold")
    assert obligation["phase"] == "verification" and obligation["evidence_required"]
    assert handoff["status"] == "ready"


def test_required_obligation_without_a_trusted_test_cannot_pass_benchmark(tmp_path):
    from zerorepo.experiments.rtl_temporal_checks import check_required_obligations

    obligation = {"module": "dut", "check_id": "hold_across_cycles", "obligation_id": "hold", "evidence_required": True}
    result = {"status": "pass", "passed": True, "message": "Benchmark passed"}
    check_required_obligations(result, {"pending_verification_obligations": [obligation]}, tmp_path, tmp_path, {"name": "dut"})
    assert result["benchmark_status"] == "pass"
    assert result["status"] == "fail" and result["failure_kind"] == "obligation_pending"
    assert result["required_obligation_results"][0]["status"] == "pending"


@pytest.mark.parametrize("suppress_repeats", [False, True])
def test_trusted_jalr_check_counts_reads_during_a_held_instruction(tmp_path, suppress_repeats):
    import shutil
    from zerorepo.experiments.rtl_temporal_checks import check_required_obligations

    if not shutil.which("iverilog") or not shutil.which("vvp"):
        pytest.skip("The directed check requires Icarus Verilog")
    source = tmp_path / "rtl"
    source.mkdir()
    next_state = "dec_jalr && (already_read || rs1_read_en)" if suppress_repeats else "rs1_read_en"
    (source / "fetch.v").write_text(f"""module fetch(input clk, rst_n, oitf_empty, ir_clearing, dec2ifu_rden,
                input [4:0] dec2ifu_rdidx, output rs1_read_en);
wire dec_jalr = 1'b0;
wire [4:0] dec_jalr_rs1idx = 5'b0;
wire dec2ifu_rs1en = 1'b0;
reg already_read;
assign rs1_read_en = dec_jalr && (dec_jalr_rs1idx > 1) && !already_read;
always @(posedge clk or negedge rst_n)
  if (!rst_n) already_read <= 1'b0;
  else already_read <= {next_state};
endmodule
""")
    obligation = {"module": "fetch", "check_id": "jalr-read-once", "obligation_id": "read", "evidence_required": True}
    result = {"status": "pass", "passed": True}
    check_required_obligations(result, {"pending_verification_obligations": [obligation]}, source, tmp_path, {"name": "e203_ifu"})
    assert result["status"] == ("pass" if suppress_repeats else "fail")
    if not suppress_repeats:
        assert "3 reads in five cycles" in result["required_obligation_results"][0]["evidence"]


@pytest.mark.parametrize("conf_enabled", [True, False])
def test_conditional_reads_follow_frozen_compiler_macros(tmp_path, conf_enabled):
    from zerorepo.rtl_impl.module_planner.schemas.workflow import NativeBlock
    from zerorepo.rtl_impl.module_planner.utils.compiler_check import active_header_macros
    from zerorepo.rtl_impl.module_planner.workflow import _effective_required_reads

    (tmp_path / "config.v").write_text("`define FAST_PC\n" if conf_enabled else "// Default mode\n")
    block = NativeBlock.model_validate({
        "id": "pc", "kind": "combinational", "goal": "Choose flush target",
        "reads": ["flush", "direct", "add_a", "add_b"], "responsibility_ids": ["U1"],
        "required_reads": ["flush"], "required_reads_by_macro": {
            "FAST_PC": {"when_defined": ["direct"], "when_undefined": ["add_a", "add_b"]},
        },
    })
    macros = active_header_macros(["config.v"], include_dirs=[str(tmp_path)], public_headers=["config.v"])
    assert _effective_required_reads(block, macros) == (
        ["flush", "direct"] if conf_enabled else ["flush", "add_a", "add_b"]
    )


@pytest.mark.parametrize("kind", ["constant", "alias"])
def test_repository_skeleton_without_functional_logic_blocks_generation(tmp_path, kind):
    import json
    from zerorepo.rtl_impl.module_planner.workflow import PlanningCheckExhausted

    class NonfunctionalChild(FakeRepoRTL):
        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            if task.operation == "stage3/child":
                path = task.outputs[0]
                skeleton = json.loads(result.outputs[path])
                if kind == "constant":
                    skeleton["blocks"][0].update(kind="constant", goal="Drive a constant", reads=[])
                else:
                    skeleton["blocks"][0].update(goal="Wire captured directly to y")
                    skeleton["functional_block_ids"] = []
                result.outputs[path] = json.dumps(skeleton)
            return result

    runner, runtime, task = make_workflow(tmp_path, flow="repo", runtime=NonfunctionalChild(), max_attempts_per_task=1)
    with pytest.raises(PlanningCheckExhausted, match="child must plan functional logic.*U2"):
        runner.run(task, end_stage="stage6")
    calls = [call for call in runtime.calls if call.operation == "stage3/child"]
    assert len(calls) == 3
    assert "child must plan functional logic" in calls[1].context["diagnostics"][0]
    assert all(call.operation != "stage5" for call in runtime.calls)


def test_assembly_can_request_two_distinct_fragment_repairs(tmp_path, monkeypatch):
    import json
    from zerorepo.rtl_impl.module_planner import workflow

    class DistinctFragments(FakeRTL):
        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            output = "output/result/fragment.v"
            if output in result.outputs:
                result.outputs[output] += f"// Candidate {len(self.calls)}\n"
            return result

    assembly = workflow.assembly_issues
    checks = 0

    def reject_twice(*args, **kwargs):
        nonlocal checks
        checks += 1
        issues, observed = assembly(*args, **kwargs)
        return [*issues, *(["Multiple drivers: y"] if checks <= 2 else [])], observed

    monkeypatch.setattr(workflow, "assembly_issues", reject_twice)
    runner, _, task = make_workflow(tmp_path, flow="module", runtime=DistinctFragments(), max_attempts_per_task=3)
    task["module_task_context"]["benchmark"] = "realbench"
    runner.run(task, end_stage="stage6", run_system_debug=False)
    repairs = json.loads((runner.state / "assembly_repairs/dut.json").read_text())
    assert len(set(repairs["result"]["code_fingerprints"])) == 2
    assert workflow.ready_snapshot(runner.root) is not None


@pytest.mark.parametrize("zero_output_timeout", [False, True])
def test_realbench_exhausted_generation_publishes_degraded_assembly(tmp_path, zero_output_timeout):
    import json
    from zerorepo.rtl_impl.module_planner.schemas.workflow import NativeResult
    from zerorepo.rtl_impl.module_planner.workflow import ready_snapshot

    class IncompleteRTL(FakeRTL):
        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            if task.operation == "stage5":
                if zero_output_timeout:
                    return NativeResult(outputs={}, reason="timeout")
                result.outputs["output/result/fragment.v"] = "assign y = a;\n"
            return result

    runner, _, task = make_workflow(tmp_path, flow="module", runtime=IncompleteRTL(), max_attempts_per_task=1)
    task["module_task_context"]["benchmark"] = "realbench"
    runner.run(task, end_stage="stage6", run_system_debug=False)
    handoff = json.loads((runner.root / "generate/metadata/assembly_handoff.json").read_text())
    assert handoff["status"] == "degraded"
    assert bool(handoff["unresolved"])
    assert ready_snapshot(runner.root) is None
    draft = ready_snapshot(runner.root, allow_degraded=True) / "dut.v"
    assert ("// Unresolved fragment: result" if zero_output_timeout else "assign y = a;") in draft.read_text()
    assert handoff["degraded_fragments"]["dut"]["result"]["included"] is not zero_output_timeout
    assert "result" not in handoff["accepted_fragments"]["dut"]


def test_structure_unconfirmed_fragment_retries_twice_and_preserves_candidate(tmp_path, monkeypatch):
    import json
    from zerorepo.rtl_impl.module_planner import workflow

    runner, _, task = make_workflow(tmp_path, flow="module", max_attempts_per_task=1)
    task["module_task_context"]["benchmark"] = "realbench"
    validate = runner._validate_fragment

    def incomplete(skeleton, block, code, support, options):
        if block.id == "result":
            raise workflow.StructureUnavailable("Compiler accepted RTL; AST coverage incomplete")
        return validate(skeleton, block, code, support, options)

    monkeypatch.setattr(runner, "_validate_fragment", incomplete)
    runner.run(task, end_stage="stage6", run_system_debug=False)
    handoff = json.loads((runner.root / "generate/metadata/assembly_handoff.json").read_text())
    result = handoff["degraded_fragments"]["dut"]["result"]
    assert result["status"] == "structure_unconfirmed" and result["included"]
    assert "result" not in handoff["accepted_fragments"]["dut"]
    assert "assign y = captured;" in (workflow.ready_snapshot(runner.root, allow_degraded=True) / "dut.v").read_text()
    attempts = [json.loads(p.read_text()) for p in runner.state.glob("attempts/*/attempt.json")]
    assert [a["keys"] for a in attempts if a.get("check_repair")] == [["stage5/dut/result"]] * 2


def test_structure_unconfirmed_assembly_proceeds_with_checked_fragments(tmp_path, monkeypatch):
    import json
    from zerorepo.rtl_impl.module_planner import workflow

    runner, _, task = make_workflow(tmp_path, flow="module")
    task["module_task_context"]["benchmark"] = "realbench"

    def incomplete(*args, **kwargs):
        raise workflow.StructureUnavailable("Compiler accepted RTL; AST coverage incomplete")

    monkeypatch.setattr(workflow, "assembly_issues", incomplete)
    runner.run(task, end_stage="stage6", run_system_debug=False)
    handoff = json.loads((runner.root / "generate/metadata/assembly_handoff.json").read_text())
    assert handoff["status"] == "degraded"
    assert set(handoff["accepted_fragments"]["dut"]) == {"save", "result"}
    assert handoff["unresolved"] == ["dut: Compiler accepted RTL; AST coverage incomplete"]


def test_repair_worker_observes_private_diagnostic_activity(tmp_path, monkeypatch):
    import os
    import time
    from zerorepo.experiments import runner

    monkeypatch.setattr(runner, "is_alive", lambda _: True)
    now = time.time()
    state = {"directory": str(tmp_path), "task": "dut", "planner_runtime": "codex", "phase": "repair",
             "execution_status": "running", "worker_identity": {"pid": 1}, "heartbeat_at": now,
             "last_activity_at": now - 1900}
    assert "stalled" in runner.observed_state(state, {}, now, 5, 1800)["warnings"]
    trace = tmp_path / "workspace/debug/system/dut/state/codex_private/codex_trace_episode_001.jsonl"
    trace.parent.mkdir(parents=True)
    trace.touch()
    os.utime(trace, (now - 10, now - 10))
    observed = runner.observed_state(state, {}, now, 5, 1800)
    assert observed["warnings"] == []
    assert observed["last_activity_at"] == pytest.approx(now - 10)


DUT_HEADER = "module dut(input clk, input rst, input en, input a, output y);"
SPECIFICATION = """Capture a on the rising clock edge while enabled. When rst is high, asynchronously clear the state.
| Port | Direction | Width |
| --- | --- | --- |
| clk | input | 1 |
| rst | input | 1 |
| en | input | 1 |
| a | input | 1 |
| y | output | 1 |
"""


def make_workflow(tmp_path, *, flow="module", runtime=None, **limits):
    from zerorepo.rtl_impl.module_planner.workflow import NativePlannerRunner

    spec = tmp_path / "spec.md"
    spec.write_text(SPECIFICATION)
    task = {"task_id": "dut", "spec_md_files": [str(spec)], "required_top_module": "dut", "rtl_flow": flow}
    if flow == "module":
        task["module_task_context"] = {"top_module": "dut", "target_interface": DUT_HEADER + " endmodule"}
    runtime = runtime or (FakeRepoRTL() if flow == "repo" else FakeRTL())
    runner = NativePlannerRunner(output_root=tmp_path / "case", runtime=runtime,
                                 settings={"runtime": "codex", "native_runtime": limits})
    return runner, runtime, task


@pytest.mark.parametrize("flow", ["module", "repo"])
def test_plan_freezes_and_is_resumable(tmp_path, flow):
    import json

    runner, runtime, task = make_workflow(tmp_path, flow=flow)
    plan = runner.run(task)
    assert plan["dut"].block_ids == ["save", "result"]
    assert [call.operation for call in runtime.calls] == (
        ["stage1", "stage3/dut"] if flow == "module" else
        ["stage1", "stage2", "stage2/review", "stage3/child", "stage3/dut"]
    )
    if flow == "repo":
        decision = json.loads((runner.root / "plan/stage2/architecture.json").read_text())
        assert decision["selection"] == "C2"
        assert decision["selection_method"] == "llm_review"
        assert decision["functional_modules"] == {"dut": ["U1"], "child": ["U2"]}
        assert "at least 2 functional modules" in decision["candidates"][0]["issues"][0]
        assert plan["child"].block_ids == ["invert"]
    runtime.calls.clear()
    assert runner.run(task, resume=True) == plan
    assert runtime.calls == []


def test_realbench_uses_frozen_target_ports_with_dependency_tables(tmp_path):
    runner, runtime, task = make_workflow(tmp_path, flow="module")
    task["module_task_context"]["benchmark"] = "realbench"
    spec = tmp_path / "spec.md"
    spec.write_text(SPECIFICATION + "\n| Port | Direction | Width |\n| --- | --- | --- |\n| dependency_only | input | 1 |\n")

    runner.run(task)

    skeleton_task = next(call for call in runtime.calls if call.operation == "stage3/dut")
    assert [port["name"] for port in skeleton_task.context["ports"]] == ["clk", "rst", "en", "a", "y"]


@pytest.mark.parametrize(("invalid", "message"), [
    ("owners", "Duplicate state owner"),
    ("coverage", "Requirements with no responsibility"),
    ("ports", "missing ports"),
])
def test_invalid_plan_cannot_reach_generation(tmp_path, invalid, message):
    import json
    from zerorepo.rtl_impl.module_planner.workflow import WorkflowIncomplete

    runner, runtime, task = make_workflow(tmp_path, flow="repo", runtime=FakeRepoRTL(invalid=invalid), max_attempts_per_task=1)
    with pytest.raises(WorkflowIncomplete, match=message):
        runner.run(task, end_stage="stage6")
    assert all(call.operation != "stage5" for call in runtime.calls)
    assert json.loads((runner.root / "plan/stage4/planning_gate_report.json").read_text())["status"] == "incomplete"


def test_grouping_contiguous_with_shared_a_c():
    from zerorepo.rtl_impl.module_planner.utils.compact_planning import group_fragments
    assert group_fragments(["A", "B", "C"], [{"A", "C"}], 2) == [["A", "B"], ["C"]]
    assert group_fragments(["A", "B", "C", "D"], [{"B", "C"}], 2) == [["A"], ["B", "C"], ["D"]]


def test_normalizes_only_explicit_clock_and_async_reset_events():
    from zerorepo.rtl_impl.module_planner.workflow import _clock_events

    assert _clock_events(["clk: rising edge", "rst: asynchronous active-low",
                          "@(posedge clk or negedge rst)"]) == ["posedge clk", "negedge rst"]
    assert _clock_events(["rst: active low"]) == ["rst: active low"]


@pytest.mark.parametrize("partial", [False, True])
def test_native_generation_imports_group_and_salvages_partial_output(tmp_path, partial):
    import json
    from zerorepo.rtl_impl.module_planner.workflow import ready_snapshot

    runner, runtime, task = make_workflow(tmp_path, runtime=FakeRTL(partial=partial))
    result = runner.run(task, end_stage="stage6", run_system_debug=False)
    assert result.status == "completed"
    dispatches = [call for call in runtime.calls if call.operation == "stage5"]
    assert dispatches[0].context["obligations"][0]["roles"] == {"save": "sample", "result": "consume"}
    assert dispatches[0].skill
    assert len(dispatches[0].outputs) == 2
    assert len(dispatches) == (2 if partial else 1)
    if partial:
        assert dispatches[1].outputs == ("output/save/fragment.v",)
        assert runner._remaining("stage5/dut/result") > 0
    snapshot = ready_snapshot(runner.root)
    assert snapshot.joinpath("dut.v").is_file()
    handoff = json.loads((runner.root / "generate/metadata/assembly_handoff.json").read_text())
    assert handoff["pending_verification_obligations"][0]["obligation_id"] == "hold"
    assert len(handoff["accepted_fragments"]["dut"]) == 2
    runtime.calls.clear()
    runner.run(task, resume=True, end_stage="stage6", run_system_debug=False)
    assert runtime.calls == []
    snapshot.joinpath("dut.v").write_text("tampered")
    with pytest.raises(ValueError, match="fingerprint mismatch"):
        ready_snapshot(runner.root)


def test_graph_modes_preserve_receipts(tmp_path):
    from zerorepo.rtl_impl.kg_agent.planning_graph import NativePlanningGraph
    from zerorepo.rtl_impl.planning_version import PlanningEnvironmentError

    required = NativePlanningGraph(None, tmp_path / "required", "run", "required")
    with pytest.raises(PlanningEnvironmentError):
        required.preflight()
    optional = NativePlanningGraph(None, tmp_path / "optional", "run", "optional")
    optional.preflight()
    assert optional.session("stage1", "dut", [], {}) is None
    assert "unavailable" in (tmp_path / "optional/availability.json").read_text()
    assert len(list((tmp_path / "optional/receipts").glob("*.json"))) == 1


@pytest.mark.parametrize("invalid", ["wrong_reset", "unauthorized", "no_required_evidence"])
def test_fragments_do_not_reach_assembly_on_contract_violation(tmp_path, invalid):
    from zerorepo.rtl_impl.module_planner.workflow import WorkflowIncomplete, ready_snapshot

    class BadFragment(FakeRTL):
        def invoke(self, task, attempt, timeout):
            import json

            result = super().invoke(task, attempt, timeout)
            if invalid == "no_required_evidence" and task.operation == "stage3/dut":
                path = "output/module_skeleton.json"
                data = json.loads(result.outputs[path])
                data["blocks"][0]["required_reads"] = ["en", "a"]
                result.outputs[path] = json.dumps(data)
            if task.operation == "stage5" and "output/save/fragment.v" in result.outputs:
                path = "output/save/fragment.v"
                if invalid == "wrong_reset":
                    result.outputs[path] = result.outputs[path].replace("posedge rst", "negedge rst")
                elif invalid == "unauthorized":
                    result.outputs[path] += "assign y = a;\n"
                else:
                    result.outputs[path] = result.outputs[path].replace("else if (en) captured <= a;", "else captured <= 0;")
            return result

    runner, _, task = make_workflow(tmp_path, runtime=BadFragment(), max_attempts_per_task=1)
    with pytest.raises(WorkflowIncomplete):
        runner.run(task, end_stage="stage6", run_system_debug=False)
    assert ready_snapshot(runner.root) is None
    diagnostic = (runner.root / "generate/metadata/fragments/dut.json").read_text()
    assert {"wrong_reset": "clock/reset", "unauthorized": "another block",
            "no_required_evidence": "Missing required reads"}[invalid] in diagnostic


def test_hold_is_observed_by_independent_simulation(tmp_path):
    import hashlib
    import json
    import shutil
    import subprocess

    from zerorepo.experiments.verification import attach_workflow_evidence
    from zerorepo.rtl_impl.module_planner.workflow import ready_snapshot

    iverilog, vvp = shutil.which("iverilog"), shutil.which("vvp")
    if not (iverilog and vvp):
        pytest.skip("Icarus Verilog is required for directed hold simulation")
    runner, _, task = make_workflow(tmp_path)
    runner.run(task, end_stage="stage6", run_system_debug=False)
    handoff = json.loads((runner.root / "generate/metadata/assembly_handoff.json").read_text())
    good = (ready_snapshot(runner.root) / "dut.v").read_text()
    tb = tmp_path / "tb.sv"
    tb.write_text("""module tb;
reg clk=0, rst=0, en=0, a=0;
wire y;
dut candidate(clk,rst,en,a,y);
always #5 clk=~clk;
initial begin
  #1 rst=1;
  #1 rst=0; en=1; a=1;
  #5 en=0; a=0;
  #10;
  if (y !== 1'b1) $fatal(1,"capture_hold failed");
  $display("capture_hold verified");
  $finish;
end
endmodule
""")
    for candidate, expected in ((good, "pass"), (good.replace("assign y = captured;", "assign y = a;"), "fail")):
        source = tmp_path / "candidate.v"
        source.write_text(candidate)
        sim = tmp_path / "sim"
        subprocess.run([iverilog, "-g2012", "-s", "tb", "-o", sim, source, tb], check=True, capture_output=True)
        verdict = subprocess.run([vvp, sim], text=True, capture_output=True, timeout=10)
        assert bool(verdict.returncode) == (expected == "fail")
        snapshot = handoff["snapshot_fingerprint"] if expected == "pass" else hashlib.sha256(candidate.encode()).hexdigest()
        item = handoff["pending_verification_obligations"][0]
        evidence = {"snapshot_fingerprint": snapshot,
                    "checks": [{**item, "status": expected, "evidence": verdict.stdout.strip()}]}
        report = attach_workflow_evidence({"status": expected}, {**handoff, "snapshot_fingerprint": snapshot}, evidence)
        assert report["obligations"][0]["status"] == expected
        stale = attach_workflow_evidence({"status": expected}, handoff, {**evidence, "snapshot_fingerprint": "stale"})
        assert stale["obligations"][0]["status"] == "pending"


def test_isolated_runtime_keeps_finished_file_on_timeout(tmp_path):
    import sys

    from zerorepo.rtl_impl.debug_agent.config import OpenAIConfig
    from zerorepo.rtl_impl.module_planner.runtime import CodexRuntime
    from zerorepo.rtl_impl.module_planner.schemas.workflow import NativeTask

    private = tmp_path / "private.txt"
    private.write_text("private input belongs to verifier")
    fake = tmp_path / "fake_codex"
    fake.write_text(f"""#!{sys.executable}
import os
from pathlib import Path
import sys
import time
sys.stdin.read()
assert not Path({str(private)!r}).exists()
assert not os.access("input/task.json", os.W_OK)
assert not os.access("output", os.W_OK)
Path("output/slot/fragment.v").write_text("assign y = a;")
time.sleep(60)
""")
    fake.chmod(0o755)
    runtime = CodexRuntime(OpenAIConfig(model="fixture", base_url="http://127.0.0.1:1", api_key="fixture"), binary=str(fake))
    task = NativeTask(task_id="t", operation="fixture", context={}, outputs=("output/slot/fragment.v",), instruction="Write")
    result = runtime.invoke(task, tmp_path / "attempt", 3)
    assert result.reason == "timeout"
    assert result.outputs == {"output/slot/fragment.v": "assign y = a;"}


def test_graph_query_returns_only_authorized_versioned_facts(tmp_path, monkeypatch):
    import json
    import socket
    import tempfile

    from zerorepo.rtl_impl.kg_agent.planning_graph import NativePlanningGraph
    from zerorepo.rtl_impl.module_planner.schemas.workflow import NativeArchitecture, SpecificationAnalysis

    class GraphService:
        repo_uid = "fixture"
        nodes = {}

        def is_enabled(self):
            return True

        def upsert_planning_delta(self, nodes, edges):
            self.nodes.update({n["uid"]: n for n in nodes})

        def query(self, query, params, limit):
            if "ids" not in params:
                return {"rows": [{"count": 1}]}
            return {"rows": [{"uid": uid} for uid in params["ids"]
                             if self.nodes[uid]["revision"] == params["revision"]]}

    graph = NativePlanningGraph(GraphService(), tmp_path, "run", "required")
    graph.preflight()
    analysis = SpecificationAnalysis(top_module="dut", requirements=[
        {"id": "R1", "text": "hold", "source_refs": ["S1"]}
    ])
    graph.publish("stage1", analysis, [], [])
    graph.publish("stage2", NativeArchitecture(modules=[
        {"name": "dut", "goal": "authorized", "requirement_refs": ["R1"], "responsibility_ids": []},
        {"name": "other", "goal": "outside scope", "requirement_refs": [], "responsibility_ids": []},
    ]))
    long_tempdir = tmp_path / ("nested" * 20)
    long_tempdir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(long_tempdir))
    context = {"dispatch_id": "query", "dependencies": [{"producer": "U1", "consumer": "U2", "signal": "y"}]}
    selected = graph.select_context("stage3/dut", "dut", context)
    assert {fact["module"] for fact in selected} == {"", "dut"}
    with graph.session("stage3/dut", "dut", [], context) as address:
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(str(address))
            with client.makefile("rwb") as channel:
                request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "planning_facts", "arguments": {"kind": "module"}}}
                channel.write((json.dumps(request) + "\n").encode())
                channel.flush()
                response = json.loads(channel.readline())
    facts = json.loads(response["result"]["content"][0]["text"])["facts"]
    assert [(fact["module"], fact["revision"], fact["status"]) for fact in facts] == [("dut", "planning", "accepted")]
    receipt = json.loads((tmp_path / "receipts/query.json").read_text())
    assert receipt["queries"][0]["facts"] == facts


def test_native_resume_reuses_interrupted_dispatch_and_original_budget(tmp_path):
    class Interrupted(FakeRTL):
        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            if task.operation == "stage5" and len(task.outputs) == 2:
                result.reason = "interrupted"
            return result

    runner, runtime, task = make_workflow(tmp_path, runtime=Interrupted(partial=True), max_attempts_per_task=2)
    with pytest.raises(KeyboardInterrupt):
        runner.run(task, end_stage="stage6", run_system_debug=False)
    runtime.calls.clear()
    runner.run(task, resume=True, end_stage="stage6", run_system_debug=False)
    assert [call.outputs for call in runtime.calls] == [("output/save/fragment.v",)]
    attempts = runner._attempts()
    assert sum("stage5/dut/save" in attempt["keys"] for attempt in attempts) == 2
    assert sum("stage5/dut/result" in attempt["keys"] for attempt in attempts) == 1


def test_recovered_planning_output_is_validated_before_another_call(tmp_path):
    class InterruptedPlanning(FakeRTL):
        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            if task.operation == "stage1":
                result.reason = "interrupted"
            return result

    runner, runtime, task = make_workflow(tmp_path, runtime=InterruptedPlanning())
    with pytest.raises(KeyboardInterrupt):
        runner.run(task)
    runtime.calls.clear()
    assert runner.run(task, resume=True)["dut"].block_ids == ["save", "result"]
    assert [call.operation for call in runtime.calls] == ["stage3/dut"]


@pytest.mark.parametrize("roles_inverted", [False, True])
def test_block_role_normalization_preserves_participants(tmp_path, roles_inverted):
    import json

    class ReversedRoles(FakeRTL):
        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            if task.operation == "stage3/dut":
                name = "output/module_skeleton.json"
                candidate = json.loads(result.outputs[name])
                if roles_inverted:
                    candidate["obligations"][0]["roles"] = {"producer": "save", "consumer": "result", "clock": "clk"}
                else:
                    candidate["blocks"][1]["obligation_ids"] = []
                result.outputs[name] = json.dumps(candidate)
            return result

    runner, runtime, task = make_workflow(tmp_path, runtime=ReversedRoles())
    runner.run(task)
    frozen = json.loads((runner.root / "plan/stage3/modules/dut/skeleton.json").read_text())
    assert set(frozen["obligations"][0]["roles"]) == {"save", "result"}
    assert [block["obligation_ids"] for block in frozen["blocks"]] == [["hold"], ["hold"]]
    assert [call.operation for call in runtime.calls].count("stage3/dut") == 1


def test_obligation_repair_preserves_unrelated_blocks(tmp_path):
    import json

    class MissingRoleRTL(FakeRTL):
        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            if task.operation == "stage3/dut":
                path = "output/module_skeleton.json"
                skeleton = json.loads(result.outputs[path])
                if task.context["diagnostics"]:
                    assert task.context["repair_scope"] == [("blocks", 1), ("obligations", 0)]
                    skeleton["blocks"][0]["goal"] = "Unrelated rewrite"
                else:
                    del skeleton["obligations"][0]["roles"]["result"]
                result.outputs[path] = json.dumps(skeleton)
            return result

    runner, _, task = make_workflow(tmp_path, runtime=MissingRoleRTL())
    runner.run(task)
    frozen = json.loads((runner.root / "plan/stage3/modules/dut/skeleton.json").read_text())
    assert frozen["blocks"][0]["goal"] == "Capture a"
    assert frozen["obligations"][0]["roles"] == {"save": "sample", "result": "consume"}


def test_driven_nets_include_internal_aliases_and_exclude_registers():
    from zerorepo.rtl_impl.module_planner.utils.contract_analysis import driven_net_signals

    assert driven_net_signals("module dut(output plain, output wire explicit_net, output reg state); "
                              "wire [7:0] low, high; endmodule") == {
        "plain", "explicit_net", "low", "high"
    }
    assert driven_net_signals("module dut(a, b); output a, b; reg b; endmodule") == {"a"}


@pytest.mark.parametrize("net_alias", [True, False])
def test_sequential_fragment_can_drive_a_combinational_signal(tmp_path, net_alias):
    import json

    class AliasRTL(FakeRTL):
        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            if task.operation == "stage3/dut":
                path = "output/module_skeleton.json"
                skeleton = json.loads(result.outputs[path])
                skeleton["declarations"] += "\nwire captured_view;" if net_alias else "\nreg captured_view;"
                skeleton["blocks"][0]["writes"].append("captured_view")
                if not net_alias:
                    skeleton["blocks"][0]["combinational_writes"] = ["captured_view"]
                skeleton["blocks"][1]["reads"] = ["captured_view"]
                result.outputs[path] = json.dumps(skeleton)
            elif task.operation == "stage5":
                alias = "assign captured_view = captured;" if net_alias else "always @* captured_view = captured;"
                result.outputs["output/save/fragment.v"] += "\n" + alias
                result.outputs["output/result/fragment.v"] = "assign y = captured_view;"
            return result

    runner, runtime, task = make_workflow(tmp_path, runtime=AliasRTL(), max_attempts_per_task=1)
    assert runner.run(task, end_stage="stage6", run_system_debug=False).status == "completed"
    dispatch = next(call for call in runtime.calls if call.operation == "stage5")
    assert dispatch.context["blocks"][0]["contract"]["combinational_outputs"] == ["captured_view"]


@pytest.mark.parametrize("conditional", [False, True])
@pytest.mark.parametrize("conflict", ["none", "unknown_port", "changed_binding"])
def test_checks_child_instance_bindings_before_and_after_generation(tmp_path, conflict, conditional):
    import json

    from zerorepo.rtl_impl.module_planner.workflow import WorkflowIncomplete

    def instance(pin, signal):
        if conditional:
            return f"child u_child(\n`ifdef OPTIONAL\n.{pin}(a),\n`else\n.{pin}({signal}),\n`endif\n.y(y));"
        return f"child u_child(.{pin}({signal}), .y(y));"

    class InstanceRTL(FakeRTL):
        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            if task.operation == "stage3/dut":
                path = "output/module_skeleton.json"
                skeleton = json.loads(result.outputs[path])
                pin = "unknown" if conflict == "unknown_port" else "a"
                skeleton["blocks"][1].update(kind="instance", reads=["captured", "a"],
                                             instance_stub=instance(pin, "captured"))
                result.outputs[path] = json.dumps(skeleton)
            elif task.operation == "stage5":
                used_signal = "a" if conflict == "changed_binding" else "captured"
                result.outputs["output/result/fragment.v"] = instance("a", used_signal)
            return result

    runner, runtime, task = make_workflow(tmp_path, flow="module", runtime=InstanceRTL(), max_attempts_per_task=1)
    task["module_task_context"]["dependency_interfaces"] = {"child": "module child(input a, output y); endmodule"}
    if conflict == "none":
        assert runner.run(task, end_stage="stage6", run_system_debug=False).status == "completed"
    else:
        with pytest.raises(WorkflowIncomplete):
            runner.run(task, end_stage="stage6", run_system_debug=False)
        if conflict == "unknown_port":
            assert all(call.operation != "stage5" for call in runtime.calls)
            assert "unknown" in (runner.root / "plan/stage4/planning_gate_report.json").read_text()
        else:
            diagnostic = (runner.root / "generate/metadata/fragments/dut.json").read_text()
            assert "Instance port bindings differ from the frozen skeleton" in diagnostic


def test_empty_group_timeout_retries_in_smaller_groups(tmp_path):
    from zerorepo.rtl_impl.module_planner.schemas.workflow import NativeResult

    class EmptyGroupTimeout(FakeRTL):
        def invoke(self, task, attempt, timeout):
            if task.operation == "stage5" and len(task.outputs) > 1:
                self.calls.append(task)
                assert timeout == 30
                return NativeResult(outputs={}, reason="timeout")
            return super().invoke(task, attempt, timeout)

    runner, runtime, task = make_workflow(tmp_path, flow="module", runtime=EmptyGroupTimeout(),
                                          task_timeout_seconds=90)
    runner.run(task, end_stage="stage6", run_system_debug=False)
    assert [len(call.outputs) for call in runtime.calls if call.operation == "stage5"] == [2, 1, 1]


def test_explicit_stage5_recovery_preserves_legacy_timeout_and_attempt_count(tmp_path, monkeypatch):
    from zerorepo.rtl_impl.module_planner.utils.artifact_store import atomic_write_json

    runner, _, _ = make_workflow(tmp_path, task_timeout_seconds=90, max_attempts_per_task=2)
    attempt = runner.state / "attempts" / "original"
    key = "stage5/dut/save"
    record = {"keys": [key, "stage5/dut/result"], "timeout": 90, "elapsed": 90}
    atomic_write_json(attempt / "attempt.json", record)
    atomic_write_json(attempt / "result.json", {"reason": "timeout", "outputs": {}})
    assert runner._remaining(key) == 0
    monkeypatch.setenv("ZEROREPO_RTL_NATIVE_RECOVERY", "1")
    runner._load_stage5_recovery()
    assert runner._remaining(key) == 45
    assert runner._attempts() == [record]
    atomic_write_json(runner.state / "attempts" / "second" / "attempt.json", {"keys": [key], "elapsed": 5})
    runner._load_stage5_recovery()
    assert runner._remaining(key) == 0


def test_single_block_recovery_adds_one_named_dispatch_without_erasing_history(tmp_path, monkeypatch):
    from zerorepo.experiments.common import atomic_json, read_json
    from zerorepo.rtl_impl.module_planner.schemas.workflow import NativeTask

    runner, _, _ = make_workflow(tmp_path, task_timeout_seconds=90)
    key = "stage5/dut/save"
    previous = runner.state / "attempts/old/attempt.json"
    original = {"keys": [key], "elapsed": 90, "timeout": 90}
    atomic_json(previous, original)
    atomic_json(runner.root / "generate/metadata/fragments/dut.json", {
        "save": {"status": "missing", "budget_exhausted": True}, "result": {"status": "accepted"},
    })
    monkeypatch.setenv("ZEROREPO_RTL_STAGE5_SINGLE_RECOVERY", "1")
    runner._load_single_block_recovery()
    assert runner._remaining(key) == 45
    task = NativeTask(task_id="dut", operation="stage5", instruction="", context={}, outputs=("output/save/fragment.v",))
    _, record = runner._reserve(task, [key])
    assert record["single_block_recovery"]
    assert runner._remaining(key) == 0
    assert runner._remaining("stage5/dut/result") == 90
    assert read_json(previous) == original


def test_host_satisfies_integration_only_block_after_fragment_dependencies(tmp_path):
    import json

    class AssemblyRTL(FakeRTL):
        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            if task.operation == "stage3/dut":
                path = "output/module_skeleton.json"
                skeleton = json.loads(result.outputs[path])
                skeleton["blocks"].append({
                    "id": "integration", "kind": "combinational", "goal": "Check module assembly",
                    "responsibility_ids": ["U2"], "requirement_refs": ["R1"], "depends_on": ["save", "result"],
                    "obligation_ids": ["integration_check"],
                })
                skeleton["obligations"].append({
                    "id": "integration_check", "source_refs": ["S1"], "roles": {"integration": "integrator"},
                    "behavior": "Assemble the fixed module", "phase": "assembly", "check_id": "check_assembly_structure",
                })
                result.outputs[path] = json.dumps(skeleton)
            if task.operation == "stage5":
                assert all("integration" not in output for output in task.outputs)
            return result

    runner, runtime, task = make_workflow(tmp_path, flow="module", runtime=AssemblyRTL())
    assert runner.run(task, end_stage="stage6", run_system_debug=False).status == "completed"
    report = json.loads((runner.root / "generate/metadata/assembly_report.json").read_text())
    assert report["obligation_results"]["dut/integration_check"]["status"] == "pass"


def test_assembly_repairs_only_block_with_multiple_drivers(tmp_path):
    class IncorrectDriver(FakeRTL):
        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            if task.operation == "stage5" and len(task.outputs) == 2:
                result.outputs["output/result/fragment.v"] += "assign y = ~captured;\n"
            return result

    runner, runtime, task = make_workflow(tmp_path, runtime=IncorrectDriver())
    result = runner.run(task, end_stage="stage6", run_system_debug=False)
    assert result.status == "completed"
    dispatches = [call for call in runtime.calls if call.operation == "stage5"]
    assert [call.outputs for call in dispatches] == [
        ("output/save/fragment.v", "output/result/fragment.v"), ("output/result/fragment.v",),
    ]
    assert "Multiple drivers: y" in dispatches[1].context["blocks"][0]["diagnostic"]["issues"]


@pytest.mark.parametrize("invalid_field", ["writes", "required_reads"])
def test_scoped_repair_preserves_other_blocks(tmp_path, invalid_field):
    import json

    class IncorrectBlock(FakeRTL):
        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            if task.operation == "stage3/dut":
                path = "output/module_skeleton.json"
                value = json.loads(result.outputs[path])
                if task.context["diagnostics"]:
                    assert task.context["repair_scope"] == [("blocks", 1)]
                    value["blocks"][0]["goal"] = "Unauthorized rewrite"
                else:
                    value["blocks"][1][invalid_field] = ["undeclared"]
                result.outputs[path] = json.dumps(value)
            return result

    runner, _, task = make_workflow(tmp_path, runtime=IncorrectBlock())
    runner.run(task)
    skeleton = json.loads((runner.root / "plan/stage3/modules/dut/skeleton.json").read_text())
    assert skeleton["blocks"][0]["goal"] == "Capture a"
    assert skeleton["blocks"][1]["writes"] == ["y"]


def test_required_signal_must_have_a_planned_driver(tmp_path):
    import json

    from zerorepo.rtl_impl.module_planner.workflow import WorkflowIncomplete

    class UndrivenRTL(FakeRTL):
        def invoke(self, task, attempt, timeout):
            result = super().invoke(task, attempt, timeout)
            if task.operation == "stage3/dut":
                path = "output/module_skeleton.json"
                skeleton = json.loads(result.outputs[path])
                skeleton["declarations"] += "\nwire orphan;"
                skeleton["blocks"][1]["reads"].append("orphan")
                skeleton["blocks"][1]["required_reads"] = ["orphan"]
                result.outputs[path] = json.dumps(skeleton)
            return result

    runner, _, task = make_workflow(tmp_path, runtime=UndrivenRTL(), max_attempts_per_task=1)
    with pytest.raises(WorkflowIncomplete, match="lack planned drivers.*orphan"):
        runner.run(task)


@pytest.mark.parametrize("omit_function", [False, True])
def test_function_fragment_uses_private_arguments(tmp_path, omit_function):
    import json

    from zerorepo.rtl_impl.module_planner.workflow import WorkflowIncomplete, ready_snapshot

    class HelperRTL(FakeRTL):
        def invoke(self, task, attempt, timeout):
            from zerorepo.rtl_impl.module_planner.schemas.workflow import NativeResult

            if task.operation == "stage5":
                outputs = {
                    "output/save/fragment.v": "always @(posedge clk or posedge rst) "
                    "if (rst) captured <= 0; else if (en) captured <= a;",
                    "output/helper/fragment.v": "// Placeholder" if omit_function else
                    "function identity; input datum; begin identity = datum; end endfunction",
                    "output/result/fragment.v": "assign y = " + ("captured;" if omit_function else "identity(captured);"),
                }
                return NativeResult(outputs={path: outputs[path] for path in task.outputs})
            result = super().invoke(task, attempt, timeout)
            if task.operation == "stage3/dut":
                path = "output/module_skeleton.json"
                skeleton = json.loads(result.outputs[path])
                skeleton["blocks"].insert(1, {
                    "id": "helper", "kind": "function", "goal": "Define identity(datum)",
                    "responsibility_ids": ["U2"], "requirement_refs": ["R1"],
                })
                skeleton["blocks"][2]["depends_on"].append("helper")
                result.outputs[path] = json.dumps(skeleton)
            return result

    runner, _, task = make_workflow(tmp_path, runtime=HelperRTL(), max_attempts_per_task=1)
    if omit_function:
        with pytest.raises(WorkflowIncomplete):
            runner.run(task, end_stage="stage6", run_system_debug=False)
        diagnostic = (runner.root / "generate/metadata/fragments/dut.json").read_text()
        assert "Missing function implementation" in diagnostic
        assert ready_snapshot(runner.root) is None
    else:
        assert runner.run(task, end_stage="stage6", run_system_debug=False).status == "completed"
