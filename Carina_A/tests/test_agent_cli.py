import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

import Carina_A.agent_cli as agent_cli


class AgentCliConvenienceTests(unittest.TestCase):
    def test_run_allocator_never_reuses_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_root = agent_cli.RUNS_ROOT
            agent_cli.RUNS_ROOT = Path(tmp) / "runs"
            try:
                first = agent_cli._allocate_run()
                second = agent_cli._allocate_run()
            finally:
                agent_cli.RUNS_ROOT = old_root
            self.assertEqual(first.name, "run1")
            self.assertEqual(second.name, "run2")
            self.assertNotEqual(first, second)

    def test_single_input_selects_function_and_auto_resolves_header_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "run1"
            source = Path(tmp) / "counter.c"
            source.write_text(
                "static uint32_T f(real_T x) { return x < 0.0 ? MAX_uint32_T : 0U; }\n",
                encoding="utf-8",
            )
            args = Namespace(
                input=source,
                sut=None,
                function=None,
                out=run,
                include_roots=[],
            )
            fn, _snapshot, inventory = agent_cli._function(args)
            self.assertEqual(fn["name"], "f")
            self.assertEqual(len(inventory["functions"]), 1)

    def test_agent1_round1_checkpoint_survives_round2_failure_and_resumes(self):
        class FakeAgent:
            def __init__(self):
                self.round1_calls = 0
                self.round2_calls = 0
                self.fail_once = True

            def round1(self, function):
                self.round1_calls += 1
                return {
                    "function_id": function["function_id"],
                    "function_name": function["name"],
                    "intent": "checkpointed intent",
                }

            def round2(self, function, round1):
                self.round2_calls += 1
                if self.fail_once:
                    self.fail_once = False
                    raise RuntimeError("temporary Kimi failure")
                return {
                    "function_id": function["function_id"],
                    "function_name": function["name"],
                    "intent": round1["intent"],
                    "variable_mapping": [],
                }

        with tempfile.TemporaryDirectory() as tmp:
            agent = FakeAgent()
            out = Path(tmp) / "agent1"
            fn = {"function_id": "file__f", "name": "f"}
            with self.assertRaises(RuntimeError):
                agent_cli._run_agent1_checkpoint(agent, fn, out)
            checkpoint = out / "agent1_round1.json"
            self.assertTrue(checkpoint.is_file())
            self.assertEqual(agent.round1_calls, 1)

            result, path = agent_cli._run_agent1_checkpoint(agent, fn, out)
            self.assertEqual(agent.round1_calls, 1)
            self.assertEqual(agent.round2_calls, 2)
            self.assertEqual(result["intent"], "checkpointed intent")
            self.assertEqual(path, out / "agent1_intent.json")


if __name__ == "__main__":
    unittest.main()
