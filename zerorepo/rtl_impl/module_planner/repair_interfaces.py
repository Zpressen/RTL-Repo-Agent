"""DUT-only elaboration for coordinated changes to planned internal ports."""
from collections import Counter
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from xml.etree import ElementTree as ET

from zerorepo.rtl_impl import reference_isolation
from zerorepo.rtl_impl.rtl_kg.rtl_file_graph_builder import extract_module_header_ports, find_balanced
from .utils.compiler_check import compiler_binary


def fixed_signature(code):
    """Port additions and width corrections must not also redefine parameters or signedness."""
    clean = re.sub(r"//[^\n]*|/\*.*?\*/", "", code, flags=re.S)
    parameters = re.search(r"\bmodule\s+[\w$]+\s*#\s*\(", clean)
    declaration = []
    if parameters:
        start = parameters.end() - 1
        end = find_balanced(clean, start, "(", ")")
        if end is None:
            raise ValueError("Incomplete parameter list")
        declaration = re.findall(r"[\w$]+|[^\s]", clean[start:end + 1])
    return declaration, {n: a.get("signed") for n, a in extract_module_header_ports(code)}


def compatible_signature(before, after):
    try:
        params, signed = fixed_signature(before)
        revised, signs = fixed_signature(after)
    except ValueError:
        return False
    return params == revised and all(signs.get(n) == sign for n, sign in signed.items())


def loop_warnings(output):
    """Use full, untruncated lint output. Ignore paths, line shifts and generated temporaries."""
    try:
        parsed = json.loads(output)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        output = str(parsed.get("stderr", "")) + "\n" + str(parsed.get("stdout", ""))
    loops = {}
    for block in re.split(r"(?=^%(?:Warning|Error))", output, flags=re.M):
        if not re.match(r"^%(?:Warning|Error)-UNOPTFLAT:", block):
            continue
        head = block.splitlines()[0]
        names = re.findall(r"Example path:\s+([\w$.\[\]]+)", block)
        path = list(dict.fromkeys(n for n in names if "." in n and "__V" not in n))
        signal = re.search(r"Circular combinational logic:\s*'([^']+)'", head)
        key = tuple(sorted(path)) or (signal[1] if signal else head.split(": ")[-1],)
        loops[key] = path or list(key)
    return loops


def _instances(root, top, changes):
    # Never write compiler artifacts to an accepted or pending tree.
    with tempfile.TemporaryDirectory(prefix="rtl-bindings-") as temp:
        work = Path(temp)
        shutil.copytree(root, work, dirs_exist_ok=True)
        sources = sorted(p.name for p in work.iterdir() if p.suffix in {".v", ".sv"})
        command = [compiler_binary(), "--xml-only", "--xml-output", "bindings.xml",
                   "--sv", "--timing", "-Wall", "-Wno-fatal", "--assert", "-I.",
                   "--top-module", top, *sources]
        if reference_isolation.enabled():
            command = reference_isolation.compiler_command(command, cwd=work)
        run = subprocess.run(command, cwd=work, text=True, capture_output=True, timeout=60)
        if run.returncode:
            raise ValueError("Verilator could not elaborate all instances")
        xml = ET.parse(work / "bindings.xml")
    modules = {m.get("name"): m for m in xml.findall("./netlist/module")}
    widths = {t.get("id"): abs(int(t.get("left", 0)) - int(t.get("right", 0))) + 1
              for t in xml.findall(".//typetable/basicdtype") if t.get("name") in ("bit", "logic")}
    bad_nets = {(Path(file).stem, net) for file, net in re.findall(
        r"^%Warning-(?:UNDRIVEN|IMPLICIT|MULTIDRIVEN): ([^:]+):.*?'([\w$]+)'", run.stderr, re.M)}
    for parent in modules.values():
        for instance in parent.iter("instance"):
            child = modules.get(instance.get("defName"))
            if child is None or child.get("origName") not in changes:
                continue
            name = child.get("origName")
            pins = {pin.get("name"): pin for pin in instance.findall("port")}
            ports = {var.get("name"): var for var in child.findall("var") if var.get("dir")}
            key = (parent.get("origName"), instance.get("name"), name)
            errors = []
            for pin in changes[name]:
                binding, formal = pins.get(pin), ports.get(pin)
                endpoint = f"{key[0]}.{key[1]}.{pin}"
                if binding is None or formal is None or not len(binding):
                    errors.append(f"Unconnected revised port: {endpoint}")
                    continue
                net = binding[0]
                expected = widths.get(formal.get("dtype_id"))
                actual = widths.get(net.get("dtype_id"))
                if (net.tag != "varref" or not expected or expected != actual or
                        (key[0], net.get("name")) in bad_nets or (name, pin) in bad_nets):
                    errors.append(f"Revised port needs a driven, exact-width direct net: {endpoint}")
            yield key, errors


def check_bindings(previous, candidate, top, changes, edited):
    """Require every existing instance, its parent edit and each revised connection."""
    try:
        before = Counter(key for key, _ in _instances(previous, top, changes))
        after = list(_instances(candidate, top, changes))
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired, ET.ParseError) as exc:
        return [f"Cannot verify joint interface change: {exc}"]
    issues = []
    if before != Counter(key for key, _ in after):
        issues.append("Joint interface change must preserve all affected instances")
    for name in changes:
        if not any(key[2] == name for key, _ in after):
            issues.append(f"No elaborated parent for revised interface: {name}")
    for (parent, instance, _), errors in after:
        if parent not in edited:
            issues.append(f"Revise parent in the same candidate: {parent}.{instance}")
        issues.extend(errors)
    return issues
