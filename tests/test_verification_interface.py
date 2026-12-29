from pathlib import Path

from zerorepo.rtl_impl.module_planner.verification_interface import (
    build_verification_interface_manifest,
    probe_verification_interface,
)
from zerorepo.rtl_impl.port_contracts import MarkdownPort


def test_manifest_unions_reference_branches_and_harness_connections(tmp_path):
    reference = tmp_path / "reference"
    reference.mkdir()
    (reference / "ref.sv").write_text(
        "module dut(input a, `ifdef FAST input fast_i, `else input slow_i, `endif output y); endmodule\n"
    )
    (reference / "tb.sv").write_text(
        "module tb; dut dut(.a(a), .fast_i(fast_i), .slow_i(slow_i), .y(y), .tb_only(tb_only)); endmodule\n"
    )
    manifest = build_verification_interface_manifest(
        top_module="dut",
        reference_dir=reference,
        specification_ports=[MarkdownPort("a", "input", "1")],
    )
    assert manifest["branch_union"] is True
    assert {"a", "fast_i", "slow_i", "y", "tb_only"} <= set(manifest["required_port_names"])
    assert "tb_only" in manifest["harness_connections"]


def test_active_preprocessed_probe_reports_missing_named_port(tmp_path):
    manifest = {
        "status": "available",
        "ports": [
            {"name": "a", "direction": "input", "width": "1"},
            {"name": "branch_i", "direction": "input", "width": "1"},
            {"name": "y", "direction": "output", "width": "1"},
        ],
    }
    report = probe_verification_interface(
        "module dut(input a, `ifdef ENABLE_BRANCH input branch_i, `endif output y); assign y = a; endmodule",
        manifest,
        {"interfaces": {}, "headers": [], "public_headers": [], "include_dirs": [], "evidence_dir": tmp_path},
        top_module="dut",
    )
    assert report["status"] == "fail"
    assert any("PINNOTFOUND" in error or "Pin not found" in error for error in report["errors"])


def test_e203_ifu_manifest_keeps_both_flush_operands_and_flush_pc():
    manifest = build_verification_interface_manifest(
        top_module="e203_ifu",
        reference_dir=Path("RealBench/e203_hbirdv2/e203_ifu/verification"),
    )
    names = set(manifest["required_port_names"])
    assert {"pipe_flush_add_op1", "pipe_flush_add_op2", "pipe_flush_pc"} <= names

