# Carina_B

沿用 Carina_A 的工程组织，根据 CodeNet 或自定义 case 给定的需求分析完整 Rust 源码。
原始完整文件保存在 `.debug/program.rs`，可选择核心函数验证；没有 Dependency 或 Intent Agent，也不调用 A 的代码。

当前流程：Req Round1 → 本地组装需求结果 → Spec Round1 完整抽象规约 → Spec Round2 符号与位置对应 → 本地替换、插入 → Verus 初验 → 未证明或出现规约错误时直接进入 EX1 作弊修复（最多 2 轮）→ 数据集标签对照。普通 PS 修复与 Req Round2 当前均冻结，相关实现保留。

- Req Round1 只读取题目描述，拆成按 `1.`、`2.`、`3.` 逐行编号的原子需求，每条表达一个独立要求。
- `[agent1] round2_enabled = false` 时，Req Round1 完成后直接在本地组装 `agent1/req.json`，不请求函数分析或变量映射。Req Round2 的实现、提示词和 schema 保留，将开关改为 `true` 后恢复。
- Spec Round1 只读取编号需求，生成完整的抽象规约：辅助数学定义 `spec`、包含抽象 `requires/ensures` 的 `contract`、符号含义 `concept_mapping`，以及需要时的抽象断言或不变量 `annotations`、证明属性 `attributes`。结果保存到 `agent2/spec_round1.json`。
- Spec Round2 读取抽象规约、独立验证条件、带行号的源码和目标函数签名，判断哪些条件属于该函数，再返回 `bindings`（符号对应）、`locations`（注解位置）和可选的 `excluded`（范围外条件及原因）。本地替换占位符、按条件组装合约和插入注解；Round2 没有重写数学公式的返回字段。
- 本地流程按函数名嵌入对应合约，为显式返回类型绑定名称 `result`，并调用 Verus。普通函数保留函数体，支持的打印函数在验证副本中确定性转换为 Ghost 输出迹。
- 当前 Agent3 只执行 EX1，直接读取最新源码和 Verus 日志修改规约及证明。PS1、PS2、PS3、PS4 的实现与提示词保留，当前 CLI 不调用这些策略及其诊断。
- 当前 `cheat_enabled = true`、`cheat_iterations = 2`。初验已证明时直接结束；初验为 `unproved` 或 `spec_error` 时直接进入 EX1，最多两轮。EX1 可根据实现修改规约及证明，函数实现保持原样；EX1 的验证结果单独保存。`--iter N` 调整本次 EX1 轮数，`--iter 0` 只做初验。
- 验证和修复过程中保留全部数学定义，供后续 Proof 使用；未引用定义的自动删除已冻结。

`agent1/req_round1.json` 和 `agent1/req.json` 均由本地加入 `original_requirement`，逐字保留数据集的原始题目描述；
同时保存数据集的 `correctness`（`true` / `false`，未知时为 `null`），供本地查看原始整份提交的评测标签，该字段不发送给 LLM。
`requirement` 保存模型拆解后的编号需求。当前冻结 Req Round2 的运行不生成 `functions`；启用 Round2 的运行和历史结果中，该字段每项包含 `name`、`signature`、`description` 和 `variable_mapping`。
`concept_mapping` 每项包含 `concept`（符号含义）和 `spec_symbols`（抽象符号列表），例如 `{"concept": "输入整数", "spec_symbols": ["input_number"]}`。合约和注解使用 `{{input_number}}` 这样的占位符；`{{spec}}::successor` 表示当前函数数学模块中的定义。数学定义本身使用自己的形参，保持原文。旧运行中的 `successor.x`、`successor.result` 对应格式继续支持。
`agent2/spec_round2.json` 的函数组保存本地替换后的 `contract`、`annotations`，原样保留 `spec`、`concept_mapping`，并在 `binding` 中记录第二轮原始对应表。每条条件在 `goals` 中记录为 `bound`、`unbound` 或 `outside_scope`。无法对应的符号或位置填写 `null`，原条件保存在 `unbound`；范围外条件连同排除原因保存在 `excluded`，不插入当前函数。某一条件未对应不会清空其他已对应条件。
顶层 `binding_coverage.complete` 说明当前函数范围内的目标是否全部完成对应；`outside_scope` 列出当前范围不承担的目标，`all_goals_covered` 另行记录整份初始规约是否都被覆盖。范围内仍有未对应目标时，部分证明成功记为 `partial` 并暂停修复。范围外目标不阻止计算函数继续验证和修复；这种函数级 `proved` 不代表打印等整程序目标已验证。所有目标都被排除时也不计为完整通过。
合约对应会检查变量的作用域：函数体内的 `tmp` 等局部变量可以用于适当位置的中间注解，函数级后置条件使用命名返回值 `result`。错误对应会反馈给模型重试，原模型响应仍保留在调用记录中。
`attributes` 在 Round1 按数学关系生成，本地放在对应函数声明前；例如 `#[verifier::nonlinear]` 用于启用非线性算术推理。
Agent3 保留以下统一编号；当前 CLI 只执行 EX1，PS 策略用于历史流程审阅：
PS 表示 Proof Strategy（正常证明策略），EX 表示 Experiment（显式实验策略）。

| 编号 | 名称 | 作用 |
| --- | --- | --- |
| PS1 | 证明配置 | 调整函数级证明属性，例如非线性推理和求解资源额度 |
| PS2 | 语法修正 | 修正规约中的语法、类型、名称与声明写法，目标是保留数学含义 |
| PS3 | 证明补全 | 根据固定实现与既有规约，补充或修正循环不变量、断言和证明块 |
| PS4 | 其他 | 问题不属于前三类时停止修复，保留最后一次实际验证结果 |
| EX1 | 作弊修复 | 修改规约及证明，以取得真实 Verus 通过结果，实现保持原样 |

提示词分别为 `Agent3_ProofRepair/prompt/prompt_PS1.prompt`、`prompt_PS2.prompt`、`prompt_PS3.prompt`、`prompt_EX1.prompt`。
PS1 只返回函数证明属性。例如，`#[verifier::rlimit(20)]` 提高求解资源额度；`20` 表示资源额度，与进程超时秒数分别配置。
PS2 仅返回需要修正的 `spec`、`contract` 或 `attributes` 字段；本地保留其他字段并重新拼装。
PS3 接收当前源码、日志、本地定位点和已有证明注解，仅返回注解及其位置。循环不变量放在对应循环头，断言和证明块放在登记的语句边界；本地检查去除这些注解后能逐字还原输入，保留实现及入口规约。
每轮模型请求均读取最新待验证源码和实际 Verus 日志，下一轮继续已有修复。PS3 可以修正上轮生成的不变量或证明块，已有数学定义和函数合约保持原样。
历史 PS 流程中，PS1、PS2、PS3 是修复策略，PS4 是停止分类。每轮先让模型读取最新验证源码、真实日志和修复历史，只返回诊断类别 `syntax`、`proof_config`、`proof_completion` 或 `other`；本地分别执行 PS2、PS1、PS3 或记录 PS4 后停止。诊断提示词及 `agent3/roundN/diagnosis.json` 等历史文件继续保留，当前 CLI 不进入该流程。
历史修复轮的 `repair_PS*.json`、`verification.*`、`spec.json` 和 `annotations.json` 可用于审阅各轮改动。当前 EX1 的轮数由 `--iter N` 或配置中的 `cheat_iterations` 控制，材料独立保存在 `agent3/EX1/`。

完整抽象规约与各函数的对应结果分别保存检查点；第二轮失败或中断后继续运行，可沿用已完成的第一轮。已完成阶段再次手动执行时，默认重新请求模型生成该阶段结果。
本地仅替换 `{{symbol}}` 占位符，并根据登记位置插入原有注解模板，生成 `agent2/spec_round2.json` 和 `verification.rs`。第一轮决定验证什么，第二轮决定符号对应什么、注解放在哪里。
同一份数学定义分别放入各函数的独立模块，`{{spec}}` 由本地替换为对应模块名。旧运行仍可继续验证和回译；新一轮 Agent2 使用完整抽象规约协议。


## Agent4：规约回译

Agent4 将数学规约、函数合约及已插入的证明注解回译为中文原子需求，输出格式与 Agent1 Round1 相同：`requirement` 每行一条，从 `1.` 开始连续编号。输入包含数学定义、函数签名、合约、实际证明注解，以及原样保存的 `concept_mapping` 和第二轮 `binding`。回译沿用这些对应信息，无需重新生成对应表。原题全文、实现函数体及正确性标签不进入回译请求。

沿用当前 case 的最新运行：

```bash
python Carina_B/agent_cli.py agent4
```

默认回译 `agent2/spec_round2.json`，兼容旧版 `agent2/spec.json`。结果保存在 `agent4/req.json` 与 `agent4/requirement.md`；JSON 由本地组装 `sample_id`、`requirement` 和记录来源的 `source_spec`。

可指定运行及修复后的规约，例如：

```bash
python Carina_B/agent_cli.py agent4 --run Carina_B/runs/run1 --spec Carina_B/runs/run1/agent3/EX1/spec.json
```

回译以指定的规约 JSON 为准。手动编辑 `agent2/verification.rs` 后，先执行 `verify` 自动同步规约，再运行 Agent4，即可回译当前编辑的数学定义与合约。Agent4 单独运行，便于对照原需求与规约实际表达的需求；`analyze`、`batch` 保持现有流程。

## 输出迹验证

对返回 `()` 的独立打印函数，先用 Rust AST 定位输出操作，再将验证副本里的 `print!`、`println!` 确定性转换为 Ghost 字节序列。第一轮数学规约仍仅根据需求生成；第二轮看到转换后的函数签名和 `output_trace`，用 `result@`（`Seq<u8>`）对应函数产生的完整 UTF-8 输出，包括换行。合约需要约束完整输出字节，才能表达输出是否满足需求。

固定的整数格式化定义保存在独立库 `_carina_output.rs`，`verification.rs` 用两行模块声明引用。库副本与实际验证文件放在同一目录，随运行材料一起保留。Agent3 接收必要的库接口与数学定义，省去重复的各整数类型实现；Verus 仍加载并检查完整库。已有内嵌库的运行文件保持原样。

首版支持固定格式字符串、默认十进制整数显示，以及 `{}`、`{0}`、`{name}`、转义花括号和 UTF-8 字面文本。不支持的格式、浮点数、布尔值、自定义显示、其他输出接口及隐藏输出的宏/跨函数调用会明确标为 `unsupported` / `inconclusive`。它们不会被当作验证通过，也不等同于已确认需求违规。

原始全程序继续保存在 `.debug/program.rs`；`.debug/output_trace_source.rs` 保存转换后的绑定源码，`.debug/output_trace.json` 记录原始打印位置、格式、求值参数、转换片段及检查边界。原生 Rust 编译、整数类型检查与格式化回归用例用于检查桥接；这不是对 Rust 标准库、操作系统写入、缓冲或并发输出的形式化证明。证明范围是成功执行时产生的输出字节模型。

通常选择带参数的计算/打印核心函数，保留原程序供审阅，读取 stdin 的入口不纳入该函数证明。例如运行真实 CodeNet 第 90471 行的 `solve`：

```bash
python Carina_B/carina_b.py analyze --row 90471 --function solve
```

该命令沿用当前 DMX、V4.1 Flash、`low` 配置。输入解析、入口调用和实际终端 I/O 不在这个核心函数级结果的覆盖范围内。

`correctness` 和原始评测状态保存在本地输出中供查看与对照，不进入 LLM 请求。
需求生成和规约生成必须调用 LLM；失败保留检查点。
LLM 接收 `.prompt` 中的任务与格式说明，以及本轮输入数据；`schema*.json` 留在本地校验返回结构。
格式错误重试时反馈具体校验错误，输出格式仍以原 `.prompt` 为准。
`sample_id` 留在本地用于结果关联、拼装、检查点和日志，模型接收题目、源码及分析所需的信息。

日常设置集中在 [run.config](run.config)，文件内提供后端、模型、修复轮数和单位等取值提示。保存修改后，下一次命令自动读取配置，不需要修改 Python 代码。

| 配置位置 | 内容 |
| --- | --- |
| `[llm]` | `backend`、`deepseek_model`、`kimi_model`、`thinking`、`reasoning_effort`、`max_tokens`、`timeout`、`retries`、`reuse_cache` |
| `[repair]` | `cheat_enabled`、`cheat_iterations`；旧 `iterations` 字段不会在 CLI 中启用 PS |
| `[verus]` | `timeout`、`command`；命令留空自动查找 Verus |
| `[endpoints]` | `deepseek`、`dmx`、`kimi` 的完整接口地址，留空使用内置地址 |

`[llm] reuse_cache = false` 为默认值：重新执行已完成的 Agent 阶段时会重新请求模型，可以观察新一轮生成效果。后续阶段仍直接读取已保存的上游结果；失败或中断后的重试仍可使用已完成轮次的检查点，批次 `--resume` 也会跳过已经记录完成的条目。
调试时可设置 `reuse_cache = true`，恢复相同请求和已完成阶段结果的复用。每次实际请求的 trace 和 token 用量始终保存在 `.debug/llm_traces`；只有开启复用时才读写模型响应缓存。

命令行或 API 显式参数优先于对应环境变量，环境变量优先于文件，文件优先于内置默认。
例如 `--iter 2` 设置本次最多两轮 EX1，并开启 EX1；`--iter 0` 只做初验。`--no-cheat` 可显式关闭 EX1。`--cheat-iter` 是 `--iter` 的兼容别名，两者同时填写时取最后一个值。
密钥继续由环境变量或本地 `API/.env` 提供，`run.config` 不保存密钥。
DeepSeek 直连和 DMX 共享 `deepseek_model`，Kimi 使用 `kimi_model`，因此修改后端时无需把模型名称反复改来改去。

当前配置使用 DMX 中转的 DeepSeek V4.1 Flash（共享名称 `deepseek-flash`），开启 `low` 思考，单次生成上限为 32768 tokens，正常修复关闭，EX1 开启且最多 2 轮。
可直接在 `[llm]` 中调整 `thinking`、`reasoning_effort`、`max_tokens`；下列环境变量示例用于临时覆盖本次命令。
`DEEPSEEK_THINKING=enabled`（默认）或 `disabled` 可切换思考模式，请求记录和检查点区分两种配置。
当前文件设置 `reasoning_effort = low`，保留思考并采用轻量强度；另可选 `high`（深入）、`max`（最强）。`thinking = disabled` 时此项无效。环境变量 `DEEPSEEK_REASONING_EFFORT` 优先于文件；DeepSeek 与 DMX 共用这一设置，实际支持取决于后端，Kimi 不使用此项。
直连和 DMX 共用 `DEEPSEEK_MAX_TOKENS`，可设置为正整数，例如 65536。该额度包含思考内容和最终正文，输入上下文额度独立；实际消耗按模型返回的用量统计记录。

```bash
DEEPSEEK_MAX_TOKENS=65536 python Carina_B/agent_cli.py verify
```

DeepSeek/DMX 收到 `finish_reason=length` 时，保留截断响应和用量统计，在剩余 `retries` 额度内提高请求预算并重新生成完整 JSON，最多 65536 tokens；截断内容不会作为有效结果或续写输入。网络错误和预算恢复共享重试次数；耗尽后保留已完成阶段并明确记录失败。普通 JSON 格式错误仍反馈具体校验错误后重试。
模型与价格见 [DeepSeek 官方文档](https://api-docs.deepseek.com/quick_start/pricing/)。
密钥优先从环境变量 `DEEPSEEK_API_KEY` 读取，也可放在已忽略提交的 `API/.env` 中。
`CARINA_LLM_BACKEND` 支持 `deepseek`（直连）、`dmx-deepseek`（当前配置）和 `kimi`。

通过 DMX 中转使用 DeepSeek：

```bash
CARINA_LLM_BACKEND=dmx-deepseek python Carina_B/agent_cli.py agent1
```

`dmx-deepseek` 使用单独的 `DMX_API_KEY`，可放在环境变量或 `API/.env` 中；
`DMX_API_URL` 默认是 `https://www.dmxapi.cn/v1/chat/completions`，可覆盖为所需的完整接口地址。
直连和 DMX 两个后端统一使用 `DEEPSEEK_MODEL`（默认 `deepseek-flash`）。
切换后端只切换请求路由和密钥，模型配置共享。
当前 `deepseek-flash` 对应 DeepSeek-V4.1-Flash-1017，见 [DeepSeek 2026-10-17 更新](https://api-docs.deepseek.com/updates/)。DMX 适配层将这一配置名转换为平台请求 ID `deepseek-v4.1-flash-1017`，与 [DMX 配置示例](https://doc.dmxapi.cn/octop.html)、[请求示例](https://doc.dmxapi.cn/dmxapi-cost.html) 一致；模型版本保持一致，仅接口名称不同。日志和 trace 分别记录共享的配置 `model` 与实际发送的 `request_model`。
思考模式和生成参数沿用 DeepSeek 配置，包括 `DEEPSEEK_THINKING`、`DEEPSEEK_REASONING_EFFORT` 与 `DEEPSEEK_MAX_TOKENS`（默认 32768）；参数支持取决于后端。
日志和检查点将该后端单独标识为 `dmx-deepseek`；开启响应复用时，缓存也单独区分。

使用这一后端执行当前运行的验证与修复：

```bash
CARINA_LLM_BACKEND=dmx-deepseek python Carina_B/agent_cli.py verify
```

Verus 初验在本地执行；进入 Agent3 修复时才使用所选 LLM 后端，默认每次实际修复重新请求模型。开启 `reuse_cache` 后命中缓存时，日志会明确提示复用响应。

现有 Kimi 配置保留，切换后端即可使用：

```bash
CARINA_LLM_BACKEND=kimi python Carina_B/carina_b.py analyze --row 0
```

DeepSeek 直连与 DMX 共用 `DEEPSEEK_MODEL`，Kimi 使用 `KIMI_MODEL`。
通用超时和重试次数为 `CARINA_LLM_TIMEOUT`（默认 180 秒）、
`CARINA_LLM_RETRIES`（默认 1 次重试）；Kimi 仍兼容旧的 `CARINA_KIMI_TIMEOUT/RETRIES`。
检查点和开启复用后的响应缓存区分后端、接口、模型与生成参数；`.debug/llm_traces` 记录实际调用的后端、模型和 token 用量，不记录密钥。

从仓库根目录运行，`--row` 从 0 开始：

```bash
python Carina_B/carina_b.py analyze --input dataset/CodeNet_Rust/records.jsonl --row 0
```

逐阶段命令见根目录 [COMMAND.md](../COMMAND.md)。也支持 `python -m Carina_B`。
`verify`、完整流程 `analyze` 和 `batch` 当前只使用 EX1。`--iter N` 表示 EX1 的最大修复轮数，初验不计入；正整数会开启 EX1，`--no-cheat` 可显式关闭，`--iter 0` 只做初验。省略轮数时读取配置中的 `cheat_enabled` 和 `cheat_iterations`。旧普通修复字段 `iterations` 不会通过 CLI 启用 PS。

沿用当前配置，先初验，未证明或出现规约错误时直接执行最多两轮 EX1：

```bash
python Carina_B/agent_cli.py verify
```

本次最多执行两轮 EX1：

```bash
python Carina_B/agent_cli.py verify --iter 2
```

只做初验：

```bash
python Carina_B/agent_cli.py verify --iter 0
```

完整流程最多执行两轮 EX1：

```bash
python Carina_B/carina_b.py analyze --iter 2
```

完整流程只做初验：

```bash
python Carina_B/carina_b.py analyze --iter 0
```

EX1 仅处理 `unproved` 或 `spec_error`；已证明、输入不受支持或工具执行失败时保留初验结果。`--cheat` 可显式开启 EX1，`--no-cheat` 可显式关闭。`--cheat-iter N` 仅作为 `--iter N` 的兼容写法。

EX1 的 `prompt_EX1.prompt` 接收当前 Verus 代码、完整原始 Rust 实现与最新真实日志，以通过实际 Verus 验证为唯一修复目标。执行实现固定；同一轮可以修改数学定义、函数合约、适用输入范围和证明属性，也可以补充或更新循环不变量、断言及 `proof` 块。
模型仅返回 `{"functions": [...], "annotations": [...]}`，省去原因说明。`functions` 提供规约改动，`annotations` 提供已登记位置的证明片段；某类无需修改时填写空数组。工具应用补丁并检查执行实现保持原样，然后调用 Verus 复验。
EX1 允许规约偏离原需求，结果继续标记 `requirements_fidelity: false`；实际 Verus 复验通过才记录 `proved`。原需求是否满足仍需结合初验结果及规约审阅判断。
EX1 候选中的死规约在实际复验前清理；清理前的候选保存在该轮 `old/old_verification.rs` 和 `old/old_spec.json`，模型原始修复响应仍保留。下一轮读取已清理、已实际验证的源码与最新日志。
`result.json.verification` 当前保留初验结果，`result.json.cheat_verification` 单独保存最近一次 EX1 结果；历史 PS 运行仍保留原有记录。CLI 同样分列 `verification_outcome` 与 `cheat_verification_outcome`。
每轮 EX1 材料保存到 `agent3/EX1/roundN/`，`agent3/EX1/verification.*` 对应最近一次 EX1 实际复验；初验保留在 `agent2/`，历史 PS 修复材料继续保留。

## 按题目取样批处理

`batch` 遍历 CodeNet 中的题目，每题最多取一个正确提交和一个错误提交，再按原始行号顺序运行；`analyze` 处理显式指定的单条 case。运行所有题目的取样清单：

```bash
python Carina_B/carina_b.py batch --input dataset/CodeNet_Rust/records.jsonl
```

CodeNet 使用元数据中的题目 ID `p_id` 分组；同题有多份提交，因此不能把每份提交当作新题目。正例取 `Accepted`，负例优先取 `Wrong Answer`；缺少一类时只取现有的一条，不补第二条同类。`Judge Not Available` 不算确定负例。没有 CodeNet 元数据的 JSONL 使用原始需求文本的哈希分组。底层完整数据保持原样，批次只保存选中行号，不复制或删除数据记录。

该命令使用当前配置中的 DMX、DeepSeek V4.1 Flash 和 `low` 思考。新建批次默认保留完整文件、函数调用关系与文件内依赖，为所有非 `main` 函数分别生成规约并统一提交 Verus；`main` 保留在普通 Rust 部分，参与编译检查，本轮不证明它。多个函数、普通导入和无参数函数不再被旧的单函数筛选直接拒绝。没有非 `main` 函数或无法安全识别验证范围的条目仍跳过，进入流程后的工具限制按实际诊断记录；受支持的函数内打印仍通过输出迹验证。初验未证明或出现规约错误时直接进入最多两轮 EX1。可用 `--function solve` 显式切回指定单个独立函数的范围。原始完整源码保存在 `.debug/program.rs`，结果记录实际验证范围。

本地预筛选跳过项不创建 `runN`、不占用运行编号，终端仅显示黄色 `【跳过：N】`，`N` 是批次累计跳过数，恢复运行后继续计数。详细原因只保留在批次的 `results.jsonl` 中，`progress.json` 与 `summary.json` 保留 `skipped` 计数。正常模型请求和修复轮次日志保留；进入流程后的未证明、工具错误或 `unsupported` 仍保留运行目录并分别记录，不计作本地预筛选跳过。

批次 `counts` 按每条最后一次实际 Verus 验证结果统计：EX1 复验通过计入 `proved`；EX1 没有实际复验则沿用原验证结论，执行错误仍计入 `failed`。EX1 通过表示修改后的规约已证明，不能据此认定原需求已证明。逐条记录中，`final_result_source` 为 `EX1` 表示实际进行了 EX1 复验，为 `original` 表示沿用原阶段结果；跳过或执行异常时也为 `original`，不代表一定运行了验证。有原验证结果时记录 `original_verification_outcome`、`original_detail_status`；有 EX1 复验时还保存 `cheat_verification_outcome`、`cheat_detail_status` 和 `requirements_fidelity: false`。每个 `runN/result.json` 中的原验证与 EX1 结果仍分别保存。

恢复旧批次时保留历史逐条记录；`legacy_original_entries` 记录沿用旧统计方式的历史条数（包括跳过项），这些条目的 EX1 结论未纳入该历史记录，不能从缺失的运行材料中还原。新记录使用 `outcome_policy: final_verification_v1`。

真正进入处理流程的 case 独立使用 `runs/runN/`。批次在 `runs/batchN/` 中保留：

- `progress.json`：当前进度、中断位置及本批次的验证范围。
- `selection.json`：题目分组、选中提交行号与正负例分布。
- `results.jsonl`：每条数据的运行目录、执行状态、最终验证结论和原验证结论；预筛选跳过项的运行目录为 `null`，并记录跳过原因。
- `summary.json`：整批最终结果统计及历史记录数。

普通单条数据、模型或工具错误会记录后继续下一条；失败后不再补选同题的其他提交。执行失败与形式化目标未证明分别记录。数据与元数据按顺序流式读取，不为每条重新扫描整个数据集；正确性标签只用于本地取样和对照，不发送给 LLM。批处理不改变交互命令的当前 case 或任何名单进度。

中断后继续已有批次，例如：

```bash
python Carina_B/carina_b.py batch --resume Carina_B/runs/batch1
```

继续时沿用该批次保存的验证范围，不重跑已记录完成、失败或跳过的条目；未完成当前条沿用中断前已有材料。旧批次仍按原来的单函数范围恢复，`--resume` 不会重新处理旧的跳过项。要按新的非 `main` 范围重新评估数据集，请新建批次，原批次保留作对照。早期批次恢复时仍可升级题目取样规则，历史记录计入该题的两个名额，`statistics.legacy_count` 说明这些历史记录。`--start-row N` 可指定原数据起始行号，`--limit N` 限制取样清单的处理数量；不带 `--limit` 则处理所有入选记录。`clean.sh` 会删除批次进度和运行材料，收藏在 `motivatedExample/` 的内容仍保留。

## 单条非 main 函数验证

单条命令可用 `--non-main` 选择与新建批次相同的范围，保留完整文件及其中的函数、导入和依赖，为所有非 `main` 函数生成规约。验证副本将 `main` 保留在普通 Rust 部分，仅参与编译检查；其他函数及规约进入 Verus：

```bash
python Carina_B/agent_cli.py analyze --input dataset/CodeNet_Rust/records.jsonl --row 125 --non-main
```

该 run 会保存验证范围，后续 `agent2`、`verify` 自动沿用；结果只说明本次非 `main` 函数的证明情况。新建 `batch` 默认使用这个范围，无需再加 `--non-main`。单条命令的 `--function` 仍用于指定单个函数，与 `--non-main` 分开使用。

## 单条 case 与阶段命令

默认沿用上次选择的 case，包括自定义目录；第一次使用某个数据集时从 `row 0` 开始。
未指定 `--case` 或 `--input` 时，`--new-run` 回到默认 CodeNet 数据集随机切换到另一个 case，并记住这个选择；`--row N` 可以手动指定。
`--new-run list1` 按本地名单顺序切换；首次选择第 1 条，此后每次前进一条。
已整理的 [list1](case_lists/list1.md) 含 20 条较难的计算函数提交（15 Accepted、5 Wrong Answer），函数内部均没有打印。
机器读取 `case_lists/list1.json`，小记录在 `case_lists/list1.md`；标签属于原始整份提交，仅作本地记录，不提供给 LLM。
另有 [list2](case_lists/list2.md)：10 个不同题目的较简单负例，全部为 `false / Wrong Answer`，核心函数均有参数和返回值、内部无打印；8 个不含循环，2 个只有单层循环。名单中的 3 条复用 list1 较简单的负例，其余 7 条为新增提交。机器读取 `case_lists/list2.json`，两份名单独立记进度。
名单进度保存在当前 case 记录里，普通阶段命令和随机切换不推进名单，清理 runs 后也会保留；用完会明确提示。
同样支持 `--newrun list1`、`-newrun list1`。自定义 case 与 CodeNet 切换时保留各名单进度。
case 选择保存在 `runs/.current_case.json`，终端会显示当前 case；CodeNet 同时显示行号，自定义目录显示其来源。
`--function 名称` 可选择一个独立的顶层计算函数；该选择会随当前 case 一起记住，换 case 时清除。
当前 Agent1 只拆分题目需求，原始整程序仍完整保留，Agent2 只为选定函数生成规约。
验证副本从原文提取该函数，通过 Verus 的 library 模式验证，完整原程序保存在 `.debug/program.rs`；
结果标记 `proof_scope: selected_source_function`，只说明该函数的合约，不覆盖主程序和读入；受支持的打印通过输出迹检查，其余 I/O 不在该证明范围内。
目前此模式面向不依赖外部声明的独立函数，无法独立提取的上下文会明确报出。
每次执行 `agent1`、`agent1_round1` 或完整分析 `analyze`，自动新建下一个 `Carina_B/runs/runN`，重新调用模型。
后续的 `agent2` 和 `verify` 自动接着同一条记录、同一源码版本的最新运行；`agent1_round2` 入口在冻结状态下不会请求模型，启用配置开关后可继续使用。
需要使用指定的旧运行时，可显式使用 `--run Carina_B/runs/runN`。默认重新执行已完成的阶段会重新生成该阶段；失败或中断的阶段会沿用已完成轮次继续处理。
终端会明确提示“正在请求模型”；断点续跑复用检查点时会显示“复用已保存结果”，主动开启响应复用后才可能显示“复用模型响应缓存”。修复时用红色醒目标出当前轮次、策略编号与名称。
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

按简单负例名单选择下一条并生成需求：

```bash
python Carina_B/agent_cli.py agent1 --new-run list2
```

也可以一次运行下一条的完整流程；这两条命令二选一，每次都会推进名单：

```bash
python Carina_B/carina_b.py analyze --new-run list1
```

模型调用失败时，重试当前条使用不带 `--new-run` 的命令。

自定义 case 放在 `Carina_B/myCase/<case名>/`，例如：

```text
Carina_B/myCase/myCase1/
├── req.txt          # 原始自然语言需求
├── 1.rs             # 完整 Rust 源码，目录中唯一的 .rs 文件
└── correctness.txt  # correct 或 incorrect
```

需求和源码直接按原文读取。`correctness.txt` 还接受 `true`、`false`、`unknown`，忽略大小写；省略文件或写 `unknown` 时标签为 `null`。正确性标签仅出现在本地结果中，不提供给 LLM。
case 名使用目录名，支持不区分大小写的唯一匹配。例如已有 `myCase1` 时，`--case mycase1` 也能找到它。

切换到自定义 case 并生成需求：

```bash
python Carina_B/agent_cli.py agent1 --new-run --case myCase1
```

切换并直接运行完整流程：

```bash
python Carina_B/carina_b.py analyze --new-run --case myCase1
```

单独使用 `--case myCase1` 也可显式选择；新增同格式的 `myCase2` 等目录后，更换 case 名即可。`--case` 与 `--row`、`--input`、`--new-run list1` 分别使用。
后续不带参数的 `agent2`、`verify` 继续当前自定义 case，再次执行 `agent1` 则为同一 case 新建 `runN`。
自定义源码默认保留整个文件及辅助定义：有 `main` 时按程序提交，无 `main` 时按 Rust 库提交；`--function` 仍可选择独立函数。
使用 `--new-run list1` 可回到 CodeNet 名单保存的下一条；未指定 `--case` 或 `--input` 的 `--new-run` 则回到默认 CodeNet 随机换 case。

例如选择 CodeNet 中的乘积计算函数：

```bash
python Carina_B/agent_cli.py agent1 --row 21118 --function solve
```

之后直接执行 `agent2`、`verify`，会沿用该 case 和函数范围。

`agent2` 负责生成和拼装 `agent2/verification.rs`；`verify` 直接验证磁盘上现有的这份文件。
可以手动调整其中的合约、证明注解或函数体，再执行同一条 `verify` 命令，已有编辑会保留。
检测到 `verification.rs` 变化后，`verify` 先将上一版源码和两份规约成套保存到 `agent2/old/old_verification.rs`、`old_spec_round1.json`、`old_spec_round2.json`。`old/` 根目录是最新上一版，更早的备份依次保存在 `old/version1/`、`old/version2/`；重复验证同一份文件不会新增备份。
随后在本地提取当前数学定义、函数合约、证明属性和签名，同步到 `agent2/spec_round2.json`；`agent2/spec_round1.json` 同步数学定义，已有 `concept_mapping` 原样保留。多个函数共享数学定义时，第一轮文件保留这份共有定义；各函数定义已经不同时，按各自模块合并呈现，第二轮仍逐函数保存。此同步不调用 LLM。`.debug/spec_sync/` 继续保存原始生成基线供审计，日常对照直接查看 `agent2/old/`。
所有数学定义继续保留。新的绑定运行还会从当前源码同步实际 Proof 注解，供回译使用；原始抽象合约及对应表保留在 Round1 和生成基线中。回译结果因同步而失效时，会转存到 `.debug/superseded/`，下次 Agent4 使用同步后的规约。
若当前源码无法安全解析，同步会保留原 JSON 并记录原因，Verus 仍检查当前文件，给出实际诊断。
本轮初验输入另存为 `.debug/verification_input.rs`，各轮复验输入独立保存在 `agent3/roundN/verification.rs`；顶层 `agent3/verification.rs` 为最近一次实际复验输入，验证结果记录对应输入的 `input_sha256`。
与生成版本不同的输入标记 `input_modified: true`、`proof_scope: edited_verification_unit`，验证结论对应这份编辑后的代码。
同步后，摘要中的 `specification` 指向当前 `agent2/spec_round2.json`，`generated_specification` 指向 `.debug/spec_sync/generated_spec_round2.json` 中的原生成基线；`verification.spec_sync` 记录同步状态及文件来源。实际验证内容以 `verification.rs` 和输入快照为准。
Agent3 会将修复改动合并到当前编辑的源码中，逐轮保留已经应用的修复，复验副本写入对应 `agent3/roundN/`；原 `agent2/verification.rs` 中的手改保留。
若修复与当前源码冲突，保留最近一次实际验证结果，并记录冲突原因。
需要重新生成验证源码时，再执行 `agent2`；完整流程 `analyze` 会在新运行目录中生成并验证。

需要保存当前 case 的运行材料作为示例时，执行：

```bash
python Carina_B/agent_cli.py save-example
```

该命令将当前 case、函数范围下最新的运行完整移入 `Carina_B/motivatedExample/Example1/`，后续自动编号为 `Example2`、`Example3`。
手改源码、各 Agent 输出与 `.debug/` 一起保留，根目录新增 `case_info.txt` 说明 case ID、数据行号、函数、原运行目录及原始整份提交的 `dataset_correctness`、原始评测状态，同时分列正常结果与 EX1 结果、是否开启作弊、验证范围与手改标记；手改或 EX1 后验证通过不代表数据集原代码正确。
也可用 `--run Carina_B/runs/runN` 指定运行；此操作只移动本地材料，不调用模型或 Verus。收藏旧 run 时，当前 case 和名单进度保持原来的选择，后续 Agent 命令继续当前分析。
收藏后继续沿用当前 case，下一次生成运行使用下一个 `runN` 编号；清理 `runs/` 不会删除已收藏的示例。

```text
runs/runN/
├── .debug/              # 输入快照、原始标签、LLM trace、逐函数检查点、可选响应缓存、验证细节
├── agent1/              # req_round1.json、req.json、requirement*.md
├── agent2/              # spec_round1.json、spec_round2.json、verification.rs、verification.json、verification.log
│   └── old/             # 上一版源码与两份规约；更早版本在 versionN/ 中
├── agent3/
│   └── EX1/             # 当前唯一自动修复流程
│       ├── round1/      # repair_EX1.json、实际复验 verification.*、规约及 Proof 记录
│       ├── round2/      # 每轮独立保存；--iter N 可调整 EX1 上限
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
当前每轮有效 EX1 修复和实际复验结果分别保存在 `agent3/EX1/roundN/`；`result.json.verification` 保留初验结果，`cheat_verification` 保存最近一次 EX1 实际复验结果。历史 `agent3/roundN/` 等 PS 材料继续保留。
复验仍有未证明目标时记为 `unproved`，仍有规约检查错误时记录 `spec_error`。在 EX1 轮数上限内，下一轮继续使用最新源码和日志；不进入 PS 诊断或修复。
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
