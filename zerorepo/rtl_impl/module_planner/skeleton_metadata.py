"""Evidence for Stage 3 annotations. Never invent a writer or mark behavior as verified."""
import re

from .utils.compact_planning import at_path, apply_replacements


def configuration_defaults(text):
    """Recognize a closed list of flags and literal defaults. Reject mixed behavior clauses."""
    match = re.fullmatch(
        r"(?i:(?:the )?(?:benchmark |global |build |default )?(?:configuration |macro )?"
        r"defaults(?: are)?)[ \t]*:[ \t]*(.+?)"
        r"(?:; equivalent parameters or constants may be used and need not retain these macro names)?\.?",
        text.strip(),
    )
    if not match:
        return {}
    result = {}
    for entry in match[1].split(","):
        item = re.fullmatch(r"`?([A-Z][A-Z_0-9]*)`?(?:\s*=\s*([0-9]+))?", entry.strip())
        if not item or item[1] in result:
            return {}
        result[item[1]] = item[2]
    return result


def configuration_evidence(requirement, defaults, active, blocks):
    """The compiler proves configuration only. A block reference only links the relevant source."""
    if not defaults or any(k not in active or (v is not None and v != active[k]) for k,v in defaults.items()):
        return None
    targets = {}
    for block in blocks:
        mentioned = sorted(set(re.findall(r"\b[A-Z][A-Z_0-9]*\b", block.goal)) & defaults.keys())
        if mentioned:
            targets[block.id] = mentioned
            if requirement.id not in block.requirement_refs:
                block.requirement_refs.append(requirement.id)
    return {"kind":"public_header_defaults", "source_refs":requirement.source_refs,
            "definitions":{k:active[k] for k in defaults}, "linked_blocks":targets,
            "behavior":"unverified"}


def missing_coverage(uid, requirement, blocks):
    ids = [b.id for b in blocks]
    return (f"Missing implementation coverage for responsibility {uid}, requirement {requirement.id}: "
            f"{requirement.text[:400]} (sources {requirement.source_refs}). "
            f"Blocks assigned to {uid}: {ids}. Update requirement_refs only where a block implements "
            "the requirement. If missing, implement it in the skeleton. Do not edit functional_block_ids.")


def annotation_scope(candidate, diagnostics):
    """Only restrict a patch when the remaining problem concerns existing assigned blocks."""
    if not candidate or not diagnostics:
        return []
    paths = []
    for issue in diagnostics:
        missing = re.match(r"Missing implementation coverage for responsibility (\w+), requirement ", issue)
        invalid = re.match(r"blocks\.(\d+)\.responsibility_ids: ", issue)
        if missing:
            fields = [("blocks", i, "requirement_refs") for i, b in enumerate(candidate.get("blocks", []))
                      if missing[1] in b.get("responsibility_ids", [])]
        elif invalid:
            fields = [("blocks", int(invalid[1]), "responsibility_ids")]
        else:
            # Temporal and evidence diagnostics are handled by the module-level
            # verifier.  They must not suppress a deterministic metadata repair
            # for an unrelated coverage field.
            continue
        if not fields:
            return []
        paths.extend(fields)
    return list(dict.fromkeys(paths))


def apply_patch(original, reply, scope):
    """Accept a subset of authorized field replacements, or project a full JSON reply."""
    if isinstance(reply, dict) and set(reply) == {"replacements"}:
        entries = reply["replacements"]
        if not isinstance(entries, list) or not entries:
            raise ValueError("Empty patch")
        paths = [tuple(item["path"]) for item in entries]
        if len(set(paths)) != len(paths) or not set(paths).issubset(scope):
            raise ValueError("Duplicate or out-of-scope replacement")
        return apply_replacements(original, reply, paths)
    changes = []
    for path in scope:
        if len(path) == 3 and path[0] == "blocks":
            if at_path(original, path[:2])["id"] != at_path(reply, path[:2])["id"]:
                raise ValueError("Changed block identity during metadata repair")
        changes.append({"path":path, "value":at_path(reply, path)})
    return apply_replacements(original, {"replacements":changes}, scope)


def citation_issue(issue):
    return (issue.startswith(("Invalid source IDs ", "Invalid requirement ")) or
            issue.startswith("Path ") and " needs a source linked to " in issue)


def wiring_issue(issue):
    return (issue.startswith("blocks: required reads in ") and "lack planned drivers" in issue or
            issue.startswith("blocks: incomplete interface route "))


def wiring_scope(candidate):
    # A new adapter changes the declaration, the block graph, its roles and the
    # route evidence together. The public header and architecture remain frozen.
    return [(k,) for k in ("blocks", "declarations", "obligations", "evidence") if k in candidate]


def candidate_rank(issues, parsed):
    """Prefer usable candidates, then fewer structural violations and fewer remaining issues."""
    return (not parsed, sum(not wiring_issue(s) and not citation_issue(s)
                            and not s.startswith("Missing implementation coverage for responsibility ") for s in issues),
            sum(s.startswith("blocks: required reads in ") for s in issues),
            sum(wiring_issue(s) for s in issues),
            sum(s.startswith("Missing implementation coverage for responsibility ") for s in issues),
            len(issues))
