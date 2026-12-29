"""Frozen verification-interface evidence for native RTL generation.

The planner owns the public interface, while a verification harness is an
additional compatibility authority.  This module extracts both sources into a
small JSON manifest and provides a real preprocessed Verilator probe for a
generated top module.  Repository flows may retain a union of textual
branches. ChipVerilog module flows can select one frozen active configuration.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable

from zerorepo.experiments.realbench import interfaces as extract_interfaces
from zerorepo.rtl_impl.port_contracts import MarkdownPort, ansi_module_ports, normalize_direction, normalize_width


SOURCE_SUFFIXES = {".v", ".sv", ".vh", ".svh"}


def preprocess_verilog_conditionals(text: str, active_macros: Iterable[str] = ()) -> str:
    """Return the interface text selected by a frozen public macro set."""
    macros = set(active_macros or ())
    output: list[str] = []
    stack: list[dict[str, bool]] = []
    active = True
    pattern = re.compile(r"`(?:(ifdef|ifndef|elsif)\b(?:[ \t]+([A-Za-z_][A-Za-z0-9_$]*))?|(else|endif)\b)")
    cursor = 0
    for match in pattern.finditer(str(text or "")):
        if active:
            output.append(text[cursor:match.start()])
        directive, name = match.group(1) or match.group(3), match.group(2)
        if directive in {"ifdef", "ifndef"}:
            condition = bool(name and name in macros)
            if directive == "ifndef":
                condition = not condition
            stack.append({"parent": active, "taken": condition})
            active = active and condition
        elif directive == "elsif":
            if not stack:
                raise ValueError("Unbalanced Verilog conditional interface")
            frame = stack[-1]
            condition = bool(name and name in macros)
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
        output.append(text[cursor:])
    if stack:
        raise ValueError("Unbalanced Verilog conditional interface")
    return "".join(output)


def _port_dict(port: Any) -> dict[str, str]:
    if isinstance(port, MarkdownPort):
        return {"name": port.name, "direction": port.direction, "width": port.width}
    if isinstance(port, dict):
        return {
            "name": str(port.get("name", "")),
            "direction": normalize_direction(port.get("direction", port.get("dir", ""))),
            "width": normalize_width(port.get("width", port.get("width_expr", "1"))),
        }
    return {
        "name": str(getattr(port, "name", "")),
        "direction": normalize_direction(getattr(port, "direction", getattr(port, "dir", ""))),
        "width": normalize_width(getattr(port, "width", getattr(port, "width_expr", "1"))),
    }


def _all_declared_ports(frame: str) -> list[dict[str, str]]:
    """Parse all port declarations after branch directives have been removed.

    ``ansi_module_ports`` already preserves declaration lines from ifdef and
    ifndef branches.  The fallback handles a malformed or legacy non-ANSI
    frame where the header parser cannot recover the declaration list.
    """
    parsed = [_port_dict(port) for port in ansi_module_ports(frame)]
    if parsed:
        return list(dict((row["name"], row) for row in parsed if row["name"]).values())
    cleaned = re.sub(r"/\*.*?\*/|//[^\n]*", "", str(frame or ""), flags=re.S)
    rows: list[dict[str, str]] = []
    for match in re.finditer(r"\b(input|output|inout)\b([^;]*);", cleaned, re.S):
        direction = normalize_direction(match.group(1))
        body = re.sub(r"\[[^\]]+\]", " ", match.group(2))
        width_match = re.search(r"\[([^\]]+)\]", match.group(2))
        width = normalize_width(width_match.group(1) if width_match else "1")
        for item in body.split(","):
            names = re.findall(r"[A-Za-z_][A-Za-z0-9_$]*", item)
            if names:
                rows.append({"name": names[-1], "direction": direction, "width": width})
    return list(dict((row["name"], row) for row in rows).values())


def _named_connections(text: str, module_name: str) -> list[str]:
    """Extract named connections from instances of ``module_name``."""
    clean = re.sub(r"/\*.*?\*/|//[^\n]*", "", str(text or ""), flags=re.S)
    pattern = re.compile(
        rf"\b{re.escape(module_name)}\b\s*(?:#\s*\([^;]*?\)\s*)?[A-Za-z_][A-Za-z0-9_$]*\s*\(",
        re.S,
    )
    names: list[str] = []
    for match in pattern.finditer(clean):
        start = match.end()
        depth = 1
        index = start
        while index < len(clean) and depth:
            if clean[index] == "(":
                depth += 1
            elif clean[index] == ")":
                depth -= 1
            index += 1
        body = clean[start:index - 1]
        names.extend(re.findall(r"\.([A-Za-z_][A-Za-z0-9_$]*)\s*\(", body))
    return list(dict.fromkeys(names))


def _harness_signal_shapes(text: str) -> dict[str, str]:
    clean = re.sub(r"/\*.*?\*/|//[^\n]*", "", str(text or ""), flags=re.S)
    shapes: dict[str, str] = {}
    for match in re.finditer(
        r"\b(?:wire|reg|logic|bit)\b\s*(\[[^\]]+\])?\s*([^;]+);", clean, re.S
    ):
        width = normalize_width(match.group(1) or "1")
        for item in match.group(2).split(","):
            names = re.findall(r"[A-Za-z_][A-Za-z0-9_$]*", item)
            if names:
                shapes[names[-1]] = width
    return shapes


def _candidate_frame(frames: dict[str, str], top_module: str) -> tuple[str, str] | None:
    for name in (top_module, f"ref_{top_module}", f"good_{top_module}"):
        if name in frames:
            return name, frames[name]
    for name, frame in frames.items():
        if name.endswith(top_module):
            return name, frame
    return next(iter(frames.items()), None)


def _verilog_width_range(width: str) -> str:
    """Convert a normalized width expression to a Verilog packed range."""
    value = str(width or "1").strip().strip("`")
    if value in {"", "1"}:
        return ""
    value = re.sub(r"(?<![A-Za-z0-9_$`])([A-Z][A-Z0-9_$]*)", r"`\1", value)
    if ":" in value:
        return f"[{value}]"
    return f"[{value}-1:0]"


def _reference_parameter_alias(width: str) -> bool:
    return bool(re.fullmatch(r"[a-z_][A-Za-z0-9_$]*", str(width or "").strip()))


def build_verification_interface_manifest(
    *,
    top_module: str,
    reference_dir: str | Path | None,
    specification_ports: Iterable[Any] = (),
    authority_ports: Iterable[Any] = (),
    active_macros: Iterable[str] = (),
    active_only: bool = False,
) -> dict[str, Any]:
    """Build a frozen interface manifest using either all or active branches."""
    directory = Path(reference_dir).expanduser() if reference_dir else None
    files = [p for p in sorted(directory.rglob("*")) if p.is_file() and p.suffix in SOURCE_SUFFIXES] if directory and directory.is_dir() else []
    frames: dict[str, str] = {}
    harness: list[str] = []
    harness_shapes: dict[str, str] = {}
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if active_only:
            text = preprocess_verilog_conditionals(text, active_macros)
        try:
            frames.update(extract_interfaces(text))
        except (ValueError, TypeError):
            pass
        harness.extend(_named_connections(text, top_module))
        harness_shapes.update(_harness_signal_shapes(text))

    selected = _candidate_frame(frames, top_module)
    reference_name, reference_frame = selected if selected else (None, "")
    reference_rows = _all_declared_ports(reference_frame)
    spec_rows = [_port_dict(port) for port in specification_ports if _port_dict(port).get("name")]
    authority_rows = [_port_dict(port) for port in authority_ports if _port_dict(port).get("name")]

    by_name: dict[str, dict[str, Any]] = {}
    conflicts: list[dict[str, Any]] = []
    reference_source = "reference_active" if active_only else "reference_all_branches"
    for source_name, rows in (("specification", spec_rows), ("authority", authority_rows), (reference_source, reference_rows)):
        for row in rows:
            name = row["name"]
            if not name:
                continue
            current = by_name.get(name)
            if current is None:
                by_name[name] = {
                    "name": name,
                    "direction": row.get("direction") or "unknown",
                    "width": row.get("width") or "unknown",
                    "sources": [source_name],
                    "conditional_union": source_name == "reference_all_branches",
                }
            else:
                current["sources"] = list(dict.fromkeys([*current.get("sources", []), source_name]))
                current["conditional_union"] = bool(current.get("conditional_union")) or source_name == "reference_all_branches"
                width_conflict = row.get("width") and current.get("width") not in {row["width"], "unknown"}
                if active_only and source_name == reference_source and _reference_parameter_alias(row.get("width", "")):
                    width_conflict = False
                if (row.get("direction") and current.get("direction") not in {row["direction"], "unknown"}) or width_conflict:
                    conflicts.append({"port": name, "existing": dict(current), "incoming": row, "source": source_name})
                if current.get("direction") == "unknown" and row.get("direction"):
                    current["direction"] = row["direction"]
                if current.get("width") == "unknown" and row.get("width"):
                    current["width"] = row["width"]
    for name in harness:
        row = by_name.setdefault(name, {
            "name": name, "direction": "unknown", "width": "unknown", "sources": [], "conditional_union": False,
        })
        if row.get("width") in {None, "", "unknown"} and name in harness_shapes:
            row["width"] = harness_shapes[name]
        row["sources"] = list(dict.fromkeys([*row.get("sources", []), "verification_harness_named_connection"]))
        row["required_by_harness"] = True

    return {
        "schema_version": "rtl_verification_interface_manifest_v1",
        "status": "available" if directory and files else "unavailable",
        "top_module": top_module,
        "reference_dir": str(directory) if directory else None,
        "reference_module": reference_name,
        "source_files": [str(path) for path in files],
        "ports": [by_name[name] for name in sorted(by_name)],
        "required_port_names": sorted(by_name),
        "harness_connections": sorted(set(harness)),
        "branch_union": not active_only,
        "active_macros": sorted(set(active_macros or ())),
        "interface_mode": "active_preprocessed" if active_only else "reference_all_branches",
        "conflicts": conflicts,
        "authority": {"specification": spec_rows, "task_boundary": authority_rows},
    }


def probe_verification_interface(code: str, manifest: dict[str, Any], compiler_options: dict[str, Any], *, top_module: str) -> dict[str, Any]:
    """Compile a named-port harness against the active preprocessed candidate."""
    ports = manifest.get("ports", [])
    wires: list[str] = []
    bindings: list[str] = []
    for row in ports:
        name = str(row.get("name", ""))
        if not name:
            continue
        width = normalize_width(row.get("width", "1"))
        if width in {"", "1", "unknown"}:
            wires.append(f"  wire {name};")
        else:
            wires.append(f"  wire {_verilog_width_range(width)} {name};")
        bindings.append(f".{name}({name})")
    probe_module = "rtl_verification_interface_probe"
    wrapper = "module " + probe_module + ";\n" + "\n".join(wires)
    wrapper += "\n  " + top_module + " dut (" + ", ".join(bindings) + ");\nendmodule\n"
    try:
        from zerorepo.rtl_impl.module_planner.utils.compiler_check import check_compiler
        report = check_compiler(wrapper + "\n" + code, top_module=probe_module, **compiler_options)
    except Exception as exc:
        # A missing Verilator binary should still produce a useful interface
        # diagnostic.  The full compiler gate remains authoritative when the
        # tool is available.
        try:
            active_code = preprocess_verilog_conditionals(code, compiler_options.get("defines", ()))
            candidate_ports = {port.name for port in ansi_module_ports(active_code)}
            if not candidate_ports:
                frame = re.search(r"\bmodule\s+[A-Za-z_][A-Za-z0-9_$]*\s*\((.*?)\)\s*;", active_code, re.S)
                if frame:
                    for item in frame[1].split(","):
                        names = re.findall(r"[A-Za-z_][A-Za-z0-9_$]*", item)
                        if names and re.search(r"\b(?:input|output|inout)\b", item):
                            candidate_ports.add(names[-1])
            required_names = manifest.get("required_port_names") or [
                str(row.get("name", "")) for row in manifest.get("ports", []) if row.get("name")
            ]
            missing = sorted(set(required_names) - candidate_ports)
        except Exception:
            missing = []
        if missing:
            return {"status": "fail", "errors": [f"PINNOTFOUND: candidate is missing named ports {missing}"],
                    "compiler_unavailable": f"{type(exc).__name__}: {exc}"}
        return {"status": "tool_error", "errors": [f"Verification interface probe interrupted: {type(exc).__name__}: {exc}"]}
    return report

