"""Host-owned authority facts and planning consistency gates."""

from __future__ import annotations

import re
from dataclasses import asdict

from zerorepo.rtl_impl.port_contracts import ansi_module_ports, interface_contract_errors


def compile_spec_facts(*, task, boundary: dict, ports, references: dict) -> dict:
    target = boundary.get("target_interface", "")
    facts = []

    def add(kind, value, authority, source_refs=()):
        facts.append({"id": f"FACT_{kind.upper()}_{len(facts):04d}", "kind": kind,
                      "value": value, "authority": authority, "source_refs": list(source_refs)})

    add("top_module", task.required_top_module, "spec_fact")
    for port in ports:
        add("port", asdict(port), "spec_fact")
    if target:
        target_ports = [asdict(port) for port in ansi_module_ports(target)]
        add("frozen_interface", {"module": task.required_top_module, "ports": target_ports}, "compiler_fact")
    for name, interface in sorted(boundary.get("dependency_interfaces", {}).items()):
        add("dependency_interface", {"module": name, "interface": interface}, "compiler_fact")
    for ref, text in sorted(references.items()):
        if text:
            add("specification", {"reference": ref, "text": text}, "spec_fact", [ref])
    return {"schema_version": "rtl_spec_facts_v1", "facts": facts}


def authority_ledger(spec_facts: dict, *, task, boundary: dict) -> dict:
    return {
        "schema_version": "rtl_authority_ledger_v1",
        "top_module": task.required_top_module,
        "module": task.required_top_module,
        "source_priority": ["spec_fact", "compiler_fact", "planner_decision", "hypothesis"],
        "facts": spec_facts.get("facts", []),
        "frozen_interface": boundary.get("target_interface", ""),
    }


def check_public_boundary(*, module: str, code_or_header: str, authority_header: str, label="boundary") -> list[str]:
    issues = []
    actual_names = re.findall(r"\bmodule\s+([A-Za-z_][A-Za-z0-9_$]*)", re.sub(r"//[^\n]*|/\*.*?\*/", "", code_or_header, flags=re.S))
    if actual_names and actual_names != [module]:
        issues.append(f"{label} module name mismatch: expected {module}, got {actual_names}")
    if authority_header:
        issues.extend(interface_contract_errors(ansi_module_ports(code_or_header), ansi_module_ports(authority_header), label=label))
    return issues


def hard_conflicts(*, module: str, skeleton_header: str, authority_header: str, planned_interfaces: dict[str, str]) -> list[str]:
    issues = check_public_boundary(module=module, code_or_header=skeleton_header,
                                   authority_header=authority_header, label="planned boundary")
    for name, frame in planned_interfaces.items():
        names = re.findall(r"\bmodule\s+([A-Za-z_][A-Za-z0-9_$]*)", frame)
        if names and names != [name]:
            issues.append(f"dependency interface `{name}` declares {names}")
    return issues
