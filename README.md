# Carina

Carina 包含两条基于 LLM 的规约生成与形式化验证流程：

| 项目 | 输入与流程 | 验证工具 |
| --- | --- | --- |
| [Carina_A](Carina_A/README.md) | C 源码 → 依赖补全 → 意图恢复 → ACSL 规约 | Frama-C |
| [Carina_B](Carina_B/README.md) | Rust 源码与给定需求 → 需求拆解与变量对应 → Verus 规约 → 迭代修复 | Verus |

逐条可复制的运行命令分别见 [Carina_A/COMMAND.md](Carina_A/COMMAND.md) 与 [Carina_B/COMMAND.md](Carina_B/COMMAND.md)，Carina_A 设计记录见
[Carina_A/IDEA.md](Carina_A/IDEA.md) 与 [Carina_A/SYSTEM.md](Carina_A/SYSTEM.md)。Python 环境使用 3.8 或更高版本。

API 密钥通过环境变量或本地 `API/.env` 配置，字段示例见
[API/.env.example](API/.env.example)。真实密钥不进入版本库。
Carina_B 支持 DeepSeek 直连、DMX 中转和 Kimi，具体配置见其 README。

[dataset](dataset/README.md) 下保留 AerospaceToySystem 源码与数据来源说明。
CodeNet Rust 的 `records.jsonl` 和 `metadata.csv` 为本地外部数据，体积较大，
不随 Git 仓库分发；数据格式与上游来源见 [CodeNet_Rust](dataset/CodeNet_Rust/README.md)。
原始数据压缩包、各项目的 `runs/`、调试缓存及本机 `.tools/` 安装目录也不提交。

[motivatedExample](Carina_B/motivatedExample) 保留整理过的需求、规约和验证示例；
其中 `.debug/` 不提交。示例中的原提交标签与本次验证范围以 `case_info.txt` 为准。
