# CLI 与验证交接契约

## 运行时选择

配置沿用既有 YAML 入口。下列新增项属于本期实现约定。

```yaml
rtl_module_planner:
  runtime: codex
  native_runtime:
    max_active_tasks: 1
    max_fragments_per_dispatch: 8
    max_attempts_per_task: 3
    task_timeout_seconds: 1800
```

- 省略 `runtime` 时选择现有 `legacy` 流程。首版显式值为 `legacy` 与 `codex`，其他值由配置预检拒绝。复用 `experiments.agents.codex.binary` 的可执行文件设置，默认从 `PATH` 查找。模型和 API 基址来自生效的规划 LLM 配置，凭据通过当前配置和环境变量机制在宿主解析。
- 数值均为正整数。`max_active_tasks` 限制并发的代理调用，`max_fragments_per_dispatch` 限制 Stage 5 每次调用可写的片段数。`task_timeout_seconds` 限制逻辑任务累计的代理活动时间。Stage 5 按运行、模块和块累计：一次派发给每个获准写入的块计一次尝试和该次活动时长，整轮的实际调用数、耗时和用量在派发记录中只记一次。派发时限取参与块剩余时限和批次剩余时限中的最小值。
- 续跑与换组继承每个块的预算。重新检查已有候选无需代理调用。节点重规划也计入该运行，最多允许一次由独立检查确认的上游修订。
- 图谱沿用现有必需、可选和关闭策略。预检查含工具链、隔离运行条件、可用的受管模型配置、必须支持的输入模态、公开依赖及选为必需的图谱。实际模型访问在执行时判定。
- 用例状态记录所选运行时、独立规划版本（首版 `planning_native_v1`）、公开配置和本次冻结的 Skill 指纹；批次清单记录对应运行时和规划版本。续跑核对身份、公开输入及保存的 Skill 快照，凭据轮换单独处理。历史默认版本和读取行为延续。普通 ZeroRepo 批次支持上述配置，消融批次继续使用其原有条件。

## 用户入口与退出状态

| 入口 | 成功条件 |
| --- | --- |
| `main.py --phase rtl_planner --plan` | Stage 1–4 验收完成并已冻结规划；未进行生成。 |
| `main.py --phase rtl_planner --generate` | Stage 1–6 完成并发布完整交接清单；尚未触发系统调试。 |
| `main.py --phase rtl_planner` | 先执行 Stage 1–6。通过组合关口后，完整候选可经现有验证或调试入口处理。 |
| `run_rtl_experiments.py run --agents zerorepo` 配合 `runtime: codex` | 批次构造原有公开快照，调用 `--generate`，对 Stage 6 交接的首版快照调用现有独立验证。批次结果以验证结论和状态工件为准。 |
| 对应命令的 `--resume` 或批次 `resume --batch …` | 续跑保留原运行的阶段、尝试和预算。已生成且待验证时从冻结快照恢复验证。 |
| 批次 `run --dry-run --json` | 展示选定运行时、计划版本、公开任务与预检结果，代理调用数为零。 |

对于原生路径，CLI 参数错误退出 `2`，中断退出 `130`，无法达到指定停点或验证启动条件时非零退出；成功到达停点返回 `0`。批次沿用既有状态文件及退出语义。下游功能通过依据独立验证记录。现有原生基线仍由 `--agents codex` 选择。

## Stage 6 交接给验证器

宿主控制器原子发布 `generate/metadata/assembly_handoff.json`。稳定字段如下。

| 字段 | 含义 |
| --- | --- |
| `schema_version`、`run_id`、`plan_revision`、`plan_fingerprint` | 交接的协议、运行和冻结规划身份。 |
| `status` | `ready`、`incomplete` 或 `blocked`。 |
| `module_order`、`accepted_fragments`、`report_path` | 各模块和片段的顺序、代码与契约指纹、组合报告。 |
| `snapshot_path`、`snapshot_fingerprint`、`files` | `ready` 时必须具备，路径指向运行范围内冻结的首个完整 RTL；清单含所有设计源和公开宏头的相对路径及内容指纹。 |
| `unresolved`、`pending_verification_obligations` | 组合待补和阻塞原因；另列已明确需要在完整设计上核验的义务、检查 ID 及证据需求。 |

新批次只有在 `status=ready`、清单匹配并校验成功后才执行现有 `_verify` 子进程。验证器获得冻结 RTL 副本及宿主私有任务描述符。适用的固定头和来源范围复用既有提交检查，并继续使用当前 RealBench 或仓库任务验证器。报告保存输入快照指纹、既有评测结论以及实际覆盖的义务 ID。同一快照若因验证环境中断而恢复，沿用快照和当次证据。历史目录已有的调试副本由既有入口继续维护。
