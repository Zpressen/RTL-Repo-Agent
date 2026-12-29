# Quickstart — 验证 Stage 1–6

当前文件描述实现完成后的验收命令。运行环境需要仓库 RTL Python 依赖、Verilator、Codex CLI、可用的 Linux bubblewrap 与已配置的 Responses 提供方。图谱用例另需配置现有图谱服务。运行命令从仓库根目录执行。配置字段、退出状态及交接文件格式见 [CLI 契约](contracts/workflow-cli.md)。

## 1. 运行离线回归

```bash
export PATH="$PWD/.hdl-tools/bin:$PATH"
PYTHONDONTWRITEBYTECODE=1 .venv-rtl/bin/python -m pytest -p no:cacheprovider -q \
  tests/test_compact_planning.py tests/test_codex_debug_mcp.py \
  tests/test_rtl_experiments.py tests/test_realbench_experiments.py \
  tests/test_module_repair_budget.py
```

实现后用 `tests/test_rtl_workflow.py` 跑下表场景。该测试文件使用伪运行时或受控 RTL 夹具，所有场景均可离线复验。

```bash
PYTHONDONTWRITEBYTECODE=1 .venv-rtl/bin/python -m pytest -p no:cacheprovider -q \
  tests/test_rtl_workflow.py
```

| 验收 | 输入或操作 | 预期 |
| --- | --- | --- |
| SC-001、SC-002 | 通过样本及四种非法计划，分别漏掉必需责任、重复状态所有者、违反强耦合规则、写错权威端口。 | 通过样本能从需求追溯到实现块；非法计划在 Stage 4 冻结前拦截并定位责任或接口。确定性排序及无歧义的格式修正消耗零次代理调用。 |
| SC-003 | 伪运行时在同一次派发中收到采样块、计算块和共同保持义务，分别生成两份片段。另注入越权写、复位错误、块内证据缺失和跨块多驱动。 | 一次调用产生两条独立的片段验收记录。对应关口拒绝违规。修改采样后的输入，定向验证据此区分正确保持与错误地重读输入的变体；保存共同义务 ID、候选指纹和验证结果。 |
| FR-008 的分组与隔离 | 用 A、B、C 的有向先决链，A 与 C 另共享行为义务。把每轮上限设为 2；同时尝试写入未授权片段或已验收片段。 | 拓扑先决条件始终满足，拆分原因可查，各相关组收到同一义务。未授权写入被隔离，清单外的产物无法进入验收，已发布片段保持原指纹。 |
| SC-004 | 记录一次规划与生成图谱查询；注入图谱版本变更、必需图谱不可用和可选图谱不可用。 | 收据可按来源和版本回查。必需模式阻塞且保留候选。可选模式记录降级并用授权输入继续。 |
| SC-005 的负例 | 使 Stage 5 缺少一个必需片段或组合报告有冲突，并模拟代理正常退出。 | 交接保持未完成，验证器未启动。已有代码和诊断可以复查。 |
| SC-006 | 一次派发输出独立有效片段 A 和依赖 B 的片段 C，前置块 B 缺失或失败。注入超时或中断后恢复。另测缺失公共头与两个无先决冲突的派发并发。 | A 可通过，C 保存为依赖阻塞。只重派 B，验收后先重验 C 的已保存文件。A 保持原指纹，各块已有尝试继续累计，单次实际调用只记一次。公共头恢复后重验既有候选，并发派发的可写块无重叠。 |

## 2. 准备真实运行

使用带环境变量引用的实验配置。以下从已提交的示例复制到临时目录，启用本功能并关闭本轮冒烟的 KG 依赖。图谱模式和溯源由上面的独立验收覆盖。所选命令使用支持输入图片的 DeepSeek Flash 配置，运行前通过既有环境方式加载有效的 `DEEPSEEK_API_KEY`。换用其他受管 Responses 配置时，使用该配置的模型和凭据变量。

```bash
export PATH="$PWD/.hdl-tools/bin:$PATH"
rtl_smoke="$(mktemp -d /tmp/rtl-native-smoke.XXXXXX)"
git show HEAD:configs/zerorepo_config.yaml > "$rtl_smoke/config.yaml"
.venv-rtl/bin/python - "$rtl_smoke/config.yaml" <<'PY'
from pathlib import Path
import sys
import yaml

path = Path(sys.argv[1])
config = yaml.safe_load(path.read_text())
config["llm"]["api_key"] = "$" + "{DEEPSEEK_API_KEY}"
config["llm"]["model"] = "deepseek-flash"
config.setdefault("rtl_module_planner", {})["runtime"] = "codex"
config.setdefault("rtl_kg", {})["enabled"] = False
path.write_text(yaml.safe_dump(config, allow_unicode=True))
PY
codex --version
verilator --version
bwrap --version
```

## 3. 预检与真实验收

先用批次 `--dry-run --json` 预检两条路径。确认预览识别 `runtime=codex`、正确的任务与流程、可用的编译器和验证资源。然后去掉两个命令末尾的 `--dry-run --json`。实际启动会调用模型。

```bash
.venv-rtl/bin/python scripts/run_rtl_experiments.py run \
  --benchmark realbench --tasks module:sd_crc_7 --agents zerorepo --rtl-flow module \
  --repeats 1 --max-active-runs 1 --config "$rtl_smoke/config.yaml" \
  --output-root "$rtl_smoke/runs" --dry-run --json

.venv-rtl/bin/python scripts/run_rtl_experiments.py run \
  --benchmark rtl_dataset --tasks aes_cipher_top --agents zerorepo --rtl-flow repo \
  --repeats 1 --max-active-runs 1 --config "$rtl_smoke/config.yaml" \
  --output-root "$rtl_smoke/runs" --dry-run --json
```

通过条件如下。

1. 两条路径都有原生 Codex 规划和生成记录。Stage 4 报告通过，需求可以顺着稳定 ID 追到责任和块。模块任务保持原接口与固定依赖，仓库任务记录候选与评分。Stage 5 记录使用的 Skill 指纹、派发清单和逐片验收证据。
2. Stage 6 的 `workspace/generate/metadata/assembly_handoff.json` 为 `ready`，快照及文件指纹一致。独立验证读取这一份首版快照。批次的 `verification/final/result/evaluation.json` 为 `pass`，验证结果带有对应快照指纹。两个用例均在进入系统调试前完成验收。
3. 对任一用例做中断恢复验收时，只选未完成的批次或运行。用批次日志中的实际 ID 替换下面的值。核对恢复前后已有候选指纹、逐块累计尝试、重派清单和验证输入。

```bash
.venv-rtl/bin/python scripts/run_rtl_experiments.py resume \
  --batch "$rtl_batch_id" --output-root "$rtl_smoke/runs" \
  --config "$rtl_smoke/config.yaml" --dry-run
```

确认预览到的是原运行后，移除 `--dry-run` 继续。同一运行已完成生成且仅验证被中断时，应直接重新验证冻结快照。
