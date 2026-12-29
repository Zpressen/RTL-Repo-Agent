"""Small host-owned probes for public contracts. An unexercised trigger is pending."""
from pathlib import Path
import re
import time

from .common import digest
from .rtl_temporal_checks import _probe

DONE = """
    $fdisplay(proof, "completed directed stimulus and assertions");
    $fclose(proof);
    $finish;
end
"""
IFU = """
reg accept_cmd=0, response=0, flush=0, output_ready=1;
wire cv, rv, valid, ack, pc_valid, other;
wire [31:0] addr, pc, ir;
integer n;
__DUT__ dut(.clk(clk), .rst_n(rst_n), .pc_rtvec(32'h80000100), .itcm_region_indic(0),
    .itcm_nohold(1'b0), .ifu2itcm_holdup(1'b0), .ifu2itcm_icb_cmd_ready(1'b0),
    .ifu2itcm_icb_cmd_valid(other), .ifu2itcm_icb_rsp_valid(1'b0),
    .ifu2itcm_icb_rsp_err(1'b0), .ifu2itcm_icb_rsp_rdata(0),
    .ifu2biu_icb_cmd_ready(accept_cmd), .ifu2biu_icb_cmd_valid(cv), .ifu2biu_icb_cmd_addr(addr),
    .ifu2biu_icb_rsp_valid(response), .ifu2biu_icb_rsp_ready(rv), .ifu2biu_icb_rsp_err(1'b0),
    .ifu2biu_icb_rsp_rdata(64'h0000001300000013),
    .pipe_flush_req(flush), .pipe_flush_ack(ack), .pipe_flush_add_op1(32'h80000200),
    .pipe_flush_add_op2(0), .pipe_flush_pc(32'h80000200),
    .ifu_halt_req(1'b0), .oitf_empty(1'b1), .rf2ifu_x1(0), .rf2ifu_rs1(0),
    .dec2ifu_rs1en(1'b0), .dec2ifu_rden(1'b0), .dec2ifu_rdidx(0), .dec2ifu_mulhsu(1'b0),
    .dec2ifu_div(1'b0), .dec2ifu_rem(1'b0), .dec2ifu_divu(1'b0), .dec2ifu_remu(1'b0),
    .ifu_o_ready(output_ready), .ifu_o_valid(valid), .ifu_o_pc(pc), .ifu_o_pc_vld(pc_valid), .ifu_o_ir(ir));
initial begin
    repeat(2) tick();
    rst_n=1;
    #1;
    for(n=0; n<12 && cv!==1'b1 && other!==1'b1; n=n+1) tick();
    if(other===1'b1) $fatal(1,"OBLIGATION_FAIL: ifu2itcm_icb_cmd_valid outside ITCM after reset");
    if(cv!==1'b1) $finish;
    if(addr!==32'h80000100) $fatal(1,"OBLIGATION_FAIL: ifu2biu_icb_cmd_addr differs from pc_rtvec");
"""
ACCEPT = """
    accept_cmd=1;
    #1;
    if(cv!==1'b1 || addr!==32'h80000100)
        $fatal(1,"OBLIGATION_FAIL: ifu2biu_icb_cmd_addr changed on acceptance");
    tick();
    accept_cmd=0;
    response=1;
"""
IFU_TESTS = {
    "reset-stalled-command": IFU + """
    repeat(3) begin
        tick();
        if(cv!==1'b1 || addr!==32'h80000100)
            $fatal(1,"OBLIGATION_FAIL: ifu2biu_icb_cmd_valid or ifu2biu_icb_cmd_addr changed while stalled");
    end
""" + DONE,
    "redirect-after-flush": IFU + ACCEPT + """
    flush=1;
    #1;
    if(rv!==1'b1 || ack!==1'b1) $finish;
    tick();
    flush=0;
    response=0;
    #1;
    for(n=0; n<12 && cv!==1'b1 && other!==1'b1; n=n+1) tick();
    if(other===1'b1) $fatal(1,"OBLIGATION_FAIL: ifu2itcm_icb_cmd_valid on redirected BIU fetch");
    if(cv!==1'b1) $finish;
    if(addr!==32'h80000200) $fatal(1,"OBLIGATION_FAIL: ifu2biu_icb_cmd_addr lost flush redirect");
""" + DONE,
    "flush-stale-response": IFU + ACCEPT + """
    flush=1;
    #1;
    if(ack!==1'b1 || rv!==1'b1)
        $fatal(1,"OBLIGATION_FAIL: pipe_flush_ack or ifu2biu_icb_rsp_ready missing on stale response");
    tick();
    flush=0;
    response=0;
    repeat(3) begin
        #1;
        if(valid===1'b1) $fatal(1,"OBLIGATION_FAIL: ifu_o_valid installed stale response");
        tick();
    end
""" + DONE,
    "one-response-pc-pair": IFU + ACCEPT + """
    #1;
    for(n=0; n<8 && rv!==1'b1; n=n+1) tick();
    if(rv!==1'b1) $finish;
    tick();
    response=0;
    #1;
    for(n=0; n<8 && valid!==1'b1; n=n+1) tick();
    if(valid!==1'b1) $finish;
    if(pc_valid!==1'b1 || pc!==32'h80000100 || ir!==32'h13)
        $fatal(1,"OBLIGATION_FAIL: ifu_o_pc and ifu_o_ir do not match the accepted request");
    repeat(3) begin
        tick();
        if(valid===1'b1) $fatal(1,"OBLIGATION_FAIL: ifu_o_valid duplicated a single response");
    end
""" + DONE,
}

SDC_RESET = """
wire a,b,c;
__DUT__ dut(.wb_clk_i(clk), .sd_clk_i_pad(clk), .wb_rst_i(~rst_n),
    .wb_adr_i(0), .wb_dat_i(0), .wb_sel_i(0), .wb_we_i(1'b0), .wb_cyc_i(1'b0), .wb_stb_i(1'b0),
    .m_wb_ack_i(1'b0), .m_wb_dat_i(0), .card_detect(1'b0), .sd_cmd_dat_i(1'b1), .sd_dat_dat_i(4'hf),
    .int_a(a), .int_b(b), .int_c(c));
initial begin
    repeat(3) tick();
    if({a,b,c}!==3'b000) $fatal(1,"OBLIGATION_FAIL: int_a int_b int_c must be clear during reset");
""" + DONE


def interrupt_probe(peers):
    """Bind the two packed buses independently. Never assume a particular concatenation order."""
    fields = {}
    for port in ("interrupt_status_fields", "interrupt_enable_masks"):
        matches = [r for r in peers if r["local_port"] == port and r["role"] == "producer"
                   and r.get("coverage") == "complete" and r.get("width") == 40]
        if len(matches) != 1:
            return
        groups = {}
        for field in matches[0].get("layout", []):
            match = re.fullmatch(r"(normal|error|data)_interrupt_(status|enable)", field["source"])
            if not match or match[2] != ("status" if "status" in port else "enable"):
                return
            hi, lo = map(int, field["range"].split(":"))
            if not 0 <= lo <= hi < 40 or hi-lo+1 != (8 if match[1] == "data" else 16):
                return
            groups[match[1]] = lo
        if len(groups) != 3:
            return
        fields[port] = groups
    body = """
reg [39:0] st, en;
wire a,b,c;
integer j;
__DUT__ dut(.interrupt_status_fields(st),.interrupt_enable_masks(en),.int_a(a),.int_b(b),.int_c(c));
initial begin
"""
    for name, mask in (("normal", 4), ("error", 2), ("data", 1)):
        s, e = (v[name] for v in fields.values())
        body += f"""
    st=40'b1<<{s}; en=0; #1;
    if({{a,b,c}}!==0) $fatal(1,"OBLIGATION_FAIL: int_a int_b int_c ignore interrupt_enable_masks");
    en=40'b1<<{e}; #1;
    if({{a,b,c}}!==3'd{mask}) $fatal(1,"OBLIGATION_FAIL: int_a int_b int_c {name} field mismatch");
"""
    return body + DONE


def templates(top, module, spec, peers):
    if top == module == "e203_ifu" and all(s in spec for s in
            ("pc_rtvec", "ifu2biu_icb_cmd_addr", "hold valid", "stale response", "ifu_o_pc_vld")):
        return IFU_TESTS
    if top == "sdc_controller" and all(s in spec for s in ("wb_rst_i", "int_a", "int_b", "int_c", "interrupt")):
        if module == top:
            return {"interrupt-reset": SDC_RESET}
        if {r["local_port"] for r in peers} >= {"interrupt_status_fields", "interrupt_enable_masks"}:
            return {"interrupt-packing": interrupt_probe(peers)}
    return {}


def run_checks(root, module, files, tests, toolchain=None, *, budget=120):
    if not tests:
        return []
    deadline = time.monotonic() + min(120, budget)
    key = digest([module, files, tests])
    target = Path(root).resolve() / key
    candidate = target / "candidate"
    candidate.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        if Path(name).name != name:
            raise ValueError("Expected a frozen RTL basename")
        (candidate / name).write_text(data)
    results = []
    for i, (check, body) in enumerate(tests.items()):
        remaining = deadline - time.monotonic()
        if not body or i >= 6 or remaining <= 0:
            status, detail = "pending", "No unique binding or directed check budget exhausted"
        else:
            status, detail = _probe(candidate, target / check, dict(module=module, check_id=check),
                                    toolchain, body=body, timeout=remaining)
        results.append(dict(check_id=check, module=module, status=status, evidence=detail, fingerprint=key))
    return results



def recheck_top(descriptor, candidate, output):
    """Repeat only the public checks that were active for this frozen assembly."""
    import json

    top = descriptor.top_module
    if top not in ("sdc_controller", "e203_ifu"):
        return []
    report = descriptor.planning_output_root / f"generate/metadata/directed/{top}.json"
    if not report.is_file():
        return []
    try:
        previous = json.loads(report.read_text())
        registered = IFU_TESTS if top == "e203_ifu" else {"interrupt-reset": SDC_RESET}
        tests = {r["check_id"]: registered[r["check_id"]] for r in previous
                 if r["check_id"] in registered and r["status"] == "pass"}
        files = {f.name: f.read_text() for f in candidate.iterdir()
                 if f.is_file() and not f.is_symlink() and f.suffix in {".v", ".sv", ".vh", ".svh"}}
        return run_checks(output, top, files, tests)
    except (OSError, ValueError, KeyError, TypeError):
        return [dict(module=top, status="pending", evidence="Cannot bind the frozen directed checks")]
