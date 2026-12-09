"""RealBench module inputs and trusted, original-testbench simulation.

The original checkout is read only. Public specifications and private oracle
resources are frozen separately; no model is used for calibration.
"""
from __future__ import annotations

import ast
import fcntl
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import time

from .common import atomic_json, digest, read_json, tree_fingerprint, process_identity, terminate_tree

VERSION = "realbench-module-v1"
SOURCE_SUFFIXES = {".v", ".sv", ".vh", ".svh"}
MODULE = re.compile(r"\bmodule\s+([A-Za-z_][A-Za-z0-9_$]*)\b")
SYSTEM_ROOTS = ("sdc_controller", "aes_cipher_top", "aes_inv_cipher_top", "e203_cpu_top",
                "e203_ifu", "e203_exu_alu")


def clean_code(text: str) -> str:
    return re.sub(r"/\*.*?\*/|//[^\n]*", "", text, flags=re.S)


def interfaces(text: str) -> dict[str, str]:
    """Extract declarations only, including non-ANSI ports and public parameters."""
    result = {}
    for match in re.finditer(r"\bmodule\s+(\w+)\b(.*?)\bendmodule\b", clean_code(text), re.S):
        body = match[2]
        end = body.find(";")
        if end < 0:
            continue
        # Match adjacent declarations too (the separator may have been consumed).
        port_body = re.sub(r"\b(?:function|task)\b.*?\bend(?:function|task)\b", "", body[end+1:], flags=re.S)
        # Keep the condition surrounding a declaration. Flattening ifdef branches
        # turns mutually exclusive parameters/ports into duplicate declarations.
        # Discard empty implementation-only branches; never publish their code.
        groups = [([], False)]
        # RealBench also uses `else `ifdef MACRO on a single line.
        pattern = r"(`(?:ifdef|ifndef|elsif)\b[ \t]+\w+|`(?:else|endif)\b)|\b((?:input|output|inout|parameter)\b[^;]*;)"
        for token in re.finditer(pattern, port_body, re.M):
            directive, declaration = token.groups()
            if declaration:
                groups[-1][0].append(declaration.strip())
                groups[-1] = (groups[-1][0], True)
            elif re.match(r"`(?:ifdef|ifndef)\b", directive):
                groups.append(([directive.strip()], False))
            elif directive.startswith('`endif'):
                if len(groups) == 1:
                    raise ValueError(f"Unbalanced conditional module interface: {match[1]}")
                lines, populated = groups.pop()
                if populated:
                    groups[-1][0].extend([*lines, directive.strip()])
                    groups[-1] = (groups[-1][0], True)
            else:
                groups[-1][0].append(directive.strip())
        if len(groups) != 1:
            raise ValueError(f"Unbalanced conditional module interface: {match[1]}")
        declarations = groups[0][0]
        result[match[1]] = "module " + match[1] + body[:end+1] + "\n" + "\n".join(declarations) + "\nendmodule\n"
    return result


def discover(root: Path) -> dict[str, dict]:
    source = root / "benchmark_info.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    info = next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "benchmark_info" for t in n.targets))
    tasks = {}
    for family, members in info.items():
        if not re.fullmatch(r"[A-Za-z0-9_]+", family):
            raise ValueError("Invalid RealBench family")
        for name, dependencies in members.items():
            if not re.fullmatch(r"[A-Za-z0-9_]+", name) or name in tasks:
                raise ValueError(f"Invalid or duplicate RealBench module: {name}")
            directory = root / family / name
            tasks[name] = {"name": name, "benchmark": "realbench", "task_level": "module", "family": family,
                           "top_module": name, "directory": str(directory), "dataset_root": str(root),
                           "spec": str(directory / (name + ".md")), "verifier": "realbench_module_verify.py",
                           "dependencies": dependencies}
    return tasks


def task_groups(tasks: dict[str, dict]) -> dict[str, list[str]]:
    """Expand system roots transitively, preserving benchmark_info module order."""
    groups = {}
    for name, task in tasks.items():
        groups.setdefault(task["family"], []).append(name)
    groups = {name: members for name, members in groups.items() if name not in tasks}
    for root in SYSTEM_ROOTS:
        if root not in tasks:
            continue
        reached = set()
        pending = [root]
        while pending:
            name = pending.pop()
            if name in reached or name not in tasks:
                continue  # External fixed dependencies are not benchmark tasks.
            reached.add(name)
            pending.extend(tasks[name].get("dependencies", []))
        groups[root] = [name for name in tasks if name in reached]
    if "sdc_controller" in groups:
        groups["sdc_controller_top"] = list(groups["sdc_controller"])
    return groups


def select_tasks(tasks: dict[str, dict], selectors: list[str]) -> tuple[dict[str, dict], list[str] | None]:
    if "all" in selectors:
        if selectors != ["all"]:
            raise ValueError("Use --tasks all by itself")
        return tasks, None
    groups = task_groups(tasks)
    unknown = {selector for selector in selectors
               if (selector[7:] not in tasks if selector.startswith("module:")
                   else selector not in tasks and selector not in groups)}
    if unknown:
        raise ValueError("Unknown tasks or RealBench groups: " + ", ".join(sorted(unknown)))
    names = list(dict.fromkeys(name for selector in selectors
                              for name in ([selector[7:]] if selector.startswith("module:")
                                           else groups.get(selector, [selector]))))
    ordered = names if any(selector in groups for selector in selectors) else None
    return {name: tasks[name] for name in names}, ordered


def resources(task: dict) -> list[Path]:
    directory = Path(task["directory"])
    oracle = directory / "verification"
    required = [Path(task["spec"]), oracle / "Makefile", oracle / (task["name"] + "_top.sv"),
                oracle / (task["name"] + "_ref.sv"), oracle / (task["name"] + "_testbench.sv")]
    root = Path(task["dataset_root"])
    if task["family"] == "sdc":
        required.append(root / "sdc/sd_defines/sd_defines.md")
    if task["family"] == "e203_hbirdv2":
        required.extend(root / p for p in ("e203_hbirdv2/e203_defines/e203_defines.md", "e203_hbirdv2/config/config.md"))
    return required


def oracle_files(directory: Path):
    # Original runner copies flat template files. Never import cached obj_dir/logs.
    return [p for p in sorted(directory.iterdir()) if p.is_file() and not p.name.startswith(".")
            and p.suffix not in {".vcd", ".dat", ".log", ".pyc"}]


def inspect(task: dict) -> dict:
    required = resources(task)
    errors = ["Missing RealBench resource: " + str(p) for p in required if not p.is_file()]
    if not errors:
        flags_from_makefile(required[1])
    return {"errors": errors, "calibration_status": "pending", "reference_files": {},
            "reference_dir": str(Path(task["directory"]) / "verification")}


def snapshot(task: dict, public: Path, private: Path, *, module_planning: bool = False) -> dict:
    public.mkdir(parents=True)
    private.mkdir(parents=True)
    directory, name = Path(task["directory"]), task["name"]
    oracle = directory / "verification"
    for path in oracle_files(oracle):
        if path.is_symlink():
            raise ValueError(f"Oracle symlink is not allowed: {path}")
        shutil.copy2(path, private / path.name)
    original = Path(task["spec"]).read_text(encoding="utf-8")
    behavior_end = len(original)
    root = Path(task["dataset_root"])
    source_hashes = {str(Path(task["spec"])): hashlib.sha256(original.encode()).hexdigest()}
    for path in resources(task)[5:]:
        text = path.read_text(encoding="utf-8")
        original += "\n\n" + text
        source_hashes[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    configuration_end = len(original)
    signatures = {}
    for path in private.iterdir():
        if path.suffix in {".v", ".sv"} and not path.name.endswith(("_ref.sv", "_testbench.sv", "_stimulus_gen.sv", "_top.sv")):
            signatures.update(interfaces(path.read_text(encoding="utf-8")))
    target_interface = interfaces((private / (name + "_top.sv")).read_text(encoding="utf-8")).get(name, "")
    # All dependency implementations remain oracle-only. Macro-only headers are public.
    for path in private.iterdir():
        if path.suffix in SOURCE_SUFFIXES and not MODULE.search(clean_code(path.read_text(encoding="utf-8"))):
            shutil.copy2(path, public / path.name)
    if (directory / "figures").is_dir():
        tree_fingerprint(directory / "figures")
        shutil.copytree(directory / "figures", public / "figures")
    # Also preserve local Markdown image references outside the conventional figures/ directory.
    from urllib.parse import unquote
    for ref in re.findall(r"!\[[^\]]*\]\(([^)]+)\)", original):
        relative = Path(unquote(ref.strip()))
        source = (directory / relative).resolve()
        if relative.is_absolute() or ".." in relative.parts or not source.is_relative_to(directory.resolve()):
            continue
        if source.is_file() and source.suffix.lower() in {".png", ".jpg", ".jpeg", ".svg", ".webp", ".bmp"}:
            destination = public / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
    public_context = {"version": VERSION, "task_level": "module", "benchmark": "realbench", "family": task["family"], "top_module": name,
                      "external_modules": sorted(signatures), "dependency_interfaces": signatures,
                      "fixed_headers": sorted(p.name for p in public.iterdir() if p.suffix in SOURCE_SUFFIXES),
                      "resource_fingerprint": tree_fingerprint(private),
                      "header_fingerprints": {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                                              for p in public.iterdir() if p.suffix in SOURCE_SUFFIXES},
                      "target_interface": target_interface}
    boundary = ("\n\n## Module experiment boundary\nGenerate only `" + name + "` and necessary private helpers. "
                "The verification environment supplies the external modules listed in task_context.json; "
                "do not generate or redefine those modules. Preserve the exact target ports and parameters.\n\n"
                "### Required target interface\n```verilog\n" + target_interface + "```\n\n"
                "### Fixed dependency interfaces (declarations only)\n```verilog\n" + "\n".join(signatures.values()) + "```\n")
    if module_planning:
        public_context["planning_sources"] = {
            "file": name + ".md",
            "behavior_end": behavior_end,
            "configuration_end": configuration_end,
        }
        public_context["direct_dependencies"] = list(task.get("dependencies", ()))
    (public / (name + ".md")).write_text(original + boundary, encoding="utf-8")
    atomic_json(public / "task_context.json", public_context)
    (public / "verify_test").mkdir()
    # Replaced with an attempt-specific launcher at agent preparation time.
    (public / "verify_test/realbench_module_verify.py").write_text("# Trusted module verification is supplied by the experiment launcher.\n")
    return {"oracle_snapshot": str(private), "oracle_fingerprint": tree_fingerprint(private),
            "source_spec_fingerprints": source_hashes, **public_context}


def flags_from_makefile(path: Path) -> list[str]:
    flags = []
    for line in path.read_text().splitlines():
        match = re.match(r"\s*VERILATOR_FLAGS\s*\+=\s*(.*)", line)
        if match:
            flags.extend(shlex.split(match[1].split("#", 1)[0]))
    if not flags or "$" in " ".join(flags):
        raise ValueError(f"Unsupported RealBench Makefile flags: {path}")
    cleaned = []
    skip = False
    for flag in flags:
        if skip:
            skip = False
            continue
        if flag in {"-j", "-I"}:
            skip = True
            continue
        if flag.startswith("-I"):
            continue  # Templates are flat; frozen macro headers are in cwd.
        cleaned.append(flag)
    return [*cleaned, "-j", "1", "-I."]


def command(argv: list[str], cwd: Path, timeout: float, log: Path) -> dict:
    started = time.monotonic()
    proc = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, errors="replace", start_new_session=True)
    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        terminate_tree(process_identity(proc.pid), grace=.5)
        stdout, stderr = proc.communicate()
    result = {"command": argv, "exit_code": proc.returncode, "timed_out": timed_out,
              "duration_seconds": time.monotonic() - started,
              "stdout": stdout, "stderr": stderr}
    log.write_text(shlex.join(argv) + "\n" + stdout + "\n" + stderr, encoding="utf-8")
    atomic_json(log.with_name(log.stem + "_output.json"), result)
    return result


def compile_command(argv: list[str], cwd: Path, timeout: float, log: Path) -> dict:
    """One compiler process tree per user, across batches and verifier workers.

    Waiting is outside the compiler deadline. Do not use TMPDIR here: agents
    receive isolated TMPDIRs, which would silently turn this into per-run locks.
    """
    root = Path("/tmp") / f"zerorepo-realbench-{os.getuid()}"
    root.mkdir(mode=0o700, exist_ok=True)
    if root.stat().st_uid != os.getuid() or root.is_symlink():
        raise ValueError("Unsafe RealBench compiler lock directory")
    started = time.monotonic()
    with (root / "compile.lock").open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        waited = time.monotonic() - started
        result = command(argv, cwd, timeout, log)
        result["compile_queue_seconds"] = waited
        atomic_json(log.with_name(log.stem + "_output.json"), result)
        return result


def parse_simulation(stdout: str, exit_code: int, expected_samples: int | None = None) -> dict:
    summary = re.findall(r"(?:Hint:\s*)?Total mismatched samples is\s*(\d+)\s*out of\s*(\d+)\s*samples", stdout, re.I)
    if not summary:
        summary = re.findall(r"Mismatches:\s*(\d+)\s*in\s*(\d+)\s*samples", stdout, re.I)
    failures = []
    for line in stdout.splitlines():
        match = re.search(r"(.+?)\s+has\s+(\d+)\s+mismatches.*?(?:time\s+)(\d+)", line, re.I)
        if match and int(match[2]):
            failures.append({"signal": match[1].replace("Hint: Output", "").strip(" .'\""),
                             "mismatches": int(match[2]), "time": int(match[3])})
    counts = [tuple(map(int, item)) for item in summary]
    result = {"status": "inconclusive", "passed": False, "failure_kind": "incomplete_simulation",
              "mismatches": max((x[0] for x in counts), default=None),
              "samples": counts[-1][1] if counts else None, "failures": failures,
              "first_failure_time": min((f["time"] for f in failures), default=None)}
    if exit_code:
        result.update(status="fail", failure_kind="simulation_runtime")
    elif not counts or any(n <= 0 or m < 0 or m > n for m, n in counts) or len(set(counts)) != 1:
        pass
    elif any(m > 0 for m, _ in counts) or failures or re.search(r"assertion failed|%Error|SIMULATION FAILED", stdout, re.I):
        result.update(status="fail", failure_kind="function")
    elif "Simulation finished at" not in stdout or (expected_samples is not None and counts[-1][1] != expected_samples):
        pass
    else:
        result.update(status="pass", passed=True, failure_kind=None)
    return result


def validate_snapshot(desc: dict):
    if tree_fingerprint(Path(desc["snapshot"])) != desc["input_fingerprint"]:
        raise ValueError("Original verification input snapshot changed")
    if tree_fingerprint(Path(desc["oracle_snapshot"])) != desc["oracle_fingerprint"]:
        raise ValueError("RealBench oracle snapshot changed")


def verilator_warning_exit(exit_code: int, stdout: str, stderr: str) -> bool:
    errors = re.findall(r"^%Error[^\n]*", stdout + "\n" + stderr, re.M)
    return exit_code > 0 and bool(errors) and all(
        re.fullmatch(r"%Error: Exiting due to \d+ warning(?:s|\(s\))?\s*", line) for line in errors)


def interface_ports(verilator: str, directory: Path, sources: list[str], top: str) -> dict:
    """Compare active-config boundaries, not textual ANSI/non-ANSI spellings."""
    from zerorepo.rtl_impl.rtl_kg.structure import parse_modules
    from zerorepo.rtl_impl.port_contracts import normalize_width
    from zerorepo.rtl_impl import reference_isolation
    command = [verilator, "-E", "-P", "-I.", *sources]
    launch = reference_isolation.compiler_command if reference_isolation.enabled() else lambda argv, **_: argv
    started = time.monotonic()
    proc = subprocess.run(launch(command, cwd=directory), cwd=directory, text=True, capture_output=True, timeout=30)
    if verilator_warning_exit(proc.returncode, proc.stdout, proc.stderr):
        # Use the same warning policy as the full build, while keeping source errors fatal.
        retry = [*command[:3], "-Wno-fatal", *command[3:]]
        proc = subprocess.run(launch(retry, cwd=directory), cwd=directory, text=True, capture_output=True,
                              timeout=max(.01, 30 - (time.monotonic() - started)))
    if proc.returncode:
        raise ValueError("Cannot preprocess module interface: " + proc.stderr[-2000:])
    module = next((m for m in parse_modules(proc.stdout, normalize=True) if m["name"] == top), None)
    if module is None or "interface_incomplete" in module["diagnostics"]:
        raise ValueError("Cannot read module interface: " + top)
    def width(value):
        normalized = normalize_width(value)
        try:
            node = ast.parse(normalized, mode="eval")
            allowed = (ast.Expression, ast.Constant, ast.BinOp, ast.UnaryOp, ast.Add, ast.Sub, ast.Mult,
                       ast.Div, ast.FloorDiv, ast.Mod, ast.USub, ast.UAdd)
            if all(isinstance(n, allowed) for n in ast.walk(node)) and len(normalized) < 100 and all(
                    isinstance(n.value, int) and abs(n.value) <= 1_000_000 for n in ast.walk(node) if isinstance(n, ast.Constant)):
                # Arithmetic only; no names, attributes, indexing or calls are admitted.
                return str(int(eval(compile(node, "<port-width>", "eval"), {"__builtins__": {}})))
        except (ValueError, SyntaxError, TypeError, ArithmeticError):
            pass
        return normalized
    return {p: {"direction": attrs["dir"], "width": width(attrs.get("width_expr") or "1"),
                "signed": bool(attrs.get("signed"))} for p, attrs in module["ports"]}


def compilation_sources(directory: Path) -> list[str]:
    files = [p for p in sorted(directory.rglob("*")) if p.is_file() and p.suffix in SOURCE_SUFFIXES]
    included = set()
    for source in files:
        for name in re.findall(r'^\s*`include\s+"([^"]+)"', clean_code(source.read_text(errors="replace")), re.M):
            for candidate in (source.parent / name, directory / name):
                if candidate.is_file():
                    included.add(candidate.resolve())
    return [p.relative_to(directory).as_posix() for p in files if p.suffix in {".v", ".sv"} and p.resolve() not in included]


RTL_TOKENS = re.compile(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|`\w+|\$\w+|\b(?:import|export)\b', re.S)
RTL_EXTERNAL_IO = {"$system", "$fopen", "$readmemh", "$readmemb", "$writememh", "$writememb",
                   "$dumpfile", "$save", "$restart", "$input", "$log", "$key"}


def unsafe_submission(source: str, directory: Path, build: Path, allowed: set[Path]) -> str | None:
    tokens = RTL_TOKENS.finditer(source)
    for token in tokens:
        value = token[0]
        if value in RTL_EXTERNAL_IO or value in {"`verilator_config", "`line"}:
            return f"Submitted RTL cannot use {value} in the benchmark verifier"
        if value in {"import", "export"} and re.match(r'\s*"DPI', source[token.end():]):
            return "Submitted RTL cannot use foreign code in the benchmark verifier"
        if value != "`include":
            continue
        match = re.match(r'\s*"([A-Za-z0-9_./-]+)"', source[token.end():])
        if match is None:
            return "Include must name a submitted file or a fixed macro header using a literal relative path"
        name = Path(match[1])
        candidates = {(root / name).resolve() for root in (directory, build)}
        if name.is_absolute() or not candidates & allowed or any(p.is_file() for p in candidates - allowed):
            return f"Include must select submitted sources or fixed macro headers: {name}"
    return None


def simulate(desc: dict, generated: Path | None, output: Path, *, lint_top: str | None = None) -> dict:
    output.mkdir(parents=True, exist_ok=True)
    validate_snapshot(desc)
    oracle = Path(desc["oracle_snapshot"])
    name = desc["top_module"]
    build = output / "build"
    build.mkdir()
    forbidden = {name + "_testbench.sv", name + "_ref.sv", name + "_stimulus_gen.sv"}
    for source in oracle_files(oracle):
        if lint_top and source.name in forbidden:
            continue
        shutil.copy2(source, build / source.name)
    result = {"status": "tool_error", "passed": False, "backend": VERSION, "top_module": name,
              "input_fingerprint": desc["input_fingerprint"], "oracle_fingerprint": desc["oracle_fingerprint"],
              "source_dir": str(generated) if generated else "original_top", "output_dir": str(output)}
    manifest = {**{k: result[k] for k in ("input_fingerprint", "oracle_fingerprint", "top_module")},
                "generated_files": [],
                "fixed_files": [p.name for p in oracle_files(oracle) if p.name != name + "_top.sv"],
                "calibration": desc.get("calibration"), "backend": VERSION}
    atomic_json(output / "source_manifest.json", manifest)
    files = []
    if generated is not None:
        tree_fingerprint(generated)
        files = [p for p in sorted(generated.rglob("*")) if p.is_file() and p.suffix in SOURCE_SUFFIXES]
        manifest["generated_files"] = [str(p.relative_to(generated)) for p in files]
        result["source_fingerprint"] = tree_fingerprint(generated)
        manifest["source_fingerprint"] = result["source_fingerprint"]
        atomic_json(output / "source_manifest.json", manifest)
        declarations = [m for p in files if p.suffix in {".v", ".sv"} for m in MODULE.findall(clean_code(p.read_text()))]
        conflicts = set(declarations) & set(desc.get("external_modules", []))
        conflicts |= {m for m in declarations if m.startswith("ref_")}
        duplicates = [m for m, n in Counter(declarations).items() if n > 1]
        if (lint_top is None and name not in declarations) or conflicts or duplicates:
            result.update(status="fail", failure_kind="submission", message=f"Missing target, duplicate or fixed module redefinition: target={name}, conflicts={sorted(conflicts)}, duplicates={duplicates}")
            return finish(result, output)
        (build / (name + "_top.sv")).unlink()
        # Preserve candidate include filenames and relative paths; reject aliases of oracle files.
        for source in files:
            relative = source.relative_to(generated)
            destination = build / relative
            if destination.exists():
                if source.suffix in {".vh", ".svh", ".v"} and source.read_bytes() == destination.read_bytes() and not MODULE.search(clean_code(source.read_text())):
                    continue
                result.update(status="fail", failure_kind="submission", message=f"Candidate shadows fixed verification file: {relative}")
                return finish(result, output)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
        allowed_includes = {(build / p.relative_to(generated)).resolve() for p in files}
        allowed_includes.update((build / p.name).resolve() for p in oracle.iterdir() if p.suffix in SOURCE_SUFFIXES
                                and not MODULE.search(clean_code(p.read_text(errors="replace"))))
        for source in files:
            problem = unsafe_submission(source.read_text(), build / source.relative_to(generated).parent,
                                        build, allowed_includes)
            if problem:
                result.update(status="fail", failure_kind="submission", message=problem)
                return finish(result, output)
    flags = flags_from_makefile(build / "Makefile")
    top = flags[flags.index("--top") + 1]
    verilator = str(Path(desc["toolchain_bin"]) / "verilator") if desc.get("toolchain_bin") else "verilator"
    srcs = compilation_sources(build)
    if lint_top:
        # Compile/elaborate only candidate + fixed dependencies, never TB/reference logic.
        flags = ["--lint-only", "--sv", "--timing", "-Wno-fatal", "-I.", "--top-module", lint_top]
    elif generated is not None:
        # The DUT must elaborate without any reference/stimulus/TB modules.
        # This rejects wrappers around the hidden oracle and cross-TB references.
        gate = simulate({**desc, "compile_timeout": min(60, desc.get("compile_timeout", 300))},
                        generated, output / "submission_gate", lint_top=name)
        if not gate["passed"]:
            result.update(status=gate["status"], failure_kind=gate.get("failure_kind"), message=gate["message"])
            for filename in ("compile.log", "compile_output.json"):
                if (output / "submission_gate" / filename).is_file():
                    shutil.copy2(output / "submission_gate" / filename, output / filename)
            return finish(result, output)
    compile_budget = desc.get("compile_timeout", 300)
    from zerorepo.rtl_impl import reference_isolation
    compile_args = [verilator, *flags, *srcs]
    if generated is not None and reference_isolation.enabled():
        compile_args = reference_isolation.compiler_command(compile_args, cwd=build)
    compiled = compile_command(compile_args, build, compile_budget, output / "compile.log")
    if not compiled["timed_out"] and verilator_warning_exit(
            compiled["exit_code"], compiled["stdout"], compiled["stderr"]):
        # Some newer Verilator releases add warnings absent from the original
        # Makefile. Preserve the native evidence and retry warnings as nonfatal;
        # never suppress a real compile error or alter RTL/TB semantics.
        shutil.copy2(output / "compile.log", output / "compile_native.log")
        shutil.copy2(output / "compile_output.json", output / "compile_native_output.json")
        retry_args = [verilator, *flags, "-Wno-fatal", *srcs]
        if generated is not None and reference_isolation.enabled():
            retry_args = reference_isolation.compiler_command(retry_args, cwd=build)
        compiled = compile_command(retry_args, build,
                           max(.01, compile_budget - compiled["duration_seconds"]), output / "compile.log")
        result["warning_policy"] = "nonfatal_after_native_warning_only_exit"
    if compiled["timed_out"]:
        result.update(failure_kind="compile_timeout", message="Module compile timed out")
    elif compiled["exit_code"]:
        result.update(status="fail", failure_kind="compile", message=compiled["stderr"][-12000:])
    elif lint_top:
        result.update(status="pass", passed=True, failure_kind=None, message="Module syntax/elaboration passed")
    else:
        if generated is not None:
            original_sources = compilation_sources(oracle)
            expected = interface_ports(verilator, oracle, original_sources, name)
            actual = interface_ports(verilator, build, srcs, name)
            if actual != expected:
                result.update(status="fail", failure_kind="interface", message="Target interface differs from frozen original",
                              expected_ports=expected, actual_ports=actual)
                return finish(result, output)
        sim_args = [str(build / "obj_dir" / ("V" + top))]
        sim_work = build
        if generated is not None and reference_isolation.enabled():
            sim_work = output / "sim_runtime"
            sim_work.mkdir()
            for source in oracle_files(oracle):
                if source.suffix in {".mem", ".hex", ".bin", ".csv", ".txt"}:
                    shutil.copy2(source, sim_work / source.name)
            sim_args = reference_isolation.compiler_command(sim_args, cwd=sim_work)
        sim = command(sim_args, sim_work, desc.get("simulation_timeout", 120), output / "sim.log")
        if sim["timed_out"]:
            result.update(failure_kind="simulation_timeout", message="Module simulation timed out")
        else:
            baseline = desc.get("calibration", {})
            result.update(parse_simulation(sim["stdout"] + "\n" + sim["stderr"], sim["exit_code"], baseline.get("samples")))
            result["message"] = sim["stdout"][-20000:] + "\n" + sim["stderr"][-4000:]
        wave = sim_work / "wave.vcd"
        if wave.is_file():
            shutil.copy2(wave, output / "wave.vcd")
    if not lint_top:
        shutil.copy2(build / (name + "_testbench.sv"), output / "tb.sv")
    # Diagnostic RTL contains only the candidate. Never publish the reference implementation.
    if generated is not None:
        (output / "rtl.sv").write_text("\n".join(p.read_text() for p in files if p.suffix in {".v", ".sv"}))
    return finish(result, output)


def finish(result: dict, output: Path) -> dict:
    result.setdefault("message", result.get("failure_kind") or result["status"])
    wave = output / "wave.vcd"
    timescale = None
    if wave.is_file():
        with wave.open(errors="replace") as stream:
            header = stream.read(65536)
        match = re.search(r"\$timescale\s+(.*?)\s+\$end", header, re.S)
        timescale = match[1].strip() if match else None
    atomic_json(output / "trace_report.json", {"status": result["status"], "scope": "realbench_module",
        "top_module": result["top_module"], "mismatches": result.get("mismatches"), "samples": result.get("samples"),
        "first_failure_time": result.get("first_failure_time"), "failures": result.get("failures", []),
        "vcd_timescale": timescale, "wave_available": wave.is_file(),
        "time_note": "TB $time and VCD ticks retain their original units; use waveform queries to locate exact divergence."})
    atomic_json(output / "result.json", result)
    atomic_json(output / "evaluation.json", result)
    return result


def public_evaluation(result: dict, output: Path) -> dict:
    """Return metrics and diagnostics about submitted files from a private build."""
    from .common import read_json

    public = {key: result[key] for key in (
        "status", "passed", "failure_kind", "top_module", "mismatches", "samples", "failures",
        "first_failure_time", "expected_ports", "actual_ports", "candidate_index", "repair_rounds_used",
    ) if key in result}
    status = result["status"]
    kind = result.get("failure_kind")
    message = result.get("message", "")
    if kind == "compile":
        submitted = set(read_json(output / "source_manifest.json", {}).get("generated_files", []))
        lines = []
        for line in message.splitlines():
            match = re.match(r"^%(?:Error|Warning)(?:-[A-Z0-9_]+)?:\s+([^:]+):\d+(?::\d+)?:", line)
            if match and match[1].removeprefix("./") in submitted:
                lines.append(line)
        message = "\n".join(lines) or "Compilation failed in the private verification build."
    elif result.get("samples") is not None:
        failures = [f"Hint: Output '{f['signal']}' has {f['mismatches']} mismatches. First at time {f['time']}"
                    for f in result.get("failures", [])]
        failures.append(f"Hint: Total mismatched samples is {result.get('mismatches')} out of {result['samples']} samples")
        finished = re.search(r"(?m)^Simulation finished at \d+(?:\.\d+)?\s+[a-z]+\s*$", message)
        if finished:
            failures.append(finished[0].strip())
        message = "\n".join(failures)
    elif status == "tool_error":
        message = f"Private verification could not complete ({kind or 'tool_error'}). See the trusted run logs."
    elif kind not in {"submission", "interface", "repair_budget_exhausted"}:
        message = f"Verification status: {status} ({kind or 'completed'})."
    public["message"] = message
    return public


def calibrate(desc: dict, cache: Path) -> dict:
    binary = str(Path(desc["toolchain_bin"]) / "verilator") if desc.get("toolchain_bin") else "verilator"
    tool = subprocess.run([binary, "--version"], text=True, capture_output=True, timeout=15)
    key = digest([VERSION, desc["oracle_fingerprint"], tool.stdout, shutil.which("g++"), os.uname().machine])
    directory = cache / key
    previous = read_json(directory / "calibration.json", {})
    if previous.get("status") == "pass" and previous.get("oracle_fingerprint") == desc["oracle_fingerprint"]:
        return previous
    directory.mkdir(parents=True, exist_ok=True)
    output = Path(tempfile.mkdtemp(prefix="run-", dir=directory))
    try:
        result = simulate(desc, None, output)
    except Exception as exc:
        result = {"status": "tool_error", "passed": False, "message": f"{type(exc).__name__}: {exc}"}
    result.update(cache_key=key, oracle_fingerprint=desc["oracle_fingerprint"], toolchain_version=tool.stdout.strip(),
                  output_dir=str(output))
    atomic_json(directory / "calibration.json", result)
    return result
