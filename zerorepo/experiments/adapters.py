"""Native CLI adapters. Credentials are supplied only through child environments."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil

import yaml

from .common import ROOT, SCRIPT, digest, protect_config
from .config import agent_options, binary, claude_base_url, module_config, python_binary
from .verification import write_launcher
from .repair_budget import MODULE_REPAIR_LIMIT


def prompt_for(state: dict, *, native_repair: bool = False) -> str:
    attempt = Path(state["directory"])
    input_dir = attempt / "input"
    workspace = attempt / "workspace"
    spec = input_dir / "rtl_dataset" / state["task"] / state["spec_name"]
    native_codex = native_repair or state['agent'] == 'codex'
    verifier = ['/usr/bin/python3' if native_codex else state['python'], str(input_dir / 'verify.py')]
    command = shlex.join([*verifier, str(workspace / 'rtl')])
    if native_repair:
        wave = shlex.join([*verifier, 'wave'])
        return f"""修复 `{workspace / 'rtl'}` 里的现有系统 RTL。以 `{spec}`、`{input_dir / 'ours_plan'}` 和 `{input_dir / 'initial_evaluation.json'}` 为依据。
先阅读初验失败信息和相关 RTL。如果初验编译失败，优先修复使设计无法进入仿真的错误。保持固定顶层接口及公开头文件内容原样。
围绕当前失败完成一组相关修改，然后用以下命令验证：
{command}
根据验证结果决定下一组修改。需要波形时执行 `{wave} --check-dir <验证返回的工件目录> --mode first-divergence`，或用 `signals`、`probe` 进一步定位。
最多验证 {state['repair_budget_limit']} 份不同的修订。同一份 RTL 的重复提交复用验证结果。按规格修复，禁止针对固定测试输入、周期或随机种子硬编码。将交付保存在原 RTL 目录并报告验证结果。"""
    if state.get("ablation_group") == "ours_p_codex_gr":
        return f"""阅读 `{spec}` 和 `{input_dir / 'ours_plan'}` 中的冻结规划，实现系统 DUT `{state['top_module']}`。
按 `stage4/module_plans.json` 和各模块骨架生成完整的多文件 Verilog。将文件平铺写入 `{workspace / 'rtl'}`，顶层文件名使用 `{state['top_module']}.v`。使用公开的 `fixed_headers`，保持这些头文件内容原样。
本会话只负责生成首版 RTL，可使用本地语法检查。框架会在你退出后执行系统验证，并另启修复会话。直接生成文件并汇报交付。"""
    if state.get("benchmark") == "chipverilog":
        return f"""阅读 `{spec}` 和同目录的 `task_context.json`，实现 ChipVerilog 任务 `{state['top_module']}`。
使用 task_context 中冻结的 public_contract、active_preprocessed target_interface 和 fixed_headers。固定头文件内容必须原样保留，宏和条件端口按 active_macros 处理。只根据这些公开输入推导接口、位宽、时序、复位和功能语义。将完整 Verilog 实现写入 `{workspace / 'rtl'}`，目标模块名必须是 `{state['top_module']}`。可以生成目标模块所需的 helper，但不要生成 testbench、脚本或参考实现。

本阶段只负责规划和生成，完成后直接退出并报告交付文件。框架会在退出后执行编译、固定接口门禁以及一次 ChipVerilog 官方等价或仿真验证。验证结束后直接记录结果，不启动 RTL 修复轮次。不要读取官方 RTL、Des、Result、历史实验或其他目录，不要修改输入和验证入口，不要根据固定测试输入硬编码。"""
    if state.get("task_level") == "module":
        if state.get("native_method") == "adaptive_v2":
            return f"""根据 `{spec}` 与同目录的 task_context.json 实现 RealBench 模块 `{state['top_module']}`。
使用 adaptive_v2，保留目标模块名、参数、端口、固定头文件和 external_modules 接口。只生成目标模块。
框架对组装快照运行 RealBench 初验，根据公开诊断和波形最多进行 {state['max_repair_rounds']} 轮修复，再独立终验。
禁止读取参考实现和私有验证资源，禁止针对测试输入或周期硬编码。"""
        wave = shlex.join([*verifier, 'wave'] if native_codex else [state['python'], str(SCRIPT), 'wave'])
        return f"""阅读 `{spec}` 和同目录的 `task_context.json`，从零实现 RealBench 模块 `{state['top_module']}`。直接执行任务，不进入 Plan 模式等待确认。

固定目标模块名、端口、参数和时序语义；只生成目标及必要的私有 helper。验证环境提供的 external_modules 不得重新生成或覆盖。交付使用 Verilog（不使用 SystemVerilog 专属语法），RTL/头文件全部放在 `{workspace / 'rtl'}`。宏头文件和依赖接口在公开输入中，允许复制未修改的宏头文件。

只使用 `{input_dir}`、`{workspace}` 和本次验证发布的日志、结果、波形。禁止读取官方 RTL、oracle/build、历史实验或其他实现。禁止联网搜索、下载或克隆源码，包括公开仓库、镜像、压缩包及搜索 API。不得通过 curl、wget、git、脚本、插件或其他 Agent 获取外部代码。原输入和验证入口不得修改，testbench 不放入交付目录。

分析接口、数据与控制流程后编码，然后运行统一验证入口：
{command}
根据编译错误、mismatch、首次失败和波形定位根因，最多进行 {MODULE_REPAIR_LIMIT} 轮修复。修复必须符合 spec，禁止针对固定测试输入、周期或随机种子硬编码。
框架强制限制为首次提交加 {MODULE_REPAIR_LIMIT} 次修订。未修改 RTL 的重复验证复用结果，不占修订次数；达到上限后框架停止 Agent，并对最后获准版本独立复验。不要绕过统一验证入口。

验证打印本轮工件目录。波形工具（时间使用 VCD ticks，先检查 timescale）：
{wave} --check-dir <本轮工件目录> --mode signals
{wave} --check-dir <本轮工件目录> --mode probe --signals <完整信号路径...> --time-range <起点> <终点>
{wave} --check-dir <本轮工件目录> --mode first-divergence

持续将设计、生成文件、修复依据与验证结果写入 `{attempt / 'process.md'}`。最后报告修复轮数及有证据的验证结果。
"""
    boundary = ""
    if state.get("ablation_group") == "codex_full":
        boundary = (f"DUT 顶层是 `{state['top_module']}`。如有 `fixed_headers`，使用并保持其内容原样。"
                    "将 RTL 文件平铺交付。通过统一验证入口提交首个完整候选，然后根据反馈修复。"
                    "框架最多接收首版加 30 份不同的修订，同一份 RTL 的重复验证复用已有结果。"
                    "达到上限时，框架冻结最后获准的 RTL 并执行独立终验。\n\n")
    return f"""阅读 `{spec}`，根据 Spec 从零完成这个系统级、多模块 RTL 任务。直接执行任务，不要进入 Plan 模式等待确认。

{boundary}允许读取的任务资料仅限 `{input_dir}` 和你本次的工作目录 `{workspace}`，以及验证入口提供的本次日志、结果和波形。禁止读取其他目录的代码、历史实验结果、其他 Agent 的输出或官方 Golden RTL；不得搜索互联网或使用已有实现。允许执行提供的验证入口和系统工具链，但不得查阅验证构建目录中的参考实现或由其生成的 C++ 代码。

先分析 Spec，记录顶层和子模块划分、接口、数据流、控制逻辑和关键位宽，再开始编码。按功能拆分为多个 `.v` 文件，必须使用 Verilog，不使用 SystemVerilog 专属语法。所有交付 RTL 和头文件写入 `{workspace / 'rtl'}`；不要将 testbench 或参考实现放入交付目录。输入和验证入口不得修改。

实现后执行以下系统顶层验证命令（已配置工具链，无需 conda activate）：
{command}
使用这个入口，避免直接运行原脚本导致相对资源路径失效。验证入口负责执行原始任务脚本，输出日志和波形路径。若失败，最多进行 30 轮修复。每轮根据编译日志、Testbench mismatch、首次失败周期及其前后波形定位根因，再修改和验证，避免盲目 patch。

波形和测试反馈只能用于定位实现错误，禁止针对固定输入、固定 cycle、固定随机种子或公开测试轨迹硬编码。所有修复都应能由 Spec 的功能语义解释。目标是完成模块化 Verilog 并通过系统级验证。

持续将规划、生成、每轮修复依据、验证命令和结果写入 `{attempt / 'process.md'}`；最终简要汇报模块划分、生成文件、修复轮数及验证结果。没有验证证据时不得声称通过。
"""


def clean_environment() -> dict[str, str]:
    # Prevent ambient model/debug overrides and auto-discovered CLI integrations
    # from changing the shared YAML experiment. Preserve the worker's secrets.
    prefixes = ("OPENAI_", "ANTHROPIC_", "CLAUDE_", "CLAUDECODE", "CODEX_", "ZEROREPO_", "DEEPSEEK_")
    return {key: value for key, value in os.environ.items() if not key.startswith(prefixes)}


def prepare(state: dict, config: dict, *, dry_run: bool = False, repair: bool = False,
            native_repair: bool = False) -> dict:
    from zerorepo.rpg_gen.base.llm_client.providers import PROVIDER_DEEPSEEK, infer_provider

    attempt = Path(state["directory"])
    runtime, workspace, inputs = (attempt / name for name in ("runtime", "workspace", "input"))
    llm = config["llm"]
    agent = "codex" if native_repair else "zerorepo" if repair else state["agent"]
    group = state.get("ablation_group")
    generation_only = group == "ours_p_codex_gr" and agent == "codex" and not native_repair
    options = agent_options(config, agent)
    python = python_binary(config)
    env = clean_environment()
    env.update({"PYTHONUNBUFFERED": "1", "PYTHONPATH": str(ROOT),
                "TMPDIR": str(runtime / "tmp"), "XDG_CACHE_HOME": str(runtime / "cache"),
                "ZEROREPO_RTL_KG_PARTITION": "experiment_" + digest([state["batch_id"], state["run_id"], state["attempt"]])[:32]})
    if not dry_run:
        (runtime / "tmp").mkdir(exist_ok=True)
    env["PATH"] = state.get("toolchain_bin", "") + os.pathsep + os.environ.get("PATH", "")
    frozen, credentials = protect_config(config)
    env.update(credentials)
    # Standard names are available to custom adapters, never expanded in argv.
    env.update({"RTL_EXPERIMENT_MODEL": llm["model"], "RTL_EXPERIMENT_API_KEY": llm.get("api_key") or "",
                "RTL_EXPERIMENT_BASE_URL": llm.get("base_url") or ""})
    history = attempt / "verification/history"
    descriptor = Path(state["task_descriptor"])
    system_evidence = bool(group) or (state.get("planner_runtime") == "codex" and state.get("rtl_flow") == "repo"
                                      and config.get("rtl_debug", {}).get("enabled") is True)
    private_evidence = agent == "zerorepo" and (state.get("benchmark") == "realbench" or
                                                  (system_evidence and state.get("benchmark") != "chipverilog"))
    if not dry_run and not generation_only:
        if agent == 'codex':
            from .native_codex import VERIFY_CLIENT
            inputs.mkdir(parents=True, exist_ok=True)
            history.mkdir(parents=True, exist_ok=True)
            (inputs / 'verify.py').write_text(VERIFY_CLIENT, encoding='utf-8')
        else:
            write_launcher(inputs / "verify.py", descriptor, python, SCRIPT, history, private_evidence=private_evidence,
                           system_ablation=system_evidence)
    prompt = prompt_for(state, native_repair=native_repair)
    if not dry_run and not repair:
        (attempt / ("repair_prompt.txt" if native_repair else "prompt.txt")).write_text(prompt, encoding="utf-8")
    ignored = []
    command = []
    stdin = None
    if agent == "zerorepo":
        if group or state.get('benchmark') == 'realbench' or frozen.get('rtl_debug', {}).get('backend') == 'codex':
            from zerorepo.rtl_impl.reference_isolation import ENVIRONMENT_FLAG, POLICY
            env[ENVIRONMENT_FLAG] = POLICY
        if replay := state.get("debug_replay"):
            from .common import atomic_json
            replay_path = runtime / "debug_replay.json"
            if not dry_run:
                atomic_json(replay_path, replay)
            env["ZEROREPO_DEBUG_REPLAY"] = str(replay_path)
        proxy = runtime / "oracle/system_task" / state["task"] / "verify_test"
        if not dry_run:
            shutil.copytree(inputs / "rtl_dataset" / state["task"] / "verify_test", proxy,
                            dirs_exist_ok=bool(state.get("continued_at")))
            write_launcher(proxy / state["verifier_name"], descriptor, python, SCRIPT, history,
                           private_evidence=private_evidence, system_ablation=system_evidence)
            if group:
                from .ablation import install_headers
                from zerorepo.rtl_impl.reference_isolation import COMPILER_HEADERS_ENV

                fixed_headers = install_headers(workspace, inputs / "rtl_dataset" / state["task"] / "fixed_headers")
                if fixed_headers:
                    env[COMPILER_HEADERS_ENV] = json.dumps(fixed_headers)
            elif state.get("planner_runtime") == "codex" and state.get("rtl_flow") == "repo" and state.get("benchmark") == "rtl_dataset":
                from hashlib import sha256
                from .ablation import install_headers
                from zerorepo.rtl_impl.reference_isolation import COMPILER_HEADERS_ENV

                desc = json.loads(descriptor.read_text())
                staged = runtime / "public_system_headers"
                for name, digest_expected in desc.get("fixed_headers", {}).items():
                    if Path(name).name != name:
                        raise ValueError("Canonical header must be a basename")
                    data = (Path(desc["reference_dir"]) / name).read_bytes()
                    if sha256(data).hexdigest() != digest_expected:
                        raise ValueError(f"Canonical header changed: {name}")
                    staged.mkdir(exist_ok=True)
                    (staged / name).write_bytes(data)
                fixed_headers = install_headers(workspace, staged)
                if fixed_headers:
                    env[COMPILER_HEADERS_ENV] = json.dumps(fixed_headers)
            elif state.get("benchmark") == "chipverilog" and state.get("rtl_flow") == "module":
                from .ablation import install_headers
                from zerorepo.rtl_impl.reference_isolation import COMPILER_HEADERS_ENV

                public = inputs / "rtl_dataset" / state["task"]
                fixed_headers = install_headers(workspace, public / "fixed_headers")
                if fixed_headers:
                    env[COMPILER_HEADERS_ENV] = json.dumps(fixed_headers)
            if state.get("task_level") == "module" and state.get("benchmark") == "realbench":
                public = inputs / "rtl_dataset" / state["task"]
                desc = json.loads(descriptor.read_text())
                shutil.copy2(Path(desc["oracle_snapshot"]) / (state["task"] + "_testbench.sv"), proxy / (state["task"] + "_testbench.sv"))
                # Existing Stage5/6 header lookup sees only public macro headers.
                for target in (workspace / "generate/rtl", proxy,
                               runtime / "oracle/e203_hbirdv2" / state["task"] / "verification"):
                    target.mkdir(parents=True, exist_ok=True)
                    for source in public.glob("*.v*"):
                        shutil.copy2(source, target / source.name)
                from zerorepo.rtl_impl.module_planner.agents.global_defines import write_global_defines_manifest
                headers = list(public.glob("*.v*"))
                included = {name for source in headers for name in __import__('re').findall(r'`include\s+"([^"]+)"', source.read_text())}
                write_global_defines_manifest(workspace_root=workspace, output_root=workspace, entries=[
                    {"name": source.name, "module": source.stem, "source": str(source),
                     "workspace_path": str(workspace / "generate/rtl" / source.name),
                     "mode": "frozen_module_header", "must_include": source.name not in included}
                    for source in headers])
        if state.get("rtl_flow") == "module":
            if state.get("native_method") == "adaptive_v2":
                frozen = module_config(frozen)
            else:
                # Pin the original runtime for pre-v2 batches, including unstarted attempts.
                planner = frozen.setdefault("rtl_module_planner", {})
                planner.setdefault("runtime", state.get("planner_runtime", "legacy"))
                planner.setdefault("method", "native_v1")
        elif method := state.get("native_method"):
            frozen["rtl_module_planner"].update(method=method, independent_probes=True)
            frozen["rtl_debug"]["max_trials"] = 30
        frozen.setdefault("rtl_debug", {}).update({"oracle_root": str(runtime / "oracle"),
            "toolchain_bin": state.get("toolchain_bin", ""), "codex_use_llm_config": True,
            "codex_model": "", "codex_profile": ""})
        if group:
            from .ablation import debug_backend

            env["ZEROREPO_RTL_ABLATION"] = "repo"
            debug = frozen["rtl_debug"]
            debug.update(enabled=True, backend=debug_backend(group, config), codex_multi_agent=False)
            debug.setdefault("codex_bin", binary(config, "codex"))
        if state.get("task_level") == "module" and state.get("native_method") == "adaptive_v2":
            frozen["rtl_debug"]["max_trials"] = state.get("max_repair_rounds", frozen["rtl_debug"]["max_trials"])
        elif state.get("task_level") == "module":
            frozen["rtl_debug"]["max_trials"] = min(
                MODULE_REPAIR_LIMIT, int(frozen["rtl_debug"].get("max_trials", MODULE_REPAIR_LIMIT)))
        env.update({"ZEROREPO_CODEX_USE_LLM_CONFIG": "true", "ZEROREPO_CODEX_MODEL": "",
                    "ZEROREPO_CODEX_PROFILE": "", "CODEX_HOME": str(runtime / "codex_home")})
        command = [python, str(ROOT / "main.py"), "--config", str(runtime / "config.yaml"),
                   "--phase", "rtl_planner", "--rtl-spec", state.get("resume_spec_path") or str(inputs / "rtl_dataset" / state["task"] / state["spec_name"]),
                   "--repo", str(workspace), "--checkpoint", str(workspace / "plan/state/kg"),
                   "--rtl-output-dir", str(workspace)]
        if state.get("planner_runtime") == "codex":
            env[ENVIRONMENT_FLAG] = POLICY
            command.append("--generate")
            if state.get("top_module") and state.get("task_level") != "module":
                command.extend(["--rtl-top-module", state["top_module"]])
        if group and state.get("top_module"):
            command.extend(["--rtl-top-module", state["top_module"]])
        if state.get("resume_from") or state.get("in_place_resume"):
            command.append("--resume")
        # The native planner needs the frozen verifier/reference descriptor for
        # both module and repository flows.  Repository tops also receive a
        # Stage 0 verification-interface manifest and active-macro probe.
        env["ZEROREPO_RTL_MODULE_DESCRIPTOR"] = str(descriptor)
        if state.get("task_level") == "module" and state.get("benchmark") in {"realbench", "chipverilog"}:
            command.extend(["--rtl-task-context", str(inputs / "rtl_dataset" / state["task"] / "task_context.json")])
        if state.get("rtl_flow") == "module":
            command.extend(["--rtl-flow", "module"])
    elif agent == "codex":
        from zerorepo.rtl_impl.reference_isolation import ENVIRONMENT_FLAG, POLICY
        from zerorepo.rtl_impl.codex_debug.provider import model_catalog, provider_config
        from zerorepo.rtl_impl.codex_debug.provider_bridge import BASE_URL
        from zerorepo.rtl_impl.codex_debug.runner import CodexDebugRunner, TASK_SOURCE_POLICY
        from zerorepo.rtl_impl.debug_agent.config import OpenAIConfig
        shared = OpenAIConfig(model=llm["model"], api_key=llm.get("api_key"), base_url=llm.get("base_url"),
                              reasoning_effort=llm.get("extra", {}).get("reasoning_effort"))
        settings = provider_config(shared)
        # An entirely new home has no auth/session/MCP/skills/plugin history.
        home = runtime / ("codex_native_repair_home" if native_repair else "codex_home")
        if not dry_run:
            home.mkdir(mode=0o700, exist_ok=bool(state.get("continued_at")))
        settings.update({"approval_policy": "never", "sandbox_mode": "workspace-write",
                         "sandbox_workspace_write": {"network_access": False},
                         "project_doc_max_bytes": 0,
                         "features": {"multi_agent": False, "plugins": False, "apps": False}})
        skill_roots = {parent / ".agents/skills" for parent in (workspace, *workspace.parents)}
        skill_roots.update({Path.home() / ".agents/skills", Path("/etc/codex/skills")})
        settings["skills"] = {"bundled": {"enabled": False}, "config": [
            {"path": str(path.resolve()), "enabled": False}
            for path in sorted({p for root in skill_roots for p in root.rglob("SKILL.md")})]}
        catalog = model_catalog(settings)
        if catalog:
            if not dry_run:
                (home / "models.json").write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
            settings["model_catalog_json"] = str(home / "models.json")
        # Resolve provider-specific model metadata before substituting the local relay.
        settings["model_providers"][settings["model_provider"]]["base_url"] = BASE_URL
        # --ignore-user-config still reads -c overrides, so provide the full
        # managed config explicitly instead of allowing a user's global file.
        if not dry_run:
            (home / "config.toml").write_text(CodexDebugRunner._serialize_toml(settings), encoding="utf-8")
        env.update({"CODEX_HOME": str(home), ENVIRONMENT_FLAG: POLICY})
        executable = state.get("agent_binary") if state["agent"] == agent else None
        final_message = "repair_final_message.txt" if native_repair else "final_message.txt"
        command = [executable or binary(config, agent), "exec", "--json", "--ignore-user-config", "--ignore-rules",
                   "--skip-git-repo-check", "--sandbox", "workspace-write", "--cd", str(workspace),
                   "--add-dir", str(attempt), "--output-last-message", str(attempt / "logs" / final_message)]
        def flatten(data, prefix=""):
            for name, item in data.items():
                key = prefix + "." + name if prefix else name
                if isinstance(item, dict):
                    yield from flatten(item, key)
                else:
                    value = CodexDebugRunner._serialize_toml({"value": item}).split(" = ", 1)[1].strip()
                    yield key + "=" + value
        for assignment in flatten(settings):
            command.extend(["-c", assignment])
        if state.get("in_place_resume") and state.get("resume_phase") != "final_verification" and (
                not generation_only or state.get("ablation_phase") == "codex_generation"):
            session = state.get("continuation_session_id")
            if not session:
                raise ValueError("Codex continuation requires this attempt's persisted session ID")
            # Parent exec options retain sandbox/workspace settings. Resume's
            # own parser accepts the explicit thread and follow-up via stdin.
            command.extend(["resume", session])
            prompt = ("继续按冻结规划完成首版 RTL，系统验证将由框架在本会话结束后执行。" if generation_only else
                      "继续被中断的原任务，保留现有代码与验证记录，并沿用剩余修复预算。先确认上次工具操作的完成状态，再从中断处继续。不要重新开始任务。")
            if state.get("output_limit_resume"):
                prompt += " 上一轮达到单次输出上限。请把交付拆成短小的逐文件工具操作，每次写完保存，再继续下一部分。"
        command.append("-")
        stdin = prompt + '\n\n' + TASK_SOURCE_POLICY
        ignored = ["temperature", "top_p", "max_tokens", "stop", "stream", "stream_include_usage"]
    elif agent == "claude_code":
        home = runtime / "claude_home"
        if not dry_run:
            home.mkdir(mode=0o700, exist_ok=bool(state.get("continued_at")))
        env.update({"CLAUDE_CONFIG_DIR": str(home), "ANTHROPIC_BASE_URL": claude_base_url(config),
                    "ANTHROPIC_API_KEY": llm.get("api_key") or "", "ANTHROPIC_AUTH_TOKEN": llm.get("api_key") or "",
                    "ANTHROPIC_MODEL": llm["model"], "CLAUDE_CODE_SUBAGENT_MODEL": llm["model"],
                    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
                    "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(llm["max_tokens"])})
        for alias in ("OPUS", "SONNET", "HAIKU"):
            env["ANTHROPIC_DEFAULT_" + alias + "_MODEL"] = llm["model"]
        if llm.get("extra", {}).get("reasoning_effort"):
            env["CLAUDE_CODE_EFFORT_LEVEL"] = llm["extra"]["reasoning_effort"]
        command = [state.get("agent_binary") or binary(config, agent), "--bare", "-p", "--model", llm["model"],
                   "--output-format", "stream-json", "--verbose", "--include-partial-messages",
                   "--permission-mode", "acceptEdits", "--add-dir", str(attempt),
                   "--allowedTools", "Read", "Edit", "Write", "Bash", "Glob", "Grep"]
        stdin = prompt
        if state.get("in_place_resume") and state.get("resume_phase") != "final_verification":
            command.extend(["--resume", state["continuation_session_id"]])
            stdin = "继续被中断的原任务，沿用现有工作目录、验证记录和剩余预算。"
        ignored = ["temperature", "top_p", "stop", "stream", "stream_include_usage"]
    else:
        values = {"python": python, "model": llm["model"], "base_url": llm.get("base_url") or "",
                  "workspace": str(workspace), "rtl_dir": str(workspace / "rtl"),
                  "input_dir": str(inputs), "spec": str(inputs / "rtl_dataset" / state["task"] / state["spec_name"]),
                  "prompt_file": str(attempt / "prompt.txt"), "process_file": str(attempt / "process.md"),
                  "verify_script": str(inputs / "verify.py")}
        key = "resume_command" if state.get("in_place_resume") and state.get("resume_phase") != "final_verification" else "command"
        command = [item.format_map(values) for item in options[key]]
        if state.get("agent_binary"):
            command[0] = state["agent_binary"]
        env_values = {**values, "api_key": llm.get("api_key") or ""}
        env.update({key: str(value).format_map(env_values) for key, value in options.get("env", {}).items()})
        stdin = prompt if options.get("prompt_stdin", True) else None
        ignored = ["temperature", "top_p", "max_tokens", "stop", "stream", "stream_include_usage", "extra"]
    model_name = llm["model"].rsplit("/", 1)[-1]
    if (llm.get("provider") == PROVIDER_DEEPSEEK
            or infer_provider(model_name, llm.get("base_url")) == PROVIDER_DEEPSEEK):
        # DeepSeek experiments must work even after the local SSH proxy disappears.
        env = {key: value for key, value in env.items()
               if key.lower() not in {"http_proxy", "https_proxy", "all_proxy"}}
    if not dry_run:
        (runtime / "config.yaml").write_text(yaml.safe_dump(frozen, allow_unicode=True), encoding="utf-8")
    # Catch literal credentials accidentally put in a custom command or URL.
    if any(secret and (arg == secret or len(secret) >= 8 and secret in arg) for secret in credentials.values() for arg in command):
        raise ValueError("Credentials must be supplied through env, never command arguments")
    unmapped = {key: llm[key] for key in ignored if llm.get(key) is not None}
    if agent in {"codex", "claude_code"}:
        other_extra = {key: value for key, value in llm.get("extra", {}).items() if key != "reasoning_effort"}
        if other_extra:
            unmapped["extra"] = other_extra
    return {"command": command, "env": env, "stdin": stdin,
            "unmapped_parameters": protect_config(unmapped)[0]}
