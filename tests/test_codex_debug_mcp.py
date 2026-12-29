from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import zerorepo.rtl_impl.codex_debug.session as session_module
import zerorepo.rtl_impl.codex_debug.runner as runner_module
from zerorepo.rtl_impl.codex_debug.mcp_server import mcp
from zerorepo.rtl_impl.codex_debug.runner import CodexDebugRunner
from zerorepo.rtl_impl.codex_debug.schemas import CodexDebugRunDescriptor
from zerorepo.rtl_impl.codex_debug.session import CodexDebugSession


INITIAL_RTL = "module top(input wire clk, output reg out); always @(posedge clk) out <= 1'b0; endmodule\n"
EDITED_RTL = "module top(input wire clk, output reg out); always @(posedge clk) out <= 1'b1; endmodule\n"
SECOND_EDIT = "module top(input wire clk, output reg out); always @(posedge clk) out <= ~out; endmodule\n"


class FakeReviewer:
    def __init__(self, output_dir: Path, results: list[tuple[bool, int, str]] | None = None) -> None:
        self.output_dir = output_dir
        self.results = list(
            results
            or [
                (
                    False,
                    1,
                    "Hint: Output out has 1 mismatches. First at time 20\nSummary:\n  system_verify: FAIL\n",
                )
            ]
        )
        self.calls = 0

    def review(self) -> tuple[bool, int, str]:
        index = min(self.calls, len(self.results) - 1)
        self.calls += 1
        self.output_dir.mkdir(parents=True, exist_ok=True)
        (self.output_dir / "wave.vcd").write_text(
            "$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! clk $end\n$upscope $end\n$enddefinitions $end\n#0\n0!\n",
            encoding="utf-8",
        )
        return self.results[index]


@pytest.fixture
def run_descriptor(tmp_path: Path) -> CodexDebugRunDescriptor:
    task_root = tmp_path / "visible"
    spec_root = task_root / "spec"
    merged_root = task_root / "merged"
    private_root = tmp_path / "private"
    debug_workdir = private_root / "artifacts"
    spec_root.mkdir(parents=True)
    merged_root.mkdir(parents=True)
    debug_workdir.mkdir(parents=True)
    (spec_root / "spec.md").write_text("# top\nout follows the planned behavior.\n", encoding="utf-8")
    (merged_root / "top.v").write_text(INITIAL_RTL, encoding="utf-8")
    return CodexDebugRunDescriptor(
        run_id="test-run",
        task_root=task_root,
        spec_root=spec_root,
        merged_root=merged_root,
        private_root=private_root,
        debug_workdir=debug_workdir,
        planner_module_name="top",
        top_module="top",
        top_rtl=merged_root / "top.v",
        spec_paths=[spec_root / "spec.md"],
        initial_mismatch_count=2,
        initial_sim_output=(
            "Hint: Output out has 2 mismatches. First at time 10\n"
            "Summary:\n  system_verify: FAIL\n"
        ),
        max_validation_trials=3,
    )


@pytest.fixture(autouse=True)
def isolated_codex_config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    codex_home = tmp_path / "source_codex_home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        'model = "base-model"\n', encoding="utf-8"
    )
    (codex_home / "proxy-a.config.toml").write_text(
        'model_provider = "test_proxy"\n'
        'model = "profile-model"\n'
        '[model_providers.test_proxy]\n'
        'name = "Test Proxy"\n'
        'base_url = "https://example.invalid/v1"\n'
        'env_key = "ZEROREPO_TEST_CODEX_API_KEY"\n'
        'requires_openai_auth = false\n'
        'wire_api = "responses"\n',
        encoding="utf-8",
    )
    # This is a test-only sentinel, not a credential.
    monkeypatch.setenv("ZEROREPO_TEST_CODEX_API_KEY", "test-key-present")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    return codex_home


@pytest.fixture
def debug_session(
    run_descriptor: CodexDebugRunDescriptor,
    monkeypatch: pytest.MonkeyPatch,
) -> CodexDebugSession:
    monkeypatch.setattr(session_module, "check_syntax", lambda *_args, **_kwargs: (True, "lint ok"))
    reviewer = FakeReviewer(run_descriptor.debug_workdir)
    session = CodexDebugSession(run_descriptor, reviewer=reviewer)
    yield session
    session.close()


def test_mcp_exposes_only_the_task_scoped_codex_debug_tools() -> None:
    async def collect() -> list[Any]:
        return await mcp.list_tools()

    tools = asyncio.run(collect())
    assert [tool.name for tool in tools] == [
        "query_rtl_memories", "read_rtl_memory", "record_memory_application",
        "read_module_semantics",
        "query_rtl_kg",
        "trace_signal_cause",
        "get_signal_investigation",
        "record_debug_hypothesis",
        "list_vcd_signals",
        "probe_vcd",
        "analyze_mismatch_conditions",
        "read_wave_observation",
        "read_debug_evidence",
        "run_check",
        "validate_rtl_changes",
        "get_debug_status",
    ]
    query = next(tool for tool in tools if tool.name == "query_rtl_kg")
    enum_values = query.inputSchema["properties"]["query_type"]["enum"]
    assert enum_values == [
        "module_interface",
        "module_instances",
        "instance_connections",
        "signal_drivers",
    ]


def test_kg_query_views_are_scoped_and_bounded(debug_session, monkeypatch):
    from zerorepo.rtl_impl.debug_agent.kg_result_view import MAX_KG_VIEW_BYTES
    from zerorepo.rtl_impl.debug_agent.tool_evidence import encode
    from zerorepo.rtl_impl.kg_agent import kg_query_templates as templates

    class Graph:
        def is_enabled(self):
            return True

        def query(self, template, params, limit):
            instances = [
                {"instance_name": "unrelated", "child_module": "sibling"},
                {"instance_name": "wanted", "child_module": "child",
                 "normalized_connections": [{"p": "clk", "x": "clock", "direction": "input", "width": "1",
                                             "target_uid": "internal_graph_identifier"}],
                 "child_ports": [{"name": "clk"}]},
            ]
            if template == templates.GET_MODULE_INTERFACE:
                rows = [{"module": "top", "ports": [
                    {"name": f"port_{n}", "attrs": '{"dir":"input","width_expr":"[7:0]","signed":false}'}
                    for n in range(250)
                ], "parameters": [{"name": "WIDTH", "attrs": {"value_short": "8"}}]}]
            elif template == templates.GET_CHILD_MODULE_CONTEXT:
                rows = instances
            elif template == templates.GET_INSTANCE_CONTEXT:
                assert params["instance_name"] in {"wanted", "missing"}
                rows = instances
            else:
                assert params["signal_name"] == "out"
                rows = [{"signal_name": "out", "drivers": [
                    {"kind": "Assign", "path": "top.v", "sl": 8, "el": 8, "attrs": {"rhs_short": "a ^ b"}}
                ]}]
            return {"rows": rows, "row_count": len(rows), "cypher": template, "summary": "verbose preview"}

    monkeypatch.setattr(debug_session.state, "kg_service", Graph())
    interface = debug_session.query_rtl_kg("module_interface", "top")
    port_row = interface["result"]["rows"][0]
    assert port_row["ports_count"] == 250 and interface["truncated"]
    assert port_row["ports"][0] == {"name": "port_0", "direction": "input", "width": "[7:0]", "signed": False}
    assert port_row["parameters"] == [{"name": "WIDTH", "value": "8"}]

    hierarchy = debug_session.query_rtl_kg("module_instances", "top")
    assert [row["instance_name"] for row in hierarchy["result"]["rows"]] == ["unrelated", "wanted"]
    assert all("connections" not in row and "child_ports" not in row for row in hierarchy["result"]["rows"])

    wiring = debug_session.query_rtl_kg("instance_connections", "top", instance_name="wanted")
    assert wiring["result"]["row_count"] == 1
    assert wiring["result"]["rows"][0]["connections"] == [
        {"port": "clk", "expression": "clock", "direction": "input", "width": "1"}
    ]
    raw = debug_session.read_debug_evidence(wiring["evidence_id"])
    raw_rows = json.loads(raw["content"])["result"]["rows"]
    assert [row["instance_name"] for row in raw_rows] == ["wanted"]
    assert raw_rows[0]["normalized_connections"][0]["target_uid"] == "internal_graph_identifier"
    missing = debug_session.query_rtl_kg("instance_connections", "top", instance_name="missing")
    assert missing["result"] == {"row_count": 0, "returned_rows": 0, "rows": []}

    drivers = debug_session.query_rtl_kg("signal_drivers", "top", signal_name="out")
    assert drivers["result"]["rows"][0]["drivers"] == [
        {"kind": "Assign", "path": "top.v", "sl": 8, "el": 8, "rhs_short": "a ^ b"}
    ]
    for payload in (interface, hierarchy, wiring, missing, drivers):
        assert len(encode(payload).encode()) <= MAX_KG_VIEW_BYTES
        assert "cypher" not in payload["result"]


def test_native_edit_evaluate_and_accept_advances_baseline(debug_session: CodexDebugSession) -> None:
    rtl_path = debug_session.merged_root / "top.v"
    rtl_path.write_text(EDITED_RTL, encoding="utf-8")

    blocked = debug_session.run_check("top_sim")
    assert blocked["status"] == "dirty_workspace_requires_validation"

    evaluated = debug_session.validate_rtl_changes(
        "evaluate",
        reason="Drive the expected value.",
        expected_effect="Reduce out mismatches.",
    )
    assert evaluated["status"] == "evaluated"
    assert evaluated["lint_pass"] is True
    assert evaluated["sim_completed"] is True
    assert evaluated["diff"]["modified"] == ["top.v"]
    candidate_id = evaluated["candidate_id"]
    assert debug_session.get_debug_status()["phase"] == "pending_validated"

    accepted = debug_session.validate_rtl_changes("accept", candidate_id=candidate_id)
    assert accepted["status"] == "accepted"
    assert accepted["baseline_revision"] == 1
    assert debug_session.get_debug_status()["phase"] == "clean_accepted"
    assert rtl_path.read_text(encoding="utf-8") == EDITED_RTL


def test_private_testbench_port_compile_error_reaches_mcp(run_descriptor, tmp_path, monkeypatch):
    from zerorepo.experiments.common import ROOT, SCRIPT, atomic_json, tree_fingerprint
    from zerorepo.experiments.verification import write_launcher
    from zerorepo.rtl_impl.codex_debug import mcp_server

    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    private_tb = snapshot / "private_testbench.sv"
    message = (
        "Verilator compilation failed:\n"
        f"%Error: {private_tb}:428:4: Instance attempts to connect to 'flush_pulse', but it is a variable\n"
        "  428 | .flush_pulse(unpublished_stimulus)\n"
        f"%Error: {private_tb}:429:6: unpublished verifier diagnostic\n"
    )
    verifier = snapshot / "verifier.py"
    verifier.write_text(
        "from pathlib import Path\n"
        "def verify_system(generated_dir):\n"
        "    Path('result.json').write_text('{\"status\": \"fail\"}')\n"
        f"    return False, {message!r}\n",
        encoding="utf-8",
    )
    task = tmp_path / "task.json"
    atomic_json(task, {"repo_ablation": True, "snapshot": str(snapshot), "verifier": str(verifier),
                       "input_fingerprint": tree_fingerprint(snapshot)})
    launcher = run_descriptor.private_root / "verify.py"
    write_launcher(launcher, task, sys.executable, SCRIPT, tmp_path / "history",
                   private_evidence=True, system_ablation=True)
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    monkeypatch.setattr(session_module, "check_syntax", lambda *_args, **_kwargs: (True, "lint ok"))
    descriptor = run_descriptor.model_copy(update={"verify_script": launcher})
    session = CodexDebugSession(descriptor)
    monkeypatch.setattr(mcp_server, "_SESSION", session)

    async def exercise():
        baseline = await mcp_server.run_check("top_sim")
        descriptor.top_rtl.write_text(EDITED_RTL, encoding="utf-8")
        candidate = await mcp_server.validate_rtl_changes("evaluate")
        return baseline, candidate

    try:
        baseline, candidate = asyncio.run(exercise())
        assert baseline["status"] == "ok"
        assert candidate["status"] == "evaluated"
        assert candidate["lint_pass"] is True
        assert candidate["sim_completed"] is False
        for result in (baseline, candidate):
            assert result["metrics_available"] is False
            assert result["mismatch_count"] is None
            assert result["sim_output_excerpt"].splitlines() == [
                "%Error: Verilator compilation failed",
                "%Error: DUT is missing port 'flush_pulse' (declared as an internal signal)",
            ]
    finally:
        session.close()


def test_codex_can_rollback_a_validated_candidate(debug_session: CodexDebugSession) -> None:
    rtl_path = debug_session.merged_root / "top.v"
    rtl_path.write_text(EDITED_RTL, encoding="utf-8")
    first = debug_session.validate_rtl_changes("evaluate")
    debug_session.validate_rtl_changes("accept", candidate_id=first["candidate_id"])

    rtl_path.write_text(SECOND_EDIT, encoding="utf-8")
    second = debug_session.validate_rtl_changes("evaluate")
    rolled_back = debug_session.validate_rtl_changes("rollback", candidate_id=second["candidate_id"])

    assert rolled_back["status"] == "rolled_back"
    assert rtl_path.read_text(encoding="utf-8") == EDITED_RTL
    assert debug_session.get_debug_status()["phase"] == "clean_accepted"


def test_investigation_is_revision_bound_and_rollback_restores_baseline(debug_session):
    baseline = debug_session.trace_signal_cause('top', 'out', time=10)
    identifier = baseline['investigation_id']
    assert debug_session.get_signal_investigation(identifier)['stale'] is False
    (debug_session.merged_root / 'top.v').write_text(EDITED_RTL)
    assert debug_session.get_signal_investigation(identifier)['stale'] is True
    assert debug_session.trace_signal_cause('top', 'out')['status'] == 'dirty_workspace_requires_validation'
    candidate = debug_session.validate_rtl_changes('evaluate')
    overlay = debug_session.query_rtl_kg('signal_drivers', 'top', 'out')
    assert overlay['structure_source'] == 'candidate_overlay'
    assert overlay['kg_revision']['stale_for_candidate'] is False
    assert debug_session.trace_signal_cause('top', 'out', investigation_id=identifier)['status'] == 'stale_investigation'
    trace = debug_session.trace_signal_cause('top', 'out', time=20)
    candidate_id = trace['investigation_id']
    assert candidate_id != identifier
    assert trace['revision']['candidate_id'] == candidate['candidate_id']
    debug_session.validate_rtl_changes('rollback', candidate['candidate_id'])
    assert debug_session.get_debug_status()['investigation']['investigation_id'] == identifier
    assert debug_session.get_signal_investigation(identifier)['stale'] is False
    assert debug_session.get_signal_investigation(candidate_id)['stale'] is True


def test_investigation_survives_restart_without_resetting_trials(debug_session):
    trace = debug_session.trace_signal_cause('top', 'out')
    descriptor = debug_session.descriptor
    reviewer = debug_session.reviewer
    debug_session.close()
    restored = CodexDebugSession(descriptor, reviewer=reviewer)
    try:
        assert restored.get_debug_status()['investigation']['investigation_id'] == trace['investigation_id']
        assert restored.get_signal_investigation(trace['investigation_id'])['stale'] is False
        assert restored.get_signal_investigation('../../secret')['status'] == 'not_found'
        assert restored.validation_trials == debug_session.validation_trials
    finally:
        restored.close()


def test_accept_rejects_candidate_changed_after_evaluation(debug_session: CodexDebugSession) -> None:
    rtl_path = debug_session.merged_root / "top.v"
    rtl_path.write_text(EDITED_RTL, encoding="utf-8")
    result = debug_session.validate_rtl_changes("evaluate")
    rtl_path.write_text(SECOND_EDIT, encoding="utf-8")

    stale = debug_session.validate_rtl_changes("accept", candidate_id=result["candidate_id"])
    assert stale["status"] == "stale_candidate"
    assert debug_session.get_debug_status()["phase"] == "dirty_unvalidated"


def test_lint_failure_keeps_candidate_for_codex_retry(
    run_descriptor: CodexDebugRunDescriptor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lint_results = iter([(False, "syntax error"), (True, "lint ok")])
    monkeypatch.setattr(session_module, "check_syntax", lambda *_args, **_kwargs: next(lint_results))
    session = CodexDebugSession(run_descriptor, reviewer=FakeReviewer(run_descriptor.debug_workdir))
    try:
        rtl_path = session.merged_root / "top.v"
        rtl_path.write_text(EDITED_RTL, encoding="utf-8")
        first = session.validate_rtl_changes("evaluate")
        assert first["status"] == "lint_failed"
        assert session.list_vcd_signals()["status"] == "candidate_dynamic_evidence_unavailable"

        rtl_path.write_text(SECOND_EDIT, encoding="utf-8")
        second = session.validate_rtl_changes("evaluate")
        assert second["candidate_id"] == first["candidate_id"]
        assert second["candidate_revision"] == 2
        assert second["lint_pass"] is True
    finally:
        session.close()


def test_empty_diff_does_not_consume_validation_budget(debug_session: CodexDebugSession) -> None:
    result = debug_session.validate_rtl_changes("evaluate")
    assert result["status"] == "no_changes"
    assert debug_session.validation_trials == 0


def test_non_rtl_file_or_symlink_is_rejected_and_baseline_restored(debug_session: CodexDebugSession) -> None:
    bad_file = debug_session.merged_root / "notes.txt"
    bad_file.write_text("not rtl", encoding="utf-8")
    rejected = debug_session.validate_rtl_changes("evaluate")
    assert rejected["status"] == "security_violation"
    assert rejected["restored"] is True
    assert not bad_file.exists()
    assert (debug_session.merged_root / "top.v").read_text(encoding="utf-8") == INITIAL_RTL

    outside = debug_session.private_root / "outside.v"
    outside.write_text(EDITED_RTL, encoding="utf-8")
    (debug_session.merged_root / "escape.v").symlink_to(outside)
    symlink_rejected = debug_session.validate_rtl_changes("evaluate")
    assert symlink_rejected["status"] == "security_violation"
    assert not (debug_session.merged_root / "escape.v").exists()


def test_changed_spec_aborts_validation(debug_session: CodexDebugSession) -> None:
    (debug_session.spec_root / "spec.md").write_text("tampered", encoding="utf-8")
    (debug_session.merged_root / "top.v").write_text(EDITED_RTL, encoding="utf-8")
    result = debug_session.validate_rtl_changes("evaluate")
    assert result["status"] == "security_violation"
    assert "spec" in result["reason"]


def test_semantics_response_hides_server_side_artifact_paths(debug_session: CodexDebugSession) -> None:
    hidden = debug_session.private_root / "planning" / "module_plan.json"
    debug_session.tools.read_module_semantics = lambda *_args, **_kwargs: {  # type: ignore[method-assign]
        "status": "ok",
        "source": "planning_kg",
        "provenance": {"output_root": str(hidden.parent), "artifact_paths": {"plan": str(hidden)}},
        "plan_subtasks": [{"id": "T1", "text": "repair output timing"}],
    }
    result = debug_session.read_module_semantics("top")
    serialized = json.dumps(result)
    assert "output_root" not in serialized
    assert "artifact_paths" not in serialized
    assert str(debug_session.private_root) not in serialized
    assert result["plan_subtasks"][0]["id"] == "T1"


def test_close_fails_closed_and_restores_unresolved_edit(debug_session: CodexDebugSession) -> None:
    rtl_path = debug_session.merged_root / "top.v"
    rtl_path.write_text(EDITED_RTL, encoding="utf-8")
    debug_session.close()
    assert rtl_path.read_text(encoding="utf-8") == INITIAL_RTL


def test_dirty_workspace_can_rollback_without_an_evaluated_candidate(debug_session: CodexDebugSession) -> None:
    rtl_path = debug_session.merged_root / "top.v"
    rtl_path.write_text(EDITED_RTL, encoding="utf-8")
    result = debug_session.validate_rtl_changes("rollback")
    assert result["status"] == "rolled_back"
    assert rtl_path.read_text(encoding="utf-8") == INITIAL_RTL


def test_initial_trace_is_advisory_and_does_not_block_validation(debug_session: CodexDebugSession) -> None:
    trace_report_path = debug_session.debug_workdir / "trace_report.json"
    assert trace_report_path.is_file()
    trace_report = json.loads(trace_report_path.read_text(encoding="utf-8"))
    assert trace_report.get("runtime_top_module") == "top" or "trace_error" in trace_report

    debug_session.required_initial_trace = {
        "module_name": "top",
        "signal_name": "out",
        "time": 10,
        "expected_value": "1",
    }
    debug_session.initial_trace_completed = False
    rtl_path = debug_session.merged_root / "top.v"
    rtl_path.write_text(EDITED_RTL, encoding="utf-8")
    evaluated = debug_session.validate_rtl_changes("evaluate")
    assert evaluated["status"] == "evaluated"
    assert debug_session.validation_trials == 1
    debug_session.validate_rtl_changes("rollback", candidate_id=evaluated["candidate_id"])

    debug_session.tools.trace_signal_cause = lambda *_args, **_kwargs: {"status": "static_only"}  # type: ignore[method-assign]
    traced = debug_session.trace_signal_cause("top", "out", 10, "1")
    assert traced["initial_trace_hint"]["status"] == "observed"


def test_readonly_calls_are_statistics_without_a_hard_limit(debug_session: CodexDebugSession) -> None:
    for _ in range(40):
        result = debug_session.get_debug_status()
        assert result["status"] == "ok"
    status = debug_session.get_debug_status()
    assert status["budgets"]["readonly_calls"] == 41
    assert "max_readonly_calls" not in status["budgets"]


def test_session_restores_counters_and_accepted_evidence_across_mcp_restarts(
    run_descriptor: CodexDebugRunDescriptor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module, "check_syntax", lambda *_args, **_kwargs: (True, "lint ok"))
    first = CodexDebugSession(run_descriptor, reviewer=FakeReviewer(run_descriptor.debug_workdir))
    rtl_path = first.merged_root / "top.v"
    rtl_path.write_text(EDITED_RTL, encoding="utf-8")
    evaluated = first.validate_rtl_changes("evaluate")
    first.validate_rtl_changes("accept", candidate_id=evaluated["candidate_id"])
    first.get_debug_status()
    first.close()

    second = CodexDebugSession(run_descriptor, reviewer=FakeReviewer(run_descriptor.debug_workdir))
    try:
        status = second.get_debug_status()
        assert status["baseline_revision"] == 1
        assert status["budgets"]["validation_trials"] == 1
        assert status["budgets"]["accepted_actions"] == 1
        assert status["budgets"]["readonly_calls"] == 2
        assert rtl_path.read_text(encoding="utf-8") == EDITED_RTL
    finally:
        second.close()


def test_session_rejects_corrupt_or_mismatched_persistent_state(
    run_descriptor: CodexDebugRunDescriptor,
) -> None:
    first = CodexDebugSession(run_descriptor, reviewer=FakeReviewer(run_descriptor.debug_workdir))
    first.close()
    state_path = run_descriptor.private_root / "session_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["run_id"] = "different-run"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(ValueError, match="another run"):
        CodexDebugSession(run_descriptor, reviewer=FakeReviewer(run_descriptor.debug_workdir))


def test_validation_budget_exhaustion_requires_rollback(
    run_descriptor: CodexDebugRunDescriptor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    descriptor = run_descriptor.model_copy(update={"max_validation_trials": 1})
    monkeypatch.setattr(session_module, "check_syntax", lambda *_args, **_kwargs: (True, "lint ok"))
    session = CodexDebugSession(descriptor, reviewer=FakeReviewer(descriptor.debug_workdir))
    try:
        rtl_path = session.merged_root / "top.v"
        rtl_path.write_text(EDITED_RTL, encoding="utf-8")
        first = session.validate_rtl_changes("evaluate")
        assert first["status"] == "evaluated"
        rtl_path.write_text(SECOND_EDIT, encoding="utf-8")
        exhausted = session.validate_rtl_changes("evaluate")
        assert exhausted["status"] == "validation_budget_exhausted"
        assert session.validate_rtl_changes("rollback")["status"] == "rolled_back"
    finally:
        session.close()


def _write_parent_verifier(path: Path) -> None:
    path.write_text(
        "from pathlib import Path\n"
        "def verify_system(generated_dir):\n"
        "    text = Path(generated_dir, 'top.v').read_text()\n"
        "    ok = \"1'b1\" in text\n"
        "    return ok, ('PASS' if ok else 'FAIL')\n",
        encoding="utf-8",
    )


def test_codex_runner_accepts_only_mcp_committed_baseline(
    run_descriptor: CodexDebugRunDescriptor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verifier = run_descriptor.private_root.parent / "verify.py"
    _write_parent_verifier(verifier)
    descriptor = run_descriptor.model_copy(update={"verify_script": verifier})
    monkeypatch.setattr(session_module, "check_syntax", lambda *_args, **_kwargs: (True, "lint ok"))
    runner = CodexDebugRunner(timeout=10)

    def fake_process(
        _command: list[str],
        *,
        cwd: Path,
        tee_path: Path | None = None,
        process_env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> tuple[int, bool, str, str]:
        assert cwd == descriptor.task_root
        assert tee_path == descriptor.private_root / "codex_trace_episode_001.jsonl"
        assert timeout is not None and timeout > 0
        assert process_env is not None
        private_codex_home = Path(process_env["CODEX_HOME"])
        assert private_codex_home == descriptor.private_root / "codex_home"
        assert (private_codex_home / "config.toml").is_file()
        assert (private_codex_home / "proxy-a.config.toml").is_file()
        assert not (private_codex_home / "auth.json").exists()
        session = CodexDebugSession(
            descriptor,
            reviewer=FakeReviewer(
                descriptor.debug_workdir,
                results=[(True, 0, "Summary:\n  system_verify: PASS\n")],
            ),
        )
        descriptor.top_rtl.write_text(EDITED_RTL, encoding="utf-8")
        evaluated = session.validate_rtl_changes("evaluate")
        session.validate_rtl_changes("accept", candidate_id=evaluated["candidate_id"])
        session.close()
        return 0, False, '{"type":"agent_message"}\n', ""

    monkeypatch.setattr(runner, "_run_process", fake_process)
    result = runner.run(descriptor)
    assert result.is_pass is True
    assert result.action_calls == 1
    assert result.patch_attempts == 1
    assert descriptor.top_rtl.read_text(encoding="utf-8") == EDITED_RTL


def test_local_reference_isolation_keeps_mcp_available(run_descriptor, monkeypatch):
    from zerorepo.rtl_impl import reference_isolation
    from zerorepo.rtl_impl.codex_debug.local_bridge import CLIENT, SOCKET_PATH, serve_mcp

    if not shutil.which("bwrap"):
        pytest.skip("Linux bubblewrap is required")
    monkeypatch.setenv(reference_isolation.ENVIRONMENT_FLAG, reference_isolation.POLICY)
    descriptor = run_descriptor.private_root / "run_descriptor.json"
    CodexDebugRunner._write_descriptor(descriptor, run_descriptor)
    reference = run_descriptor.private_root / "hidden_ref.sv"
    reference.write_text("unpublished reference")
    cwd = run_descriptor.task_root
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    probe = ["/bin/sh", "-ec", 'test -r "$1"; test ! -w "$1"; test ! -e "$2"; '
             '! ln -s "$2" "$3/alias.v"; printf generated > "$3/probe.v"', "probe",
             str(run_descriptor.spec_paths[0]), str(reference), str(run_descriptor.merged_root)]
    argv, child_env = reference_isolation.native_command(
        probe, cwd=cwd, env=env, read_only=(run_descriptor.spec_root,), writable=(run_descriptor.merged_root,),
    )
    result = subprocess.run(argv, cwd=cwd, env=child_env, capture_output=True, timeout=10)
    if result.returncode and b'NETLINK_ROUTE' in result.stderr:
        pytest.skip('Host sandbox prevents creating an isolated network namespace')
    result.check_returncode()
    (run_descriptor.merged_root / "probe.v").unlink()

    async def check_mcp(address):
        argv, child_env = reference_isolation.native_command(
            ["/usr/bin/python3", "-I", "-c", CLIENT, SOCKET_PATH], cwd=cwd, env=env,
            read_only=(run_descriptor.spec_root,), writable=(run_descriptor.merged_root,),
            mounts=((address, SOCKET_PATH),),
        )
        params = StdioServerParameters(command=argv[0], args=argv[1:], cwd=str(cwd), env=child_env)
        async with stdio_client(params) as (incoming, outgoing), ClientSession(incoming, outgoing) as rpc:
            await rpc.initialize()
            reply = await rpc.call_tool("get_debug_status", {})
            assert not reply.isError
            assert reply.structuredContent["run_id"] == "test-run"
            assert "unpublished reference" not in str(reply)

    try:
        with serve_mcp(descriptor, cwd, env) as address:
            assert (run_descriptor.private_root / "session_state.json").is_file()
            asyncio.run(asyncio.wait_for(check_mcp(address), 15))
    except PermissionError as exc:
        pytest.skip(f"Host sandbox prevents Unix socket binding: {exc}")


@pytest.mark.parametrize('extra_url', [
    'http://127.0.0.1:18957/v1',
    'https://api.deepseek.com',
])
def test_isolated_provider_bridge_refuses_competing_model_address(tmp_path, extra_url):
    from zerorepo.rtl_impl.codex_debug import provider_bridge

    command = ['codex', 'exec', '-c', 'model_providers.test.base_url=' + json.dumps(extra_url)]
    with pytest.raises(provider_bridge.RelayConfigurationError, match='exactly one local relay'):
        with provider_bridge.isolated_codex(command, provider='test', base_url='http://127.0.0.1:1',
                                            model='test', api_key='fixture', offset=2, cwd=tmp_path, env={}):
            pytest.fail('Must reject conflicting configuration before starting Codex')


@pytest.mark.parametrize('statuses, expected', [([None, 503, 200], 200), ([401], 401), ([503, 503, 503], 503)])
def test_provider_recovery_retries_pre_response_failures_only(tmp_path, monkeypatch, statuses, expected):
    import http.client
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import socket
    from threading import Thread

    from zerorepo.rtl_impl.codex_debug import provider_bridge

    requests = []
    observed = []

    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            status = statuses[len(requests)]
            requests.append(status)
            if status is not None:
                self.send_response(status)
                self.end_headers()

    monkeypatch.setattr(provider_bridge, 'RETRY_DELAYS', (0, 0))
    with HTTPServer(('127.0.0.1', 0), Upstream) as upstream:
        thread = Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        try:
            with provider_bridge.serve_provider(f'http://127.0.0.1:{upstream.server_port}/v1', 'model', 'key',
                    observer=lambda *event: observed.append(event), recovery_dir=tmp_path) as address:
                with socket.socket(socket.AF_UNIX) as relay:
                    relay.settimeout(5)
                    relay.connect(str(address))
                    connection = http.client.HTTPConnection('localhost')
                    connection.sock = relay
                    connection.request('POST', '/v1/responses', body='{"model":"model"}',
                                       headers={'Authorization': 'Bearer ' + provider_bridge.LOCAL_KEY})
                    response = connection.getresponse()
                    assert response.status == expected
                    response.read()
        finally:
            upstream.shutdown()
            thread.join()
    assert requests == statuses
    assert observed == {200: [('response', None)], 401: [('upstream_auth_failed', 401)],
                        503: [('upstream_unavailable', 503)]}[expected]


def test_provider_recovery_shares_one_probe_across_relays(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from zerorepo.rtl_impl.codex_debug.provider_bridge import ProviderRecovery

    first = ProviderRecovery(tmp_path)
    second = ProviderRecovery(tmp_path)
    waiting = Event()
    admitted = Event()

    def follow():
        waiting.set()
        with second.admit() as probing:
            admitted.set()
            return probing

    first.settled(False, False, 0)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with first.admit() as probing:
            assert probing
            future = pool.submit(follow)
            assert waiting.wait(1)
            assert not admitted.wait(.1)
            first.settled(probing, True, 0)
        assert future.result(timeout=2) is False


def test_isolated_provider_bridge_rejects_outside_network_and_hosted_tools(tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from zerorepo.rtl_impl import reference_isolation
    from zerorepo.rtl_impl.codex_debug import provider_bridge

    if not shutil.which('bwrap'):
        pytest.skip('Linux bubblewrap is required')
    requests = []

    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append((self.path, self.headers.get('Authorization')))
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            self.wfile.write(b'data: local mock endpoint\n\n')

    try:
        upstream = ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
    except PermissionError as exc:
        pytest.skip(f'Host sandbox prevents binding the mock model endpoint: {exc}')

    probe = '''
import json, socket, sys, urllib.error, urllib.request
with socket.socket() as connection:
    connection.settimeout(2)
    assert connection.connect_ex(('127.0.0.1', int(sys.argv[1]))) != 0
with open('/proc/net/route') as routes:
    assert all(line.split()[1] != '00000000' for line in list(routes)[1:])
url, key = sys.argv[2:]
def call(path, model, tools):
    request = urllib.request.Request(url + path, data=json.dumps(dict(model=model, tools=tools)).encode(),
                                     headers={'Authorization': 'Bearer ' + key})
    with urllib.request.urlopen(request, timeout=5) as result:
        return result.read()
for path, model, tools, expected in [('/arbitrary', 'mock-model', [], 404),
    ('/responses', 'another-model', [], 400), ('/responses', 'mock-model', [{'type':'web_search'}], 400)]:
    try:
        call(path, model, tools)
        raise AssertionError('Unexpected request allowed')
    except urllib.error.HTTPError as error:
        assert error.code == expected
assert call('/responses', 'mock-model', [{'type':'function'}]) == b'data: local mock endpoint\\n\\n'
'''
    thread = Thread(target=upstream.serve_forever, daemon=True)
    thread.start()
    try:
        with provider_bridge.serve_provider(f'http://127.0.0.1:{upstream.server_port}/upstream',
                                            'mock-model', 'host-only-fixture-key') as address:
            cmd, env = reference_isolation.native_command(
                ['/usr/bin/python3', '-I', '-c', probe, str(upstream.server_port),
                 provider_bridge.BASE_URL, provider_bridge.LOCAL_KEY], cwd=tmp_path, env=os.environ,
                writable=(tmp_path,), mounts=((address, provider_bridge.SOCKET_PATH),),
                launcher=('/usr/bin/python3', '-I', '-c', provider_bridge.CLIENT,
                          provider_bridge.SOCKET_PATH, str(provider_bridge.PORT)),
            )
            result = subprocess.run(cmd, env=env, timeout=15, capture_output=True, check=True)
            assert not result.stderr
    finally:
        upstream.shutdown()
        upstream.server_close()
        thread.join()
    assert requests == [('/upstream/responses', 'Bearer host-only-fixture-key')]


def test_codex_command_uses_only_run_scoped_mcp_and_workspace(
    run_descriptor: CodexDebugRunDescriptor,
) -> None:
    runner = CodexDebugRunner(codex_bin="codex-test", profile="proxy-a", model="debug-model")
    descriptor_path = run_descriptor.private_root / "descriptor.json"
    last_message = run_descriptor.private_root / "last.txt"
    command = runner.build_command(run_descriptor, descriptor_path, last_message, "debug")
    rendered = "\n".join(command)
    assert command[:2] == ["codex-test", "exec"]
    assert "--ephemeral" not in command
    assert "--profile" in command and "proxy-a" in command
    assert "--ignore-user-config" not in command
    assert 'forced_login_method="api"' in command
    assert "workspace-write" in command
    assert str(run_descriptor.task_root) in command
    assert "mcp_servers.zerorepo_rtl_debug.command" in rendered
    assert "mcp_servers.zerorepo_rtl_debug.enabled_tools" in rendered
    assert "mcp_servers.zerorepo_rtl_debug.env.PYTHONPATH" in rendered
    assert (
        f"mcp_servers.zerorepo_rtl_debug.startup_timeout_sec="
        f"{run_descriptor.verifier_timeout + 60}"
    ) in rendered
    multi_index = command.index("multi_agent")
    assert command[multi_index - 1] == "--disable"
    assert "--model" not in command


def test_codex_multi_agent_and_resume_command_are_explicitly_configured(
    run_descriptor: CodexDebugRunDescriptor,
) -> None:
    runner = CodexDebugRunner(codex_bin="codex-test", multi_agent=True)
    descriptor_path = run_descriptor.private_root / "descriptor.json"
    last_message = run_descriptor.private_root / "last.txt"
    initial = runner.build_command(run_descriptor, descriptor_path, last_message, "debug")
    resume = runner.build_resume_command(
        run_descriptor,
        descriptor_path,
        last_message,
        "session-123",
        "continue",
    )
    initial_index = initial.index("multi_agent")
    resume_index = resume.index("multi_agent")
    assert initial[initial_index - 1] == "--enable"
    assert resume[resume_index - 1] == "--enable"
    assert resume[:3] == ["codex-test", "exec", "resume"]
    expected_startup_timeout = (
        f"mcp_servers.zerorepo_rtl_debug.startup_timeout_sec="
        f"{run_descriptor.verifier_timeout + 60}"
    )
    assert expected_startup_timeout in initial
    assert expected_startup_timeout in resume
    assert "--profile" not in resume
    assert "--ephemeral" not in resume
    assert resume[-2:] == ["session-123", "continue"]


@pytest.mark.parametrize('policy', ['free', 'kg_guided'])
@pytest.mark.parametrize("output_limited", [False, True])
def test_codex_runner_resumes_same_session_until_accepted_baseline_passes(
    run_descriptor: CodexDebugRunDescriptor,
    monkeypatch: pytest.MonkeyPatch,
    policy: str,
    output_limited: bool,
) -> None:
    verifier = run_descriptor.private_root.parent / "verify.py"
    _write_parent_verifier(verifier)
    descriptor = run_descriptor.model_copy(update={"verify_script": verifier, 'diagnosis_policy': policy})
    monkeypatch.setattr(session_module, "check_syntax", lambda *_args, **_kwargs: (True, "lint ok"))
    runner = CodexDebugRunner(timeout=10)
    commands: list[list[str]] = []

    def fake_process(
        command: list[str],
        *,
        cwd: Path,
        timeout: float | None = None,
        **_kwargs: object,
    ) -> tuple[int, bool, str, str]:
        del cwd, timeout
        commands.append(command)
        current = CodexDebugSession.from_descriptor_path(
            descriptor.private_root / "run_descriptor.json",
            reviewer=FakeReviewer(
                descriptor.debug_workdir,
                results=[(True, 0, "Summary:\n  system_verify: PASS\n")],
            ),
        )
        try:
            if len(commands) == 1 and output_limited:
                descriptor.top_rtl.write_text(SECOND_EDIT, encoding="utf-8")
                return 1, False, (
                    '{"type":"thread.started","thread_id":"session-123"}\n'
                    '{"type":"turn.failed","error":{"message":"Incomplete response returned, reason: max_output_tokens"}}\n'
                ), ""
            if len(commands) == 2:
                assert descriptor.top_rtl.read_text(encoding="utf-8") == INITIAL_RTL
                descriptor.top_rtl.write_text(EDITED_RTL, encoding="utf-8")
                evaluated = current.validate_rtl_changes("evaluate")
                current.validate_rtl_changes("accept", candidate_id=evaluated["candidate_id"])
        finally:
            current.close()
        return 0, False, '{"type":"thread.started","thread_id":"session-123"}\n', ""

    monkeypatch.setattr(runner, "_run_process", fake_process)
    result = runner.run(descriptor)
    assert result.is_pass is True
    assert len(commands) == 2
    assert commands[1][:3] == ["codex", "exec", "resume"]
    assert commands[1][-2] == "session-123"
    assert ("previous response reached its output token limit" in commands[1][-1]) == output_limited
    assert result.patch_attempts == 1
    for command in commands:
        prompt = command[-1]
        assert prompt.index("1. Start from one blocker.") < prompt.index("2. Read the smallest evidence")
        assert prompt.index("2. Read the smallest evidence") < prompt.index("3. Repair one cause or a group of related failures")
        assert "across modules if needed" in prompt
        assert 'validate_rtl_changes(action="evaluate")' in prompt
        assert ('Graph-guided investigation:' in command[-1]) == (policy == 'kg_guided')
        if policy == 'kg_guided':
            assert 'Current investigation:' in command[-1]
            assert 'investigation_' in command[-1]
            assert str(descriptor.private_root) not in command[-1]
    status = json.loads((descriptor.private_root / "debug_status.json").read_text(encoding="utf-8"))
    assert status["codex_runtime"] == {
        "session_id": "session-123",
        "episode": 2,
        "resumed": True,
    }


def test_codex_episode_guidance_keeps_only_one_investigation_frontier(run_descriptor):
    descriptor = run_descriptor.model_copy(update={
        "diagnosis_policy": "kg_guided", "verification_backend": "trusted_case",
    })
    large_excerpt = "large RTL excerpt " * 200
    status = {
        "phase": "clean_accepted",
        "latest": {"verification_status": "fail", "mismatch_count": 3, "extra": large_excerpt},
        "budgets": {"remaining_validation_trials": 29},
        "investigation": {
            "investigation_id": "current-investigation",
            "method_status": "active",
            "stale": False,
            "frontier": [
                {"module": "top", "signal": "first_signal", "time": 10, "excerpt": large_excerpt},
                {"module": "top", "signal": "second_signal", "time": 11},
            ],
            "code_candidates": [{"code_excerpt": large_excerpt}],
        },
    }

    guidance = "\n".join(CodexDebugRunner._episode_guidance(descriptor, status))

    assert "current-investigation" in guidance
    assert "first_signal" in guidance
    assert "second_signal" not in guidance
    assert "large RTL excerpt" not in guidance
    assert '"remaining_validation_trials": 29' in guidance


@pytest.mark.parametrize("timeout_seconds", [10, 0])
def test_codex_runner_shares_one_wall_clock_deadline_across_resumes(
    run_descriptor: CodexDebugRunDescriptor,
    monkeypatch: pytest.MonkeyPatch,
    timeout_seconds: int,
) -> None:
    verifier = run_descriptor.private_root.parent / "verify.py"
    verifier.write_text("def verify_system(_generated_dir):\n    return False, 'FAIL'\n", encoding="utf-8")
    descriptor = run_descriptor.model_copy(update={"verify_script": verifier})
    ticks = iter([100.0, 102.0, 106.0])
    monkeypatch.setattr(runner_module.time, "monotonic", lambda: next(ticks))
    runner = CodexDebugRunner(timeout=timeout_seconds)
    episode_timeouts: list[float | None] = []

    def fake_process(
        _command: list[str],
        *,
        timeout: float | None = None,
        **_kwargs: object,
    ) -> tuple[int, bool, str, str]:
        episode_timeouts.append(timeout)
        if len(episode_timeouts) == 1:
            session = CodexDebugSession.from_descriptor_path(
                descriptor.private_root / "run_descriptor.json",
                reviewer=FakeReviewer(descriptor.debug_workdir),
            )
            session.close()
            return 0, False, '{"type":"thread.started","thread_id":"session-123"}\n', ""
        return (0, True, '{"type":"thread.started","thread_id":"session-123"}\n', "") if timeout_seconds else (1, False, "", "")

    monkeypatch.setattr(runner, "_run_process", fake_process)
    result = runner.run(descriptor)
    assert result.is_pass is False
    assert episode_timeouts == ([8.0, 4.0] if timeout_seconds else [None, None])
    assert ("timed out after 10s" in result.reason) == bool(timeout_seconds)


def test_codex_command_uses_model_only_without_profile(
    run_descriptor: CodexDebugRunDescriptor,
) -> None:
    runner = CodexDebugRunner(codex_bin="codex-test", profile="", model="debug-model")
    descriptor_path = run_descriptor.private_root / "descriptor.json"
    last_message = run_descriptor.private_root / "last.txt"
    command = runner.build_command(run_descriptor, descriptor_path, last_message, "debug")
    assert "--profile" not in command
    assert "--model" in command and "debug-model" in command


def test_run_process_captures_each_jsonl_and_stderr_line_once(tmp_path: Path) -> None:
    runner = CodexDebugRunner(profile="", timeout=5)
    tee = tmp_path / "trace.jsonl"
    command = [
        sys.executable,
        "-c",
        "import sys; print('{\"type\":\"thread.started\",\"thread_id\":\"s1\"}'); "
        "print('{\"type\":\"turn.completed\"}'); print('warning', file=sys.stderr)",
    ]
    exit_code, timed_out, stdout, stderr = runner._run_process(  # noqa: SLF001
        command,
        cwd=tmp_path,
        tee_path=tee,
        timeout=5,
    )
    assert exit_code == 0
    assert timed_out is False
    assert stdout.count("thread.started") == 1
    assert stdout.count("turn.completed") == 1
    assert stderr == "warning\n"
    assert tee.read_text(encoding="utf-8") == stdout
    assert runner._extract_session_id(stdout) == "s1"  # noqa: SLF001


def test_codex_profile_preflight_rejects_missing_provider_key(
    run_descriptor: CodexDebugRunDescriptor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ZEROREPO_TEST_CODEX_API_KEY")
    runner = CodexDebugRunner(timeout=10)
    with pytest.raises(RuntimeError, match="ZEROREPO_TEST_CODEX_API_KEY"):
        runner.run(run_descriptor)
    stderr = (run_descriptor.private_root / "codex_stderr.log").read_text(encoding="utf-8")
    assert "profile preflight failed" in stderr
    assert "test-key-present" not in stderr


def test_codex_runner_discards_unvalidated_native_edit(
    run_descriptor: CodexDebugRunDescriptor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verifier = run_descriptor.private_root.parent / "verify.py"
    _write_parent_verifier(verifier)
    descriptor = run_descriptor.model_copy(update={"verify_script": verifier})
    runner = CodexDebugRunner(timeout=10)

    def fake_process(
        _command: list[str],
        *,
        cwd: Path,
        **_kwargs: object,
    ) -> tuple[int, bool, str, str]:
        descriptor.top_rtl.write_text(EDITED_RTL, encoding="utf-8")
        return 0, False, "", ""

    monkeypatch.setattr(runner, "_run_process", fake_process)
    result = runner.run(descriptor)
    assert result.is_pass is False
    assert descriptor.top_rtl.read_text(encoding="utf-8") == INITIAL_RTL


@pytest.mark.parametrize('name', ['.git', '.codex', '.agents'])
def test_scope_allows_only_empty_runtime_directories(run_descriptor, tmp_path, name):
    descriptor = run_descriptor
    baseline = tmp_path/'spec_baseline'
    shutil.copytree(descriptor.spec_root, baseline)
    directory = descriptor.task_root/name
    directory.mkdir()
    assert not CodexDebugRunner._task_scope_violations(descriptor, baseline)
    (directory/'config').write_text('changed')
    assert CodexDebugRunner._task_scope_violations(descriptor, baseline)
    shutil.rmtree(directory)
    directory.symlink_to(tmp_path, target_is_directory=True)
    assert any('symlink' in s for s in CodexDebugRunner._task_scope_violations(descriptor, baseline))


def test_codex_runner_rejects_spec_or_out_of_scope_modification(
    run_descriptor: CodexDebugRunDescriptor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verifier = run_descriptor.private_root.parent / "verify.py"
    _write_parent_verifier(verifier)
    descriptor = run_descriptor.model_copy(update={"verify_script": verifier})
    runner = CodexDebugRunner(timeout=10)

    def fake_process(
        _command: list[str],
        *,
        cwd: Path,
        **_kwargs: object,
    ) -> tuple[int, bool, str, str]:
        (descriptor.spec_root / "spec.md").write_text("changed", encoding="utf-8")
        (descriptor.task_root / "outside.txt").write_text("outside", encoding="utf-8")
        descriptor.top_rtl.write_text(EDITED_RTL, encoding="utf-8")
        return 0, False, "", ""

    monkeypatch.setattr(runner, "_run_process", fake_process)
    result = runner.run(descriptor)
    assert result.is_pass is False
    assert "outside merged RTL" in result.reason
    assert not (descriptor.task_root / "outside.txt").exists()
    assert descriptor.top_rtl.read_text(encoding="utf-8") == INITIAL_RTL


def test_accepted_rtl_passes_with_empty_launcher_directories(run_descriptor, monkeypatch):
    verifier = run_descriptor.private_root.parent/'verify.py'
    _write_parent_verifier(verifier)
    descriptor = run_descriptor.model_copy(update={'verify_script': verifier})
    monkeypatch.setattr(session_module, 'check_syntax', lambda *_a, **_k: (True, 'ok'))
    runner = CodexDebugRunner(timeout=10)
    def process(*args, **kwargs):
        for name in ('.git', '.codex', '.agents'):
            (descriptor.task_root/name).mkdir(exist_ok=True)
        current = CodexDebugSession.from_descriptor_path(descriptor.private_root/'run_descriptor.json',
            reviewer=FakeReviewer(descriptor.debug_workdir, results=[(True, 0, 'Summary:\n  system_verify: PASS\n')]))
        try:
            descriptor.top_rtl.write_text(EDITED_RTL)
            evaluated = current.validate_rtl_changes('evaluate')
            current.validate_rtl_changes('accept', candidate_id=evaluated['candidate_id'])
        finally:
            current.close()
        return 0, False, '', ''
    monkeypatch.setattr(runner, '_run_process', process)
    result = runner.run(descriptor)
    assert result.is_pass and result.status == 'pass'
    assert descriptor.top_rtl.read_text() == EDITED_RTL


def test_codex_runner_preserves_accepted_rtl_on_scope_violation(
    run_descriptor: CodexDebugRunDescriptor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verifier = run_descriptor.private_root.parent / "verify.py"
    _write_parent_verifier(verifier)
    descriptor = run_descriptor.model_copy(update={"verify_script": verifier})
    monkeypatch.setattr(
        session_module,
        "check_syntax",
        lambda *_args, **_kwargs: (True, "lint ok"),
    )
    runner = CodexDebugRunner(timeout=10)

    def fake_process(
        _command: list[str],
        *,
        cwd: Path,
        **_kwargs: object,
    ) -> tuple[int, bool, str, str]:
        del cwd
        session = CodexDebugSession.from_descriptor_path(
            descriptor.private_root / "run_descriptor.json",
            reviewer=FakeReviewer(
                descriptor.debug_workdir,
                results=[(True, 0, "Summary:\n  system_verify: PASS\n")],
            ),
        )
        try:
            descriptor.top_rtl.write_text(EDITED_RTL, encoding="utf-8")
            evaluated = session.validate_rtl_changes("evaluate")
            accepted = session.validate_rtl_changes(
                "accept",
                candidate_id=evaluated["candidate_id"],
            )
            assert accepted["status"] == "accepted"
        finally:
            session.close()

        # These changes are outside the accepted RTL transaction. They must
        # still fail the scope policy, but must not erase the accepted RTL.
        descriptor.top_rtl.write_text(SECOND_EDIT, encoding="utf-8")
        (descriptor.spec_root / "spec.md").write_text("changed", encoding="utf-8")
        (descriptor.task_root / "outside.txt").write_text("outside", encoding="utf-8")
        return 0, False, "", ""

    monkeypatch.setattr(runner, "_run_process", fake_process)
    result = runner.run(descriptor)

    assert result.is_pass is False
    assert "read-only spec tree changed" in result.reason
    assert "out-of-scope task path: outside.txt" in result.reason
    assert "parent verifier rejected" not in result.reason
    assert result.status == 'error'
    assert descriptor.top_rtl.read_text(encoding="utf-8") == EDITED_RTL
    assert not (descriptor.task_root / "outside.txt").exists()
    assert (descriptor.spec_root / "spec.md").read_text(encoding="utf-8").startswith("# top")
    report = json.loads(
        (descriptor.private_root / "scope_violation.json").read_text(encoding="utf-8")
    )
    assert report["violations"] == [
        "read-only spec tree changed",
        "out-of-scope task path: outside.txt",
    ]


def test_local_mcp_socket_delivers_large_wave_reply(monkeypatch):
    import socket
    from zerorepo.rtl_impl.codex_debug import mcp_server

    wave = "01" * 150_000

    async def probe(method, *args, **kwargs):
        assert method == "probe_vcd"
        return {"wave": wave}

    monkeypatch.setattr(mcp_server, "_call", probe)

    async def exercise():
        server, client = socket.socketpair()
        try:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8192)
        except PermissionError as exc:
            server.close()
            client.close()
            pytest.skip(f"Host sandbox prevents configuring Unix sockets: {exc}")
        task = asyncio.create_task(mcp_server._run_stdio(server))
        reader, writer = await asyncio.open_connection(sock=client, limit=1024 * 1024)

        async def request(method, params, request_id=None):
            message = {"jsonrpc": "2.0", "method": method, "params": params}
            if request_id is not None:
                message["id"] = request_id
            writer.write((json.dumps(message) + "\n").encode())
            await writer.drain()
            if request_id is not None:
                reply = json.loads(await reader.readline())
                assert reply["id"] == request_id
                return reply["result"]

        try:
            await request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                         "clientInfo": {"name": "test", "version": "1"}}, 1)
            await request("notifications/initialized", {})
            result = await request("tools/call", {"name": "probe_vcd", "arguments": {"signals": ["out"]}}, 2)
            assert result["structuredContent"]["wave"] == wave
            assert await request("ping", {}, 3) == {}
        finally:
            writer.close()
            await writer.wait_closed()
            await task

    asyncio.run(asyncio.wait_for(exercise(), timeout=10))


def test_stdio_server_lists_tools(run_descriptor: CodexDebugRunDescriptor, tmp_path: Path) -> None:
    descriptor_path = tmp_path / "run_descriptor.json"
    descriptor_path.write_text(run_descriptor.model_dump_json(indent=2), encoding="utf-8")

    async def exercise() -> list[str]:
        params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-m",
                "zerorepo.rtl_impl.codex_debug.mcp_server",
                "--run-descriptor",
                str(descriptor_path),
            ],
            cwd=str(Path(__file__).resolve().parents[1]),
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=20)) as client:
                await client.initialize()
                response = await client.list_tools()
                traced = await client.call_tool('trace_signal_cause', {
                    'module_name': 'top', 'signal_name': 'out', 'mode': 'cone', 'max_depth': 3})
                assert not traced.isError
                payload = json.loads(traced.content[0].text)
                assert payload['investigation_id'].startswith('investigation_')
                read = await client.call_tool('get_signal_investigation', {
                    'investigation_id': payload['investigation_id'], 'limit': 1})
                assert not read.isError
                investigation = json.loads(read.content[0].text)
                assert investigation['stale'] is False
                assert investigation['totals']['nodes'] >= 1
                assert str(run_descriptor.private_root) not in read.content[0].text
                hypothesis = await client.call_tool('record_debug_hypothesis', {
                    'investigation_id': payload['investigation_id'],
                    'statement': 'The output driver may hold zero', 'predicted_observation': 'out remains zero'})
                assert not hypothesis.isError
                hid = json.loads(hypothesis.content[0].text)['hypothesis']['hypothesis_id']
                probe = await client.call_tool('probe_vcd', {'signals': ['out'], 'time': 10,
                    'investigation_id': payload['investigation_id'], 'hypothesis_id': hid,
                    'purpose': 'Inspect the suspected stuck driver', 'detail': 'full'})
                assert not probe.isError
                observation = json.loads(probe.content[0].text)
                assert observation['observation_id'].startswith('observation_')
                assert observation['hypothesis_linked'] is True
                return [tool.name for tool in response.tools]

    names = asyncio.run(exercise())
    assert names == [
        "query_rtl_memories", "read_rtl_memory", "record_memory_application",
        "read_module_semantics",
        "query_rtl_kg",
        "trace_signal_cause",
        "get_signal_investigation",
        "record_debug_hypothesis",
        "list_vcd_signals",
        "probe_vcd",
        "analyze_mismatch_conditions",
        "read_wave_observation",
        "read_debug_evidence",
        "run_check",
        "validate_rtl_changes",
        "get_debug_status",
    ]
