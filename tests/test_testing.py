import tempfile
import unittest
from pathlib import Path

from Carina_A.carina_a.testing import SpecTester


class _Client:
    def __init__(self, tests):
        self.tests = tests

    def complete_json(self, *args, **kwargs):
        return {"tests": self.tests}


class _FailingClient:
    def __init__(self, error=TimeoutError("Kimi timeout")):
        self.error = error

    def complete_json(self, *args, **kwargs):
        raise self.error


class _RoundClient:
    def __init__(self, tests):
        self.tests = tests
        self.calls = 0

    def complete_json(self, *args, **kwargs):
        self.calls += 1
        if self.calls > 1:
            raise TimeoutError("Kimi timeout on feedback round")
        return {"tests": self.tests}


def _context():
    return {
        "function_id": "add",
        "name": "add",
        "signature": "int add(int a, int b)",
        "source": "int add(int a, int b) { return a + b; }",
    }


def _stateful_context():
    return {
        "function_id": "add",
        "name": "add",
        "signature": "int add(int a, int b)",
        "source": "int state = 0; int add(int a, int b) { return ++state; }",
    }


def _contract():
    return {
        "function": "add",
        "obligation_map": [{"id": "add:post:1", "kind": "postcondition", "predicate": "result == 0"}],
    }


def _two_obligation_contract():
    return {
        "function": "add",
        "obligation_map": [
            {"id": "add:post:1", "kind": "postcondition", "predicate": "result == 0"},
            {"id": "add:post:2", "kind": "postcondition", "predicate": "result >= 0"},
        ],
    }


class SpecificationHarnessTests(unittest.TestCase):
    def test_plain_harness_executes_oracle(self):
        client = _Client([{
            "id": "zero", "class_name": "boundary", "precondition": "1",
            "call": "int result = add(0, 0);",
            "oracles": [{"obligation_id": "add:post:1", "expression": "result == 0"}],
        }])
        with tempfile.TemporaryDirectory() as directory:
            result = SpecTester(client=client, out_dir=Path(directory), max_rounds=1).run(_context(), {}, _contract())
            harness = Path(result["execution"]["harness"]).read_text()
        self.assertEqual(result["execution"]["status"], "passed")
        self.assertEqual(result["coverage"]["executed_oracles"], 1)
        self.assertEqual(result["coverage"]["coverage_percentage"], 100.0)
        self.assertIn("CARINA_CHECK", harness)
        self.assertFalse(any("sanitize" in arg.lower() for arg in result["execution"]["compile_command"]))

    def test_false_precondition_is_unknown_and_not_covered(self):
        client = _Client([{
            "id": "inapplicable", "class_name": "invalid", "precondition": "0",
            "call": "int result = add(0, 0);",
            "oracles": [{"obligation_id": "add:post:1", "expression": "result == 0"}],
        }])
        with tempfile.TemporaryDirectory() as directory:
            result = SpecTester(client=client, out_dir=Path(directory), max_rounds=1).run(_context(), {}, _contract())
        self.assertEqual(result["coverage"]["executed_oracles"], 0)
        self.assertEqual(result["coverage"]["unknown_obligations"], 1)
        self.assertEqual(result["coverage"]["coverage_percentage"], 0.0)
        self.assertEqual(result["obligations"][0]["skipped"], 1)

    def test_failed_oracle_is_dynamic_finding(self):
        client = _Client([{
            "id": "bad", "class_name": "boundary", "precondition": "1",
            "call": "int result = add(1, 2);",
            "oracles": [{"obligation_id": "add:post:1", "expression": "result == 0"}],
        }])
        with tempfile.TemporaryDirectory() as directory:
            result = SpecTester(client=client, out_dir=Path(directory), max_rounds=1).run(_context(), {}, _contract())
        self.assertEqual(result["execution"]["status"], "oracle_failure_or_runtime_error")
        self.assertTrue(any(f["kind"] == "oracle_failure" for f in result["findings"]))
        self.assertEqual(result["coverage"]["failed_oracles"], 1)

    def test_kimi_unavailable_does_not_fabricate_offline_tests(self):
        with tempfile.TemporaryDirectory() as directory:
            result = SpecTester(client=None, out_dir=Path(directory), max_rounds=1).run(_context(), {}, _contract())
        self.assertEqual(result["status"], "generation_error")
        self.assertEqual(result["execution"]["status"], "generation_error")
        self.assertEqual(result["tests"], [])
        self.assertEqual(result["findings"], [])
        self.assertIsNone(result["coverage"]["percentage"])
        self.assertEqual(result["errors"][0]["provenance"], "kimi-unavailable")

    def test_kimi_timeout_is_generation_error_without_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            result = SpecTester(client=_FailingClient(), out_dir=Path(directory), max_rounds=1).run(_context(), {}, _contract())
        self.assertEqual(result["status"], "generation_error")
        self.assertEqual(result["tests"], [])
        self.assertEqual(result["findings"], [])
        self.assertIsNone(result["coverage"]["coverage_percentage"])
        self.assertIn("timeout", result["errors"][0]["error"].lower())

    def test_invalid_generation_requires_call_and_non_tautological_oracle(self):
        client = _Client([{
            "id": "invalid", "class_name": "boundary", "precondition": "1",
            "call": "", "oracles": [{"obligation_id": "add:post:1", "expression": "1"}],
        }])
        with tempfile.TemporaryDirectory() as directory:
            result = SpecTester(client=client, out_dir=Path(directory), max_rounds=1).run(_context(), {}, _contract())
        self.assertEqual(result["status"], "generation_error")
        self.assertEqual(result["tests"], [])
        self.assertEqual(result["findings"], [])
        self.assertIsNone(result["coverage"]["percentage"])
        self.assertIn("no executable call", result["errors"][0]["error"])

    def test_coverage_uses_planned_denominator(self):
        client = _Client([{
            "id": "one", "class_name": "boundary", "precondition": "1",
            "call": "int result = add(0, 0);",
            "oracles": [{"obligation_id": "add:post:1", "expression": "result == 0"}],
        }])
        with tempfile.TemporaryDirectory() as directory:
            result = SpecTester(client=client, out_dir=Path(directory), max_rounds=1).run(_context(), {}, _two_obligation_contract())
        self.assertEqual(result["coverage"]["planned_obligations"], 2)
        self.assertEqual(result["coverage"]["executed_oracles"], 1)
        self.assertEqual(result["coverage"]["percentage"], 50.0)
        self.assertEqual(result["coverage"]["feasible_obligations"], 1)

    def test_second_round_failure_preserves_first_real_execution_as_partial(self):
        client = _RoundClient([{
            "id": "one", "class_name": "boundary", "precondition": "1",
            "call": "int result = add(0, 0);",
            "oracles": [{"obligation_id": "add:post:1", "expression": "result == 0"}],
        }])
        with tempfile.TemporaryDirectory() as directory:
            result = SpecTester(client=client, out_dir=Path(directory), max_rounds=2).run(_context(), {}, _two_obligation_contract())
        self.assertEqual(result["status"], "partial")
        self.assertEqual(len(result["tests"]), 1)
        self.assertEqual(result["execution"]["records"][0]["kind"], "start")
        self.assertIsNone(result["coverage"]["percentage"])
        self.assertEqual(result["coverage"]["measured_percentage"], 50.0)
        self.assertEqual(result["findings"], [])

    def test_oracle_applicability_is_snapshotted_before_call(self):
        context = dict(_context())
        context["source"] = "int state = 1; int add(int a, int b) { state = 0; return a + b; }"
        client = _Client([{
            "id": "state-transition", "class_name": "state", "precondition": "1",
            "call": "int result = add(0, 0);",
            "oracles": [{"obligation_id": "add:post:1", "applicability": "state == 1", "expression": "state == 0"}],
        }])
        with tempfile.TemporaryDirectory() as directory:
            result = SpecTester(client=client, out_dir=Path(directory), max_rounds=1).run(context, {}, _contract())
        self.assertEqual(result["execution"]["status"], "passed")
        self.assertEqual(result["coverage"]["executed_oracles"], 1)

    def test_each_generated_test_runs_in_an_isolated_process(self):
        client = _Client([
            {"id": "first", "class_name": "state", "precondition": "1",
             "call": "int result = add(0, 0);",
             "oracles": [{"obligation_id": "add:post:1", "expression": "result == 1"}]},
            {"id": "second", "class_name": "state", "precondition": "1",
             "call": "int result = add(0, 0);",
             "oracles": [{"obligation_id": "add:post:1", "expression": "result == 1"}]},
        ])
        with tempfile.TemporaryDirectory() as directory:
            result = SpecTester(client=client, out_dir=Path(directory), max_rounds=1).run(_stateful_context(), {}, _contract())
        self.assertEqual(result["execution"]["status"], "passed")
        self.assertEqual(result["coverage"]["executed_oracles"], 2)

    def test_call_for_another_function_is_rejected(self):
        client = _Client([{
            "id": "wrong-target", "class_name": "invalid", "precondition": "1",
            "call": "int result = subtract(0, 0);",
            "oracles": [{"obligation_id": "add:post:1", "expression": "result == 0"}],
        }])
        with tempfile.TemporaryDirectory() as directory:
            result = SpecTester(client=client, out_dir=Path(directory), max_rounds=1).run(_context(), {}, _contract())
        self.assertEqual(result["status"], "generation_error")
        self.assertIn("does not invoke target", result["errors"][0]["error"])


if __name__ == "__main__":
    unittest.main()
