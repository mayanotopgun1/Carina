# Carina_A 命令

从仓库根目录执行。每条命令只需要提供输入 C 文件，程序会自动选择函数、查找依赖，并把结果写入下一个不重名的 `Carina_A/runs/runN` 目录。

## 依赖 Round1

```bash
python Carina_A/agent_cli.py dependency1 --input Carina_A/example/example_test_agent/agentTest.c
```

这一步会新建一个运行目录，例如 `Carina_A/runs/run1`，并在 `run1/agent0/` 生成 `dependency_round1.json`。

## 依赖 Round2

```bash
python Carina_A/agent_cli.py dependency2 --input Carina_A/example/example_test_agent/agentTest.c
```

程序会找到该输入最近一次已完成的 Round1 运行，在同一个 `agent0/` 中生成 `dependency_round2.json` 和 `dependency_unit.c`。

## Agent1：生成意图

```bash
python Carina_A/agent_cli.py agent1 --input Carina_A/example/example_test_agent/agentTest.c
```

Agent1 会连续运行两轮，在 `agent1/` 中生成 `intent_round1.md`、`intent.md` 和 `agent1_intent.json`。

Round1 返回后会立即保存；如果 Round2 因 Kimi 暂时失败，重新执行这条命令会读取 `agent1/agent1_round1.json`，直接继续 Round2。

## Agent2：生成规约并组合验证源码

```bash
python Carina_A/agent_cli.py agent2 --input Carina_A/example/example_test_agent/agentTest.c
```

Agent2 只接收 `agent1/agent1_intent.json`，在 `agent2/` 中生成 `agent2_contract.json`；本地流程把 ACSL 嵌入依赖完整函数，生成 `agent2_verification.c`。

## Agent3：生成并执行测试

```bash
python Carina_A/agent_cli.py agent3 --input Carina_A/example/example_test_agent/agentTest.c
```

Agent3 会找到最近一次已有 Agent2 规约的运行，并在 `agent3/` 中写入 `agent3_result.json`。

每次重新从 `dependency1` 开始都会新建下一个 `runN`，不会覆盖以前的结果。通用调试信息位于 `.debug/`，各 Agent 的正式结果分别位于 `agent0/`、`agent1/`、`agent2/`、`agent3/`。旧版的 `--sut`、`--function`、`--include-root`、`--out` 参数仍可用于兼容旧脚本，但日常运行不需要填写。

## 清理所有运行结果

```bash
bash Carina_A/clean.sh
```

该命令只清理 `Carina_A/runs/` 下的内容，并保留 `runs` 目录本身。

