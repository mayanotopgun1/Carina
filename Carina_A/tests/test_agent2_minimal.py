import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from Carina_A.agent_cli import _compose_agent2_unit, _read_dependency_unit
from Carina_A.arifact.agent.Agent2_SpecGen.agent import SpecAgent, _validate_spec
from Carina_A.carina_a.testing import _obligations


class CaptureClient:
    def __init__(self):
        self.payload = None
        self.schema = None

    def complete_json(self, stage, function_id, system, payload, validator, schema):
        self.payload = payload
        self.schema = schema
        value = {"acsl": "requires x >= 0; ensures \\result >= 0; assigns \\nothing;"}
        validator(value)
        return value


class MinimalAgent2Tests(unittest.TestCase):
    def test_agent2_sends_only_agent1_intent(self):
        client = CaptureClient()
        intent = {
            "function_id": "m__f",
            "function_name": "f",
            "intent": "将输入转换为非负结果。",
            "variable_mapping": [{"concept": "输入", "variable": "x"}],
        }
        result = SpecAgent(client).run(intent)
        self.assertEqual(result, {"acsl": "requires x >= 0; ensures \\result >= 0; assigns \\nothing;"})
        self.assertEqual(set(client.payload), {"intent", "variable_mapping"})
        self.assertNotIn("source", client.payload)
        self.assertNotIn("function", client.payload)
        self.assertEqual(client.schema["required"], ["acsl"])

    def test_local_obligation_inventory_reads_minimal_acsl(self):
        obligations = _obligations({
            "function_id": "m__f",
            "acsl": "requires x >= 0; ensures \\result >= 0; assigns \\nothing;",
        })
        self.assertEqual([item["kind"] for item in obligations], ["precondition", "postcondition", "frame"])
        self.assertEqual([item["id"] for item in obligations], ["m__f:precondition:1", "m__f:postcondition:2", "m__f:frame:3"])

    def test_result_mapping_rejects_local_variable_in_function_contract(self):
        mapping = [{"concept": "返回结果", "variable": "y"}]
        with self.assertRaises(ValueError):
            _validate_spec({"acsl": "requires \\true; assigns y; ensures x < t ==> y == 0;"}, mapping)

    def test_agent2_composes_plain_c_unit_and_reads_legacy_json_string(self):
        source = "typedef int T;\nstatic T f(int x) { return x; }\n"
        with TemporaryDirectory() as temp:
            path = Path(temp) / "dependency_unit.c"
            path.write_text(json.dumps(source), encoding="utf-8")
            plain = _read_dependency_unit(path)
            composed = _compose_agent2_unit(plain, "f", "ensures \\result == x;")
        self.assertEqual(plain, source)
        self.assertIn("/*@\nensures \\result == x;\n*/", composed)
        self.assertTrue(composed.index("ensures") < composed.index("static T f"))


if __name__ == "__main__":
    unittest.main()
