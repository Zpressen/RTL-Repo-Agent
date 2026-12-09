from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from zerorepo.experiments import ablation, adapters, continuation, native_codex, runner
from zerorepo.experiments.common import atomic_json, config_fingerprint, protect_config, read_json, tree_fingerprint
from zerorepo.experiments.config import load_config


def test_ordered_ablation_uses_paired_artifacts_and_limits_attempts(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({"llm": {"model": "fake-model", "api_key": "test-only"}}))
    config = load_config(config_path)
    tasks = {}
    report = {"agents": {group: {"errors": []} for group in ablation.GROUPS}, "tasks": {}, "toolchain_bin": ""}
    for task in ablation.PILOT_TASKS:
        source = tmp_path / "dataset" / task
        verifier = source / "verify_test" / "task_verify.py"
        verifier.parent.mkdir(parents=True)
        verifier.write_text("# private verifier\n")
        spec = source / "spec.md"
        spec.write_text(task)
        tasks[task] = {"name": task, "directory": str(source), "spec": str(spec), "verifier": str(verifier), "top_module": task}
        report["tasks"][task] = {"errors": [], "reference_dir": str(source)}
    batch, credentials = runner.create_batch(config_path, config, tasks, list(ablation.GROUPS), 2, 1,
        tmp_path / "outputs", report, 0.01, 60, None, max_active_runs=4, ablation="repo")

    @contextmanager
    def fake_native(_state, _config, launch):
        yield launch["command"], {}, None

    def fake_adapter(state, _config, **kwargs):
        command = "native_repair" if kwargs.get("native_repair") else state["agent"]
        return {"command": [command], "env": {}, "stdin": None, "unmapped_parameters": {}}

    order = []
    verifications = []
    native_repairs = set()
    blocked_generation = "aes_cipher_top"
    retry_task = "aes_inv_cipher_top"
    always_fail = "sdc_controller"
    interrupted_final = False

    def fake_process(command, *, state, prefix, **kwargs):
        nonlocal interrupted_final
        directory = Path(state["directory"])
        workspace = directory / "workspace"
        task, group, repeat = (state[key] for key in ("task", "ablation_group", "repeat"))
        if "--plan" in command:
            plan = workspace / "plan"
            files = [*ablation.PLAN_FILES, f"stage3/modules/{task}/skeleton.json", f"stage3/modules/{task}/signal_index.json",
                     f"stage4/modules/{task}/tasks.json"]
            for file in files:
                atomic_json(plan / file, {"status": "pass", "module_order": [task], "repeat": repeat})
        elif "--generate" in command:
            if task == blocked_generation:
                return 1, ""
            merged = workspace / "generate/rtl"
            merged.mkdir(parents=True, exist_ok=True)
            (merged / f"{task}.v").write_text(f"module {task}; endmodule // Ours seed {repeat}")
        elif "_verify" in command:
            candidate, output = map(Path, command[-2:])
            verifications.append((group, task, repeat, prefix, tree_fingerprint(candidate)))
            if group == "ours_pg_codex_r" and task == "e203_ifu" and prefix == "verification_" and not interrupted_final:
                interrupted_final = True
                return 1, "interrupted"
            if prefix == "initial_":
                passed = task == "e203_exu_alu"
            else:
                passed = task != always_fail and (task != retry_task or repeat == 2)
            atomic_json(output / "evaluation.json", {"status": "pass" if passed else "fail",
                                                       "source_fingerprint": tree_fingerprint(candidate)})
        elif "_ablation_repair" in command:
            assert group == "ours_full"
            candidate = directory / "artifacts/initial_rtl"
            evidence = read_json(directory / "verification/initial/public/evaluation.json")
            assert evidence["status"] == "fail"
            atomic_json(directory / "verification/repair.json", {"status": "fixed", "debug_trials": 1,
                "generated_dir": str(candidate), "rtl_fingerprint": tree_fingerprint(candidate)})
        elif command == ["native_repair"]:
            assert group in ablation.NATIVE_REPAIR_GROUPS and prefix == "repair_"
            assert not state.get("in_place_resume")
            assert not state.get("continuation_session_id") and not state.get("output_limit_resume")
            assert tree_fingerprint(workspace / "rtl") == state["initial_rtl_fingerprint"]
            assert read_json(directory / "input/initial_evaluation.json")["status"] == "fail"
            ledger = read_json(Path(state["repair_budget_dir"]) / "budget.json")
            assert ledger["max_repairs"] == 30 and len(ledger["entries"]) == 1
            assert ledger["entries"][0]["fingerprint"] == state["initial_rtl_fingerprint"]
            native_repairs.add(group)
            (workspace / "rtl" / f"{task}.v").write_text(f"module {task}; endmodule // Native repair")
        elif command == ["codex"]:
            if group == "ours_p_codex_gr":
                assert tree_fingerprint(directory / "input/ours_plan") == state["plan_fingerprint"]
                if task == retry_task and repeat == 1:
                    state.update(in_place_resume=True, continuation_session_id="generation-session", output_limit_resume=True)
            (workspace / "rtl" / f"{task}.v").write_text(f"module {task}; endmodule // Codex {repeat}")
        else:
            raise AssertionError(command)
        return 0, ""

    def fake_worker(argv, **kwargs):
        state_path = Path(argv[-1])
        state = read_json(state_path)
        order.append((state["ablation_group"], state["task"], state["repeat"]))
        status = runner.worker(state_path)
        return SimpleNamespace(poll=lambda: status, returncode=status)

    monkeypatch.setattr(adapters, "prepare", fake_adapter)
    monkeypatch.setattr(native_codex, "isolated_experiment", fake_native)
    monkeypatch.setattr(runner, "run_process", fake_process)
    monkeypatch.setattr(runner, "process_identity", lambda: {})
    monkeypatch.setattr(runner.subprocess, "Popen", fake_worker)
    assert runner.schedule(batch, credentials) == 1
    assert interrupted_final
    assert not any(group in {"ours_p_codex_gr", "codex_full"} for group, _, _ in order)
    args = SimpleNamespace(config=None, action="resume", run_ids=None, dry_run=False)
    assert ablation.continue_ablation(args, batch) == 1
    assert native_repairs == ablation.NATIVE_REPAIR_GROUPS
    summary = read_json(batch / "summary.json")
    assert len(summary["ablation_results"]) == 20
    assert len(order) < 40
    assert [group for group, _, _ in order] == sorted((group for group, _, _ in order), key=list(ablation.GROUPS).index)
    recent = {(row["ablation_group"], row["task"], row["repeat"]): row for row in summary["runs"]}
    for repeat in (1, 2):
        ours = recent["ours_full", retry_task, repeat]
        repair = recent["ours_pg_codex_r", retry_task, repeat]
        generation = recent["ours_p_codex_gr", retry_task, repeat]
        assert repair["artifact_source_run_id"] == generation["artifact_source_run_id"] == ours["run_id"]
        assert repair["plan_fingerprint"] == generation["plan_fingerprint"] == ours["plan_fingerprint"]
        assert repair["initial_rtl_fingerprint"] == ours["initial_rtl_fingerprint"]
        assert repair["initial_evaluation_fingerprint"] == ours["initial_evaluation_fingerprint"]
        assert generation["initial_rtl_fingerprint"] != ours["initial_rtl_fingerprint"]
    assert recent["ours_pg_codex_r", blocked_generation, 1]["execution_status"] == "blocked"
    assert recent["ours_p_codex_gr", blocked_generation, 1]["evaluation_status"] == "pass"
    assert recent["ours_full", "e203_exu_alu", 2]["execution_status"] == "skipped"
    assert recent["ours_full", "e203_exu_alu", 1]["repair_budget_used"] == 0
    assert all(prefix != "initial_" for group, _, _, prefix, _ in verifications if group == "ours_pg_codex_r")
    assert any(group == "ours_pg_codex_r" and prefix == "verification_" for group, _, _, prefix, _ in verifications)
    previous = list(order)
    assert ablation.continue_ablation(args, batch) == 1
    assert order == previous


def test_fallback_and_interrupted_group_are_deterministic(tmp_path):
    states = {}
    for group in ablation.GROUPS:
        for repeat in (1, 2):
            name = f"{group}-{repeat}"
            directory = tmp_path / name
            directory.mkdir()
            states[name] = {"run_id": name, "directory": str(directory), "ablation_group": group,
                            "task": "one", "repeat": repeat, "execution_status": "queued", "evaluation_status": "not_run"}
    manifest = {"ablation_groups": list(ablation.GROUPS)}
    first = states["ours_full-1"]
    first["execution_status"] = "interrupted"
    assert ablation.eligible_runs(manifest, states) == set()
    first.update(execution_status="completed", evaluation_status="pass", plan_fingerprint="plan",
                 initial_rtl_fingerprint="rtl", initial_evaluation_fingerprint="initial", initial_evaluation_status="fail")
    selected = {name for name in states if name.startswith(("ours_pg_codex_r-", "ours_p_codex_gr-"))}
    assert ablation.eligible_runs(manifest, states, run_ids=selected) == {"ours_pg_codex_r-1"}
    assert states["ours_full-2"]["execution_status"] == "queued"
    assert states["ours_pg_codex_r-1"]["artifact_source_run_id"] == first["run_id"]
    assert "artifact_source_run_id" not in states["ours_p_codex_gr-1"]
    parallel = ablation.eligible_runs(manifest, states, run_ids=selected, parallel_groups=True)
    assert parallel == {"ours_pg_codex_r-1", "ours_p_codex_gr-1"}
    assert states["ours_p_codex_gr-1"]["artifact_source_run_id"] == first["run_id"]
    assert ablation.eligible_runs(manifest, states) == {"ours_pg_codex_r-1"}
    assert states["ours_full-2"]["execution_status"] == "skipped"
    states["ours_pg_codex_r-1"].update(execution_status="completed", evaluation_status="fail")
    assert ablation.eligible_runs(manifest, states) == {"ours_pg_codex_r-2"}
    assert states["ours_pg_codex_r-2"]["artifact_source_run_id"] == first["run_id"]


@pytest.mark.parametrize(("phase", "cause", "kind"), [
    ("planning", "API request failed: {'error_type': 'APIConnectionError'}", "model_transport"),
    ("generation", "API request stopped: reasoning_timeout; phase=reasoning; stage=stage5_codegen;",
     "model_reasoning_timeout"),
])
def test_ours_model_failure_interrupts_only_for_current_log_segment(tmp_path, monkeypatch, phase, cause, kind):
    from threading import Event

    error = f"[ERROR] ZeroRepo execution failed: {cause}\n"
    stderr = tmp_path / f"logs/{phase}_stderr.log"
    stderr.parent.mkdir()
    stderr.write_text(error)
    state_path = tmp_path / "experiment.json"
    first = {"run_id": "first", "directory": str(tmp_path), "ablation_group": "ours_full",
             "task": "dut", "repeat": 1, "resume_count": 1}
    if phase == "generation":
        plan = tmp_path / "artifacts/plan"
        plan.mkdir(parents=True)
        first["plan_fingerprint"] = tree_fingerprint(plan)
    launch = {"command": ["planner"], "env": {}}

    def fail_stage(*args, **kwargs):
        with stderr.open("a") as stream:
            stream.write(error)
        return 1, ""

    monkeypatch.setattr(runner, "run_process", fail_stage)
    assert ablation.run_stages(first, state_path, {"timeout_seconds": None}, {}, launch, Event(), []) == (1, "interrupted")
    assert first["verification_environment_error"]["kind"] == kind
    assert "ablation_design_failure" not in first
    first.update(execution_status="interrupted", evaluation_status="tool_error")
    second = {**first, "run_id": "second", "repeat": 2, "execution_status": "queued", "evaluation_status": "not_run"}
    assert ablation.eligible_runs({"ablation_groups": ["ours_full"]}, {"first": first, "second": second}) == set()
    assert second["execution_status"] == "queued"

    first.pop("verification_environment_error")
    monkeypatch.setattr(runner, "run_process", lambda *args, **kwargs: (1, ""))
    assert ablation.run_stages(first, state_path, {"timeout_seconds": None}, {}, launch, Event(), []) == (1, "")
    assert "ablation_design_failure" in first
    assert "verification_environment_error" not in first


def test_repo_recovery_upgrade_reuses_node_and_rejects_tampered_checkpoint(tmp_path, monkeypatch):
    from zerorepo.experiments import planner_upgrade
    from zerorepo.rtl_impl.module_planner.utils import execution
    from zerorepo.rtl_impl.planning_version import PLANNING_VERSION

    old_templates = planner_upgrade.REPO_FRAGMENT_RECOVERY_PREDECESSOR
    monkeypatch.setattr(execution, "template_fingerprint", lambda *args: old_templates)
    root, batch = tmp_path / "attempt", tmp_path / "batch"
    workspace = root / "workspace"
    state_dir = workspace / "plan/state"
    public = root / "input/rtl_dataset/dut"
    public.mkdir(parents=True)
    (public / "spec.md").write_text("Design specifications")
    atomic_json(state_dir / "planning_version.json", {"version": PLANNING_VERSION})
    desc = root / "descriptor.json"
    atomic_json(desc, {"snapshot": str(public), "input_fingerprint": tree_fingerprint(public)})
    original = execution.RequestExecutor(workspace, model={"model": "test"})
    inputs = {"version": PLANNING_VERSION, "context": {"block": "compute"}}
    with original.node("stage5_codegen", "dut", "fragment_compute", inputs) as node:
        node.state.candidate = {"code": "assign y = a;"}
        node.state.api_attempts = 2
        node.save()
    old_file = node.path
    state = {"run_id": "dut--ours_full--001", "ablation_group": "ours_full", "execution_status": "interrupted",
             "evaluation_status": "tool_error", "task": "dut", "directory": str(root), "task_descriptor": str(desc),
             "public_input_fingerprint": tree_fingerprint(public), "input_fingerprint": tree_fingerprint(public)}
    manifest = {"planning_version": PLANNING_VERSION}
    monkeypatch.setattr(execution, "template_fingerprint", lambda *args: "current")
    plan = planner_upgrade.repo_recovery_plan(manifest, [state], set())
    assert plan[state["run_id"]]["retained_nodes"] == 1
    planner_upgrade.activate_repo_recovery(batch, manifest, [state], plan)
    resumed = execution.RequestExecutor(workspace, model={"model": "test"})
    resumed.resume = True
    resumed.upgrade = read_json(state_dir / "planner_upgrade.json")
    with resumed.node("stage5_codegen", "dut", "fragment_compute", inputs) as node:
        assert node.restored and node.state.api_attempts == 2
        assert node.state.candidate == {"code": "assign y = a;"}
    tampered = read_json(old_file)
    tampered["candidate"] = {"code": "assign y = 0;"}
    atomic_json(old_file, tampered)
    with pytest.raises(ValueError, match="Invalid original planning checkpoint"):
        planner_upgrade.repo_recovery_plan(manifest, [state], set())


def test_disable_ours_timeout_resumes_same_attempt(tmp_path, monkeypatch):
    manifest = {"batch_id": "batch", "timeout_seconds": 9000, "config_source": str(tmp_path / "config.yaml"),
                "planning_version": runner.PLANNING_VERSION, "runs": []}
    config_path = Path(manifest["config_source"])
    config_path.write_text(yaml.safe_dump({"llm": {"model": "test", "api_key": "test-only"}}))
    manifest["config_fingerprint"] = config_fingerprint(load_config(config_path))
    state = {"run_id": "dut--ours_full--001", "ablation_group": "ours_full", "agent": "zerorepo",
             "task": "dut", "repeat": 1, "execution_status": "timed_out", "evaluation_status": "not_run",
             "ablation_phase": "generation", "started_at": 100, "segment_started_at": 200, "ended_at": 300,
             "elapsed_before_resume": 8900, "attempt": 1, "directory": str(tmp_path / "attempt")}
    public = Path(state["directory"]) / "input/rtl_dataset/dut"
    public.mkdir(parents=True)
    state["public_input_fingerprint"] = tree_fingerprint(public)
    second = {**state, "run_id": "dut--ours_full--002", "repeat": 2, "execution_status": "skipped",
              "started_at": None, "directory": str(tmp_path / "second")}
    monkeypatch.setattr(runner, "batch_states", lambda _: (manifest, [state, second]))
    scheduled = []
    monkeypatch.setattr(runner, "schedule", lambda *args, **kwargs: scheduled.append(True) or 0)
    args = SimpleNamespace(action="resume", config=None, run_ids=None, dry_run=False, no_ours_timeout=True)
    assert ablation.continue_ablation(args, tmp_path) == 0
    saved = read_json(Path(state["directory"]) / "experiment.json")
    assert saved["attempt"] == 1 and saved["execution_status"] == "queued"
    assert saved["elapsed_before_resume"] == 9000 and scheduled
    assert read_json(Path(second["directory"]) / "experiment.json")["execution_status"] == "queued"
    updated = read_json(tmp_path / "manifest.json")
    assert runner.attempt_timeout(updated, saved) is None
    assert runner.attempt_timeout(updated, {"ablation_group": "codex_full"}) == 9000


def test_resume_switches_legacy_repair_in_same_attempt(tmp_path, monkeypatch):
    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.safe_dump({"llm": {"model": "test", "api_key": "test-only"},
                                          "rtl_debug": {"backend": "codex"}}))
    manifest = {"batch_id": "batch", "config_source": str(config_file), "ours_timeout_disabled": True,
                "planning_version": runner.PLANNING_VERSION, "config_fingerprint": config_fingerprint(load_config(config_file))}
    root = tmp_path / "first"
    public = root / "input/rtl_dataset/dut"
    public.mkdir(parents=True)
    seed, evidence = ablation._initial_paths(root)
    seed.mkdir(parents=True)
    (seed / "dut.v").write_text("module dut; endmodule\n")
    atomic_json(evidence / "evaluation.json", {"status": "fail"})
    atomic_json(root / "workspace/debug/system/dut/legacy.json", {"candidate": "rejected"})
    atomic_json(root / "verification/repair.json", {"status": "error"})
    state = {"run_id": "dut--ours_full--001", "ablation_group": "ours_full", "agent": "zerorepo", "model": "test",
             "task": "dut", "repeat": 1, "ablation_attempt": 1,
             "attempt": 1, "directory": str(root), "execution_status": "timed_out", "evaluation_status": "not_run",
             "ablation_phase": "repair", "started_at": 1, "ended_at": 2, "repair_backend": "repo_react",
             "repair_budget_used": 3, "initial_evaluation_status": "fail", "initial_rtl_fingerprint": tree_fingerprint(seed),
             "initial_evaluation_fingerprint": tree_fingerprint(evidence), "public_input_fingerprint": tree_fingerprint(public)}
    second = {**state, "run_id": "dut--ours_full--002", "repeat": 2, "directory": str(tmp_path / "second"),
              "started_at": None, "execution_status": "skipped"}
    monkeypatch.setattr(runner, "batch_states", lambda _: (manifest, [state, second]))
    monkeypatch.setattr(runner, "schedule", lambda *args, **kwargs: 0)
    args = SimpleNamespace(action="resume", config=None, run_ids=None, dry_run=False)
    assert ablation.continue_ablation(args, tmp_path) == 0

    updated = read_json(root / "experiment.json")
    assert updated["execution_status"] == "queued" and updated["attempt"] == updated["repeat"] == 1
    assert updated["repair_backend"] == "codex_debug" and updated["repair_budget_used"] == 0
    assert not updated["ablation_resume_codex_repair"]
    archive = root / "artifacts/legacy_repo_react"
    assert read_json(archive / "workspace/debug/system/dut/legacy.json")["candidate"] == "rejected"
    assert read_json(archive / "verification/repair.json")["status"] == "error"
    assert not (root / "verification/repair.json").exists()
    assert tree_fingerprint(seed) == updated["initial_rtl_fingerprint"]
    assert tree_fingerprint(evidence) == updated["initial_evaluation_fingerprint"]
    assert read_json(tmp_path / "second/experiment.json")["execution_status"] == "queued"


def test_ablation_compiler_mounts_transitive_fixed_headers(tmp_path, monkeypatch):
    from zerorepo.rtl_impl import reference_isolation
    from zerorepo.rtl_impl.module_planner.utils.compiler_check import check_compiler

    task = "e203_ifu"
    public = tmp_path / "input/rtl_dataset" / task
    (public / "verify_test").mkdir(parents=True)
    fixed = public / "fixed_headers"
    fixed.mkdir()
    (fixed / "config.v").write_text("`define E203_PC_SIZE 32\n")
    (fixed / "e203_defines.v").write_text('`include "config.v"\n')
    (tmp_path / "runtime").mkdir()
    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.safe_dump({"llm": {"model": "test", "api_key": "test-only"}}))
    config = load_config(config_file)
    state = {"directory": str(tmp_path), "agent": "zerorepo", "ablation_group": "ours_full", "task": task,
             "batch_id": "test", "run_id": f"{task}--ours_full--001", "attempt": 1, "spec_name": "spec.md",
             "verifier_name": "test_verify.py", "task_descriptor": str(tmp_path / "task.json"),
             "python": config["experiments"]["python"]}
    launch = adapters.prepare(state, config)
    for key in (reference_isolation.ENVIRONMENT_FLAG, reference_isolation.COMPILER_HEADERS_ENV):
        monkeypatch.setenv(key, launch["env"][key])

    rtl = tmp_path / "workspace/generate/rtl"
    sibling = rtl / "unrelated.v"
    sibling.write_text("module unrelated; endmodule\n")
    result = check_compiler("module dut(output [`E203_PC_SIZE-1:0] result); assign result = 0; endmodule",
                            include_dirs=[rtl], headers=["e203_defines.v"], structure_fallback=True)
    assert result["status"] == "pass"
    assert str(rtl / "config.v") in result["execution"]["command"]
    assert str(sibling) not in result["execution"]["command"]
    assert b"[32-1:0]" in result["_preprocessed"][0]


def test_system_repair_consumes_frozen_initial_candidate(tmp_path, monkeypatch):
    from zerorepo.rtl_impl.debug_agent.system_debug_runner import SystemDebugRunner

    spec = tmp_path / "input/rtl_dataset/dut/spec.md"
    spec.parent.mkdir(parents=True)
    spec.write_text("## DUT specification\n")
    (spec.parent / "verify_test").mkdir()
    for name in ("runtime", "workspace/rtl"):
        (tmp_path / name).mkdir(parents=True)
    config = {"llm": {"model": "test-model", "api_key": "test-only"}, "rtl_debug": {"backend": "codex"}}
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(config))
    config = load_config(config_path)
    seed, evidence = ablation._initial_paths(tmp_path)
    seed.mkdir(parents=True)
    original = "module dut; endmodule\n"
    (seed / "dut.v").write_text(original)
    atomic_json(evidence / "evaluation.json", {"status": "fail", "message": "test failure", "mismatches": 3})
    plan = tmp_path / "artifacts/plan"
    atomic_json(plan / "stage1/requirements.json", [])
    state = {"agent": "zerorepo", "task": "dut", "ablation_group": "ours_full", "top_module": "dut", "batch_id": "test",
             "attempt": 1, "run_id": "dut--ours_full--001", "directory": str(tmp_path), "spec_name": "spec.md",
             "verifier_name": "test_verify.py", "python": config["experiments"]["python"], "task_descriptor": str(tmp_path / "task.json"),
             "plan_fingerprint": tree_fingerprint(plan), "config": str(config_path)}
    handoff = {"deferred": {"compute": {"status": "missing", "timeout_reason": "reasoning_timeout"}},
               "missing": ["compute"], "assembly_issues": [], "merge_accepted": False}
    atomic_json(tmp_path / "workspace/generate/metadata/handoff/dut.json", handoff)
    ablation._freeze_assembly_handoff(tmp_path, state)
    assert state["initial_contract_status"] == "unconfirmed" and state["deferred_fragment_count"] == 1
    state_path = tmp_path / "experiment.json"
    ablation.set_repair_budget(state, config)
    assert state["repair_backend"] == "codex_debug" and state["repair_budget_unit"] == "validated_candidates"
    atomic_json(state_path, state)
    launch = adapters.prepare(state, config)
    for key, value in protect_config(config)[1].items():
        monkeypatch.setenv(key, value)
    assert "--rtl-top-module" in launch["command"]

    def fake_repair(self, *, generated_dir, mismatch_count, **kwargs):
        assert self.config.backend == "codex"
        assert mismatch_count == 3
        assert "reasoning_timeout" in kwargs["spec_text"]
        assert (generated_dir / "dut.v").read_text() == original
        (generated_dir / "dut.v").write_text(original + "// repaired\n")
        self.codex_validation_trials = 1
        return True, 1

    monkeypatch.setattr(SystemDebugRunner, "_run_codex_debug", fake_repair)
    assert ablation.repair(state_path) == 0
    result = read_json(tmp_path / "verification/repair.json")
    assert result["status"] == "fixed"
    assert result["debug_trials"] == 1
    assert (seed / "dut.v").read_text() == original
    assert result["rtl_fingerprint"] == tree_fingerprint(Path(result["generated_dir"]))


@pytest.mark.parametrize(("diagnostic", "public_detail"), [
    ("%Error-PINNOTFOUND: private_testbench.sv:2:1: Pin not found: 'clk'", "%Error: DUT is missing port 'clk'"),
    ("%Error: private_testbench.sv:2:1: unpublished verifier diagnostic", ""),
])
def test_compile_errors_publish_only_safe_details(tmp_path, monkeypatch, diagnostic, public_detail):
    from zerorepo.experiments import verification

    candidate = tmp_path / "rtl"
    candidate.mkdir()
    (candidate / "dut.v").write_text("module dut; endmodule\n")
    descriptor = tmp_path / "task.json"
    atomic_json(descriptor, {"repo_ablation": True, "input_fingerprint": "fixture"})
    message = f"Verilator compilation failed:\n{diagnostic}"
    monkeypatch.setattr(verification, "prepare_module", lambda _: SimpleNamespace(verify_system=lambda _: (False, message)))
    result = verification.verify(descriptor, candidate, tmp_path / "output")
    assert result["status"] == "fail"
    evidence = verification.public_system_evaluation(result)
    assert evidence["failure_kind"] == "compile"
    assert evidence["message"].splitlines() == ["%Error: Verilator compilation failed"] + ([public_detail] if public_detail else [])
    assert "mismatches" not in evidence


@pytest.mark.parametrize(("group", "phase"), [("codex_full", "codex_full"), ("ours_p_codex_gr", "codex_generation")])
def test_resume_adopts_running_worker_and_continues_truncated_codex_turn(tmp_path, monkeypatch, group, phase):
    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.safe_dump({"llm": {"model": "test-model", "api_key": "test-only"}}))
    manifest = {"config_source": str(config_file), "config_fingerprint": config_fingerprint(load_config(config_file))}
    worker = {"pid": 42}
    live = {"run_id": "live", "worker_identity": worker, "execution_status": "running"}
    root = tmp_path / "truncated"
    public = root / "input/rtl_dataset/dut"
    public.mkdir(parents=True)
    (root / "logs").mkdir()
    (root / "logs/stdout.log").write_text(
        '{"type":"turn.failed","error":{"message":"Incomplete response returned, reason: max_output_tokens"}}\n')
    state = {"run_id": "truncated", "task": "dut", "repeat": 2, "attempt": 1, "ablation_group": group,
             "native_status": "error", "execution_status": "error", "evaluation_status": "fail", "directory": str(root),
             "public_input_fingerprint": tree_fingerprint(public), "ablation_phase": phase, "started_at": 1., "ended_at": 10.}
    if phase == "codex_generation":
        state["ablation_design_failure"] = "generation did not produce a complete handoff"
    resumed = []

    def fake_schedule(_batch, _credentials, *, lock_held, run_ids, adopt_workers, parallel_ablation):
        assert lock_held and parallel_ablation and run_ids == {"live", "truncated"} and adopt_workers == {"live": worker}
        resumed.append(read_json(root / "experiment.json"))
        return 0

    monkeypatch.setattr(runner, "batch_states", lambda _: (manifest, [live, state]))
    monkeypatch.setattr(ablation, "is_alive", lambda identity: identity == worker)
    monkeypatch.setattr(continuation, "codex_session", lambda _: "original-session")
    monkeypatch.setattr(runner, "schedule", fake_schedule)
    args = SimpleNamespace(action="resume", config=None, dry_run=False, run_ids=["truncated"], parallel_ablation=True)
    assert ablation.continue_ablation(args, tmp_path) == 0
    assert resumed[0]["execution_status"] == "queued"
    assert resumed[0]["evaluation_status"] == "not_run"
    assert resumed[0]["output_limit_resume"] and "ablation_design_failure" not in resumed[0]
    assert resumed[0]["continuation_session_id"] == "original-session"
    assert resumed[0]["resume_count"] == 1 and resumed[0]["attempt"] == 1 and resumed[0]["repeat"] == 2
    assert live["execution_status"] == "running"
