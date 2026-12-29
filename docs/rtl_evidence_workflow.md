# 仓库级 RTL 的实现证据与调试反馈

新建的 `adaptive_v2` 仓库任务在启用 `repo_coordination` 时写入 `coordination_version=2`。已有任务沿用原版本和冻结 Skill。单模块、直接生成和旧版本任务不启用本轮编排。三个开关位于 `rtl_module_planner`，默认均为 `true`，可在新建实验时分别关闭。

| 开关 | 作用 | 主要产物 |
| --- | --- | --- |
| `implementation_evidence` | 优先调度生产端，向相邻任务提供已接收的实现证据 | `dispatch.json` 中的 `neighbor_evidence` 和图谱中的 `peer_port` |
| `behavior_feedback` | 检查行为冲突、局部重试、联合修订、定向检查 | `interface_conflicts.json`、`interface_revision.json`、`generate/metadata/directed/` |
| `evidence_debug` | 分析错误采样，关联历史设计与候选效果，识别停滞 | 调试私有目录的 `debug_status.json`、`diagnostic_progress.json` |

## 生成时怎样查图

先看派发中的预载证据。只有父模块内经编译器确认的直接连接才能传递实现摘要。存在反馈环时，环内沿用冻结顺序，尚未生成的端点只有规划信息。切换计划版本、撤销片段或替换生产端实现会使旧证据失效。图谱服务关闭时仍可用本地已验收的同一批 AST 事实预载。要求图谱必须可用的任务仍执行服务校验。

```python
get_neighbor_implementation(module="host_register_block", signal="interrupt_status_fields", detail="logic", depth=2)
```

`summary` 返回端点、字段、切片、常量及证据指纹。`logic` 增加相关赋值。`temporal` 返回时钟事件与条件。每页最多 8 项，响应目标上限 6000 字符，按 `next_offset` 翻页。局部扇入追溯最多两层，遇到多驱动或寄存器停止。仅对可解析的简单表达式和宽度恰好匹配的拼接推导字段。遇到未知位、无法解析的宽度或复杂类型时不猜值。参数值源于模块定义，实例重载需要结合实际绑定复核。`coverage=partial` 只能用于定位。

## 冲突与验收

生成端按 `rtl-fragment-generation` 输出单行 JSON 注释。旧报告仍可解析。

```verilog
// KG_CONFLICT {"kind":"MISSING_FIELD_LAYOUT","signal":"payload","missing":"field offsets","requirement":"R8","source_ref":"S3","quote":"exact excerpt from assigned source"}
```

控制器核实责任、引用、端点和实际证据。已有答案会触发本地重试。可确认的矛盾允许同一连接和类别联合修订一次，重新检查接口语义及状态归属。未证实的报告保留待核查。等值字面量的命名建议保存在 `generate/metadata/hints/`。确认的关键输入未使用、必需输出无驱动、恒未知输出、明确的契约矛盾或定向检查失败在有限重试后写入 `blocked_contract`，不发布可交接快照。

定向测试仅使用宿主维护的模板、公开规格和可确认的绑定。每次最多 6 项，每项编译与仿真合计最多 30 秒，总计最多 120 秒。测试记录包含输入指纹。缺少工具、无法绑定、触发条件未满足、超时等记为 `pending`。已通过的公开顶层检查会在修复候选完成仿真后复查。失败的候选不能被接受。原有独立评测的结论单独保留。

## 调试时怎样读统计

```python
analyze_mismatch_conditions(signal="wb_dat_o", group_by=["write", "address", "reset"], time_range=[0, 10000], limit=10)
```

`metrics` 是完整仿真的计数。`errors` 和 `samples` 是所选时间范围及条件下的错误次数与样本数。按 `reset`、`enable`、`handshake`、`address`、`write`、`state`、`time` 和 `cofailure` 分组。条件取计数器更新前最近的波形值。不同条件可重叠，相关性不能证明因果。精确解码目前支持 SDC 和 IFU 的公开 `tb.stats1` 布局。计数、首次错误时间或采样数与已知日志不符时返回 `unknown`，保留原始指标。

连续两次会话没有新证据或验证操作会调整调查方向。同一假设三次无改善会提示换假设。五次验证无改善或四次会话无有效操作时，最多启动一次独立调查，保留运行标识、已接受的 RTL 和剩余预算。再次停滞记录 `stalled`。以宿主对已接受版本的最终复验为准。

## 离线复核

在仓库根目录运行以下命令。回放只读归档，在临时目录重建连接并执行测试。默认索引是 `docs/rtl_agent_codex_diagnostics.csv`，可用 `--index` 指向包含同类字段的归档清单。

```bash
export PATH="$PWD/.venv-rtl/bin:$PWD/.hdl-tools/bin:$PATH"
python scripts/replay_rtl_evidence.py --check
python -m pytest -q tests/test_rtl_evidence.py tests/test_rtl_coordination.py tests/test_codex_debug_resume.py
```

| 历史任务 | 实际错误采样 | 逐信号失配合计 | 首稿回放 |
| --- | ---: | ---: | --- |
| SDC | 2019 / 23932 | 2573 | 恢复中断字段 39:24、23:8、7:0，发现两个输入未使用和三个恒未知输出，复位检查失败 |
| IFU | 75 / 222 | 154 | 两路命令地址共同失配 42 次。复位阻塞、冲刷重定向、丢弃旧响应、单响应与 PC 配对四项检查通过 |

采样统计来自历史已接受修复版，定向检查使用冻结首稿。两者对应不同版本。回放只证明诊断和检查能运行，无法用于估算新流程的在线通过率、修复轮数或与 Codex 的效果差异。
