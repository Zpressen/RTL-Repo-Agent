"""Offline replay of two archived native failures. No agent, API call or write into the original batch."""
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from zerorepo.experiments.rtl_temporal_checks import _probe, E203_TEMPORAL_CHECKS
from zerorepo.rtl_impl.module_planner.workflow import (
    NativePlannerRunner, NativeSkeleton, assembly_issues, driven_net_signals,
)
from zerorepo.rtl_impl.module_planner.agents.global_defines import ensure_header_prefix
from zerorepo.rtl_impl.module_planner.schemas.workflow import FRAGMENT_OBLIGATION_CHECKS

from zerorepo.experiments.native_probes import DMA


def read(path):
    return json.loads(path.read_text())


def replay(workspace, module, temp):
    state = workspace / "plan/state/native"
    runner = NativePlannerRunner(output_root=temp, settings={"method": "adaptive_v2"}, runtime=object())
    runner.graph = None
    runner._dispatch_jobs = lambda *args: []  # Only historical outputs may be used.
    runner.headers = {p.name: p.read_text() for p in (state / "headers").iterdir()}
    manifest = read(workspace / "generate/metadata/global_defines_manifest.json")
    runner.required_headers = [row["name"] for row in manifest["global_define_files"] if row["must_include"]]
    shutil.copytree(state / "headers", runner.state / "headers")
    shutil.copytree(workspace / "plan/revisions", runner.root / "plan/revisions")
    for src in (state / "attempts").iterdir():
        if not any(key.startswith(f"stage5/{module}/") for key in read(src / "attempt.json")["keys"]):
            continue
        dest = runner.state / "attempts" / src.name
        dest.mkdir(parents=True)
        for file in ("attempt.json", "request.json", "result.json"):
            shutil.copyfile(src / file, dest / file)
    gate = read(workspace / "plan/stage4/planning_gate_report.json")
    revision = gate["plan_revision"]
    plan = read(workspace / "plan/revisions" / revision / "plan.json")
    if module == "wb_dma":
        deferred = [o["id"] for o in plan["skeletons"][module]["obligations"]
                    if o["phase"] == "fragment" and o["check_id"] not in FRAGMENT_OBLIGATION_CHECKS]
        amendment = dict(module=module, base_revision=revision, reason="offline phase migration",
                         blocks={}, defer_obligations=deferred)
    else:
        amendment = read(state / "recovery_contract_amendment.json")
    runner._save("plan/state/native/recovery_contract_amendment.json", amendment)
    revision, plan = runner._apply_recovery_contract_amendment(revision, plan)
    skeleton = NativeSkeleton.model_validate(plan["skeletons"][module])
    order = plan["indices"][module]
    accepted = runner._generate_module(revision, module, skeleton, order, {}, plan["analysis"]["requirements"], amendment)
    code = "\n".join([skeleton.header, skeleton.declarations, *[accepted[bid]["code"] for bid in order], "endmodule", ""])
    nets = driven_net_signals(skeleton.header + "\n" + skeleton.declarations + "\nendmodule")
    nets.update(s for b in skeleton.blocks for s in b.combinational_writes)
    issues, report = assembly_issues(code, skeleton, module, child_interfaces={}, combinational_outputs=nets,
                                     **runner._compiler_options({}, "verify"))
    if issues or report.syntax_check["status"] != "pass":
        raise RuntimeError(issues or report.syntax_check)
    source = runner.root / "candidate"
    shutil.copytree(state / "headers", source)
    (source / (module + ".v")).write_text(ensure_header_prefix(code,runner.required_headers))
    results = {}
    for check, body in ({"dma": DMA} if module == "wb_dma" else E203_TEMPORAL_CHECKS).items():
        status, evidence = _probe(source, runner.root / check, dict(module=module,check_id=check), "", body=body)
        if status == "pending" and "could not bind" in evidence:
            status = "not_applicable"
        results[check] = {"status":status, "evidence":evidence}
    return {"module":module, "accepted":{k:v["attempt_id"] for k,v in accepted.items()},
            "assembly":"pass", "checks":results}


if __name__ == "__main__":
    os.environ["ZEROREPO_RTL_STAGE5_SINGLE_RECOVERY"] = "1"
    base = Path(sys.argv[1])
    for task, module in (("sdc_controller","wb_dma"), ("e203_ifu","e203_ifu_fetch")):
        with tempfile.TemporaryDirectory() as tmp:
            print(json.dumps(replay(base / task / "run_001/attempt_001/workspace", module, tmp)), flush=True)
