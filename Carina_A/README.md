# Carina_A：意图驱动规约与测试（审计状态）

Carina_A 实现 IDEA/SYSTEM 中的工作流：依赖 Agent 先选择并补全编译依赖，Agent1 用两到三句自然语言描述函数意图，Agent2 只根据 Agent1 的意图 JSON 生成 ACSL，随后本地流程把 ACSL 嵌入依赖完整的函数单元交给 Frama-C，Agent3 根据本地规约义务生成测试并记录 oracle 执行情况。当前运行明确关闭外部需求文档分析；`Carina_A/arifact/agent/` 中保存每个阶段实际使用的 agent、system prompt、domain 说明和 JSON schema，这些资源是运行时输入的一部分。

当前版本是 **1.3 的可审计工作流实现**：代码、提示词资源、schema、失败语义和复现记录均已落地。用户层运行结果保持简洁，阶段结果按 `agent0/`、`agent1/`、`agent2/`、`agent3/` 分开，通用调试证据位于 `.debug/`；一次运行是否完成、是否存在可确认缺陷，仍由该次真实 Kimi/Frama-C/oracle 证据决定。

## 真实性和失败语义

- Kimi 请求、JSON 解析或 schema 校验超时/失败时，该阶段状态必须是 `failed`，并保留错误、请求摘要和 trace。失败阶段没有有效的意图、规约或测试结果，不能用离线启发式结果冒充 Kimi 输出。
- 正式 `analyze` 没有 offline 分支。缺少 API key、Kimi 超时或阶段校验失败时，流程直接结束为 `blocked`/`failed`，只保留输入快照和错误 trace，不生成替代意图、规约、测试或问题结论。
- Frama-C 未运行、超时、解析失败或证明目标未知时，报告必须保留相应的 `unavailable`、`timeout`、`spec-error` 或 `unproved` 状态。未证明不等于已证明，也不等于实现错误。
- 实现观察和未证明目标不会被宣传为已确认的意图违背；只有可追溯的规约义务、真实 Frama-C/普通 C 执行证据和 Agent3 诊断支持时，才会进一步分类。
- CLI 在任一必需阶段失败或报告包含失败状态时返回非零退出码。请把退出码和 `result.json` 中的状态一起作为用户层结果；需要审计时再查看 `.debug/full_result.json` 中的 stage ledger，不能只看生成了报告文件这一事实。
- 测试 harness 使用普通 C 编译器；Carina_A 不添加 ASan、UBSan 或任何 `-fsanitize` instrumentation。Frama-C 仍是独立的可选验证器，不会被其他工具静默替代。
- `--requirements` 仍作为旧命令的兼容参数保留，但当前流程不会读取或发送需求文档。Agent2 只返回 ACSL；`candidate_unverified` 是本地嵌入和验证前的状态，`blocked` 只用于流程无法继续的情况。

报告中的 `OMG`、`MAYA` 和 `UNRESOLVED` 是保守分类标签。标签必须能追溯到对应的需求引用、规约 obligation、Frama-C 诊断或已执行 oracle；没有这些证据时，报告只能记录“未完成”或“未知”。

## 运行目录的阅读方式

一次运行的主入口只有四类文件：

- `agent1/intent.md`：单独运行 Agent1 时给人的两到三句自然语言意图；
- `agent0/`、`agent1/`、`agent2/`、`agent3/`：单独运行各阶段时的正式结果；依赖交接位于 `agent0/`，意图位于 `agent1/`，规约和组合后的验证源码位于 `agent2/`，测试结果位于 `agent3/`；
- `verification.c`（多模块时为 `verification/`）：完整流程生成的包含依赖头文件、原函数和 Agent2 ACSL 的验证单元；完整流程的公共报告仍保持原有入口；
- `dependencies/`：验证源码实际解析到的 typedef/macro 头文件副本；
- `verification.log`（多模块时为 `logs/`）：Frama-C/WP 原始日志；
- `result.json`：状态、规约依据、证明计数和上述文件的路径。

完整流程的 Agent JSON、Kimi trace/cache、源码快照、依赖清单、测试过程和内部 stage ledger 位于对应的 `agentN/` 或 `.debug/`。`.debug/` 只放通用调试信息；完整流程的内部结果保存在 `.debug/full_result.json`。

## Agent1/Agent2 的信息边界

依赖 Agent Round1 接收函数和系统目录清单，只输出需要参考的相对路径；Round2 接收这些文件的完整内容，只输出保留原函数逻辑的依赖完整函数单元。Round2 会校验原函数去掉空白后仍完整存在。

Agent1 分两轮运行：Round1 只生成 `intent`；Round2 原样保留 `intent`，额外生成 `variable_mapping`，把意图中的功能概念对应到源码变量。单独运行时，`agent1/intent.md` 只呈现第一字段，完整两轮结果保存在 `agent1/agent1_intent.json`。Agent2 只接收这个 JSON 中的 `intent` 和 `variable_mapping`，返回一个只含 `acsl` 的 JSON；函数源码和依赖文件不发送给 Agent2。Agent2 阶段随后由本地代码把 ACSL 嵌入 `agent0/dependency_unit.c`，在 `agent2/agent2_verification.c` 中保存组合后的验证源码，方便审阅和验证；完整流程再把同样的组合结果交给 Frama-C。

运行时使用各 Agent 目录下的 prompt 和 schema；`system.txt` 是同步副本。依赖 Agent 的 Round1/Round2、Agent1 意图和 Agent2 规约均由 Kimi 完成，缺少 Kimi 时流程阻塞。

## 运行

从仓库根目录运行：

```bash
PYTHONPATH=Carina_A python3 Carina_A/carina_a.py analyze \
  --sut dataset/AerospaceToySystem \
  --out Carina_A/runs/my-run
```

对于没有显式 `#include`、但使用生成代码类型或宏的独立示例，可以显式提供依赖根目录：

```bash
PYTHONPATH=Carina_A python3 Carina_A/carina_a.py analyze \
  --sut Carina_A/example/example_test_agent/agentTest.c \
  --include-root dataset/AerospaceToySystem/src_ctrl \
  --out Carina_A/runs/example-with-deps
```

inventory 会按符号搜索唯一的 typedef/macro 定义，记录 `dependency_resolution`；生成的 Frama-C unit 会显式 include 已解析的头文件。未解析或有多个候选时会记录为 unresolved/ambiguous，不会静默选择。

配置 `MOONSHOT_API_KEY` 或 `API/.env` 后，默认流程才会调用 Kimi。客户端使用有限超时、有限重试、内容寻址缓存和脱敏 trace；密钥不写入报告、缓存或日志。响应 schema 不通过时，客户端会把校验错误反馈给下一次请求；若仍失败，流程结束为失败状态。

需要检查输入和文件清单时，应使用独立的 inventory/doctor 工具；它不属于正式分析流程，也不产生语义结论。验证结果写入指定目录，先看 `result.json`、`intent.md`、验证源码和 WP 日志；需要审计或复现时再进入 `.debug/` 查看完整 stage ledger、证据 ID、obligation ID、Kimi trace/cache 和源码快照。审计时先检查 CLI 退出码，再检查结果状态；不要把旧的 `runs/` 报告当作当前运行的证明。

需要单独观察依赖 Agent、Agent1、Agent2 或 Agent3 时，使用根目录的 `Carina_A/agent_cli.py`，例如 `python Carina_A/agent_cli.py dependency1 --input Carina_A/example/example_test_agent/agentTest.c`。程序会自动选择单函数输入、查找可用依赖，并把每次新流程写入下一个不重名的 `Carina_A/runs/runN`；后续阶段使用同一个 `--input` 自动继续最近一次对应运行。每个 run 直接并列放置 `.debug/`、`agent0/`、`agent1/`、`agent2/`、`agent3/`，不再把不同 Agent 的结果混在根目录。Agent1 Round1 返回后会立即保存在 `agent1/agent1_round1.json`，Round2 失败时重新执行会复用这份 checkpoint。旧版的 `--sut`、`--function`、`--include-root`、`--out` 参数仍可兼容旧脚本。可直接复制的命令保存在 [`COMMAND.md`](COMMAND.md)。

## 与研究目标的对应关系

该工具把 IDEA 中的“意图恢复—规约生成—规约驱动测试”实现为可复核的实验流程。对完整数据集逐函数运行是真实的执行批次，不是代码中的离线占位；只有相应批次完成 Kimi、Frama-C 和可执行 oracle，才能计算覆盖率或报告确定的实现缺陷。在这些证据完成前，任何“高覆盖率”“已发现 RTE”或“几乎没有优化空间”的说法都不属于已验证事实。
