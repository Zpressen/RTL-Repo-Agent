"""Trusted, directed tests for deferred repository RTL obligations."""

import re
import shutil
import subprocess
import time
from pathlib import Path

from .common import digest


E203_TEMPORAL_CHECKS = {
    "jalr-read-once": r"""
reg jalr = 0;
wire rs1_read_en;
__DUT__ dut(.clk(clk), .rst_n(rst_n), .oitf_empty(1'b1), .ir_clearing(1'b0),
            .dec2ifu_rden(1'b0), .dec2ifu_rdidx(5'd0), .rs1_read_en(rs1_read_en));
integer cycle, reads;
task check_held_jalr;
begin
  jalr = 1;
  reads = 0;
  for (cycle = 0; cycle < 5; cycle = cycle + 1) begin
    #1;
    if (rs1_read_en === 1'b1) reads = reads + 1;
    if ((rs1_read_en !== 1'b0) && (rs1_read_en !== 1'b1))
      $fatal(1, "OBLIGATION_FAIL: unknown RS1 read enable");
    tick();
  end
  if (reads != 1)
    $fatal(1, "OBLIGATION_FAIL: held JALR issued %0d reads in five cycles, expected one", reads);
  jalr = 0;
  tick();
end
endtask
initial begin
  force dut.dec_jalr = jalr;
  force dut.dec_jalr_rs1idx = 5'd5;
  force dut.dec2ifu_rs1en = 0;
  tick();
  rst_n = 1;
  check_held_jalr();
  check_held_jalr();
  $fdisplay(proof, "two held general-register JALRs each issued one read");
  $fclose(proof);
  $finish;
end
""",
    "icb-cmd-stable-until-accepted": r"""
reg ir_ready = 1, cmd_ready = 0, rsp_valid = 0, req = 1;
reg [2:0] access_mode = 3'b001;
reg [31:0] pc = 32'h100;
wire cmd_valid;
wire [31:0] cmd_addr;
__DUT__ dut(.clk(clk), .rst_n(rst_n), .ir_input_ready(ir_ready), .icb_cmd_ready(cmd_ready),
            .icb_rsp_valid(rsp_valid), .rsp_ready(1'b1), .icb_cmd_valid(cmd_valid), .icb_cmd_addr(cmd_addr));
initial begin
  force dut.fetch_req = req;
  force dut.fetch_pc = pc;
  force dut.selected_target = 0;
  force dut.access_classification = access_mode;
  tick();
  rst_n = 1;
  #1;
  if (cmd_valid !== 1'b1 || cmd_addr !== 32'h100)
    $fatal(1, "OBLIGATION_FAIL: first command was not presented under backpressure");
  tick();
  ir_ready = 0;
  #1;
  if (cmd_valid !== 1'b1 || cmd_addr !== 32'h100)
    $fatal(1, "OBLIGATION_FAIL: first command valid or address changed before ready");
  rst_n = 0;
  tick();
  rst_n = 1;
  ir_ready = 1;
  cmd_ready = 1;
  access_mode = 3'b010;
  tick();
  req = 0;
  cmd_ready = 0;
  rsp_valid = 1;
  tick();
  rsp_valid = 0;
  #1;
  if (cmd_valid !== 1'b1 || cmd_addr !== 32'h102)
    $fatal(1, "OBLIGATION_FAIL: second command was not presented after first response");
  tick();
  pc = 32'h300;
  #1;
  if (cmd_valid !== 1'b1 || cmd_addr !== 32'h102)
    $fatal(1, "OBLIGATION_FAIL: second command valid or address changed before ready");
  $fdisplay(proof, "first and second command survived the tested stalls");
  $fclose(proof);
  $finish;
end
""",
}


def required_obligations(handoff):
    return [item for item in handoff.get("pending_verification_obligations", ()) if item.get("evidence_required")]


def required_obligations_fingerprint(handoff):
    required = required_obligations(handoff)
    return digest([required, E203_TEMPORAL_CHECKS]) if required else None


def _probe(candidate, output, item, toolchain, *, body=None, timeout=None):
    from .realbench import compilation_sources, unsafe_submission

    deadline = time.monotonic() + min(timeout, 30) if timeout is not None else None

    def remaining():
        return max(0, deadline - time.monotonic()) if deadline is not None else 30

    name = item["module"]
    body = body or E203_TEMPORAL_CHECKS.get(item["check_id"])
    if not body or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", name):
        return "pending", "No trusted directed test is registered for this obligation"
    tools = [str(path) if toolchain and (path := Path(toolchain) / tool).is_file() else shutil.which(tool)
             for tool in ("iverilog", "vvp")]
    if not all(tools):
        return "pending", "Icarus Verilog is unavailable for the directed test"
    files = {file.resolve() for file in candidate.iterdir() if file.is_file()}
    if any(unsafe_submission(file.read_text(errors="replace"), candidate, candidate, files)
           for file in files if file.suffix in {".v", ".sv", ".vh", ".svh"}):
        return "pending", "Candidate source is outside the trusted simulator input contract"
    output.mkdir(parents=True, exist_ok=True)
    tb = output / "obligation_tb.sv"
    image = output / "obligation.vvp"
    proof = output / "proof.txt"
    proof.unlink(missing_ok=True)
    tb.write_text("module zerorepo_obligation_tb;\nreg clk=0, rst_n=0;\n"
                  'integer proof;\ninitial proof = $fopen("proof.txt", "w");\n'
                  "task tick; begin #1 clk=1; #1 clk=0; end endtask\n"
                  + body.replace("__DUT__", name) + "\nendmodule\n")
    sources = [str(candidate / source) for source in compilation_sources(candidate)]
    command = [tools[0], "-g2012", "-s", "zerorepo_obligation_tb", "-I", str(candidate),
               "-o", str(image), *sources, str(tb)]
    try:
        build = subprocess.run(command, cwd=output, capture_output=True, text=True, timeout=remaining())
        (output / "compile.log").write_text(build.stdout + build.stderr)
        if build.returncode:
            return "pending", "Directed test could not bind the required RTL signals"
        sim = subprocess.run([tools[1], str(image)], cwd=output, capture_output=True, text=True, timeout=remaining())
        (output / "simulation.log").write_text(sim.stdout + sim.stderr)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "pending", f"Directed test unavailable: {type(exc).__name__}"
    for line in sim.stdout.splitlines() + sim.stderr.splitlines():
        if sim.returncode and "OBLIGATION_FAIL: " in line and (deadline is None or "obligation_tb.sv:" in line):
            return "fail", line.split("OBLIGATION_FAIL: ", 1)[1]
    if sim.returncode == 0 and proof.is_file() and (evidence := proof.read_text().strip()):
        return "pass", evidence
    return "pending", "Directed test exited without its completion evidence"


def check_required_obligations(result, handoff, candidate, output, descriptor):
    required = required_obligations(handoff)
    if not required or result.get("status") not in {"pass", "fail"}:
        return
    result["required_obligations_fingerprint"] = required_obligations_fingerprint(handoff)
    records = []
    for index, item in enumerate(required):
        if result.get("failure_kind") in {"compile", "submission"}:
            status, evidence = "pending", "Candidate must compile and pass submission checks before simulation"
        elif descriptor.get("name") == "e203_ifu" and candidate.is_dir():
            status, evidence = _probe(candidate.resolve(), (output / "obligations" / str(index)).resolve(),
                                      item, descriptor.get("toolchain_bin") or "")
        else:
            status, evidence = "pending", "No trusted directed test is registered for this task"
        records.append({**item, "status": status, "evidence": evidence})
    result["required_obligation_results"] = records
    result["benchmark_status"] = result["status"]
    failed = [item for item in records if item["status"] == "fail"]
    pending = [item for item in records if item["status"] == "pending"]
    if failed or (pending and result["status"] == "pass"):
        message = "\n".join(f"{item['module']}/{item['check_id']}: {item['evidence']}" for item in failed + pending)
        if result["status"] == "pass":
            result["failure_kind"] = "obligation_failure" if failed else "obligation_pending"
        result.update(status="fail", passed=False, message=f"{result.get('message', '')}\n{message}".strip())
