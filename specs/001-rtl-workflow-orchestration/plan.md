# Implementation Plan — 成熟代理驱动的 RTL 规划与生成

**Branch** `main`（当前检出） · **Spec Kit 功能** `001-rtl-workflow-orchestration` · **Date** 2026-12-09

**Input** [功能规格](spec.md)

## Summary

在既有 RTL 规划入口加入可显式启用的 Codex 路径。Stage 1–3 调用原生代理分析规格、提出规划与生成骨架，Stage 4 由控制器独立验收并冻结块计划与跨块义务。Stage 5 由 Skill 引导 Codex 在单个模块内按授权清单分片生成，控制器依据独立编译和 AST 证据逐片验收。Stage 6 统一组装与检查，将首个完整候选交给现有验证器。现有知识图谱为两个阶段提供可追溯的上下文。现有默认入口和历史批次继续走对应的旧实现。配对实验、方法消融、调试重构与其他运行时接入列为后续工作。 [调研与决策](research.md)

## Technical Context

| 项目 | 选择 |
| --- | --- |
| Language/Version | 仓库要求 Python 3.11 及以上，本地 RTL 环境为 Python 3.12；候选使用现有 Verilog/SystemVerilog 工具链。 |
| Primary Dependencies | 原生 Codex CLI 和受管 Responses 提供方，复用 bubblewrap 隔离、Pydantic、Verilator、tree-sitter-verilog、现有可选或必需模式的 Neo4j/KG MCP。 |
| Storage | 每个用例写独立文件产物和原子状态记录。新运行按输入与规划版本存储候选、契约、报告及首版快照。Neo4j 提供当前可查询视图。 |
| Testing | pytest 离线回归和伪运行时注入；编译、AST、图谱和故障恢复测试；一个 RealBench 模块用例与一个仓库级用例通过原验证器。 |
| Target Platform | 现有可运行 Linux 隔离工具和 RTL 工具链的开发或实验主机。 |
| Project Type | 既有 Python CLI 和 RTL 规划模块的增量重构。 |
| Performance Goals | Stage 4 零代理调用。同轮片段共享模块上下文。已验收片段及仍有效的候选恢复时优先复用；以配置限制派发规模、并发和累计尝试。调用数与逐块重试可查。 |
| Constraints | 外部代理读取授权投影和只读 Skill，在本次清单授权的各块目录写产物。真实凭据、目标参考实现和私有验证输入留在宿主侧。候选接受只由控制器决定。 |
| Scale/Scope | 首版覆盖模块级及仓库级 Stage 1–6。Stage 5 的一次派发只覆盖一个模块，默认最多 8 个片段。并发派发须具备已验收的组外先决条件，且可写块集合互不重叠。 |

## Constitution Check

前置检查通过。项目 constitution 是未填写的模板，没有生效的项目原则或额外限制。设计遵循本功能规格和仓库已有的任务输入隔离、版本保护、可恢复验证及下游边界。

Phase 1 复核通过。旧版与新运行的入口选择、持久化版本和续跑均显式区分。新运行按派发清单约束可写范围，由控制器逐片验收并持久化状态。Skill 以项目文件随运行冻结，首版沿用已有运行、图谱和验证服务。 [项目 constitution](../../.specify/memory/constitution.md) · [工作流入口契约](contracts/workflow-cli.md) · [代理与产物契约](contracts/runtime-artifacts.md)

## Project Structure

### Documentation (this feature)

```text
specs/001-rtl-workflow-orchestration/
├── spec.md
├── plan.md
├── research.md
├── data-model.md
├── quickstart.md
└── contracts/
    ├── workflow-cli.md
    └── runtime-artifacts.md
```

### Source Code (repository root)

```text
.agents/skills/rtl-fragment-generation/SKILL.md
main.py
scripts/run_rtl_experiments.py
zerorepo/
├── experiments/
│   ├── adapters.py
│   ├── config.py
│   ├── continuation.py
│   ├── runner.py
│   └── verification.py
└── rtl_impl/
    ├── planning_version.py
    ├── port_contracts.py
    ├── reference_isolation.py
    ├── codex_debug/
    │   ├── provider.py
    │   ├── provider_bridge.py
    │   └── local_bridge.py
    ├── kg_agent/planning_graph.py
    └── module_planner/
        ├── planner_runner.py
        ├── workflow.py
        ├── runtime.py
        ├── schemas/
        └── utils/
tests/
```

**Structure Decision** — 新的控制器与 Codex 任务调用位于现有 `module_planner` 包。主入口沿用 `PlannerTaskInput`、用例路径和输出消费方式，按配置选择 Runner。共用阶段输入准备、纯检查函数和现有产物工具；旧 Stage Agent 的模型请求循环继续服务旧运行。批次层负责命令适配、版本检查与独立验证调用。

### Stage design

| 阶段 | 原生代理任务 | 控制器和验收 |
| --- | --- | --- |
| 1 规格与责任 | 输出带来源的需求、责任、关系和必需的行为义务；对未纳入的相关来源说明原因。 | 冻结公开输入和接口，从原文范围生成可核对的来源索引；校验覆盖记录、引用、状态所有权和依赖依据。 |
| 2 架构 | 仓库模式提出至少两个不同候选，边界固定时报告限制。 | 校验必需约束，按统一计分选择；固定模块模式建立单目标记录，固定依赖保持外部输入。把选择及理由写入工件。 |
| 3 骨架 | 按模块输出共享声明和功能块，关联责任、读写、时序和规格。 | 复用接口、声明和驱动检查；验证弱化或拆分的边界义务；无歧义格式由程序规范化，结构违规只修订相关实体。 |
| 4 冻结规划 | — | 检查来源至代码块的完整映射、所有权、边界和生成先决条件，冻结稳定拓扑顺序及共享义务的参与块与角色。仅在检查通过后发布规划清单及其指纹。 |
| 5 生成 | 按只读 Skill 理解共享义务；一次调用为清单中每个块分别写 module body 片段。修订沿用同一 Skill 和受影响的块清单。 | 为每块准备契约，按模块内分组派发；导入独立文件并按依赖逐片检查。记录完整、缺失、依赖阻塞和失败片段，仅发布经验证的片段。 |
| 6 组合 | 必要时受控修订受影响片段；若确认规划冲突，则由控制器触发对上游计划的有界修订。 | 按顺序拼装，独立检查接口、驱动、时钟、依赖和适用的集成义务；重新检查修订片段，冻结首个完整 RTL。保留缺片等诊断供续跑。 |

候选评分使用同一个冻结责任图。按责任分组、模块层次和接口连接识别重复方案。先排除缺少必需责任、违反所有权或拆分约束、层次不可构建的候选。对剩余候选记录跨模块强/控制/数据边的权重和（8/3/1）、最大模块复杂度（模块负责的责任数加拥有的状态数）和去重后的跨模块接口连接数，按该顺序及候选 ID 确定最终选择。强耦合边在两端必须同属一个模块的情况下直接拦截；有规格依据、明确所有者及可检查边界义务的拆分仍计入代价。编码权重和评分版本，便于复算及后续调整。

### Stage 5 dispatch and recovery

1. **冻结共同义务。** 规划记录义务 ID、规格出处、参与块及角色、采样或握手事件、保持或时延边界、假设和验证阶段。使用生成先决条件做拓扑排序，允许行为关系描述反馈或握手。
2. **建立授权清单。** 适合一次派发的模块使用全模块块清单。大型模块从稳定拓扑序列前端取连续分组，在规模上限内选择切断共享义务最少的边界；同分取最长组。受上限切开的共享义务提供给各相关组，并记录切分理由。组外先决条件验收后才能派发。控制器为清单锁定写入范围、验收依赖指纹和剩余预算。
3. **调用只读 Skill。** 将项目自带的 `rtl-fragment-generation` Skill 冻结为运行输入，明确引导 Codex 读取清单、共享义务和各块契约，在授权目录写独立片段。一次清单对应一次有时限的 Codex 调用。验收时从同一清单识别产出的文件、缺失文件和越界文件。
4. **逐片验收和恢复。** 调用结束后，以冻结拓扑顺序验证片段及其具体依赖。保留已通过的独立片段；若其依赖缺失或未通过，保存待验证候选并记录阻塞。依赖修复后先重验沿用的候选，只有无可用候选或重验仍失败的块才重新派发。参与块的指纹变化时更新受影响的共享义务证据。 [运行、隔离和导入契约](contracts/runtime-artifacts.md)

### Implementation sequence

1. 建立运行时选择、用例隔离、任务产物导入和宿主状态。先用伪运行时验证启动、隔离、超时与恢复边界，再接入真实 Codex CLI。
2. 让 Stage 1–4 从外部产物建立冻结规划。实现模块与仓库两条入口的规划停点，验证遗漏、无效来源、不一致端口、强耦合拆分及确定性评分。
3. 接入任务级 KG 读路径与宿主发布。实现 Stage 5 的只读 Skill、模块内分组清单、逐片契约检查和部分产出恢复，再构建 Stage 6 组合。以用例锁和逐块占用约束并发写入，按原块身份累计预算。
4. 接续现有批次入口和独立验证。使用真实交接清单区分完成、缺片、违规及环境中断；预览、读取既有结果、续跑旧批次保持现有行为。
5. 跑本地回归和两条真实 Codex 端到端验收。使用正确与错误的定向跨块时序样本验证证据闭环，收集首个候选及独立验证结果。 [验收步骤](quickstart.md)

具体状态和失效条件见[数据模型](data-model.md)，入口、状态和工件格式见[契约目录](contracts/)。
