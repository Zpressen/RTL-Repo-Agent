"""Bounded joint RTL generation when local repository repairs are exhausted."""
import re

from zerorepo.rtl_impl.port_contracts import ansi_module_ports, interface_contract_errors

from .adaptive import read
from .agents.global_defines import ensure_header_prefix
from .schemas.workflow import NativeArchitecture, NativeTask
from .utils.compact_planning import fingerprint, order_graph
from .utils.compiler_check import check_compiler


def _context(runner, failure):
    root = runner.root
    decision = read(root / "plan/stage2/architecture.json", {})
    top = runner.task.required_top_module or read(root / "plan/stage1/target.json", {}).get("top_module")
    if not top or not re.fullmatch(r"[A-Za-z_][\w$]*", top):
        raise failure
    order = [top]
    if decision:
        architecture = NativeArchitecture.model_validate(decision["selected"])
        order = order_graph({m.name: m.children for m in architecture.modules})
        if order[-1] != top:
            raise failure
    gate = read(root / "plan/stage4/planning_gate_report.json", {})
    conflicts = [row for row in gate.get("interface_checks", []) if row["status"] == "conflict"]
    drafts = {}
    for name in order:
        skeleton = read(root / "plan/stage3/modules" / name / "skeleton.json", {})
        fragments = read(root / "generate/metadata/fragments" / f"{name}.json", {})
        drafts[name] = {
            "header": skeleton.get("header", ""),
            "declarations": skeleton.get("declarations", ""),
            "blocks": [{"id": b["id"], "goal": b["goal"],
                        "code": fragments.get(b["id"], {}).get("code") or b.get("instance_stub", "")}
                       for b in skeleton.get("blocks", [])],
        }
    return {"top": top, "sources": runner.references, "headers": list(runner.headers),
            "outputs": {m: f"output/{m}.v" for m in order}, "drafts": drafts,
            "architecture": decision.get("selected"), "conflicts": conflicts,
            "failure": str(failure), "stage": getattr(failure, "stage", "repository")}


def _check(runner, top, files):
    errors = []
    for name, code in files.items():
        clean = re.sub(r"//[^\n]*|/\*.*?\*/", "", code, flags=re.S)
        if re.findall(r"\bmodule\s+([\w$]+)", clean) != [name]:
            errors.append(f"Provide exactly one complete module named {name} in {name}.v")
    if errors:
        return errors, None
    if runner.ports:
        errors.extend(interface_contract_errors(ansi_module_ports(files[top]), runner.ports,
                                                label="Specification top interface"))
    if errors:
        return errors, None
    options = runner._compiler_options(files, "generate/metadata/compiler/repository_recovery")
    options["headers"] = []
    report = check_compiler(files[top], **options)
    return report["errors"], report


def _check_single(runner, name, code, context=None):
    normalized = ensure_header_prefix(code, runner.required_headers)
    clean = re.sub(r"//[^\n]*|/\*.*?\*/", "", normalized, flags=re.S)
    if re.findall(r"\bmodule\s+([\w$]+)", clean) != [name]:
        return [f"Provide exactly one complete module named {name} in {name}.v"], None, normalized
    interfaces = {name: normalized}
    for child_name, draft in (context or {}).get("drafts", {}).items():
        if child_name == name or not isinstance(draft, dict):
            continue
        header = draft.get("header", "")
        if header:
            interfaces[child_name] = header + "\nendmodule\n"
    options = runner._compiler_options(interfaces,
                                       f"generate/metadata/compiler/repository_recovery/{name}")
    options["headers"] = []
    report = check_compiler(normalized, **options)
    return list(report.get("errors", [])), report, normalized


def recover(runner, failure):
    from .workflow import ContractBlocked, raise_environment_error

    context = _context(runner, failure)
    top = context["top"]
    paths = context["outputs"]
    previous = {}
    outcomes = []
    errors = []

    # A repository-sized response is fragile because one max-output failure
    # discards progress for every module.  Recover in dependency order with one
    # declared output per Codex turn.  The persistent ``previous`` map makes a
    # retry repair the same module instead of restarting the whole repository.
    for name, output_path in paths.items():
        key = f"repository_recovery/{top}/{name}"
        module_context = {
            **context,
            "module": name,
            "outputs": {name: output_path},
            "drafts": {name: context.get("drafts", {}).get(name, {})},
            "previous_candidate": previous.get(name, ""),
            "diagnostics": [],
        }
        digest = fingerprint(module_context)
        prior = sorted(runner._past_results(key, digest), key=lambda entry: entry[0])
        module_errors = []
        module_code = previous.get(name, "")
        if module_code:
            module_errors, _, module_code = _check_single(runner, name, module_code, context)
            if not module_errors:
                previous[name] = module_code
                continue
            module_context["previous_candidate"] = {paths[item]: code for item, code in previous.items()}
            module_context["diagnostics"] = module_errors[-8:]
        while prior or runner._remaining(key) > 0:
            replaying = bool(prior)
            if replaying:
                _, result, attempt = prior.pop(0)
            else:
                if not isinstance(module_context.get("previous_candidate"), dict):
                    module_context["previous_candidate"] = module_code
                module_context["diagnostics"] = module_errors[-8:]
                task = NativeTask(
                    task_id=key, operation="repository_recovery", headers=runner.headers,
                    outputs=(output_path,), context=module_context,
                    instruction=(
                        f"Read input/task.json and implement only the complete module `{name}`. "
                        f"Write exactly one synthesizable module to {output_path} immediately. "
                        "Preserve its frozen public header and module name. Use the supplied specification "
                        "and draft as guidance, repair the existing candidate when present, and keep the "
                        "response brief. Do not write other modules, fragments, stubs, markdown or a testbench. "
                        "If diagnostics are present, fix them in this module before finishing."))
                result, attempt = runner._execute(
                    task, runner._reserve(task, [key], input_fingerprint=digest))
            if not replaying and result.reason == "interrupted":
                raise KeyboardInterrupt
            if not replaying and result.reason == "environment" and not result.outputs:
                raise_environment_error(result)
            if output_path in result.outputs:
                module_code = result.outputs[output_path]
            # A test adapter or a legacy recovery attempt may deliver another
            # declared repository file in the same response.  Preserve it so a
            # later assembly repair can reuse the progress, while real Codex
            # turns remain limited to one declared output.
            for returned_path, returned_code in result.outputs.items():
                for returned_name, declared_path in paths.items():
                    if returned_path == declared_path:
                        previous[returned_name] = returned_code
            module_errors = []
            if not module_code:
                module_errors.append(f"Missing {output_path}")
            else:
                module_errors, _, module_code = _check_single(runner, name, module_code, context)
            cause = result.diagnostics.get("turn_failure") or f"{result.reason} (exit {result.exit_code})"
            outcome = f"{name}: {cause}, {len(result.outputs)}/1 file delivered"
            outcomes.append(outcome)
            runner._save(attempt.relative_to(runner.root) / "gate.json", {
                "module": name, "issues": module_errors, "runtime_outcome": outcome,
            })
            if not module_errors:
                break
        if module_errors:
            errors.extend(module_errors)
            break
        previous[name] = module_code

    if errors or len(previous) != len(paths):
        missing = [f"Missing {path}" for name, path in paths.items() if name not in previous]
        summary = "; ".join(outcomes) if outcomes else "no recovery budget available"
        raise ContractBlocked(f"{failure}. Repository recovery exhausted ({summary}): "
                              + "; ".join([*errors, *missing])) from failure

    files = dict(previous)
    errors, report = _check(runner, top, files)
    if errors and top in paths:
        # A cross-module binding error belongs to the integration parent.  Give
        # Codex one focused repair turn with the complete candidate map instead
        # of reopening a repository-sized generation request.
        repair_key = f"repository_recovery/{top}/assembly_repair"
        repair_context = {
            **context, "module": top, "outputs": {top: paths[top]},
            "previous_candidate": {paths[name]: code for name, code in files.items()},
            "diagnostics": errors,
        }
        repair_digest = fingerprint(repair_context)
        prior = sorted(runner._past_results(repair_key, repair_digest), key=lambda entry: entry[0])
        while prior or runner._remaining(repair_key) > 0:
            replaying = bool(prior)
            if replaying:
                _, result, attempt = prior.pop(0)
            else:
                task = NativeTask(
                    task_id=repair_key, operation="repository_recovery", headers=runner.headers,
                    outputs=(paths[top],), context=repair_context,
                    instruction=(
                        f"Repair only the integration module `{top}` using the complete candidates in "
                        "previous_candidate. Preserve its frozen public interface, fix every reported child "
                        f"binding, and write exactly one complete module to {paths[top]}. Keep the response brief."))
                result, attempt = runner._execute(
                    task, runner._reserve(task, [repair_key], input_fingerprint=repair_digest))
            if paths[top] in result.outputs:
                files[top] = ensure_header_prefix(result.outputs[paths[top]], runner.required_headers)
            errors, report = _check(runner, top, files)
            outcome = f"{top}: assembly repair, {len(result.outputs)}/1 file delivered"
            outcomes.append(outcome)
            runner._save(attempt.relative_to(runner.root) / "gate.json", {
                "module": top, "issues": errors, "runtime_outcome": outcome,
            })
            if not errors:
                break
    if errors:
        summary = "; ".join(outcomes)
        raise ContractBlocked(f"{failure}. Repository recovery produced modules but assembly failed "
                              f"({summary}): " + "; ".join(errors)) from failure
    details = {"stage": context["stage"], "issues": [context["failure"]],
               "source": "repository_recovery", "input": fingerprint(context),
               "conflicts": context["conflicts"]}
    plan = {"module_order": list(files), "boundary": {"top_module": top},
            "planning_fallback": details, "rtl_fingerprint": fingerprint(files)}
    revision = fingerprint(plan)
    path = f"plan/revisions/{revision}/plan.json"
    runner._save(path, plan)
    runner._save("plan/stage4/planning_gate_report.json", {
        "status": "degraded", "plan_revision": revision, "plan_fingerprint": revision,
        "plan_path": path, "planning_fallback": details})
    runner._save("generate/metadata/assembly_report.json", {
        "compiler": report, "planning_fallback": details})
    return runner._publish_handoff(revision, files, {}, [], details["issues"], {})
