from zerorepo.rtl_impl.module_planner.schemas.workflow import NativeBlock, NativeSkeleton
from zerorepo.rtl_impl.module_planner.utils.compact_planning import (
    coupled_handshake_edges,
    diff_marker_lines,
    skeleton_issues,
)


def test_bidirectional_ready_valid_edges_are_marked_high_risk():
    edges = [
        {"producer": "U7", "consumer": "U2", "signal": "response valid and payload",
         "split_condition": "U2 holds it until ready"},
        {"producer": "U2", "consumer": "U7", "signal": "instruction-input ready",
         "split_condition": "same-cycle transfer"},
    ]
    pairs = coupled_handshake_edges(edges)
    assert len(pairs) == 1
    assert pairs[0][0] == ("U2", "U7")


def test_unidirectional_data_edge_is_not_forced_to_colocate():
    edges = [{"producer": "U1", "consumer": "U2", "signal": "decoded length",
              "split_condition": "registered at installation"}]
    assert coupled_handshake_edges(edges) == []


def test_diff_markers_are_reported_by_skeleton_gate():
    header = "module dut (\n+  output wire y\n+);"
    skeleton = NativeSkeleton(
        header=header,
        declarations="reg q;",
        blocks=[NativeBlock(id="drive", kind="combinational", goal="drive y",
                            reads=["q"], writes=["y"], responsibility_ids=["U1"],
                            requirement_refs=["R1"])],
    )
    assert diff_marker_lines(header) == [2]
    issues = skeleton_issues(skeleton, name="dut", requirement_ids=["R1"])
    assert any("unified-diff markers" in issue.message for issue in issues)
