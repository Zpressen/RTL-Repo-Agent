# 仓库级 RTL 生成失败复盘 · SDC 与 E203 IFU

**最该改的是 Stage 1–3 之间的跨模块设计，以及 Stage 5–6 对实现的验收。** 两份规格中的关键行为已经被提取出来，但控制器没有检查拆分后的模块能否获得完成这些行为所需的数据和事件。生成器拿到冻结端口后，有时只能用局部状态代替缺失的输入，有时对同一根线作出相反解释。修复阶段又把这些内部端口当成不可变条件。这个过程能解释为什么首稿可以编译，却要改动多个模块才能纠正功能。

本文以 [12 月 15 日仓库级批次](../rtl_experiments/_batches/20261215T080726Z_0302e0fb/summary.json) 的两次 `adaptive_v2` 运行为主。核对了规格、责任图、候选及复核意见、接口规划与生成请求、冻结首稿、补丁日志，离线重放首稿、51 个进入仿真的试修版本和两份终验。完整数据见 [逐模块上下文统计](rtl_repo_leaf_context.csv) 和 [逐轮验证记录](rtl_repo_repair_rounds.csv)。原始产物链接依赖本地实验归档。

| 结果 | `sdc_controller` | `e203_ifu` |
|---|---:|---:|
| 责任数 → 选中模块数 | 12 → 10 | 10 → 6 |
| 规划时已出现、在首稿组装中仍可见的端口位宽警告（按连接计） | 9 | 1 |
| Stage 5 派发 / 无文件返回 | 12 / 0 | 13 / 3 |
| 组装交付 / 待验证行为项 | ready / 16 | degraded / 11 |
| 首稿失配采样点 | 23,932 / 23,932 | 222 / 222 |
| 修复尝试 / 进入仿真 / 纳入基线 | 27 / 25 / 5 | 30 / 26 / 4 |
| 终验失配采样点 | 22,661 / 23,932（94.7%） | 201 / 222（90.5%） |
| 停止原因 | 第 27 轮后模型服务返回 HTTP 402 余额不足 | 用完 30 轮验证预算 |

SDC 首次在顶层功能块标注、U12 覆盖检查处停止，IFU 曾遇到编译检查工具的导入错误。两者恢复后都交付了可编译首稿。表中的停止原因描述最后一次修复为何结束。

失配采样点指至少一个输出与参考不同的采样时刻。SDC 在时钟双沿取样，IFU 在上升沿取样。这些比例只描述本次激励下的逐点差异，不能解释成设计功能错误率。两次运行均经历过恢复，其他对照方法中断或取消，无法据此判断哪种架构或生成粒度普遍更优。

## 1. Stage 1　需求记下来了，责任之间还缺哪些信息

### SDC 的描述符从主机到 DMA 途中丢了两次

[规格](../rtl_dataset/sdc_controller/sdc_controller_system.md#L96)明确规定一个描述符由内存地址和卡地址两个 32 位字组成，收发队列分开。Stage 1 的 R8、R19 也保留了字序、部分描述符不可用、计数和释放要求。沿[责任图][sg]走一遍会发现两个缺口。

1. U1 → U4 只给出 `bd_host_write`，文字要求传输多个字，没有把数据、方向、半字顺序和接收确认分别落实到接口字段。U4 → U5 的说明提到地址和空闲数，却没有确定字段布局。后续不同模块把同一个名字分别理解成 1 位标志和一组数据。
2. U5 → U6/U7 只有 `tx_dma_en`、`rx_dma_en`，没有定义描述符基地址如何到达 DMA。最终 [transfer_control.v][st] 在第 129–147 行拼出 `sys_adr_reg` 和 `cmd_arg_reg`，却没有相应输出。顶层 [sdc_controller.v][stop] 第 283–343 行直接用从零递增的偏移计数器发地址。即使修好队列位宽，这条路径仍不支持任意非零基地址。

可用一个简单问题检查这类规划。让两个合法描述符只有内存基地址不同，在总线应答相同的条件下，DMA 在第一次发请求前能依据哪个输入区分它们？如果找不到这条路径，应该先修计划。当前测试中主总线输出没有失配，不能据此认定这条路径已得到验证。

### IFU 把一项时序要求分给两个责任，却漏了中间事件

[规格 §4.3](../rtl_dataset/e203_ifu/e203_ifu_system.md#L285) 与 [§4.7](../rtl_dataset/e203_ifu/e203_ifu_system.md#L338) 分别定义 PC 有效条件和 PC 待安装状态。R18、R22 均已提取。[责任分配][iu]把当前 PC、待安装状态和未完成请求交给 U2，把 PC 有效位和输出元数据交给 U5。

但[责任图][ig]只明确了 U5 → U2 的 `ir_input_ready`，没有定义 U2 如何向 U5 交付 PC 及待安装事件，或经响应路径传递等价信息。U9 → U5 的响应缺少请求 PC。U2 → U1 的 `outstanding_status` 也依赖响应是否已返回，图中没有明确对应的返回路径。两个责任各自有需求编号，合起来仍缺少实现条件。

**建议**　给每个关键行为记录生产者、消费者、数据来源、何时生效、何时保持或失效、谁确认完成。允许直连、随响应携带、复用其他信息或合并责任。冻结前必须解释消费者如何区分会导致不同输出的合法输入历史。无需预先规定内部寄存器名。

## 2. Stage 2　架构复核比较了分组，却没有验证分组能否落地

两个初始方案都被合法性检查拦截。IFU 的责任覆盖和需求引用不一致，SDC 还把与顶层仲裁强耦合的 DMA 分了出去。之后两项任务各比较两个候选，复核均认为两案可接受。下面的跨模块边数按 Stage 1 责任边两端是否放在不同模块计算。

| 任务 | C1 | C2 | 复核理由与遗漏 |
|---|---|---|---|
| [SDC][sa] | **10 模块，33/37 条跨模块** | 5 模块，22/37 条跨模块 | 选 C1，理由是时钟域边界更清晰。C2 将寄存器与队列放在一起，也把传输控制、FIFO、DAT 放在一起。复核未要求 C1 展示跨边界的描述符格式和启动握手。 |
| [IFU][ia] | 9 模块，21/23 条跨模块 | **6 模块，18/23 条跨模块** | 选 C2，将复位、冲刷与 PC 控制合并，可减少局部组合路径。两案都把 PC 控制和指令保持分开，都缺少明确的 PC 传递方案。 |

[架构连接字段](../zerorepo/rtl_impl/module_planner/schemas/compact.py#L38)是字符串列表。[候选检查](../zerorepo/rtl_impl/module_planner/workflow.py#L661)会检查责任分配、需求引用、强耦合和功能模块数量。像“把 `bd_host_write` 送给队列”这样的文字可以通过，但没有规定其携带的数据。把跨时钟信号放到模块边界也不能证明接收端采得到该事件。

**建议**　复核时让每个候选走完两三个具体事务，再比较模块数量和时钟域。SDC 演练连续写两个描述符字、非零基地址 DMA 和跨时钟启动。IFU 演练请求阻塞时冲刷、旧响应返回、PC 与指令重新配对。缺少输入或确认路径的方案先修订。跨模块边数可用于确定检查范围，不宜单独作为评分。

## 3. Stage 3–4　独立生成端口后，系统把不一致的接口一起冻结

### 图谱有信息，预载没有按当前责任选择

[上下文选择](../zerorepo/rtl_impl/kg_agent/planning_graph.py#L349)对可见事实排序后取前 8 条。归档中，同一任务的所有叶模块在 `stage3_boundary` 预载了相同的 8 条依赖。按生产者或消费者属于该模块责任集计算，得到以下结果。

| 接口规划请求 | 实际预载命中 / 相关依赖 | 仍取 8 条，优先相关边时最多可命中 |
|---|---:|---:|
| SDC 的 9 个叶模块 | 13 / 55 | 52 / 55 |
| IFU 的 5 个叶模块 | 10 / 33 | 31 / 33 |
| 其中 `bd_queue`、`transfer_control` | 0 / 3、1 / 10 | 3 / 3、8 / 10 |
| 其中 `irhold`、`rsp` | 1 / 8、0 / 2 | 8 / 8、2 / 2 |

同一条边可与两个模块有关，每个请求内按生产者、消费者、信号去重。这是预载字段的覆盖率，其他规格文本和工具查询也可能提供信息。右列是按容量计算的上限，未做生成对照。具体到 `start_dat`，[责任图][sg]已经写明 01 写、10 读、11 中止。发送端 `transfer_control` 的接口规划请求没有这段编码，接收端 `dat_serial` 的请求有。两个请求都没有主动查询图谱。

### 编译器已经指出问题，冻结条件没有使用这些证据

[叶模块规划](../zerorepo/rtl_impl/module_planner/adaptive.py#L114)单独生成 ANSI 头，随后[按子模块优先的顺序登记接口](../zerorepo/rtl_impl/module_planner/workflow.py#L1183)。到父模块连线时，[编译检查](../zerorepo/rtl_impl/module_planner/utils/compiler_check.py#L92)使用 `-Wno-fatal`，以编译错误判失败。两项任务在 `workspace/plan/state/compiler` 已有端口位宽告警且状态为 pass。[SDC 组装日志][sc]和 [IFU 组装日志][ic]再次报告这些问题。

| 信号 | 冻结后的实际含义 | 后果 |
|---|---|---|
| SDC `bd_data_and_free_count`、`bd_free_counts` | 队列各输出 1 位，消费者分别读取 32、16 位 | 无法表达描述符数据和两组空闲数。队列还没有主机写数据输入。 |
| SDC `start_dat` | 发送端 1 位，接收端 2 位 | 读和中止编码无法送达。即使改成 2 位，还要检查跨时钟采样和应答。 |
| SDC `rx_fifo_wdata` | 串行模块送出组好的 32 位字，FIFO 每拍采 4 位，缺少写有效信号 | 高位被截断，空闲时也会采样。双方对由谁拼字、何时提交有不同理解。 |
| IFU `decode_meta` | 生产者发 59 位，保持模块收 32 位 | 生产者在位 34 放置 `dec_rv32`，被截掉。消费者从剩下的立即数字段读取指令长度标志。 |

SDC 另有 5 处命令配置、状态、响应及超时连接警告，需逐项核实字段映射。位宽变化可以合法，显式选择字段或扩展时应说明原因。更严重的是，[SDC 顶层骨架][ssk]已明确计划因接口无错误输出而将 `fifo_underflow_overflow` 绑零。这类行为缺失在生成前就能识别。

**建议**　先由生产端和消费端共同确定数据字段、编码、极性、有效条件、时钟和背压规则，再从同一份定义生成两端端口和顶层连线。用公开宏展开后检查位宽。无法解释的跨模块截断、扩展、必须随事务变化却被绑常量的输出，应退回关联模块重新规划。保留 Stage 4 的版本快照。

## 4. Stage 5–6　生成器如何把缺口写成可编译代码

### SDC 首稿直接记录了接口不足

[队列首稿][sbd]第 53–61 行的注释说明端口没有描述符数据总线，随后的 RTL 把写指针作为占位数据写入 RAM。该次派发明确带有 R8、R19，要求保存 64 位描述符，同时要求只实现模块体、不得改端口。这说明即使补发完整规格，当前端口也无法让模块区分写入的不同地址。接收端按 16 位数据和两个 8 位计数解包，模块单独看都有逻辑，组合后没有真实数据通路。

此外，`transfer_control` 在系统时钟域默认清除 `start_dat`，触发时仅置 1。[DAT 模块][sdat]在分频后的 SD 时钟沿直接读它。即使位宽匹配，一个系统周期的脉冲也可能落在两个 SD 时钟沿之间。需要定义保持到确认、事件同步或等价机制。这里是静态风险，本次终验中 `start_dat` 始终为零，不能声称已经观测到丢脉冲。

### IFU 首稿中，同位宽的信号也有相反解释

| 共享值 | [mempath 首稿][imem]与[顶层事务状态机][itop] | 顶层其他片段 |
|---|---|---|
| `selected_target = 1` | 表示 ITCM，状态机检查 ITCM ready | 命令生成、请求就绪和响应路由按 BIU 处理 |
| `access_class` | 0、1、2 分别为零次、一次、两次访问 | 响应路由第 460–464 行把 1 当成两次访问 |

这是**已在首稿确认的生成错误**。后续修复改动了目标选择，不能把首稿的所有错误沿用为终验解释。更深的缺口留在了[指令保持模块][ihold]。它没有真实请求 PC 输入，在本地从零按 2 或 4 递增，并让 `pc_valid_set = instr_install`。派发含 R18，缺少由另一个责任持有的 R22。即便目标选择全修好，任意复位向量、分支或冲刷后的 PC 仍不能靠本地顺序计数恢复。

### 为什么整模块生成和分组生成都会出错

- **叶模块缺少对端信息。** 两个任务的 16 次整模块派发中，`interfaces` 和 `dependencies` 均为空。生成器有自身头部、规格片段和局部图谱。[当前实现](../zerorepo/rtl_impl/module_planner/workflow.py#L1683)给模块提供子模块接口，叶模块看不到兄弟模块如何解释载荷。包括顶层在内，Stage 5 的 `planning_facts` 查询中 IFU 的 14 次查询全部返回空列表，SDC 的 18 次查询中有 13 次返回空列表。[工具](../zerorepo/rtl_impl/kg_agent/planning_graph.py#L399)按事实类型精确匹配，记录里却出现了把 `prediction_operands`、`U1`、`bd_queue` 当作类型的调用。关键接口信息应随任务附带。
- **IFU 联合生成失败后，拆分丢失了共同约定。** 顶层五个块首次联合派发约 521 秒后触发输出 Token 上限，第二次约 600 秒超时，两次均无文件。拆为单块后，事务状态机、命令、就绪和响应四次首交付的 `dependencies` 都为空。共享义务仍在，但没有统一的编码表或对端实现。应先保存公共定义，再按事务拆分，允许分块交付并检查兼容性。
- **读契约修订也没有闭环。** `xact_seq` 新读 `complete_rsp_valid`、`fetch_pc`。两次复核均判为规划错误，却将多个来源拼成一个引文。[验收器](../zerorepo/rtl_impl/module_planner/adaptive.py#L286)要求整段出自单一来源，两次均拒绝。局部重写又超时，最终[降级交付][ihandoff]。应将引用改为逐条来源与原文配对。通过引用检查之后还要验证握手语义。
- **现有检查能定位部分结构问题，缺少事务级验收。** SDC 的 `cmd_controller` 和 `dat_serial` 各重发一次，诊断包含编译通过但 AST 提取不完整。最后 [SDC 组装报告][srep] 10 个模块中 7 个 `observed.complete=false`，组装问题列表仍为空。[整模块骨架](../zerorepo/rtl_impl/module_planner/adaptive.py#L143)统一登记为组合块，行为义务延后验证。两个双时钟 FIFO 的时钟描述都写在一个字符串里，[粒度选择](../zerorepo/rtl_impl/module_planner/workflow.py#L1191)按不同字符串的数量计数，无法识别其中两个时钟域。

**建议**　让生成器能明确返回“当前接口无法实现某需求”，附缺失字段及受影响模块，控制器据此修订计划。组装前按真实接口联合仿真相邻模块。新增检查至少能抓住目标极性相反、访问次数解释不同、描述符数据缺失、PC 无来源四类首稿错误。语法、驱动、解析覆盖和行为验证分别报告。

## 5. 修复与终验　哪些缺陷保留下来，为什么分数会误导判断

### SDC 的高频失配与功能缺口要分别处理

- **最早失配**在 t=100 的 `sd_cmd_oe_o`，其后为 t=120 的 `int_a`、t=140 的 `wb_dat_o`、t=200 的 `wb_ack_o`。80 个 ACK 失配采样全部对应描述符写入，地址 0x60 与 0x80 各 40 个。应单测 16 位存储配置下两个半字的提交和应答，另测命令初始化、卡状态及中断清除。时间先后不能证明这些输出有同一根因。
- **最频繁失配**是 `sd_dat_out_o`。首稿、25 个仿真候选和终验均为 21,907 次。终验波形从 t=10130 起，参考输出为 F、DUT 为 0，双方 `sd_dat_oe_o` 均为 0。测试台逐位比较未驱动期间的值，[生成代码][sdat]在空闲时沿用默认零值。仅在离线统计中剔除这一列，仍有 **848** 个采样点在其他输出上失配。这个数用于定位，不改变验收标准，也不能把这些 DAT 差异解读为 21,907 次传输失败。
- **最危险的已接受补丁**在第 23 轮。[顶层第 161–176 行][sconst]将队列输出接到未使用的线，并固定两队列各空闲 8 项。相对第 19 轮的已接受版本，逐输出失配和从 46,662 降到 23,625，但此后传输控制始终看不到待处理描述符。第 23 轮改动无法解释先前就存在的 DAT 失配。终验 [SRST 定向测试][sprobe]通过，仅证明该读写场景。模型服务余额不足解释了提前停止，无法解释首稿缺失的数据路径。

### IFU 的第一次分歧涉及控制握手，后续 PC 和指令差异相互叠加

终验 t=215 首先出现 ITCM 命令有效与 halt 应答失配。此处 `pipe_flush_req` 与 `ifu_halt_req` 同时为 1。参考 halt 应答为 1，DUT 为 0。[PC 控制第 76 行][ipc]以没有新请求代替“无未完成请求或返回已可见”，而冲刷可以发出重定向请求。两条件并不等价。

t=225 附近，参考仍在处理延迟冲刷，DUT 已解除清除条件并允许指令安装。t=235 起指令有效、PC 有效及若干元数据出现差异，t=245 起 PC 不同。本次 222 个采样点中参考 `ifu_o_valid` 未拉高，DUT 有 33 个高电平采样。测试台也比较无效周期的 PC、指令和元数据。需要补充真实完成取指的正向用例，避免只靠压制 valid 改善分数。

第 2 轮候选尝试给 `irhold` 增加 `complete_pc`，被[补丁接口和时钟检查](../zerorepo/rtl_impl/module_planner/repair_trace.py#L75)拒绝，该轮还有其他违规，不能断言放行即可通过。最终版本保留了本地 PC 计数器，并在部分时序赋值中使用 `#1` 仿真延时。建议固定公共端口，允许通过重新规划同步修改内部生产者、消费者和实例，并检查综合后时序语义。

### 反馈丢失了输出和首错时间

[系统验证器](../rtl_dataset/e203_ifu/verify_test/e203_ifu_system_verify.py#L151)在出现输出失配时只返回前 10 项。[公开反馈转换](../zerorepo/experiments/verification.py#L253)匹配 `First at time`，而实际消息写成 `First mismatch occurred at time`。[计数器](../zerorepo/rtl_impl/debug_agent/sim_reviewer.py#L91)对可见输出求和。两项任务进入仿真的 51 轮日志里，`first_fail_time` 均为 null。原始仿真仍有时间信息。

| IFU 版本 | 调试器可见的失配和 | 完整输出失配和 | 失配输出数 | 失配采样点 | 首错时刻 |
|---|---:|---:|---:|---:|---:|
| 第 13 轮，接受 | 909 | 1,402 | 14 | 201 | 205 |
| 第 14 轮，接受 | 804 | 1,451 | 15 | 201 | 215 |
| 第 29 轮，接受并终验 | 751 | 1,362 | 15 | 201 | 215 |
| 第 30 轮，未接受 | 768 | 1,185 | 15 | 201 | 215 |

第 14 轮首错推迟了，但完整失配和上升。第 30 轮完整和更低，也没有减少错误采样点。任何一种总数都不足以单独选择补丁。应保留全部输出、首错时间、样本数和协议测试结果，把新增违例、数据源被常量替换和已有行为退化单独列出。IFU 的[额外检查][iprobe]为 pending，[日志][icompile]显示 Icarus 无法绑定先使用后声明的信号。两项任务的[内部探针](../zerorepo/experiments/native_probes.py#L93)依赖旧模块名而没有运行。建议为修复阶段另设公开的协议回归用例，继续隔离独立终验。

## 6. 建议的改进顺序和验收标准

| 顺序 | 修改位置 | 最小可验证结果 |
|---|---|---|
| 1 | Stage 1–2 补齐跨模块数据与事件，Stage 3 让两端共用一份接口定义 | 用旧首稿做负例，拒绝缺描述符数据、缺 DMA 基地址、PC 无来源、两位操作被压成一位。允许有证据的等价路径。 |
| 2 | Stage 3–4 按模块选图谱信息，冻结前检查所有实例 | 优先预载关联边，必需字段超出 8 条时单独附带。编译告警按端口和字段归类，不能让未解释的截断进入 ready。 |
| 3 | Stage 5–6 共享编码与小规模联合仿真，允许退回接口规划 | IFU 在 ITCM、BIU 两种目标下分别覆盖 0/1/2 次访问和背压冲刷。SDC 用不同基地址的 Tx/Rx 描述符检查半字顺序、队列计数、DMA 首地址、释放与跨时钟启动。覆盖没有请求时 FIFO 不增加的反例。 |
| 4 | 修复器保留全量反馈，允许关联模块成组变更 | 第 23 轮 SDC 常量替代不能被接受。IFU 补丁可在保持公共端口的前提下加入 PC 通路。回放 51 轮时，反馈能还原每个输出的失配数和首错时间。 |

开始新实验前先修正统计口径，避免误判其他改动的收益。接着固定模型、预算、规格和验证环境，分别加入共享接口、相关图谱检索、联合验收和内部接口重规划。按首稿协议通过率、首稿失配采样、达到首次可用版本的耗时、最终通过率分阶段评价。加入多个任务和重复运行后再评估是否扩大候选搜索、增加预算或调整整模块阈值。

## 7. 证据范围与复核方式

- [12 月 14 日基线事件](../rtl_experiments/_batches/20261214T122355Z_2ee1881e/events.jsonl)显示 IFU 三个必要片段未通过，SDC 最外层错误为导入 `active_header_macros` 失败，二者均未运行终验。[旧版离线回放](../rtl_experiments/_pilot_sources/replay/observations.jsonl)显示 DMA 局部检查通过，IFU 仍有 JALR 重复读和阻塞期间命令不稳。[SRST 日志](../rtl_experiments/_pilot_sources/replay/srst.log)也支持此前的读回退化分析。旧版的[瓶颈分析](rtl_agent_pipeline_bottlenecks.md)适合解释当时的生成与验收风险。新版已能交付，优先级应随证据调整。
- 两个归档目录分别为 [SDC][sroot] 和 [IFU][iroot]。其中 `workspace/plan/state/native/attempts/*/request.json` 记录实际派发，`workspace/generate/snapshots` 保留首稿，`verification/final/rtl` 是终验版本。源码链接指向当前工作区，相应判断以归档请求、编译日志和候选代码为准。
- [逐轮表](rtl_repo_repair_rounds.csv)按调试日志中的 `validation_trial` 排序。每个进入仿真的版本按 `verification/history/calls.jsonl` 关联验证目录，逐文件比对仿真目录的 DUT 与候选，再在临时目录运行归档的 `obj_dir/Vtb`。首稿、终验独立核对。调试结束后的基线复验不重复计轮。静态拒绝行的末列为检查诊断。波形时刻采用测试台时间单位。

[sroot]: ../rtl_experiments/deepseek-v4-pro/sdc/repo/sdc_controller/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001
[iroot]: ../rtl_experiments/deepseek-v4-pro/e203/repo/e203_ifu/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001
[sg]: ../rtl_experiments/deepseek-v4-pro/sdc/repo/sdc_controller/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001/workspace/plan/stage1/responsibility_graph.json
[ig]: ../rtl_experiments/deepseek-v4-pro/e203/repo/e203_ifu/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001/workspace/plan/stage1/responsibility_graph.json
[iu]: ../rtl_experiments/deepseek-v4-pro/e203/repo/e203_ifu/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001/workspace/plan/stage1/responsibility_units.json
[st]: ../rtl_experiments/deepseek-v4-pro/sdc/repo/sdc_controller/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001/verification/final/rtl/transfer_control.v#L129
[stop]: ../rtl_experiments/deepseek-v4-pro/sdc/repo/sdc_controller/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001/verification/final/rtl/sdc_controller.v#L283
[sa]: ../rtl_experiments/deepseek-v4-pro/sdc/repo/sdc_controller/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001/workspace/plan/stage2/architecture.json
[ia]: ../rtl_experiments/deepseek-v4-pro/e203/repo/e203_ifu/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001/workspace/plan/stage2/architecture.json
[sc]: ../rtl_experiments/deepseek-v4-pro/sdc/repo/sdc_controller/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001/workspace/generate/metadata/compiler/sdc_controller/assembly/e81fbc59c8ee8a266cb737eff4ec662222074d720e94b8baa4eb060b6e79a72d/compile.log
[ic]: ../rtl_experiments/deepseek-v4-pro/e203/repo/e203_ifu/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001/workspace/generate/metadata/compiler/e203_ifu/assembly/87fbd9ecd92b9e5f0c3aeff9f5ca3260b8c36f3e10bc0dbe247435c444d64d1e/compile.log
[ssk]: ../rtl_experiments/deepseek-v4-pro/sdc/repo/sdc_controller/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001/workspace/plan/stage3/modules/sdc_controller/skeleton.json#L446
[sbd]: ../rtl_experiments/deepseek-v4-pro/sdc/repo/sdc_controller/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001/workspace/generate/snapshots/c11fbb284d8d03e7700be6851a5a263c77bcdd14289f6a2d48f390620c57462d/first/rtl/bd_queue.v#L53
[sdat]: ../rtl_experiments/deepseek-v4-pro/sdc/repo/sdc_controller/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001/verification/final/rtl/dat_serial.v#L144
[imem]: ../rtl_experiments/deepseek-v4-pro/e203/repo/e203_ifu/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001/workspace/generate/snapshots/162bfaabc14f1497fa95322265bd469b788c99b5eb25f9d079f70678c247c38b/degraded/rtl/e203_ifu_mempath.v#L110
[itop]: ../rtl_experiments/deepseek-v4-pro/e203/repo/e203_ifu/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001/workspace/generate/snapshots/162bfaabc14f1497fa95322265bd469b788c99b5eb25f9d079f70678c247c38b/degraded/rtl/e203_ifu.v#L373
[ihold]: ../rtl_experiments/deepseek-v4-pro/e203/repo/e203_ifu/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001/verification/final/rtl/e203_ifu_irhold.v#L47
[ihandoff]: ../rtl_experiments/deepseek-v4-pro/e203/repo/e203_ifu/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001/workspace/generate/metadata/assembly_handoff.json
[srep]: ../rtl_experiments/deepseek-v4-pro/sdc/repo/sdc_controller/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001/workspace/generate/metadata/assembly_report.json
[sconst]: ../rtl_experiments/deepseek-v4-pro/sdc/repo/sdc_controller/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001/verification/final/rtl/sdc_controller.v#L161
[sprobe]: ../rtl_experiments/deepseek-v4-pro/sdc/repo/sdc_controller/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001/verification/final/result/held_out.json
[ipc]: ../rtl_experiments/deepseek-v4-pro/e203/repo/e203_ifu/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001/verification/final/rtl/e203_ifu_pcctrl.v#L76
[iprobe]: ../rtl_experiments/deepseek-v4-pro/e203/repo/e203_ifu/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001/verification/final/result/held_out.json
[icompile]: ../rtl_experiments/deepseek-v4-pro/e203/repo/e203_ifu/adaptive_v2/20261215T080726Z_0302e0fb/run_001/attempt_001/verification/final/result/held_out/compile.log
