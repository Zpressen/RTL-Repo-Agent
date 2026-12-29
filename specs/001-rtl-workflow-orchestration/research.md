# Phase 0 Research — RTL 规划与生成

## R1 — 外部代理的运行和隔离

**Decision** — 在控制器中通过受管的 `codex exec --json` 派发任务。由控制器登记可写工作目录、只读输入、允许的文件和时间预算。代理在工作目录写结构化规划或 RTL 文件。控制器读取文件并独立验收，JSONL 用于记录会话、失败和可取得的用量。

**Rationale** — 本机 Codex CLI 0.172.0 的帮助确认支持非交互、JSONL 和显式工作目录，已有隔离启动器能在本机运行 `codex --version`。复用现有 Linux 文件系统和网络隔离、受管 Responses 中继、子进程回收及事件记录。首版使用现有生效的 LLM 配置，按本地模型目录核对必需输入的模态。真实提供方凭据留在宿主机。代理通过只读、任务范围内的图谱接口取信息，控制器单独发布验收状态。此次未执行付费模型请求。 [运行隔离](../../zerorepo/rtl_impl/reference_isolation.py) · [配置与模型目录](../../zerorepo/rtl_impl/codex_debug/provider.py) · [模型中继](../../zerorepo/rtl_impl/codex_debug/provider_bridge.py) · [DeepSeek Responses 接口](https://api-docs.deepseek.com/guides/responses_api/)

**Alternatives considered** — 在原 `PlannerLLMClient` 内替换模型只能改推理调用，代理的任务执行由旧循环负责。复用整个调试 Runner 会带入面向已合并 RTL 的工具与验证权限。统一 SDK 需要为本期用不到的多个运行时实现和维护额外接口。 [现有规划入口](../../zerorepo/rtl_impl/module_planner/planner_runner.py#L34) · [现有 Codex 调试 Runner](../../zerorepo/rtl_impl/codex_debug/runner.py#L120)

## R2 — 规划职责、架构评分与 Stage 4 门控

**Decision** — 原始来源、可核对的接口、必需需求、责任和依赖先于架构候选冻结为该轮规划的评分输入。复用来源索引、层次检查、骨架检查和依赖排序。候选通过硬约束后，依次按跨模块耦合权重之和、模块最大复杂度、跨模块接口代价、稳定候选 ID 升序选择。首版计分与输入相同即可复算。本期在 Stage 4 生成真实验收报告，向 Stage 5 发布通过门控的规划版本。

**Rationale** — 当前仓库模式调用模型提出三个候选、进行两轮排名并在需要时仲裁。模块模式直接固定目标和接口。Stage 4 已能稳定排序，但顺序完成后直接写入通过标记。新结构要求所有属于目标范围的来源范围有明确处置，保证已登记的必需需求均可追溯到责任和代码块。端口比较读取权威声明及原始规格可解析的接口，重复或矛盾条目保留原出处供修订。专有状态归属及强耦合拆分设硬门槛。仓库任务允许探索候选，固定目标任务保留单候选依据。 [候选与排名](../../zerorepo/rtl_impl/module_planner/agents/stage2_agent.py#L13) · [现有 Stage 4](../../zerorepo/rtl_impl/module_planner/planner_runner.py#L303) · [来源和结构检查](../../zerorepo/rtl_impl/module_planner/utils/compact_planning.py) · [端口解析](../../zerorepo/rtl_impl/port_contracts.py)

**Alternatives considered** — 保留模型排名有助于给出解释，但相同候选可能随请求顺序改变排名。把所有状态和握手边都要求同模块会排除有明确边界协议的合法分解。首版以明确的拆分义务和稳定评分兼顾两种情况。

## R3 — 契约证据和组合交付

**Decision** — 派发生成任务之前由控制器为每个授权片段建立预期契约。继续使用现有编译器、AST 提取、片段与组合检查，增加明确的复位、必需读写和时序证据比较。将义务分为须在片段验收、组装验收或完整设计验证时举证。只有通过相应关口的内容可标为通过。Stage 6 发布首个完整 RTL 快照及校验信息，独立验证以该快照为输入。

**Rationale** — 已有检查能识别读写、作用域、边沿和驱动冲突。保持、时延及跨片段协议还需要带出处、与候选指纹绑定的可信验证证据。首版使用已有验证入口，并为至少一个跨块保持或时延行为增加可信的定向验收夹具。用同一份夹具区分正确和错误变体，不能仅据编译退出码或测试通过总数推断某个义务已覆盖。现有旧流程可能把缺片送到系统调试，新流程保存缺片诊断并等待修复后再交付。 [片段检查](../../zerorepo/rtl_impl/module_planner/agents/stage5_agent.py#L30) · [组合检查](../../zerorepo/rtl_impl/module_planner/agents/stage6_merge_agent.py#L22) · [结构分析](../../zerorepo/rtl_impl/module_planner/utils/compiler_check.py#L261) · [独立验证](../../zerorepo/experiments/verification.py#L100)

**Alternatives considered** — 每个任务修改整个模块会让并发和归属检查失去稳定边界。依靠 AST 证明全部时序行为会错报覆盖。让现有调试补齐缺失片段则无法单独验收本期 Stage 1–6。

## R4 — 知识图谱的当前视图和历史回溯

**Decision** — 继续使用现有 KG 服务、规划投影与检索入口。宿主控制器串行发布每次变更，当前工作流只检索匹配运行、规划版本和证据状态的内容。候选、已验收和失效的历史证据保存在不可变本地产物中。任务级只读 MCP 复用现有主客机传输方式，按任务记录实际返回的证据。

**Rationale** — 现有投影支持规格、模块、块、信号和实际读写，但以当前工作区为主，重新发布时会清理已失效的当前节点。仅给旧节点加版本字段不足以保留历史。多任务并行时也需要串行更新本地投影以免覆盖。控制器保存权威历史，并在可选 KG 失败时显式标记回退，在必需 KG 中断时保留候选与预算。 [规划图谱与检索](../../zerorepo/rtl_impl/kg_agent/planning_graph.py) · [只读传输可复用入口](../../zerorepo/rtl_impl/codex_debug/local_bridge.py)

**Alternatives considered** — 单独部署新图数据库没有必要。把完整数据库连接交给代理会扩大任务信息范围，并丢失实际检索证据的归属。

## R5 — 接入入口、预算和续跑

**Decision** — 保留 `main.py --phase rtl_planner` 和 `--agents zerorepo` 的既有入口，在配置上显式选择 `rtl_module_planner.runtime: codex`。新运行持久化独立的规划版本、运行时和有效配置指纹。恢复时按任务版本检查已有候选、查验状态和累计预算。每次派发启动隔离会话，Stage 5 一次派发可以包含多个片段。首版从控制器持久化的输入、候选和诊断恢复。

**Rationale** — 既有主程序已有规划和生成停点，批次入口已经提供公开任务快照和私有验证器。新批次适配器可用生成停点，在 Stage 6 完整交接后沿用当前验证子进程。新流程记录每次实际外部调用，并为该次获准写入的每个块累计逻辑尝试和活动时长，换组时继续使用原块预算。 [主程序](../../main.py#L246) · [批次启动](../../zerorepo/experiments/adapters.py#L185) · [批次续跑](../../zerorepo/experiments/continuation.py#L190) · [旧版版本校验](../../zerorepo/rtl_impl/planning_version.py)

**Alternatives considered** — 全局升级规划版本会把历史可读性和本期切换绑在一起。增加新 `--agents codex` 语义会与现有原生基线冲突。自动恢复代理会话能节省上下文，但会话的工作区和输入变化需要额外处理，控制器检查点足以支持本期恢复。

## R6 — Stage 5 的 Skill 与模块内派发

**Decision** — 控制器从 Stage 4 冻结的块顺序和跨块义务构造模块内派发清单。首版允许一次 `codex exec` 处理该模块的一组授权块，每块输出独立文件。小模块可整模块一次派发。超过配置上限时，在稳定拓扑顺序内选尽量少切断共享义务的连续分组。共享义务的参与角色、事件和验证条件在需要它的清单中保留。片段的验收、持久化和预算归属继续按块处理。

**Rationale** — 现有 Stage 5 已给出当前块、直接依赖和可续跑的片段。ALU 的除法案例跨越保存输入和使用输入的块，二者需要一致理解何时采样和何时保持。用只读、随运行冻结的 Codex Skill 统一读计划、查询上下文、分片输出和按诊断修订的步骤。控制器另行冻结规格出处、义务和各文件写入范围。超时或部分产出时，宿主可先检查已落盘片段，保存已通过的独立结果，并在上游版本确定后重验被依赖阻塞的候选。 [现有 Stage 5](../../zerorepo/rtl_impl/module_planner/agents/stage5_agent.py#L88) · [ALU 采样和保持案例](../../docs/rtl_agent_ablation_analysis.md#L44) · [Codex Skills](https://learn.chatgpt.com/docs/build-skills)

**Alternatives considered** — 每块启动独立会话能缩小单次任务，但共享义务会分散到多个推理上下文。一次无上限的模块生成使大型模块的尝试时间和失败范围难以控制。按强相关关系先合并任意块可能在收缩生成依赖图时引入环，例如把一条 `A → B → C` 链上的 A、C 归为一组。因此首版采用有界连续分组，并保持共享行为关系与生成先决条件各自独立。

## 验收输入

模块级选 RealBench `module:sd_crc_7`，仓库级选 `rtl_dataset/aes_cipher_top`。两者都能通过现有批次入口获取公开输入与独立验证。现有测试提供冻结接口、排序、局部修订、驱动冲突、编译器故障恢复和旧行为保护样本。首版运行结果以新流程的完整快照和验证报告为准。 [模块基准验证说明](../../docs/module-benchmark-integration.md) · [现有回归](../../tests/test_compact_planning.py)
