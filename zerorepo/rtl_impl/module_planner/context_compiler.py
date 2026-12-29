"""Compile a bounded, auditable context pack for atomic RTL module generation.

The compiler deliberately keeps the module as the generation unit.  It selects
facts for the module from the frozen plan and the planning KG, then records why
each fact was included.  This makes context routing observable and gives the
host a deterministic gate before a model is launched.
"""

from __future__ import annotations

import re
import json
from typing import Any

from zerorepo.rtl_impl.port_contracts import ansi_module_ports


SCHEMA_VERSION = "rtl_module_context_v1"


def _estimate_tokens(value: Any) -> int:
    """Use a deterministic conservative estimate without a provider tokenizer."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
    return max(1, (len(text) + 3) // 4)


def estimate_context_tokens(value: Any) -> int:
    """Expose the deterministic budget estimate to workflow metadata writers."""
    return _estimate_tokens(value)


def _plain(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(exclude_none=True)
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _context_record(value: Any, kind: str) -> dict:
    """Normalize planner values before they enter the routed context.

    Architecture ``connections`` are historically stored as prose strings,
    while KG facts, risks, and evidence are usually dictionaries.  Context
    routing must accept both representations because a module without child
    interfaces legitimately receives the former.  Keeping the original value
    under ``value`` preserves the evidence without making the downstream
    compiler depend on one storage shape.
    """
    value = _plain(value)
    if isinstance(value, dict):
        return value
    return {"kind": kind, "value": value}


def _requirement_map(requirements: list[dict], ids: set[str]) -> list[dict]:
    return [
        {"id": row["id"], "text": row.get("text", ""), "source_refs": list(row.get("source_refs", []))}
        for row in requirements if row.get("id") in ids
    ]


def _temporal_rules(skeleton: dict) -> list[dict]:
    rules = []
    for obligation in skeleton.get("obligations", []):
        # Fragment checks are structural.  The remaining obligations describe
        # behavior that must be preserved by the complete module implementation.
        if obligation.get("phase") == "fragment":
            continue
        rules.append({
            "id": obligation["id"],
            "behavior": obligation.get("behavior", ""),
            "assumptions": list(obligation.get("assumptions", [])),
            "roles": dict(obligation.get("roles", {})),
            "check_id": obligation.get("check_id", ""),
            "phase": obligation.get("phase", "verification"),
            "source_refs": list(obligation.get("source_refs", [])),
            "state": obligation.get("state", ""),
            "trigger": obligation.get("trigger", ""),
            "priority": obligation.get("priority", 0),
            "next_state": obligation.get("next_state", ""),
            "updates": list(obligation.get("updates", [])),
            "holds": list(obligation.get("holds", [])),
            "outputs": dict(obligation.get("outputs", {})),
            # These fields are explicit so a future parser can replace the
            # conservative unknown values without changing the task schema.
            "sample_at": obligation.get("sample_at", "unknown"),
            "hold_until": obligation.get("hold_until", "unknown"),
            "latency": obligation.get("latency", "unknown"),
            "event_priority": obligation.get("event_priority", "unknown"),
            "reset_value": obligation.get("reset_value", "unknown"),
            "validity_window": obligation.get("validity_window", "unknown"),
            "state_transition": obligation.get("state_transition", "unknown"),
        })
    return rules


def _context_items(requirements, temporal, blocks, graph_context, dependencies, risks, evidence):
    items = []
    for requirement in requirements:
        items.append({"kind": "requirement", "id": requirement["id"], "priority": "mandatory",
                      "reason": "module_requirement", "value": requirement})
    for rule in temporal:
        items.append({"kind": "temporal_rule", "id": rule["id"], "priority": "mandatory",
                      "reason": "module_temporal_behavior", "value": rule})
    for block in blocks:
        items.append({"kind": "responsibility", "id": block["id"], "priority": "mandatory",
                      "reason": "planned_module_responsibility", "value": block})
    for raw_dependency in dependencies:
        dependency = _context_record(raw_dependency, "dependency")
        identity = (dependency.get("id") or dependency.get("signal")
                    or dependency.get("module") or dependency.get("value") or repr(dependency))
        items.append({"kind": "dependency", "id": str(identity), "priority": "relevant",
                      "reason": "direct_module_dependency", "value": dependency})
    for raw_risk in risks:
        risk = _context_record(raw_risk, "risk")
        identity = risk.get("id") or risk.get("check_id") or repr(risk)
        items.append({"kind": "risk", "id": str(identity), "priority": "relevant",
                      "reason": "known_planning_risk", "value": risk})
    for raw_item in evidence:
        item = _context_record(raw_item, "evidence")
        identity = item.get("evidence_fingerprint") or item.get("signal") or repr(item)
        items.append({"kind": "evidence", "id": str(identity), "priority": "relevant",
                      "reason": "historical_failure_evidence", "value": item})
    for raw_fact in graph_context:
        fact = _context_record(raw_fact, "kg_fact")
        identity = fact.get("identity") or fact.get("uid") or fact.get("value") or repr(fact)
        items.append({"kind": "kg_fact", "id": str(identity), "priority": "retrieved",
                      "reason": "kg_neighbor_or_direct_fact", "value": fact})
    # Stable order makes the context fingerprint independent of dictionary order
    # and lets experiments compare routing decisions exactly.
    return sorted(items, key=lambda row: (row["priority"], row["kind"], row["id"]))


def compile_module_context(*, module: str, plan: dict, skeleton: Any, interfaces: dict[str, str],
                           requirements: list[dict], graph_context: list[dict] | None = None,
                           dependencies: list[dict] | None = None, risks: list[dict] | None = None,
                           evidence: list[dict] | None = None, max_items: int = 32,
                           authority_header: str | None = None,
                           module_contract: dict | None = None,
                           references: dict[str, str] | None = None,
                           context_budget_tokens: int = 24000,
                           source_excerpt_chars: int = 2400) -> dict:
    skeleton = _plain(skeleton)
    architecture = {row["name"]: row for row in plan.get("decision", {}).get("selected", {}).get("modules", [])}
    module_info = architecture.get(module, {})
    requirement_ids = set(module_info.get("requirement_refs", []))
    requirement_rows = _requirement_map(requirements, requirement_ids)
    if not requirement_rows:
        # A module can be an integration-only node.  Keep its directly declared
        # requirements visible when the architecture has no explicit mapping.
        requirement_rows = _requirement_map(requirements, set())
    blocks = list(skeleton.get("blocks", []))
    temporal = _temporal_rules(skeleton)
    if module_contract:
        # Module-context runs expose a single contract.  The compatibility
        # skeleton remains host-owned and is not routed as model work units.
        temporal = list(module_contract.get("temporal_rules", temporal))
        responsibilities = [{
            "id": "module_contract",
            "goal": module_contract.get("goal", ""),
            "requirement_refs": module_contract.get("requirement_refs", []),
            "read_signals": module_contract.get("read_signals", []),
            "write_signals": module_contract.get("write_signals", []),
            "state_ownership": module_contract.get("state_ownership", {}),
        }]
    else:
        responsibilities = blocks
    graph_context = [_context_record(row, "kg_fact") for row in (graph_context or [])]
    # ``connections`` is a legacy prose list.  Normalize it instead of
    # assuming every architecture edge has already become a structured route.
    raw_dependencies = dependencies if dependencies else module_info.get("connections", [])
    dependencies = [_context_record(row, "dependency") for row in raw_dependencies]
    risks = [_context_record(row, "risk") for row in (risks or [])]
    evidence = [_context_record(row, "evidence") for row in (evidence or [])]
    items = _context_items(requirement_rows, temporal, responsibilities, graph_context, dependencies, risks, evidence)
    mandatory = [row for row in items if row["priority"] == "mandatory"]
    selected = mandatory + [row for row in items if row not in mandatory][:max(0, max_items - len(mandatory))]
    header = authority_header or skeleton.get("header", "")
    frame_ports = [port.__dict__ for port in ansi_module_ports(header)]
    context = {
        "schema_version": SCHEMA_VERSION,
        "module": module,
        "authority": {
            "source": "stage0_authority_facts_and_task_boundary",
            "module_name": module,
            "header": header,
            "declarations": skeleton.get("declarations", ""),
            "ports": frame_ports,
            "interfaces": dict(sorted(interfaces.items())),
        },
        "goal": module_info.get("goal", ""),
        "requirements": requirement_rows,
        **({"contract": _plain(module_contract), "generation_unit": "module"} if module_contract else {
            "blocks": blocks, "generation_unit": "legacy_fragment",
        }),
        "responsibilities": responsibilities,
        "temporal_rules": temporal,
        "dependencies": dependencies,
        "risks": risks,
        "evidence": evidence,
        "kg_context": graph_context,
        "context_items": selected,
        "context_requirements": [
            {"kind": row["kind"], "query": row["id"],
             "mandatory": row["priority"] == "mandatory",
             "authority": "planner_decision" if row["kind"] in {"responsibility", "dependency"} else "spec_fact",
             "reason": row["reason"], "risk": 1.0 if row["priority"] == "mandatory" else 0.25,
             "token_budget": max(128, context_budget_tokens // max(1, max_items))}
            for row in selected
        ],
        "routing": {
            "candidate_count": len(items),
            "selected_count": len(selected),
            "max_items": max_items,
            "policy": "mandatory facts first, then direct dependency/risk/KG facts in stable order",
        },
    }
    # Source text is routed from selected facts instead of re-injecting every
    # source reference attached to the module.  The context pack remains
    # auditable because omitted references are recorded in the receipt.
    references = references or {}
    source_refs = []
    source_provenance = {}
    for item in selected:
        value = item.get("value") or {}
        if isinstance(value, dict):
            for ref in value.get("source_refs", []):
                source_refs.append(ref)
                source_provenance.setdefault(ref, []).append({
                    "item_id": item.get("id", ""), "kind": item.get("kind", ""),
                    "reason": item.get("reason", ""),
                })
    source_refs = list(dict.fromkeys(ref for ref in source_refs if ref in references))
    source_excerpts = {}
    omitted_source_refs = []
    for ref in source_refs:
        text = str(references[ref])
        excerpt = text[:source_excerpt_chars]
        routed = {**source_excerpts, ref: excerpt}
        # ``source_excerpts`` is the only source view used by the compact model
        # context.  The older compiler counted a second ``sources`` copy here,
        # which both wasted budget and made the recorded estimate differ from
        # the final dispatch payload.
        candidate = {**context, "source_excerpts": routed}
        if _estimate_tokens(candidate) > context_budget_tokens:
            omitted_source_refs.append(ref)
            continue
        source_excerpts[ref] = excerpt
    context["source_excerpts"] = source_excerpts
    context["sources"] = dict(source_excerpts)
    context["source_provenance"] = {ref: source_provenance[ref] for ref in sorted(source_provenance)}
    context["source_catalog"] = [
        {"ref": ref, "char_count": len(str(references[ref])),
         "included": ref in source_excerpts}
        for ref in sorted(references)
    ]
    routing = context["routing"]
    routing.update({
        "budget_tokens": context_budget_tokens,
        "estimated_tokens": _estimate_tokens(context),
        "included_source_refs": sorted(source_excerpts),
        "omitted_source_refs": omitted_source_refs,
        "source_excerpt_chars": source_excerpt_chars,
    })
    return context


def compact_module_context(context: dict) -> dict:
    """Build the model view from a full routed context.

    Routing receipts are valuable for reproducibility and debugging, but they
    are poor prompt material.  Keep the module contract, temporal obligations,
    direct interfaces, initial source excerpts, and a small source catalog in
    the model view.  The complete ``context_items`` and provenance stay in the
    host-side receipt written by the workflow.
    """
    routing = context.get("routing", {})
    source_refs = context.get("sources", context.get("source_excerpts", {}))
    compact_routing = {
        "budget_tokens": routing.get("budget_tokens"),
        "estimated_tokens": 0,
        "selected_count": routing.get("selected_count", 0),
        "candidate_count": routing.get("candidate_count", 0),
        "included_source_refs": list(routing.get("included_source_refs", [])),
        "omitted_source_refs": list(routing.get("omitted_source_refs", [])),
        "source_excerpt_chars": routing.get("source_excerpt_chars", 0),
        "policy": "module model view with on-demand source exploration",
    }
    keep = (
        "schema_version", "module", "authority", "goal", "requirements",
        "contract", "generation_unit", "blocks", "responsibilities",
        "temporal_rules", "dependencies", "risks", "evidence", "kg_context",
        "plan_revision", "output_contract", "context_fingerprint", "receipts",
        "mandatory_requirement_ids", "verification_interface",
    )
    result = {key: context[key] for key in keep if key in context}
    result["sources"] = dict(source_refs)
    # The complete catalog is already materialized as
    # ``input/source_catalog.json`` in the persistent workspace.  A path is
    # enough in the model view and avoids spending prompt tokens on an index
    # that the agent can open only when it needs a new source section.
    result["source_lookup"] = {
        "catalog": "input/source_catalog.json",
        "directory": "input/sources/",
        "specification": "input/specification.md",
    }
    result["routing"] = compact_routing
    # ``context_items`` is intentionally omitted from the model prompt.  The
    # mandatory IDs let the host gate retain coverage without reproducing every
    # audit record in the dispatch payload.
    result["mandatory_requirement_ids"] = [
        row.get("id") for row in context.get("context_items", [])
        if row.get("priority") == "mandatory" and row.get("kind") == "requirement"
    ]
    # Historical evidence and KG neighbors are useful signals, but they are
    # optional prompt material.  Bound them independently so a noisy receipt
    # cannot displace the module contract and temporal rules.
    for key, row_limit, char_limit in (("risks", 8, 6000), ("evidence", 8, 6000), ("kg_context", 12, 8000)):
        rows = result.get(key)
        if not isinstance(rows, list):
            continue
        kept, used = [], 0
        for row in rows:
            row_chars = len(json.dumps(row, ensure_ascii=False, sort_keys=True))
            if len(kept) >= row_limit or (kept and used + row_chars > char_limit):
                break
            kept.append(row)
            used += row_chars
        result[key] = kept
    compact_routing["estimated_tokens"] = _estimate_tokens(result)
    budget = compact_routing.get("budget_tokens")
    if budget:
        # Drop optional source excerpts first when the core contract itself is
        # large.  The source IDs remain in the routing receipt and the full
        # text remains available through the workspace lookup files.
        while _estimate_tokens(result) > budget and result.get("sources"):
            ref = next(reversed(result["sources"]))
            result["sources"].pop(ref)
            compact_routing.setdefault("omitted_source_refs", []).append(ref)
            compact_routing["included_source_refs"] = [
                item for item in compact_routing.get("included_source_refs", []) if item != ref
            ]
        compact_routing["estimated_tokens"] = _estimate_tokens(result)
    return result


def context_gate(context: dict) -> dict:
    """Return a host-verifiable report before model generation."""
    issues: list[str] = []
    pending: list[str] = []
    authority = context.get("authority", {})
    module = context.get("module", "")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", module):
        issues.append("Invalid module identifier")
    if authority.get("module_name") != module:
        issues.append("Authority module name differs from task module")
    declared = re.findall(r"\bmodule\s+([A-Za-z_][A-Za-z0-9_$]*)", authority.get("header", ""))
    if declared and declared != [module]:
        issues.append(f"Authority header declares {declared}, expected {module}")
    ports = authority.get("ports", [])
    names = [port.get("name") for port in ports]
    if len(names) != len(set(names)):
        issues.append("Authority interface contains duplicate ports")
    if context.get("generation_unit") == "module":
        if not context.get("contract") or not context.get("responsibilities"):
            issues.append("Module context has no complete module contract")
    elif not context.get("blocks"):
        issues.append("Module context has no planned responsibilities")
    if not context.get("requirements") and not context.get("temporal_rules"):
        pending.append("Module context has neither requirements nor temporal obligations")
    for rule in context.get("temporal_rules", []):
        if not (rule.get("trigger") or rule.get("behavior")):
            pending.append(f"Temporal rule {rule.get('id', '')} has no trigger or behavior")
        if not rule.get("source_refs"):
            pending.append(f"Temporal rule {rule.get('id', '')} has no source reference")
    selected = context.get("context_items", [])
    mandatory_ids = {item.get("id") for item in selected if item.get("priority") == "mandatory"}
    if not selected:
        mandatory_ids.update(context.get("mandatory_requirement_ids", []))
    missing = [row.get("id") for row in context.get("requirements", []) if row.get("id") not in mandatory_ids]
    if missing:
        pending.append(f"Mandatory requirements were omitted from routed context: {missing}")
    routing = context.get("routing", {})
    budget = routing.get("budget_tokens")
    # Recompute after all workflow metadata has been attached.  The previous
    # estimate was taken before the fingerprint and receipts were added, which
    # allowed a final dispatch object to exceed the advertised budget.
    estimated = _estimate_tokens(context)
    if routing:
        routing["estimated_tokens"] = estimated
    if budget and estimated and estimated > budget:
        issues.append(f"Context pack exceeds token budget: {estimated} > {budget}")
    if routing.get("omitted_source_refs"):
        pending.append(f"Source excerpts omitted by context budget: {routing['omitted_source_refs']}")
    return {"schema_version": "rtl_module_context_gate_v1",
            "status": "fail" if issues else "pending" if pending else "pass",
            "issues": issues, "pending_risks": pending,
            "module": module, "selected_count": len(selected) or len(mandatory_ids),
            "authority_port_count": len(ports)}

