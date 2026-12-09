# RTLRepo 的消融结果与问题分析

## 总体判断

**RTLRepo 前面花了很多时间定计划，但有些错误要等整套代码跑起来才看得见。等出了错，流程又不容易回去改原来的计划。** 这就是规划、生成和调试三个阶段连起来以后，既会慢、又会反复返工的原因。

这次实验里，完整组多通过的只有 ALU。三列消融都通过同样的两项 AES。比较其中的规划和生成对照，五项终验逐项相同。

| 任务 | RTLRepo | w/o Debug | w/o Debug & Generation | w/o Debug, Generation & Planning |
| --- | --- | --- | --- | --- |
| `aes_cipher_top` | 通过 | 通过 | 通过 | 通过 |
| `aes_inv_cipher_top` | 通过 | 通过 | 通过 | 通过 |
| `sdc_controller` | 失败 | 失败 | 失败 | 失败 |
| `e203_ifu` | 失败 | 失败 | 失败 | 失败 |
| `e203_exu_alu` | 通过 | 失败 | 失败 | 失败 |
| 通过数 | 3/5 | 2/5 | 2/5 | 2/5 |

## 一、规划阶段

### 1. 一个小格式错误，触发整块重写

**模型只需要改一项，程序却让它重写整个块。** 一个块除了格式，还写着这段代码负责哪些事、可以改哪些信号。整块重写时，这些原本正确的内容也可能被改掉。

AES 控制器的原稿把「时钟上升沿」和「复位下降沿」写在了一项里，检查程序要求分成两项。第一次重试时，模型分对了，却还把原本由其他代码块负责的三个输出加进了控制器的写入清单。检查程序接着报错，说这三个信号都由两段代码负责写。于是原本只需改一项，现在要再修三个块。 [初次输出][aes-initial] · [第一次修改][aes-repair] · [校验与修复范围][planning-checks]

我把当时的原稿拿出来，只拆开那一项，再跑同一个骨架检查，直接通过了。这个例子说明，**程序能确定怎么修的格式错误，交给模型重写会多花时间，还可能引出新的冲突。** [重试的输入记录][aes-payload]

### 2. 后面查的是有没有照着计划写，计划本身可能写错

**检查代码时，程序拿规划稿当标准。规划稿里的错误也就跟着传下去了。** 对照规划稿能发现生成代码有没有擅自改接口，但还需要先用原规格核对这份规划稿。

例如 SDC 的规格要求端口叫 `card_detect`，规划写成了 `card_detect_i`。生成代码也用了 `card_detect_i`，所以和规划稿比对时没有问题。到了系统测试，测试找的是规格里的 `card_detect`，于是才报缺端口。这里换一个生成器，如果它同样照着这份规划写，还是会写出同样的端口名。**顶层端口、方向和位宽应直接跟规格比对，在规划交给生成器之前就发现这类错误。** [SDC 规格][sdc-spec] · [SDC 规划稿][sdc-skeleton] · [组装检查][merge]

### 3. 模型能说明为什么选一种划分，选得好不好还要看代码能不能跑

**现在的架构评审发生在写代码之前，模型只能根据文字判断哪种划分更容易实现。** 多评一次能得到另一种意见，但依然缺少实际结果来判断谁说得对。

IFU 负责从内存取指令。一种方案拆成 9 个子模块，第一轮评审喜欢它，因为每个模块小、分工清楚。另一种拆成 5 个，第二轮评审选它，因为模块之间需要配合的地方少。最后选了 9 个的方案。两轮其实是在权衡两件不同的事：单个模块好不好写，写完以后模块之间好不好配合。 [IFU 方案和两轮排序][ifu-architecture] · [架构选择代码][stage2]

可以用一个具体场景来分辨。一次取指需要向内存发两次命令，第二次发出时内存还没准备好。这时地址要一直保留到内存接收为止。分成多个模块后，要说清哪个模块记地址、哪个模块等待接收，以及什么时候能丢掉旧地址。**让两种划分都跑这个场景，才能知道多拆几块是省事还是增加了返工。** 现有记录实现的是被选中的方案，另一个方案的表现需要实测。 [IFU 二次取指规格][ifu-spec]

## 二、生成阶段

### 4. 代码拆开写以后，几个片段缺少同一条行为规则

**有些代码可以分开写，但它们要共用一条规则。只告诉每块读哪根线，没告诉它什么时候读，就可能算错。** 现在逐块生成时，每块主要看到自己的要求和直接相邻的代码。检查程序能核对它是否读写了允许的信号，但这还不足以判断读的是哪一刻的数据。 [片段生成与检查][generate]

以 ALU 的除法为例。假设开始算 `100 ÷ 5`，算到一半时，外部输入线上已经变成了 7。这笔除法还要继续用 5。规划告诉负责计算的代码可以读 `i_rs2`，也就是除数的输入线，但没有明确告诉它，开始时要记住除数，后面几步都用那个值。结果第 39 次提交的代码每算一步仍读当前的输入，测试结果还有两处对不上。 [ALU 需求][alu-requirements] · [乘除法块的规划][alu-muldiv-skeleton] · [第 39 次提交][alu-before-divisor]

第 40 次同时改了负责保存数据和负责计算的代码。开始时把除数记在寄存器里，计算时再读记下来的值。测试通过了。这个修复解释了为什么**有时让模型反复重写一个片段没有用，因为正确做法需要几个地方一起改。** 科研上可以先保留原分法，只补「何时记住除数」这条要求。然后保留这条要求，改为一起生成保存和计算的代码。两次分别改变一件事，可以看出主要是计划漏写了规则，还是原来的分法让这件事太难实现。 [第 40 次提交][alu-after-divisor] · [验证记录][alu-repair]

### 5. 一处公共文件出错，程序把它当成了很多段代码的问题

**这一处慢，是因为多个生成任务共用同一个编译环境，出错后却逐段处理。** 公共文件找不到时，编译器还没法检查代码写得对不对。这类问题应先集中修好环境，再检查受影响的代码。

IFU 的请求控制模块在组装时还缺 26 段代码。翻这些段的失败记录，可以看到 26 段都曾报找不到 `config.v`。这是大家共用的编译设置文件。到了 Stage6，也就是把各段代码拼成完整模块的步骤，程序要求模型在一次回答里补齐全部 26 段，并且每段都要重新过检查。只要漏一段或有一段不合格，这次提交就不会被采用。这次没有补成功，系统调试接手时仍有缺件。 [IFU 的 26 段记录][ifu-handoff] · [一次补齐的代码规则][merge]

解决这类问题的顺序很具体。**先恢复公共文件，再把已经写过的候选代码重新送去检查。** 检查后还缺哪几段，再决定要重写什么。这样也能分清，哪些时间花在同一个环境故障上，哪些时间真的是片段划分得太细造成的。

## 三、调试阶段

### 6. 图谱指出了相关的代码，修改前还要查清错在哪一步

**当前流程允许 agent 看到几个相关信号就试一版修改。** 图谱可以告诉它一个信号由哪些地方影响，但还需要看仿真里实际发生的先后顺序，才能判断哪一处真应该改。工具支持检查和记录判断，也允许 agent 提交未经这一步核对的修改。 [调查工具][investigation] · [候选提交逻辑][debug-session]

比如 IFU 发下一次取指命令太晚，有两种可能。第一种是上一次的响应到了接口，但模块内部还没接走。第二种是旧响应已经接走、内存也准备好了，发命令的逻辑却没启动。第一种该查接收响应的代码，第二种该查发送命令的代码。可以先用仿真记录确认旧响应有没有被接走，再决定查哪边。实际运行里，IFU 剩下 80 处差异后，agent 试过改响应时间、接收条件等，部分修改让差异升到了几百处。 [IFU 请求与响应规则][ifu-spec] · [调查记录][ifu-investigation] · [实际修复顺序][ifu-repair]

图谱在论文里到底有多少贡献，可以用这类问题来测。让两边用同一份错误代码、同样的仿真和修改预算，都先查清上面说的那一步。只给其中一边图谱，比较它是否更快找到该看的信号，以及之后少改错了几次。

## 这些原因怎样解释消融

- **规划没有显示终验收益。** 外部接口可能在计划里被写错，架构评审也还没检查真正难写的场景。你的规划方法要有说服力，需要证明它能提前避免具体错误，或者让后面少改几轮。
- **生成没有显示终验收益。** 两种生成器用同一份计划，可能继承同一个问题。还要直接看首版代码，比较谁能先跑仿真、在哪个场景先出错，以及之后要返工多少。
- **完整调试多修通了 ALU。** 通过的补丁把除数在开始时保存了下来。这说明最后的修复补上了前面没有讲清的规则。要证明图谱本身有用，还要在同样的修复流程里只切换图谱，观察发现这个错误的速度。

**工程上先修两项最明确的浪费：格式问题别让模型整块重写，共用编译环境先检查。科研上先做 ALU 的小对照：只补一条「除数什么时候保存」的规则，看首版能否少犯同一个错误。** 这样可以直接验证规划里什么信息值得提前写清楚。

[aes-initial]: ../rtl_experiments/deepseek-v4-pro/ours_full/20261202T101806Z_fff7ee47/aes_cipher_top/run_001/attempt_001/workspace/plan/traces/requests/stage3_module_skeletons/aes_cipher_ctrl/21a3a1c0a06d4729b67851e6450be08b/attempt_1.partial.txt
[aes-repair]: ../rtl_experiments/deepseek-v4-pro/ours_full/20261202T101806Z_fff7ee47/aes_cipher_top/run_001/attempt_001/workspace/plan/traces/requests/stage3_module_skeletons/aes_cipher_ctrl/fc8566b47c4d47b79fde2d6958cb4099/attempt_1.partial.txt
[planning-checks]: ../zerorepo/rtl_impl/module_planner/utils/compact_planning.py
[aes-payload]: ../rtl_experiments/deepseek-v4-pro/ours_full/20261202T101806Z_fff7ee47/aes_cipher_top/run_001/attempt_001/workspace/plan/payload_usage.jsonl
[sdc-spec]: ../rtl_dataset/sdc_controller/sdc_controller_system.md#L39
[sdc-skeleton]: ../rtl_experiments/deepseek-v4-pro/ours_full/20261202T101806Z_fff7ee47/sdc_controller/run_001/attempt_001/artifacts/plan/stage3/modules/sdc_controller/skeleton.json
[merge]: ../zerorepo/rtl_impl/module_planner/agents/stage6_merge_agent.py
[ifu-architecture]: ../rtl_experiments/deepseek-v4-pro/ours_full/20261202T101806Z_fff7ee47/e203_ifu/run_001/attempt_001/artifacts/plan/stage2/architecture.json
[stage2]: ../zerorepo/rtl_impl/module_planner/agents/stage2_agent.py
[ifu-spec]: ../rtl_dataset/e203_ifu/e203_ifu_system.md#L940
[generate]: ../zerorepo/rtl_impl/module_planner/agents/stage5_agent.py
[alu-requirements]: ../rtl_experiments/deepseek-v4-pro/ours_full/20261202T101806Z_fff7ee47/e203_exu_alu/run_001/attempt_001/artifacts/plan/stage1/requirements.json
[alu-muldiv-skeleton]: ../rtl_experiments/deepseek-v4-pro/ours_full/20261202T101806Z_fff7ee47/e203_exu_alu/run_001/attempt_001/artifacts/plan/stage3/modules/e203_exu_alu_muldiv_ctrl/skeleton.json
[alu-before-divisor]: ../rtl_experiments/deepseek-v4-pro/ours_full/20261202T101806Z_fff7ee47/e203_exu_alu/run_001/attempt_001/workspace/debug/system/e203_exu_alu/state/codex_private/candidates/candidate_5782227e8ba1/revision_004/merged/e203_exu_alu_muldiv_ctrl.v
[alu-after-divisor]: ../rtl_experiments/deepseek-v4-pro/ours_full/20261202T101806Z_fff7ee47/e203_exu_alu/run_001/attempt_001/workspace/debug/system/e203_exu_alu/state/codex_private/candidates/candidate_5782227e8ba1/revision_005/merged/e203_exu_alu_muldiv_ctrl.v
[alu-repair]: ../rtl_experiments/deepseek-v4-pro/ours_full/20261202T101806Z_fff7ee47/e203_exu_alu/run_001/attempt_001/workspace/debug/system/e203_exu_alu/state/codex_private/journal/codex_validation_journal.jsonl
[ifu-handoff]: ../rtl_experiments/deepseek-v4-pro/ours_full/20261202T101806Z_fff7ee47/e203_ifu/run_001/attempt_001/artifacts/assembly_handoff.json
[investigation]: ../zerorepo/rtl_impl/debug_agent/investigation.py
[debug-session]: ../zerorepo/rtl_impl/codex_debug/session.py
[ifu-investigation]: ../rtl_experiments/deepseek-v4-pro/ours_full/20261202T101806Z_fff7ee47/e203_ifu/run_001/attempt_001/workspace/debug/system/e203_ifu/state/codex_private/journal/investigation_journal.jsonl
[ifu-repair]: ../rtl_experiments/deepseek-v4-pro/ours_full/20261202T101806Z_fff7ee47/e203_ifu/run_001/attempt_001/workspace/debug/system/e203_ifu/state/codex_private/journal/codex_validation_journal.jsonl
