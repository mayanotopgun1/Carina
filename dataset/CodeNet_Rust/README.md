# CodeNet_Rust

本目录只保留以下三个文件：

| 文件 | 用途 |
| --- | --- |
| `records.jsonl` | 唯一的数据入口，每行是一条“题目描述＋Rust 代码＋评测结果”。 |
| `metadata.csv` | 同行记录的提交 ID、题目 ID、原始评测状态、运行数据和内容校验值。 |
| `README.md` | 字段说明和来源。 |

共 127,210 条提交，来自 2,139 道题。`records.jsonl` 每条固定三个字段：

```json
{"description": "题目描述，包含输入输出格式和样例", "code": "Rust 源代码", "correctness": true}
```

`correctness: true` 表示原始评测状态为 `Accepted`；`false` 表示未获得
`Accepted`。具体原因查看 `metadata.csv` 的 `status`，包括 Wrong Answer、
Compile Error 等；其中 2 条为 Judge Not Available，不能据此判定实现错误。
原始提交即使代码为空也保留，避免改变全量数据的范围。

`metadata.csv` 的 `row_id` 从 0 开始，对应 `records.jsonl` 的第 `row_id + 1` 行。
`code_sha256` 和 `description_sha256` 分别对应两个字段的 UTF-8 内容。
源码和题目描述已内嵌到记录，不需要额外的 `.rs` 文件、HTML 或 Parquet。

Rust 源码和提交元数据来自 [iNeil77/CodeNet 镜像](https://huggingface.co/datasets/iNeil77/CodeNet)；
题目描述通过 `p_id` 关联 [IBM 官方题目描述包](https://github.com/IBM/Project_CodeNet/blob/main/doc/problem_descriptions.tar.gz)。
描述保留原文、格式和样例；代码及评测状态未改写。上游项目为
[IBM Project CodeNet](https://github.com/IBM/Project_CodeNet)。
