"""Complete abstract goals bind locally; fixed fixtures are not model results."""
import copy
import json
import tempfile
import unittest
from pathlib import Path

from Carina_B.carina_b.config import RunConfig, config_scope
from Carina_B.carina_b.dataset import load_sample
from Carina_B.carina_b.llm import LLMClient, LLMError
from Carina_B.carina_b.pipeline import run_stage
from Carina_B.carina_b.proof_annotations import strip_annotations
from Carina_B.carina_b.storage import read_json
from Carina_B.carina_b.verifier import compose_verus, discover_verus


def abstract_specification():
    return {
        'spec': ('pub open spec fn successor(x: int) -> int { x + 1 }\n'
                 'pub open spec fn future_helper(x: int) -> bool { x >= 0 }'),
        'contract': ('requires 0 <= {{input}} && {{input}} < 10,\n'
                     'ensures {{result}} == {{spec}}::successor({{input}}),'),
        'concept_mapping': [
            {'concept': '输入整数', 'spec_symbols': ['input']},
            {'concept': '返回整数', 'spec_symbols': ['result']}],
        'annotations': [{'kind': 'proof', 'text': 'assert({{input}} >= 0);',
                         'description': '函数入口满足需求给定的非负输入条件'}],
    }


class BindingClient:
    """Records exact protocol fixtures and invokes the real local validators."""
    model = 'fixed-binding-protocol-fixture'

    def __init__(self, first=None, unresolved=False, unresolved_site=False):
        self.first = first or abstract_specification()
        self.unresolved = unresolved
        self.unresolved_site = unresolved_site
        self.calls = []

    def complete_json(self, stage, function_id, prompt, payload, validator, schema):
        self.calls.append((stage, copy.deepcopy(payload)))
        if stage == 'agent1-req-round1':
            value = {'requirement': '1. 输入为零到九的整数。\n2. 返回输入加一的结果。'}
        elif stage == 'agent2-spec-round1':
            value = copy.deepcopy(self.first)
        elif stage == 'agent2-spec-round2':
            available = 'x:' in payload['target']['signature']
            value = {'bindings': [
                {'symbol': 'input', 'expression': 'x as int' if available else None},
                {'symbol': 'result', 'expression': 'result as int'
                 if available and not self.unresolved else None}],
                'locations': [{'annotation': 0, 'site': payload['target']['name'] + '.entry'
                               if available and not self.unresolved_site else None}]
                if self.first.get('annotations') else []}
        else:
            raise AssertionError('Unexpected model stage: ' + stage)
        LLMClient._schema_check(value, schema)
        validator(value)
        return copy.deepcopy(value)


class AbstractBindingPipelineTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.configuration = config_scope(RunConfig(req_round2_enabled=False,
                                                   repair_iterations=0, cheat=False))
        self.configuration.__enter__()
        self.addCleanup(self.configuration.__exit__, None, None, None)

    def prepare(self, code, first=None, unresolved=False, selected=True, unresolved_site=False):
        dataset = self.root / 'case.json'
        dataset.write_text(json.dumps({'sample_id': 'abstract-binding-fixture',
                                       'description': 'Return x + 1 for 0 <= x < 10.',
                                       'code': code, 'correctness': False}), encoding='utf-8')
        sample = load_sample(dataset)
        if selected:
            sample.function = 'solve'
        run = self.root / 'run1'
        client = BindingClient(first, unresolved, unresolved_site)
        run_stage('agent1', sample, run, client)
        run_stage('agent2', sample, run, client)
        return sample, run, client

    def test_round1_owns_every_target_and_second_response_only_maps_symbols_and_sites(self):
        sample, run, client = self.prepare('fn solve(x: i32) -> i32 { x + 1 }')
        first = read_json(run / 'agent2/spec_round1.json')
        final = read_json(run / 'agent2/spec_round2.json')
        group = final['functions'][0]
        self.assertEqual(first, abstract_specification())
        self.assertEqual(group['spec'], first['spec'])
        self.assertEqual(group['contract'],
                         'requires 0 <= (x as int) && (x as int) < 10,\n'
                         'ensures (result as int) == _carina_spec_solve::successor((x as int)),')
        self.assertEqual(set(group['binding']), {'bindings', 'locations'})
        self.assertTrue(final['binding_coverage']['complete'])
        text = (run / 'agent2/verification.rs').read_text()
        self.assertIn('assert((x as int) >= 0);', text)
        self.assertIn('fn future_helper', text)
        self.assertEqual(strip_annotations(text), compose_verus(sample.code, final))
        first_payload = next(value for stage, value in client.calls if stage == 'agent2-spec-round1')
        self.assertEqual(set(first_payload), {'requirement'})
        second_payload = next(value for stage, value in client.calls if stage == 'agent2-spec-round2')
        self.assertIn('1 | fn solve', second_payload['source'])
        self.assertEqual(second_payload['contract'], first['contract'])

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_actual_verus_proves_bound_goals_without_deleting_unused_definitions(self):
        sample, run, client = self.prepare('fn solve(x: i32) -> i32 { x + 1 }')
        original = (run / 'agent2/verification.rs').read_bytes()
        count = len(client.calls)
        result = run_stage('verify', sample, run, client)
        self.assertEqual(result['status'], 'proved')
        self.assertEqual(len(client.calls), count)
        self.assertFalse(result['input_modified'])
        self.assertEqual((run / 'agent2/verification.rs').read_bytes(), original)
        self.assertIn('fn future_helper', original.decode())

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_implementation_error_does_not_change_the_initial_contract(self):
        sample, run, client = self.prepare('fn solve(x: i32) -> i32 { x + 2 }')
        before = read_json(run / 'agent2/spec_round1.json')
        result = run_stage('verify', sample, run, client)
        self.assertEqual(result['status'], 'unproved')
        self.assertIn('postcondition not satisfied', (run / 'agent2/verification.log').read_text())
        self.assertEqual(read_json(run / 'agent2/spec_round1.json'), before)
        self.assertIn('{ x + 2 }', strip_annotations((run / 'agent2/verification.rs').read_text()))

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_unmapped_target_is_retained_and_cannot_be_reported_as_proved(self):
        sample, run, client = self.prepare('fn solve(x: i32) -> i32 { 0 }', unresolved=True)
        final = read_json(run / 'agent2/spec_round2.json')
        self.assertFalse(final['binding_coverage']['complete'])
        self.assertIn('contract.ensures.0', final['binding_coverage']['unbound'])
        group = final['functions'][0]
        self.assertEqual(group['unbound'][0]['template'],
                         '{{result}} == {{spec}}::successor({{input}})')
        self.assertIn('requires', group['contract'])
        result = run_stage('verify', sample, run, client)
        self.assertNotEqual(result['status'], 'proved')
        self.assertFalse(result['binding_coverage']['complete'])
        self.assertFalse(result.get('proven'))

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_shared_contract_can_bind_to_solve_without_being_rewritten_for_main(self):
        sample, run, client = self.prepare(
            'fn solve(x: i32) -> i32 { x + 1 }\nfn main() {}', selected=False)
        final = read_json(run / 'agent2/spec_round2.json')
        self.assertEqual(final['binding_coverage']['bound']['contract.requires.0'], ['solve'])
        self.assertEqual(final['binding_coverage']['bound']['contract.ensures.0'], ['solve'])
        self.assertTrue(final['binding_coverage']['complete'])
        self.assertEqual(final['functions'][1]['contract'], '')
        self.assertTrue(final['functions'][1]['unbound'])
        self.assertEqual(run_stage('verify', sample, run, client)['status'], 'proved')

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_unplaced_assertion_remains_pending_even_when_the_contract_proves(self):
        sample, run, client = self.prepare('fn solve(x: i32) -> i32 { x + 1 }',
                                           unresolved_site=True)
        final = read_json(run / 'agent2/spec_round2.json')
        self.assertEqual(final['binding_coverage']['unbound'], ['annotation:0'])
        pending = final['functions'][0]['unbound'][0]
        self.assertEqual(pending['template'], abstract_specification()['annotations'][0]['text'])
        result = run_stage('verify', sample, run, client)
        self.assertEqual(result['status'], 'partial')
        self.assertIsNone(result['proven'])
        self.assertGreater(result['counts']['verified'], 0)

    def test_nullable_mapping_schema_accepts_strings_and_null_but_rejects_other_types(self):
        schema = {'type': ['string', 'null']}
        for value in ('result as int', None):
            LLMClient._schema_check(value, schema)
        for value in (True, 4, {}, []):
            with self.subTest(value=value), self.assertRaises(LLMError):
                LLMClient._schema_check(value, schema)


if __name__ == '__main__':
    unittest.main()
