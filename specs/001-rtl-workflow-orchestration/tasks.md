---
description: "Stage 1–6 外部代理规划与生成的实施任务"
---

# Tasks — 成熟代理驱动的 RTL 规划与生成

**Input** [实现计划](plan.md) · [规格](spec.md) · [调研](research.md) · [数据模型](data-model.md) · [运行时与产物契约](contracts/runtime-artifacts.md) · [CLI 与交接契约](contracts/workflow-cli.md) · [验收指南](quickstart.md)

**Tests** 离线场景覆盖规格要求的独立验收、隔离、故障分类和续跑。真实 Codex 验收在两条既有用例上各走通一次 Stage 1–6。

## Format — `[ID] [P?] [Story] Description`

- `[P]` 标记可在列出的前置任务完成后并行开展的任务。
- `[US1]`、`[US2]`、`[US3]` 对应规格中的用户场景。任务路径从仓库根目录起算。

## Phase 1 — Setup

**目标** 核对既有运行环境并建立显式启用的配置入口。

- [X] T001 按 `specs/001-rtl-workflow-orchestration/quickstart.md` 核对 Python、Verilator、bubblewrap 和 Codex，定位 `RealBench/sdc/sd_crc_7/` 与 `rtl_dataset/aes_cipher_top/` 的公开输入和私有验证资源，并用 `scripts/run_rtl_experiments.py` 的 dry-run 核对既有启动和验证入口。
- [X] T002 在 `configs/zerorepo_config.yaml` 添加 `rtl_module_planner.runtime` 和 `native_runtime` 配置示例，说明默认旧路径、显式启用 Codex、并发 1、每轮 8 片、每块 3 次和 1800 秒累计活动时限，保留现有本地配置值。

## Phase 2 — Foundational

**目标** 建立共用任务协议、受控运行时和控制器检查点。

- [X] T003 在 `tests/test_rtl_workflow.py` 添加运行时契约测试，用伪进程覆盖声明产物导入、非法路径或只读写入、超时回收、完整候选保存、重验免派发，以及旧版产物切换运行时后拒绝原地续跑。
- [X] T004 在 `zerorepo/rtl_impl/module_planner/schemas/workflow.py` 定义运行身份、公开输入清单、逻辑任务和运行时请求及结果，复用 `zerorepo/rtl_impl/module_planner/schemas/common.py` 的任务输入，校验稳定 ID、相对路径和内容指纹。
- [X] T005 在 `zerorepo/rtl_impl/module_planner/schemas/workflow.py` 校验运行时和正整数执行上限，在 `zerorepo/rtl_impl/planning_version.py` 为 `planning_native_v1` 接入用例及批次校验，区分运行时、公开配置和输入变更，保留旧版常量与匹配规则。
- [X] T006 [P] 在 `zerorepo/rtl_impl/module_planner/workflow.py` 建立宿主状态、用例与逐块占用及累计预算，复用 `zerorepo/rtl_impl/artifact_layout.py` 的工件路径和 `zerorepo/rtl_impl/module_planner/utils/artifact_store.py` 的原子写入。派发前登记，恢复时先确认旧进程和有效候选，再决定重验或重派。
- [X] T007 [P] 在 `zerorepo/rtl_impl/module_planner/runtime.py` 复用 `zerorepo/rtl_impl/reference_isolation.py` 和 `zerorepo/rtl_impl/codex_debug/provider_bridge.py`，建立宿主中继与私有 Codex 工作区。只投影获准的规格、图片、接口和依赖，真实凭据及私有验证资源留在宿主。
- [X] T008 在 `zerorepo/rtl_impl/module_planner/runtime.py` 实现受监督的 `codex exec --json` 调用、期限和进程回收、结构化事件记录与声明文件导入。检查文件类型、大小和授权路径，区分代理失败、环境阻塞及可复验候选。

**检查点** 伪运行时可离线完成隔离派发，控制器能读取候选并恢复任务状态。

## Phase 3 — User Story 1 可追溯的 RTL 规划（P1，规划 MVP）

**目标** 通过外部代理提出 Stage 1–3 规划，由程序独立验收并冻结 Stage 4。

**独立验收** 用固定接口模块和可分解仓库的夹具分别执行 `--plan`，核对需求到块的溯源、架构评分和冻结版本。四类非法规划分别触发责任遗漏、重复状态所有权、强耦合拆分和权威端口不一致诊断。（SC-001、SC-002）

### Tests for User Story 1

- [X] T009 [US1] 在 `tests/test_rtl_workflow.py` 添加规划产物契约和 `--plan` 集成测试，覆盖模块与仓库分支、四类非法规划、无效来源、局部修订、确定性决策及 Stage 4 零次代理调用。

### Implementation for User Story 1

- [X] T010 [P] [US1] 在 `zerorepo/rtl_impl/module_planner/schemas/workflow.py` 定义来源处置、责任单元及依赖、架构候选、骨架与块计划、共享义务及冻结计划清单，分别表示参与块与行为角色、生成先决条件，并校验交叉引用。
- [X] T011 [P] [US1] 在 `zerorepo/rtl_impl/port_contracts.py` 实现原始规格接口与获准权威声明的核对，保留端口名称、方向、位宽及重复或冲突条目的出处。为模块级任务复用冻结边界和固定依赖接口。
- [X] T012 [US1] 在 `zerorepo/rtl_impl/module_planner/workflow.py` 将 Stage 1 接入共用运行时，复用 `zerorepo/rtl_impl/module_planner/utils/compact_planning.py` 的来源索引。核对相关来源处置、需求到责任的覆盖、唯一状态所有权和依赖依据，保存带出处的候选与诊断。
- [X] T013 [US1] 在 `zerorepo/rtl_impl/module_planner/utils/compact_planning.py` 复用层次和责任校验，添加候选去重及硬约束淘汰。按冻结图计算跨模块强/控制/数据权重 8/3/1、最大模块复杂度及跨模块接口连接数，按计划记录稳定评分与淘汰理由。
- [X] T014 [US1] 在 `zerorepo/rtl_impl/module_planner/workflow.py` 接入 Stage 2 的仓库候选提案、程序评分及确定性选择。模块级路径构造固定目标记录，保存边界限制与选择依据。
- [X] T015 [US1] 在 `zerorepo/rtl_impl/module_planner/workflow.py` 接入 Stage 3 的共享声明与功能块骨架，复用 `zerorepo/rtl_impl/module_planner/agents/stage3_agent.py` 的检查和 `zerorepo/rtl_impl/module_planner/utils/compact_planning.py` 的实体修订工具。程序规范化无歧义格式，局部修订后重新核对接口和归属。
- [X] T016 [US1] 在 `zerorepo/rtl_impl/module_planner/workflow.py` 实现 Stage 4 门控，拓扑排序模块和块的生成先决条件，校验规格覆盖、强耦合拆分及共享义务的参与角色。仅通过的规划可冻结供 Stage 5 读取，失败保留报告。重规划发布新版本并记录受影响的工件。
- [X] T017 [US1] 在 `main.py` 按配置连接原生规划 Runner，与 `zerorepo/rtl_impl/module_planner/planner_runner.py` 的现有任务入口和旧版路径兼容。为 `--plan` 接通两种输入、停点和退出状态，失败时保留可复查工件。

## Phase 4 — User Story 2 验收并组合代码片段（P1）

**目标** 用只读 Skill 进行模块内多片段生成，由控制器逐片验收并交接 Stage 6 完整快照。

**独立验收** 从冻结规划夹具启动。比较同一保持义务下的正确和错误 RTL，并用部分输出的伪调用验证已验收片段保留、缺失依赖修复和后续候选重验。完整候选交给独立验证，缺片或组合违规只产生诊断。（SC-003、SC-005、SC-006）

### Tests for User Story 2

- [X] T018 [US2] 在 `tests/test_rtl_workflow.py` 添加派发与片段契约测试。覆盖一次调用生成两个共享义务块、上限为 2 时保持 `A→B→C` 的依赖、授权路径和冻结 Skill、无先决冲突的并发，以及超时后 B 缺失或失败时 A 独立有效、C 保存待验、续跑只重派 B。验证原块预算累计与公共头恢复后的免派发重验。
- [X] T019 [US2] 在 `tests/test_rtl_workflow.py` 添加组合与 CLI 交接契约测试，覆盖越权写、复位错误、块内证据不足、跨块多驱动、缺片、快照篡改及只恢复验证。用同一可信夹具对采样后变化的输入做保持检查，断言正确和错误变体结论不同，结果绑定义务与快照。

### Implementation for User Story 2

- [X] T020 [P] [US2] 在 `.agents/skills/rtl-fragment-generation/SKILL.md` 创建只读生成指引，依清单读取共同义务、块契约及依赖，在授权块目录原子发布独立 `fragment.v`，按诊断限定修订范围。
- [X] T021 [P] [US2] 在 `zerorepo/rtl_impl/module_planner/schemas/workflow.py` 定义 `GenerationDispatch`、逐块预期契约、候选及验收状态和 Stage 6 交接清单，为片段绑定任务、派发、冻结规划、依赖与证据指纹。
- [X] T022 [P] [US2] 在 `zerorepo/rtl_impl/module_planner/utils/compact_planning.py` 实现同模块有界分组。在 Stage 4 稳定拓扑顺序和规模上限内选择切断共享义务最少的连续边界，同分取最长，保留切分理由和组外先决条件，为相关组提供同一义务。
- [X] T023 [P] [US2] 在 `zerorepo/rtl_impl/module_planner/runtime.py` 冻结并显式加载本次运行的 Skill，挂载 `input/dispatch.json`、只读依赖和逐块输出范围。一次调用后按清单独立导入各块完整文件，记录缺失及越界产物。
- [X] T024 [US2] 在 `zerorepo/rtl_impl/module_planner/workflow.py` 基于冻结块计划、权威规格和获准上下文构建逐块预期契约及派发清单，按已验收组外依赖、可写块占用和剩余预算调度。派发时限取参与块与批次剩余时限的最小值，每轮记录实际耗时和用量，再为授权块计入各自的逻辑尝试与活动时长。
- [X] T025 [US2] 在 `zerorepo/rtl_impl/module_planner/utils/contract_analysis.py` 和 `zerorepo/rtl_impl/module_planner/agents/stage5_agent.py` 复用 RTL 的 AST/Verilator 结果，比较必需和允许的读写、状态所有权、时钟、复位及块内义务。产出带源码位置的诊断，标明需在组合或完整设计上检查的义务。
- [X] T026 [US2] 在 `zerorepo/rtl_impl/module_planner/workflow.py` 实现拓扑序逐片验收和部分恢复。保留有效片段与依赖阻塞候选，绑定实际先决片段指纹。依赖变化后重验保存的候选，使相关共享义务证据失效，按原块身份续计预算并仅重派需要生成的块。
- [X] T027 [US2] 在 `zerorepo/rtl_impl/module_planner/workflow.py` 复用 `zerorepo/rtl_impl/module_planner/agents/stage6_merge_agent.py` 的组合检查，校验片段齐备、接口一致、跨块驱动、时钟、依赖及适用义务。限定局部修订与重验；独立证据确认规划冲突时按预算允许一次上游修订。
- [X] T028 [US2] 在 `zerorepo/rtl_impl/module_planner/workflow.py` 发布 Stage 6 首份完整 RTL 快照和原子交接清单，保存未完成或阻塞的部分产物和诊断。在 `main.py` 让 `--generate` 按 `ready` 状态退出，默认完整流程只从合格交接进入既有下游入口。
- [X] T029 [US2] 在 `zerorepo/experiments/adapters.py`、`zerorepo/experiments/config.py` 和 `zerorepo/experiments/cli.py` 接通 `--agents zerorepo` 的 Codex 规划配置，预检公开依赖、编译、隔离、输入模态和必需图谱。复用公开快照边界，通过 `--generate` 运行 Stage 1–6。dry-run 显示运行时和版本，代理调用数为零。
- [X] T030 [US2] 在 `zerorepo/experiments/runner.py` 和 `zerorepo/experiments/verification.py` 核对 `ready` 清单、固定头、来源范围和文件指纹，将首份完整候选复制给现有验证子进程。记录未执行、通过、环境阻塞和功能失败，并绑定实际覆盖的完整设计义务及证据。
- [X] T031 [US2] 在 `zerorepo/experiments/runner.py` 将运行时、规划版本和公开配置身份写入批次及用例记录，并在 `zerorepo/experiments/continuation.py` 校验冻结身份后恢复原用例与预算。生成已完成时使用相同快照只重跑未完成的验证。保留既有旧版批次、原生基线及消融入口行为。

## Phase 5 — User Story 3 取得可溯源图谱上下文（P2）

**目标** 让规划和生成任务查询同版本、获准范围内的图谱事实，保留证据来源和使用记录。

**独立验收** 用带版本与状态的图谱夹具分别运行规划和生成任务，核对查询边界、证据记录、版本切换、必需服务中断及可选服务降级。（SC-004）

### Tests for User Story 3

- [X] T032 [US3] 在 `tests/test_rtl_workflow.py` 添加图谱契约和任务集成测试，覆盖规划与分片查询出处、只读范围、旧版或未验收事实、必需图谱阻塞和恢复、可选图谱降级及宿主串行发布。

### Implementation for User Story 3

- [X] T033 [P] [US3] 在 `zerorepo/rtl_impl/kg_agent/planning_graph.py` 扩展规划和实现投影及其检索，关联规格、责任、模块、块、信号和实际驱动及依赖。按运行、规划版本和事实状态过滤授权数据，更新当前视图时保留带来源的本地历史证据。
- [X] T034 [P] [US3] 在 `zerorepo/rtl_impl/module_planner/runtime.py` 接入任务范围内的只读查询传输，复用 `zerorepo/rtl_impl/codex_debug/local_bridge.py` 的宿主通信方式。为规划与生成派发绑定模块和块范围，保留实际返回的证据与适用块。
- [X] T035 [US3] 在 `zerorepo/rtl_impl/module_planner/workflow.py` 接入两阶段图谱查询和上下文记录，串行发布当前视图，分别处理必需、可选和关闭模式。恢复后优先复验已保存候选，留存降级与阻塞原因。

## Phase 6 — Polish & Cross-Cutting Validation

**目标** 闭合旧版回归与真实 Codex 验收。

- [X] T036 运行 `tests/test_rtl_workflow.py` 与 `specs/001-rtl-workflow-orchestration/quickstart.md` 列出的五个既有回归文件，核对旧版续跑、原生隔离、逐片验收、图谱和快照交接。
- [X] T037 通过 `scripts/run_rtl_experiments.py` 预检两条 `specs/001-rtl-workflow-orchestration/quickstart.md` 命令，确认显式 Codex 配置、依赖和验证输入，核对预览零模型调用。
- [X] T038 按 `specs/001-rtl-workflow-orchestration/quickstart.md` 执行 `RealBench/sdc/sd_crc_7/` 模块级验收，确认首份完整候选在系统调试前通过独立验证，保存用例与快照指纹。
- [ ] T039 按 `specs/001-rtl-workflow-orchestration/quickstart.md` 执行 `rtl_dataset/aes_cipher_top/` 仓库级验收，核对架构候选记录，确认首份完整候选在系统调试前通过独立验证，保存用例与快照指纹。

## Dependencies & Execution Order

### Phase Dependencies

| 阶段 | 必要前置 |
| --- | --- |
| Phase 1 | 可直接开始。 |
| Phase 2 | Phase 1 提供环境与配置示例。 |
| Phase 3（US1） | Phase 2 提供运行时、版本和状态接口。 |
| Phase 4（US2） | Phase 2 和共享规划模型 T010 完成后，可从冻结规划夹具开发核心功能。实际 Stage 1–6 和 CLI 联调依赖 T017。 |
| Phase 5（US3） | 图谱接口使用 T010、T021 的数据模型。T035 联调依赖 T017、T026 和 T033、T034。 |
| Phase 6 | 三个场景完成；T036、T037 完成后执行 T038、T039。 |

关键路径为 **运行时 → 冻结规划 → Skill 派发与逐片验收 → Stage 6 快照 → 现有独立验证**。图谱可用固定工件独立验收。

```mermaid
flowchart LR
    Foundation["Phase 1–2 共用基础"] --> Plan["US1 冻结规划"]
    Foundation --> Generation["US2 分片生成和交接"]
    Plan -->|实际规划交接| Generation
    Plan --> Graph["US3 图谱接入"]
    Generation -->|实际生成上下文| Graph
    Generation --> Acceptance["Phase 6 独立验证与回归"]
    Graph --> Acceptance
```

### Within Each User Story

- **US1** T009 固定验收条件。T010、T011 完成后依次接入 Stage 1–4 和 CLI。
- **US2** T018、T019 先固定派发和交接契约。T024 消费 T022、T023，T026 需要 T024、T025。T027–T031 按组合、发布、批次接入、验证和恢复顺序完成。
- **US3** T032 先固定图谱行为，T033 提供投影与检索，T034 提供只读传输，T035 连接两类任务。

### Parallel Opportunities

| 可并行任务 | 启动条件 |
| --- | --- |
| T006、T007 | T005 完成后并行实现宿主状态和隔离运行时，再由 T008 接通调用。 |
| T010、T011 | T009 完成后并行实现规划实体及权威接口对照。 |
| T020、T021 | T018、T019 和规划模型 T010 完成后并行编写 Skill 和工件模型。 |
| T022、T023 | T020、T021 完成后并行编写分组算法和运行时挂载。 |
| T033、T034 | T032 和 T021、T023 完成后，并行实现图谱检索与独立传输，T035 再接通。 |

## Parallel Examples by User Story

- **US1** T010 在 `schemas/workflow.py` 编写数据模型，同时 T011 在 `port_contracts.py` 实现接口核对。
- **US2** T022 在 `utils/compact_planning.py` 实现分组，同时 T023 在 `runtime.py` 实现 Skill 挂载和导入。
- **US3** T033 在 `planning_graph.py` 实现图谱投影和查询，同时 T034 在 `runtime.py` 接入只读传输。T035 统一联调。

## Implementation Strategy

1. **规划 MVP** 完成 Phase 1–3，先用 `--plan` 验证规格溯源、架构选择和 Stage 4 冻结。
2. **可交付 RTL** 完成 US2，从已冻结的规划独立验证多片段生成、部分产出续跑和 Stage 6 交接，再接通真实 Stage 1–4。
3. **图谱与发布验收** 完成 US3，先用夹具核对证据和降级行为，再运行两条真实 Codex 端到端验收。

## Requirements & Acceptance Coverage

| 规格范围 | 实现任务 | 验收任务 |
| --- | --- | --- |
| FR-001、FR-002 原生运行、状态与恢复 | T004–T008、T017、T023–T026、T031 | T003、T009、T018（SC-006） |
| FR-003–FR-006 规格、责任、架构及冻结规划 | T010–T017 | T009（SC-001、SC-002） |
| FR-007–FR-010 共享义务、分片及逐片契约检查 | T020–T026 | T018、T019（SC-003、SC-006） |
| FR-011、FR-012 组合与独立验证 | T027–T031 | T019、T037–T039（SC-003、SC-005） |
| FR-013、FR-014 图谱视图与上下文 | T033–T035 | T032（SC-004） |

## Notes

- 新运行沿用现有 CLI 的公开任务输入与独立验证接口。配对试验、方法消融、其他运行时和系统调试重构属于后续范围。
- 真实用例的完成依据是首份完整候选的独立验证报告。测试与运行命令见 [验收指南](quickstart.md)。
- 模块级 `sd_crc_7` 批次 `20261210T080229Z_5b58fb42`，首份完整候选独立验证通过，539 样本零失配。快照指纹 `6af516f9f251cf3e2881395cda88bbf68c3561b6258c8bb11f2af9a215393572`。
- 仓库级 `aes_cipher_top` 批次 `20261210T092138Z_7dc587e5`，选定 `aes_cipher_top` 和 `aes_sbox` 的两模块方案，20 个片段通过验收并交付首份完整快照 `f6ad9c4924bf5644557520c645b0376d4604b3ffc667e21465d6823fa13f82ab`。现有验证器报告 `text_out` 287 次和 `done` 12 次失配。复位有效时，参考输出在 15 ps 已为 `63636363636363636363636363636363`，公开规格第 6、7.1 节要求该寄存器清零。T039 等待统一公开规格和基准判定口径。
- 同一 AES 快照通过了补充的公开契约仿真。三组向量的密文均与 OpenSSL 一致，均在 11 个时钟周期完成，也通过了异步复位和输出保持检查。两份报告与冻结快照保存在本地 `rtl_experiments/native-workflow-acceptance/`。
