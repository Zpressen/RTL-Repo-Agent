"""Run Codex with a private task workspace and import only declared files."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import threading
import time

from zerorepo.rtl_impl.codex_debug.provider import (
    API_KEY_ENV, model_catalog, provider_config, provider_environment,
)
from zerorepo.rtl_impl.codex_debug.provider_bridge import RECOVERY_ENV, isolated_codex
from zerorepo.rtl_impl.codex_debug.runner import CodexDebugRunner
from zerorepo.rtl_impl.planning_version import PlanningEnvironmentError

from .schemas.workflow import NativeResult, NativeTask, artifact_path
from .utils.artifact_store import atomic_write_json, atomic_write_text

SKILL_PATH = Path(".agents/skills/rtl-fragment-generation/SKILL.md")
PLANNING_SKILL_PATH = Path(".agents/skills/rtl-skeleton-planning/SKILL.md")
MODULE_SKILL_PATH = Path("zerorepo/rtl_impl/module_planner/skills/rtl-module-generation/SKILL.md")
MODULE_SKILL_WORKSPACE_PATH = Path(".agents/skills/rtl-module-generation/SKILL.md")
KG_SOCKET = "/run/zerorepo-planning.sock"
MAX_ARTIFACT_BYTES = 2 * 1024 * 1024


def import_outputs(root, paths):
    declared = {artifact_path(path).as_posix() for path in paths}
    output = root / "output"
    imported, diagnostics = {}, {}
    for relative in sorted(declared):
        path = root / relative
        try:
            if path.resolve() != path:
                raise ValueError("Path contains a filesystem alias")
            size = path.stat()
            if not stat.S_ISREG(size.st_mode) or not 0 < size.st_size <= MAX_ARTIFACT_BYTES or size.st_nlink != 1:
                raise ValueError("Expected a nonempty regular file with bounded size")
            imported[relative] = path.read_text(encoding="utf-8")
        except (OSError, ValueError) as exc:
            diagnostics[relative] = str(exc)
    for path in output.rglob("*"):
        if path.is_symlink() or (not path.is_dir() and path.relative_to(root).as_posix() not in declared):
            diagnostics.setdefault(path.relative_to(root).as_posix(), "Undeclared output")
    return imported, diagnostics


def _stop(process):
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def _events(path):
    session_id = None
    usage = {}
    failure = None
    for line in path.open(encoding="utf-8", errors="replace"):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "thread.started":
            session_id = event.get("thread_id")
        if event.get("type") == "turn.completed":
            usage = event.get("usage") or {}
            failure = None
        if event.get("type") == "turn.failed" and "max_output_tokens" in str(event.get("error")):
            failure = "Provider response reached max_output_tokens"
    return session_id, usage, failure


class CodexRuntime:
    def __init__(self, llm, binary="codex"):
        self.config = provider_config(llm)
        self.key = provider_environment(llm)[API_KEY_ENV]
        self.binary = binary
        self.cancelled = threading.Event()

    def invoke(self, task: NativeTask, attempt: Path, timeout: float, *, kg_session=None, workspace=None):
        # ``workspace`` is used by module-context turns.  Each turn keeps its
        # own attempt log and Codex home while reusing the same input/output
        # directory so the agent edits one persistent module candidate.
        work = Path(workspace) if workspace is not None else attempt / "work"
        (work / "input").mkdir(parents=True, exist_ok=True)
        (work / "output").mkdir(parents=True, exist_ok=True)
        planning = task.skill_name == "rtl-skeleton-planning"
        dispatched = task.skill_name in {"rtl-fragment-generation", "rtl-module-generation"}
        # Large specifications are materialized as read-on-demand files.  The
        # task JSON keeps only short excerpts and source IDs, preventing the
        # planning model from receiving a 90k-token blob when it only needs a
        # few sections.  Legacy callers without ``_source_files`` are unchanged.
        task_context = dict(task.context)
        source_files = task_context.pop("_source_files", None)
        if isinstance(source_files, dict):
            source_dir = work / "input" / "sources"
            source_dir.mkdir(parents=True, exist_ok=True)
            catalog = []
            for ref, content in sorted(source_files.items()):
                safe_ref = "".join(ch if ch.isalnum() or ch in "_.-" else "_" for ch in str(ref))
                relative = f"sources/{safe_ref}.md"
                atomic_write_text(work / "input" / relative, str(content))
                catalog.append({"ref": str(ref), "path": relative, "char_count": len(str(content))})
            atomic_write_json(work / "input" / "source_catalog.json", {
                "schema_version": "rtl_planning_source_catalog_v1",
                "sources": catalog,
                "lookup_instruction": "Open only the source section needed for the current decision.",
            })
            task_context["source_lookup"] = {
                "catalog": "input/source_catalog.json",
                "directory": "input/sources/",
            }
        atomic_write_json(work / "input" / ("dispatch.json" if dispatched else "task.json"), task_context)
        for name, content in task.headers.items():
            relative = artifact_path(name)
            if len(relative.parts) != 1:
                raise ValueError("Public header names must be basenames")
            atomic_write_text(work / "input/headers" / relative, content)
        images = []
        for name, source in task.images.items():
            target = work / "input" / artifact_path(name)
            shutil.copyfile(source, target)
            images.extend(["--image", str(target)])
        if task.skill:
            if planning:
                skill_path = PLANNING_SKILL_PATH
            elif task.skill_name == "rtl-module-generation":
                skill_path = MODULE_SKILL_WORKSPACE_PATH
            else:
                skill_path = SKILL_PATH
            atomic_write_text(work / skill_path, task.skill)
        writable = set()
        for name in task.outputs:
            path = artifact_path(name)
            if path.parts[0] != "output" or len(path.parts) < 2:
                raise ValueError("Invalid output path")
            destination = work / path.parent
            destination.mkdir(parents=True, exist_ok=True)
            writable.add(destination)

        home = attempt / "codex_home"
        home.mkdir(parents=True, exist_ok=True)
        configuration = {**self.config, "approval_policy": "never", "sandbox_mode": "danger-full-access"}
        catalog = model_catalog(configuration)
        if catalog:
            if images and "image" not in catalog["models"][0]["input_modalities"]:
                raise PlanningEnvironmentError("Selected Codex model does not support the required specification images")
            atomic_write_json(home / "models.json", catalog)
            configuration["model_catalog_json"] = str(home / "models.json")
        if kg_session is not None:
            from zerorepo.rtl_impl.codex_debug.local_bridge import CLIENT

            configuration["mcp_servers"] = {"rtl_kg": {
                "command": "/usr/bin/python3",
                "args": ["-I", "-c", CLIENT, KG_SOCKET],
                "startup_timeout_sec": 20,
                "tool_timeout_sec": 30,
            }}
        atomic_write_text(home / "config.toml", CodexDebugRunner._serialize_toml(configuration))
        provider = configuration["model_provider"]
        base_url = configuration["model_providers"][provider]["base_url"]
        command = [self.binary, "exec", "--json", "--skip-git-repo-check", "--cd", str(work), *images, "-"]
        environment = {"CODEX_HOME": str(home), "PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8"}
        from zerorepo.experiments.native_codex import ModelConnection

        connection = ModelConnection()
        stdout_path = attempt / "events.jsonl"
        reason = "exited"
        failure = None
        with ExitStack() as stack:
            if kg_session is not None:
                address = stack.enter_context(kg_session)
                mounts = [(address, KG_SOCKET)]
            else:
                mounts = []
            try:
                launched, env = stack.enter_context(isolated_codex(
                    command, provider=provider, base_url=base_url, model=configuration["model"],
                    api_key=self.key, offset=2, cwd=work, env=environment, read_only=[work],
                    writable=[home, *sorted(writable)], mounts=mounts,
                    observer=connection.observe_relay,
                    recovery_dir=os.environ.get(RECOVERY_ENV),
                ))
                with stdout_path.open("wb") as out, (attempt / "stderr.log").open("wb") as err:
                    process = subprocess.Popen(launched, cwd=work, env=env, stdin=subprocess.PIPE,
                                               stdout=out, stderr=err, start_new_session=True)
                    from zerorepo.experiments.common import process_identity
                    atomic_write_json(attempt / 'process.json', process_identity(process.pid))
                    started = time.monotonic()
                    deadline = started + timeout
                    delivered = {}
                    def track_delivery():
                        for output in task.outputs:
                            if output in delivered:
                                continue
                            try:
                                info = (work / output).lstat()
                            except OSError:
                                continue
                            if stat.S_ISREG(info.st_mode) and info.st_size:
                                delivered[output] = round(time.monotonic() - started, 3)
                                atomic_write_json(attempt / "delivery.json", delivered)
                    prompt = task.instruction.encode("utf-8")
                    try:
                        while True:
                            track_delivery()
                            remaining = deadline - time.monotonic()
                            _, failure = connection.snapshot()
                            if failure:
                                reason = "environment"
                                break
                            if self.cancelled.is_set() or remaining <= 0:
                                reason = "interrupted" if self.cancelled.is_set() else "timeout"
                                break
                            try:
                                process.communicate(prompt, timeout=min(remaining, 1))
                                break
                            except subprocess.TimeoutExpired:
                                prompt = None
                    except KeyboardInterrupt:
                        reason = "interrupted"
                    finally:
                        _stop(process)
                        track_delivery()
            except (OSError, RuntimeError) as exc:
                raise PlanningEnvironmentError(f"Native Codex launch failed: {exc}") from exc
        session_id, usage, turn_failure = _events(stdout_path)
        outputs, diagnostics = import_outputs(work, task.outputs)
        if turn_failure:
            diagnostics["turn_failure"] = turn_failure
        if reason != "interrupted" and (failure or process.returncode != 0):
            _, failure = connection.snapshot(exited_with_error=True)
            if failure:
                reason = "environment"
                diagnostics["runtime"] = f"Codex model connection failed: {failure['kind']} (HTTP {failure['http_status']})"
        return NativeResult(outputs=outputs, diagnostics=diagnostics, exit_code=process.returncode,
                            reason=reason, session_id=session_id, usage=usage,
                            connection_failure=failure if reason == "environment" else None)
