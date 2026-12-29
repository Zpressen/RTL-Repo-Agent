"""Compiler-confirmed array loops and lexical scope; no model/API calls."""
import json
from pathlib import Path

import pytest

from zerorepo.rtl_impl.module_planner.schemas.compact import Block, Skeleton
from zerorepo.rtl_impl.module_planner.agents.stage5_agent import fragment_issues
from zerorepo.rtl_impl.module_planner.agents.stage6_merge_agent import assembly_issues


def saved_loop():
    data = json.loads((Path(__file__).parent / 'fixtures/module_flow/aes_inv_state_matrix_loop.json').read_text())
    return data['candidate'], Skeleton.model_validate(data['skeleton'])


def test_real_matrix_loop_has_only_shared_matrix_writes():
    code, skeleton = saved_loop()
    issues, report = fragment_issues(code, skeleton, skeleton.blocks[0])
    assert issues == []
    assert report.structural_status == 'checked' and report.syntax_check['status'] == 'pass'
    assert report.writes == ['sa'] and set(report.local_symbols) == {'i','j'}
    assert set(report.reads) == {'sa_next','rst','state','INITIAL_ROUND','STANDARD_ROUND','FINAL_ROUND'}
    shared = [a for a in report.assignments if a.scope == 'module']
    assert len(shared) == 2
    assert all(a.targets == ['sa[i][j]'] and a.clock_events == ['posedge clk'] for a in shared)
    assert not any('AST contains ERROR' in d or 'Block-local declaration' in d for d in report.diagnostics)


@pytest.mark.parametrize('mutation,message', [
    ('write','drives another block'), ('read','Unplanned shared reads'), ('clock','clock/reset events differ')])
def test_matrix_loop_boundaries_still_apply(mutation,message):
    code, skeleton = saved_loop()
    if mutation=='write':code=code.replace('sa[i][j]','ark[i][j]')
    elif mutation=='read':skeleton.blocks[0].reads.remove('sa_next')
    else:code=code.replace('posedge clk','negedge clk')
    assert any(message in i.message for i in fragment_issues(code,skeleton,skeleton.blocks[0])[0])


def test_for_declaration_indices_remain_local():
    code, skeleton = saved_loop()
    code=code.replace('integer i, j;','').replace('for (i =','for (integer i =').replace('for (j =','for (integer j =')
    issues, report = fragment_issues(code,skeleton,skeleton.blocks[0])
    assert issues == [] and report.writes == ['sa']
    assert not {'i','j'} & set(report.reads)


def test_loop_bounds_are_shared_reads():
    skeleton=Skeleton(header='module dut(input clk, input [1:0] limit, input d);',
        declarations='reg q[0:3];',blocks=[Block(id='store',kind='sequential',goal='Store',
            reads=['d'],writes=['q'],clock_events=['posedge clk'])])
    code='always @(posedge clk) begin integer i; for(i=0;i<limit;i=i+1) q[i] <= d; end'
    assert any('Unplanned shared reads: limit' in i.message for i in fragment_issues(code,skeleton,skeleton.blocks[0])[0])
    skeleton.blocks[0].reads.append('limit')
    assert fragment_issues(code,skeleton,skeleton.blocks[0])[0] == []


def test_generate_instance_uses_known_child_ports_and_selected_output():
    skeleton = Skeleton(
        header="module dut(input clk, input [3:0] d, output [3:0] q);", declarations="",
        blocks=[Block(id="lanes", kind="instance", goal="Connect lane cells", reads=["clk", "d"], writes=["q"])],
    )
    ports = {"lane": [{"name": "clk", "direction": "input"}, {"name": "d", "direction": "input"},
                      {"name": "q", "direction": "output"}]}
    code = """generate
      genvar i;
      for (i=0; i<4; i=i+1) begin : lanes
        lane u_lane (.clk(clk), .d(d[i]), .q(q[i]));
      end
    endgenerate"""
    issues, report = fragment_issues(code, skeleton, skeleton.blocks[0], ports)
    assert issues == []
    assert report.syntax_check["status"] == "pass"
    assert report.writes == ["q"]
    assert {"clk", "d"} <= set(report.reads)
    assert report.instances[0]["ports"]["q"] == "q[i]"
    assert [assignment.targets for assignment in report.assignments if assignment.operator == "instance_output"] == [["q[i]"]]


def test_mixed_array_and_packed_selects_in_concatenation():
    skeleton = Skeleton(
        header="module dut(input clk, input [3:0] i, output reg [3:0] data);",
        declarations="wire [15:0] crc [0:3];",
        blocks=[Block(id="send", kind="sequential", goal="Send CRC bits", reads=["crc", "i"], writes=["data"],
                      clock_events=["posedge clk"])],
    )
    code = "always @(posedge clk) data <= {crc[3][i], crc[2][i], crc[1][i], crc[0][i]};"
    issues, report = fragment_issues(code, skeleton, skeleton.blocks[0])
    assert issues == []
    assert report.syntax_check["status"] == "pass" and report.structural_status == "checked"
    assert len(report.syntax_check["net_select_groups"]) == 4
    assert report.assignments[0].targets == ["data"]
    assert set(report.assignments[0].reads) == {"crc", "i"}
    assert report.assignments[0].expression == "{crc[3][i], crc[2][i], crc[1][i], crc[0][i]}"


def test_private_scratch_values_do_not_hide_shared_reads():
    skeleton=Skeleton(header='module dut(input a, output reg y);',declarations='',
        blocks=[Block(id='compute',kind='combinational',goal='Compute',reads=['a'],writes=['y'])])
    code='always @* begin reg tmp; tmp = a; y = tmp; end'
    issues,report=fragment_issues(code,skeleton,skeleton.blocks[0])
    assert issues == [] and report.writes == ['y'] and report.reads == ['a']
    skeleton.blocks[0].reads=[]
    assert any('Unplanned shared reads: a' in i.message for i in fragment_issues(code,skeleton,skeleton.blocks[0])[0])


def test_nested_local_shadow_does_not_hide_enclosing_shared_input():
    skeleton=Skeleton(header='module dut(input [1:0] i, output reg y);',declarations='',
        blocks=[Block(id='compute',kind='combinational',goal='Compute',reads=['i'],writes=['y'])])
    code='always @* begin begin : scratch integer i; i=0; end y=i[0]; end'
    issues,report=fragment_issues(code,skeleton,skeleton.blocks[0])
    assert issues == [] and report.reads == ['i'] and report.writes == ['y']
    skeleton.blocks[0].reads=[]
    assert any('Unplanned shared reads: i' in i.message for i in fragment_issues(code,skeleton,skeleton.blocks[0])[0])


def test_shared_loop_index_remains_a_shared_write():
    skeleton=Skeleton(header='module dut(input clk, d);',declarations='integer i; reg q[0:3];',
        blocks=[Block(id='store',kind='sequential',goal='Store',reads=['d'],writes=['q'],clock_events=['posedge clk'])])
    code='always @(posedge clk) for(i=0;i<4;i=i+1) q[i] <= d;'
    assert any('drives another block shared signal: i' in i.message for i in fragment_issues(code,skeleton,skeleton.blocks[0])[0])


def test_matrix_assembly_checks_unresolved_array_driver_conflicts():
    code,skeleton=saved_loop()
    full=skeleton.header+'\n'+skeleton.declarations+'\n'+code+'\nendmodule\n'
    assert assembly_issues(full,skeleton,'aes_inv_cipher_top')[0] == []
    duplicate=full.replace('endmodule',"always @(posedge clk) sa[0][0] <= 8'h0; endmodule")
    assert 'Multiple drivers: sa' in assembly_issues(duplicate,skeleton,'aes_inv_cipher_top')[0]
