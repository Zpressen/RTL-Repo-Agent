"""Post-freeze pilot probes. Never part of the generation workspace or repair feedback."""
from .common import atomic_json, tree_fingerprint
from .rtl_temporal_checks import E203_TEMPORAL_CHECKS, _probe

SDC = r"""
reg cyc=0, we=0;
wire ack;
wire [31:0] data;
__DUT__ dut(.wb_clk_i(clk), .wb_rst_i(!rst_n), .wb_sel_i(4'hf), .wb_dat_i(32'd1),
  .wb_dat_o(data), .wb_adr_i(8'h28), .wb_we_i(we), .wb_cyc_i(cyc), .wb_stb_i(cyc), .wb_ack_o(ack),
  .card_detect(1'b0), .m_wb_dat_i(32'd0), .m_wb_ack_i(1'b0),
  .sd_cmd_dat_i(1'b1), .sd_dat_dat_i(4'hf));
integer n;
task transfer(input wr);
begin
  cyc=1; we=wr; #1;
  for(n=0; n<64 && ack!==1'b1; n=n+1) tick();
  if (ack!==1'b1) $fatal(1,"OBLIGATION_FAIL: missing Wishbone acknowledgment");
  if (!wr && data[0]!==1'b1) $fatal(1,"OBLIGATION_FAIL: SRST readback mismatch");
  tick(); cyc=0; we=0; tick();
end
endtask
initial begin
  tick(); tick(); rst_n=1; tick(); transfer(1); transfer(0);
  $fdisplay(proof,"SRST write and read completed"); $fclose(proof); $finish;
end
"""

IFU = r"""
wire v, iv, out_valid;
wire [31:0] addr;
wire [15:0] ia;
reg [31:0] saved;
reg ready=1, channel;
integer n;
__DUT__ dut(.clk(clk), .rst_n(rst_n), .itcm_nohold(1'b0), .pc_rtvec(32'h80000000),
  .ifu2itcm_holdup(1'b0), .itcm_region_indic(32'h00000000),
  .ifu2itcm_icb_cmd_valid(iv), .ifu2itcm_icb_cmd_ready(1'b0), .ifu2itcm_icb_cmd_addr(ia),
  .ifu2itcm_icb_rsp_valid(1'b0), .ifu2itcm_icb_rsp_err(1'b0), .ifu2itcm_icb_rsp_rdata(64'b0),
  .ifu2biu_icb_cmd_ready(1'b0), .ifu2biu_icb_cmd_valid(v), .ifu2biu_icb_cmd_addr(addr),
  .ifu2biu_icb_rsp_valid(1'b0), .ifu2biu_icb_rsp_err(1'b0), .ifu2biu_icb_rsp_rdata(32'b0),
  .ifu_o_valid(out_valid), .ifu_o_ready(ready), .pipe_flush_req(1'b0), .pipe_flush_pc(32'b0),
  .pipe_flush_add_op1(32'b0), .pipe_flush_add_op2(32'b0), .ifu_halt_req(1'b0),
  .oitf_empty(1'b1), .rf2ifu_x1(32'b0), .rf2ifu_rs1(32'b0), .dec2ifu_rden(1'b0),
  .dec2ifu_rs1en(1'b0), .dec2ifu_rdidx(5'b0), .dec2ifu_mulhsu(1'b0), .dec2ifu_div(1'b0),
  .dec2ifu_rem(1'b0), .dec2ifu_divu(1'b0), .dec2ifu_remu(1'b0));
initial begin
  tick(); tick();
  if(out_valid!==1'b0) $fatal(1,"OBLIGATION_FAIL: valid during reset");
  rst_n=1; #1;
  for(n=0; n<32 && iv!==1'b1 && v!==1'b1; n=n+1) tick();
  if((iv^v)!==1'b1) $fatal(1,"OBLIGATION_FAIL: expected exactly one first fetch");
  channel=iv; saved=channel ? ia : addr;
  if (^saved===1'bx) $fatal(1,"OBLIGATION_FAIL: unknown address");
  tick(); ready=0;
  repeat(5) begin
    #1;
    if(iv!==channel || v!==!channel || (channel ? ia : addr)!==saved)
      $fatal(1,"OBLIGATION_FAIL: changed request while stalled");
    tick();
  end
  $fdisplay(proof,"reset and first ICB command stable under stall"); $fclose(proof); $finish;
end
"""

DMA = r"""
reg fe=1, empty=1, ack=0;
wire cyc, stb, we, wr_tx, rd;
wire [31:0] din,dout,addr;
__DUT__ dut(.wb_clk_i(clk),.reset(!rst_n),.dma_en(1'b1),.fe(fe),.empty(empty),
   .dat_o(32'hface),.m_wb_dat_i(32'hfeed),.m_wb_ack_i(ack),
   .m_wb_adr_o(addr),.m_wb_we_o(we),.m_wb_dat_o(dout),.m_wb_cyc_o(cyc),.m_wb_stb_o(stb),
   .wr_tx(wr_tx),.din(din),.rd(rd));
initial begin
  tick(); rst_n=1; tick();
  if({cyc,stb,rd,wr_tx}!==4'b0) $fatal(1,"OBLIGATION_FAIL: idle");
  fe=0; tick(); tick();
  if({cyc,stb,we,wr_tx}!==4'b1100 || addr!==0) $fatal(1,"OBLIGATION_FAIL: TX stall");
  ack=1; tick();
  if({cyc,stb,wr_tx}!==3'b001 || din!==32'hfeed) $fatal(1,"OBLIGATION_FAIL: TX ack");
  fe=1; ack=0; tick();
  if(wr_tx!==0) $fatal(1,"OBLIGATION_FAIL: repeated TX push");
  empty=0; tick();
  if({cyc,stb,we,rd}!==4'b1111 || dout!==32'hface) $fatal(1,"OBLIGATION_FAIL: RX");
  empty=1; tick();
  if({cyc,stb,we,rd}!==4'b1110 || dout!==32'hface) $fatal(1,"OBLIGATION_FAIL: RX stall");
  ack=1; tick();
  if({cyc,stb,rd}!==3'b0) $fatal(1,"OBLIGATION_FAIL: RX ack");
  $fdisplay(proof,"TX/RX stall and ACK checks completed"); $fclose(proof); $finish;
end
"""


INTERNAL = {
    "sdc_controller": ("wb_dma", {"dma": DMA}),
    "e203_ifu": ("e203_ifu_fetch", E203_TEMPORAL_CHECKS),
}

PROBES = {"sdc_controller": ("srst_readback", SDC), "e203_ifu": ("reset_icb_stall", IFU)}


def evaluate(task, source, output, toolchain, result):
    if task not in PROBES or result.get("status") not in {"pass", "fail"}:
        return {}
    check_id, body = PROBES[task]
    before = tree_fingerprint(source)
    if before != result["source_fingerprint"]:
        raise ValueError("Post-verification source changed")
    status, evidence = _probe(source.resolve(), (output/"held_out").resolve(),
                              {"module":task,"check_id":check_id}, toolchain, body=body)
    # Internal names are implementation-dependent. These observations never determine the common score.
    internal = {}
    module, checks = INTERNAL[task]
    for name, test in checks.items():
        if not (source / (module + ".v")).is_file() and not any(
                ("module " + module) in f.read_text(errors="replace") for f in source.glob("*.v")):
            internal[name] = dict(status="not_applicable", evidence="Internal module absent")
            continue
        outcome, info = _probe(source.resolve(), (output / "held_out_internal" / name).resolve(),
                               dict(module=module, check_id=name), toolchain, body=test)
        if outcome == "pending" and "could not bind" in info:
            outcome = "not_applicable"
        internal[name] = dict(status=outcome, evidence=info)
    if tree_fingerprint(source) != before:
        raise ValueError("Held-out probe changed the source")
    record = dict(status=status, evidence=evidence, check_id=check_id, source_fingerprint=before, internal=internal)
    atomic_json(output/"held_out.json", record)
    result.update(held_out=record, benchmark_status=result.get("benchmark_status",result["status"]))
    if result["status"] == "pass" and status != "pass":
        result.update(status="fail" if status=="fail" else "verification_pending", passed=False,
                      failure_kind="held_out_failure" if status=="fail" else "obligation_pending",
                      message=f"{check_id}: {evidence}")
    return record
