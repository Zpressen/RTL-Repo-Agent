from pathlib import Path

from zerorepo.experiments.chipverilog import snapshot
from zerorepo.rtl_impl.module_planner.verification_interface import build_verification_interface_manifest
from zerorepo.rtl_impl.port_contracts import ansi_module_ports


def _task(root: Path, family: str, module: str, text: str) -> dict:
    description = root / "Src" / family / module / "description.txt"
    description.parent.mkdir(parents=True)
    description.write_text(text, encoding="utf-8")
    return {
        "name": module,
        "module": module,
        "top_module": module,
        "spec": str(description),
        "chipverilog_root": str(root),
        "source_description": str(description),
        "official_flow": "equivalence",
    }


def test_i2c_prose_ports_complete_a_bare_header(tmp_path):
    root = tmp_path / "ChipVerilog"
    header_dir = root / "Src" / "i2c" / "des" / "verilog"
    header_dir.mkdir(parents=True)
    (header_dir / "i2c_master_defines.v").write_text("`define I2C_CMD_NOP 4'b0000\n", encoding="utf-8")
    (header_dir / "timescale.v").write_text("`timescale 1ns/1ps\n", encoding="utf-8")
    task = _task(root, "i2c/des/verilog", "i2c_master_top", """module i2c_master_top(a, data_i, data_o); endmodule

Input ports:
    a: clock input
    data_i[7:0]: write data input

Output port:
    data_o[7:0]: read data output
""")
    result = snapshot(task, tmp_path / "snapshot", {})
    assert result["public_contract"]["contract_gaps"] == []
    assert "input [8-1:0] data_i" in result["target_interface"]
    assert "output [8-1:0] data_o" in result["target_interface"]
    assert result["fixed_headers"] == ["i2c_master_defines.v", "timescale.v"]


def test_cordic_contract_uses_default_active_branches(tmp_path):
    root = tmp_path / "ChipVerilog"
    task = _task(root, "verilog_cordic_core/des", "cordic", """module cordic (
      input clk,
      `ifdef ITERATE input init, `endif
      input signed [`XY_BITS:0] x_i,
      input signed [`THETA_BITS:0] theta_i,
      output signed [`XY_BITS:0] x_o
      `ifdef VALID_FLAG ,input valid_in, output valid_out `endif
    ); endmodule

Input ports:
    clk: clock
    signed [`XY_BITS:0] x_i: x input
    signed [`THETA_BITS:0] theta_i: angle input

Output ports:
    signed [`XY_BITS:0] x_o: x output
""")
    result = snapshot(task, tmp_path / "snapshot", {})
    contract = result["public_contract"]
    assert contract["contract_gaps"] == []
    assert contract["inactive_conditional_macros"] == ["ITERATE", "VALID_FLAG"]
    assert "init" not in result["target_interface"]
    assert "valid_in" not in result["target_interface"]
    assert "cordic_public_defines.vh" in result["fixed_headers"]


def test_or1200_default_disables_bist_ports(tmp_path):
    root = tmp_path / "ChipVerilog"
    header_dir = root / "Src" / "or1200_hp" / "des" / "verilog"
    header_dir.mkdir(parents=True)
    (header_dir / "or1200_defines.v").write_text("//`define OR1200_BIST\n`define OR1200_NO_DC\n", encoding="utf-8")
    task = _task(root, "or1200_hp/des/verilog", "or1200_dc_ram", """module or1200_dc_ram(
      input clk,
      `ifdef OR1200_BIST input mbist_si_i, input [`OR1200_MBIST_CTRL_WIDTH-1:0] mbist_ctrl_i, `endif
      output dataout
    ); endmodule

Input ports:
    clk: clock

Output ports:
    dataout: output
""")
    result = snapshot(task, tmp_path / "snapshot", {})
    assert result["public_contract"]["contract_gaps"] == []
    assert "mbist_si_i" not in result["target_interface"]
    assert "OR1200_MBIST_CTRL_WIDTH" not in result["public_contract"]["unresolved_macros"]


def test_prose_port_line_can_declare_multiple_names(tmp_path):
    root = tmp_path / "ChipVerilog"
    task = _task(root, "double_fpu/des/pipeline", "fpu_mul_pipeline", """module fpu_mul_pipeline(opa, opb); endmodule

Input ports:
    input [63:0] opa, opb: double precision operands

Output port:
    output [63:0] out: result
""")
    result = snapshot(task, tmp_path / "snapshot", {})
    ports = {row["name"]: row for row in result["public_contract"]["ports"]}
    assert ports["opa"]["width"] == "64"
    assert ports["opb"]["width"] == "64"
    assert ports["opb"]["direction"] == "input"


def test_active_manifest_excludes_inactive_reference_branches(tmp_path):
    reference = tmp_path / "reference"
    reference.mkdir()
    (reference / "ref.sv").write_text(
        "module dut(input a, `ifdef FAST input fast_i, `else input slow_i, `endif output y); endmodule\n",
        encoding="utf-8",
    )
    manifest = build_verification_interface_manifest(
        top_module="dut",
        reference_dir=reference,
        specification_ports=ansi_module_ports("module dut(input a, output y);") ,
        active_macros=(),
        active_only=True,
    )
    assert manifest["branch_union"] is False
    assert {"a", "slow_i", "y"} <= set(manifest["required_port_names"])
    assert "fast_i" not in manifest["required_port_names"]
