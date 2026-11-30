"""Custom-case CLI integration using temporary data and recorded model output."""
import contextlib
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.cli import main
from Carina_B.carina_b.config import RunConfig
from Carina_B.carina_b.storage import read_json, write_json
from Carina_B.tests.test_pipeline import RecordedClient


class CustomCaseCLITests(unittest.TestCase):
    source = 'fn solve(x: i32) -> i32 { x + 1 }\n'
    description = 'For an integer x in [0, 10), return its successor.\n'

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runs = self.root / 'runs'
        self.cases = self.root / 'myCase'
        self.lists = self.root / 'case_lists'
        self.lists.mkdir()
        self.case1 = self.make_case('myCase1', 'incorrect')
        self.case2 = self.make_case('myCase2', 'correct')
        self.dataset = self.root / 'records.jsonl'
        self.dataset.write_text(''.join(json.dumps({
            'sample_id': 'dataset-' + str(row),
            'description': self.description,
            'code': self.source + 'fn main() {}\n',
            'correctness': True,
        }) + '\n' for row in range(3)), encoding='utf-8')
        write_json(self.lists / 'list1.json', {
            'name': 'list1', 'dataset': str(self.dataset),
            'cases': [{'row': row, 'sample_id': 'dataset-' + str(row),
                       'function': 'solve'} for row in (2, 0)],
        })
        self.client = RecordedClient()
        self.client.requirement = '1. Input is an integer in [0, 10).\n2. Return its successor.'
        self.client.functions = [self.function('solve')]
        self.verifications = []
        for patcher in (
            patch('Carina_B.carina_b.storage.RUNS_ROOT', self.runs),
            patch('Carina_B.carina_b.dataset.CUSTOM_CASES_ROOT', self.cases, create=True),
            patch('Carina_B.carina_b.dataset.DEFAULT_DATASET', self.dataset),
            patch('Carina_B.carina_b.selection.DEFAULT_DATASET', self.dataset),
            patch('Carina_B.carina_b.case_lists.LISTS_ROOT', self.lists),
            patch('Carina_B.carina_b.pipeline.create_client', return_value=self.client),
            patch('Carina_B.carina_b.cli.load_config', return_value=RunConfig(repair_iterations=0)),
            patch('Carina_B.carina_b.cli.discover_verus', return_value=['recorded-verus']),
            patch('Carina_B.carina_b.verifier.discover_verus', return_value=['recorded-verus']),
            patch('Carina_B.carina_b.verifier.RustVerifier.verify', autospec=True,
                  side_effect=self.record_verification),
            patch('Carina_B.carina_b.cli.logging.basicConfig'),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def function(name):
        return {'name': name, 'signature': 'fn ' + name + '(x: i32) -> i32',
                'description': 'Compute the requested integer result.', 'variable_mapping': []}

    def make_case(self, name, label):
        path = self.cases / name
        path.mkdir(parents=True)
        (path / 'req.txt').write_text(self.description, encoding='utf-8')
        (path / '1.rs').write_text(self.source, encoding='utf-8')
        (path / 'correctness.txt').write_text(label, encoding='utf-8')
        return path

    def record_verification(self, verifier, source, directory):
        self.verifications.append({'crate_type': verifier.crate_type,
                                   'source': source.read_text(encoding='utf-8'),
                                   'path': source})
        log = directory / 'verification.log'
        log.write_text('Synthetic fixture only: no Verus process executed.\n', encoding='utf-8')
        result = {'status': 'proved', 'unit': str(source), 'log': str(log),
                  'reason': 'Synthetic recorded proof outcome for CLI orchestration.',
                  'counts': {'verified': 1, 'errors': 0},
                  'proof_scope': 'submitted_verus_unit', 'program_proved': False}
        write_json(directory / 'verification.json', result)
        return result

    def invoke(self, stage, *arguments, expected=0):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = main([stage, *arguments])
            except SystemExit as exc:
                code = exc.code
        acceptable = expected if isinstance(expected, tuple) else (expected,)
        self.assertIn(code, acceptable, stdout.getvalue() + stderr.getvalue())
        return stdout.getvalue(), stderr.getvalue()

    def state(self):
        return read_json(self.runs / '.current_case.json')

    def run_names(self):
        return sorted(path.name for path in self.runs.glob('run*') if path.is_dir())

    def test_named_case_runs_each_stage_and_remains_current_for_new_agent1(self):
        with patch('Carina_B.carina_b.selection.random.randrange') as random:
            stdout, _ = self.invoke('agent1', '--new-run', '--case', 'mycase1')
            random.assert_not_called()
        self.assertIn('myCase1', stdout)
        self.assertEqual(self.state()['_active_input'], str(self.case1.resolve()))
        self.invoke('agent2')
        self.invoke('verify')
        self.assertEqual(self.run_names(), ['run1'])
        run = self.runs / 'run1'
        self.assertEqual((run / '.debug/program.rs').read_text(), self.source)
        self.assertEqual(read_json(run / 'agent1/req.json')['correctness'], False)
        self.assertEqual(read_json(run / 'result.json')['sample_id'], 'myCase1')
        self.assertEqual(self.verifications[0]['crate_type'], 'lib')
        for stage, payload in self.client.calls:
            self.assertNotIn('correctness', json.dumps(payload))
            self.assertNotIn('incorrect', json.dumps(payload))
            self.assertNotIn('sample_id', payload)
        self.invoke('agent1')
        self.assertEqual(self.run_names(), ['run1', 'run2'])
        self.assertEqual(read_json(self.runs / 'run2/result.json')['sample_id'], 'myCase1')
        self.assertEqual([stage for stage, _ in self.client.calls].count('agent1-req-round1'), 2)

    def test_analyze_case_preserves_the_complete_library_with_helper_functions(self):
        source = ('fn helper(x: i32) -> i32 { x + 1 }\n'
                  'fn solve(x: i32) -> i32 { helper(x) }\n')
        (self.case2 / '1.rs').write_text(source, encoding='utf-8')
        self.client.functions = [self.function('helper'), self.function('solve')]
        self.invoke('analyze', '--new-run', '--case', 'myCase2')
        run = self.runs / 'run1'
        self.assertEqual(self.verifications[0]['crate_type'], 'lib')
        self.assertEqual((run / '.debug/program.rs').read_text(), source)
        self.assertIn('fn helper', self.verifications[0]['source'])
        self.assertIn('helper(x)', self.verifications[0]['source'])
        self.assertIsNone(read_json(run / '.debug/state.json')['identity'].get('function'))
        self.assertEqual([item['name'] for item in read_json(run / 'agent2/spec_round2.json')['functions']],
                         ['helper', 'solve'])

    def test_case_with_main_uses_program_verification_instead_of_library_mode(self):
        source = self.source + 'fn main() {}\n'
        (self.case1 / '1.rs').write_text(source, encoding='utf-8')
        self.client.functions = [self.function('solve'),
                                 {'name': 'main', 'signature': 'fn main()',
                                  'description': 'Entry function.', 'variable_mapping': []}]
        self.invoke('analyze', '--case', 'myCase1')
        self.assertIsNone(self.verifications[0]['crate_type'])
        self.assertIn('fn main()', self.verifications[0]['source'])

    def test_directory_input_is_supported_and_subsequent_stages_need_no_input_argument(self):
        self.invoke('agent1', '--input', str(self.case2))
        self.invoke('agent2')
        self.assertEqual(read_json(self.runs / 'run1/agent1/req.json')['sample_id'], 'myCase2')
        self.assertEqual(self.state()['_active_input'], str(self.case2.resolve()))

    def test_list_progress_survives_switching_to_custom_case_and_back(self):
        self.invoke('agent1', '--new-run', 'list1')
        dataset_key = str(self.dataset.resolve())
        first_progress = copy.deepcopy(self.state()[dataset_key]['case_lists'])
        self.invoke('agent1', '--new-run', '--case', 'myCase1')
        self.assertEqual(self.state()[dataset_key]['case_lists'], first_progress)
        self.invoke('agent1')
        self.assertEqual(read_json(self.runs / 'run3/result.json')['sample_id'], 'myCase1')
        self.invoke('agent1', '--new-run', 'list1')
        self.assertEqual(read_json(self.runs / 'run4/result.json')['sample_id'], 'dataset-0')
        self.assertEqual(self.state()[dataset_key]['case_lists']['list1']['next_index'], 2)
        self.invoke('agent1')
        self.assertEqual(read_json(self.runs / 'run5/result.json')['sample_id'], 'dataset-0')

    def test_unnamed_switch_and_explicit_row_return_to_default_dataset(self):
        self.invoke('agent1', '--case', 'myCase1')
        with patch('Carina_B.carina_b.selection.random.randrange', return_value=0) as random:
            self.invoke('agent1', '--new-run')
        random.assert_called_once_with(2)
        self.assertNotEqual(read_json(self.runs / 'run2/result.json')['sample_id'], 'myCase1')
        self.invoke('agent1', '--case', 'myCase2')
        self.invoke('agent1', '--row', '2')
        self.assertEqual(read_json(self.runs / 'run4/result.json')['sample_id'], 'dataset-2')

    def test_explicit_run_recovers_its_custom_input_without_overwriting_the_current_run(self):
        self.invoke('agent1', '--case', 'myCase1')
        self.invoke('agent1', '--case', 'myCase2')
        self.invoke('agent2', '--run', str(self.runs / 'run1'))
        self.assertTrue((self.runs / 'run1/agent2/verification.rs').is_file())
        self.assertFalse((self.runs / 'run2/agent2/verification.rs').exists())
        self.assertEqual(self.state()['_active_input'], str(self.case1.resolve()))
        before = (self.runs / '.current_case.json').read_bytes()
        self.invoke('agent2', '--run', str(self.runs / 'run1'), '--case', 'myCase2', expected=(1, 2))
        self.assertEqual((self.runs / '.current_case.json').read_bytes(), before)

    def test_invalid_case_or_conflicting_arguments_preserve_selection_and_runs(self):
        self.invoke('agent1', '--case', 'myCase1')
        before = (self.runs / '.current_case.json').read_bytes()
        calls = len(self.client.calls)
        variants = (
            ('--case', 'missing'),
            ('--case', 'myCase1', '--row', '0'),
            ('--case', 'myCase1', '--input', str(self.dataset)),
            ('--case', 'myCase1', '--new-run', 'list1'),
            ('--new-run', '--case', '../myCase1'),
        )
        for arguments in variants:
            with self.subTest(arguments=arguments):
                self.invoke('agent1', *arguments, expected=(1, 2))
                self.assertEqual((self.runs / '.current_case.json').read_bytes(), before)
                self.assertEqual(self.run_names(), ['run1'])
                self.assertEqual(len(self.client.calls), calls)


if __name__ == '__main__':
    unittest.main()
