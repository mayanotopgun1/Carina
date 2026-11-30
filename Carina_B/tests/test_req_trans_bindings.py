"""Back-translation preserves the actual symbol bindings and proof conditions."""
import copy
import tempfile
import unittest
from pathlib import Path

from Carina_B.arifact.agent.Agent4_ReqTrans.agent import ReqTransAgent
from Carina_B.carina_b.req_translation import translation_input
from Carina_B.carina_b.storage import read_json, write_json
from Carina_B.tests.test_req_trans import RecordedClient


class ReqTranslationBindingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.out = Path(temporary.name)
        self.path = self.out / 'agent2/spec_round2.json'
        self.code = 'fn solve(x: i32) -> i32 { x + 99 }\nfn other(y: i32) -> i32 { y }'
        self.group = {
            'name': 'solve',
            'spec': 'pub open spec fn successor(input: int) -> int { input + 1 }',
            'contract': 'requires x >= 0, ensures result as int == _carina_spec_solve::successor(x as int),',
            'attributes': [],
            'concept_mapping': [{'concept': '输入整数', 'spec_symbols': ['input_value']}],
            'binding': {'bindings': [{'symbol': 'input_value', 'expression': 'x as int'}],
                        'locations': [{'annotation': 0, 'site': 'solve.entry'}]},
            'annotations': [{'site': 'solve.entry', 'kind': 'proof', 'text': 'assert(x >= 0);'}],
        }

    def save(self, groups=None):
        value = {'functions': copy.deepcopy(groups or [self.group]),
                 'original_requirement': 'The original requirement must not leak.',
                 'correctness': False, 'sample_id': 'private-dataset-id'}
        write_json(self.path, value)
        return value

    def test_actual_binding_reaches_the_model_without_implementation_labels_or_proof_annotations(self):
        original = self.save()
        payload = translation_input(self.path, self.code, self.out)
        self.assertEqual(payload['functions'][0]['binding'], self.group['binding'])
        self.assertNotIn('annotations', payload['functions'][0])
        client = RecordedClient()
        ReqTransAgent(client).run(payload, 'local-trace-id')
        actual = client.calls[0]['payload']['functions'][0]
        self.assertEqual(actual['binding'], self.group['binding'])
        self.assertNotIn('annotations', actual)
        for hidden in ('x + 99', 'private-dataset-id', 'local-trace-id', 'correctness',
                       'The original requirement must not leak.', 'assert(x >= 0)'):
            self.assertNotIn(hidden, str(client.calls[0]['payload']))
        actual['binding']['bindings'][0]['expression'] = 'response-only-change'
        self.assertEqual(payload['functions'][0]['binding'], self.group['binding'])
        self.assertEqual(read_json(self.path), original)

    def test_annotation_only_function_is_excluded_from_contract_backtranslation(self):
        group = copy.deepcopy(self.group)
        group['contract'] = ''
        self.save([group])
        with self.assertRaises(ValueError):
            translation_input(self.path, self.code, self.out)

    def test_optional_scope_exclusion_record_is_preserved_without_hidden_source(self):
        self.group['binding']['excluded'] = [{
            'target': 'contract.ensures.1', 'reason': '此函数计算并返回整数，打印由调用者负责'}]
        original = self.save()
        payload = translation_input(self.path, self.code, self.out)
        client = RecordedClient()
        ReqTransAgent(client).run(payload, 'scope-review-fixture')
        actual = client.calls[0]['payload']['functions'][0]
        self.assertEqual(actual['binding'], self.group['binding'])
        self.assertEqual(actual['binding']['excluded'], self.group['binding']['excluded'])
        for hidden in ('x + 99', 'private-dataset-id', 'scope-review-fixture', 'correctness',
                       'The original requirement must not leak.'):
            self.assertNotIn(hidden, str(client.calls[0]['payload']))
        self.assertEqual(read_json(self.path), original)

    def test_sibling_saved_annotations_are_not_sent_to_backtranslation(self):
        other = {'name': 'other', 'spec': '', 'contract': 'ensures result == y,',
                 'attributes': [], 'annotations': [
                     {'site': 'other.entry', 'kind': 'proof', 'text': 'assert(false);'}]}
        self.save([self.group, other])
        active = [
            {'site': 'solve.entry', 'kind': 'proof', 'text': 'assert(x == x);'},
            {'site': 'other.entry', 'kind': 'proof', 'text': 'assert(y == y);'},
        ]
        write_json(self.path.parent / 'annotations.json', {'annotations': active})
        payload = translation_input(self.path, self.code, self.out)
        self.assertTrue(all('annotations' not in item for item in payload['functions']))
        self.assertNotIn('assert(', str(payload))


if __name__ == '__main__':
    unittest.main()
