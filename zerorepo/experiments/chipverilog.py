"""ChipVerilog discovery, snapshots, and official candidate validation.

The ChipVerilog checkout is treated as an external oracle.  Only a copied
Markdown spec is exposed to the generation worker.  Reference RTL,
testbenches, and the official verifier stay in the original checkout and are
opened after generation has finished.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sys
from types import ModuleType

from .common import atomic_json, read_json, tree_fingerprint
from zerorepo.rtl_impl.port_contracts import normalize_direction


MODULE_RE = re.compile(r"(?m)^\s*module\s+([A-Za-z_][A-Za-z0-9_$]*)\b")
RTL_SUFFIXES = {".v", ".sv"}
HEADER_SUFFIXES = {".vh", ".svh"}
SIMULATION_MODULES = {
    "cordic",
    "fpu",
    "i2c_master_top",
    "mips_mips_16_core_top",
    "or1200_top",
}
PUBLIC_CONTRACT_VERSION = "chipverilog-public-contract-v1"


def _contract_width(value: str) -> str:
    """Normalize a public width while retaining macro ranges needed by Verilog."""
    raw = str(value or "1").strip().strip("`").strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1].strip()
    raw = re.sub(r"\s+", "", raw)
    if not raw or raw in {"0:0", "1"}:
        return "1"
    match = re.fullmatch(r"(\d+):0", raw)
    if match:
        return str(int(match[1]) + 1)
    match = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_$]*)-1:0", raw)
    if match:
        return match[1]
    return raw


def _macroize_width(width: str) -> str:
    """Restore the Verilog backtick on macro identifiers in a range expression."""
    value = str(width or "1")
    if value == "1":
        return ""
    value = re.sub(r"(?<![A-Za-z0-9_$`])([A-Z][A-Z0-9_$]*)", r"`\1", value)
    if ":" in value:
        return f"[{value}]"
    return f"[{value}-1:0]"


def _preprocess_conditionals(text: str, active_macros: set[str]) -> str:
    """Keep only the active branch of simple Verilog preprocessor blocks."""
    result: list[str] = []
    stack: list[dict[str, bool]] = []
    active = True
    pattern = re.compile(r"`(?:(ifdef|ifndef|elsif)\b(?:[ \t]+([A-Za-z_][A-Za-z0-9_$]*))?|(else|endif)\b)")
    cursor = 0
    for match in pattern.finditer(str(text or "")):
        if active:
            result.append(text[cursor:match.start()])
        directive, name = match.group(1) or match.group(3), match.group(2)
        if directive in {"ifdef", "ifndef"}:
            condition = bool(name and name in active_macros)
            if directive == "ifndef":
                condition = not condition
            stack.append({"parent": active, "taken": condition})
            active = active and condition
        elif directive == "elsif":
            if not stack:
                raise ValueError("Unbalanced Verilog conditional interface")
            frame = stack[-1]
            condition = bool(name and name in active_macros)
            active = frame["parent"] and not frame["taken"] and condition
            frame["taken"] = frame["taken"] or condition
        elif directive == "else":
            if not stack:
                raise ValueError("Unbalanced Verilog conditional interface")
            frame = stack[-1]
            active = frame["parent"] and not frame["taken"]
            frame["taken"] = True
        else:
            if not stack:
                raise ValueError("Unbalanced Verilog conditional interface")
            frame = stack.pop()
            active = frame["parent"]
        cursor = match.end()
    if active:
        result.append(text[cursor:])
    if stack:
        raise ValueError("Unbalanced Verilog conditional interface")
    return "".join(result)


def _parse_prose_ports(text: str) -> list[dict[str, str]]:
    """Extract the port lists used by legacy ChipVerilog descriptions."""
    rows: list[dict[str, str]] = []
    current: str | None = None
    heading = re.compile(r"^\s*(input|output|inout)\s+ports?\s*:\s*$", re.I)
    stop = re.compile(r"^\s*(processing flow|interface|parameters?)\b", re.I)
    for raw in str(text or "").splitlines():
        line = raw.strip()
        match = heading.match(line)
        if match:
            current = normalize_direction(match[1])
            continue
        if current and (stop.match(line) or re.match(r"^(?:Input|Output|Inout)\s+ports?\s*:", line, re.I)):
            current = None
        if not current or ":" not in line:
            continue
        parts = re.split(r":\s+(?=[A-Za-z0-9])", line, maxsplit=1)
        if not parts:
            continue
        left = parts[0].strip().strip("`*- ")
        left = re.sub(r"\s+", " ", left)
        left = re.sub(r"^(?:input|output|inout)\s+", "", left, flags=re.I)
        port = re.fullmatch(
            r"(?:(?:wire|reg|logic)\s+)?(?:(signed)\s+)?"
            r"(?:\[([^\]]+)\]\s*)?([A-Za-z_][A-Za-z0-9_$]*(?:\s*,\s*[A-Za-z_][A-Za-z0-9_$]*)*)"
            r"(?:\[([^\]]+)\])?",
            left,
            re.I,
        )
        if not port:
            continue
        width = _contract_width(port[2] or port[4] or "1")
        for name in port[3].split(","):
            rows.append({"name": name.strip(), "direction": current, "width": width,
                         "signed": bool(port[1]), "source": "description"})
    deduped: list[dict[str, str]] = []
    seen: set[str] = set()
    for row in rows:
        if row["name"] not in seen:
            deduped.append(row)
            seen.add(row["name"])
    return deduped


def _parse_header_ports(interface: str) -> list[dict[str, str]]:
    """Parse ANSI and legacy bare-name module headers without reading RTL."""
    clean = re.sub(r"/\*.*?\*/|//[^\n]*", "", str(interface or ""), flags=re.S)
    match = re.search(r"\bmodule\s+[A-Za-z_][A-Za-z0-9_$]*\s*\((.*?)\)\s*;", clean, re.S)
    if not match:
        return []
    rows: list[dict[str, str]] = []
    for item in match[1].split(","):
        item = item.strip()
        if not item or item.startswith("`"):
            continue
        ansi = re.match(
            r"(?:(input|output|inout)\b\s+)?(?:(?:wire|reg|logic)\s+)?"
            r"(?:(signed)\s+)?(?:\[([^\]]+)\]\s*)?"
            r"([A-Za-z_][A-Za-z0-9_$]*)\s*$",
            item,
            re.I,
        )
        if not ansi:
            continue
        rows.append({
            "name": ansi[4],
            "direction": normalize_direction(ansi[1] or ""),
            "width": _contract_width(ansi[3] or "1"),
            "signed": bool(ansi[2]),
            "source": "target_interface",
        })
    return rows


def _header_plan(task: dict, destination: Path) -> list[dict[str, str]]:
    """Select public macro headers for a family and create CORDIC defaults."""
    root = Path(task["chipverilog_root"]).expanduser().resolve()
    spec = Path(task["spec"]).resolve()
    candidates: list[Path] = []
    parts = set(spec.parts)
    if "mips_16" in parts:
        candidates.append(root / "Src/mips_16/des/mips_16_defs.v")
    elif "i2c" in parts:
        candidates.extend([spec.parent.parent / "i2c_master_defines.v", spec.parent.parent / "timescale.v"])
    elif "or1200_hp" in parts:
        candidates.extend([spec.parent.parent / "or1200_defines.v", spec.parent.parent / "timescale.v"])
    elif "verilog_cordic_core" in parts:
        cordic = """// Public ChipVerilog CORDIC defaults derived from description.txt\n`define RADIAN_16\n`define XY_BITS 16\n`define THETA_BITS 16\n`define ITERATIONS 16\n`define ITERATION_BITS 4\n`define PIPELINE\n`define ROTATE\n`define CORDIC_GAIN 17'd53955\n`define CORDIC_1 17'd19896\n`define GENERATE_LOOP\n"""
        path = destination / "cordic_public_defines.vh"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(cordic, encoding="utf-8")
        return [{"name": path.name, "path": str(path), "text": cordic, "source": "public_description_defaults"}]
    return [{"name": path.name, "path": str(path), "text": path.read_text(encoding="utf-8", errors="replace"),
             "source": str(path)} for path in candidates if path.is_file()]


def _defined_macros(headers: list[dict[str, str]]) -> dict[str, str]:
    macros: dict[str, str] = {}
    for header in headers:
        text = re.sub(r"/\*.*?\*/|//[^\n]*", "", header.get("text", ""), flags=re.S)
        for match in re.finditer(r"^[ \t]*`define[ \t]+([A-Za-z_][A-Za-z0-9_$]*)(?:[ \t]+([^\r\n]*))?[ \t]*$", text, re.M):
            macros[match[1]] = (match[2] or "").strip()
    return macros


def _public_contract(task: dict, destination: Path) -> tuple[str, dict, list[str]]:
    description = Path(task["spec"]).read_text(encoding="utf-8", errors="replace")
    top, raw_interface = _declared_module(Path(task["spec"]), task["name"])
    headers = _header_plan(task, destination / "fixed_headers")
    fixed_dir = destination / "fixed_headers"
    fixed_dir.mkdir(parents=True, exist_ok=True)
    staged: list[dict[str, str]] = []
    for header in headers:
        target = fixed_dir / header["name"]
        if Path(header["path"]).resolve() != target.resolve():
            shutil.copyfile(header["path"], target)
        staged.append({**header, "path": str(target), "text": target.read_text(encoding="utf-8", errors="replace")})
    macros = _defined_macros(staged)
    conditional_names = sorted(set(re.findall(r"`(?:ifdef|ifndef|elsif)\s+([A-Za-z_][A-Za-z0-9_$]*)", raw_interface)))
    active_interface = _preprocess_conditionals(raw_interface, set(macros))
    header_ports = _parse_header_ports(active_interface)
    prose_by_name = {row["name"]: row for row in _parse_prose_ports(description)}
    merged: list[dict[str, str]] = []
    for row in header_ports:
        if not row["direction"] and row["name"] in prose_by_name:
            row = {**row, **{key: value for key, value in prose_by_name[row["name"]].items()
                             if key in {"direction", "width", "signed"}}}
        merged.append(row)
    if not header_ports:
        merged.extend(prose_by_name.values())
    for row in merged:
        width = str(row.get("width", "1"))
        if re.fullmatch(r"[a-z_][A-Za-z0-9_$]*", width):
            aliases = ["OR1200_PIC_INTS"] if width.lower() == "ppic_ints" else ["OR1200_" + width.upper()]
            alias = next((candidate for candidate in aliases if candidate in macros), None)
            if alias:
                row["width"] = alias
    unresolved_ports = sorted(row["name"] for row in merged if not row.get("direction") or not row.get("width"))
    referenced_macros = sorted(set(re.findall(r"`([A-Za-z_][A-Za-z0-9_$]*)", active_interface)))
    unresolved_macros = sorted(name for name in referenced_macros if name not in macros)
    ports = [{key: row.get(key, False) for key in ("name", "direction", "width", "signed")} for row in merged]
    lines = [f"module {top} ("]
    declarations = []
    for row in ports:
        width = _macroize_width(row["width"])
        signed = " signed" if row.get("signed") else ""
        declarations.append(f"    {row['direction']}{signed}{(' ' + width) if width else ''} {row['name']}")
    lines.append(",\n".join(declarations))
    lines.extend([");", "endmodule", ""])
    canonical = "\n".join(lines)
    contract = {
        "schema_version": PUBLIC_CONTRACT_VERSION,
        "top_module": top,
        "ports": ports,
        "macro_definitions": macros,
        "active_macros": sorted(macros),
        "conditional_macros": conditional_names,
        "inactive_conditional_macros": sorted(name for name in conditional_names if name not in macros),
        "unresolved_macros": unresolved_macros,
        "unresolved_ports": unresolved_ports,
        "contract_gaps": [f"Unresolved macro: {name}" for name in unresolved_macros]
        + [f"Port lacks direction or width: {name}" for name in unresolved_ports],
        "fixed_headers": [header["name"] for header in staged],
        "header_fingerprints": {header["name"]: hashlib.sha256(Path(header["path"]).read_bytes()).hexdigest() for header in staged},
        "active_interface": active_interface,
        "source_description": str(Path(task["spec"]).resolve()),
    }
    return canonical, contract, [header["name"] for header in staged]


def _module_name(description: Path, root: Path) -> str:
    relative = description.relative_to(root)
    top = description.parent.name
    if top == "fpu_double":
        return "fpu"
    if relative.parts and relative.parts[0] == "mips_16":
        return f"mips_{top}"
    return top


def _declared_module(description: Path, fallback: str) -> tuple[str, str]:
    text = description.read_text(encoding="utf-8", errors="replace")
    matches = MODULE_RE.findall(text)
    top = next((name for name in matches if not name.lower().startswith("tb")), "")
    if not top:
        named = re.search(r"(?im)^\s*Module name:\s*\n\s*([A-Za-z_][A-Za-z0-9_$]*)\b", text)
        top = named.group(1) if named else fallback
    declaration = re.search(rf"(?ms)^\s*module\s+{re.escape(top)}\b.*?\);", text)
    if declaration:
        return top, declaration.group(0).strip() + "\nendmodule\n"
    ports = []
    for line in text.splitlines():
        match = re.match(r"\s*(input|output|inout)\s+(.+)$", line)
        if match and re.search(r"\]\s*[^:]+:|\b[A-Za-z_$][A-Za-z0-9_$]*\s*:", match[2]):
            declaration = re.split(r":\s+", match[2], maxsplit=1)[0].strip()
            if declaration:
                ports.append(f"    {match[1]} {declaration}")
    interface = (f"module {top} (\n" + ",\n".join(ports) + "\n);\nendmodule\n"
                 if ports else f"module {top};\nendmodule\n")
    return top, interface


def _load_official(root: Path) -> ModuleType:
    path = root / "tools" / "formal_equivalence.py"
    if not path.is_file():
        raise ValueError(f"ChipVerilog official verifier not found: {path}")
    name = "_chipverilog_formal_equivalence_" + hashlib.sha256(str(path).encode()).hexdigest()[:12]
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load ChipVerilog verifier: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


def _tool(settings: dict, name: str) -> str:
    configured = str((settings.get("chipverilog") or {}).get(name, "")).strip()
    configured = configured or os.environ.get(f"CHIPVERILOG_{name.upper()}", "").strip()
    candidates = [configured] if configured else []
    candidates.extend([
        f"/home/tanhao/anaconda3/envs/chipv-rtl/bin/{name}",
        f"/home/tanhao/miniconda3/envs/chipv-rtl/bin/{name}",
    ])
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(Path(candidate).resolve())
    found = shutil.which(configured or name)
    return found or (configured or name)


def tool_settings(settings: dict) -> dict:
    chip = settings.get("chipverilog") or {}
    return {
        "iverilog": _tool(settings, "iverilog"),
        "vvp": _tool(settings, "vvp"),
        "yosys": _tool(settings, "yosys"),
        "depth": int(chip.get("depth", 16)),
        "timeout": int(chip.get("timeout", 120)),
    }


def _available(executable: str) -> bool:
    path = Path(executable)
    return path.is_file() and os.access(path, os.X_OK) or shutil.which(executable) is not None


def discover(root: Path) -> dict[str, dict]:
    root = root.expanduser().resolve()
    src = root / "Src"
    if not src.is_dir():
        raise ValueError(f"ChipVerilog source directory does not exist: {src}")
    tasks: dict[str, dict] = {}
    for description in sorted(src.rglob("description.txt")):
        if "des" not in description.parts:
            continue
        name = _module_name(description, src)
        if name in tasks:
            raise ValueError(f"Duplicate ChipVerilog task name: {name}")
        top_module, target_interface = _declared_module(description, name)
        tasks[name] = {
            "name": name,
            "module": name,
            "top_module": top_module,
            "target_interface": target_interface,
            "task_level": "module",
            "benchmark": "chipverilog",
            "directory": str(description.parent.resolve()),
            "spec": str(description.resolve()),
            # A placeholder verifier is created by snapshot().  Keeping this
            # field here lets the ordinary runner state schema remain intact.
            "verifier": str((description.parent / "verify_test" / "chipverilog_verify.py").resolve()),
            "chipverilog_root": str(root),
            "source_description": str(description.resolve()),
            "official_flow": "simulation" if name in SIMULATION_MODULES else "equivalence",
        }
    if not tasks:
        raise ValueError(f"No ChipVerilog description.txt files found under {src}")
    return tasks


def snapshot(task: dict, destination: Path, settings: dict) -> dict:
    """Create the public input snapshot without copying any reference RTL."""
    destination.mkdir(parents=True, exist_ok=True)
    description = Path(task["spec"])
    # The standalone RTL planner's reader accepts a Markdown project file.
    # ChipVerilog stores the same public specification as description.txt, so
    # normalize only the snapshot filename while retaining source_description.
    shutil.copy2(description, destination / f"{task['name']}.md")
    target_interface, public_contract, fixed_headers = _public_contract(task, destination)
    context = {
        "version": 2,
        "task_level": "module",
        "benchmark": "chipverilog",
        "family": task["module"].partition("_")[0],
        "top_module": task["top_module"],
        "external_modules": [],
        "dependency_interfaces": {},
        "fixed_headers": fixed_headers,
        "header_fingerprints": public_contract["header_fingerprints"],
        "target_interface": target_interface,
        "interface_mode": "active_preprocessed",
        "public_contract": public_contract,
    }
    atomic_json(destination / "task_context.json", context)
    atomic_json(destination / "public_contract.json", public_contract)
    verify_dir = destination / "verify_test"
    verify_dir.mkdir(parents=True, exist_ok=True)
    verifier = verify_dir / "chipverilog_verify.py"
    verifier.write_text("# Replaced by the experiment launcher at runtime.\n", encoding="utf-8")
    return {
        "benchmark": "chipverilog",
        "task_level": "module",
        "chipverilog_root": task["chipverilog_root"],
        "source_description": task["source_description"],
        "chipverilog_tools": tool_settings(settings),
        "official_flow": task["official_flow"],
        "target_interface": target_interface,
        "task_context": context,
        "public_contract": public_contract,
        "fixed_headers": fixed_headers,
        "header_fingerprints": public_contract["header_fingerprints"],
        "interface_mode": "active_preprocessed",
    }


def inspect(task: dict, settings: dict) -> dict:
    """Resolve the external reference and validate the official tool setup."""
    root = Path(task["chipverilog_root"]).expanduser().resolve()
    if not (root / "tools" / "formal_equivalence.py").is_file():
        return {"errors": [f"Missing ChipVerilog official verifier: {root / 'tools' / 'formal_equivalence.py'}"]}
    official = _load_official(root)
    module_dir = official.resolve_des_module_dir(task["module"])
    if module_dir is None:
        return {"errors": [f"Cannot map ChipVerilog task {task['module']} into Des"]}
    reference = official.discover_reference_file(module_dir)
    reference_top = official.resolve_reference_top(reference, module_dir.name, None)
    tools = tool_settings(settings)
    errors = []
    for name in ("iverilog", "vvp", "yosys"):
        if not _available(tools[name]):
            errors.append(f"ChipVerilog tool not found: {name} ({tools[name]})")
    if not reference.is_file():
        errors.append(f"Missing ChipVerilog reference RTL: {reference}")
    refs = {str(reference): hashlib.sha256(reference.read_bytes()).hexdigest()} if reference.is_file() else {}
    return {
        "errors": errors,
        "reference_dir": str(module_dir),
        "reference_file": str(reference),
        "reference_top": reference_top,
        "reference_files": refs,
        "des_module_dir": str(module_dir),
        "chipverilog_root": str(root),
        "chipverilog_tools": tools,
        "official_flow": "simulation" if task["module"] in SIMULATION_MODULES else "equivalence",
    }


def _candidate_source(generated: Path, module_name: str, destination: Path) -> Path | None:
    files = sorted(path for path in generated.rglob("*") if path.is_file() and path.suffix.lower() in RTL_SUFFIXES)
    headers = sorted(path for path in generated.rglob("*") if path.is_file() and path.suffix.lower() in HEADER_SUFFIXES)
    if not files:
        return None
    declaring = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if module_name in MODULE_RE.findall(text):
            declaring.append(path)
    if not declaring:
        return None
    selected = declaring[0]
    # The normal native planner emits one target file.  If helper files were
    # emitted as well, combine them into one candidate so official support-file
    # discovery still sees the complete generated design.
    frozen_prefixes = [path for path in files if path.name.endswith(("defines.v", "_defs.v", "timescale.v"))]
    ordered = [*headers, *frozen_prefixes, selected,
               *[path for path in files if path not in {selected, *frozen_prefixes}]]
    destination.parent.mkdir(parents=True, exist_ok=True)
    # The official verifier invokes Icarus/Yosys from its own result
    # directory.  Preserve every public include target beside the flattened
    # candidate so an ``include`` in the generated top file resolves there as
    # it did in the generation workspace.
    for path in [*headers, *frozen_prefixes]:
        target = destination.parent / path.name
        if target.resolve() != path.resolve():
            shutil.copy2(path, target)
    # The upstream verifier does not add the generated candidate directory to
    # Icarus' include path.  Since the public headers are already prepended to
    # this flattened source, remove only those known include directives.  This
    # keeps generated macro files available without changing the official
    # verifier or writing into the ChipVerilog checkout.
    inlined_include_names = {path.name for path in [*headers, *frozen_prefixes]}
    with destination.open("w", encoding="utf-8") as output:
        for path in ordered:
            text = path.read_text(encoding="utf-8", errors="replace")
            for include_name in inlined_include_names:
                text = re.sub(
                    rf"(?m)^\s*`include\s*[\"<]{re.escape(include_name)}[\">]\s*$",
                    f"// Inlined include: {include_name}",
                    text,
                )
            output.write(f"// Source: {path.name}\n")
            output.write(text)
            output.write("\n")
    return destination


def _status_result(row: dict, descriptor: dict, generated: Path, output: Path) -> dict:
    status = str(row.get("status", "equivalence_error"))
    passed = status == "pass"
    compile_statuses = {"compile_fail", "interface_fail", "elaboration_fail"}
    if status in compile_statuses:
        failure_kind = "compile"
    elif status in {"function_fail", "simulation_runtime_fail"}:
        failure_kind = "function"
    elif status == "reference_fail":
        failure_kind = "reference"
    elif status == "equivalence_timeout":
        failure_kind = "timeout"
    else:
        failure_kind = "verification_environment"
    result = {
        "status": "pass" if passed else "fail",
        "passed": passed,
        "failure_kind": None if passed else failure_kind,
        "official_status": status,
        "official_flow": descriptor.get("official_flow"),
        "top_module": descriptor.get("top_module", descriptor.get("module")),
        "message": row.get("reason", "") or f"ChipVerilog official status: {status}",
        "source_dir": str(generated),
        "source_fingerprint": tree_fingerprint(generated) if generated.is_dir() else None,
        "official_result": row,
    }
    atomic_json(output / "official_result.json", row)
    atomic_json(output / "evaluation.json", result)
    return result


def verify(descriptor_path: Path, generated_dir: Path, output: Path) -> dict:
    descriptor = read_json(descriptor_path)
    output.mkdir(parents=True, exist_ok=True)
    generated_dir = generated_dir.resolve()
    task_name = descriptor.get("task", descriptor.get("name"))
    if not task_name:
        raise ValueError("ChipVerilog descriptor has no task name")
    result_root = output / "official" / "Result"
    candidate_dir = result_root / str(descriptor.get("model", "zerorepo")) / task_name
    candidate_dir.mkdir(parents=True, exist_ok=True)
    candidate = _candidate_source(generated_dir, descriptor.get("top_module") or task_name,
                                  candidate_dir / f"{task_name}_attempt{descriptor.get('attempt', 1)}.v")
    if candidate is None:
        result = {"status": "fail", "passed": False, "failure_kind": "compile",
                  "official_status": "compile_fail", "top_module": descriptor.get("top_module") or task_name,
                  "message": "Agent produced no Verilog file declaring the expected ChipVerilog module",
                  "source_dir": str(generated_dir)}
        atomic_json(output / "evaluation.json", result)
        return result
    try:
        root = Path(descriptor["chipverilog_root"]).resolve()
        official = _load_official(root)
        tools = descriptor.get("chipverilog_tools", {})
        context = official.build_module_context(
            candidate_dir, result_root, str(descriptor.get("model", "zerorepo")),
            str(tools.get("iverilog", "iverilog")), str(tools.get("vvp", "vvp")),
            str(tools.get("yosys", "yosys")), int(tools.get("depth", 16)), int(tools.get("timeout", 120)),
        )
        if descriptor.get("official_flow") == "equivalence":
            context.tb_info = None
        row = official.verify_candidate(candidate, context.reference_file, task_name,
                                        {"module_ctx": context, "family_caches": {},
                                         "flow_override": descriptor.get("official_flow")})
        row = row.to_row() if hasattr(row, "to_row") else dict(row)
        return _status_result(row, descriptor, generated_dir, output)
    except Exception as exc:
        result = {"status": "tool_error", "passed": False, "failure_kind": "verification_environment",
                  "official_status": "exception", "top_module": descriptor.get("top_module") or task_name,
                  "message": f"{type(exc).__name__}: {exc}", "source_dir": str(generated_dir)}
        atomic_json(output / "evaluation.json", result)
        return result
