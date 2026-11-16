import unittest

from Carina_A.arifact.agent.Agent1_IntenGen.agent import IntentAgent


class CaptureClient:
    def __init__(self):
        self.payload = None
        self.system = None
        self.schema = None

    def complete_json(self, stage, function_id, system, payload, validator, schema):
        self.system = system
        self.payload = payload
        self.schema = schema
        return {
            "function_id": function_id,
            "function_name": "f",
            "purpose": "Returns the input value.",
            "inputs": [{"name": "x", "type": "int", "role": "input", "source_evidence_ids": ["SRC-L1"]}],
            "outputs": [{"name": "return", "type": "int", "role": "result", "source_evidence_ids": ["SRC-L2"]}],
            "state_effects": [],
            "assumptions": [],
            "uncertainties": [],
            "interface": {
                "parameters": [], "return": "int", "globals_read": [],
                "globals_written": [], "declarations": "", "typedefs": "",
                "macros": "", "callers": [], "callees": [],
                "dependency_files": [], "include_files": [],
                "resolved_dependency_headers": [], "dependency_resolution": {},
            },
            "implementation_observations": {
                "status": "insufficient", "summary": "", "variable_roles": [],
                "behaviors": [], "candidate_invariants": [], "source_evidence": [],
            },
        }


class ImplementationOnlyModeTests(unittest.TestCase):
    def test_agent1_uses_implementation_protocol(self):
        client = CaptureClient()
        result = IntentAgent(client).run({
            "function_id": "m__f", "function_name": "f", "signature": "int f(void)",
            "body": "return 0;", "source_lines": [],
        }, "SECRET REQUIREMENT TEXT")
        self.assertEqual(client.payload["analysis_mode"], "implementation_only")
        self.assertNotIn("requirements", client.payload)
        self.assertNotIn("SECRET REQUIREMENT TEXT", client.system)
        self.assertNotIn("requirement_refs", result)
        self.assertNotIn("requirement_evidence", result)
        self.assertNotIn("requirement_refs", client.schema["required"])
        self.assertNotIn("requirement_evidence", client.schema["required"])


if __name__ == "__main__":
    unittest.main()
