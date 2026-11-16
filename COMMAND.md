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

## Carina_B：选择 LLM 后端

默认使用 `deepseek` 直连，保留 `kimi`；通过 DMX 中转使用 DeepSeek 时选择 `dmx-deepseek`：

```bash
CARINA_LLM_BACKEND=dmx-deepseek python Carina_B/agent_cli.py agent1
```

`DMX_API_KEY` 单独放在环境变量或 `API/.env` 中。`DMX_API_URL` 默认是
`https://www.dmxapi.cn/v1/chat/completions`，可覆盖为完整接口地址。
直连与 DMX 统一使用 `DEEPSEEK_MODEL`（默认 `deepseek-flash`），切换后端只切换请求路由和密钥，模型配置共享。
当前原厂别名 `deepseek-flash` 对应 DeepSeek-V4.1-Flash-1017，见 [DeepSeek 2026-10-17 更新](https://api-docs.deepseek.com/updates/)。DMX 适配层按该平台的 [配置示例](https://doc.dmxapi.cn/octop.html) 和 [请求示例](https://doc.dmxapi.cn/dmxapi-cost.html)，使用同版本 ID `deepseek-v4.1-flash-1017` 发送请求；日志和 trace 分别记录配置 `model` 与实际请求 `request_model`。
思考模式沿用 `DEEPSEEK_THINKING`，单次输出上限为 8192 tokens。
日志和缓存以 `dmx-deepseek` 独立区分。

当前运行的验证与修复使用该后端：

```bash
CARINA_LLM_BACKEND=dmx-deepseek python Carina_B/agent_cli.py verify
```

初验由本地 Verus 执行；只有进入 LLM 修复时才使用所选后端，缓存复用会在日志中说明。
切回直连时使用 `CARINA_LLM_BACKEND=deepseek`，切到原有 Kimi 时使用 `CARINA_LLM_BACKEND=kimi`。

## Carina_B：Req Agent 两轮

默认沿用上次选择的 case，第一次从 `row 0`（`s694813024`）开始。
`--new-run` 用来随机换一个 case，后续命令继续使用新选中的数据。
`--row N` 可手动指定数据序号，从 0 开始；B 的结果单独保存在 `Carina_B/runs/runN`。

```bash
python Carina_B/agent_cli.py agent1
```

每次执行都自动新建下一个 `runN`，重新调用模型生成两轮结果。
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
支持 `--newrun list1`、`-newrun list1` 的等价写法；不带名单名的 `--new-run` 仍随机换 case。
进度随当前 case 一起保存，清理 runs 后保留；20 条用完会明确提示，不会自动循环。
若要重试当前 case，使用不带 `--new-run` 的命令。

第一步只验证有参、带返回值的简单计算函数时，可指定：

```bash
python Carina_B/agent_cli.py agent1 --row 21118 --function solve
```

这个真实 CodeNet case 计算两个整数的乘积；当前 case 和 `solve` 的选择都会记住。
后续 `agent2`、`verify` 直接沿用。验证范围仅为 `solve`，完整原程序保留在 `.debug/program.rs`。

## Carina_B：生成 Verus 规约

```bash
python Carina_B/agent_cli.py agent2
```

## Carina_B：执行 Verus 检查与迭代修复

```bash
python Carina_B/agent_cli.py verify
```

默认先初验，再最多修复 3 轮；`--iter N` 设置修复轮数上限，初验不计入其中。显式指定最多 3 轮：

```bash
python Carina_B/agent_cli.py verify --iter 3
```

只做初验、不调用 Agent3 修复：

```bash
python Carina_B/agent_cli.py verify --iter 0
```

该命令直接验证当前运行的 `agent2/verification.rs`。可以先手动编辑其中的规约、证明注解或函数体，再执行同一条命令；文件编辑会保留。
初验输入保存在 `.debug/verification_input.rs`，各轮复验输入分别保存在 `agent3/round1/`、`agent3/round2/`、`agent3/round3/`；`agent3/verification.rs`、`verification.log` 和 `verification.json` 始终指向最近一次实际复验。
结果记录对应输入的哈希，手改输入的结论对应编辑后的验证代码。
自动修复会沿用这份编辑，原 `agent2/verification.rs` 保留；若修复与当前源码冲突，保留最近一次实际验证结果，并在修复记录中说明。
需要重新生成这份文件时，执行上面的 `agent2` 命令。

每轮根据最新 Verus 日志与诊断选择 Agent3 的策略，终端用红色醒目标出轮次、编号与名称：
PS 表示 Proof Strategy（正常证明策略），EX 表示 Experiment（显式实验策略）。

| 编号 | 名称 | 作用 |
| --- | --- | --- |
| PS1 | 证明配置 | 调整函数级证明属性，例如 `nonlinear`、`rlimit` |
| PS2 | 语法修正 | 修正规约的语法、类型、名称和声明写法，保留原有数学含义 |
| PS3 | 证明补全 | 补充或修正循环不变量、断言和证明块，保留实现与既有函数规约 |
| EX1 | 作弊修复 | 显式开启后，允许调整规约含义，以取得真实 Verus 通过结果 |

正常修复的 PS1、PS2、PS3 共享 `--iter` 额度，默认总计最多 3 轮。循环相关的未证明目标优先进入 PS3，明确的资源问题优先进入 PS1，原规约检查错误进入 PS2；新增证明注解的检查错误由 PS3 继续修正。
轮次与策略没有固定对应关系，例如可执行 PS2 → PS3 → PS1。每次请求使用最新源码与日志，后续轮次继续上一轮修改后的版本。
PS3 的模型仅返回证明注解及本地登记的位置，由本地插入验证副本，并检查实现和已有函数规约保持原样。
初验结果保留在 `agent2/`，每轮 Agent3 材料保存在 `agent3/roundN/`，建议文件为 `repair_PS1.json`、`repair_PS2.json` 或 `repair_PS3.json`；发生实际复验后才保存该轮 `verification.*`。
非手改生成版有效复验轮将累积规约保存在 `roundN/spec.json`，顶层 `agent3/spec.json` 对应最近一次正常复验；证明补全另存 `annotations.json`。手改输入以 `verification.rs` 为准，摘要中的 `generated_specification` 仍指向原生成基线。`result.json` 的 `verification` 保留正常流程最近一次实际验证结果。
某种证明策略没有实际变更时，可在剩余额度内尝试另一种证明策略。达到轮数上限，或已证明、候选策略均无变更、发生合并冲突、输入不受支持、工具或模型执行错误时停止；保留最后一次实际验证及日志。后续模型调用失败会明确记录整体执行失败。

输出会分开显示执行状态和验证结论。执行完成可以得到“已证明”“存在未证明目标”或“未形成验证结论”；
Verus 不支持某项功能属于最后一种。工具执行异常或 LLM 调用失败会返回非零退出码，退出码 0 本身不表示验证通过。

## Carina_B：开启 EX1 作弊修复

```bash
python Carina_B/agent_cli.py verify --cheat
```

默认关闭。开启后，先完成正常 PS1/PS2/PS3 修复；正常结果仍为 `unproved` 或 `spec_error` 时才进入 EX1，默认最多 2 轮。正常流程已经证明、Verus 不支持输入或工具执行失败时不进入 EX1。

EX1 参考当前 Verus 代码、完整原始实现和最新验证日志，以取得真实 Verus 验证通过为目标，可以调整规约的含义。函数实现保持原样，本地只应用数学规约、合约和证明注解的改动。因此，EX1 通过仅表示作弊后规约已证明，不能作为需求满足的结论。

分别设置正常修复和 EX1 的轮数上限：

```bash
python Carina_B/agent_cli.py verify --iter 3 --cheat --cheat-iter 2
```

`--cheat-iter 0` 跳过 EX1；仅设置 `--cheat-iter` 不会开启作弊模式。EX1 的每轮材料保存在 `agent3/EX1/roundN/`，`agent3/EX1/verification.*` 保留最近一次 EX1 复验；正常修复和初验材料分别保留在 `agent3/`、`agent2/`。
`--iter 0 --cheat` 表示跳过 PS1/PS2/PS3，在初验未通过后直接尝试 EX1。
`result.json` 的 `verification` 仍是正常结果，`cheat_verification` 单独保存 EX1 结果；终端也分列 `verification_outcome` 和 `cheat_verification_outcome`。

## Carina_B：完整流程

```bash
python Carina_B/carina_b.py analyze
```

完整流程同样默认最多修复 3 轮，也支持 `--iter N`：

```bash
python Carina_B/carina_b.py analyze --iter 3
```

完整流程只初验、不自动修复：

```bash
python Carina_B/carina_b.py analyze --iter 0
```

完整流程开启 EX1，分别最多正常修复 3 轮、作弊修复 2 轮：

```bash
python Carina_B/carina_b.py analyze --iter 3 --cheat --cheat-iter 2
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

## Carina_B：清理运行结果

```bash
bash Carina_B/clean.sh
```

清理运行结果后仍保留当前 case 和 `motivatedExample/` 中的收藏；换数据使用 `agent1 --new-run`。

