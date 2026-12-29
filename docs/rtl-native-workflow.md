# RTL 规划与生成工作流

**模块级和仓库级都支持。** 在 `rtl_module_planner.runtime: codex` 下，两种流程都经过规格分析、骨架规划、规划冻结、片段生成和组合交付。模块级固定一个目标模块，在模块内部拆分代码块。仓库级允许为同一份设计规格比较模块划分和层次，再对选中的各模块分块生成。仓库级已能交付完整候选并接入原有验证器，当前 AES 样例的首份候选仍未通过基准终验。[工作流实现](../zerorepo/rtl_impl/module_planner/workflow.py) · [验收任务](../specs/001-rtl-workflow-orchestration/tasks.md)

## RealBench 模块级默认流程

新建 RealBench 批次时，ZeroRepo 默认使用 `--rtl-flow module` 和 `adaptive_v2`。每个目标只运行该方法。预检命令如下，去掉 `--dry-run --json` 可启动实验。

```bash
export PATH="$PWD/.hdl-tools/bin:$PATH"
.venv-rtl/bin/python scripts/run_rtl_experiments.py run \
  --benchmark realbench --tasks module:sd_crc_7 module:e203_exu_wbck \
  --agents zerorepo --rtl-flow module --repeats 1 --dry-run --json
```

规划器保留 RealBench 发布的顶层接口、参数、宏头文件和依赖接口，跳过仓库架构搜索。依赖少、责任少且时钟域单一的模块可以整块生成，其他模块按责任和依赖分组。生成时保留候选并复核读契约。修复时根据失配信号追踪相关责任块，检查接口、驱动和时钟事件。若规划耗尽预算，只剩固定接口，调试器可在该模块中补全实现。

初验和独立终验使用校准过的 RealBench 验证器。模块级不会调用仓库任务专用的定向测试。默认只读取文本，修复预算取 `rtl_debug.max_trials`，默认和上限均为 30。首验通过且没有未解决的组装问题时直接终验。用 `watch --batch "$BATCH" --interval 60` 查看生成粒度、修复轮数和保留版、试修版的失配数。

旧批次沿用原方法和预算。新批次也可在 `rtl_module_planner` 中显式指定 `runtime: legacy`，或指定 `runtime: codex` 与 `method: native_v1`。显式指定 `--rtl-flow repo` 时沿用仓库规划入口。

## 仓库级三组对照实验

下文原有 Stage 1–6 说明以 `native_v1` 为基础。批次头部的 `planning_native_v1` 是产物与恢复协议版本。每条运行记录中的 `native_method` 和运行 ID 标识实际方法。

| 运行方法 | 规划与生成 | 功能修复 |
| --- | --- | --- |
| `native_v1` | 多候选规划和固定片段 | 公共调试器 |
| `direct` | 从公开规格直接生成包含所有模块的 Verilog 文件 | 公共调试器 |
| `adaptive_v2` | 按风险触发复核，按责任和时钟域选择整模块或分组生成 | 公共调试器加责任追踪和补丁检查 |

在仓库根目录使用已配置的原生运行环境。配置需要选择 Codex 运行时和调试后端，关闭图片输入，启用修复并设置 `max_trials: 30`。下列第一条实验命令会创建新批次，查看现有批次只需最后一条。

```bash
export PATH="$PWD/.hdl-tools/bin:$PATH"
.venv-rtl/bin/python scripts/run_rtl_experiments.py run \
  --config "$CONFIG" --ablation native-v2 --tasks sdc_controller e203_ifu \
  --repeats 1 --max-active-runs 2 --timeout 28800
.venv-rtl/bin/python scripts/run_rtl_experiments.py watch --batch "$BATCH" --interval 60
```

每个任务同一时刻最多执行一组，两个任务的起始方法错开。每次运行独立保存输入、工作区、图谱分区、候选、调试会话和终验快照。计时覆盖规划、生成、修复和终验。30 轮是验证上限，首验通过或提前修好即可结束。中断续跑保留已用时间。批次记录方法代码摘要，运行期间请保持执行代码不变。

### V2 的三个阶段

1. **需求与规划**。记录明确行为、实现假设和来源。先检查一个仓库架构，至少两个模块承担功能，空包装不计。方案非法、责任数超过 8，或总数至少 5 且单模块占比超过 70% 时扩大候选搜索，由模型复核合法方案。版本化计划保留 Stage 4 冻结点。
2. **生成与组装**。默认对责任不超过 3、时钟域不超过 1、无外部依赖接口的简单叶模块生成完整模块体。其余模块按依赖和共享义务分组。模板用于明确的实例绑定和简单赋值。读依赖冲突可由模型引用原文提出修订，每块最多两次，复检已有候选。写入归属、端口和时钟不能通过修订放宽。未实现的片段检查转入待验证列表。默认局部修复至多两次，每次 600 秒。无交付超时后单独恢复一次，默认 900 秒。已交付文件按块保留。候选不再改善时停止重复派发。可编译的降级候选携带未解决项进入修复，缺少可交付 RTL 时记录 `generation_incomplete`。
3. **验证与修复**。公共验证器先评估冻结首稿。V2 从失配信号沿赋值、控制和命名端口回查需求及责任块。补丁相对已接受版本检查接口、驱动和已有受保护信号的时钟变化，静态覆盖不完整会单独记录。候选冻结后才运行公共端口定向测试。内部命名相关测试若无法绑定则记录 `not_applicable`，不影响公共得分。公共测试缺证据且基准已通过时记为 `verification_pending`。基准失败和定向测试失败分列，缺少证据不会产生功能通过结论。

### V2 如何处理顶层骨架的标注错误

Stage 3 根据块类型、写入信号、读依赖和责任归属推导 `functional_block_ids`，保留原始名单和修正记录。缺少合格的实现块仍会阻止冻结。未覆盖的行为需求会指出责任编号、需求编号、原文来源和相关块，优先限定修复范围。修复响应只能替换授权字段，所有修改都要重新经过骨架检查。

对明确列举宏开关和数字默认值的配置需求，控制器用 Verilator 预处理冻结的公共头文件。只有所有开关都已启用、所有指定值都匹配，才能用头文件作为配置依据。系统将相应来源关联到提及这些宏的责任块，并在冻结计划的 `skeleton_metadata` 中保存证据。该记录的 `behavior` 保持为 `unverified`。混合了行为要求的描述、缺失的宏和取值冲突都不能据此自动通过。

同一输入下，超时且没有输出的调用会保留先前可用的候选和诊断。恢复时优先复检历史候选。对于因 Stage 3 达到尝试上限而中断的 V2 仓库任务，在该批次调度器已停止时，可以指定单个运行 ID 重新验收。

```bash
.venv-rtl/bin/python scripts/run_rtl_experiments.py resume --batch "$BATCH" \
  --run-ids "$RUN_ID" --recover-native
```

恢复沿用原有时间和尝试记录。若中途更新过代码，`experiment.json` 中的 `source_digest` 和 `recovery_source_digest` 分别对应启动版本和恢复版本。比较结果时应标明这类运行。

### 复核与归档

- 运行目录中的 `workspace/plan/revisions/<revision>/plan.json` 保存契约，`workspace/plan/state/native/revisions/` 保存修订依据。受影响的候选按新绑定复检。
- `workspace/generate/metadata/candidates/<module>/<block>/` 保存候选、诊断变化和当前最佳版本。控制器将首份交付保存到 `workspace/generate/snapshots/`。
- `verification/repair_initial_evidence/responsibility_trace.json` 保存初始故障路径。终验目录以 `experiment.json` 的 `final_verification_directory` 为准，结果见其下的 `result/evaluation.json` 和 `result/held_out.json`。
- 批次 `summary.json` 的 `native_metrics` 汇总已报告的 token、超时、首次写出文件耗时、派发粒度和修订次数。缺少用量报告的调用单独计数。单次试验无法证明方法优劣。

历史轨迹回放在临时目录中读取冻结计划、公开头文件和已存候选，不调用模型。IFU 回放使用归档的人工修订，验证候选复用和行为检查，不能据此推断自动复核一定会提出同样的修订。

```bash
.venv-rtl/bin/python scripts/replay_native_v2.py \
  rtl_experiments/deepseek-v4-pro/zerorepo/20261214T122355Z_2ee1881e
```

## 1. 两种任务边界

| 维度 | 模块级 `--rtl-flow module` | 仓库级 `--rtl-flow repo` |
| --- | --- | --- |
| 规划输入 | 设计规格和公开模块边界。边界包含目标顶层、权威接口声明、外部依赖接口和适用的固定宏头文件。 | 设计规格及适用的公开约束，可由 CLI 指定 DUT 顶层。规格明确给出的公共端口和必要层次约束仍须遵守。 |
| Stage 2 | 控制器构造单模块架构，将所有责任分配给目标模块，并记录 `fixed_boundary: true`。省去架构候选的代理调用。 | Codex 提出至少两个候选。控制器检查责任分配、层次、强耦合和至少两个功能模块的下限。独立的 Codex 调用复核并排序合格候选。 |
| Stage 3–6 | 在目标模块中划分状态、组合逻辑、实例等代码块。编译和验收沿用冻结的依赖边界，所需外部实现由验证环境提供。 | 按子模块先于父模块的顺序完成骨架和接口登记，再按同一模块顺序生成和组合。父模块按冻结接口实例化子模块。 |
| 常用批次入口 | `--benchmark realbench --tasks module:sd_crc_7 --rtl-flow module`。批次 CLI 的 `module` 流程要求 RealBench。 | `--benchmark rtl_dataset --tasks aes_cipher_top --rtl-flow repo`。`rtl_dataset` 默认使用 `repo`。 |

`--benchmark` 选择输入和验证器，`--rtl-flow` 选择 ZeroRepo 的规划方式。例如，RealBench 任务也可以用 `repo` 流程，批次仍会提供 RealBench 的任务上下文与提交边界。`--agents zerorepo` 配合 `runtime: codex` 使用本文的 Stage 1–6；`--agents codex` 选择直接执行任务的实验基线。[批次 CLI](../zerorepo/experiments/cli.py) · [任务适配器](../zerorepo/experiments/adapters.py) · [模块边界与编译上下文](../zerorepo/experiments/module_context.py)

## 2. 控制器和 Codex 如何协作

旧流程由内部 `Stage*Agent` 通过模型客户端发起各阶段请求，Stage 5 按块请求代码。改造后，相关的多个片段可以交给同一次 Codex 派发。宿主复用现有的编译、结构检查、图谱服务和验证器。[旧版 Stage 5](../zerorepo/rtl_impl/module_planner/agents/stage5_agent.py#L82) · [运行时选择](../main.py#L503)

`main.py --phase rtl_planner` 根据配置选择 `NativePlannerRunner`。它通过 `CodexRuntime.invoke()` 调用 `codex exec`。Stage 1、仓库级 Stage 2 和每个模块的 Stage 3 都有明确的 JSON 写入任务，Stage 5 以同一模块内的一组块为任务。固定模块架构、仓库候选硬约束检查、依赖排序和正常组合由控制器执行。一次运行中的各项代理任务通过已发布的文件和后续任务上下文衔接。[CLI 入口](../main.py) · [控制器](../zerorepo/rtl_impl/module_planner/workflow.py) · [Codex 运行时](../zerorepo/rtl_impl/module_planner/runtime.py)

```mermaid
flowchart TD
    Input["设计规格、公开接口与固定依赖"] --> S1["Stage 1 · 规格、责任、依赖"]
    S1 --> Flow{"规划范围"}
    Flow -->|module| Fixed["Stage 2 · 锁定目标模块"]
    Flow -->|repo| Search["Stage 2 · 候选架构校验与模型复核"]
    Fixed --> S3["Stage 3 · 模块骨架与块计划"]
    Search --> S3
    S3 --> S4["Stage 4 · 依赖排序与冻结规划"]
    S4 --> S5["Stage 5 · 按模块分组生成，逐片验收"]
    S5 --> S6["Stage 6 · 组合并检查当前模块"]
    S6 -->|修订受影响片段或开始下一个模块| S5
    S6 -->|组合失败且触发一次重规划| S3
    S6 -->|所有模块完成| Snapshot["冻结首份完整 RTL 快照"]
    Snapshot --> Verify["批次独立验证"]
```

### 启动时冻结的输入

| 模型或工件 | 字段与用途 |
| --- | --- |
| `PlannerTaskInput` | `task_id`、`spec_md_files`、`spec_images`、`required_top_module`、`module_task_context`、`rtl_flow`。`project_type`、`notes`、`top_spec_file` 是同一输入模型的附带字段。 |
| `module_task_context` | 控制器向规划任务投射 `top_module`、`target_interface`、`external_modules`、`dependency_interfaces`、`fixed_headers`。模块级要求有目标顶层和权威接口声明。受信验证描述符在宿主侧使用。 |
| `plan/sources/index.json` | 原文分配 `D…`，按标题和长度等边界建立 `S…` 段落索引，图片使用 `I…`。记录文档与图片的 SHA-256，段落记录文档 ID 和 `start`、`end` 字符位置。有标记的模块级规格也会区分行为、配置和接口段落。 |
| `plan/state/planning_version.json` | `run_id`、`runtime`、`version`、`rtl_flow`、`rtl_flow_version`、`input_fingerprint`、`config_fingerprint`、`skill_fingerprint`。用于判定续跑是否属于同一输入和运行配置。 |

启动时先核对公开规格中的明确端口约束是否冲突。模块上下文同时给出固定接口时，程序还对照公开规格检查该接口，并对固定声明做编译预检。当前只读头文件写入用例的 `plan/state/native/headers/`，Stage 5 使用的 Skill 保存到 `plan/state/native/skill/SKILL.md`。用例锁保护同一目录中的控制器状态。[任务输入模型](../zerorepo/rtl_impl/module_planner/schemas/common.py) · [规格索引](../zerorepo/rtl_impl/module_planner/utils/compact_planning.py#L75) · [输入冻结](../zerorepo/rtl_impl/module_planner/workflow.py#L990)

### 单次 Agent 调用如何验收

```mermaid
sequenceDiagram
    participant H as 宿主控制器
    participant R as CodexRuntime
    participant A as Codex CLI
    participant V as 宿主验收器
    H->>H: 检查已接受结果、历史候选和剩余预算
    H->>R: 新任务需要执行时，登记尝试后传入 NativeTask
    R->>A: 启动隔离执行，提供任务文件和授权写入路径
    A-->>R: 写出 JSON 或 RTL 片段
    R-->>H: NativeResult，含记录与已写完的输出
    H->>V: 校验当前任务的候选
    alt 验收通过
        V-->>H: 发布结构化规划或已验收片段
    else 设计诊断且有剩余预算
        V-->>H: 保留候选和诊断
        H->>R: 用诊断生成下一次任务
    else 环境阻塞或预算耗尽
        V-->>H: 保留状态和可复用候选
    end
```

| 执行记录 | 字段与验收顺序 |
| --- | --- |
| `NativeTask` / `request.json` | `task_id`、`operation`、`instruction`、`context`、`outputs`。运行时还接收 `images`、`headers` 和可选 `skill`。落盘的 `request.json` 省略这三个附带内容。规划任务将各输出路径对应的 JSON Schema 放在 `context.outputs`。 |
| `attempt.json` | 前置登记 `keys`、`input_fingerprint`、`outputs`、`started_at`、`timeout`、`elapsed`、`status`，结束后回写实际时长。`keys` 可对应一个规划任务或多个生成块。 |
| `NativeResult` / `result.json` | `outputs` 是路径到文件内容的映射，另有 `diagnostics`、`exit_code`、`reason`、`session_id`、`usage`。`reason` 可为 `exited`、`timeout`、`interrupted`、`environment`。候选文件与进程状态分别记录。 |
| 规划验收记录 | 每次检查写 `gate.json`，记录 `issues` 和 `previous_issues`。通过后在 `plan/state/native/planning/<operation>/accepted.json` 写 `input`、`data`、`data_fingerprint`。Stage 3 的 `<operation>` 含模块名。 |

规划任务使用 `work/input/task.json`，生成任务使用 `work/input/dispatch.json`。运行时为每次尝试准备独立的 `work/` 和 Codex 配置，宿主只读取声明路径下非空、大小不超过 2 MiB、无文件别名的 UTF-8 普通文件。规划流程先检查文件清单、严格 JSON 和 Pydantic 模型，再执行阶段专用检查。候选不通过时把 `previous_candidate` 和 `diagnostics` 传给后续尝试。已通过的输入指纹匹配时可以直接复用，保存的候选也优先于新的代理调用重验。[任务和结果模型](../zerorepo/rtl_impl/module_planner/schemas/workflow.py#L40) · [文件导入](../zerorepo/rtl_impl/module_planner/runtime.py#L29) · [规划任务验收](../zerorepo/rtl_impl/module_planner/workflow.py#L247)

## 3. Stage 1 · 规格分析和责任图

Agent 接收 `sources`、`boundary`、`top` 和可用的规格图片。它先把原文整理成可引用的需求，再识别实现行为、唯一的状态拥有者，以及责任之间传递的信号或控制关系。这三个对象由同一次调用交付，控制器一起交叉验收。

| 代理输出文件 | 实际模型与字段 |
| --- | --- |
| `output/spec_analysis.json` | `SpecificationAnalysis` 含 `top_module`、`requirements[]`、`excluded_sources`。`Requirement` 含 `id`、`text`、`source_refs[]`。`excluded_sources` 是来源 ID 到排除理由的映射。 |
| `output/responsibility_units.json` | `ResponsibilityUnit[]`。每项含 `id`、`behavior`、`requirement_ids[]`、`source_refs[]`，可填 `inputs[]`、`outputs[]`、`owned_state_ids[]`、`clock`、`reset`、`protocol`。 |
| `output/responsibility_graph.json` | `ResponsibilityEdge[]`。每条边含 `producer`、`consumer`、`kind`、`signal`、`source_refs[]`、`split_condition`，`kind` 可为 `strong`、`control` 或 `data`。强耦合边如有拆分条件，需要以接口或协议约束说明。 |

**验收标准。** 若输入规定了顶层，`top_module` 必须与其相同。需求和责任 ID 必须各自唯一，任何状态 ID 只能归属一个责任。每项需求须有正文和已知来源，每个来源须被需求覆盖或有非空排除理由，两个集合不得重叠。每项需求至少由一个责任承担，每个责任至少有一个来源与其承担的需求重合。责任边的端点与来源须存在，按 `(producer, consumer, kind, signal)` 去重。Stage 1 验收的是引用、覆盖和所有权，责任图允许表达反馈，生成先决关系在 Stage 3、4 单独建模。

通过后，三个结果写入 `plan/stage1/` 的同名文件，并另存 `requirements.json` 与 `target.json`。例如，回归夹具中 `S1` 描述采样和保持，`R1` 记录需求，`U1` 负责写 `captured`，`U2` 负责将其送到输出，责任图上记录 `U1 → U2` 的 `strong` 边。两个责任若同时声称拥有 `captured`，控制器在这里拒绝该候选。[Stage 1 验收](../zerorepo/rtl_impl/module_planner/workflow.py#L330) · [回归夹具](../tests/test_rtl_workflow.py#L40)

## 4. Stage 2 · 架构候选与选择

**模块级。** 控制器直接构造 `NativeArchitecture`，只包含目标模块，分配 Stage 1 的全部需求和责任。`plan/stage2/architecture.json` 保存 `fixed_boundary: true`、`reason`、`selected`。冻结的外部模块通过依赖接口表进入后续流程。

**仓库级。** Agent 接收顶层、规格分析、责任、依赖、任务边界和来源，交付 `output/architecture_candidates.json`。通过宿主检查的方案交给单独的 `stage2/review` 调用复核，复核使用同一运行时配置的模型。

| 模型或工件 | 字段与含义 |
| --- | --- |
| `ArchitectureProposals` | 至少两个有不同职责分组或父子结构的候选。每项含 `architecture` 和 `functional_modules`。后者将生成模块名映射到该模块的功能责任 ID。候选 ID 由宿主按返回顺序分配。 |
| `NativeArchitecture` | `modules: NativeModule[]`，至少一项。每个 `NativeModule` 含 `name`、`goal`、`requirement_refs[]`、`children[]`、`connections[]`、`responsibility_ids[]`。`connections` 提供连接意图，实例的具体端口绑定由 Stage 3 验收。 |
| `output/architecture_review.json` | 每个合格候选的 `candidate_id`、`disposition`、复核后的 `functional_modules` 和 `reason`，以及所有可接受候选的 `ranking`。 |
| `plan/stage2/architecture.json` | 仓库级记录 `selected`、`selection`、`selection_method`、`functional_modules`、`candidates`、`review` 和候选指纹。每轮候选与复核也写到 `plan/stage2/rounds/<round>.json`。 |

**验收标准。** 模块名必须合法且唯一，固定依赖不得作为生成模块。层次须包含规定顶层，同一候选的所有生成模块从顶层可达，子模块引用有效且层次无环。所有责任必须恰好放置一次，每个模块的 `requirement_refs` 等于其责任所覆盖需求的并集。无 `split_condition` 的 `strong` 边不能跨模块，候选还会做重复检查。至少有一个合格候选才可选择。对声明了可拆分条件的强耦合，阶段内检查条件是否存在，具体信号对接和时间行为分别由骨架检查及下游验证取证。

每个候选至少有两个承担独立功能责任的生成模块。顶层如实现自身功能可计入，纯接线、例化、常量及固定依赖不计入。复核模型确认功能责任，并根据职责内聚程度、接口、时钟边界和逻辑集中程度排序。控制器校验排名与引用并选取首位。若复核拒绝全部候选，可在原预算内带理由重新规划一轮。穷尽尝试后保存诊断并将规划标记为未完成。[架构硬约束](../zerorepo/rtl_impl/module_planner/utils/compact_planning.py#L182) · [候选复核与选择](../zerorepo/rtl_impl/module_planner/workflow.py#L567)

## 5. Stage 3 · 模块骨架、代码块与行为义务

控制器将选中的模块树按子模块在前、父模块在后排序。对每个模块触发 `stage3/<module>`。Agent 收到该模块及其父模块的架构记录、分配到它的责任、有关依赖、需求原文、接口表、可用公共宏和顶层端口约束。子模块通过后，宿主将 `header` 补上 `endmodule` 登记为只含接口的声明，父模块借此确定实例端口及编译上下文。模块级的一次 Stage 3 规划同样可包含外部依赖实例，所依赖的实现由验证环境提供。

### 产物模型

| `output/module_skeleton.json` 的组成 | 字段与约束 |
| --- | --- |
| `NativeSkeleton` | `header` 打开目标模块，`declarations` 保存共享声明，`blocks[]` 至少一项，`obligations[]` 可为空。代理输出的骨架不包含由宿主补齐的 `endmodule`。 |
| 仓库级功能模块 | 代理还须提交 `functional_block_ids`，指明实现经复核职责的块。宿主验证这些块的类型、读写和职责归属，通过后发布常规骨架。 |
| `NativeBlock` 的身份与用途 | `id`、`kind`、`goal`、`requirement_refs[]`、`responsibility_ids[]`、`owned_state_ids[]`。`kind` 可为 `combinational`、`sequential`、`instance`、`function`、`constant`。 |
| `NativeBlock` 的数据边界 | `reads[]`、`writes[]` 是许可的模块级信号，`required_reads[]`、`required_writes` 是验收时必须观察到的信号，后者可为列表或 `null`。`clock_events[]` 记录边沿事件，`combinational_writes[]` 标出时序块内仍须按组合方式驱动的信号。 |
| `NativeBlock` 的关系 | `depends_on[]` 是必须先验收的块，`obligation_ids[]` 引用行为义务。`instance_stub` 是实例块中冻结的命名端口连接。纯函数块的用途、函数名和参数由 `goal` 说明，调用块用 `depends_on` 引用它。 |
| `Obligation` | `id`、`source_refs[]`、`roles`、`behavior`、`assumptions[]`、`phase`、`check_id`。`roles` 是块 ID 到角色说明的映射，`phase` 决定在哪一阶段取证。跨块采样、保持和握手可由多块共享同一项义务。 |

在采样夹具中，下列记录由 `save` 和 `result` 共用。两个块的计划都引用 `hold`，而 `result.depends_on` 单独引用 `save`。这样，派发器能把两个片段放在一起，验收器仍知道谁需要先验收。

```json
{
  "id": "hold",
  "source_refs": ["S1"],
  "roles": {"save": "sample", "result": "consume"},
  "behavior": "Hold captured data when en is low",
  "assumptions": [],
  "phase": "verification",
  "check_id": "capture_hold"
}
```

### 验收标准

| 检查项 | 通过条件与失败定位 |
| --- | --- |
| 模块和端口 | `header` 只打开所规划的模块。固定接口以其声明为准检查名称、顺序、方向和位宽。对从 Markdown 提取的仓库顶层端口，比较名称集合、方向和规范化位宽。 |
| 声明边界 | 共享线网、寄存器和参数先声明，连续赋值、过程逻辑和实例归入块。缺失声明会定位到共享声明或使用它的块，`localparam` 需要在声明中初始化。 |
| 覆盖与所有权 | `responsibility_ids` 必须属于当前模块且每块至少关联一个责任。对每项责任，所关联的块需覆盖其全部需求。所有责任拥有的状态须恰好分配一次，状态须分配给承担对应责任的块。 |
| 信号与驱动 | 块的共享读写名称必须存在，同一共享信号只规划一个写者，输入和参数常量不能被块驱动。必需读写分别是许可读写的子集。必需读取的信号须有计划来源，例如输入、常量或某个块声明的写入。 |
| 时钟与复位 | 时序块需要 `clock_events`，每个事件为 `posedge` 或 `negedge` 加已声明信号。组合等其他块没有时序事件。宿主会规范化明确的事件别名和组合事件列表。`combinational_writes` 必须属于 `writes` 且不能包含拥有的状态 ID。 |
| 依赖与义务 | 块 ID 唯一，`depends_on` 引用有效无环。义务 ID 唯一，参与块、角色和来源有效，`fragment` 义务仅允许一个参与块。宿主按角色补齐块到义务的引用，并拒绝没有相应角色的反向引用。 |
| 实例与骨架编译 | 每个 `instance` 块须有 `instance_stub`，其中只允许命名端口实例。宿主按已登记接口检查编译、端口信号和必需读写，并确认所有计划生成的子模块都出现。其余骨架检查通过后，再用公共头和接口桩编译骨架。 |

常见的定向修订包括 `header` 中端口拼错、`declarations` 缺共享信号、`blocks.2` 写错读写集合或 `obligations.0` 角色不完整。诊断均能定位到支持的路径时，控制器把 `repair_scope` 交给 Agent，并且仅从修订候选采纳这些位置，再重验整个骨架。通过后写入 `plan/stage3/modules/<module>/skeleton.json`、`signal_index.json`，并汇总 `plan/stage3/interfaces.json`。[块模型](../zerorepo/rtl_impl/module_planner/schemas/compact.py#L73) · [原生骨架模型](../zerorepo/rtl_impl/module_planner/schemas/workflow.py#L88) · [骨架验收](../zerorepo/rtl_impl/module_planner/workflow.py#L453) · [骨架修订范围](../zerorepo/rtl_impl/module_planner/workflow.py#L110)

## 6. Stage 4 · 两层拓扑排序与规划冻结

本阶段由控制器执行。第一层是架构中的模块 `children` 关系，子模块先于父模块。第二层是每个模块自己的块 `depends_on`，前置块先于消费块。遍历保留输入给定的顺序并依据先决关系调整，未知节点或环会产生错误。RTL 本身允许寄存器和组合逻辑在不同时刻互相传递信号。这样的行为关系应由 Stage 1 的责任边或 Stage 3 的 `Obligation` 表达，只有生成或静态验收需要先准备的代码进入 `depends_on`。

| 宿主产物 | 模型和字段 |
| --- | --- |
| `plan/stage4/modules/<module>/tasks.json` | `TaskIndex`，包含 `module` 和已经排序的 `block_ids[]`。 |
| `plan/stage4/module_plans.json` | `version`、`module_order[]`、`module_plan_files[]`，每项含 `module`、`plan_file`。 |
| `plan/revisions/<revision>/plan.json` | `analysis`、`units`、`edges`、`decision`、`module_order`、`skeletons`、`indices`、`interfaces`。`skeletons[模块]` 保存完整骨架，`indices[模块]` 保存有序块 ID。 |
| `plan/stage4/planning_gate_report.json` | 通过记录包含 `version`、`status: pass`、`plan_revision`、`plan_fingerprint`、`plan_path`。未通过且尚没有 `pass` 报告时，工作流可写入 `incomplete` 或 `blocked` 和 `issues`。 |

**验收标准。** 宿主只有在 Stage 1–3 完成、排序和所需的图谱发布成功后才发布 `pass` 报告。冻结计划使用按键排序的 JSON 和 SHA-256 得到 `revision`，已有同版本文件必须与指纹相符。`--plan` 停在这里。`--generate --resume` 可以重新核对同一用例的输入和规划，再推进到生成交接。一次重规划若改变计划内容，会产生新的 `revision`。

```mermaid
flowchart LR
    Doc["S1 规格来源"] --> Req["R1 需求：采样与保持"]
    Req --> Capture["U1 责任：保存 captured"]
    Req --> Output["U2 责任：驱动 y"]
    Capture --> Save["dut / save"]
    Output --> Result["dut / result"]
    Save -->|生成和验收先决关系| Result
    Save --> Hold["hold 同一义务 ID"]
    Result --> Hold
    Hold --> Sim["capture_hold 定向仿真"]
```

这里同一需求追到两个代码块，两个块的共同义务随片段指纹进入仿真交接。夹具中 `plan/stage4/modules/dut/tasks.json` 对应下列模型。[拓扑排序](../zerorepo/rtl_impl/module_planner/utils/compact_planning.py#L162) · [冻结计划和关口发布](../zerorepo/rtl_impl/module_planner/workflow.py#L618) · [夹具的续跑检查](../tests/test_rtl_workflow.py#L131)

```json
{
  "module": "dut",
  "block_ids": ["save", "result"]
}
```

## 7. Stage 5 · 分组派发、观测契约和逐片验收

### 控制器如何构造任务

1. 从冻结骨架为每个块构造 `ExpectedContract`。关联块计划、框架、接口、宏头、原文和共同义务，并把时序块驱动的已识别线网以及显式的组合写入，加入 `combinational_outputs`。
2. 按模块内拓扑序查看候选。若前置块尚未通过，已写出的片段暂存并标记 `dependency_blocked`，记录 `waiting_on`。前置块通过后先重验已有候选。已验收记录绑定自身契约及传递前置块的代码指纹，两者匹配时可复用。
3. 对需要新写或修订且仍有预算的块，沿拓扑序切成连续组。默认最多 8 块。算法每次选择切开共同义务最少的切点，并在同分时选较大的组，组数和大小由当前候选决定。若候选分组跨过义务，派发仍保留参与角色和 `split_obligations`。例如顺序 `A,B,C,D`，共同义务由 `B,C` 承担，片段上限为 2 时，可分成 `[A]`、`[B,C]`、`[D]`。
4. 对每个可启动的组，所有组外传递依赖都必须已有验收记录。组内相依的块可一次写出，随后按先决顺序分别验收。`max_active_tasks` 限制同一轮并发的派发，模块之间仍按冻结的顺序推进。

| 任务与产物 | 字段与作用 |
| --- | --- |
| `ExpectedContract` | `block`、`source_refs[]`、`obligations[]`、`combinational_outputs[]`、`workflow_version`。`frame`、`interfaces`、`headers` 分别是模块声明框架、接口表、宏头内容的指纹。 |
| `DispatchBlock` | `id`、`output`、`binding`、`contract`、`diagnostic`。`binding` 是期望契约指纹，`output` 为 `output/<block>/fragment.v`，已有设计诊断时附失败原因和候选。 |
| `GenerationDispatch` | `dispatch_id`、`module_id`、`plan_revision`、`skill_fingerprint`、`header`、`declarations`、`blocks[]`、`obligations[]`、`split_obligations[]`、`group_reason`、`dependencies`、`interfaces`、`sources`、`requirements`、`graph_context`。`dependencies` 是组外依赖块到 `{code, fingerprint}` 的映射。 |
| RTL 候选 | 每个授权输出路径只提交对应的模块体片段。宿主在 `attempts/<id>/result.json` 保存可导入的代码文本，通过同尝试的 `request.json` 回查块 ID 和 `binding`，再按实际依赖重验。 |

### Agent 如何写片段

Agent 读取冻结的 skill 和 `input/dispatch.json`，先通读共享义务中的采样者、使用者、事件和保持周期，再按分派顺序写授权块。它可以读取已接受的组外依赖代码、规格片段、接口和宏头。生成实例块时沿用 `instance_stub` 的命名连接。写完一个片段可按 Skill 说明在同目录原子改名到最终派发路径，使宿主在超时或恢复时能够收集完整文件。模块头、共享声明和最终文件由宿主在 Stage 6 组合。[分组算法](../zerorepo/rtl_impl/module_planner/utils/compact_planning.py#L657) · [派发模型](../zerorepo/rtl_impl/module_planner/schemas/workflow.py#L125) · [派发实现](../zerorepo/rtl_impl/module_planner/workflow.py#L688) · [片段生成 Skill](../.agents/skills/rtl-fragment-generation/SKILL.md)

### 验收器如何从 RTL 取证

控制器将原始片段放进冻结的模块头和声明，补入已验收的传递依赖代码，提供接口桩与固定宏头。`checked_analysis()` 使用 Verilator 编译原始 RTL，同时用 Tree-sitter 提取结构。存在解析歧义或条件编译时，使用编译器的预处理结果及位置映射提取生效结构。冻结实例模板和候选片段采用同一编译上下文，再比较命名端口绑定。编译通过但仍无法确认结构的候选会保留，并可能进入环境阻塞。只有编译器已经确认的越权驱动等明确违规，才能在结构不全时直接产生对应设计诊断。

| `ObservedFragmentContract` 中的证据 | 字段 |
| --- | --- |
| 身份及质量 | `schema_version`、`code_fingerprint`、`analysis_mode`、`complete`、`syntax_check`、`structural_status`、`diagnostics`。 |
| 声明与上下文 | `declarations`、`declaration_sites`、`context_declaration_sites`、`functions`、`local_symbols`、`ports`。 |
| 行为结构 | `reads`、`writes`、`potential_writes`、`instances`、`processes`、`assignments`。每条 `ObservedAssignment` 有 `targets`、`reads`、`control_reads`、`conditions`、`expression`、`operator`、`process_id`、`scope`、`clock_events`、`line`。 |

| 逐片验收项 | 标准与典型诊断 |
| --- | --- |
| 文件范围、编译 | 模块体片段通过编译，且无额外 `module/endmodule`。编译器指出的源码错误作为修订诊断。 |
| 共享信号的写 | 观测驱动和潜在驱动不能超出允许的共享写入。`required_writes: null` 表示 `writes` 中的每一项都须观察到，显式列表只要求其中列出的写入。 |
| 共享信号的读 | 共享读信号须在块的许可范围内，块自身可写信号、常量和已声明时钟复位事件允许隐式读取。`required_reads` 的每一项必须在实际读信号或赋值事件中观察到。 |
| 声明及辅助逻辑 | 块内可有局部符号，但不能重新声明共享信号。`function` 块须有函数实现。 |
| 时钟和复位 | 按实际赋值进程逐一比对边沿集合。受 `combinational_outputs` 约束的驱动要求无时钟事件，其余共享驱动使用块声明的事件。异步复位边沿匹配时，具体复位值仍由适用仿真义务取证。 |
| 实例绑定 | 仅实例块可生成实例。标准化后的实例模块名、实例名、每个命名端口及表达式必须与冻结的 `instance_stub` 一致。 |
| `fragment` 义务 | 当前独立检查支持 `required_reads`、`required_writes`、`clock_events`。Stage 3 按同一清单检查计划。修订耗尽后仍无法执行的检查可保留原义务并转入验证，标记 `evidence_required`。 |
| 条件必读 | `required_reads_by_macro` 为对应公开宏声明定义和未定义两种情况下的必读信号。宿主使用 Verilator 对固定头文件的预处理结果选择实际分支。 |

验收通过的 `AcceptedFragment` 含 `status: accepted`、`input_fingerprint`、`expected`、`observed`、`code_fingerprint`、`attempt_id`。面向人阅读的 `.v` 与同名 `.json` 位于 `generate/fragments/<module>/`，验收状态位于 `plan/state/native/fragments/`。已接受代码另外以 `generate/revisions/<revision>/fragments/<module>/<block>/<digest>.v` 归档。模块汇总 `generate/metadata/fragments/<module>.json` 会列出已接受指纹、缺失、拒绝或依赖阻塞，以及适用的预算耗尽标记。[观测模型](../zerorepo/rtl_impl/module_planner/schemas/observed.py) · [编译与解析](../zerorepo/rtl_impl/module_planner/utils/compiler_check.py#L264) · [片段结构检查](../zerorepo/rtl_impl/module_planner/agents/stage5_agent.py#L30) · [验收和复用](../zerorepo/rtl_impl/module_planner/workflow.py#L744)

### 例子 · 一次派发超时，但 `result` 已写完

```mermaid
flowchart LR
    Dispatch["派发 save 和 result"] --> Partial["超时，只写完 output/result/fragment.v"]
    Partial --> Waiting["保留 result 候选，等待 save 验收"]
    Waiting --> Retry["第二次只派发 save"]
    Retry --> SaveOK["验收并保存 save"]
    SaveOK --> Recheck["用 save 的代码重验原 result 候选"]
    Recheck -->|通过| Assemble["按 save、result 的顺序组合"]
    Recheck -->|有设计诊断且预算允许| Repair["只派发仍需修订的块"]
```

在这个例子里，`result` 第一轮就生成，但当时编译上下文还缺少已验收的 `save`。第二轮 `save` 通过后，控制器重新用其指纹和代码验收原来的 `result`。因此实际调用两次，`save` 计两次尝试，`result` 计一次。假如 `save` 写成 `negedge rst`，则 `save` 自己未过关，`result` 继续等待。[部分输出回归](../tests/test_rtl_workflow.py#L180) · [负例回归](../tests/test_rtl_workflow.py#L223)

## 8. Stage 6 · 组合、快照与独立验证

### 逐模块组合与验收标准

`_assemble()` 在当前模块内调用 Stage 5，再完成该模块的 Stage 6，然后继续下一个模块。所需块都为 `accepted` 时，宿主按索引依次拼接 `header`、`declarations`、各块 RTL 和 `endmodule`。仓库级逐模块编译时，其他模块可用冻结的接口桩参与检查。完整层次的行为由下游验证器运行。

| 组合验收项 | 通过条件 |
| --- | --- |
| 模块、端口、组合编译 | 只含当前预期模块，组合后的端口等于冻结骨架，整体编译与结构提取通过。 |
| 实例齐备 | 组合后仍可观察到架构要求的生成子模块实例。各实例块的端口表达式已在 Stage 5 对照冻结绑定。 |
| 声明与驱动 | 共享声明没有冲突。同一个信号的重叠位区间不能由不同进程驱动。检查使用实际赋值和 `process_id`，可以发现同一个片段内两个进程重复驱动。 |
| 时钟与复位 | 组合后共享赋值的事件集合仍与块计划一致，组合驱动对应无时钟事件。 |
| `assembly` 行为义务 | 当前实现用 `assembly_structure` 绑定已通过的组合结构证据。报告记录模块、义务 ID、检查 ID 和所用片段指纹。其他无法取证的 `assembly` 检查会产生诊断。 |
| `verification` 行为义务 | 组合时为每项义务打包模块、角色、来源、行为说明、假设、检查 ID 和各参与片段指纹，交给完整设计的验证阶段。 |

失败的组合会写出 `generate/metadata/partial/<module>.v`。宿主尝试用诊断中出现的信号名定位计划写入块，在 `plan/state/native/assembly_repairs/<module>.json` 保留片段指纹、代码和问题。受影响片段的旧代码候选被排除，后续通过 Stage 5 修订。若存在组合问题且已找不到可重新派发的相关片段，`AssemblyRejected` 可触发一次骨架重规划，诊断传入该模块的 Stage 3 任务。新计划下，契约及依赖均可校验的片段可以复用。缺片或工具阻塞分别沿生成未完成或环境阻塞路径处理。[组合与局部修订](../zerorepo/rtl_impl/module_planner/workflow.py#L897) · [一次骨架重规划](../zerorepo/rtl_impl/module_planner/workflow.py#L1081) · [组合结构检查](../zerorepo/rtl_impl/module_planner/agents/stage6_merge_agent.py#L22)

### 产物模型与发布门槛

| 宿主产物 | 字段与发布条件 |
| --- | --- |
| `generate/metadata/assembly_report.json` | `modules` 是模块名到 `{issues, observed, fragments}` 的映射。`fragments` 按组合顺序列出块 ID。`obligation_results` 用 `<module>/<obligation_id>` 索引有独立结构证据的义务。 |
| `generate/metadata/assembly_handoff.json` | 完整交接使用 `AssemblyHandoff`。`schema_version`、`run_id`、`plan_revision`、`plan_fingerprint` 标识运行与版本，`status` 为 `ready`。`module_order`、`accepted_fragments`、`report_path` 记录模块顺序、各片段及契约指纹和报告路径。 |
| `AssemblyHandoff` 的文件和证据 | `snapshot_path`、`files`、`snapshot_fingerprint`。`files` 是相对文件名到内容 SHA-256 的映射，`snapshot_fingerprint` 是整份文件映射的指纹。`pending_verification_obligations` 收集待仿真的义务，`unresolved` 在完整交接中为空。 |
| 未完成交接 | `incomplete` 或 `blocked` 使用简化记录，包含 `schema_version`、`status`、已有的 `plan_revision` 和 `unresolved`。缺片、预算用尽等属于未完成。模型连接、编译器环境、必需图谱等问题可形成环境阻塞。 |
| `generate/metadata/stage6_merge.json` | `PipelineResult` 记录 `schema_version`、`task_id`、`module_order`、`module_files[]`、运行状态等字段。`ModuleResult` 可回查模块文件，直接入口继续系统调试时可填写 `system_debug` 和 `latest_system_debug`。 |

全部模块通过后，宿主把 `.v` 与适用的公共头写入 `generate/snapshots/<revision>/first/rtl/`，先完成快照目录，再原子发布交接。已存在的首份快照必须与本次组装的文件及指纹一致。`ready_snapshot()` 核对规划关口、运行身份、冻结计划指纹、固定快照路径和完整文件清单，也拒绝文件别名和不符合预期的条目。批次的 `_verify` 使用校验后的快照副本。`generate/rtl/` 是既有系统调试入口使用的工作输出目录，直接通过 `main.py --generate` 停在交接，省略 `--plan` 和 `--generate` 可继续进入系统调试。[完整交接模型](../zerorepo/rtl_impl/module_planner/schemas/workflow.py#L171) · [快照校验](../zerorepo/rtl_impl/module_planner/workflow.py#L128) · [批次终验](../zerorepo/experiments/runner.py#L1032)

### 模块批次的首验、修复和终验

原生 RealBench 模块批次先验证冻结的首份 RTL。首验失败或组装存在未解决问题时，批次从该快照和首验报告启动功能调试。`adaptive_v2` 默认最多验证 30 份修订候选，较小的 `rtl_debug.max_trials` 设置仍然生效。首验和独立终验分开记录，`verification/native_repair.json` 保存修复结果和实际轮数。终验使用调试后端接受的 RTL 副本。组装完整且首验通过时直接进入独立终验。历史批次只有首验失败记录时，可用 `resume --recover-native` 从同一份 RTL 和基准报告补续功能修复。[批次修复入口](../zerorepo/experiments/native_module_repair.py)

模块有冻结计划时，Stage 5 的尝试或时间预算耗尽、或组装局部修订耗尽，控制器会发布 `degraded` 交接。降级快照保留已验收片段和可组合的未验收候选，标记缺块以及原始诊断，并由原有 RealBench 验证及功能修复流程接管。只读诊断计入运行活动，已验证的候选修订单独计数。功能修复达到自身时限时，最后接受的候选仍可进入独立终验。无改动的降级快照即使碰巧通过基准，批次也会记录生成缺项尚未解决。

Stage 1 至 Stage 3 的规划检查耗尽常规尝试时，每个任务还有最多两次针对检查反馈的修订机会。额外派发写入原检查点，并共享一份单任务时限。架构选择仍无法通过时，可以重新校验单顶层方案。骨架校验可以利用公开规格明确给出的组合信号和唯一驱动者复核存储归属。原生 RealBench 模块仍无法冻结计划时，控制器使用已经核验的公开接口和原诊断发布声明版 `degraded` 快照，由功能修复实现模块体并独立终验。Stage 6 对可归因到片段的组装失败最多记录两轮局部修订，共用片段的生成预算。

Stage 5 编译通过但 AST 结构待确认时，控制器用编译证据复核结构，保留原候选，并为相应片段提供最多两轮单块结构修订。复核和修订仍无法取得完整结构证据时，RealBench 模块沿用降级交接，并优先保留已通过编译的候选。Stage 6 在组装后遇到同类问题时，只对可定位到片段的诊断尝试局部修订，并记录未确认的组装证据。编译器启动、文件或依赖等环境故障继续保留可恢复的中断状态。

启用功能修复的原生仓库级实验在生成预算耗尽后继续处理其余模块，优先尝试包含保留候选的完整层次。若整仓编译未过，再尝试已验收逻辑和冻结实例连接构成的骨架。只有通过整仓编译的快照才以 `degraded` 交给验证和修复。无法编译的草稿和诊断保存在 `generate/metadata/partial/`，可定位到顶层的编译错误沿用一次骨架重规划。此路径使用 Stage 2 已选定的层次。

要求独立证据的行为义务在初验、修复候选验证和终验中使用同一套可信检查。E203 IFU 的 `jalr-read-once` 和 `icb-cmd-stable-until-accepted` 由定向仿真提供证据。尚无用例或无法绑定候选信号时标为 `pending`。基准单独通过仍不能满足这些必验义务。

### 基准结论和单项行为义务如何取证

```mermaid
flowchart TD
    Plan["规划关口 pass"] --> Gate["片段与组合检查"]
    Gate -->|缺片、设计诊断或环境问题| Pending["保留 incomplete 或 blocked 记录"]
    Gate -->|通过| Handoff["ready 交接与快照指纹"]
    Handoff --> Verify["验证器运行相同快照副本"]
    Verify --> Eval["整套基准的 evaluation.status"]
    Verify --> Checks["各义务的检查记录与证据"]
    Handoff --> Match["匹配快照、模块、义务、检查及片段指纹"]
    Checks --> Match
    Match -->|证据匹配| Confirmed["义务 pass 或 fail"]
    Match -->|无匹配证据| Unconfirmed["义务 pending"]
```

独立验证走 RealBench 仿真或仓库任务的 `verify_system`。控制器在 `evaluation.json` 保存基准 `status`、`snapshot_fingerprint` 和 `obligations[]`。单项义务要有同一快照下的明确 `pass` 或 `fail` 和证据，且 `(module, obligation_id, check_id)` 及参与片段指纹全部匹配。整体基准结果来自自己的评测，单项义务证据来自相应检查。以 `capture_hold` 为例，定向仿真先使输入在采样沿被捕获，再改变输入并关闭使能，检查输出是否继续保持旧值。这个测试能区分 `assign y = captured;` 和直接读取 `a` 的错误实现。[验证器适配](../zerorepo/experiments/verification.py) · [义务证据关联](../zerorepo/experiments/verification.py#L314) · [定向保持仿真](../tests/test_rtl_workflow.py#L255)

| 要确认的结果 | 检查位置 |
| --- | --- |
| 规划通过，可进入生成 | `planning_gate_report.json` 的 `status: pass`。 |
| 已交付首份完整候选 | `assembly_handoff.json` 的 `status: ready`，且快照清单通过校验。`incomplete` 表示关口未完成，`blocked` 表示环境阻塞。 |
| 候选通过现有基准 | 批次验证报告 `evaluation.json` 的 `status: pass`，并核对其中的 `snapshot_fingerprint`。 |
| 特定时序义务经过验证 | 查看 `evaluation.json` 的 `obligations`。只有与快照、片段及检查 ID 匹配的独立证据才能将义务记为 `pass` 或 `fail`。 |

## 9. 图谱、预算和续跑

控制器在 Stage 1 发布需求、责任和有向依赖，在 Stage 2 发布选中的模块，Stage 4 再发布版本对应的块计划。通过验收的片段补充实际读写和驱动。计划边 `PLANNED_READ`、`PLANNED_DRIVE` 和观测边 `READS`、`DRIVES` 各自指向信号。每项事实记录 `uid`、`identity`、`kind`、`source`、`module`、`block`、`revision` 和 `status`。访问按仓库、运行和规划版本限定，候选和失效片段的事件写入 `fragment_history/`。

启用 `rtl_kg` 后，`required` 模式在服务不可用时阻塞，`optional` 模式记录降级并沿用冻结输入。关闭图谱时直接使用普通任务上下文。原始策略预载最多 8 条事实，通过只读 MCP `planning_facts` 按 `kind` 查询最多 30 条。Stage 5 的块范围包含本次派发、组外依赖和共享义务中的参与块。[图谱发布与授权](../zerorepo/rtl_impl/kg_agent/planning_graph.py) · [工具参数与排序](../zerorepo/rtl_impl/kg_agent/task_view.py)

### 仓库任务的知识图谱策略

只有 `rtl_flow=repo` 且使用 `codex` 的 `adaptive_v2` 规划器时，才会采用新策略。以下配置合并到已有配置项中，保留原有的数据库连接参数。切换策略或非默认限额时使用新的任务目录，避免混用冻结计划。

```yaml
rtl_kg:
  enabled: true
  mode: required
rtl_module_planner:
  runtime: codex
  method: adaptive_v2
  knowledge_graph:
    strategy: retrieval
    preload_limit: 8
    query_limit: 30
    max_trace_depth: 2
```

| 策略 | 预载和查询 | 接口检查 |
| --- | --- | --- |
| `legacy`（默认） | 沿用原始排序、授权和单个工具 | 沿用原流程 |
| `retrieval` | 按模块或派发块的责任筛选直接依赖，提供溢出索引和 5 个专用工具 | 沿用原流程 |
| `semantic` | 在检索优化基础上将跨模块信号契约交给规划器和生成器 | 在接口冻结前核查明确约束，装配后核查实际绑定和语义风险 |

新策略按生产者、消费者责任定位依赖，优先考虑已知冲突、强依赖和跨时钟关系。`graph_context` 默认限制为 8 条，`graph_index` 列出其余相关依赖的标识。语义模式下的 `signal_contracts` 单独占用上下文，规划时覆盖整个模块边界，生成时随预载选取。预载和每页查询上限均可设为 1–30，追踪深度为 1–2。原有 `planning` 和 `generation` 开关各自生效。固定接口模块、直接生成和系统调试的工具保持原样。

| MCP 调用示例 | 返回内容 |
| --- | --- |
| `planning_facts()` | 当前模块、责任编号与可见类别计数。可组合 `kind`、`signal`、`responsibility_id`、`block_id` 和 `direction` 过滤 |
| `get_module_dependencies(direction="upstream")` | 当前责任直接消费的信号。另支持 `downstream` 和 `both` |
| `get_signal_contract(signal="start_dat")` | 端点、声明、协议和来源。内部信号可查可见块的计划读写及已验收读写 |
| `get_related_requirements(responsibility_id="U5")` | 已授权的关联需求和任务内来源摘录 |
| `get_neighbor_implementation(module="dat_serial", signal="start_dat")` | 一跳相邻端口的声明和已验收读写摘要，不含对端代码 |
| `trace_signal_dependency(signal="decode_meta", direction="upstream", depth=2)` | 可见范围内的计划或观测路径。块级计划只表示可能的读写关系 |

返回 `next_offset` 时可用 `offset` 续查。`invalid_kind` 和 `invalid_arguments` 提供纠正信息，`no_match` 表示当前授权范围内该页为空，`unavailable` 表示图服务异常。宿主绑定仓库、运行和版本。成功查询的缓存仅在当前派发会话内复用。`plan/state/native/kg/receipts/` 保存预载、参数、状态、分页和缓存命中信息。

### 仓库级接口协同与冲突处理

新建的 Codex 仓库级 `adaptive_v2` 任务默认启用 `rtl_module_planner.repo_coordination`。该开关独立于图谱开关与检索策略。设置为 `false` 可关闭。既有任务按原标记与 Skill 快照续跑。详见[改动与离线验收](rtl_agent_planning_generation_plan.md)。

- Stage 3 的叶模块接口和普通骨架都使用 `rtl-skeleton-planning`。规划结果可以用 `evidence.paths` 说明直接路径、等价实现、缺失或未知，用 `evidence.protocols` 提供共享编码、字段与握手。图谱采用 `semantic` 时还可使用 Stage 1 的依赖边语义。
- Stage 4 检查实际父子连线、端口和协议。在 `plan/stage4/planning_gate_report.json` 查看 `interface_status` 和 `interface_checks`。已确认的冲突阻止冻结。证据不足的项目保留为 `pending`。冻结计划包含协议定义与版本，生成任务直接获得所需定义，不占图谱预载限额。
- Stage 5 若接口确实无法承载需求，在授权输出中单独写一行 `// KG_CONFLICT {"signal":"payload","missing":"no write data path","requirement":"R8","source_ref":"S3","quote":"exact specification excerpt"}`。示例中的编号与引文应替换为当前任务的真实证据。宿主在该次尝试的 `interface_conflicts.json` 中记录报告和归因。被确认的 `PLAN_CONFLICT` 和冻结前的确定冲突共用局部修订流程。每组最多修订一次，保留公共接口和状态归属。`EVIDENCE_MISSING` 不触发自动重规划。
- Stage 6 将协议检查写入 `generate/metadata/protocol_checks.json`。有语义契约时使用 `generate/metadata/interface_consistency.json`。遗留冲突或仍含 Agent 报告的候选不能标记为 `ready`。对未确认的时序和数据来源，组装读写记录只提供补充证据。关闭协同时，原有 `semantic` 检查仍保留，报告不会自动改变规划。

#### 从骨架连线补全共享协议

Stage 4 用 Verilator 展开父模块的声明和实例模板，按父模块和实际网络名归组。对于等宽直连、只有一个输出驱动的兄弟实例，`shared_protocols[].binding` 记录生产端和所有消费端的实例名与端口名。即使 Stage 1 漏掉依赖边，或者两端端口名不同，相关任务也能获得同一版本的协议。原始责任边保留在 `edges` 中。同一网络有多个消费端时，已有边的时钟、采样和保持要求保留在各自的 `edge_contracts` 中。

生产端已给出明确有效电平、消费端缺少极性信息时，Stage 5 同时收到生产端引用的规格片段。带解释的 `unknown` 也按未知处理。明确相反的有效电平会阻止冻结。反相、切片和拼接不直接传播协议。多驱动或同一模块端口在不同实例中接到不同网络时，保留 `ambiguous_binding` 待核查。Stage 6 在组装报告里找不到消费端的读取或时钟事件时，记录 `unobserved_consumer`，供验证时核对。读写记录无法证明复位优先级、释放时序或取消行为正确。

可对已有工作目录执行 `python scripts/replay_rtl_coordination.py --workspace <workspace> --signal software_reset_request`。回放校验原始计划指纹，用临时目录重新展开骨架，不改写原计划。`direct_nets` 统计可归组的直连网络，`unmatched_nets` 统计其中没有精确匹配责任边端口的网络。抽象总线可能在骨架中拆成多根线，因此该计数不能直接当作遗漏的功能需求数。

### 状态与续跑

| 状态或预算 | 判断与续跑方式 |
| --- | --- |
| 运行输入变化 | 续跑核对规格、接口、公共头、运行时有效配置和本次保存的 Skill。`planning_native_v1` 和 `planning_compact_v3` 分开保存，切换运行时应使用新目录。 |
| 已验收规划或片段 | 接续时直接校验并复用完整冻结计划，未完成的规划按任务输入与结果指纹复用。片段检查当前期望契约和传递前置代码的指纹，并核对接受过的代码文件。相关输入改变时按新上下文重验。 |
| 尝试中断 | 如果有尚登记为运行中的尝试，宿主检查进程身份、停止残留进程，收集清单中已完整写出的输出并结算时长，再尝试导入。 |
| 次数和时间 | 默认每个逻辑任务最多 3 次、累计活动时间 1800 秒。生成按 `stage5/<module>/<block>` 计数。同组的一次实际调用对每个块各计一次。多块派发另设单次上限，取单块时间预算的三分之一，且受各块余量和批次截止时间约束。整组超时且零交付时，下次将分组上限缩至超时组的一半。宿主重验候选不消耗代理尝试。 |
| 已交付，验证中断 | 续跑核对 `ready` 快照，验证阶段可直接使用快照恢复。完整 RTL 始终按首份候选身份回查。 |

同目录继续使用 `--resume`，会继承已有尝试和时间记录。若希望修改规格、接口或运行时配置再运行，则新开用例目录。[预算与尝试恢复](../zerorepo/rtl_impl/module_planner/workflow.py#L176) · [输入身份检查](../zerorepo/rtl_impl/module_planner/workflow.py#L990) · [批次续跑](../zerorepo/experiments/continuation.py) · [规划版本](../zerorepo/rtl_impl/planning_version.py)

原生模块批次修复宿主检查器后，可以用 `resume --batch <批次ID> --recover-native` 接续已有冻结计划且交接未完成的失败项。恢复使用原 attempt。旧版整组派发若用完整个单块时间预算且零交付，受影响的块获得一次额外额度，大小为原单块时间预算的一半。历史时长与尝试次数仍累计。额度与来源记录在 `plan/state/native/stage5_recovery.json`。

若必需片段仍因生成预算耗尽阻塞，显式加 `--recover-stage5-singles` 可给已标记的块各补一次单块派发，额度为原单块时间预算的一半。额度、块和原阻塞原因写入 `plan/state/native/stage5_single_recovery.json`，普通接续沿用记录。重启时没有交付文件的 Stage 5 中断会累计实际用时。控制器负责满足只有结构组装义务、无读写的集成块。

启用了功能修复的原生仓库实验也支持对冻结计划下的生成失败执行 `resume --recover-native --run-ids <运行ID>`。加 `--recover-stage5-singles` 时，可通过 `plan/state/native/recovery_contract_amendment.json` 提交绑定原计划指纹的局部读契约修订，并将缺少实现的片段级义务转入必验时序验证。旧计划及片段记录保留，已有候选按修订后的契约复验。

以下路径相对用例根目录，批次中的用例根目录是该 attempt 的 `workspace/`。

| 路径 | 内容 |
| --- | --- |
| `plan/sources/index.json` | 来源 ID、原始规格和图片指纹。 |
| `plan/stage1/{spec_analysis,responsibility_units,responsibility_graph}.json` | 需求、责任及有向依赖。 |
| `plan/stage2/architecture.json` | 固定边界，或候选、复核排序、淘汰原因和选中方案。 |
| `plan/stage3/modules/<module>/skeleton.json` | 模块接口、共享声明、代码块和行为义务。 |
| `plan/stage4/planning_gate_report.json`、`plan/revisions/<revision>/plan.json` | 规划验收报告及冻结计划。 |
| `plan/state/native/attempts/<id>/` | 请求、候选、运行状态、时长与诊断，原生调用还可查会话事件和用量。 |
| `generate/fragments/<module>/<block>.v`、同名 `.json` | 已验收片段及其预期与观测契约。 |
| `generate/metadata/fragments/<module>.json` | 逐块生成状态及失败诊断。 |
| `generate/metadata/assembly_report.json`、`assembly_handoff.json` | 模块组合证据、待验证义务及快照交接。 |
| `generate/snapshots/<revision>/first/rtl/` | 首份完整候选及适用的公开宏头文件。 |

批次的独立验证报告通常位于 attempt 的 `verification/final/result/evaluation.json`。恢复验证时可能写到新的 `final-resume-*` 目录，以运行状态中的 `evaluation_file` 为准。[实验运行器](../zerorepo/experiments/runner.py#L1051)

## 10. 怎样启动

省略运行时配置时，新建的模块级任务默认使用 Codex 和 `adaptive_v2`。仓库级原生任务需要显式设置 `runtime: codex`。下面列出默认预算值，可以合并进现有的 `rtl_module_planner` 段。运行需要 Codex CLI、Verilator、Linux bubblewrap 和已配置的 Responses 提供方。启用规格图片时需要支持视觉输入的模型。若配置要求图谱，图谱服务也须通过预检。[配置示例](../configs/zerorepo_config.yaml#L75) · [运行参数与预检](../specs/001-rtl-workflow-orchestration/quickstart.md)

```yaml
rtl_module_planner:
  runtime: codex
  native_runtime:
    max_active_tasks: 1
    max_fragments_per_dispatch: 8
    max_attempts_per_task: 3
    task_timeout_seconds: 1800
```

从仓库根目录执行。先把 `RTL_NATIVE_CONFIG` 指向已启用原生运行时的 YAML。以下两条命令先检查任务、流程和依赖，移除 `--dry-run --json` 后执行生成与独立验证。

```bash
export PATH="$PWD/.hdl-tools/bin:$PATH"
RTL_NATIVE_CONFIG=/path/to/rtl-native-config.yaml

# 模块级
.venv-rtl/bin/python scripts/run_rtl_experiments.py run \
  --benchmark realbench --tasks module:sd_crc_7 --agents zerorepo \
  --rtl-flow module --repeats 1 --max-active-runs 1 \
  --config "$RTL_NATIVE_CONFIG" --dry-run --json

# 仓库级
.venv-rtl/bin/python scripts/run_rtl_experiments.py run \
  --benchmark rtl_dataset --tasks aes_cipher_top --agents zerorepo \
  --rtl-flow repo --repeats 1 --max-active-runs 1 \
  --config "$RTL_NATIVE_CONFIG" --dry-run --json
```

若只想检查仓库级规划，可以从 `main.py` 停在 Stage 4。确认后，在同一命令中把 `--plan` 换成 `--generate --resume`，沿用相同用例目录推进到 Stage 6。模块级直接走 `main.py` 时，还需要 `--rtl-flow module`、`--rtl-task-context` 以及与该上下文匹配的受信验证描述符 `ZEROREPO_RTL_MODULE_DESCRIPTOR`，RealBench 批次会为作业准备这些输入。[主程序参数](../main.py#L104) · [模块验证上下文](../zerorepo/experiments/module_context.py#L80)

```bash
.venv-rtl/bin/python main.py \
  --phase rtl_planner --rtl-flow repo --plan \
  --rtl-spec /path/to/design/spec.md --rtl-top-module my_top \
  --repo ./rtl_experiments/my-design \
  --checkpoint ./rtl_experiments/my-design/plan/state/kg \
  --rtl-output-dir ./rtl_experiments/my-design \
  --config "$RTL_NATIVE_CONFIG"
```

批次中断后可以用 `scripts/run_rtl_experiments.py resume --batch <批次ID> --config "$RTL_NATIVE_CONFIG"` 恢复未完成项，也可以先加 `--dry-run` 查看将要恢复的作业。[验收与恢复命令](../specs/001-rtl-workflow-orchestration/quickstart.md)

## 11. 两条路径的实际验收结果

| 路径与用例 | 规划和组合报告 | 首份完整候选的独立验证 |
| --- | --- | --- |
| 模块级 `sd_crc_7`，`20261210T080229Z_5b58fb42` | 固定目标模块，冻结的块顺序为 `U2 → U3 → U1`，前两个块为组合，`U1` 为时序。3 个片段通过并发布 `ready` 快照。 | RealBench **通过**，539 个样本，0 失配。报告中的 8 个单项仿真义务均为 `pending`。`T038` 已完成。 |
| 仓库级 `aes_cipher_top`，`20261210T092138Z_7dc587e5` | 3 个候选，选中后按 `aes_sbox → aes_cipher_top` 推进。共 20 片通过并发布 `ready` 快照，组合义务 `obl_sbox_assembly` 有 `pass` 记录。 | 现有基准 **失败**，`text_out` 287 次失配，`done` 12 次失配。报告中的 9 个单项仿真义务均为 `pending`。`T039` 仍未完成。 |

AES 同一快照的补充仿真通过了异步低有效复位、11 周期完成、输出保持和 3 组 OpenSSL 对照密文检查。现有基准的首个 `text_out` 失配发生在 15 ps，任务记录指出参考输出此时为 `63636363636363636363636363636363`，而公开规格第 6、7.1 节要求复位时该寄存器清零。当前仓库级验收仍以原有基准 `fail` 记录，`T039` 等待公开规格与基准判定口径统一。历史快照和报告可在本地 `rtl_experiments/native-workflow-acceptance/` 按上述批次 ID 查阅。[任务与验收记录](../specs/001-rtl-workflow-orchestration/tasks.md) · [功能规格与成功条件](../specs/001-rtl-workflow-orchestration/spec.md)

回查一份候选时，先读 `planning_gate_report.json` 的版本，从对应 `plan.json` 找模块、块索引和义务，再打开 `assembly_handoff.json` 核对片段指纹与快照指纹。最后用相同快照指纹关联验证报告。归档样例保留了这些关键文件，完整运行目录还可沿片段的 `attempt_id` 查到派发请求和观测证据。
