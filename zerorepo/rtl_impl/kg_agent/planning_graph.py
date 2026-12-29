"""Direct compact planning projection. No repository skeleton or obligation adapter."""
from pathlib import Path
import json
import logging

from zerorepo.rtl_impl.planning_version import PLANNING_VERSION, PlanningEnvironmentError
import hashlib
from . import interface_evidence, implementation
from .task_view import TaskView, assigned, crosses_child_boundary, endpoints, signal_names, tool_specs

def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()

def atomic_write_json(path, value):
    from zerorepo.rtl_impl.module_planner.utils.artifact_store import atomic_write_json as write
    write(path, value)

PLANNING_SCHEMA_VERSION = PLANNING_VERSION


class PlanningGraphWriter:
    def __init__(self, kg_service, output_root, logger=None):
        self.kg_service = kg_service
        self.output_root = Path(output_root)
        self.logger = logger or logging.getLogger(__name__)
        self.projection_path = Path(kg_service.planning_projection_path)
        self._synced_fingerprint = None

    def begin_run(self):
        self._synced_fingerprint = None

    def sync_compact(self, task, requirements, architecture, skeletons, indices, fragments=None):
        repo = self.kg_service.repo_uid
        nodes, edges = [], []
        def add(kind, identity, **properties):
            uid = f'{repo}:{kind.lower()}:{identity}'
            nodes.append({'uid': uid, 'repo_uid': repo, 'kind': kind,
                          'planning_version': PLANNING_VERSION, **properties})
            return uid
        def edge(kind, source, target):
            uid = f'{source}:{kind}:{target}'
            edges.append({'uid': uid, 'eid': uid, 'type': kind, 'source_uid': source,
                          'target_uid': target, 'repo_uid': repo, 'planning_version': PLANNING_VERSION})
        reqs = {r.id: add('Requirement', r.id, name=r.id, text=r.text, source_refs=r.source_refs) for r in requirements}
        modules = {m.name: add('Module', m.name, name=m.name, role=m.goal, rtl_flow=task.rtl_flow,
                    planned_children=m.children,
                    planned_parents=[parent.name for parent in architecture.modules if m.name in parent.children])
                   for m in architecture.modules}
        for module in architecture.modules:
            mid = modules[module.name]
            for rid in module.requirement_refs:edge('SPECIFIES', reqs[rid], mid)
            for child in module.children:edge('DEPENDS_ON', mid, modules[child])
            skeleton = skeletons.get(module.name)
            if skeleton is None:continue
            signals = {}
            for b in skeleton.blocks:
                for name in b.reads + b.writes:
                    if name not in signals:
                        signals[name] = add('Signal', module.name + ':' + name, name=name, module=module.name)
                        edge('HAS_SIGNAL', mid, signals[name])
            bids = {b.id: add('FunctionalBlock', module.name + ':' + b.id, name=b.id, module=module.name,
                       block_kind=b.kind, goal=b.goal, clock_events=b.clock_events,
                       **self.fragment_properties((fragments or {}).get(module.name, {}).get(b.id, {})))
                    for b in skeleton.blocks}
            for b in skeleton.blocks:
                edge('HAS_BLOCK', mid, bids[b.id])
                for rid in b.requirement_refs:edge('IMPLEMENTS', bids[b.id], reqs[rid])
                for name in b.reads:edge('READS', bids[b.id], signals[name])
                for name in b.writes:edge('DRIVES', bids[b.id], signals[name])
                for child in b.depends_on:edge('DEPENDS_ON', bids[b.id], bids[child])
            boundary = task.module_task_context
            for name, interface in boundary.get('dependency_interfaces', {}).items():
                uid = add('DependencyInterface', name, name=name, interface=interface)
                edge('USES_INTERFACE', mid, uid)
        payload = {'schema_version': PLANNING_VERSION, 'repo_uid': repo, 'nodes': nodes, 'edges': edges}
        atomic_write_json(self.projection_path, payload)
        digest = fingerprint(payload)
        if digest == self._synced_fingerprint:return
        try:
            self.kg_service.upsert_planning_projection(nodes, edges)
            self._synced_fingerprint = digest
        except Exception as exc:
            if getattr(self.kg_service, 'mode', 'required') == 'required':
                raise PlanningEnvironmentError(f'Required planning KG update failed: {exc}') from exc
            self.logger.warning('Optional planning KG unavailable: %s', exc)

    @staticmethod
    def fragment_properties(fragment):
        if not fragment:return {}
        observed = fragment.get('observed', {})
        return {'fragment_path': str(fragment.get('path', '')), 'code_fingerprint': fragment.get('code_fingerprint', ''),
                'static_status': 'parsed', 'observed_reads': observed.get('reads', []),
                'observed_writes': observed.get('writes', []), 'local_declarations': observed.get('declarations', [])}

    def upsert_fragment(self, module, bid, fragment):
        projection = json.loads(self.projection_path.read_text())
        uid = f'{self.kg_service.repo_uid}:functionalblock:{module}:{bid}'
        node = next(n for n in projection['nodes'] if n['uid'] == uid)
        node.update(self.fragment_properties(fragment))
        atomic_write_json(self.projection_path, projection)
        self._synced_fingerprint = None  # The next module/stage sync reconciles optional failures.
        try:self.kg_service.upsert_planning_delta([node], [])
        except Exception as exc:
            if getattr(self.kg_service, 'mode', 'required') == 'required':
                raise PlanningEnvironmentError(f'Required fragment KG update failed: {exc}') from exc
            self.logger.warning('Optional fragment KG unavailable: %s', exc)


class PlanningContextRetriever:
    def __init__(self, kg_service, output_root=None, logger=None):
        self.kg_service, self.output_root = kg_service, Path(output_root) if output_root else None

    def get_module_context(self, module_name, require_spec=False, require_skeleton=False,
                           require_plan=False, include_code_interface=False, expected_fingerprints=None):
        result = self.kg_service.query(
            'MATCH (m:Module {repo_uid:$repo_uid, name:$module_name}) '
            'OPTIONAL MATCH (r:Requirement)-[:SPECIFIES]->(m) '
            'OPTIONAL MATCH (m)-[:HAS_BLOCK]->(b:FunctionalBlock) '
            'RETURN properties(m) AS module, collect(DISTINCT properties(r)) AS requirements, '
            'collect(DISTINCT properties(b)) AS blocks',
            {'repo_uid': self.kg_service.repo_uid, 'module_name': module_name}, limit=5)
        if not result.get('rows'):
            return {'status': 'not_yet_planned', 'module': {'name': module_name}, 'requirements': [], 'blocks': []}
        row = result['rows'][0]
        if self.output_root is None:return row
        def load(path):
            return json.loads(path.read_text()) if path.is_file() else {}
        skeleton = load(self.output_root / f'plan/stage3/modules/{module_name}/skeleton.json')
        plan = load(self.output_root / f'plan/stage4/modules/{module_name}/tasks.json')
        return {**row, 'specs': [{'fragment': {'id': r.get('name'), 'text': r['text'], 'source_refs': r['source_refs']}}
                               for r in row.get('requirements', []) if r and r.get('text')],
                'skeleton_artifact': skeleton, 'plan_artifact': plan}


class NativePlanningGraph:
    """Publish versioned facts and expose a bounded, task-scoped read-only MCP view."""

    def __init__(self, service, root, run_id, mode):
        self.service, self.root, self.run_id, self.mode = service, Path(root), run_id, mode
        self.revision = "planning"
        self.current = {}
        marker = self.root / "current.json"
        self.last_revision = json.loads(marker.read_text())["revision"] if marker.is_file() else None
        self.synced = None
        self.policy = None
        self.sent_nodes, self.sent_edges = set(), set()
        self.available = False

    @property
    def enhanced(self):
        return getattr(self.policy, "strategy", "legacy") != "legacy"

    @property
    def semantic(self):
        return getattr(self.policy, "strategy", "legacy") == "semantic"

    def _unavailable(self, exc):
        self.available = False
        atomic_write_json(self.root / "availability.json", {"status": "unavailable", "mode": self.mode,
                                                            "error": type(exc).__name__})
        if self.mode == "required":
            raise PlanningEnvironmentError(f"Required planning knowledge graph unavailable ({type(exc).__name__})") from exc

    def preflight(self):
        try:
            if self.service is None or not self.service.is_enabled():
                raise RuntimeError("Knowledge graph service is absent")
            self.service.query("MATCH (n:Requirement {repo_uid:$repo_uid}) RETURN count(n) AS count",
                               {"repo_uid": self.service.repo_uid}, limit=1)
            self.available = True
            atomic_write_json(self.root / "availability.json", {"status": "available", "mode": self.mode})
        except Exception as exc:
            self._unavailable(exc)

    def publish(self, stage, *args):
        if stage == "stage0":
            spec_facts, ledger = args
            self.current["authority_facts"] = spec_facts.get("facts", [])
            self.current["authority_ledger"] = ledger
        elif stage == "module_context":
            context = args[0]
            module = context.get("module", "")
            self.current.setdefault("contexts", {})[module] = context
            self.current.setdefault("temporal_rules", {}).setdefault(module, context.get("temporal_rules", []))
        elif stage == "context_conflict":
            conflict = args[0]
            self.current.setdefault("context_conflicts", []).append(conflict)
        elif stage in {"candidate", "invalidate_fragment"}:
            module, block, revision, row = args
            event = {"status": "candidate" if stage == "candidate" else "invalidated",
                     "revision": revision, "module": module, "block": block, "evidence": row}
            atomic_write_json(self.root / "fragment_history" / f"{fingerprint(event)}.json", event)
            if stage == "candidate":
                return
            self.current.get("fragments", {}).get(module, {}).pop(block, None)
            self.current.get("accepted_ports", {}).pop(module, None)
        elif stage == "module_candidate":
            module, revision, row = args
            self.revision = revision
            self.current.setdefault("module_candidates", {})[module] = row
        elif stage == "failure_evidence":
            row = args[0]
            module = row.get("module", "")
            self.current.setdefault("failure_evidence", {}).setdefault(module, []).append(row)
        elif stage == "implementation":
            module, ports = args
            self.current.setdefault("accepted_ports", {})[module] = ports
        elif stage == "stage1":
            analysis, units, dependencies = args
            self.revision = "planning"
            self.current = {
                "requirements": [item.model_dump(mode="json") for item in analysis.requirements],
                "responsibilities": [item.model_dump(mode="json") for item in units],
                "dependencies": [item.model_dump(mode="json") for item in dependencies],
            }
        elif stage == "stage2":
            self.current["modules"] = args[0].model_dump(mode="json")["modules"]
        elif stage == "boundary":
            module, header = args
            self.current.setdefault("ports", {})[module] = interface_evidence.port_map(header)
        elif stage == "stage4":
            plan, self.revision = args
            self.current.pop("accepted_ports", None)
            self.current["bound_protocols"] = plan.get("shared_protocols", []) if getattr(self, "implementation_evidence", False) else []
            if self.last_revision not in {None, "planning", self.revision}:
                atomic_write_json(self.root / "invalidated" / f"{self.last_revision}.json", {"status": "invalidated"})
            if self.policy:
                if self.last_revision != self.revision:
                    self.current.pop("fragments", None)
                self.current["contracts"] = plan.get("contracts", {})
                self.current["revision_event"] = plan.get("revision_event")
            self.last_revision = self.revision
            self.current["modules"] = plan["decision"]["selected"]["modules"]
            if self.enhanced:
                self.current["ports"] = {m: interface_evidence.port_map(s["header"])
                                         for m, s in plan["skeletons"].items()}
            self.current["blocks"] = {name: item["blocks"] for name, item in plan["skeletons"].items()}
        elif stage == "fragment":
            module, block, self.revision, row = args
            self.current.get("accepted_ports", {}).pop(module, None)
            observed = row["observed"]
            self.current.setdefault("fragments", {}).setdefault(module, {})[block] = {
                "code_fingerprint": row["code_fingerprint"], "observed_reads": observed["reads"],
                "observed_writes": observed["writes"], "assignments": observed["assignments"],
                "source_refs": row["expected"]["source_refs"],
            }
        facts = self._facts()
        relationships = self._relationships(facts)
        digest = fingerprint([facts, relationships])
        path = self.root / "history" / f"{digest}.json"
        if not path.exists():
            atomic_write_json(path, {"revision": self.revision, "facts": facts, "relationships": relationships})
        atomic_write_json(self.root / "current.json", {"revision": self.revision, "fingerprint": digest})
        if self.service is None or digest == self.synced:
            return
        try:
            identity = {"repo_uid": self.service.repo_uid, "run_id": self.run_id, "revision": self.revision}
            nodes = [{"uid": fact["uid"], **identity, "kind": "NativePlanningFact",
                      "module": fact["module"], "block": fact["block"],
                      "payload": json.dumps(fact, ensure_ascii=False)} for fact in facts]
            edges = [{**edge, **identity} for edge in relationships]
            if self.policy and self.policy.incremental_update:
                nodes = [n for n in nodes if n["uid"] not in self.sent_nodes]
                edges = [e for e in edges if e["uid"] not in self.sent_edges]
            if nodes or edges:
                self.service.upsert_planning_delta(nodes, edges)
            self.sent_nodes.update(n["uid"] for n in nodes)
            self.sent_edges.update(e["uid"] for e in edges)
            self.synced = digest
            self.available = True
        except Exception as exc:
            self._unavailable(exc)

    def _facts(self):
        result = []

        def add(kind, identity, value, module="", block=""):
            evidence = {"kind": kind, "source": value, "module": module, "block": block,
                        "revision": self.revision, "status": "accepted"}
            result.append({"uid": f"{self.run_id}:native:{kind}:{identity}:{fingerprint(evidence)}",
                           "identity": identity, **evidence})

        for module, contracts in self.current.get("contracts", {}).items():
            for bid, contract in contracts.items():
                add("contract", f"{module}:{bid}", contract, module, bid)
                for item in contract["behavioral"]:
                    add("obligation", f"{module}:{bid}:{item['id']}", item, module, bid)
        if event := self.current.get("revision_event"):
            add("revision", self.revision, event, event["module"], event["block"])
            add("previous", event["parent"], {"digest":event["parent"]}, event["module"])
        for requirement in self.current.get("requirements", []):
            add("requirement", requirement["id"], requirement)
        for fact in self.current.get("authority_facts", []):
            add("spec_fact", fact.get("id", fingerprint(fact)), fact, fact.get("module", ""))
        for module, context in self.current.get("contexts", {}).items():
            add("module_context", module, {
                "context_fingerprint": context.get("context_fingerprint", ""),
                "receipts": context.get("receipts", {}),
            }, module)
            for item in context.get("context_items", []):
                add("context_item", f"{module}:{item.get('id', fingerprint(item))}", item, module)
        for module, rules in self.current.get("temporal_rules", {}).items():
            for rule in rules:
                add("temporal_rule", f"{module}:{rule.get('id', fingerprint(rule))}", rule, module)
        for conflict in self.current.get("context_conflicts", []):
            add("context_conflict", conflict.get("identity", fingerprint(conflict)), conflict,
                conflict.get("module", ""))
        for unit in self.current.get("responsibilities", []):
            add("responsibility", unit["id"], unit)
        for edge in self.current.get("dependencies", []):
            add("responsibility_dependency", f"{edge['producer']}:{edge['consumer']}:{edge['signal']}", edge)
        if self.enhanced:
            for local, port in implementation.peer_rows(self.current.get("bound_protocols", []),
                                                         self.current.get("accepted_ports", {})):
                add("peer_port", fingerprint([local, port]), port, local)
            public = ({**self.current, "fragments": {}} if getattr(self, "implementation_evidence", False)
                      else self.current)
            for row in interface_evidence.interfaces(public, check=self.semantic):
                add("signal_contract", f"{row['producer']}:{row['consumer']}:{row['signal']}", row)
        for module in self.current.get("modules", []):
            add("module", module["name"], module, module["name"])
        for module, blocks in self.current.get("blocks", {}).items():
            for block in blocks:
                add("block", f"{module}:{block['id']}", block, module, block["id"])
        for module, fragments in self.current.get("fragments", {}).items():
            for block, fragment in fragments.items():
                add("fragment", f"{module}:{block}", fragment, module, block)
        for module, candidate in self.current.get("module_candidates", {}).items():
            add("module_candidate", module, candidate, module)
        for module, evidence in self.current.get("failure_evidence", {}).items():
            for item in evidence:
                add("failure_evidence", item.get("evidence_fingerprint", fingerprint(item)), item, module)
        for module, blocks in self.current.get("blocks", {}).items():
            signals = {s for block in blocks for s in block["reads"] + block["writes"]}
            if self.policy:
                for row in self.current.get("fragments", {}).get(module, {}).values():
                    signals.update(row["observed_reads"] + row["observed_writes"])
            for signal in sorted(signals):
                source = {"name": signal}
                if self.enhanced:
                    source["declaration"] = self.current.get("ports", {}).get(module, {}).get(signal, "unknown")
                add("signal", f"{module}:{signal}", source, module)
        return result

    @staticmethod
    def _relationships(facts):
        lookup = {(item["kind"], item["identity"]): item["uid"] for item in facts}
        edges = {}

        def edge(source, kind, identity):
            if target := lookup.get(identity):
                uid = f"{source}:{kind}:{target}"
                edges[uid] = {"uid": uid, "type": kind, "source_uid": source, "target_uid": target}

        for item in facts:
            value, uid, module = item["source"], item["uid"], item["module"]
            if item["kind"] == "peer_port":
                edge(uid, "BELONGS_TO", ("module", module))
                edge(uid, "DERIVED_FROM", ("signal", f"{value['module']}:{value['port']}"))
            elif item["kind"] == "contract":
                edge(uid, "OWNS", ("block", item["identity"]))
                for req in value["requirements"]:
                    edge(uid, "SUPPORTED_BY", ("requirement",req))
            elif item["kind"] == "obligation":
                edge(uid, "BELONGS_TO", ("contract", f"{module}:{item['block']}"))
            elif item["kind"] == "revision":
                edge(uid, "REVISED_FROM", ("previous",value["parent"]))
                edge(uid, "REVISES", ("contract", f"{module}:{item['block']}"))
            elif item["kind"] == "block":
                edge(uid, "BELONGS_TO", ("module", module))
                for req in value["requirement_refs"]:
                    edge(uid, "IMPLEMENTS", ("requirement", req))
                for unit in value["responsibility_ids"]:
                    edge(uid, "IMPLEMENTS", ("responsibility", unit))
                for dep in value["depends_on"]:
                    edge(uid, "DEPENDS_ON", ("block", f"{module}:{dep}"))
                for kind, field in (("PLANNED_READ", "reads"), ("PLANNED_DRIVE", "writes")):
                    for signal in value[field]:
                        edge(uid, kind, ("signal", f"{module}:{signal}"))
            elif item["kind"] == "fragment":
                edge(uid, "IMPLEMENTS", ("block", item["identity"]))
                for kind, field in (("READS", "observed_reads"), ("DRIVES", "observed_writes")):
                    for signal in value[field]:
                        edge(uid, kind, ("signal", f"{module}:{signal}"))
            elif item["kind"] == "module_candidate":
                edge(uid, "IMPLEMENTS", ("module", module))
            elif item["kind"] == "failure_evidence":
                edge(uid, "OBSERVED_IN", ("module", module))
            elif item["kind"] == "module_context":
                edge(uid, "CONTEXT_FOR", ("module", module))
            elif item["kind"] == "context_item":
                edge(uid, "BELONGS_TO", ("module_context", module))
            elif item["kind"] == "temporal_rule":
                edge(uid, "BELONGS_TO", ("module", module))
            elif item["kind"] == "context_conflict":
                edge(uid, "CONFLICTS_WITH", ("module", module))
            elif item["kind"] in ("responsibility_dependency", "signal_contract"):
                edge(uid, "PRODUCER", ("responsibility", value["producer"]))
                edge(uid, "CONSUMER", ("responsibility", value["consumer"]))
                if item["kind"] == "signal_contract":
                    for peer in value["neighbors"]:
                        edge(uid, "BELONGS_TO", ("module", peer["module"]))
            elif item["kind"] == "responsibility":
                for req in value["requirement_ids"]:
                    edge(uid, "IMPLEMENTS", ("requirement", req))
        return list(edges.values())

    def _permitted(self, stage, module, context):
        units = assigned(context) if self.enhanced else set()
        role = context.get("integration_role") if self.enhanced else None
        if self.enhanced and not units and module:
            units = {u for m in self.current.get("modules", []) if m["name"] == module
                     for u in m["responsibility_ids"]}
        permitted = [
            fact for fact in self._facts()
            if fact["kind"] != "peer_port" or (stage == "stage5" and any(
                p.get("binding", {}).get("net") == fact["source"]["signal"]
                and p["binding"]["parent"] == fact["source"]["parent"]
                for p in context.get("shared_protocols", [])))
            if not fact["module"] or fact["module"] == module
            if fact["kind"] != "signal_contract" or endpoints(fact["source"]) & units
            if not role or fact["kind"] not in {"signal_contract", "responsibility_dependency"}
            or crosses_child_boundary(role, fact["source"])
        ]
        if stage != "stage5":
            if self.enhanced and units:
                requirements = {r for f in permitted if f["kind"] == "responsibility" and f["identity"] in units
                                for r in f["source"]["requirement_ids"]}
                return [f for f in permitted
                        if (f["kind"] != "responsibility_dependency" or endpoints(f["source"]) & units)
                        and (f["kind"] != "responsibility" or f["identity"] in units)
                        and (f["kind"] != "requirement" or f["identity"] in requirements)]
            return permitted

        visible = {block["id"] for block in context.get("blocks", [])}
        # Fragment dispatches key dependencies by block ID. Whole-module
        # dispatches list external interfaces, which grant no block access.
        dependencies = context.get("dependencies", {})
        if isinstance(dependencies, dict):
            visible.update(dependencies)
        visible.update(block_id for item in context.get("obligations", []) for block_id in item.get("roles", {}))
        references = {ref for block in context.get("blocks", [])
                      for ref in block.get("contract", {}).get("source_refs", block.get("source_refs", []))}
        if self.enhanced:
            required = {r for b in context.get("blocks", []) for r in
                        b.get("contract", {}).get("block", b).get("requirement_refs", [])}
            signals = {s for f in permitted if f["kind"] in ("block", "fragment") and f["block"] in visible
                       for s in signal_names(f)}
            return [f for f in permitted
                    if (not f["block"] or f["block"] in visible)
                    and (f["kind"] != "signal" or f["source"]["name"] in signals)
                    and (f["module"] or f["kind"] == "signal_contract"
                         or (f["kind"] == "responsibility_dependency" and endpoints(f["source"]) & units)
                         or (f["kind"] == "responsibility" and f["identity"] in units)
                         or (f["kind"] == "requirement" and f["identity"] in required))]
        return [
            fact for fact in permitted
            if (not fact["block"] or fact["block"] in visible)
            and (fact["module"] or references.intersection(fact["source"].get("source_refs", [])))
        ]

    def _query_facts(self, candidates):
        if not candidates:
            return []
        if self.service is None:
            raise RuntimeError("Graph unavailable")
        limit = max(1, getattr(self.service, "max_query_rows", 100))
        ids = set()
        for offset in range(0, len(candidates), limit):
            page = candidates[offset:offset + limit]
            queried = self.service.query(
                "MATCH (n:NativePlanningFact {repo_uid:$repo_uid, run_id:$run_id, revision:$revision}) "
                "WHERE n.uid IN $ids RETURN n.uid AS uid",
                {"repo_uid": self.service.repo_uid, "run_id": self.run_id, "revision": self.revision,
                 "ids": [fact["uid"] for fact in page]}, limit=len(page))
            ids.update(row["uid"] for row in queried.get("rows", []))
        selected = [fact for fact in candidates if fact["uid"] in ids]
        if len(selected) != len(candidates):
            raise RuntimeError("Graph projection is incomplete")
        return selected

    def select_context(self, stage, module, context):
        if self.enhanced:
            return self.task_context(stage, module, context)["graph_context"]
        allowed = self._permitted(stage, module, context)
        # Keep the preloaded view compact; the MCP call can request a specific kind.
        ordered = sorted(allowed, key=lambda item: (not item["module"], item["kind"], item["uid"]))
        try:
            if self.policy and self.policy.deduplicate_context:
                present = {json.dumps(v, sort_keys=True) for k in ("requirements","responsibilities","dependencies")
                           for v in context.get(k, []) if isinstance(v,dict)}
                ordered = [f for f in ordered if json.dumps(f["source"],sort_keys=True) not in present
                           and (stage != "stage5" or f["kind"] not in {"contract","block","signal","obligation"})]
                ordered.sort(key=lambda f: f["kind"] not in {"revision","responsibility_dependency","fragment"})
            return self._query_facts(ordered[:8])
        except Exception as exc:
            self._unavailable(exc)
            return []

    def task_context(self, stage, module, context):
        if not self.enhanced:
            return {"graph_context": self.select_context(stage, module, context)}
        if not self.available:
            if self.mode == "required":
                raise PlanningEnvironmentError("Required planning knowledge graph unavailable")
            return {"graph_context": []}
        view = TaskView(self._permitted(stage, module, context), module, context, self.policy)
        inline = view.preload()
        try:
            self._query_facts(list({f["uid"]: f for f in inline + view.direct + view.interfaces + view.by_kind["peer_port"]}.values()))
        except Exception as exc:
            self._unavailable(exc)
            return {"graph_context": []}
        result = {"graph_context": inline}
        if peers := view.by_kind["peer_port"]:
            observed = [implementation.public_row(f["source"]) for f in peers if f["source"]["origin"] == "observed"]
            observed.sort(key=lambda r: (r["role"] != "producer", not r.get("layout"), not r["constants"]))
            result["neighbor_evidence"] = implementation.page(observed, min(8, self.policy.preload_limit))
        included = {f["uid"] for f in inline}
        existing = context.get("dependencies", [])
        included_sources = existing if isinstance(existing, list) else []
        result["graph_index"] = sorted(f["identity"] for f in view.direct
                                       if f["uid"] not in included and f["source"] not in included_sources)
        if self.semantic and view.interfaces:
            # Planning validates the entire boundary. Stage 5 can look up overflow via graph_index.
            result["signal_contracts"] = [f["source"] for f in view.interfaces
                                          if stage != "stage5" or f["identity"] not in result["graph_index"]]
        return result

    def session(self, stage, module, blocks, context):
        from contextlib import contextmanager
        import socketserver
        import tempfile
        import threading
        from uuid import uuid4

        owner = self
        permitted = self._permitted(stage, module, context)
        bound_only = stage == "stage5" and getattr(self, "implementation_evidence", False)
        view = TaskView(permitted, module, context, self.policy, bound_only=bound_only) if self.enhanced else None
        specs = tool_specs(self.policy) if view else []
        revision = self.revision
        cache = {}
        receipt = self.root / "receipts" / f"{context.get('dispatch_id') or uuid4().hex}.json"
        rows = []
        errors = []
        inline = context.get("graph_context", [])
        metadata = ({"revision": revision, "strategy": self.policy.strategy,
                     "graph_index": context.get("graph_index", []),
                     "signal_contract_count": len(context.get("signal_contracts", []))} if view else {})
        atomic_write_json(receipt, {"stage": stage, "module": module, "blocks": blocks, "queries": rows,
                                    "inline": inline, **metadata,
                                    "status": "available" if self.available else "unavailable"})

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                while line := self.rfile.readline(65537):
                    if len(line) > 65536:
                        return
                    try:
                        request = json.loads(line)
                        method = request["method"]
                        if "id" not in request:
                            continue
                    except (ValueError, KeyError, TypeError):
                        continue
                    if method == "initialize":
                        result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                                  "serverInfo": {"name": "rtl_kg", "version": "1"}}
                    elif method == "tools/list" and view:
                        result = {"tools": specs}
                    elif method == "tools/list":
                        result = {"tools": [{
                            "name": "planning_facts", "description": "Read facts in this RTL task scope.",
                            "inputSchema": {"type": "object", "properties": {"kind": {"type": "string"}},
                                            "additionalProperties": False},
                        }]}
                    elif method == "tools/call" and view:
                        params = request.get("params")
                        params = params if isinstance(params, dict) else {}
                        name = params.get("name")
                        args = params.get("arguments", {})
                        key = json.dumps([name, args], sort_keys=True)
                        cached = key in cache
                        try:
                            if revision != owner.revision or not owner.available:
                                raise RuntimeError("Inactive graph session")
                            if cached:
                                outcome = cache[key]
                            else:
                                outcome = view.query(name, args, owner._query_facts)
                                if len(cache) < 64 and outcome["status"] == "ok":
                                    cache[key] = outcome
                        except Exception as exc:
                            errors.append(exc)
                            outcome = {"status": "unavailable", "facts": [], "fallback": "Read frozen task inputs"}
                        rows.append({"tool": name, "arguments": args, "cached": cached, **outcome})
                        atomic_write_json(receipt, {"stage": stage, "module": module, "blocks": blocks,
                            "queries": rows, "inline": inline, **metadata,
                            "status": "unavailable" if errors else "available"})
                        result = {"content": [{"type": "text", "text": json.dumps(outcome, ensure_ascii=False)}],
                                  "isError": outcome["status"] in ("invalid_kind", "invalid_arguments", "unavailable")}
                    elif method == "tools/call" and request.get("params", {}).get("name") == "planning_facts":
                        args = request["params"].get("arguments", {})
                        candidates = [fact for fact in permitted if not args.get("kind") or fact["kind"] == args["kind"]][:30]
                        selected = []
                        try:
                            selected = owner._query_facts(candidates)
                            outcome = {"facts": selected}
                        except Exception as exc:
                            errors.append(exc)
                            outcome = {"status": "unavailable", "fallback": "Read frozen task inputs"}
                        rows.append({"kind": args.get("kind"), "facts": selected, "status": outcome.get("status", "ok")})
                        atomic_write_json(receipt, {"stage": stage, "module": module, "blocks": blocks, "queries": rows,
                                                    "inline": inline, "status": outcome.get("status", "available")})
                        result = {"content": [{"type": "text", "text": json.dumps(outcome, ensure_ascii=False)}]}
                    elif method == "ping":
                        result = {}
                    else:
                        self.wfile.write((json.dumps({"jsonrpc": "2.0", "id": request["id"], "error":
                                                     {"code": -32601, "message": "Method not found"}}) + "\n").encode())
                        continue
                    self.wfile.write((json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}) + "\n").encode())

        @contextmanager
        def serve():
            if owner.service is None:
                raise PlanningEnvironmentError("Knowledge graph bridge has no configured service")
            # Experiment TMPDIRs can exceed the Unix socket path limit.
            with tempfile.TemporaryDirectory(prefix="rtl-plan-kg-", dir="/tmp") as directory:
                address = Path(directory) / "mcp.sock"
                with socketserver.ThreadingUnixStreamServer(str(address), Handler) as server:
                    server.daemon_threads = True
                    worker = threading.Thread(target=server.serve_forever, daemon=True)
                    worker.start()
                    try:
                        yield address
                    finally:
                        server.shutdown()
                        worker.join()
            if errors:
                owner._unavailable(errors[0])

        return serve() if self.available else None
