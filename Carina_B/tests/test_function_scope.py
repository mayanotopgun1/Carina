"""Function-scope engineering checks; fixtures are not CodeNet experiments."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.dataset import load_sample
from Carina_B.carina_b.inventory import SourceError, extract_function_source
from Carina_B.carina_b.pipeline import run_pipeline
from Carina_B.carina_b.selection import select_sample
from Carina_B.carina_b.storage import allocate_run, initialize_run, read_json
from Carina_B.carina_b.verifier import discover_verus
from Carina_B.tests.test_pipeline import RecordedClient


class FunctionScopeTests(unittest.TestCase):
    def setUp(self):
        from Carina_B.carina_b.config import RunConfig, config_scope
        configuration = config_scope(RunConfig(req_round2_enabled=True))
        configuration.__enter__()
        self.addCleanup(configuration.__exit__, None, None, None)

    def fixture(self, root, function=None):
        path = root / 'sample.json'
        code = ('// Original full program is retained for review.\n'
                'fn solve(x: i32) -> i32 {\n'
                '    x + 1\n'
                '}\n'
                'fn main() { println!("original output"); }\n')
        path.write_text(json.dumps({
            'description': 'For an integer x with 0 <= x < 10, return its successor.',
            'code': code,
            'correctness': True,
        }), encoding='utf-8')
        sample = load_sample(path)
        sample.function = function
        return sample, root / 'run1'

    def test_extract_keeps_the_exact_function_and_excludes_other_source(self):
        function = ('fn solve(x: i32) -> i32 {\n'
                    '    /* Preserve these braces: { } */\n'
                    '    let text = r#"fn hidden() { }"#;\n'
                    '    x + 1\n'
                    '}')
        source = 'fn other() {}\n' + function + '\nfn main() { println!("outside"); }\n'
        selected = extract_function_source(source, 'solve')
        self.assertEqual(selected.lstrip(), function)
        self.assertIn(selected, source)

    def test_extract_retains_declaration_modifiers_or_reports_explicit_rejection(self):
        for prefix in ('pub ', 'pub(crate) ', 'const ', 'unsafe ', '#[inline]\n', '#[cfg(any())]\n'):
            with self.subTest(prefix=prefix):
                declaration = prefix + 'fn solve(x: i32) -> i32 { x + 1 }'
                source = declaration + '\nfn main() {}'
                try:
                    selected = extract_function_source(source, 'solve')
                except SourceError as exc:
                    self.assertTrue(str(exc).strip())
                else:
                    self.assertEqual(selected, declaration)

    def test_extract_rejects_nested_module_method_and_ambiguous_targets(self):
        cases = (
            'fn main() { fn solve(x: i32) -> i32 { x + 1 } }',
            'mod hidden { fn solve(x: i32) -> i32 { x + 1 } }\nfn main() {}',
            'struct Value;\nimpl Value { fn solve(x: i32) -> i32 { x + 1 } }\nfn main() {}',
            'fn solve(x: i32) -> i32 { x + 1 }\nfn solve(x: i32) -> i32 { x - 1 }',
        )
        for code in cases:
            with self.subTest(code=code), self.assertRaises(SourceError):
                extract_function_source(code, 'solve')

    def test_extract_missing_function_reports_an_error(self):
        with self.assertRaises(SourceError):
            extract_function_source('fn main() {}', 'solve')

    def test_extract_preserves_slice_parameter_and_option_return(self):
        function = ('fn solve(xs: &[i64]) -> Option<i64> {\n'
                    '    if xs.is_empty() { None } else { Some(xs[0]) }\n'
                    '}')
        source = function + '\nfn main() {}'
        self.assertEqual(extract_function_source(source, 'solve'), function)

    def test_extract_accepts_nested_prelude_and_structural_types(self):
        interfaces = (
            'fn solve(xs: &mut [i64], default: i64) -> Option<i64>',
            'fn solve(xs: Vec<Option<i64>>, status: Result<i64, bool>) -> Result<Option<i64>, bool>',
            'fn solve(xs: &[i64; 4], pair: (i64, bool)) -> (Option<i64>, bool)',
            "fn solve(text: &'static str) -> String",
            'fn solve(value: Box<Option<i64>>) -> ()',
        )
        for signature in interfaces:
            with self.subTest(signature=signature):
                function = signature + ' { loop {} }'
                self.assertEqual(extract_function_source(function, 'solve'), function)

    def test_extract_still_rejects_types_and_constants_requiring_context(self):
        sources = (
            'fn solve(xs: &[Custom]) -> Option<i64> { None }',
            'fn solve(xs: &[i64; SIZE]) -> Option<i64> { None }',
            'fn solve(xs: Vec<Custom>) -> Option<i64> { None }',
            'fn solve(xs: std::collections::HashMap<i64, i64>) {}',
            'fn solve<T>(xs: &[T]) -> Option<T> { None }',
            'type Item = i64; fn solve(xs: &[Item]) -> Option<Item> { None }',
            'use std::option::Option; fn solve(xs: &[i64]) -> Option<i64> { None }',
            'fn helper(x: i64) -> i64 { x } fn solve(xs: &[i64]) -> Option<i64> { Some(helper(xs[0])) }',
        )
        for source in sources:
            with self.subTest(source=source), self.assertRaises(SourceError):
                extract_function_source(source, 'solve')

    def test_scope_changes_identity_while_preserving_original_agent_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, _ = self.fixture(Path(tmp))
            full_identity = sample.identity
            full_input = sample.agent_input()
            self.assertNotIn('function', full_identity)
            sample.function = 'solve'
            self.assertEqual(sample.identity['function'], 'solve')
            self.assertEqual({key: value for key, value in sample.identity.items() if key != 'function'},
                             full_identity)
            self.assertEqual(sample.agent_input(), full_input)

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_selected_function_is_actually_proved_while_original_main_is_retained(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp), function='solve')
            client = RecordedClient()
            result = run_pipeline(sample, run, client)
            verification = result['verification']
            self.assertEqual(verification['status'], 'proved',
                             (run / 'agent2/verification.log').read_text())
            self.assertEqual(verification['verification_outcome'], 'proved')
            self.assertEqual(verification['execution_status'], 'complete')
            self.assertEqual(verification['proof_scope'], 'selected_source_function')
            self.assertEqual(verification['target_function'], 'solve')
            self.assertEqual(verification['source_lines'], {'start': 2, 'end': 4})
            self.assertEqual(verification['contracted_functions'], ['solve'])
            self.assertFalse(verification['program_proved'])
            self.assertFalse(verification['whole_program_requirement_proved'])
            self.assertGreater(verification['counts']['verified'], 0)
            self.assertTrue(verification['command'])
            self.assertEqual((run / '.debug/program.rs').read_text(), sample.code)
            self.assertEqual(read_json(run / '.debug/input.json')['code'], sample.code)
            selected_source = (run / '.debug/target_function.rs').read_text()
            self.assertTrue(selected_source.endswith('fn solve(x: i32) -> i32 {\n    x + 1\n}'))
            self.assertIn(selected_source, sample.code)
            self.assertEqual([item['name'] for item in read_json(run / 'agent1/req.json')['functions']],
                             ['solve', 'main'])
            request = next(payload for stage, payload in client.calls if stage == 'agent1-req-round2')
            self.assertEqual(request['code'], sample.code)
            requirement_request = next(payload for stage, payload in client.calls
                                       if stage == 'agent1-req-round1')
            self.assertEqual(requirement_request, {'description': sample.description})
            self.assertEqual([payload['target']['name'] for stage, payload in client.calls
                              if stage == 'agent2-spec-round2'], ['solve'])
            self.assertEqual([item['name'] for item in read_json(run / 'agent2/spec_round2.json')['functions']],
                             ['solve'])
            unit = (run / 'agent2/verification.rs').read_text()
            self.assertIn('{\n    x + 1\n}', unit)
            self.assertNotIn('fn main', unit)
            self.assertNotIn('original output', unit)

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_omitting_function_scope_retains_the_program_and_models_stdout(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            result = run_pipeline(sample, run, client)
            verification = result['verification']
            self.assertEqual(verification['status'], 'proved',
                             (run / 'agent2/verification.log').read_text())
            self.assertEqual(verification['verification_outcome'], 'proved')
            self.assertEqual(verification['proof_scope'], 'submitted_verus_unit')
            self.assertFalse(verification['program_proved'])
            self.assertFalse(verification['whole_program_requirement_proved'])
            self.assertIn('fn main()', (run / 'agent2/verification.rs').read_text())
            self.assertIn('_carina_output_trace', (run / 'agent2/verification.rs').read_text())
            audit = read_json(run / '.debug/output_trace.json')
            self.assertIn('original output', audit['print_sites'][0]['original'])
            self.assertEqual((run / '.debug/program.rs').read_text(), sample.code)
            self.assertEqual([payload['target']['name'] for stage, payload in client.calls
                              if stage == 'agent2-spec-round2'], ['solve', 'main'])

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_model_nonlinear_attribute_proves_original_bounded_multiplication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            code = 'fn solve(a: i32, b: i32) -> i32 { a * b }\nfn main() { println!("outside"); }'
            path = root / 'product.json'
            description = 'For integers a and b in [1, 100], return their product.'
            path.write_text(json.dumps({'description': description, 'code': code}), encoding='utf-8')
            sample = load_sample(path)
            sample.function = 'solve'
            client = RecordedClient()
            client.requirement = '1. Inputs are integers in [1, 100].\n2. Return their product.'
            client.functions = [
                {'name': 'solve', 'signature': 'fn solve(a: i32, b: i32) -> i32',
                 'description': 'Return the product of the supplied integers.',
                 'variable_mapping': [{'concept': 'two input integers',
                                       'binding': 'parameters a: i32 and b: i32'}]},
                {'name': 'main', 'signature': 'fn main()',
                 'description': 'Print output.', 'variable_mapping': []},
            ]
            generated = {
                'spec': ('pub open spec fn valid_input(a: int, b: int) -> bool {\n'
                         '    1 <= a && a <= 100 && 1 <= b && b <= 100\n}\n'
                         'pub open spec fn product(a: int, b: int) -> int { a * b }'),
                'contract': ('requires _carina_spec_solve::valid_input(a as int, b as int),\n'
                             'ensures result as int == _carina_spec_solve::product(a as int, b as int),'),
                'attributes': ['#[verifier::nonlinear]'],
            }
            client.specs['solve'] = generated
            run = root / 'run1'
            result = run_pipeline(sample, run, client)
            self.assertEqual(result['verification']['status'], 'proved',
                             (run / 'agent2/verification.log').read_text())
            bound = read_json(run / 'agent2/spec_round2.json')['functions'][0]
            self.assertEqual({field: bound[field] for field in ('name', 'spec', 'contract', 'attributes')},
                             {'name': 'solve', **generated})
            self.assertEqual(bound['concept_mapping'],
                             read_json(run / 'agent2/spec_round1.json')['concept_mapping'])
            self.assertEqual(bound['unbound'], [])
            unit = (run / 'agent2/verification.rs').read_text()
            self.assertRegex(unit, r'#\[verifier::nonlinear\]\s+fn solve')
            self.assertIn(generated['contract'], unit)
            self.assertIn('{ a * b }', unit)
            self.assertEqual((run / '.debug/program.rs').read_text(), code)
            self.assertFalse(result['verification']['program_proved'])
            self.assertFalse(result['verification']['whole_program_requirement_proved'])

    def test_remembered_case_scope_is_preserved_until_the_case_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample, _ = self.fixture(root)
            dataset = root / 'samples.jsonl'
            dataset.write_text(''.join(json.dumps({
                'sample_id': f'case-{row}', 'description': sample.description,
                'code': sample.code, 'correctness': True,
            }) + '\n' for row in range(2)), encoding='utf-8')
            with patch('Carina_B.carina_b.storage.RUNS_ROOT', root / 'runs'):
                selected = select_sample(dataset, row=0, function='solve')
                self.assertEqual(selected.function, 'solve')
                self.assertEqual(select_sample(dataset).function, 'solve')
                with patch('Carina_B.carina_b.selection.random.randrange', return_value=0):
                    changed = select_sample(dataset, change=True)
                self.assertEqual(changed.row, 1)
                self.assertIsNone(changed.function)
                self.assertIsNone(select_sample(dataset).function)

    def test_explicit_run_restores_its_function_scope_and_rejects_another_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.fixture(root)
            path = root / 'sample.json'
            with patch('Carina_B.carina_b.storage.RUNS_ROOT', root / 'runs'):
                selected = select_sample(path, function='solve')
                run = allocate_run()
                initialize_run(run, selected)
                self.assertEqual(select_sample(path, run=run).identity, selected.identity)
                with self.assertRaises(ValueError):
                    select_sample(path, run=run, function='main')


if __name__ == '__main__':
    unittest.main()
