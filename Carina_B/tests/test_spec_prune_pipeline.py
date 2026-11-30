"""Unused mathematics stays available throughout proof generation and repair."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.config import RunConfig, config_scope
from Carina_B.carina_b.dataset import load_sample
from Carina_B.carina_b.inventory import SourceError
from Carina_B.carina_b.pipeline import run_stage
from Carina_B.carina_b.spec_history_state import remember_specification_files
from Carina_B.carina_b.storage import read_json, write_json
from Carina_B.tests.test_pipeline import RecordedClient, recorded_verifier
from Carina_B.tests.test_cheat_repair import (
    RecordedVerifier, ScriptedClient,
)


DEFINITIONS = '''pub open spec fn successor(x: int) -> int { x + 1 }

pub open spec fn dead_helper(x: int) -> int { x * 2 }

pub open spec fn dead_output(x: int) -> int { dead_helper(x) }
'''


class SpecPrunePipelineTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        configuration = config_scope(RunConfig(repair_iterations=0, cheat=False,
                                               req_round2_enabled=False))
        configuration.__enter__()
        self.addCleanup(configuration.__exit__, None, None, None)
        dataset = self.root / 'sample.json'
        dataset.write_text(json.dumps({
            'sample_id': 'dead-spec-fixture',
            'description': 'For 0 <= x < 10, return x + 1.',
            'code': 'fn solve(x: i32) -> i32 { x + 1 }\nfn main() {}',
            'correctness': True,
        }), encoding='utf-8')
        self.sample = load_sample(dataset)
        self.sample.function = 'solve'
        self.run = self.root / 'run1'
        self.client = RecordedClient()
        self.client.specs = {'solve': {
            'spec': DEFINITIONS,
            'contract': ('requires 0 <= x < 10,\nensures result as int == '
                         '_carina_spec_solve::successor(x as int),'),
            'attributes': [],
        }}
        run_stage('agent1', self.sample, self.run, self.client)
        run_stage('agent2', self.sample, self.run, self.client)
        self.client.calls.clear()

    def verify(self, status='proved'):
        inputs = []
        recorded = recorded_verifier({'status': status})

        def verify_source(source, directory):
            inputs.append(Path(source).read_bytes())
            return recorded(source, directory)

        with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                   side_effect=verify_source) as verifier:
            result = run_stage('verify', self.sample, self.run, self.client)
        verifier.assert_called_once()
        return result, inputs[0]

    def test_verify_retains_unreferenced_definitions_and_their_concept_mapping(self):
        directory = self.run / 'agent2'
        first_path = directory / 'spec_round1.json'
        second_path = directory / 'spec_round2.json'
        # Retain declarations for active abstract slots while adding concepts
        # which may be useful to a future proof rather than today's contract.
        first, second = read_json(first_path), read_json(second_path)
        mapping = first['concept_mapping'] + [
            {'concept': '输入', 'spec_symbols': ['successor.x', 'dead_output.x']},
            {'concept': '返回值', 'spec_symbols': ['successor.result']},
            {'concept': '未使用的输出', 'spec_symbols': ['dead_output.result']},
        ]
        first['concept_mapping'] = mapping
        second['functions'][0]['concept_mapping'] = mapping
        write_json(first_path, first)
        write_json(second_path, second)
        remember_specification_files(self.run)
        before = tuple(path.read_bytes() for path in (
            directory / 'verification.rs', first_path, second_path))
        stale = self.run / 'agent4'
        stale.mkdir()
        write_json(stale / 'req.json', {'requirement': '1. Old translation.'})

        result, verified_input = self.verify()

        self.assertEqual(self.client.calls, [])
        self.assertFalse(result['input_modified'])
        self.assertIn(b'fn dead_helper', verified_input)
        self.assertIn(b'fn dead_output', verified_input)
        self.assertIn(b'fn successor', verified_input)
        self.assertEqual(verified_input.split(b'mod _carina_spec_')[0],
                         before[0].split(b'mod _carina_spec_')[0])
        self.assertEqual((directory / 'verification.rs').read_bytes(), verified_input)
        self.assertEqual(tuple(path.read_bytes() for path in (
            directory / 'verification.rs', first_path, second_path)), before)
        self.assertFalse((directory / 'old').exists())
        current1, current2 = read_json(first_path), read_json(second_path)
        self.assertEqual(current2['functions'][0]['contract'], second['functions'][0]['contract'])
        for current in (current1, current2['functions'][0]):
            self.assertIn('dead_helper', current['spec'])
            self.assertIn('dead_output', current['spec'])
            self.assertEqual(current['concept_mapping'], mapping)
        self.assertTrue((stale / 'req.json').is_file())
        self.assertNotIn('spec_cleanup', result)

    def test_repeated_verification_does_not_create_another_backup_or_call_model(self):
        first_result, first_input = self.verify()
        directory = self.run / 'agent2'
        old = directory / 'old'
        snapshot = {path.relative_to(old).as_posix(): path.read_bytes()
                    for path in old.rglob('*') if path.is_file()}
        first_specs = [(directory / name).read_bytes()
                       for name in ('spec_round1.json', 'spec_round2.json')]

        result, verified_input = self.verify()

        self.assertFalse(first_result['input_modified'])
        self.assertFalse(result['input_modified'])
        self.assertEqual(verified_input, first_input)
        self.assertEqual(snapshot, {path.relative_to(old).as_posix(): path.read_bytes()
                                    for path in old.rglob('*') if path.is_file()})
        self.assertEqual(first_specs, [(directory / name).read_bytes()
                                      for name in ('spec_round1.json', 'spec_round2.json')])
        self.assertEqual(self.client.calls, [])
        self.assertFalse(old.exists())

    def test_bodyless_spec_declaration_and_unused_wrapper_remain_available(self):
        additions = ('\npub open spec fn render(n: int, out: Seq<u8>) -> bool;\n'
                     'pub open spec fn unused_text(n: int, out: Seq<u8>) -> bool { render(n, out) }')
        self.client.specs['solve']['spec'] = DEFINITIONS + additions
        run_stage('agent2', self.sample, self.run, self.client)
        self.client.calls.clear()
        directory = self.run / 'agent2'
        before = (directory / 'verification.rs').read_bytes()

        result, submitted = self.verify()

        self.assertNotIn('spec_cleanup', result)
        self.assertFalse(result['input_modified'])
        self.assertIn(b'fn render', submitted)
        self.assertIn(b'fn unused_text', submitted)
        self.assertEqual(submitted, before)
        for spec in (read_json(directory / 'spec_round1.json'),
                     read_json(directory / 'spec_round2.json')['functions'][0]):
            self.assertIn('fn render', spec['spec'])
            self.assertIn('fn unused_text', spec['spec'])
            self.assertTrue(any(symbol.startswith(('render.', 'unused_text.'))
                                for item in spec['concept_mapping'] for symbol in item['spec_symbols']))
        self.assertEqual(self.client.calls, [])

    def test_manual_implementation_change_is_preserved_and_still_marked_modified(self):
        source_path = self.run / 'agent2/verification.rs'
        edited = source_path.read_text(encoding='utf-8').replace(
            '{ x + 1 }', '{ x + 2 }', 1)
        source_path.write_text(edited, encoding='utf-8')

        result, verified_input = self.verify('unproved')

        self.assertTrue(result['input_modified'])
        self.assertIn(b'{ x + 2 }', verified_input)
        self.assertIn(b'fn dead_helper', verified_input)
        self.assertEqual(verified_input, edited.encode('utf-8'))
        self.assertEqual(self.client.calls, [])

    def test_contract_with_no_math_references_still_keeps_all_definitions_and_mapping(self):
        directory = self.run / 'agent2'
        previous_mapping = read_json(directory / 'spec_round1.json')['concept_mapping']
        source_path = directory / 'verification.rs'
        edited = source_path.read_text(encoding='utf-8').replace(
            'ensures result as int == _carina_spec_solve::successor(x as int),',
            'ensures true,')
        source_path.write_text(edited, encoding='utf-8')

        result, verified_input = self.verify()

        self.assertTrue(result['input_modified'])
        self.assertIn(b'ensures true,', verified_input)
        self.assertIn(b'fn dead_helper', verified_input)
        self.assertIn(b'fn successor', verified_input)
        first = read_json(directory / 'spec_round1.json')
        second = read_json(directory / 'spec_round2.json')['functions'][0]
        for current in (first, second):
            self.assertIn('fn dead_helper', current['spec'])
            self.assertEqual(current['concept_mapping'], previous_mapping)
        self.assertEqual(self.client.calls, [])

    def test_missing_generated_baseline_stays_unknown_and_retains_helpers_on_repeated_verify(self):
        source_path = self.run / 'agent2/verification.rs'
        edited = '// User input without a reconstructable generator baseline.\n' + source_path.read_text(
            encoding='utf-8')
        source_path.write_text(edited, encoding='utf-8')
        baseline = self.run / '.debug/spec_sync/generated_verification.rs'
        self.assertFalse(baseline.exists())

        with patch('Carina_B.carina_b.verifier.compose_verus',
                   side_effect=SourceError('baseline unavailable')):
            first, cleaned = self.verify()
            second, repeated = self.verify()

        self.assertTrue(first['input_modified'])
        self.assertTrue(second['input_modified'])
        self.assertFalse(baseline.exists())
        self.assertEqual(repeated, cleaned)
        self.assertIn(b'fn dead_helper', cleaned)
        self.assertTrue(cleaned.startswith(b'// User input without'))
        self.assertEqual(self.client.calls, [])

    def test_failed_source_replacement_rolls_back_source_and_both_specs(self):
        from Carina_B.carina_b.spec_prune_state import prune_agent2_specifications
        directory = self.run / 'agent2'
        paths = [directory / name for name in
                 ('verification.rs', 'spec_round1.json', 'spec_round2.json')]
        before = [path.read_bytes() for path in paths]
        replace = Path.replace

        def replace_or_fail(path, target):
            if path.name == '.verification.prune.tmp':
                raise OSError('Synthetic source replacement failure')
            return replace(path, target)

        with patch.object(Path, 'replace', autospec=True, side_effect=replace_or_fail):
            with self.assertRaisesRegex(OSError, 'Synthetic source replacement failure'):
                prune_agent2_specifications(self.run, paths[2], read_json(paths[2]))

        self.assertEqual([path.read_bytes() for path in paths], before)
        old = directory / 'old'
        for name, content in zip(
                ('old_verification.rs', 'old_spec_round1.json', 'old_spec_round2.json'), before):
            self.assertEqual((old / name).read_bytes(), content)
        self.assertFalse((directory / '.verification.prune.tmp').exists())
        self.assertEqual(self.client.calls, [])

    def test_malformed_source_is_not_pruned_and_still_reaches_verifier(self):
        directory = self.run / 'agent2'
        source_path = directory / 'verification.rs'
        broken = source_path.read_bytes().rsplit(b'}', 1)[0]
        source_path.write_bytes(broken)
        before = [(directory / name).read_bytes()
                  for name in ('spec_round1.json', 'spec_round2.json')]

        result, verified_input = self.verify('spec_error')

        self.assertEqual(result['status'], 'spec_error')
        self.assertEqual(verified_input, broken)
        self.assertEqual(source_path.read_bytes(), broken)
        self.assertEqual(before, [(directory / name).read_bytes()
                                  for name in ('spec_round1.json', 'spec_round2.json')])
        self.assertEqual(self.client.calls, [])


class SpecPruneEX1Tests(unittest.TestCase):
    def test_ex1_retains_unused_math_for_following_proof_iterations(self):
        from Carina_B.tests.test_cheat_repair import CheatRepairTests
        fixture = CheatRepairTests()
        with tempfile.TemporaryDirectory() as tmp:
            out, spec, normal = fixture.prepare(Path(tmp))
            original = (out / 'agent2/verification.rs').read_bytes()
            decision = fixture.decision(2)
            decision['functions'][0]['spec'] += (
                '\npub open spec fn stale(x: int) -> int { x * 3 }')
            client = ScriptedClient([decision])
            verifier = RecordedVerifier(['proved'])

            result = fixture.run_engine(out, spec, normal, verifier, client,
                                        max_iterations=1)

            self.assertTrue(result['cheat']['applied'])
            self.assertEqual(result['status'], 'proved')
            self.assertEqual(len(verifier.calls), 1)
            verified_input = verifier.calls[0][1]
            self.assertIn(b'fn stale', verified_input)
            self.assertIn(b'fn goal', verified_input)
            self.assertIn(b'x + 2', verified_input)
            self.assertEqual((out / 'agent2/verification.rs').read_bytes(), original)
            saved_spec = read_json(out / 'agent3/EX1/spec.json')
            self.assertIn('fn stale', saved_spec['functions'][0]['spec'])
            self.assertIn('fn stale', read_json(
                out / 'agent3/EX1/round1/spec.json')['functions'][0]['spec'])
            self.assertFalse((out / 'agent3/EX1/round1/old').exists())


if __name__ == '__main__':
    unittest.main()
