import copy
import unittest

from Carina_B.arifact.agent.Agent1_ReqGen.agent import ReqAgent
from Carina_B.carina_b.llm import LLMError


class FakeClient:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def complete_json(self, stage, sample_id, prompt, payload, validator, schema):
        self.calls.append({"stage": stage, "sample_id": sample_id, "prompt": prompt, "payload": copy.deepcopy(payload)})
        result = self.results.pop(0)
        validator(result)
        return result


class ReqAgentTests(unittest.TestCase):
    def setUp(self):
        self.sample = {
            "sample_id": "s123456789",
            "description": "Read two integers in [0, 10], then print their sum.",
            "code": "fn sum(a: i32, b: i32) -> i32 { a - b }\nfn main() {}",
            "correctness": False,
            "status": "Wrong Answer",
        }

    def function(self, name, signature, mapping=()):
        return {"name": name, "signature": signature,
                "description": f"Function {name} and its interface.",
                "variable_mapping": list(mapping)}

    def test_round1_is_description_only_and_round2_cannot_see_evaluation_labels(self):
        first = {"requirement": "1. Read two integers in [0, 10].\n2. Print their sum."}
        second = {
            "functions": [
                self.function("sum", "fn sum(a: i32, b: i32) -> i32", [
                    {"concept": "two input integers", "binding": "sum parameters a and b"}]),
                self.function("main", "fn main()"),
            ],
        }
        client = FakeClient([first, second])
        result = ReqAgent(client).run(self.sample)
        self.assertEqual(result["requirement"], first["requirement"])
        self.assertEqual(result["original_requirement"], self.sample["description"])
        self.assertEqual(result["sample_id"], self.sample["sample_id"])
        self.assertEqual(result["functions"], second["functions"])
        self.assertEqual(set(result), {"sample_id", "original_requirement", "requirement", "functions"})
        self.assertEqual(set(client.calls[0]["payload"]), {"description"})
        self.assertEqual(set(client.calls[1]["payload"]), {"description", "code", "round1"})
        for call in client.calls:
            self.assertNotIn("sample_id", call["payload"])
            self.assertNotIn(self.sample["sample_id"], str(call["payload"]))
            self.assertNotIn("correctness", call["payload"])
            self.assertNotIn("status", call["payload"])
            self.assertNotIn("Wrong Answer", str(call["payload"]))
        self.assertEqual(client.calls[1]["payload"]["round1"]["requirement"], first["requirement"])

    def test_round2_assembles_existing_fields_without_model_echo(self):
        first = {"sample_id": self.sample["sample_id"],
                 "requirement": "1. Read two integers.\n2. Print their sum."}
        original = copy.deepcopy(first)
        functions = [self.function("sum", "fn sum(a: i32, b: i32) -> i32")]
        client = FakeClient([{"functions": functions}])
        result = ReqAgent(client).round2(self.sample, first)
        self.assertEqual(result, {**original, "original_requirement": self.sample["description"],
                                  "functions": functions})
        self.assertEqual(first, original)

    def test_round2_model_fields_cannot_override_locally_owned_values(self):
        first = {"sample_id": self.sample["sample_id"],
                 "original_requirement": "Forged original requirement in a prior result.",
                 "requirement": "1. Read two integers.\n2. Print their sum."}
        original = copy.deepcopy(first)
        functions = [self.function("sum", "fn sum(a: i32, b: i32) -> i32")]
        # This test double bypasses the client's schema validation so that the
        # local assembler is checked independently of format rejection.
        client = FakeClient([{"sample_id": "forged-sample", "requirement": "Print the difference.",
                              "original_requirement": "Forged original requirement from the model.",
                              "functions": functions}])
        result = ReqAgent(client).round2(self.sample, first)
        self.assertEqual(result, {**original, "original_requirement": self.sample["description"],
                                  "functions": functions})
        self.assertEqual(first, original)

    def test_both_rounds_preserve_original_description_verbatim(self):
        description = " \n原始题目：读取两个整数。\r\n\n输出它们的和。  \n"
        sample = {**self.sample, "description": description}
        functions = [self.function("sum", "fn sum(a: i32, b: i32) -> i32")]
        client = FakeClient([
            {"requirement": "1. Read two integers.\n2. Print their sum.",
             "original_requirement": "Model-supplied replacement."},
            {"functions": functions},
        ])
        agent = ReqAgent(client)
        first = agent.round1(sample)
        self.assertEqual(first["original_requirement"], description)
        self.assertEqual(set(first), {"sample_id", "original_requirement", "requirement"})
        result = agent.round2(sample, first)
        self.assertEqual(result["original_requirement"], description)
        self.assertEqual(result["requirement"], first["requirement"])
        self.assertEqual(client.calls[0]["payload"], {"description": description})
        self.assertEqual(client.calls[1]["payload"]["round1"], {"requirement": first["requirement"]})

    def test_round2_rejects_checkpoint_for_another_submission(self):
        client = FakeClient([])
        with self.assertRaises(LLMError):
            ReqAgent(client).round2(self.sample, {"sample_id": "other", "requirement": "A requirement"})
        self.assertEqual(client.calls, [])

    def test_round2_does_not_invent_a_function_interface(self):
        client = FakeClient([{
            "functions": [self.function("missing", "fn missing() -> i32")],
        }])
        with self.assertRaisesRegex(ValueError, "does not occur"):
            ReqAgent(client).round2(self.sample, {"sample_id": self.sample["sample_id"], "requirement": self.sample["description"]})

    def test_round2_keeps_same_named_locals_under_their_functions(self):
        sample = {**self.sample, "code": "fn first() { let x = 1; }\nfn second() { let x = 2; }"}
        functions = [
            self.function("first", "fn first()", [{"concept": "first value", "binding": "first local x"}]),
            self.function("second", "fn second()", [{"concept": "second value", "binding": "second local x"}]),
        ]
        client = FakeClient([{"functions": functions}])
        result = ReqAgent(client).round2(sample, {"sample_id": sample["sample_id"], "requirement": sample["description"]})
        self.assertEqual(result["functions"], functions)
        self.assertEqual(result["functions"][0]["variable_mapping"][0]["binding"], "first local x")
        self.assertEqual(result["functions"][1]["variable_mapping"][0]["binding"], "second local x")

    def test_round2_rejects_duplicate_function_groups(self):
        function = self.function("sum", "fn sum(a: i32, b: i32) -> i32")
        client = FakeClient([{"functions": [function, function]}])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            ReqAgent(client).round2(self.sample, {"sample_id": self.sample["sample_id"], "requirement": self.sample["description"]})


if __name__ == "__main__":
    unittest.main()
