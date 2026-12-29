# RTL 模块级生成与证据驱动上下文编译改进方案

## 0. 目标和范围

本方案把当前以代码片段派发和片段合并为中心的流程，逐步改造成以模块为最小语义生成单位、以规划—实现—证据知识图谱为共享状态、以确定性检查和仿真证据驱动修复与重规划的流程。

本方案不删除旧的片段流程。旧流程保留为兼容模式和实验基线。新流程在同一模块工作区内允许多轮候选生成和局部补丁，但不再把模块内部代码块作为独立生成任务，也不再依赖片段合并来形成首个模块候选。

## 1. 当前流程审计

当前主流程位于 `zerorepo/rtl_impl/module_planner/planner_runner.py` 和 `workflow.py`。Stage 1 至 Stage 4 产生规格、架构、模块骨架和代码块索引，Stage 5 通过 `stage5_agent.py` 生成片段，Stage 6 通过 `stage6_merge_agent.py` 组装片段。`rtl_flow: module` 已经影响部分规格、边界和子接口处理，但 Stage 5 仍然以 `fragment.v`、`fragment_dependencies`、`group_fragments` 和片段契约为主要执行对象。

当前 KG 已经具有规划事实、责任关系、模块、代码块、片段观测、接口事实和有限的调试读取能力。`NativePlanningGraph`、`PlanningGraphWriter`、`TaskView` 和 `KGRetriever` 可以作为迁移基础，但现有事实模型仍以 block/fragment 为中心，缺少权威来源、时间规则、冲突记录、模块候选和仿真证据的统一表示。

当前调试侧已有 AST assignment、driver map、dynamic slice、VCD 读取和 trace report。改进重点是把这些结果转成带版本和来源的证据节点，并反馈给模块上下文编译器和规划修订器。

## 2. 目标架构

```text
原始规格和验证资源
        ↓
规格事实编译与权威接口冻结
        ↓
责任和耦合感知架构规划
        ↓
高风险候选的执行可行性 rollout
        ↓
模块级骨架和时间行为模型
        ↓
模块上下文编译器
        ↓
完整模块生成器
        ↓
模块静态检查、定向测试和仿真
        ↓
规划—实现—证据 KG 更新
        ↓
局部模块修复、跨模块修复或骨架重规划
        ↓
系统级回归和最终验收
```

模块是规划和实现的最小语义单位。模块内部可以产生多个版本和补丁，补丁通过同一个模块候选状态机管理。片段只作为骨架中的说明性区域和静态分析对象，不作为默认 agent 派发单位。

## 3. 阶段改造

### 3.1 Stage 0：规格事实编译和接口冻结

新增宿主侧规格事实编译器，不让 LLM 自由修改公共边界。

输出 `plan/stage0/spec_facts.json` 和 `plan/stage0/authority_ledger.json`，至少包含：

- 顶层模块名
- 模块和文件名
- 端口名、方向、位宽和数组范围
- 时钟和复位名称、边沿、极性和同步属性
- 外部实例和顶层连接
- 规格条款及精确 source reference
- 由模型推断但尚未验证的假设

每个事实带有 `authority` 字段，取值为 `spec_fact`、`compiler_fact`、`planner_decision` 或 `hypothesis`。`spec_fact` 和 `compiler_fact` 不能被后续 LLM 输出覆盖。

新增 `planning_consistency.py`，在 Stage 2、Stage 3 和模块生成前检查公共接口。端口名、方向、位宽、顶层名、时钟复位和实例绑定发生硬冲突时，流程停止在规划门控并要求重新规划，不把冲突交给代码生成器猜测。

### 3.2 Stage 1：责任和依赖分析

保留现有责任单元、状态所有权和责任边结构，增加以下字段：

- `owned_states`
- `events`
- `temporal_rule_refs`
- `cross_module_protocols`
- `risk_flags`
- `source_refs`
- `authority_status`

Stage 1 的输出仍然是规格分析、责任单元和责任依赖图。增加一个宿主检查，确保每个状态只有一个 owner，每个跨模块信号都有 producer、consumer 和来源。

### 3.3 Stage 2：模块级架构规划

Stage 2 仍由 LLM 生成架构候选，但候选的最小单位是模块。每个候选必须包含：

- 模块集合和层次关系
- 每个模块的责任单元
- 状态归属
- 模块间接口和协议
- 生成顺序
- 跨模块时序边
- 结构风险和未验证假设

新增宿主侧候选评分：

```text
结构冲突
+ 状态所有权冲突
+ 跨模块时间边数量
+ 协议切分数量
+ 接口不一致
+ 估计上下文成本
+ 未验证假设数量
```

对于低风险任务，选择通过静态门控的最佳候选。对于高风险任务，进入 3.4 的执行 rollout。

### 3.4 Stage 2.5：风险触发的架构 rollout

本阶段解决规划开环问题，但不要求所有候选都生成完整仓库。

高风险条件包括：

- 一个协议跨越多个模块
- 一个事件需要多个模块共同保持状态
- flush、stall、valid、ready 或 response 跨模块传播
- 候选之间的状态 owner 不同
- 候选之间的跨模块时间边数量差异明显
- 历史运行显示该类模块容易出现协议错误

rollout 依次进行：

1. 为候选生成固定边界和模块接口骨架。
2. 生成协议 harness 和时间规则检查。
3. 对高风险模块生成一个小预算的模块级 pilot candidate。
4. 运行编译、接口检查、定向协议测试和最小仿真。
5. 记录候选的失败类型、验证成本和未决风险。
6. 由宿主评分器选择候选，或创建 `plan_revision_request`。

rollout 输出写入 `plan/stage2/architecture_rollouts/`，不直接覆盖主架构。

### 3.5 Stage 3：模块骨架和时间行为模型

保留模块 header、declarations、结构区域和责任绑定，但结构区域不再默认生成独立片段任务。

新增 `temporal_rules`，使用事件—状态转换结构表达时间行为：

```json
{
  "id": "TR_04",
  "state": "WAIT_RESP",
  "trigger": "resp_valid && resp_ready",
  "priority": 2,
  "sample_at": "accept_edge",
  "hold_until": "response_handshake",
  "latency": "variable",
  "next_state": "COMPLETE",
  "updates": ["data_q"],
  "holds": ["addr_q", "pending_q"],
  "outputs": {"commit": "1"},
  "source_refs": ["spec:L940-L958"]
}
```

时间规则需要区分 `spec_fact`、`planner_decision` 和 `hypothesis`。每条规则必须能够关联到至少一个规格来源或明确标记为待验证。

### 3.6 Stage 4：模块上下文编译

把现有 `stage4_module_plan_agent.py` 的角色从“生成片段任务索引”改成“编译模块上下文需求”。输出 `plan/stage4/modules/<module>/context_spec.json`。

每个上下文需求包含：

- `kind`
- `query`
- `mandatory`
- `authority`
- `source_refs`
- `graph_path`
- `reason`
- `risk`
- `token_budget`

上下文编译器按以下顺序构造模块上下文：

1. 公共接口、时钟、复位和模块责任。
2. owned states、时间规则和模块不变量。
3. 父模块、子模块和直接跨模块信号。
4. handshake、shared state、flush、stall 和多周期操作的二跳邻域。
5. 当前模块的验证目标和边界场景。
6. 当前模块相关的历史失败和未解决证据。

上下文编译器为每个候选内容计算：

```text
结构相关性
+ 时间相关性
+ 失败相关性
+ 风险
+ 来源可信度
- token 成本
- 冗余度
```

硬约束节点直接加入，普通节点按分数加入，冲突节点进入一致性门控。

### 3.7 Stage 4.5：上下文完整性和一致性门控

新增 `context_gate.py`，在模块生成前执行：

- 所有公共端口都有权威来源。
- 所有 owned states 都有 reset 和 update 语义。
- 所有跨模块信号都有 producer、consumer 和协议关系。
- 所有 child instances 都有已验证接口。
- 所有时间规则都有事件和 source reference。
- 所有高风险规则都有定向验证目标。
- 不存在未解决的硬冲突。

失败时返回结构化的 `ContextGateFailure`，包括缺失项、冲突项和推荐 KG 查询。流程先补充上下文或重新规划，不直接发起模块生成。

### 3.8 Stage 5：完整模块生成

新增 `module_generation_agent.py`，默认输出一个完整模块文件。模块生成上下文包括：

- 冻结的 header 和 public interface
- module skeleton
- responsibilities
- owned states
- temporal rules
- child and parent interfaces
- cross-module protocol context
- context receipts
- verification targets
- unresolved soft assumptions

输出路径改为：

```text
generate/modules/<module>/candidates/<candidate_id>/<module>.v
generate/modules/<module>/candidates/<candidate_id>/input.json
generate/modules/<module>/candidates/<candidate_id>/static_report.json
generate/modules/<module>/candidates/<candidate_id>/verification_report.json
```

每个候选由宿主程序解析出完整模块事实，包括 ports、parameters、instances、processes、assignments、reads、writes、clock events 和 AST locations。生成器可以多轮修改同一个模块候选，但不能修改公共接口和验证资源。

旧的 `stage5_agent.py`、`fragment_dependencies`、`group_fragments` 和片段契约检查保留为 `legacy_fragment` 模式。

### 3.9 Stage 5.5：模块级静态和动态验证

模块候选必须通过以下门控：

1. 语法和预处理检查。
2. 公共接口检查。
3. 实际 writer 和 state ownership 检查。
4. 时间规则对应的定向测试或 monitor。
5. 模块级仿真。
6. 已通过测试的回归。

宿主程序计算候选分数并选择通过候选。agent 不能单独声明候选通过。

### 3.10 Stage 6：确定性文件提交和系统集成

默认流程不再运行片段 merge agent。通过验证的完整模块直接复制到模块 RTL 输出目录，Stage 6 只负责：

- 文件布局
- header 和 macro 注入
- module order
- child interface consistency
- top-level elaboration
- repository compilation
- system-level regression

片段合并只在 `generation.granularity: legacy_fragment` 时启用。

### 3.11 系统调试和证据回写

利用现有 `trace_report.py`、`trace_slicer.py`、`signal_trace.py`、`wave_view.py` 和 `mismatch.py`，统一输出 `FailureEvidence`：

```json
{
  "test": "...",
  "first_divergence_cycle": 27,
  "signal": "resp_valid",
  "expected": "1",
  "actual": "0",
  "driver_ast": "ifu_ctrl.v:184",
  "fanin": ["state_q", "mem_ready", "pending_q"],
  "related_requirements": ["REQ_17"],
  "related_temporal_rules": ["TR_04"],
  "classification": "implementation_temporal_error",
  "confidence": 0.86
}
```

失败证据进入 KG，并触发以下之一：

- `module_patch`
- `cross_module_patch`
- `module_regeneration`
- `plan_revision`
- `environment_repair`
- `test_oracle_review`

### 3.12 规划修订门控

只有以下条件可以触发 Stage 2 或 Stage 3 重规划：

- 规格事实和规划结果冲突。
- 实际接口与权威接口不一致。
- 多次局部修复没有改变首次 divergence。
- 失败位于跨模块协议，而不是单个模块内部。
- 规划中的时间规则被连续的验证证据否定。
- 当前模块边界无法表达规格要求。

普通的局部 RTL 语法错误和单模块时序错误不能触发整套规划重跑。

## 4. 建议新增的数据结构

新增文件建议为 `zerorepo/rtl_impl/module_planner/schemas/context.py`：

- `AuthorityFact`
- `TemporalRule`
- `TemporalTransition`
- `ModuleContextRequirement`
- `ContextItem`
- `ModuleContextPack`
- `ContextConflict`
- `ContextGateReport`
- `ObservedModuleContract`
- `FailureEvidence`
- `ModuleCandidate`
- `PlanRevisionRequest`

把 `ObservedFragmentContract` 改造成可复用的 `ObservedModuleContract`。片段可以继续使用同一类分析器，但模块级对象应成为主 schema。

## 5. KG 改造

### 5.1 新增节点

- `SpecFact`
- `TemporalRule`
- `ModuleContext`
- `ContextItem`
- `ContextConflict`
- `ModuleCandidate`
- `VerificationEvidence`
- `FailureEvidence`
- `PlanRevision`

### 5.2 新增关系

- `AUTHORED_FROM`
- `OWNS_STATE`
- `SAMPLES_AT`
- `HOLDS_UNTIL`
- `TRANSITIONS_TO`
- `CONFLICTS_WITH`
- `SUPPORTED_BY_EVIDENCE`
- `OBSERVED_IN`
- `REPAIRS`
- `REVISES`
- `SELECTED_FROM`

### 5.3 版本规则

每次计划、模块候选和修复都必须带：

- `run_id`
- `plan_revision`
- `candidate_id`
- `code_fingerprint`
- `context_fingerprint`
- `evidence_fingerprint`

旧版本不能继续作为当前事实参与上下文编译，除非通过明确的历史查询请求读取。

## 6. 配置迁移

新增配置建议：

```yaml
rtl_module_planner:
  method: module_context_v1
  generation:
    granularity: module
    max_module_attempts: 5
    context_budget_tokens: 24000
    enable_context_gate: true
    enable_temporal_checks: true
  architecture_rollout:
    mode: risk_triggered
    max_candidates: 3
    pilot_timeout_seconds: 900
    max_high_risk_rollouts: 2
  planning_revision:
    enabled: true
    max_revisions: 2
    trigger_after_failed_repairs: 2
  compatibility:
    legacy_fragment_flow: true
```

默认新方法使用 `granularity: module`。旧实验必须通过显式的 `legacy_fragment` 配置恢复，防止实验结果混淆。

## 7. 实施顺序

### Phase 0：只增加 schema 和审计，不改变默认运行

- 新增 authority ledger 和 temporal rule schema。
- 增加公共接口一致性检查。
- 给现有 KG 节点增加版本、来源和置信度。
- 为现有运行生成上下文审计报告。

验收标准是历史实验仍能运行，且 SDC 端口冲突可以在生成前被发现。

### Phase 1：模块级生成旁路

- 新增完整模块生成 agent。
- 保留现有片段流程。
- 通过配置选择 `module` 或 `legacy_fragment`。
- 不启用复杂动态重规划。

验收标准是模块级流程可以生成、编译、保存、恢复和重新评估完整模块候选。

### Phase 2：上下文编译和一致性门控

- 实现 `ModuleContextCompiler`。
- 实现 hard slice、dependency closure、temporal closure 和 evidence slice。
- 实现 context completeness gate。
- 增加 context receipts 和 token 统计。

验收标准是每个模块都能生成可审计的上下文包，并可以重放相同上下文。

### Phase 3：时间规则执行化

- 实现 temporal transition schema。
- 从规则生成定向测试和 monitor。
- 把仿真结果写回 KG。
- 增加 ALU 除数锁存、stall hold、flush priority 和 valid/ready latency 测试。

验收标准是已知的 ALU 和 SDC 类失败可以被分类为 temporal 或 authority conflict，而不是继续被当作普通代码错误。

### Phase 4：证据驱动修复和重规划

- 统一 failure evidence。
- 增加候选分支和接受谓词。
- 增加模块修复、跨模块修复和规划修订路由。
- 添加 risk-triggered architecture rollout。

验收标准是修复流程能够区分局部实现错误和规划错误，并且不会因为普通局部失败重跑全部规划。

## 8. 测试和实验计划

### 单元和流程测试

新增测试：

- `test_authority_interface_gate`
- `test_temporal_rule_schema`
- `test_context_pack_completeness`
- `test_context_conflict_blocks_generation`
- `test_module_generation_single_dispatch_unit`
- `test_module_candidate_resume`
- `test_module_observed_contract`
- `test_first_divergence_failure_evidence`
- `test_plan_revision_trigger`
- `test_legacy_fragment_compatibility`

### 对照实验

至少比较：

1. 通用 agent。
2. 当前完整 fragment 流程。
3. 模块级生成加完整规格上下文。
4. 模块级生成加静态 KG 上下文。
5. 模块级生成加规划—实现—证据 KG。
6. 完整方法加一致性门控和规划修订。

### 主要指标

- first-pass compile rate
- first-pass simulation rate
- module pass rate
- system pass rate
- context precision 和 recall
- hard conflict detection accuracy
- temporal rule coverage
- fault localization accuracy
- repair success rate
- unrelated edit ratio
- token、时间和工具调用成本
- planning revision count

## 9. 论文方法定位

论文不把贡献表述为“增加了一个 KG 检索器”。推荐表述为：

> 我们将仓库级 RTL agent 的模块上下文构造视为一个受权威来源、依赖闭包、时间规则和验证证据约束的编译问题。系统通过规划—实现—证据知识图谱生成带来源的模块上下文，阻止规格与规划冲突继续传播，并在仿真证据否定规划假设时选择模块修复或规划修订。

片段生成保留为对照方法。模块级生成是新流程的默认语义单位。知识图谱、上下文门控、时间规则和证据驱动修订共同构成方法主体。

## 10. 当前代码实现

当前仓库已经实现 `module_context_v1` 的第一版端到端骨架，并保留 `adaptive_v2` 作为历史 fragment baseline。

- `zerorepo/rtl_impl/module_planner/context_compiler.py` 编译模块上下文包，按照必需事实、时序规则、模块责任、直接依赖、风险和 KG 事实进行稳定路由。
- `planning_consistency.py` 生成 `spec_facts.json`、`authority_ledger.json`，并在 Stage 3 和模块生成前执行公共边界硬门控。
- `architecture_rollout.py` 生成风险评分和 skeleton pilot compile 报告，保存到 `plan/stage2/architecture_rollouts/`。
- `plan/stage0/authority_facts.json` 固化任务边界提供的模块名、端口和来源优先级。
- `plan/stage4/modules/<module>/context_spec.json` 和 `context_gate.json` 保存上下文路由与门禁证据。
- `GenerationPolicy.granularity: module` 启用整模块生成。`adaptive`、`fixed` 和 `legacy_fragment` 仍用于对照实验。
- 整模块候选通过接口、Verilator 编译、规划写集合和 AST 观察后才进入冻结 revision。失败候选会带诊断重试，成功候选可在 resume 时复用。
- `Obligation` 增加状态转换和时间行为字段。`temporal_verifier.py` 生成 monitor 描述并执行静态规则检查。
- `FailureEvidence`、`ModuleCandidate` 和 `PlanRevisionRequest` 已加入 schema，并在模块候选失败时落盘。FailureEvidence 会通过 `NativePlanningGraph` 写回 KG。
- KG 增加 `SpecFact`、`ModuleContext`、`ContextItem`、`TemporalRule`、`ModuleCandidate`、`FailureEvidence` 和 `ContextConflict` 的版本化事实投影。

配置示例：

```yaml
rtl_module_planner:
  runtime: codex
  method: adaptive_v2
  generation:
    granularity: module
```

当前实现已经覆盖规格事实、权威边界、风险评分、skeleton pilot compile、模块上下文编译、时序静态检查、模块候选状态和 KG 事实写回。完整的真实仿真 monitor 执行、first-divergence 自动提取和基于连续证据的自动规划重跑仍需要在真实 RealBench/仓库级运行中继续接入，实验中应单独报告这些能力是否启用。

