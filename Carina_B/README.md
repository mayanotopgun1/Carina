# Carina_B

沿用 Carina_A 的工程组织，以数据集给定需求分析完整 Rust 提交。
整个文件保留 `main`、宏和辅助函数；没有 Dependency 或 Intent Agent，也不调用 A 的代码。

流程：Req Round1 → Req Round2 → Verus 规约 → Verus 初验 → 按最新诊断迭代修复并复验（默认最多 3 轮）→ 可选 EX1 作弊修复 → 数据集标签对照。

- Req Round1 只读取题目描述，拆成按 `1.`、`2.`、`3.` 逐行编号的原子需求，每条表达一个独立要求。
- Req Round2 读取需求和源码，只生成 `functions`，逐函数整理签名、功能说明及各自的变量对应关系；本地将它与 Round1 的编号需求、样本标识拼装。
- Spec Agent 逐函数独立调用，每次读取题目需求和当前函数的信息，返回该函数的数学规约 `spec`、合约 `contract` 与函数证明注解 `attributes`。
- 本地流程按函数名嵌入对应合约，为显式返回类型绑定名称 `result`，保留函数体，并调用 Verus。
- Agent3 每轮读取最新源码和 Verus 日志，在 PS1 证明配置、PS2 语法修正、PS3 证明补全之间选择。本地应用建议后复验，下一轮继续修改后的版本，原函数实现始终保留。
- 显式开启 `--cheat` 后，正常修复结束仍为 `unproved` 或 `spec_error` 时进入 EX1。EX1 可根据实现调整规约的含义，函数实现保持原样；EX1 的验证结果单独保存。

`agent1/req_round1.json` 和 `agent1/req.json` 均由本地加入 `original_requirement`，逐字保留数据集的原始题目描述；
同时保存数据集的 `correctness`（`true` / `false`，未知时为 `null`），供本地查看原始整份提交的评测标签，该字段不发送给 LLM。
`requirement` 保存模型拆解后的编号需求。`agent1/req.json` 的 `functions` 每项包含 `name`、`signature`、`description` 和 `variable_mapping`；
`agent2/spec.json` 的 `functions` 每项包含 `name`、`spec`、`contract` 和 `attributes`，与对应函数一一关联。
`attributes` 中的证明注解由模型生成，本地放在对应函数声明前；例如 `#[verifier::nonlinear]` 用于启用非线性算术推理。
Agent3 使用统一编号，四个策略名称均为四个字：
PS 表示 Proof Strategy（正常证明策略），EX 表示 Experiment（显式实验策略）。

| 编号 | 名称 | 作用 |
| --- | --- | --- |
| PS1 | 证明配置 | 调整函数级证明属性，例如非线性推理和求解资源额度 |
| PS2 | 语法修正 | 修正规约中的语法、类型、名称与声明写法，目标是保留数学含义 |
| PS3 | 证明补全 | 根据固定实现与既有规约，补充或修正循环不变量、断言和证明块 |
| EX1 | 作弊修复 | 显式开启后，允许调整规约含义，以取得真实 Verus 通过结果 |

提示词分别为 `Agent3_ProofRepair/prompt/prompt_PS1.prompt`、`prompt_PS2.prompt`、`prompt_PS3.prompt`、`prompt_EX1.prompt`。
PS1 只返回函数证明属性。例如，`#[verifier::rlimit(20)]` 提高求解资源额度；`20` 表示资源额度，与进程超时秒数分别配置。
PS2 仅返回需要修正的 `spec`、`contract` 或 `attributes` 字段；本地保留其他字段并重新拼装。
PS3 接收当前源码、日志、本地定位点和已有证明注解，仅返回注解及其位置。循环不变量放在对应循环头，断言和证明块放在登记的语句边界；本地检查去除这些注解后能逐字还原输入，保留实现及入口规约。
每轮模型请求均读取最新待验证源码和实际 Verus 日志，下一轮继续已有修复。PS3 可以修正上轮生成的不变量或证明块，已有数学定义和函数合约保持原样。
正常流程共享 `--iter` 额度，默认最多 3 轮，并非每种策略各 3 轮。循环相关的未证明目标优先进入 PS3，明确的资源问题优先进入 PS1，原规约检查错误进入 PS2；PS3 新增注解的检查错误由 PS3 继续修正。
轮次与策略没有固定对应关系，例如可执行 PS2 → PS3 → PS1。证明策略未产生变更时，可在剩余额度内尝试另一种证明策略；达到上限、已证明、候选策略均无变更、合并冲突、输入不受支持、工具或模型执行错误时停止。
每轮独立保存在 `agent3/roundN/`，建议文件为 `repair_PS1.json`、`repair_PS2.json` 或 `repair_PS3.json`；发生实际复验后才保存该轮 `verification.rs`、`verification.log`、`verification.json`。
顶层 `agent3/verification.*` 保留最近一次正常复验；非手改生成版有效复验轮另存累积规约 `roundN/spec.json` 和顶层 `agent3/spec.json`，PS3 证明层另存 `annotations.json`。`initial_specification` 指向 `agent2/spec.json`。手改输入不另存实际 `spec.json`，验证内容以 `verification.rs` 为准，`generated_specification` 仍指向原生成基线；`result.json` 的 `verification` 指向对应正常验证材料。
审阅 PS2 时，可将相应 `agent3/roundN/repair_PS2.json` 中的局部修正与该轮及原始规约对照，检查需求数学含义。
每个函数生成完成后立即保存检查点；后续函数调用失败，重跑可复用此前完成的结果。
各函数的数学定义保存在独立模块中，模块名通过 `task.spec_namespace` 提供给 Agent2；
`spec` 定义公开的数学函数，`contract` 使用模块路径引用它们。不同函数可以各自定义同名数学辅助函数。

`correctness` 和原始评测状态保存在本地输出中供查看与对照，不进入 LLM 请求。
需求生成和规约生成必须调用 LLM；失败保留检查点。
LLM 接收 `.prompt` 中的任务与格式说明，以及本轮输入数据；`schema*.json` 留在本地校验返回结构。
格式错误重试时反馈具体校验错误，输出格式仍以原 `.prompt` 为准。
`sample_id` 留在本地用于结果关联、拼装、缓存和日志，模型接收题目、源码及分析所需的信息。

默认后端为 DeepSeek，使用较便宜的 `deepseek-flash`，开启思考模式，单次输出最多 8192 tokens。
`DEEPSEEK_THINKING=enabled`（默认）或 `disabled` 可切换思考模式，缓存和检查点区分两种配置。
模型与价格见 [DeepSeek 官方文档](https://api-docs.deepseek.com/quick_start/pricing/)。
密钥优先从环境变量 `DEEPSEEK_API_KEY` 读取，也可放在已忽略提交的 `API/.env` 中。
`CARINA_LLM_BACKEND` 支持 `deepseek`（默认）、`dmx-deepseek` 和 `kimi`。

通过 DMX 中转使用 DeepSeek：

```bash
CARINA_LLM_BACKEND=dmx-deepseek python Carina_B/agent_cli.py agent1
```

`dmx-deepseek` 使用单独的 `DMX_API_KEY`，可放在环境变量或 `API/.env` 中；
`DMX_API_URL` 默认是 `https://www.dmxapi.cn/v1/chat/completions`，可覆盖为所需的完整接口地址。
直连和 DMX 两个后端统一使用 `DEEPSEEK_MODEL`（默认 `deepseek-flash`）。
切换后端只切换请求路由和密钥，模型配置共享。
当前 `deepseek-flash` 对应 DeepSeek-V4.1-Flash-1017，见 [DeepSeek 2026-10-17 更新](https://api-docs.deepseek.com/updates/)。DMX 适配层将这一配置名转换为平台请求 ID `deepseek-v4.1-flash-1017`，与 [DMX 配置示例](https://doc.dmxapi.cn/octop.html)、[请求示例](https://doc.dmxapi.cn/dmxapi-cost.html) 一致；模型版本保持一致，仅接口名称不同。日志和 trace 分别记录共享的配置 `model` 与实际发送的 `request_model`。
思考模式和生成参数沿用 DeepSeek 配置，包括 `DEEPSEEK_THINKING` 与单次最多 8192 输出 tokens。
日志、缓存和检查点将该后端单独标识为 `dmx-deepseek`。

使用这一后端执行当前运行的验证与修复：

```bash
CARINA_LLM_BACKEND=dmx-deepseek python Carina_B/agent_cli.py verify
```

Verus 初验在本地执行；进入 Agent3 修复时才使用所选 LLM 后端，命中缓存时会明确提示复用响应。

现有 Kimi 配置保留，切换后端即可使用：

```bash
CARINA_LLM_BACKEND=kimi python Carina_B/carina_b.py analyze --row 0
```

DeepSeek 直连与 DMX 共用 `DEEPSEEK_MODEL`，Kimi 使用 `KIMI_MODEL`。
通用超时和重试次数为 `CARINA_LLM_TIMEOUT`（默认 180 秒）、
`CARINA_LLM_RETRIES`（默认 1 次重试）；Kimi 仍兼容旧的 `CARINA_KIMI_TIMEOUT/RETRIES`。
缓存和检查点区分后端、接口、模型与生成参数；`.debug/llm_traces` 记录实际调用的后端、模型和 token 用量，不记录密钥。

从仓库根目录运行，`--row` 从 0 开始：

```bash
python Carina_B/carina_b.py analyze --input dataset/CodeNet_Rust/records.jsonl --row 0
```

逐阶段命令见根目录 [COMMAND.md](../COMMAND.md)。也支持 `python -m Carina_B`。
`verify` 和完整流程 `analyze` 都支持 `--iter N`，表示最多自动修复 N 轮，初验不计入轮数；默认值为 3，0 表示只初验。
执行默认最多 3 轮修复：

```bash
python Carina_B/agent_cli.py verify
```

显式设置最多 3 轮修复：

```bash
python Carina_B/agent_cli.py verify --iter 3
```

只做初验：

```bash
python Carina_B/agent_cli.py verify --iter 0
```

完整流程显式设置最多 3 轮修复：

```bash
python Carina_B/carina_b.py analyze --iter 3
```

完整流程只做初验：

```bash
python Carina_B/carina_b.py analyze --iter 0
```

EX1 作弊修复默认关闭，显式开启：

```bash
python Carina_B/agent_cli.py verify --cheat
```

正常 PS1/PS2/PS3 共享最多 3 轮，随后 EX1 最多 2 轮，可分别设置：

```bash
python Carina_B/agent_cli.py verify --iter 3 --cheat --cheat-iter 2
```

完整流程使用相同参数：

```bash
python Carina_B/carina_b.py analyze --iter 3 --cheat --cheat-iter 2
```

只有正常流程结束后仍为 `unproved` 或 `spec_error` 才进入 EX1。正常已证明、输入不受支持或工具执行失败时保留正常结果。`--cheat-iter 0` 跳过 EX1；单独设置轮数不启用作弊。
`--iter 0 --cheat` 跳过 PS1/PS2/PS3，在初验未通过后直接尝试 EX1。
EX1 的 `prompt_EX1.prompt` 接收当前 Verus 代码、完整原始 Rust 实现与最新真实日志，生成局部的数学规约、合约或证明注解补丁，本地保留函数实现后调用 Verus 复验。
其目标是得到真实的 Verus 证明通过，允许规约偏离外部需求。因此 EX1 通过表示作弊后的规约已证明，需求是否满足仍由正常结果及规约审阅判断。
`result.json.verification` 始终保留正常结果，`result.json.cheat_verification` 单独保存最近一次 EX1 结果；CLI 同样分列 `verification_outcome` 与 `cheat_verification_outcome`。
每轮 EX1 材料保存到 `agent3/EX1/roundN/`，`agent3/EX1/verification.*` 对应最近一次 EX1 实际复验，正常修复与初验的材料继续保留。

默认沿用上次选择的 case；第一次使用某个数据集时从 `row 0` 开始。
`--new-run` 表示随机切换到另一个 case，并记住这个选择；`--row N` 可以手动指定。
`--new-run list1` 按本地名单顺序切换；首次选择第 1 条，此后每次前进一条。
已整理的 [list1](case_lists/list1.md) 含 20 条较难的计算函数提交（15 Accepted、5 Wrong Answer），函数内部均没有打印。
机器读取 `case_lists/list1.json`，小记录在 `case_lists/list1.md`；标签属于原始整份提交，仅作本地记录，不提供给 LLM。
名单进度保存在当前 case 记录里，普通阶段命令和随机切换不推进名单，清理 runs 后也会保留；用完会明确提示。
同样支持 `--newrun list1`、`-newrun list1`，不带名单名时保留原来的随机语义。
case 选择保存在 `runs/.current_case.json`，终端会显示当前 `sample_id` 和行号。
`--function 名称` 可选择一个独立的顶层计算函数；该选择会随当前 case 一起记住，换 case 时清除。
此时 Agent1 仍分析完整原程序，Agent2 只为选定函数生成规约。
验证副本从原文提取该函数，通过 Verus 的 library 模式验证，完整原程序保存在 `.debug/program.rs`；
结果标记 `proof_scope: selected_source_function`，只说明该函数的合约，不覆盖主程序、读入或打印。
目前此模式面向不依赖外部声明的独立函数，无法独立提取的上下文会明确报出。
每次执行 `agent1`、`agent1_round1` 或完整分析 `analyze`，自动新建下一个 `Carina_B/runs/runN`，重新调用模型。
后续的 `agent1_round2`、`agent2` 和 `verify` 自动接着同一条记录、同一源码版本的最新运行。
需要继续指定的旧运行时，可显式使用 `--run Carina_B/runs/runN`，复用其中已经完成的轮次。
终端会明确提示“复用已保存结果”“复用模型响应缓存”或“正在请求模型”；修复时用红色醒目标出当前轮次、策略编号与四字名称。
重新生成 Agent1 结果，直接再次执行同一条命令：

```bash
python Carina_B/agent_cli.py agent1
```

随机换一个 case 后运行：

```bash
python Carina_B/agent_cli.py agent1 --new-run
```

按名单选择下一条并生成需求：

```bash
python Carina_B/agent_cli.py agent1 --new-run list1
```

也可以一次运行下一条的完整流程；这两条命令二选一，每次都会推进名单：

```bash
python Carina_B/carina_b.py analyze --new-run list1
```

模型调用失败时，重试当前条使用不带 `--new-run` 的命令。

例如选择 CodeNet 中的乘积计算函数：

```bash
python Carina_B/agent_cli.py agent1 --row 21118 --function solve
```

之后直接执行 `agent2`、`verify`，会沿用该 case 和函数范围。

`agent2` 负责生成和拼装 `agent2/verification.rs`；`verify` 直接验证磁盘上现有的这份文件。
可以手动调整其中的合约、证明注解或函数体，再执行同一条 `verify` 命令，已有编辑会保留。
本轮初验输入另存为 `.debug/verification_input.rs`，各轮复验输入独立保存在 `agent3/roundN/verification.rs`；顶层 `agent3/verification.rs` 为最近一次实际复验输入，验证结果记录对应输入的 `input_sha256`。
与生成版本不同的输入标记 `input_modified: true`、`proof_scope: edited_verification_unit`，验证结论对应这份编辑后的代码。
此时摘要中的 `generated_specification` 指向原生成规约，实际验证内容以 `verification.rs` 和输入快照为准。
Agent3 会将修复改动合并到当前编辑的源码中，逐轮保留已经应用的修复，复验副本写入对应 `agent3/roundN/`；原 `agent2/verification.rs` 中的手改保留。
若修复与当前源码冲突，保留最近一次实际验证结果，并记录冲突原因。
需要重新生成验证源码时，再执行 `agent2`；完整流程 `analyze` 会在新运行目录中生成并验证。

需要保存当前 case 的运行材料作为示例时，执行：

```bash
python Carina_B/agent_cli.py save-example
```

该命令将当前 case、函数范围下最新的运行完整移入 `Carina_B/motivatedExample/Example1/`，后续自动编号为 `Example2`、`Example3`。
手改源码、各 Agent 输出与 `.debug/` 一起保留，根目录新增 `case_info.txt` 说明 case ID、数据行号、函数、原运行目录及原始整份提交的 `dataset_correctness`、原始评测状态，同时分列正常结果与 EX1 结果、是否开启作弊、验证范围与手改标记；手改或 EX1 后验证通过不代表数据集原代码正确。
也可用 `--run Carina_B/runs/runN` 指定运行；此操作只移动本地材料，不调用模型或 Verus。
收藏后继续沿用当前 case，下一次生成运行使用下一个 `runN` 编号；清理 `runs/` 不会删除已收藏的示例。

```text
runs/runN/
├── .debug/              # 输入快照、原始标签、LLM trace/cache、逐函数检查点、验证细节
├── agent1/              # req_round1.json、req.json、requirement*.md
├── agent2/              # spec.json、verification.rs、verification.json、verification.log
├── agent3/
│   ├── round1/          # 本轮 repair_PS*.json、实际复验 verification.*；另存 spec.json 或 annotations.json
│   ├── round2/          # 如有第 2 轮修复，独立保存该轮材料
│   ├── round3/          # 如有第 3 轮修复，独立保存该轮材料；--iter N 可调整上限
│   ├── verification.*   # 最近一次正常复验；spec.json 为累积规约，annotations.json 为已插证明层
│   └── EX1/             # 显式开启作弊后可能生成，独立保留 EX1 材料
│       ├── round1/      # repair_EX1.json、实际复验 verification.*
│       ├── round2/      # --cheat-iter N 可调整上限
│       └── verification.* # 最近一次 EX1 实际复验
└── result.json          # 正常与 EX1 结果分列，包含验证范围与数据集评测对照
```

Verus 优先使用 `CARINA_VERUS_CMD`，随后查找 PATH 和 `Carina_B/.tools/`。
本项目已在当前机器配置本地 Verus 0.2026.11.02.8bf68ee。其他 Linux x86_64 环境可运行
`python Carina_B/tools/install_verus.py` 复现安装；Ubuntu 20.04 使用项目内的独立 glibc，
所需 Rust 工具链同样安装在 `.tools/`，不替换系统库或默认 Rust 工具链。
例如 `CARINA_VERUS_CMD='/path/to/verus {file}'`。命令按参数执行，不经过 shell。
源码不支持、工具缺失、规约错误和证明失败分别记录；只有 Verus 退出码为 0 且真实
摘要含非零验证目标、零错误才记录 Verus 检查通过，具体合约和验证范围保存在 `verification.json`。
禁止通过信任原函数体或假设规约成立来取得通过结果。

生成的规约与原源码一起送入 Verus，初验源码和完整日志保留在 `agent2/`。
每轮有效正常修复和实际复验结果分别保存在 `agent3/roundN/`；`result.json.verification` 指向最近一次正常验证结果，便于分别审阅初验与各轮复验。EX1 采用独立的目录和结果字段。
复验仍有未证明目标时记为 `unproved`，仍有规约检查错误时记录 `spec_error`，只要未达到上限且可继续修复，就根据该轮最新日志选择下一轮 PS1、PS2 或 PS3。
仅证明数学规约或某个辅助函数，不会报告整份程序的需求已获得全路径证明。
执行状态与验证结论分别记录：

- `execution_status`：`complete` 表示流程已完成并收集结果；`error` 表示工具、环境或进程执行异常。
- `verification_outcome`：`proved` 表示提交的目标已证明；`unproved` 表示存在未证明的目标；`inconclusive` 表示没有形成验证结论。
- `status` 和 `reason` 保留具体原因，例如 `unsupported`（Verus 不支持）、`spec_error`（待验证代码或规约未通过检查）。

Verus 不支持某项功能或拒绝输入时，Carina 可以正常完成诊断，但验证结论为 `inconclusive`。
只有实际证明摘要报告了未证明目标才记为 `unproved`；没有结论时 `proven` 为 `null`。
CLI 的退出码表示 Carina 是否完成执行：完成为 0，包括得到 `unproved` 或已识别的不支持诊断；
工具不可用、环境异常、进程崩溃和 LLM 调用失败等执行问题返回非零。退出码 0 本身不代表验证通过。
后续修复轮次调用 LLM 失败时，整体 `run_status` 为 `failed` 并记录错误，保留此前最后一次真实复验的结论与材料；验证结论与执行失败分别呈现。

Verus 进程有时间、内存和输出上限，其调用和日志由独立进程模块管理。

```bash
python -m unittest discover -s Carina_B/tests -p 'test*.py'
```

`tests/` 保留工具自身的回归测试，用于检查 Req 交接、检查点、策略路由、逐轮证明补全、实现保留和 Verus 集成。

```bash
bash Carina_B/clean.sh
```

清理命令只删除 B 的运行结果，保留当前 case 选择、`motivatedExample/` 中的收藏、工程、数据集和本地工具。
