# 精简规划

> 本文记录 `planning_compact_v1` 至 `planning_compact_v3` 的历史实现与审计数据。新建 RealBench 模块任务默认使用 [原生工作流](rtl-native-workflow.md) 的 `adaptive_v2`。两套流程都可能记录 `module_flow_v2`，请同时核对批次的 `planning_version` 和运行记录的 `native_method`。

## module_flow_v2

`--rtl-flow module` 的新批次会记录 `module_flow_v2`。Stage1 仅从目标模块规格和图片提取行为需求。框架附录和共享配置继续保存在原始快照中，模型按需获取。Stage2 由程序建立单目标记录，Stage3 同时完成共享声明和功能分块，Stage2 职责工件从校验通过的块派生。

Stage3 和 Stage5 复用冻结的接口声明与宏头。模型默认只收到相关直连接口，可用 `read_dependency_interface` 查询单个依赖，或用 `read_header` 的 `symbols` 参数查询精确宏定义。编译器继续使用完整的冻结声明和宏头。初始请求、工具续问和局部纠错共用字符上限，检查点记录实际发送的字段大小。

当多个功能块引用同一个未声明的信号时，Stage3 按信号汇总读写块，并允许模型修正共享声明。只出现在一个块里的未声明信号由相应功能块处理。

旧模块批次继续用匹配的旧运行时执行。新版使用新批次，旧结果仍可查看。

## planning_compact_v3

RealBench 模块完整运行时，Stage5 保存遇到超时、纠错耗尽或结构提取不全的片段，并继续处理其他块。Stage6 将待补清单与部分候选交给统一验证和调试。端口比较使用兼容常见语法歧义的解析视图。

使用 `resume --upgrade-planner --dry-run` 检查 compact v1 的续跑方案。升级沿用原 attempt、已接受片段和累计预算，已通过的运行直接保留。

## planning_compact_v2

Stage5 和 Stage6 共用同一套编译与结构检查。编译通过但 AST 不完整时，会用同一宏配置预处理后再解析，保留片段的源码行号。Stage6 合并候选通过接口和结构检查后才替换原拼装版本。

Stage5 纠错汇总已读资料并限制补查，记录工具查询、代码提交和编译次数。无正文推理超时默认仍在 600 秒停止。在 `rtl_module_planner.request_policy.stages.stage5_codegen` 下显式设定 `retry_reasoning_timeout_once: true`，可在原节点预算内重试当前片段一次。批次汇总记录该选项和实际重试次数。

新版实验使用新批次。续跑历史批次时使用对应规划版本的运行环境。

## planning_compact_v1 的流程基线

仓库级与模块级共用现有 `PlannerRunner` 和阶段 Agent。没有另建 Runner，也没有保留可切换的 strict/旧合同流程。新版必须新建批次；旧检查点不转换、不重新抽样。

## 阶段与核心约束

| 阶段 | 模型输出 | 程序维护 |
| --- | --- | --- |
| Stage1 | 简短需求、来源 ID；仓库规格可报告明确顶层名 | R 编号、原文/图片唯一副本、位置索引、哈希 |
| Stage2 repo | 三个架构候选、两轮排名，必要时仲裁 | 候选 ID、层次有效性、子模块优先顺序 |
| Stage2 module | 职责由 Stage3 给出的功能块派生 | 冻结目标、固定依赖边界和兼容的架构工件 |
| Stage3 | 共享声明与最小功能块；无冻结接口时生成模块头 | 冻结接口直接使用、声明/驱动索引、子模块接口登记 |
| Stage4 | **不调用模型** | 依赖排序，仅保存 `module/block_ids` |
| Stage5 | 仅 `code` | 块级检查点、实际 AST、当前块与直接依赖上下文 |
| Stage6 | 拼装成功不调用模型；结构集成失败最多一次合并请求 | 确定性拼装、统一验证与配置的 debug 后端 |

块字段为 `id/kind/goal/reads/writes/depends_on/requirement_refs/clock_events`。只有真正的时序块要求时钟事件。常量、ROM、组合查表不要求时钟或“提交块”。私有临时量无需预先穷举。AST 负责共享读写边界、驱动与时钟检查；编译、仿真、波形负责实际功能验证。

格式与结构问题按实体修正，例如只替换 `blocks[2]`。请求携带该实体、有关需求原文、固定接口和直接依赖，其他正确实体保留。多余说明字段丢弃，不因此重新生成项目。模型可以通过 `read_spec`、`read_context`、`read_header`、`query_rtl_kg` 按需读取原文、片段、公开宏头和分区图谱。

Stage5 的首次生成和片段纠错统一返回 `{"code":"..."}`；纠错只附当前片段和局部错误，不切换到规划实体的 `replacements` 协议。共享 `localparam` 必须在骨架中包含值，不能留空后再由片段重复声明；私有 ROM 查表函数及表内容由同一实现块生成。

模块模式中，原宏头文件直接复制并只读提供给编译器。模型可按宏名查询精确声明。冻结接口和依赖接口的检查在首次模型调用前完成；模型生成的声明则在 Stage3 接受前编译检查。声明编译错误返回 `declarations` 的局部替换，保留正确功能块和固定接口，计入原节点的累计请求预算。Stage1 通过来源范围避免把接口附录作为设计需求提取。

## 模块流程的保留与精简范围

核心保留规格理解、内部功能划分、共享骨架、按依赖分块生成、知识图谱与工具调用、原 TB 与波形反馈、最多 15 次修订、检查点恢复和最终独立复验。模块任务的外部边界固定，仓库架构搜索没有作用。

| 项目 | 当前实现与处理方向 |
| --- | --- |
| 顶层发现、多候选架构、两轮排名与仲裁 | 模块模式已有冻结顶层，不执行这些仓库规划请求。 |
| 父子模块层次与跨模块生成顺序 | 模块模式只有一个生成目标；固定依赖只使用其接口，不纳入生成任务。 |
| Stage2 内部职责与 Stage3 功能块描述 | 模块模式使用一次骨架请求完成两项工作。Stage2 继续输出供下游读取的架构与职责工件。 |
| Stage4 独立模型规划 | 已取消，由程序对功能块依赖排序；保留任务索引用于分块恢复。 |
| 接口、宏和依赖的重复上下文 | Stage1 只提取目标行为。Stage3 默认发送目标接口和可用的直连依赖。Stage5 在实例化块中发送直连接口，补充信息按需读取。 |
| Stage3 接受后在 Stage5 再单独检查共享骨架 | 已合并到 Stage3 的声明局部纠错，避免把模型错误转为环境中断。 |
| Stage6 模型合并 | 正常拼装没有模型调用；现有最多一次异常合并仍保留。模块模式后续可把异常统一交给 TB/debug，避免两处模型修复。 |
| 图谱更新 | 规划和片段已使用 delta；生成后的代码图谱仍存在全分区刷新，可进一步缩小到目标模块，但本次不改数据库同步机制。 |
| 分块读写、驱动、时钟与最终验证 | 属于核心正确性约束，不能为了少中断直接跳过；应在责任所属阶段局部纠错。 |

Stage5 默认只带当前块的需求与来源 ID，不重复附整段规格；`read_spec` 仍可读取冻结原文，图片继续按需求引用提供。当前配置保持全流程 `reasoning_effort: high`，Stage5 推理与首次正文等待各为 600 秒、单请求总时限为 900 秒，正文流空闲时限仍为 120 秒；没有自动重启无正文的推理请求。新配置用于新批次，历史批次的冻结配置不会被自动覆盖。

KG 直接写入需求、模块、功能块、信号及依赖，固定依赖只存接口。按阶段/模块同步整图，片段只增量更新代码指纹与实际 AST 读写，保留 required/optional、查询隔离和 YAML debug 配置。必需 KG/验证环境异常保留候选，报告可恢复的基础设施中断。

RealBench 继续使用原 TB、固定依赖、宏配置、跨进程单编译锁、波形工具、首次候选加最多 15 个 RTL 修订版本，以及最终独立复验。首次验证通过率与修复后通过率分开统计。阶段/片段恢复不覆盖 debug 已修订的 RTL；已结束结果和累计预算保持原样。

## 产物与成本口径

- `plan/sources/index.json`：位置/指纹；原始 Markdown 和图片各存一份。
- `plan/stage1/requirements.json`、`plan/stage2/architecture.json`：需求与选择结果。
- `plan/stage3/modules/<name>/skeleton.json`、`signal_index.json`：骨架和程序派生读写索引。
- `plan/stage4/modules/<name>/tasks.json`：块 ID 与顺序，没有合同副本。
- `plan/state/execution/`：请求检查点、已接受实体与累计调用预算。
- `generate/fragments/<module>/`：片段及其来源/代码指纹；`generate/state/assembled/` 标记 RTL 已交给验证/debug。
- `generate/rtl/`：当前 RTL；`generate/metadata/static/`：实际 AST 检查。
- `plan/payload_usage.jsonl`、`plan/payload_metrics.json`：初始/纠错/工具上下文字符及完全重复组件计数。
- `plan/state/request_usage.jsonl`、`plan/metrics.json`：实际 API usage、未知用量次数、推理/缓存用量和重试记录。

离线审计：`python scripts/audit_compact_planning.py`。固定读取已有 AES、E203 IFU/ALU 仓库案例和 RealBench 叶模块/依赖模块，不修改原产物。保留旧说明与设计目标，投影到新类型后测量结构与请求体；这不是新模型的实际输出。宏任务没有对应历史模块规划样本，明确报告缺失，不伪造比较基线。

逐项成本数据（本地生成：`compact-planning-cost-audit.json`） 把历史实际 usage 与离线投影分开。规范化旧产物的缩减幅度不能当成模型输出 token 或账单降幅；尤其旧 Stage4 仓库任务原本就不调用模型，它的巨大合同副本主要增加下游输入。实际新 token 和费用只有正式新实验后才能测量。本次没有付费模型调用。

## 读取旧版压缩工件

带有 `artifact_storage: rtl_shared_json_v1` 标记的任务可能在 JSON 文件中共享重复值。用 [read_artifact](../zerorepo/rtl_impl/compact_artifacts.py) 读取，它会恢复逻辑对象并检查引用和校验值。旧版 Stage 5 的检查点可能引用独立保存的片段和合同，恢复时需保留对应目录。

## 历史批次续跑

先核对 `_batches/<批次ID>/manifest.json` 里的 `planning_version`、`planner_runtime` 和 `rtl_flow_version`。在仓库根目录执行以下命令，检查可恢复的运行和阶段。

```bash
python scripts/run_rtl_experiments.py resume --batch "$BATCH" --dry-run
```

检查通过后去掉 `--dry-run` 即可续跑。遇到协议不兼容时，使用与批次匹配的冻结运行时。历史运行时和实验工件在本地单独保存。支持的旧版升级范围见 [版本检查](../zerorepo/rtl_impl/planning_version.py) 和 [升级逻辑](../zerorepo/experiments/planner_upgrade.py)。不要手动改写版本号或重置已用预算。

## 离线回归

`tests/test_compact_planning.py` 验证原 Stage Agent 链路、架构比较、接口、常量/时钟、驱动冲突、局部纠错、工具、KG、分块与 debug 恢复。保留通用实验框架、15 轮预算、验证分类、最终复验、波形和请求时限测试。

旧义务/合同/全覆盖门控及旧阶段 DTO 的测试迁到 `tests/legacy_planning/legacy_*.py`，仅适用于冻结旧版，不与新类型混跑。替代关系及移除代码清单见 [退役清单](compact-planning-retired-files.json)，字段去向见 [字段审计](compact-planning-fields.md)。

```bash
python -m pytest -q tests/test_compact_planning.py tests/test_rtl_experiments.py \
  tests/test_realbench_experiments.py tests/test_module_repair_budget.py
python scripts/check_module_flow_resources.py --output docs/compact-planning-resource-audit.json
python scripts/validate_module_flow_backend.py --output docs/compact-planning-backend-validation.json
```

## 本次离线测量结果

| 口径 | 修改前 | 精简投影 | 缩减 |
| --- | ---: | ---: | ---: |
| 五个案例规范化非 RTL 产物 | 2,288,459 字符 | 72,786 字符 | 96.82% |
| 保存的模型末次输出与新结构投影 | 305,094 字符 | 72,786 字符 | 76.14% |
| `aes_key_expand_128` Stage4 任务文件 | 157,685 字符 | 177 字符 | 99.89% |

第二行仍是离线投影，没有重新运行模型，也不包含已经丢失的失败回复。仓库案例的该项缩减为 59%—71%，模块案例约 92%；不能宣称所有任务的模型输出都已减少 80%。新上下文重放还排除了 system prompt、RTL 正文及按需工具新增内容，因此只用于检查重复输入的结构，不当成完整 API token 对比。正式运行后应以请求日志中的实际 usage 核实目标和费用。

本次验证的范围、回归结果与既有测试环境限制见 验证记录（本地生成：`compact-planning-validation.md`）。

## 生成片段的语法与结构检查

Stage5 和 Stage6 使用 Verilator 编译原始候选判断语法与可 elaboration 性，warning 不判失败。子模块仅提供已登记的接口 stub，不读入参考实现；编译使用冻结的公开头文件、已完成的直接及间接 helper。编译沿用跨进程锁，等待锁不计入编译超时。

Tree-sitter 继续提取读写、声明、时钟和驱动归属，但 ERROR 不再直接变成模型语法纠错。对于二维数组连续赋值，使用编译器 XML 确认下标位置，仅在内存中的 AST 解析视图消歧；提取的目标和跨度映射回原始 RTL，不修改实际候选。不同常量下标分别检查驱动，未知下标仍保守判断重叠。

编译成功但结构仍不可可靠提取时，记录 `structural_status=unavailable` 并以可恢复环境中断停止，不追加纠错请求、不认定结构检查通过。若编译器独立证明候选写入了其他块的共享信号，则仍可报告该具体违规；不依据不完整 AST 推断“缺少写入”或“缺少读取”。编译器缺失、超时、崩溃和缺少有效 XML 也按环境问题处理。

候选先写入请求检查点，再执行验证。环境恢复后重验原候选，保留 API 次数和累计预算。编译命令、原始候选、日志、XML、`result.json` 与 `analysis.json` 保存到 `generate/metadata/compiler/<module>/<block或assembly>/`；它们属于程序维护的验证证据，不加入模型输出 Schema。

代码变更仍受模板指纹保护，不能直接用新版在旧 attempt 内覆盖检查点；历史样本保持原样。本次检查器修改不自动启动或续跑付费实验。
