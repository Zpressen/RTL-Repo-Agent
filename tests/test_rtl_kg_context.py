"""Read-only planning tools and opt-in repository strategy regressions (no model or database)."""
import json
import socket

import pytest

from test_native_v2 import Repo
from test_rtl_workflow import make_workflow
from zerorepo.rtl_impl.kg_agent import interface_evidence as evidence
from zerorepo.rtl_impl.kg_agent.planning_graph import NativePlanningGraph
from zerorepo.rtl_impl.kg_agent.task_view import TaskView, tool_specs, validate_call
from zerorepo.rtl_impl.module_planner.schemas.workflow import GraphPolicy
from zerorepo.rtl_impl.module_planner.workflow import NativePlannerRunner
from zerorepo.rtl_impl.planning_version import PlanningEnvironmentError


class Service:
    repo_uid = "repo"

    def __init__(self):
        self.nodes = {}
        self.reads = 0

    def is_enabled(self):
        return True

    def upsert_planning_delta(self, nodes, edges):
        self.nodes.update({n["uid"]: n for n in nodes})

    def query(self, query, params, limit):
        self.reads += 1
        return {"rows": [{"uid": uid} for uid in params.get("ids", [])
                         if all(self.nodes[uid][k] == params[k] for k in ("revision", "repo_uid", "run_id"))]}


def fixture_graph(path, mode="required"):
    graph = NativePlanningGraph(Service(), path, "run", mode)
    graph.policy = GraphPolicy(strategy="semantic", preload_limit=1, query_limit=1)
    graph.preflight()
    graph.current = dict(
        requirements=[dict(id="R" + i, text="goal " + i, source_refs=["S" + i]) for i in "123"],
        responsibilities=[dict(id="U" + i, requirement_ids=["R" + i], source_refs=["S" + i]) for i in "123"],
        modules=[dict(name=m, responsibility_ids=["U" + i]) for m, i in zip("abc", "123")],
        dependencies=[dict(producer=u, consumer=v, signal=s, kind="data", source_refs=["S2"])
                      for u, v, s in [("U1", "U2", "x"), ("U2", "U1", "y"), ("U2", "U3", "private")]],
        ports={"b": {"x": {"direction": "input", "width": 2}}},
        blocks={"a": [dict(id="f", reads=["y"], writes=["q"], depends_on=[], requirement_refs=["R1"],
                            responsibility_ids=["U1"])]},
        fragments={"b": {"internal": dict(observed_reads=["x", "secret"], observed_writes=["private"],
                                            code_fingerprint="digest", assignments=[])}},
    )
    graph.publish("boundary", "a", "module a(input y, output [1:0] x);")
    context = dict(dispatch_id="q", module_id="a", sources={"S1": "approved"},
                   blocks=[dict(id="f", contract=dict(source_refs=["S1"], block=graph.current["blocks"]["a"][0]))],
                   dependencies={}, obligations=[])
    return graph, context


def test_legacy_defaults_and_parameter_bounds():
    assert GraphPolicy().model_dump() == {k: True for k in (
        "planning", "generation", "debugging", "incremental_update", "deduplicate_context")}
    for kwargs in [dict(strategy="automatic"), dict(query_limit=31), dict(max_trace_depth=3), dict(preload_limit=0)]:
        with pytest.raises(ValueError):
            GraphPolicy(**kwargs)
    specs = tool_specs(GraphPolicy())
    assert len(specs) == 6
    for args in ({"kind": "x"}, {"offset": -1}, {"offset": False}, {"run_id": "other"}, {"revision": "old"}):
        assert validate_call(specs, "planning_facts", args)
    assert validate_call(specs, "trace_signal_dependency", {"signal": "x", "depth": 3})
    assert validate_call(specs, "get_signal_contract", {})


def test_scope_index_and_tools(tmp_path):
    graph, ctx = fixture_graph(tmp_path)
    injected = graph.task_context("stage5", "a", ctx)
    assert len(injected["graph_context"]) == len(injected["graph_index"]) == 1
    assert [r["signal"] for r in injected["signal_contracts"]] == ["x"]
    view = TaskView(graph._permitted("stage5", "a", ctx), "a", ctx, graph.policy)

    def query(name, **params):
        return view.query(name, params, graph._query_facts)

    assert query("planning_facts")["available"]["responsibility_dependency"] == 2
    assert query("planning_facts", kind="signals")["suggestion"] == "signal"
    assert query("get_module_dependencies")["next_offset"] == 1
    assert query("get_module_dependencies", offset=1)["next_offset"] is None
    assert query("get_module_dependencies", direction="upstream")["facts"][0]["source"]["signal"] == "y"
    assert query("get_signal_contract", signal="x")["facts"][0]["source"]["neighbors"][1]["declaration"]["width"] == 2
    assert query("get_related_requirements", block_id="f")["facts"][0]["excerpts"] == {"S1": "approved"}
    assert query("trace_signal_dependency", signal="q", direction="upstream")["facts"][0]["related"] == "y"
    peer = query("get_neighbor_implementation", module="b", signal="x")["facts"][0]
    assert peer["observed"][0]["reads"] and "secret" not in str(peer)
    assert "private" not in str(view.facts)
    assert query("get_neighbor_implementation", module="c")["status"] == "no_match"
    assert query("get_signal_contract", signal="private")["status"] == "no_match"
    assert query("get_related_requirements", responsibility_id="U2")["status"] == "no_match"
    assert query("planning_facts", kind="fragment")["status"] == "no_match"


def test_stage5_string_module_context_is_accepted(tmp_path):
    graph, ctx = fixture_graph(tmp_path)
    compact = dict(ctx, module="a")
    injected = graph.task_context("stage5", "a", compact)
    assert injected["graph_context"]


@pytest.mark.parametrize("dependencies", [[], [{"module": "f", "interface": "module f();"}]])
def test_stage5_module_interfaces_do_not_grant_block_access(tmp_path, dependencies):
    graph, _ = fixture_graph(tmp_path)
    context = dict(module="a", dependencies=dependencies)
    permitted = graph._permitted("stage5", "a", context)
    assert any(fact["kind"] == "module" for fact in permitted)
    assert not any(fact["block"] for fact in permitted)
    context["dependencies"] = {"f": {}}
    assert any(fact["block"] == "f" for fact in graph._permitted("stage5", "a", context))


@pytest.mark.parametrize("mode", ["required", "optional"])
def test_stale_projection_never_releases_local_index(tmp_path, mode):
    graph, ctx = fixture_graph(tmp_path, mode)
    graph.revision = "different"
    if mode == "required":
        with pytest.raises(PlanningEnvironmentError):
            graph.task_context("stage5", "a", ctx)
    else:
        assert graph.task_context("stage5", "a", ctx) == {"graph_context": []}
        assert graph.session("stage5", "a", [], ctx) is None


def test_mcp_receipt_and_session_cache(tmp_path):
    graph, ctx = fixture_graph(tmp_path)
    with graph.session("stage5", "a", ["f"], ctx) as address, socket.socket(socket.AF_UNIX) as client:
        client.connect(str(address))
        with client.makefile("rwb") as channel:
            def send(method, params):
                channel.write((json.dumps(dict(jsonrpc="2.0", id=1, method=method, params=params)) + "\n").encode())
                channel.flush()
                return json.loads(channel.readline())["result"]
            assert len(send("tools/list", {})["tools"]) == 6
            assert send("tools/call", {"name": "planning_facts", "arguments": {"kind": "U1"}})["isError"]
            before = graph.service.reads
            for _ in range(2):
                response = send("tools/call", dict(name="get_signal_contract", arguments={"signal": "x"}))
                assert json.loads(response["content"][0]["text"])["status"] == "ok"
            assert graph.service.reads == before + 1
    receipt = json.loads((tmp_path / "receipts/q.json").read_text())
    assert [q["cached"] for q in receipt["queries"]] == [False, False, True]
    assert receipt["queries"][0]["status"] == "invalid_kind"


def test_boundary_evidence_and_conservative_checks(tmp_path):
    graph, _ = fixture_graph(tmp_path)
    edge = graph.current["dependencies"][0]
    edge["semantics"] = dict(origin="planned", consumer_port="rx", width=2, encoding={"go": "01"})
    contracts = list(evidence.interfaces(graph.current))[:1]
    assert evidence.boundary_errors("b", "module b(input x);", contracts)
    assert evidence.boundary_errors("b", "module b(input rx);", contracts)
    assert evidence.boundary_errors("b", "module b(output [1:0] rx);", contracts)
    assert not evidence.boundary_errors("b", "module b(input [W-1:0] rx);", contracts)
    assert evidence.width("32-1:0") == 32
    assert evidence.width("W-1:0") is None
    assert evidence.width("8 / 2") is None
    assert evidence.width("2**123") is None
    code = """module top(input a, output b);
    wire ca = sel ? x : y;
    wire cb = sel ? y : x;
    // KG_CONFLICT {"signal":"data","missing":"payload","requirement":"R1"}
    endmodule"""
    reports = {"top": {"observed": dict(declarations={"w": "8"}, instances=[
        dict(name="u", module="child", ports={"i": "w", "o": "w[2:0]"})])},
        "child": {"observed": dict(declarations={"i": "4", "o": "3"})}}
    findings = evidence.audit([], reports, {"top": code, "child": "module child; endmodule"})
    assert {f["kind"]: f["status"] for f in findings} == {
        "binding_width": "conflict", "selector_polarity": "pending", "agent_report": "pending"}


class OfflineRepo(Repo):
    conflict = False

    def invoke(self, task, attempt, timeout, kg_session=None):
        result = super().invoke(task, attempt, timeout)
        if task.operation == "stage1" and "SignalSemantics" in str(task.context["outputs"]):
            output = "output/responsibility_graph.json"
            edges = json.loads(result.outputs[output])
            edges[0]["semantics"] = dict(origin="planned", consumer_port="captured", width=1)
            result.outputs[output] = json.dumps(edges)
        if self.conflict and task.operation == "stage5" and task.context["module_id"] == "child":
            result.outputs[task.outputs[0]] += '// KG_CONFLICT {"signal":"x","missing":"data","requirement":"R1"}\n'
        return result


@pytest.mark.parametrize("strategy,conflict", [("legacy", False), ("retrieval", False),
                                                ("semantic", False), ("semantic", True)])
def test_repo_pipeline_and_resume(tmp_path, strategy, conflict):
    _, runtime, task = make_workflow(tmp_path, flow="repo", runtime=OfflineRepo())
    runtime.conflict = conflict
    runner = NativePlannerRunner(output_root=tmp_path / "out", runtime=runtime, kg_service=Service(), kg_mode="required",
                                 settings={"method": "adaptive_v2", "knowledge_graph": {"strategy": strategy}})
    runner.run(task, end_stage="stage4")
    runner.run(task, resume=True, end_stage="stage6", run_system_debug=False)
    calls = [c for c in runtime.calls if c.operation == "stage5"]
    assert all(("get_module_dependencies" in c.instruction) == (strategy != "legacy") for c in calls)
    meta = runner.root / "generate/metadata"
    report = meta / "interface_consistency.json"
    assert report.exists() == (strategy == "semantic")
    if strategy == "semantic":
        assert calls[0].context["signal_contracts"][0]["semantics"]["width"] == 1
        assert json.loads(report.read_text())["contracts"][0]["semantics"]["origin"] == "planned"
    handoff = json.loads((meta / "assembly_handoff.json").read_text())
    assert handoff["status"] == ("degraded" if conflict else "ready")
    assert bool(list(runner.state.glob("attempts/*/interface_conflicts.json"))) == conflict
    assert not (runner.state / "assembly_replan.json").exists()


def test_bounded_projection_and_source_backed_encoding(tmp_path):
    graph, ctx = fixture_graph(tmp_path)
    graph.service.max_query_rows = 1
    before = graph.service.reads
    graph.task_context("stage5", "a", ctx)
    assert graph.service.reads - before == 4  # two direct edges and two public endpoint summaries
    graph.current["dependencies"][0]["semantics"] = dict(origin="specification", width=2, encoding={"go": "01"})
    assignment = dict(targets=["x"], expression="2'b10", line=7)
    graph.current["fragments"]["a"] = {"f": dict(observed_reads=[], observed_writes=["x"],
                                                code_fingerprint="accepted", assignments=[assignment])}
    contract = next(evidence.interfaces(graph.current))
    assert contract["neighbors"][0]["observed"][0]["values"][0]["line"] == 7
    reports = {"a": {"observed": {"assignments": [assignment]}}}
    findings = evidence.audit([contract], reports, {"a": "module a(output [1:0] x); endmodule"})
    assert [(f["kind"], f["status"]) for f in findings] == [("unlisted_encoding", "pending")]
    assert not evidence.different_clocks("clk (host)", "clk")
    assert evidence.different_clocks("clk", "sd_clk")


@pytest.mark.parametrize("mode", ["disabled", "optional"])
def test_absent_graph_uses_frozen_input(tmp_path, mode):
    _, runtime, task = make_workflow(tmp_path, flow="repo", runtime=OfflineRepo())
    runner = NativePlannerRunner(output_root=tmp_path / "out", runtime=runtime, kg_mode=mode,
                                 settings={"method": "adaptive_v2", "knowledge_graph": {"strategy": "semantic"}})
    runner.run(task, end_stage="stage6", run_system_debug=False)
    assert not any("get_module_dependencies" in c.instruction or c.context.get("signal_contracts")
                   for c in runtime.calls)
    assert not (runner.root / "generate/metadata/interface_consistency.json").exists()


def test_strategy_change_requires_new_case(tmp_path):
    _, runtime, task = make_workflow(tmp_path, flow="repo", runtime=OfflineRepo())

    def runner(strategy):
        return NativePlannerRunner(output_root=tmp_path / "out", runtime=runtime, kg_service=Service(),
                                   kg_mode="required", settings={"method": "adaptive_v2",
                                                               "knowledge_graph": {"strategy": strategy}})
    runner("legacy").run(task)
    with pytest.raises(ValueError, match="configuration"):
        runner("retrieval").run(task, resume=True)


def test_boundary_repair_runs_before_generation(tmp_path):
    class WrongWidth(OfflineRepo):
        attempts = 0

        def invoke(self, task, attempt, timeout, kg_session=None):
            result = super().invoke(task, attempt, timeout, kg_session)
            if task.operation == "stage3_boundary/child":
                self.attempts += 1
                if self.attempts == 1:
                    result.outputs[task.outputs[0]] = json.dumps({"header": "module child(input [1:0] captured, output y);"})
            return result

    _, runtime, task = make_workflow(tmp_path, flow="repo", runtime=WrongWidth())
    runner = NativePlannerRunner(output_root=tmp_path / "out", runtime=runtime, kg_service=Service(), kg_mode="required",
                                 settings={"method": "adaptive_v2", "knowledge_graph": {"strategy": "semantic"}})
    runner.run(task, end_stage="stage4")
    assert runtime.attempts == 2
    assert any("child.captured width 2 expected 1" in p.read_text() for p in runner.state.glob("attempts/*/gate.json"))
    assert not any(c.operation == "stage5" for c in runtime.calls)


def test_module_flow_keeps_existing_tools(tmp_path):
    from test_rtl_workflow import FakeRTL

    class OfflineModule(FakeRTL):
        def invoke(self, task, attempt, timeout, kg_session=None):
            return super().invoke(task, attempt, timeout)

    _, runtime, task = make_workflow(tmp_path, runtime=OfflineModule())
    runner = NativePlannerRunner(output_root=tmp_path / "out", runtime=runtime, kg_service=Service(), kg_mode="required",
                                 settings={"method": "adaptive_v2", "generation": {"granularity": "fixed"},
                                           "knowledge_graph": {"strategy": "semantic"}})
    runner.run(task, end_stage="stage4")
    assert not runner.graph.enhanced
    assert not any("graph_index" in c.context for c in runtime.calls)


def test_accepted_trace_and_invalidated_fragment(tmp_path):
    graph, ctx = fixture_graph(tmp_path)
    graph.policy = GraphPolicy(strategy="retrieval")
    graph.publish("fragment", "a", "f", "planning", dict(
        code_fingerprint="digest", expected=dict(source_refs=["S1"]),
        observed=dict(reads=["enable", "x"], writes=["q"], assignments=[
            dict(reads=["x"], control_reads=["enable"], targets=["q"], line=5)])))

    def trace():
        view = TaskView(graph._permitted("stage5", "a", ctx), "a", ctx, graph.policy)
        return view.query("trace_signal_dependency", {"signal": "q", "direction": "upstream"},
                          graph._query_facts)["facts"]

    assert {(r["related"], r["kind"], r["origin"]) for r in trace()} == {
        ("enable", "control", "observed"), ("x", "data", "observed")}
    graph.publish("invalidate_fragment", "a", "f", "planning", {})
    assert [(r["related"], r["origin"]) for r in trace()] == [("y", "planned")]
