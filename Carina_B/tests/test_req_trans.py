"""Requirement back-translation uses contracts without source or label leakage."""
import copy
import unittest

from Carina_B.arifact.agent.Agent4_ReqTrans.agent import ReqTransAgent
from Carina_B.carina_b.llm import LLMError


class RecordedClient:
    model = 'req-translation-test-client'

    def __init__(self, response=None):
        self.response = response if response is not None else {
            'requirement': '1. 输入为零到九的整数。\n2. 返回输入与一的和。'}
        self.calls = []

    def complete_json(self, stage, sample_id, prompt, payload, validator, schema):
        self.calls.append({'stage': stage, 'sample_id': sample_id,
                           'prompt': prompt, 'payload': copy.deepcopy(payload), 'schema': schema})
        result = copy.deepcopy(self.response)
        validator(result)
        return result


def specification():
    return {'functions': [{
        'name': 'solve', 'signature': 'fn solve(x: i32) -> i32',
        'spec': 'pub open spec fn successor(x: int) -> int { x + 1 }',
        'contract': 'requires 0 <= x < 10, ensures result == _carina_spec_solve::successor(x as int),',
        'attributes': ['#[verifier::nonlinear]'],
        'concept_mapping': [{'concept': '输入整数', 'spec_symbols': ['successor.x']},
                            {'concept': '输入的后继', 'spec_symbols': ['successor.result']}],
        'code': 'fn solve(x: i32) -> i32 { x + 2 }',
    }], 'sample_id': 'private-input-id', 'original_requirement': 'The original requirement stays local.',
        'correctness': False, 'status': 'Wrong Answer'}


class ReqTransAgentTests(unittest.TestCase):
    def test_request_contains_only_specification_semantics_and_identity_is_local(self):
        given = specification()
        before = copy.deepcopy(given)
        client = RecordedClient()
        result = ReqTransAgent(client).run(given, 'local-sample-id')
        self.assertEqual(result, {'sample_id': 'local-sample-id', **client.response})
        self.assertEqual(given, before)
        call = client.calls[0]
        self.assertEqual(call['sample_id'], 'local-sample-id')
        self.assertEqual(call['payload'], {'functions': [{
            field: given['functions'][0][field]
            for field in ('name', 'signature', 'spec', 'contract', 'concept_mapping')}]})
        self.assertEqual(call['payload']['functions'][0]['concept_mapping'],
                         given['functions'][0]['concept_mapping'])
        self.assertEqual(call['schema']['required'], ['requirement'])
        self.assertFalse(call['schema']['additionalProperties'])
        for hidden in ('local-sample-id', 'private-input-id', 'Wrong Answer',
                       'The original requirement stays local.', 'x + 2', 'nonlinear'):
            self.assertNotIn(hidden, str(call['payload']))

    def test_multiple_function_contracts_are_kept_in_one_translation_request(self):
        given = specification()
        given['functions'].append({'name': 'double', 'signature': 'fn double(y: i32) -> i32',
                                   'spec': '', 'contract': 'ensures result == y * 2,',
                                   'concept_mapping': [{'concept': '两倍结果',
                                                        'spec_symbols': ['double.result']}]})
        given['functions'].append({'name': 'legacy', 'signature': 'fn legacy() -> i32',
                                   'spec': '', 'contract': 'ensures result == 0,'})
        client = RecordedClient()
        ReqTransAgent(client).run(given, 'local-sample-id')
        self.assertEqual(len(client.calls), 1)
        self.assertEqual([item['name'] for item in client.calls[0]['payload']['functions']],
                         ['solve', 'double', 'legacy'])
        for index in (0, 1):
            self.assertEqual(client.calls[0]['payload']['functions'][index]['concept_mapping'],
                             given['functions'][index]['concept_mapping'])
        self.assertNotIn('concept_mapping', client.calls[0]['payload']['functions'][2])

    def test_output_model_is_available_when_supplied(self):
        given = specification()
        given['output_model'] = 'pub open spec fn bytes(trace: Seq<u8>) -> Seq<u8> { trace }'
        client = RecordedClient()
        ReqTransAgent(client).run(given, 'local-sample-id')
        self.assertEqual(client.calls[0]['payload']['output_model'], given['output_model'])

    def test_invalid_generated_requirements_are_rejected(self):
        for requirement in ('', 'Return the input.', '2. 返回输入。', '1. 返回输入。\n3. 保留输出。'):
            with self.subTest(requirement=requirement), self.assertRaises(ValueError):
                ReqTransAgent(RecordedClient({'requirement': requirement})).run(
                    specification(), 'local-sample-id')

    def test_missing_function_contract_does_not_send_an_api_request(self):
        client = RecordedClient()
        given = specification()
        del given['functions'][0]['contract']
        with self.assertRaises(LLMError):
            ReqTransAgent(client).run(given, 'local-sample-id')
        self.assertEqual(client.calls, [])


if __name__ == '__main__':
    unittest.main()
