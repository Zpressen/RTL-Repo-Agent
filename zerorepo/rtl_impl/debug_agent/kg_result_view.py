"""Task-scoped default views of the four RTL debug graph queries."""

import json


MAX_KG_VIEW_BYTES = 6000

_COLUMNS = {
    "module_interface": ("module", "module_path", "module_start_line", "module_end_line"),
    "module_instances": ("instance_name", "child_module", "child_path", "instance_path", "instance_start_line",
                         "hierarchy_path", "resolution_status"),
    "instance_connections": ("instance_name", "child_module", "instance_path", "instance_start_line",
                             "hierarchy_path", "resolution_status"),
    "signal_drivers": ("signal_name", "symbol_kind", "signal_path", "signal_start_line"),
}


def _fields(record, names):
    selected = {}
    for name in names:
        value = record.get(name)
        if isinstance(value, str) and len(value) > 256:
            value = value[:255] + "…"
        if isinstance(value, (str, int, float, bool)):
            selected[name] = value
    return selected


def _attrs(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _symbol(row):
    attrs = _attrs(row.get("attrs"))
    return {
        **_fields(row, ("name", "sl")),
        **_fields({"direction": attrs.get("dir") or attrs.get("direction"),
                   "width": attrs.get("width_expr") or attrs.get("width"),
                   "signed": attrs.get("signed"),
                   "value": attrs.get("value_short", attrs.get("value"))},
                  ("direction", "width", "signed", "value")),
    }


def _connection(row):
    edge = _attrs(row.get("rel")) if "rel" in row else row
    return {
        **_fields({"port": edge.get("p"), "expression": edge.get("x", row.get("target_name")),
                   "direction": edge.get("direction"), "width": edge.get("width", edge.get("width_expr")),
                   "by": edge.get("by"), "resolution_status": edge.get("resolution_status")},
                  ("port", "expression", "direction", "width", "by", "resolution_status")),
        **_fields(edge, ("ord", "sl")),
    }


def _driver(row):
    return {**_fields(row, ("kind", "name", "path", "sl", "el")),
            **_fields(_attrs(row.get("attrs")), ("lhs_short", "rhs_short", "bkind", "sens_short", "clk", "rst"))}


def _row_view(row, query_type, limit):
    projected = _fields(row, _COLUMNS[query_type])
    if query_type in {"module_instances", "instance_connections"} and not projected.get("hierarchy_path"):
        paths = row.get("hierarchy_paths") or []
        if paths:
            projected["hierarchy_paths"] = [path[:256] for path in paths[:limit]]
            projected["hierarchy_paths_count"] = len(paths)
    if query_type == "module_interface":
        lists = (("ports", row.get("ports") or [], _symbol), ("parameters", row.get("parameters") or [], _symbol))
    elif query_type == "instance_connections":
        connections = row.get("normalized_connections") or row.get("connections") or []
        lists = (("connections", connections, _connection),)
    elif query_type == "signal_drivers":
        projected.update(_fields(_symbol({"attrs": row.get("signal_attrs")}), ("width", "signed", "direction")))
        lists = (("drivers", row.get("drivers") or [], _driver),)
    else:
        lists = ()
    for name, items, project in lists:
        entries = [view for item in items if isinstance(item, dict) and (view := project(item))]
        projected[name] = entries[:limit]
        projected[f"{name}_count"] = len(entries)
    return projected


def kg_result_view(result, evidence, encode):
    query_type = result["query_type"]
    scope = _fields(result.get("scope", {}), ("module_name", "instance_name", "signal_name"))
    header = {**_fields(result, ("status", "query_type", "error", "structure_source", "structure_revision", "kg_error")),
              "scope": scope, **evidence}
    if "kg_revision" in result:
        header["kg_revision"] = result["kg_revision"]
    # A revision hash identifies the graph. The full diagnostics, internal
    # properties and query text remain available via evidence_id.
    rows = result.get("result", {}).get("rows", [])
    for limit in (64, 32, 16, 8, 4, 2, 1, 0):
        views = [_row_view(row, query_type, limit) for row in rows[:limit]]
        clipped = (len(views) < len(rows) or any(
            len(row[name]) < row[f"{name}_count"] for row in views
            for name in ("ports", "parameters", "connections", "drivers", "hierarchy_paths") if name in row
        ))
        compact = {**header, "result": {"row_count": len(rows), "returned_rows": len(views), "rows": views},
                   "truncated": clipped}
        if len(encode(compact).encode("utf-8")) <= MAX_KG_VIEW_BYTES:
            return compact
    return {**evidence, "status": result["status"], "query_type": query_type,
            "result": {"row_count": len(rows), "returned_rows": 0, "rows": []}, "truncated": True}
