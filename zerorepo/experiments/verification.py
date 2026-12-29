"""Call the dataset's original verify_system contract in a separate process."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
import traceback
import types

from zerorepo.rtl_impl.simulation_metrics import metric_hints, simulation_metrics

from .common import atomic_json, digest, read_json, tree_fingerprint


def load_verifier(path: Path):
    # Do not create __pycache__ in the input snapshot. Register during exec for
    # verifiers that use dataclasses/type annotations at module scope.
    name = "_rtl_experiment_verify_" + digest(str(path))[:16]
    module = types.ModuleType(name)
    module.__file__ = str(path)
    sys.modules[name] = module
    try:
        exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)
    finally:
        sys.modules.pop(name, None)
    if not callable(getattr(module, "verify_system", None)):
        raise ValueError(f"Verifier must expose verify_system(generated_dir): {path}")
    return module


def inspect_task(task: dict, settings: dict) -> dict:
    """Read-only preflight. Capture external oracle paths before relocating input."""
    if task.get("benchmark") == "chipverilog":
        from .chipverilog import inspect
        return inspect(task, settings)
    if task.get("benchmark") == "realbench":
        from .realbench import inspect, validate_snapshot
        if task.get("oracle_snapshot"):
            validate_snapshot(task)
            return {"errors": [], "calibration_status": "pending_revalidation",
                    "reference_dir": task["oracle_snapshot"], "reference_files": {}}
        return inspect(task)
    module = load_verifier(Path(task["verifier"]))
    required = []
    explicit_reference = settings.get("tasks", {}).get(task["name"], {}).get("reference_dir")
    reference = Path(explicit_reference or getattr(module, "SYSTEM_TEST_DIR", task["directory"])).resolve()
    external_names = list(getattr(module, "GOLDEN_REF_FILES", ()))
    canonical_names = list(getattr(module, "CANONICAL_HEADERS", ()))
    if header := getattr(module, "CANONICAL_HEADER", None):
        canonical_names.append(header)
    external_names += canonical_names
    if stimulus := getattr(module, "STIMULUS_FILE", None):
        external_names.append(stimulus)
    if not explicit_reference and external_names and any(not (reference / name).is_file() for name in external_names):
        # Legacy dataset scripts derive REALBENCH_ROOT from __file__, which
        # changes when copied here. Rebase that same resource layout only when
        # the configured RealBench root contains every required oracle file.
        try:
            relative = reference.relative_to(Path(module.REALBENCH_ROOT).resolve())
            candidate = Path(settings["reference_root"]).expanduser().resolve() / relative
            if all((candidate / name).is_file() for name in external_names):
                reference = candidate
        except (AttributeError, KeyError, ValueError):
            pass
    required.extend(reference / name for name in external_names)
    if getattr(module, "TESTBENCH_FILE", None):
        base = Path(getattr(module, "SCRIPT_DIR", reference))
        required.append(base / module.TESTBENCH_FILE)
    if getattr(module, "TB", None):
        required.append(Path(task["verifier"]).parent / module.TB)
    missing = [str(path) for path in required if not path.is_file()]
    # Only genuinely external files belong here; public input is hashed as a tree.
    root = Path(task["directory"]).resolve()
    refs = {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in required if path.is_file() and not path.resolve().is_relative_to(root)}
    fixed = {name: refs[str(reference / name)] for name in canonical_names if str(reference / name) in refs}
    return {"reference_dir": str(reference), "reference_files": refs,
            **({"fixed_headers": fixed} if fixed else {}),
            "errors": ["Missing verification resource: " + p for p in missing]}


def prepare_module(descriptor: dict):
    root = Path(descriptor["snapshot"])
    if tree_fingerprint(root) != descriptor["input_fingerprint"]:
        raise ValueError("Original verification input snapshot changed")
    for name, expected in descriptor.get("reference_files", {}).items():
        if hashlib.sha256(Path(name).read_bytes()).hexdigest() != expected:
            raise ValueError(f"External verification resource changed: {name}")
    module = load_verifier(Path(descriptor["verifier"]))
    # Adapt paths/build parallelism only, never comparison logic or DUT sources.
    if hasattr(module, "SYSTEM_TEST_DIR"):
        module.SYSTEM_TEST_DIR = descriptor["reference_dir"]
    if descriptor.get("toolchain_bin") and hasattr(module, "CONDA_REALBENCH_BIN"):
        module.CONDA_REALBENCH_BIN = descriptor["toolchain_bin"]
    flags = list(getattr(module, "VERILATOR_FLAGS", []))
    for i, flag in enumerate(flags[:-1]):
        if flag == "-j":
            flags[i + 1] = "1"
    if flags:
        module.VERILATOR_FLAGS = flags
    return module


def verify(descriptor_path: Path, generated_dir: Path, output: Path) -> dict:
    descriptor = read_json(descriptor_path)
    if descriptor.get("verification_queue"):
        from .verification_service import request_verify
        return request_verify(descriptor, generated_dir, output)
    if descriptor.get("repair_budget_dir"):
        from .repair_budget import verify_submission
        return verify_submission(Path(descriptor["repair_budget_dir"]), generated_dir, output,
                                 lambda source, destination: _verify_unbudgeted(descriptor_path, source, destination))
    return _verify_unbudgeted(descriptor_path, generated_dir, output)


def _required_workflow_checks(result, descriptor, generated_dir, output):
    if descriptor.get("independent_probes"):
        return result
    if handoff_path := descriptor.get("native_assembly_handoff"):
        from .rtl_temporal_checks import check_required_obligations

        check_required_obligations(result, read_json(Path(handoff_path), {}), generated_dir, output, descriptor)
        if "required_obligations_fingerprint" in result:
            atomic_json(output / "evaluation.json", result)
    return result


def _verify_unbudgeted(descriptor_path: Path, generated_dir: Path, output: Path) -> dict:
    """The caller sets cwd=output. No process-global chdir in the scheduler."""
    descriptor = read_json(descriptor_path)
    output.mkdir(parents=True, exist_ok=True)
    if descriptor.get("benchmark") == "chipverilog":
        from .chipverilog import verify as verify_chipverilog
        return verify_chipverilog(descriptor_path, generated_dir, output)
    if descriptor.get("benchmark") == "realbench":
        from .realbench import simulate, finish
        try:
            calibration = descriptor.get("calibration", {})
            if calibration.get("status") != "pass":
                raise ValueError("RealBench original implementation calibration has not passed")
            result = simulate(descriptor, generated_dir, output)
            return _required_workflow_checks(result, descriptor, generated_dir, output)
        except Exception as exc:
            return finish({"status": "tool_error", "passed": False, "failure_kind": "verification_environment",
                           "top_module": descriptor["top_module"], "message": f"{type(exc).__name__}: {exc}"}, output)
    result = {"status": "tool_error", "passed": False, "message": "",
              "input_fingerprint": descriptor["input_fingerprint"], "source_dir": str(generated_dir),
              "output_dir": str(output)}
    if descriptor.get("repo_ablation") and generated_dir.is_dir():
        error, files = check_system_submission(generated_dir, descriptor.get("fixed_headers", {}))
        result["submitted_files"] = files
        if error:
            result.update(status="fail", failure_kind="submission", message=error,
                          source_fingerprint=tree_fingerprint(generated_dir))
            atomic_json(output / "evaluation.json", result)
            return result
    kept = []
    original_temp = tempfile.TemporaryDirectory

    class KeepTemporaryDirectory:
        def __init__(self, *args, **kwargs):
            # Old verifiers otherwise delete all useful build/log/wave evidence.
            kwargs["dir"] = str(output)
            self.name = tempfile.mkdtemp(*args, **kwargs)
            kept.append(Path(self.name))

        def __enter__(self):
            return self.name

        def __exit__(self, *args):
            return False

        def cleanup(self):
            pass

    with (output / "verifier_stdout.log").open("w", encoding="utf-8") as stdout, \
            (output / "verifier_stderr.log").open("w", encoding="utf-8") as stderr, \
            redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            if not generated_dir.is_dir() or not any(generated_dir.rglob("*.v")) and not any(generated_dir.rglob("*.sv")):
                result.update(status="fail", message="Agent produced no RTL files")
            else:
                module = prepare_module(descriptor)
                tempfile.TemporaryDirectory = KeepTemporaryDirectory
                answer = module.verify_system(str(generated_dir))
                if not isinstance(answer, tuple) or len(answer) != 2 or not isinstance(answer[0], bool):
                    raise ValueError("verify_system must return (bool, message)")
                passed, message = answer
                result.update(status="pass" if passed else "fail", passed=passed, message=str(message))
                metrics = simulation_metrics(str(message))
                if metrics["per_signal"] or metrics["total_samples_mismatch"] is not None:
                    result.update(metrics=metrics, samples=metrics["samples"],
                                  mismatches=metrics["signal_mismatch_sum"] or metrics["total_samples_mismatch"] or 0)
                # New dataset scripts expose structured tool-vs-design outcomes.
                detail = read_json(output / "result.json", {})
                if detail.get("status") in {"tool_error", "compile_timeout", "simulation_timeout"}:
                    result.update(status="tool_error", passed=False)
                result["verifier_status"] = detail.get("status")
                # A Verilator named-port diagnostic is a deterministic DUT
                # interface failure.  Keep it in the repairable failure lane
                # instead of treating the verifier process as unavailable.
                diagnostic_text = "\n".join((str(message), json.dumps(detail, ensure_ascii=False)))
                if result.get("status") == "tool_error" and re.search(
                        r"(?:PINNOTFOUND|Pin not found|Instance attempts to connect to|missing port)",
                        diagnostic_text, re.IGNORECASE):
                    result.update(status="fail", passed=False, failure_kind="compile")
                if not passed:
                    text = str(message).lower()
                    if descriptor.get("repo_ablation") and text.startswith("verilator compilation failed"):
                        result["failure_kind"] = "compile"
                    elif result.get("failure_kind") != "compile" and not detail and any(
                            marker in text for marker in ("not found", "file missing", "no such file", "timeout", "timed out")):
                        result["status"] = "tool_error"
        except Exception as exc:
            result.update(status="tool_error", message=f"{type(exc).__name__}: {exc}")
            traceback.print_exc()
        finally:
            tempfile.TemporaryDirectory = original_temp
    for directory in kept:
        wave = next(directory.rglob("wave.vcd"), None)
        if wave and not (output / "wave.vcd").exists():
            shutil.copy2(wave, output / "wave.vcd")
    result["source_fingerprint"] = tree_fingerprint(generated_dir) if generated_dir.is_dir() else None
    atomic_json(output / "evaluation.json", result)
    return _required_workflow_checks(result, descriptor, generated_dir, output)


def check_system_submission(root: Path, fixed_headers: dict) -> tuple[str | None, list[str]]:
    from .ablation import RTL_SUFFIXES
    from .realbench import clean_code, unsafe_submission

    tree_fingerprint(root)
    files = [file for file in sorted(root.iterdir()) if file.is_file() and file.suffix in RTL_SUFFIXES]
    names = [file.name for file in files]
    allowed = {file.resolve() for file in files} | {(root / name).resolve() for name in fixed_headers}
    for file in files:
        if file.name in fixed_headers and hashlib.sha256(file.read_bytes()).hexdigest() != fixed_headers[file.name]:
            return f"Canonical header was modified: {file.name}", names
        problem = unsafe_submission(clean_code(file.read_text(encoding="utf-8")), root, root, allowed)
        if problem:
            return f"{file.name}: {problem}", names
    return None, names


def public_system_evaluation(result: dict) -> dict:
    """Publish submitted-file diagnostics, DUT port errors and mismatch counts."""
    raw_status = result["status"]
    raw_message = str(result.get("message", ""))
    # A repository verifier can fail before producing a structured result when
    # Verilator rejects a named DUT port.  Preserve this deterministic compile
    # failure for the repair agent instead of collapsing it into a generic
    # ``tool_error`` that contains no actionable signal.
    compile_diagnostic = bool(re.search(
        r"(?:PINNOTFOUND|Pin not found|Instance attempts to connect to|missing port|Verilator compilation failed)",
        raw_message,
        re.IGNORECASE,
    ))
    status = "fail" if raw_status == "tool_error" and compile_diagnostic else raw_status
    public = {"status": status, "passed": status == "pass", "message": f"System verification: {status}"}
    metrics = simulation_metrics(result.get("message", ""))
    publish_metrics = status in {"pass", "fail"} and result.get("failure_kind") not in {"compile", "submission"}
    hints = metric_hints(metrics) if publish_metrics else []
    if hints:
        public.update(metrics=metrics, samples=metrics["samples"], first_fail_time=metrics["first_fail_time"],
                      mismatches=metrics["signal_mismatch_sum"] or metrics["total_samples_mismatch"] or 0)
        public["message"] += "\n" + "\n".join(hints)
    if status != "fail":
        if raw_status == "tool_error":
            public.update(
                failure_kind="verification_environment",
                message=raw_message or "System verification tool failed before producing a verdict.",
            )
        return public
    if result.get("failure_kind") == "submission":
        return {**public, "failure_kind": "submission", "message": result["message"]}
    interface_errors = []
    lines = []
    for line in result.get("message", "").splitlines():
        diagnostic = re.match(r"^(%(?:Error|Warning)(?:-[A-Z0-9_]+)?:\s+)([^:]+)(:\d+(?::\d+)?:\s*)(.*)$", line)
        if diagnostic and Path(diagnostic[2]).name in result.get("submitted_files", ()):
            lines.append(diagnostic[1] + Path(diagnostic[2]).name + diagnostic[3] + diagnostic[4])
        elif diagnostic and diagnostic[1].startswith("%Error"):
            if diagnostic[1].startswith("%Error-PINNOTFOUND:"):
                pin = re.fullmatch(r"Pin not found: ('[\w$]+')", diagnostic[4])
                if pin:
                    interface_errors.append(f"%Error: DUT is missing port {pin[1]}")
            else:
                pin = re.fullmatch(r"Instance attempts to connect to ('[\w$]+'), but it is a variable", diagnostic[4])
                if pin:
                    interface_errors.append(f"%Error: DUT is missing port {pin[1]} (declared as an internal signal)")
    lines.extend(hints)
    if result.get("failure_kind") == "compile" or (raw_status == "tool_error" and compile_diagnostic):
        # The reviewer consumes the message as well as the launcher exit code.
        # Keep the compile failure recognizable even without a publishable diagnostic.
        diagnostics = dict.fromkeys([*interface_errors, *lines])
        public.update(failure_kind="compile", message="\n".join(["%Error: Verilator compilation failed", *diagnostics]))
    elif lines or interface_errors:
        public["message"] = "\n".join([*interface_errors, *lines])
        public.setdefault("mismatches", 0)
    if checks := result.get("required_obligation_results"):
        public["required_obligation_results"] = [
            {key: check[key] for key in ("module", "obligation_id", "check_id", "status", "evidence")}
            for check in checks
        ]
        failures = [f"{check['module']}/{check['check_id']}: {check['evidence']}"
                    for check in checks if check["status"] != "pass"]
        if failures:
            public["message"] += "\n" + "\n".join(failures)
            public.setdefault("failure_kind", result.get("failure_kind") or "obligation_failure")
    return public


def write_launcher(path: Path, descriptor: Path, python: str, script: Path, history: Path,
                   *, private_evidence: bool = False, system_ablation: bool = False) -> None:
    """Public CLI and ZeroRepo verify_system entrypoints share the same adapter."""
    # The launcher changes its working directory to a per-verification scratch
    # directory before invoking the verifier.  Keep every control-plane path
    # absolute so a launcher created by a resume/debug path cannot silently
    # resolve its descriptor or history relative to that scratch directory.
    path = Path(path).expanduser().resolve()
    descriptor = Path(descriptor).expanduser().resolve()
    script = Path(script).expanduser().resolve()
    history = Path(history).expanduser().resolve()
    source = f'''# Generated experiment verification entrypoint; do not edit.
import json
from pathlib import Path
import subprocess
import shutil
import tempfile
import time

def verify_system(generated_dir):
    output = Path(tempfile.mkdtemp(prefix="check-", dir={str(history)!r}))
    command = [{python!r}, {str(script)!r}, "_verify", {str(descriptor)!r}, str(Path(generated_dir).resolve()), str(output)]
    if {private_evidence!r}:
        with (output / "verifier_launcher.log").open("w") as log:
            process = subprocess.run(command, cwd=output, stdout=log, stderr=subprocess.STDOUT)
    else:
        process = subprocess.run(command, cwd=output)
    result_path = output / "evaluation.json"
    result = json.loads(result_path.read_text()) if result_path.is_file() else {{"status": "tool_error", "message": "Verifier exited without a result"}}
    record = {{"time": time.time(), "status": result["status"], "output": str(output),
               "source_fingerprint": result.get("source_fingerprint"), "cached": result.get("cached", False),
               "candidate_index": result.get("candidate_index"), "repair_rounds_used": result.get("repair_rounds_used")}}
    if not result.get("budget_managed"):
        with (Path({str(history)!r}) / "calls.jsonl").open("a") as stream:
            stream.write(json.dumps(record) + "\\n")
    # Existing ZeroRepo reviewers consume evidence in their own working dir.
    work = Path.cwd().resolve()
    evidence = ("wave.vcd", "trace_report.json", "result.json", "evaluation.json", "source_manifest.json", "tb.sv", "compile.log", "sim.log", "compile_output.json", "sim_output.json")
    if {private_evidence!r}:
        if {system_ablation!r}:
            from zerorepo.experiments.verification import public_system_evaluation
            result.setdefault("submitted_files", [p.name for p in Path(generated_dir).iterdir() if p.is_file()]
                              if Path(generated_dir).is_dir() else [])
            result = public_system_evaluation(result)
        else:
            from zerorepo.experiments.realbench import public_evaluation
            result = public_evaluation(result, output)
        for name in ("result.json", "evaluation.json"):
            (work / name).write_text(json.dumps(result))
        evidence = ("wave.vcd", "trace_report.json")
    for name in evidence:
        source = output / name
        if not source.is_file() and work != output:
            (work / name).unlink(missing_ok=True)
        if source.is_file() and work != output:
            shutil.copy2(source, work / name)
    return process.returncode == 0 and result["status"] == "pass", result.get("message", "") + "\\nArtifacts: " + str(output)

if __name__ == "__main__":
    import sys
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python verify.py <generated-rtl-directory>")
    passed, message = verify_system(sys.argv[1])
    print(message)
    print("PASS" if passed else "FAIL")
    raise SystemExit(0 if passed else 1)
'''
    path.parent.mkdir(parents=True, exist_ok=True)
    history.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


def attach_workflow_evidence(evaluation: dict, handoff: dict, evidence: dict) -> dict:
    """Bind explicit observations from the trusted verifier to the frozen candidate.

    A successful benchmark verdict alone does not establish each temporal obligation.
    """
    snapshot = handoff["snapshot_fingerprint"]
    observed = {}
    if evidence.get("snapshot_fingerprint") == snapshot and evaluation.get("status") in {"pass", "fail"}:
        for check in evidence.get("checks", []):
            if check.get("status") in {"pass", "fail"} and check.get("evidence"):
                identity = (check.get("module"), check.get("obligation_id"), check.get("check_id"))
                observed[identity] = check
    obligations = []
    for item in handoff["pending_verification_obligations"]:
        identity = (item["module"], item["obligation_id"], item["check_id"])
        match = observed.get(identity, {})
        if match.get("fragments") != item.get("fragments"):
            match = {}
        obligations.append({**item, "status": match.get("status", "pending"), "evidence": match.get("evidence")})
    return {**evaluation, "snapshot_fingerprint": snapshot, "obligations": obligations}
