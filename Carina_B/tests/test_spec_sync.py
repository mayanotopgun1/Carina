"""Manual Verus edits synchronize local JSON without requesting model output."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.config import RunConfig, config_scope
from Carina_B.carina_b.dataset import load_sample
from Carina_B.carina_b.inventory import SourceError
from Carina_B.carina_b.pipeline import run_stage
from Carina_B.carina_b.spec_sync import extract_specification
from Carina_B.carina_b.storage import read_json
from Carina_B.carina_b.storage import write_json
from Carina_B.tests.test_pipeline import RecordedClient, recorded_verifier
from Carina_B.tests.test_req_trans import RecordedClient as TranslationClient


def group(name='solve'):
    return {'name': name, 'spec': 'pub open spec fn bound(x: int) -> bool { x <= 10 }',
            'contract': 'requires x <= 10, ensures result == x + 1,', 'attributes': [],
            'concept_mapping': [{'concept': name + ' 的输入', 'spec_symbols': ['bound.x']}]}


def source(name='solve', limit=5, contract=None):
    contract = contract or 'requires x <= ' + str(limit) + ', ensures result == x + 1,'
    return '''#[verifier::nonlinear]
fn ''' + name + '''(x: i32) -> (result: i32)
''' + contract + '''
{
    // A fake requires { } inside the implementation is not a contract.
    let text = "ensures false, mod _carina_spec_fake { }";
    proof { assert(x <= ''' + str(limit) + '''); }
    x + 1
}
mod _carina_spec_''' + name + ''' {
use super::*;
pub open spec fn bound(x: int) -> bool { x <= ''' + str(limit) + ''' }
}
'''


class SpecSyncParserTests(unittest.TestCase):
    def test_extracts_current_contract_math_signature_and_attributes_preserving_mapping(self):
        previous = {'functions': [group()]}
        before = copy.deepcopy(previous)
        extracted = extract_specification('use vstd::prelude::*; verus! {\n' + source() + '\n}', previous)
        actual = extracted['functions'][0]
        self.assertEqual(actual['signature'], 'fn solve(x: i32) -> (result: i32)')
        self.assertEqual(actual['attributes'], ['#[verifier::nonlinear]'])
        self.assertIn('requires x <= 5', actual['contract'])
        self.assertIn('x <= 5', actual['spec'])
        self.assertNotIn('use super::*', actual['spec'])
        self.assertNotIn('let text', actual['contract'])
        self.assertNotIn('proof {', actual['contract'])
        self.assertEqual(actual['concept_mapping'], before['functions'][0]['concept_mapping'])
        self.assertEqual(previous, before)

    def test_quantified_and_conditional_contract_blocks_are_distinct_from_body(self):
        contract = ('requires forall|i: int| { i >= 0 ==> i + 1 > 0 },\n'
                    'ensures if x >= 0 { result == x + 1 } else { result == 0 },')
        extracted = extract_specification('verus! {\n' + source(contract=contract) + '\n}',
                                          {'functions': [group()]})
        self.assertEqual(extracted['functions'][0]['contract'], contract)
        self.assertNotIn('let text', extracted['functions'][0]['signature'])

    def test_each_function_reads_its_own_module_and_saved_mapping(self):
        previous = {'functions': [group('alpha'), group('beta')]}
        extracted = extract_specification('verus! {\n' + source('alpha', 3) + source('beta', 7) + '\n}',
                                          previous)
        for original, actual, limit in zip(previous['functions'], extracted['functions'], (3, 7)):
            self.assertIn('x <= ' + str(limit), actual['spec'])
            self.assertEqual(actual['concept_mapping'], original['concept_mapping'])
        self.assertIsNot(extracted['functions'][0]['concept_mapping'], previous['functions'][0]['concept_mapping'])

    def test_truncated_or_missing_module_is_rejected_without_mutating_metadata(self):
        previous = {'functions': [group()]}
        before = copy.deepcopy(previous)
        for broken in ('verus! {\n' + source(),
                       'verus! { fn solve(x: i32) -> (result: i32) ensures result == x, { x } }'):
            with self.subTest(broken=broken), self.assertRaises(SourceError):
                extract_specification(broken, previous)
        self.assertEqual(previous, before)


class SpecSyncPipelineTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        configuration = config_scope(RunConfig(repair_iterations=0, cheat=False,
                                               req_round2_enabled=False))
        configuration.__enter__()
        self.addCleanup(configuration.__exit__, None, None, None)
        dataset = self.root / 'sample.json'
        dataset.write_text(json.dumps({'sample_id': 'manual-sync-fixture',
                                       'description': 'Return x + 1 for 0 <= x < 10.',
                                       'code': 'fn solve(x: i32) -> i32 { x + 1 }\nfn main() {}',
                                       'correctness': False}), encoding='utf-8')
        self.sample = load_sample(dataset)
        self.sample.function = 'solve'
        self.run = self.root / 'run1'
        self.client = RecordedClient()
        # These tests exercise preservation/synchronization of a live helper.
        # Reachability cleanup of unused helpers has its own integration suite.
        self.client.specs['solve'] = {
            'spec': 'pub open spec fn successor(x: int) -> int { x + 1 }',
            'contract': ('requires 0 <= x < 10, ensures result == x + 1 && '
                         'result as int == _carina_spec_solve::successor(x as int),'),
            'attributes': [],
        }
        run_stage('agent1', self.sample, self.run, self.client)
        run_stage('agent2', self.sample, self.run, self.client)
        self.client.calls.clear()

    def verify(self, status='unproved'):
        with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                   side_effect=recorded_verifier({'status': status})) as verifier:
            result = run_stage('verify', self.sample, self.run, self.client)
        verifier.assert_called_once()
        return result

    def test_verify_syncs_both_rounds_and_translation_reads_the_edited_math_and_signature(self):
        first = self.run / 'agent2/spec_round1.json'
        second = self.run / 'agent2/spec_round2.json'
        original1, original2 = first.read_bytes(), second.read_bytes()
        source_path = self.run / 'agent2/verification.rs'
        original_source = source_path.read_bytes()
        original_program = (self.run / '.debug/program.rs').read_bytes()
        edited = source_path.read_text(encoding='utf-8').replace(
            'requires 0 <= x < 10,', 'requires 0 <= x < 5,')
        edited = edited.replace('pub open spec fn successor(x: int) -> int { x + 1 }',
                                'pub open spec fn successor(x: int) -> int { x + 2 }')
        edited = edited.replace('-> (result: i32)', '-> (result: i64)')
        source_path.write_bytes(edited.encode('utf-8'))
        result = self.verify()
        self.assertTrue(result['input_modified'])
        self.assertEqual(source_path.read_bytes(), edited.encode('utf-8'))
        self.assertEqual((self.run / '.debug/program.rs').read_bytes(), original_program)
        current1, current2 = read_json(first), read_json(second)
        self.assertIn('x + 2', current1['spec'])
        self.assertIn('x + 2', current2['functions'][0]['spec'])
        self.assertIn('x < 5', current2['functions'][0]['contract'])
        self.assertEqual(current2['functions'][0]['concept_mapping'],
                         json.loads(original2)['functions'][0]['concept_mapping'])
        self.assertEqual(current1['concept_mapping'], json.loads(original1)['concept_mapping'])
        self.assertEqual((self.run / '.debug/spec_sync/generated_spec_round1.json').read_bytes(), original1)
        self.assertEqual((self.run / '.debug/spec_sync/generated_spec_round2.json').read_bytes(), original2)
        old = self.run / 'agent2/old'
        self.assertEqual((old / 'old_verification.rs').read_bytes(), original_source)
        self.assertEqual((old / 'old_spec_round1.json').read_bytes(), original1)
        self.assertEqual((old / 'old_spec_round2.json').read_bytes(), original2)
        self.assertEqual(self.client.calls, [])
        translation = TranslationClient()
        run_stage('agent4', self.sample, self.run, translation)
        translated = translation.calls[0]['payload']['functions'][0]
        self.assertIn('x + 2', translated['spec'])
        self.assertIn('x < 5', translated['contract'])
        self.assertIn('result: i64', translated['signature'])
        self.assertEqual(translated['concept_mapping'], current2['functions'][0]['concept_mapping'])
        snapshots = first.read_bytes(), second.read_bytes()
        self.verify()
        self.assertEqual((first.read_bytes(), second.read_bytes()), snapshots)
        self.assertEqual((self.run / '.debug/spec_sync/generated_spec_round2.json').read_bytes(), original2)

    def test_incomplete_source_preserves_both_jsons_and_still_reaches_verus(self):
        paths = [self.run / 'agent2/spec_round1.json', self.run / 'agent2/spec_round2.json']
        before = [path.read_bytes() for path in paths]
        source_path = self.run / 'agent2/verification.rs'
        original_source = source_path.read_bytes()
        edited = original_source.decode('utf-8').rsplit('}', 1)[0]
        source_path.write_bytes(edited.encode('utf-8'))
        result = self.verify('spec_error')
        self.assertEqual(result['status'], 'spec_error')
        self.assertEqual(result['spec_sync']['status'], 'unavailable')
        self.assertEqual([path.read_bytes() for path in paths], before)
        self.assertEqual(source_path.read_bytes(), edited.encode('utf-8'))
        self.assertEqual(self.client.calls, [])
        old = self.run / 'agent2/old'
        self.assertEqual((old / 'old_verification.rs').read_bytes(), original_source)
        self.assertEqual((old / 'old_spec_round1.json').read_bytes(), before[0])
        self.assertEqual((old / 'old_spec_round2.json').read_bytes(), before[1])

    def test_each_edit_keeps_the_previous_source_and_both_specs_as_one_visible_version(self):
        directory = self.run / 'agent2'
        source_path = directory / 'verification.rs'
        first_path = directory / 'spec_round1.json'
        second_path = directory / 'spec_round2.json'
        original = (source_path.read_bytes(), first_path.read_bytes(), second_path.read_bytes())
        edited1 = original[0].replace(b'requires 0 <= x < 10,', b'requires 0 <= x < 5,')
        edited1 = edited1.replace(b'pub open spec fn successor(x: int) -> int { x + 1 }',
                                  b'pub open spec fn successor(x: int) -> int { x + 2 }')
        source_path.write_bytes(edited1)
        self.verify()
        first_version = (source_path.read_bytes(), first_path.read_bytes(), second_path.read_bytes())
        edited2 = edited1.replace(b'requires 0 <= x < 5,', b'requires 0 <= x < 3,')
        edited2 = edited2.replace(b'pub open spec fn successor(x: int) -> int { x + 2 }',
                                  b'pub open spec fn successor(x: int) -> int { x + 3 }')
        source_path.write_bytes(edited2)
        self.verify()
        names = ('old_verification.rs', 'old_spec_round1.json', 'old_spec_round2.json')
        old = directory / 'old'
        self.assertEqual(tuple((old / name).read_bytes() for name in names), first_version)
        self.assertEqual(tuple((old / 'version1' / name).read_bytes() for name in names), original)
        self.assertEqual(source_path.read_bytes(), edited2)
        visible = {path.relative_to(old): path.read_bytes() for path in old.rglob('*') if path.is_file()}
        self.verify()
        self.assertEqual({path.relative_to(old): path.read_bytes()
                          for path in old.rglob('*') if path.is_file()}, visible)
        self.assertFalse((old / 'version2').exists())
        self.assertEqual(self.client.calls, [])

    def test_proof_only_change_is_backed_up_even_when_synchronized_specs_are_unchanged(self):
        directory = self.run / 'agent2'
        source_path = directory / 'verification.rs'
        initial = source_path.read_bytes()
        edited1 = initial.replace(b'{ x + 1 }', b'{ proof { assert(x < 10); } x + 1 }', 1)
        self.assertNotEqual(edited1, initial)
        source_path.write_bytes(edited1)
        self.verify()
        specifications = tuple((directory / name).read_bytes()
                               for name in ('spec_round1.json', 'spec_round2.json'))
        edited2 = edited1.replace(b'assert(x < 10)', b'assert(x <= 9)')
        source_path.write_bytes(edited2)
        result = self.verify()
        self.assertFalse(result['spec_sync']['changed'])
        old = directory / 'old'
        self.assertEqual((old / 'old_verification.rs').read_bytes(), edited1)
        self.assertEqual(tuple((old / name).read_bytes()
                              for name in ('old_spec_round1.json', 'old_spec_round2.json')),
                         specifications)
        self.assertEqual((old / 'version1/old_verification.rs').read_bytes(), initial)
        self.assertEqual(source_path.read_bytes(), edited2)

    def test_regenerating_agent2_backs_up_its_existing_source_and_specs_before_replacement(self):
        directory = self.run / 'agent2'
        paths = [directory / name for name in ('verification.rs', 'spec_round1.json', 'spec_round2.json')]
        original = tuple(path.read_bytes() for path in paths)
        self.client.specs['solve'] = {
            'spec': 'pub open spec fn successor(x: int) -> int { x + 1 }',
            'contract': 'requires 0 <= x < 5, ensures result == x + 1,',
            'attributes': [],
        }
        run_stage('agent2', self.sample, self.run, self.client)
        old = directory / 'old'
        names = ('old_verification.rs', 'old_spec_round1.json', 'old_spec_round2.json')
        self.assertEqual(tuple((old / name).read_bytes() for name in names), original)
        self.assertIn(b'x < 5', paths[0].read_bytes())
        self.assertNotEqual(paths[0].read_bytes(), original[0])

    def test_contract_only_edit_keeps_manual_provenance_on_repeated_verification(self):
        source_path = self.run / 'agent2/verification.rs'
        generated = source_path.read_bytes()
        edited = generated.replace(b'requires 0 <= x < 10,', b'requires 0 <= x < 5,')
        source_path.write_bytes(edited)
        for _ in range(2):
            result = self.verify()
            self.assertTrue(result['input_modified'])
            self.assertEqual(result['spec_sync']['status'], 'synchronized')
            self.assertEqual(source_path.read_bytes(), edited)
        self.assertEqual((self.run / '.debug/spec_sync/generated_verification.rs').read_bytes(), generated)
        source_path.write_bytes(generated)
        result = self.verify()
        self.assertFalse(result['input_modified'])
        self.assertIn('x < 10', read_json(self.run / 'agent2/spec_round2.json')['functions'][0]['contract'])

    def test_diverging_function_math_is_retained_in_each_round(self):
        from Carina_B.carina_b.spec_sync_state import synchronize_specification
        previous = {'functions': [group('alpha'), group('beta')]}
        spec_path = self.run / 'agent2/spec_round2.json'
        write_json(spec_path, previous)
        first_path = self.run / 'agent2/spec_round1.json'
        first = {'spec': previous['functions'][0]['spec'],
                 'concept_mapping': previous['functions'][0]['concept_mapping']}
        write_json(first_path, first)
        current = 'verus! {\n' + source('alpha', 3) + source('beta', 7) + '\n}'
        source_path = self.run / 'agent2/verification.rs'
        source_path.write_text(current, encoding='utf-8')
        updated, info = synchronize_specification(self.run, source_path, current, spec_path, previous)
        self.assertEqual(info['status'], 'synchronized')
        self.assertIn('x <= 3', updated['functions'][0]['spec'])
        self.assertIn('x <= 7', updated['functions'][1]['spec'])
        abstract = read_json(first_path)
        self.assertIn('mod _carina_spec_alpha', abstract['spec'])
        self.assertIn('mod _carina_spec_beta', abstract['spec'])
        self.assertIn('x <= 3', abstract['spec'])
        self.assertIn('x <= 7', abstract['spec'])
        self.assertEqual(abstract['concept_mapping'], first['concept_mapping'])
        self.assertEqual(read_json(spec_path), updated)


if __name__ == '__main__':
    unittest.main()
