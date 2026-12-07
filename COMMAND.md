# Carina_A 命令

从仓库根目录执行。每条命令只需要提供输入 C 文件，程序会自动选择函数、查找依赖，并把结果写入下一个不重名的 `Carina_A/runs/runN` 目录。

## 依赖 Round1

```bash
python Carina_A/agent_cli.py dependency1 --input example/example_test_agent/agentTest.c
```

这一步会新建一个运行目录，例如 `Carina_A/runs/run1`，并在 `run1/agent0/` 生成 `dependency_round1.json`。

## 依赖 Round2

```bash
python Carina_A/agent_cli.py dependency2 --input example/example_test_agent/agentTest.c
```

程序会找到该输入最近一次已完成的 Round1 运行，在同一个 `agent0/` 中生成 `dependency_round2.json` 和 `dependency_unit.c`。

## Agent1：生成意图

```bash
python Carina_A/agent_cli.py agent1 --input example/example_test_agent/agentTest.c
```

Agent1 会连续运行两轮，在 `agent1/` 中生成 `intent_round1.md`、`intent.md` 和 `agent1_intent.json`。

Round1 返回后会立即保存；如果 Round2 因 Kimi 暂时失败，重新执行这条命令会读取 `agent1/agent1_round1.json`，直接继续 Round2。

## Agent2：生成规约并组合验证源码

```bash
python Carina_A/agent_cli.py agent2 --input example/example_test_agent/agentTest.c
```

Agent2 只接收 `agent1/agent1_intent.json`，在 `agent2/` 中生成 `agent2_contract.json`；本地流程把 ACSL 嵌入依赖完整函数，生成 `agent2_verification.c`。

## Agent3：生成并执行测试

```bash
python Carina_A/agent_cli.py agent3 --input example/example_test_agent/agentTest.c
```

Agent3 会找到最近一次已有 Agent2 规约的运行，并在 `agent3/` 中写入 `agent3_result.json`。

每次重新从 `dependency1` 开始都会新建下一个 `runN`，不会覆盖以前的结果。通用调试信息位于 `.debug/`，各 Agent 的正式结果分别位于 `agent0/`、`agent1/`、`agent2/`、`agent3/`。旧版的 `--sut`、`--function`、`--include-root`、`--out` 参数仍可用于兼容旧脚本，但日常运行不需要填写。

## 清理所有运行结果

```bash
bash clean.sh
```

该命令只清理 `Carina_A/runs/` 下的内容，并保留 `runs` 目录本身。

## Carina_B：日常配置

常用设置集中在 [Carina_B/run.config](Carina_B/run.config)，文件内有取值和单位提示。修改保存后，下一次命令自动读取，日常无需反复填写环境变量或修改 Python 代码。

| 配置位置 | 常用内容 |
| --- | --- |
| `[llm]` | 后端、DeepSeek/Kimi 各自的模型、思考开关、推理强度 `reasoning_effort`、token 上限、超时秒数、API 重试次数、响应复用 `reuse_cache` |
| `[repair]` | EX1 开关 `cheat_enabled` 和默认轮数 `cheat_iterations`；普通 PS 修复已冻结 |
| `[verus]` | Verus 超时秒数、可选封装命令；命令留空时自动查找 |
| `[endpoints]` | 各后端的完整接口地址；留空时使用内置地址 |

优先级为：命令行或 API 显式参数 → 对应环境变量 → `run.config` → 内置默认。密钥继续放在环境变量或本地 `API/.env`，配置文件不保存密钥。
DeepSeek 直连和 DMX 共用 `deepseek_model`；Kimi 使用 `kimi_model`，切换 `backend` 时自动选择对应模型。

`[llm] reuse_cache = false` 为默认值。再次执行已完成的 `agent2`、`agent4`，或通过 `--run` 重跑已完成的 Agent1 阶段，会重新请求模型生成当前阶段。上游已保存结果仍供后续阶段读取；失败或中断后继续运行时，可沿用已完成轮次的检查点，批次 `--resume` 也会跳过已有完成记录。
需要调试相同响应时，可将 `reuse_cache` 设为 `true` 恢复复用。调用 trace 始终保存；默认不读写模型响应缓存。

设置文件中的 EX1 轮数可用本次命令临时覆盖：

```bash
python Carina_B/agent_cli.py verify --iter 2
```

`verify`、`analyze`、`batch` 当前只执行 EX1。`--iter N` 设置最多 N 轮 EX1，正整数同时开启 EX1；`--no-cheat` 可显式关闭。`--iter 0` 只做初验。省略轮数时读取 `cheat_enabled` 和 `cheat_iterations`；旧 `iterations` 字段不会启用普通 PS 修复。`--cheat-iter` 是 `--iter` 的兼容别名，两者同时填写时采用最后一个值。

即使文件开启了 EX1，本次也可关闭：

```bash
python Carina_B/agent_cli.py verify --no-cheat
```

## Carina_B：临时选择 LLM 后端

初始配置使用 `deepseek` 直连；日常可在 `run.config` 的 `[llm] backend` 中选择 `deepseek`、`dmx-deepseek` 或 `kimi`。只想覆盖本次命令时，可使用环境变量：

```bash
CARINA_LLM_BACKEND=dmx-deepseek python Carina_B/agent_cli.py agent1
```

`DMX_API_KEY` 单独放在环境变量或 `API/.env` 中。`DMX_API_URL` 默认是
`https://www.dmxapi.cn/v1/chat/completions`，可覆盖为完整接口地址。
直连与 DMX 统一使用 `DEEPSEEK_MODEL`（默认 `deepseek-flash`），切换后端只切换请求路由和密钥，模型配置共享。
当前原厂别名 `deepseek-flash` 对应 DeepSeek-V4.1-Flash-1017，见 [DeepSeek 2026-10-17 更新](https://api-docs.deepseek.com/updates/)。DMX 适配层按该平台的 [配置示例](https://doc.dmxapi.cn/octop.html) 和 [请求示例](https://doc.dmxapi.cn/dmxapi-cost.html)，使用同版本 ID `deepseek-v4.1-flash-1017` 发送请求；日志和 trace 分别记录配置 `model` 与实际请求 `request_model`。
思考模式沿用 `DEEPSEEK_THINKING`。`[llm] reasoning_effort = low` 保留思考并采用轻量强度，另可选 `high`（深入）、`max`（最强）；`thinking = disabled` 时此项无效。环境变量 `DEEPSEEK_REASONING_EFFORT` 优先于文件，DeepSeek 与 DMX 共用设置，实际支持取决于后端，Kimi 不使用此项。
直连和 DMX 共用 `DEEPSEEK_MAX_TOKENS`，单次生成上限默认 32768 tokens，可设置为正整数，例如 65536。
额度包含思考内容与最终正文，输入上下文额度独立；实际消耗按模型返回的用量统计记录。
日志以 `dmx-deepseek` 独立区分，开启响应复用时缓存也单独区分。

提高本次生成额度：

```bash
DEEPSEEK_MAX_TOKENS=65536 python Carina_B/agent_cli.py verify
```

DeepSeek/DMX 收到 `finish_reason=length` 时，在剩余 `retries` 内提高预算并完整重生 JSON，最多 65536 tokens；截断内容不作为有效结果或续写输入。网络错误和预算恢复共享重试次数，耗尽后明确记录失败并保留已完成阶段。

当前运行的验证与修复使用该后端：

```bash
CARINA_LLM_BACKEND=dmx-deepseek python Carina_B/agent_cli.py verify
```

初验由本地 Verus 执行；只有进入 LLM 修复时才使用所选后端，默认重新请求模型。主动开启 `reuse_cache` 后，命中响应缓存会在日志中说明。
切回直连时使用 `CARINA_LLM_BACKEND=deepseek`，切到原有 Kimi 时使用 `CARINA_LLM_BACKEND=kimi`。

## Carina_B：按题目取样运行 CodeNet_Rust

遍历数据集中的题目，每题最多取一个正确提交和一个错误提交，再按原始行号顺序运行完整流程。使用当前 `run.config` 的 DMX、DeepSeek V4.1 Flash、`low` 思考；关闭正常修复，初验未证明或出现规约错误时直接进入最多两轮 EX1 作弊修复：

```bash
python Carina_B/carina_b.py batch --input dataset/CodeNet_Rust/records.jsonl
```

CodeNet 按题目 ID `p_id` 分组，同题的多份提交共享题目需求。正例取 `Accepted`，负例优先取 `Wrong Answer`；缺少一类时只取现有的一条，不补第二条同类。`Judge Not Available` 不作为确定负例。没有 CodeNet 元数据的 JSONL 按原始需求文本分组。原始数据文件保留不动，选中哪些行写入批次的 `selection.json`；正确性标签仅用于本地取样和对照，不发送给 LLM。

新建批次默认保留完整源码、文件内函数与依赖，为所有非 `main` 函数分别生成规约并统一验证。`main` 保留在普通 Rust 部分，参与编译检查，本轮不证明它；多个函数、普通导入或无参数函数不再触发旧的单函数筛选。没有非 `main` 函数或无法安全识别验证范围的条目仍跳过，进入流程后遇到的工具限制按实际诊断记录。受支持的函数内打印仍通过输出迹验证。该命令不使用 `list1`，也不改变交互命令当前选中的 case。

本地预筛选跳过项不创建 `runN`、不占用运行编号，终端仅显示黄色 `【跳过：N】`，`N` 是本批次累计跳过数，恢复批次后继续计数。详细原因只保留在批次的 `results.jsonl` 中，`progress.json` 与 `summary.json` 保留 `skipped` 计数。模型请求和修复轮次照常显示；已进入流程后的未证明、工具错误或 `unsupported` 结果仍保留运行目录并分别记录，不统称为跳过。

单条模型或工具错误会保留失败记录并继续下一条，执行错误与规约未证明分别统计；失败后不会再选同题的其他提交补位。真正进入处理流程的 case 将材料保存在独立的 `runs/runN/`；批次目录 `runs/batchN/` 保存取样清单 `selection.json`、进度 `progress.json`、逐条 `results.jsonl` 和汇总 `summary.json`。批处理不改变交互命令的当前 case 或 `list1` 进度。

批次 `counts` 按每条最后一次实际 Verus 验证结果统计：EX1 复验通过时计入 `proved`；EX1 没有实际复验时沿用原验证结论，执行错误仍计入 `failed`。EX1 通过表示修改后的规约已证明，不能据此认定原需求已证明。`results.jsonl` 中，`final_result_source` 为 `EX1` 表示实际进行了 EX1 复验，为 `original` 表示沿用原阶段结果；跳过或执行异常时也为 `original`，不代表一定运行了验证。有原验证结果时记录 `original_verification_outcome` 和 `original_detail_status`；有 EX1 复验时另记 `cheat_verification_outcome`、`cheat_detail_status` 和 `requirements_fidelity: false`。各 `runN/result.json` 中的原验证与 EX1 结果仍分别保存。

恢复旧批次时保留历史逐条记录；`legacy_original_entries` 记录沿用旧统计方式的历史条数（包括跳过项），这些条目的 EX1 结论未纳入该历史记录，不能从缺失的运行材料中还原。新记录使用 `outcome_policy: final_verification_v1`。

按 `Ctrl+C` 后，可继续终端提示的批次目录，例如：

```bash
python Carina_B/carina_b.py batch --resume Carina_B/runs/batch1
```

继续时沿用该批次保存的验证范围，保留已记录完成、失败或跳过的条目；未完成当前条沿用已有运行材料。旧批次仍按原来的单函数范围恢复，`--resume` 不会重新处理旧的跳过项。要用新方式重新评估数据集，请运行上面的新建批次命令，原批次保留作对照。早期批次恢复时仍可升级题目取样规则，历史记录计入该题的两个名额，`statistics.legacy_count` 记录保留的历史条数。清理 `runs/` 会同时删除批次进度。

仅在检查批处理入口时限制为取样清单中的前五条（这条不是按全部题目运行的命令）：

```bash
python Carina_B/carina_b.py batch --input dataset/CodeNet_Rust/records.jsonl --limit 5
```

`--start-row N` 可指定从第 N 条开始，行号从 0 起。`--function solve` 可显式切回指定单个独立函数的范围；未指定时验证全部非 `main` 函数。`--iter N` 设置 EX1 轮数，`--iter 0` 只做初验；不传时沿用 `run.config` 的 EX1 设置。

## Carina_B：Req Agent

默认沿用上次选择的 case，包括下文的自定义 case；首次使用 CodeNet 时从 `row 0`（`s694813024`）开始。
未指定 `--case` 或 `--input` 时，`--new-run` 用来从默认 CodeNet 数据集中随机换一个 case，后续命令继续使用新选中的数据。
`--row N` 可手动指定数据序号，从 0 开始；B 的结果单独保存在 `Carina_B/runs/runN`。

```bash
python Carina_B/agent_cli.py agent1
```

当前 `run.config` 的 `[agent1] round2_enabled = false`：每次执行都自动新建下一个 `runN`，只调用模型拆解原子需求，再在本地组装 `agent1/req.json`。Round2 的函数分析与变量映射暂时冻结；实现和提示词仍保留，将开关改为 `true` 可恢复。Agent2 的两轮规约生成不受影响。
后续 `agent2` 和 `verify` 命令自动接着同一条数据的最新运行。

随机换一个 case 并运行 Agent1：

```bash
python Carina_B/agent_cli.py agent1 --new-run
```

按整理好的 20 条名单顺序换 case 并运行 Agent1：

```bash
python Carina_B/agent_cli.py agent1 --new-run list1
```

名单见 [list1 小记录](Carina_B/case_lists/list1.md)：15 条 Accepted、5 条 Wrong Answer，指定的计算函数均无打印。
首次选择第 1 条，之后每次前进一条；普通 `agent1`、`agent2`、`verify` 继续当前条，不推进名单。
支持 `--newrun list1`、`-newrun list1` 的等价写法；未指定 `--case` 或 `--input` 且不带名单名的 `--new-run` 回到默认 CodeNet 随机换 case。
进度随当前 case 一起保存，清理 runs 后保留；20 条用完会明确提示，不会自动循环。
若要重试当前 case，使用不带 `--new-run` 的命令。

按 [list2 小记录](Carina_B/case_lists/list2.md) 中的 10 条较简单负例依次运行 Agent1：

```bash
python Carina_B/agent_cli.py agent1 --new-run list2
```

list2 覆盖 10 个不同题目，全部为 `false / Wrong Answer`。指定核心函数有参数和返回值、内部无打印：8 个不含循环，2 个只有单层循环。其中 3 条复用 list1 较简单的负例，另外 7 条为新增提交；两份名单分别记录进度。

选择 list2 下一条并一次完成生成和初验，关闭全部自动修复：

```bash
python Carina_B/carina_b.py analyze --new-run list2 --iter 0
```

上面两种入口二选一；每次带 `--new-run list2` 都会推进一条，重试当前条时省略它。

第一步只验证有参、带返回值的简单计算函数时，可指定：

```bash
python Carina_B/agent_cli.py agent1 --row 21118 --function solve
```

这个真实 CodeNet case 计算两个整数的乘积；当前 case 和 `solve` 的选择都会记住。
后续 `agent2`、`verify` 直接沿用。验证范围仅为 `solve`，完整原程序保留在 `.debug/program.rs`。

## Carina_B：自定义 case

每个目录是一条 case，沿用 `Carina_B/myCase/myCase1` 的格式：

```text
Carina_B/myCase/myCase1/
├── req.txt          # 原始自然语言需求
├── 1.rs             # 完整 Rust 源码；目录中只放一个 .rs 文件
└── correctness.txt  # 正确性标签，例如 correct 或 incorrect
```

`correctness.txt` 也接受 `true`、`false`、`unknown`，忽略大小写；未知时可写 `unknown` 或省略这个文件。标签只加入本地结果供对照，不发送给 LLM。目录名就是 case 名；名称按不区分大小写的唯一匹配查找，因此 `myCase1` 和 `mycase1` 都可指定现有目录。

切换到自定义 case 并运行 Agent1：

```bash
python Carina_B/agent_cli.py agent1 --new-run --case myCase1
```

也可只用 `--case myCase1` 显式选择。以后新增 `myCase2` 等同格式目录，只需更换命令中的名称。`--case` 与 `--row`、`--input`、`--new-run list1` 分别使用。

继续当前自定义 case 的 Agent2：

```bash
python Carina_B/agent_cli.py agent2
```

继续验证当前自定义 case：

```bash
python Carina_B/agent_cli.py verify
```

再次执行不带参数的 `agent1` 会为同一个 case 新建下一个 `runN`。自定义源码默认保留整个文件：有 `main` 时按程序提交，没有 `main` 时按 Rust 库提交；可额外用 `--function` 选择独立函数。

切换到自定义 case 并直接运行完整流程：

```bash
python Carina_B/carina_b.py analyze --new-run --case myCase1
```

回到 CodeNet 的 list1，继续该名单保存的下一条：

```bash
python Carina_B/agent_cli.py agent1 --new-run list1
```

自定义 case 与 CodeNet 切换时保留名单进度，普通阶段命令继续当前选择。


## Carina_B：单条验证全部非 main 函数（默认行为）

当源码包含 `fn main()` 且未指定 `--function` 时，单条命令（`analyze`、`agent1`、`agent2` 等）已**默认**与新建批次一致：自动剥离 `main`（若 `main` 在读入 `stdin` 后包含核心逻辑，则自动提取为 `_carina_core`），仅将非 `main` 函数送入 Verus 验证，`main` 保留在普通 Rust 部分参与编译检查。

```bash
python Carina_B/carina_b.py analyze --row 77152
```

`--non-main` 保留为显式兼容参数，无需手动填写；单条命令中的 `--function` 仍用于只验证指定的单个独立函数。

## Carina_B：验证带打印的核心函数

当前 `run.config` 为 DMX 的 DeepSeek V4.1 Flash、`low` 思考、关闭正常修复、EX1 最多 2 轮。对真实 CodeNet 第 90471 行的打印核心 `solve`，一次运行完整流程：

```bash
python Carina_B/carina_b.py analyze --row 90471 --function solve
```

首版输出迹支持固定格式字符串和默认十进制整数 `print!` / `println!`，记录完整 UTF-8 字节与换行；`{}`、位置/命名参数和转义花括号均按实际格式处理。数学规约仍由需求独立生成，合约应检查完整输出字节。其他格式、非整数输出或无法可靠转换的上下文会报告 `unsupported` / `inconclusive`。

固定格式化代码单独保存在验证文件同目录的 `_carina_output.rs`，`verification.rs` 用两行模块声明引用。Agent3 只接收必要的库接口与数学定义，Verus 仍加载并检查完整库；库副本随运行材料保留。已有内嵌库的运行文件保持原样，命令不变。

原始全程序保存在 `.debug/program.rs`，验证副本按 Rust AST 确定性生成 Ghost 输出迹；转换记录在 `.debug/output_trace.json`，绑定源码在 `.debug/output_trace_source.rs`。原生编译与整数类型检查用于检查桥接，不能视为 Rust 标准库和操作系统 I/O 的形式化证明。此处只验证选中核心函数的成功输出模型，stdin 解析和入口调用另计。

## Carina_B：生成 Verus 规约

```bash
python Carina_B/agent_cli.py agent2
```

第一轮只根据编号需求生成数学规约 `spec` 和概念对应表 `concept_mapping`，保存为 `agent2/spec_round1.json`。对应表用 `concept` 描述需求概念，以 `spec_symbols` 列出对应的 `数学函数.参数` 或 `数学函数.result`。第二轮读取这份规约、对应表、编号需求和完整源码，将数学符号绑定到实际函数参数、返回值或状态；本地保留第一轮两个字段，拼装 `agent2/spec_round2.json` 和带合约的 `agent2/verification.rs`。目标函数由源码确定，Agent1 Round2 的旧映射可供审阅，但不参与该绑定；第二轮失败或中断后继续运行时沿用已完成的第一轮，整个 Agent2 已完成后再次执行则默认重新生成两轮。

## Carina_B：执行 Verus 检查与迭代修复

```bash
python Carina_B/agent_cli.py verify
```

先初验，已证明时直接保留结果。当前 CLI 只使用 EX1，普通 PS 修复已冻结。配置 `cheat_enabled = true`、`cheat_iterations = 2`：初验为 `unproved` 或 `spec_error` 时直接进入最多两轮 EX1。函数实现保持原样，初验与 EX1 结果分别记录。

本次最多执行 2 轮 EX1：

```bash
python Carina_B/agent_cli.py verify --iter 2
```

只做初验、不调用 Agent3 修复：

```bash
python Carina_B/agent_cli.py verify --iter 0
```

该命令直接验证当前运行的 `agent2/verification.rs`。可以先手动编辑其中的规约、证明注解或函数体，再执行同一条命令；文件编辑会保留。
检测到 `verification.rs` 变化后，`verify` 会先将上一版源码与两份规约成套保存到 `agent2/old/old_verification.rs`、`old_spec_round1.json`、`old_spec_round2.json`。`old/` 根目录显示最新上一版，更早的备份依次归档到 `old/version1/`、`old/version2/`；重复验证同一份文件不会新增备份。
随后在本地将当前数学定义、函数合约、证明属性和签名同步到 `agent2/spec_round2.json`，并将数学定义同步到 `agent2/spec_round1.json`。已有 `concept_mapping` 原样保留，不调用 LLM；`.debug/spec_sync/` 继续保留原始生成基线供审计，日常对照可直接查看 `agent2/old/`。若多个函数的数学定义不同，第一轮文件按各自模块合并呈现，第二轮逐函数保存。
若源码无法安全解析，同步保留原 JSON 并记录原因，Verus 仍检查当前文件并给出实际诊断。
初验输入保存在 `.debug/verification_input.rs`，各轮 EX1 复验输入分别保存在 `agent3/EX1/roundN/`；`agent3/EX1/verification.rs`、`verification.log` 和 `verification.json` 保留最近一次实际复验。
结果记录对应输入的哈希，手改输入的结论对应编辑后的验证代码。
同步成功后，摘要中的 `specification` 指向当前 `agent2/spec_round2.json`，`generated_specification` 指向 `.debug/spec_sync/generated_spec_round2.json` 原生成备份；`verification.spec_sync` 记录同步状态与文件来源。
自动修复会沿用这份编辑，原 `agent2/verification.rs` 保留；若修复与当前源码冲突，保留最近一次实际验证结果，并在修复记录中说明。
需要重新生成这份文件时，执行上面的 `agent2` 命令。

以下 PS 策略的实现和提示词保留供历史审阅，当前 CLI 不调用诊断或 PS 修复。EX1 直接读取最新代码与验证日志，终端用红色醒目标出修复轮次。
PS 表示 Proof Strategy（正常证明策略），EX 表示 Experiment（显式实验策略）。

| 编号 | 名称 | 作用 |
| --- | --- | --- |
| PS1 | 证明配置 | 调整函数级证明属性，例如 `nonlinear`、`rlimit` |
| PS2 | 语法修正 | 修正规约的语法、类型、名称和声明写法，保留原有数学含义 |
| PS3 | 证明补全 | 补充或修正循环不变量、断言和证明块，保留实现与既有函数规约 |
| PS4 | 其他 | 问题不属于前三类时停止修复，保留最后一次实际验证结果 |
| EX1 | 作弊修复 | 同时支持修改规约和补充证明，以取得真实 Verus 通过结果，执行实现保持原样 |

历史 PS 流程中，`proof_config` 对应 PS1，`syntax` 对应 PS2，`proof_completion` 对应 PS3，`other` 对应 PS4；每轮分类保存在 `agent3/roundN/diagnosis.json`。PS1 调整证明属性，PS2 修正规约写法，PS3 在固定实现及既有规约上补充证明，PS4 停止该历史流程。已有的 `agent3/roundN/`、`repair_PS*.json` 和正常复验文件继续保留供对照。

当前流程每轮只执行 EX1；有效修改后才调用 Verus，空补丁保留最后一次真实验证结果。每轮材料保存在 `agent3/EX1/roundN/`，最近一次实际复验保存在 `agent3/EX1/verification.*`。达到轮数上限、已证明、发生合并冲突、输入不受支持、工具或模型执行错误时停止，并保留最后一次实际验证与日志。

输出会分开显示执行状态和验证结论。执行完成可以得到“已证明”“存在未证明目标”或“未形成验证结论”；
Verus 不支持某项功能属于最后一种。工具执行异常或 LLM 调用失败会返回非零退出码，退出码 0 本身不表示验证通过。

## Carina_B：EX1 作弊修复

```bash
python Carina_B/agent_cli.py verify --cheat
```

当前配置已开启 EX1，最多两轮。初验为 `unproved` 或 `spec_error` 时直接进入 EX1；初验已证明、Verus 不支持输入或工具执行失败时不进入。上面的 `--cheat` 可用于显式开启本次 EX1，普通 PS 修复保持冻结。

EX1 参考当前 Verus 代码、完整原始实现和最新验证日志，以通过真实 Verus 验证为唯一修复目标。执行实现固定，可以在同一轮修改数学定义、函数合约、适用输入范围和证明属性，也可以补充或更新循环不变量、断言及 `proof` 块。

模型只返回改动：`{"functions": [...], "annotations": [...]}`，省去原因说明。`functions` 填写要修改的规约字段，`annotations` 填写指定位置的证明片段；未修改的一类使用空数组。证明片段按已登记位置应用，工具检查执行实现保持原样，再进行 Verus 复验。EX1 允许规约含义偏离原需求，结果继续标记 `requirements_fidelity: false`，并与原验证结果分别记录。

`--iter N` 临时设置 EX1 最大轮数；`--iter 0` 或 `--no-cheat` 只做初验。`--cheat-iter N` 保留为同一参数的兼容别名。省略轮数时按配置中的 EX1 开关和 `cheat_iterations` 运行。

EX1 的每轮材料保存在 `agent3/EX1/roundN/`，`agent3/EX1/verification.*` 保留最近一次 EX1 复验；初验材料保留在 `agent2/`。

`result.json` 的 `verification` 当前保留初验结果，`cheat_verification` 单独保存 EX1 结果；终端也分列 `verification_outcome` 和 `cheat_verification_outcome`。历史 PS 运行记录继续保留。

## Carina_B：Agent4 规约回译

将当前 case 最新运行的规约回译为中文编号原子需求：

```bash
python Carina_B/agent_cli.py agent4
```

默认优先读取 `agent3/EX1/spec.json`（存在 EX1 修复结果时），否则回退到 `agent2/spec_round2.json`（兼容旧版 `agent2/spec.json`）。结果写入同一 run 的 `agent4/req.json` 和 `agent4/requirement.md`；JSON 中的 `requirement` 与 Agent1 Round1 使用相同的 `1.`、`2.` 逐行编号格式，`source_spec` 记录规约来源。

指定已有运行：

```bash
python Carina_B/agent_cli.py agent4 --run Carina_B/runs/run1
```

回译 EX1 修改后的规约时，明确指定对应文件：

```bash
python Carina_B/agent_cli.py agent4 --run Carina_B/runs/run1 --spec Carina_B/runs/run1/agent3/EX1/spec.json
```

Agent4 读取数学规约、函数签名、函数合约，并原样复用 Agent2 第二轮结果中的 `concept_mapping` 概念对应表，无需重新生成。回译以指定的规约 JSON 为准；手动编辑 `agent2/verification.rs` 后，先执行 `verify` 自动同步，再运行 Agent4 即可回译当前规约。Agent4 通过上述命令单独运行，`analyze` 和 `batch` 保持现有流程。

## Carina_B：Agent5 需求偏移分析

对照“资料一（初始原子需求 + 初始规约）”与“资料二（回译需求 + 最终规约）”，输出结构化差异分析、初步一致性判断（`consistent` / `inconsistent` / `uncertain`）及面向后续测试生成的线索：

```bash
python Carina_B/agent_cli.py agent5
```

默认读取当前 case 最新运行的 `agent1/req.json`、`agent2/spec_round2.json`、`agent4/req.json`，并自动沿用 `agent4/req.json` 中记录的 `source_spec` 作为最终规约（如 EX1 的 `agent3/EX1/spec.json`）。结果写入同一 run 的 `agent5/drift.json` 和 `agent5/drift.md`。

指定已有运行：

```bash
python Carina_B/agent_cli.py agent5 --run Carina_B/runs/run14
```

显式指定最终规约 JSON：

```bash
python Carina_B/agent_cli.py agent5 --run Carina_B/runs/run14 --spec Carina_B/runs/run14/agent3/EX1/spec.json
```

Agent5 仅对比需求与规约，不读取函数体实现源码或数据集正确性标签；通过上述命令单独运行，`analyze` 和 `batch` 保持现有流程。

## Carina_B：Agent6 定向测试生成与反例验证

读取 Agent5 的 `agent5/drift.json` 与原始需求，针对识别出的语义偏移生成定向测试用例，并在本地用 `rustc` 编译运行原始 Rust 程序以验证是否存在真实反例：

```bash
python Carina_B/agent_cli.py agent6
```

默认沿用当前 case 最新运行，支持 `--run Carina_B/runs/runN` 指定已有运行。若原程序包含 `fn main()`，采用 `stdin_stdout` 模式原样编译并喂入标准输入；若不含 `main()`，采用 `function_harness` 模式追加最小调用驱动后编译运行。支持 `tokens`、`exact`、`float_tol`（绝对/相对误差）三类 Oracle 判定。

结果写入同一 run 的 `agent6/tests.json`（生成的定向用例）、`agent6/execution.json`（逐条运行结果与 `counterexample_found` / `no_counterexample` / `skipped` / `execution_error` 结论）和 `agent6/report.md`（中文测试验证报告）。若 Agent5 判定为 `consistent` 且无差异项，则自动跳过模型调用并记录 `skipped`。

## Carina_B：Agent7 双向夹逼闭环（仅情况 ③ 触发）

针对情况 ③（形式化验证 `proved` + Agent5 判定 `inconsistent` + Agent6 测试 `no_counterexample`），执行“差集反例深挖 + 锚点规约收紧重验”二次闭环：

```bash
python Carina_B/agent_cli.py agent7
```

支持 `--run Carina_B/runs/runN` 指定已有运行。其他情况（①②④⑤）运行时自动跳过模型调用并写入 `status: "skipped"`。触发时：
1. 先分析偏移成因并尝试构造分离反例测试（`agent7/plan.json`、`agent7/execution.json`）；若捕获真实反例立即实锤 `inconsistent`。
2. 若未捕获反例，则以已通过验证的锚点源码为底座收紧规约并运行 Verus 重验（轮数由 `run.config` 的 `[repair] refine_iterations` 控制，默认 `1`）；仅当 Verus 重验 `proved` 时才调用回译与偏移复核，复核一致则确证 `consistent`，否则保守判定为 `unknown`。
3. 汇总结果写入 `agent7/summary.json` 与 `agent7/report.md`。

## Carina_B：完整流程（端到端 Agent1 → Agent2 → Verify/EX1 → Agent4 → Agent5 → Agent6 → Agent7 + 最终裁决）

```bash
python Carina_B/carina_b.py analyze
```

`analyze` 会在新的 `runN` 目录中自动串联完整端到端流程：`agent1 → agent2 → verify（含 EX1）→ agent4 → agent5 → agent6 → agent7`，并在 `result.json["final_verdict"]` 与 `verdict.md` 中记录统一的完备六态裁决结论（`consistent` / `inconsistent` / `unknown` 及具体路径 `case_1`～`case_5b`）。
- `agent4` 自动优先回译最新的 EX1 修复规约（`agent3/EX1/spec.json`），无 EX1 修复时回退到 `agent2/spec_round2.json`。
- 采用 **Best-Effort** 策略：即使 Verus 初验和 EX1 最终未能通过证明（如 `unproved` 或 `spec_error`），只要存在可回译的函数合约且未发生工具执行崩溃，流程仍会继续执行 `agent4`（回译最新规约）→ `agent5`（偏移分析）→ `agent6`（定向测试与反例实证）。
- 完整流程同样只使用 EX1。临时指定最多 2 轮 EX1：

```bash
python Carina_B/carina_b.py analyze --iter 2
```

完整流程只初验、不自动修复（仍会继续 Best-Effort 执行 `agent4 → agent5 → agent6`）：

```bash
python Carina_B/carina_b.py analyze --iter 0
```

按 list1 顺序切换并一次运行完整流程：

```bash
python Carina_B/carina_b.py analyze --new-run list1
```

## Carina_B：收藏当前运行

```bash
python Carina_B/agent_cli.py save-example
```

将当前 case、当前函数范围下最新的运行完整移入 `Carina_B/motivatedExample/Example1/`，之后依次使用 `Example2`、`Example3`，保留手改文件、各 Agent 结果和 `.debug/`。
目录内额外生成 `case_info.txt`，说明 case ID、数据行号、函数、原运行目录及原始整份提交的 `dataset_correctness`、原始评测状态，同时分列正常验证与 EX1 结果、是否开启作弊、验证范围与手改标记。手改或 EX1 后验证通过不代表数据集原代码正确；原 `runs/runN` 移走后，后续运行继续使用下一个编号。

指定收藏某个运行时，可使用：

```bash
python Carina_B/agent_cli.py save-example --run Carina_B/runs/run6
```

收藏操作保留当前 case 和名单进度；指定旧 run 时，后续 Agent 命令仍继续收藏前选中的 case。

## Carina_B：清理运行结果

```bash
bash Carina_B/clean.sh
```

清理运行结果后仍保留当前 case 和 `motivatedExample/` 中的收藏；换数据使用 `agent1 --new-run`。

