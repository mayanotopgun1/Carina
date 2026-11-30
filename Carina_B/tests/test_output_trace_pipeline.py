"""Output-lifting orchestration fixtures, never real model/proof experiments."""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.config import RunConfig, config_scope
from Carina_B.carina_b.dataset import Sample
from Carina_B.carina_b.inventory import SourceError, extract_function_source, inspect_source
from Carina_B.carina_b.pipeline import run_pipeline, run_stage
from Carina_B.carina_b.storage import read_json, write_json
from Carina_B.tests.test_pipeline import recorded_abstract_spec, recorded_source_bindings


class RecordedTraceClient:
    """Supply explicit fixture responses while capturing actual stage inputs."""
    model = 'synthetic-output-trace-fixture'
    requirement = '1. Print exactly the integer 7 followed by one newline.'
    specification = ('pub open spec fn valid_output(output: Seq<u8>) -> bool {\n'
                     '    output == seq![55u8, 10u8]\n}\n')
    mapping = [{'concept': 'complete output bytes', 'spec_symbols': ['valid_output.output']}]
    contract = 'ensures _carina_spec_solve::valid_output(output_bytes),'

    def __init__(self):
        self.calls = []

    def complete_json(self, stage, function_id, prompt, payload, validator, schema):
        self.calls.append((stage, copy.deepcopy(payload)))
        if stage == 'agent1-req-round1':
            value = {'requirement': self.requirement}
        elif stage == 'agent1-req-round2':
            value = {'functions': [
                {'name': function['name'], 'signature': function['signature'],
                 'description': 'Synthetic function metadata for orchestration.', 'variable_mapping': []}
                for function in inspect_source(payload['code'])['functions']]}
        elif stage == 'agent2-spec-round1':
            value = recorded_abstract_spec(self.specification, self.contract)
        elif stage == 'agent2-spec-round2':
            value = recorded_source_bindings(payload)
            for item in value['bindings']:
                if item['symbol'] == 'output_bytes' and 'output_trace' in payload:
                    item['expression'] = payload['output_trace']['expression']
        else:
            raise AssertionError('Unexpected fixture model request: ' + stage)
        validator(value)
        return value


class OutputTracePipelineTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.run = self.root / 'run1'
        self.client = RecordedTraceClient()
        self.submissions = []
        settings = config_scope(RunConfig(repair_iterations=2, cheat=False))
        settings.__enter__()
        self.addCleanup(settings.__exit__, None, None, None)
        patcher = patch('Carina_B.carina_b.verifier.discover_verus', return_value=['synthetic-verus'])
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch('Carina_B.carina_b.verifier.RustVerifier.verify', autospec=True,
                        side_effect=self.record_verification)
        self.verifier = patcher.start()
        self.addCleanup(patcher.stop)

    def sample(self, source, function=None):
        return Sample('synthetic-output-trace', 'Print the integer 7 followed by a newline.',
                      source, 'synthetic-fixture', 0, {'correctness': False}, function)

    def record_verification(self, verifier, source, directory):
        self.submissions.append({'crate_type': verifier.crate_type,
                                 'source': source.read_text(encoding='utf-8')})
        log = directory / 'verification.log'
        log.write_text('Synthetic fixture only; no Verus process executed.\n', encoding='utf-8')
        result = {'status': 'proved', 'unit': str(source), 'log': str(log),
                  'reason': 'Recorded proof outcome for pipeline regression only.',
                  'counts': {'verified': 1, 'errors': 0},
                  'proof_scope': 'submitted_verus_unit', 'program_proved': False}
        write_json(directory / 'verification.json', result)
        return result

    def test_requirement_only_math_then_bind_the_ghost_bytes_and_preserve_original_source(self):
        source = 'fn solve() { println!("{}", 7); }\n'
        sample = self.sample(source)
        result = run_pipeline(sample, self.run, self.client)
        requests = dict(self.client.calls)
        self.assertEqual(requests['agent1-req-round1'], {'description': sample.description})
        self.assertEqual(requests['agent2-spec-round1'], {'requirement': self.client.requirement})
        binding = requests['agent2-spec-round2']
        self.assertIn('Ghost<Seq<u8>>', binding['target']['signature'])
        self.assertIn('let ghost mut _carina_output_trace', binding['source'])
        self.assertNotIn('println!', binding['source'])
        self.assertEqual(binding['output_trace']['expression'], 'result@')
        self.assertEqual(binding['output_trace']['type'], 'Seq<u8>')
        first = read_json(self.run / 'agent2/spec_round1.json')
        final = read_json(self.run / 'agent2/spec_round2.json')['functions'][0]
        self.assertEqual(first['spec'], final['spec'])
        self.assertEqual(first['concept_mapping'], final['concept_mapping'])
        self.assertEqual(first['spec'], binding['spec'])
        self.assertEqual(first['concept_mapping'], binding['concept_mapping'])
        self.assertEqual((self.run / '.debug/program.rs').read_text(), source)
        self.assertEqual(self.submissions[0]['crate_type'], 'lib')
        self.assertIn('valid_output((result@))', self.submissions[0]['source'])
        audit = read_json(self.run / '.debug/output_trace.json')
        self.assertEqual(audit['parser'], 'syn')
        self.assertTrue(audit['active'])
        self.assertEqual(len(audit['print_sites']), 1)
        self.assertEqual(result['verification']['output_trace']['encoding'], 'UTF-8')
        self.assertTrue(result['verification']['output_trace']['matches_generated_source'])
        self.assertFalse(result['verification']['whole_program_requirement_proved'])
        self.verifier.assert_called_once()

    def test_unsupported_format_and_noninteger_output_stop_before_proof_or_repair(self):
        for number, expression in enumerate(('println!("{:02}", 7);',
                                              'println!("{}", true);',
                                              'println!("{}", 1.0);')):
            with self.subTest(expression=expression):
                run = self.root / ('unsupported' + str(number))
                client = RecordedTraceClient()
                source = 'fn solve() { ' + expression + ' }\n'
                result = run_pipeline(self.sample(source), run, client, cheat=True)
                self.assertEqual(result['run_status'], 'complete')
                self.assertEqual(result['verification']['status'], 'unsupported')
                self.assertEqual(result['verification']['verification_outcome'], 'inconclusive')
                self.assertIsNone(result['verification']['proven'])
                self.assertEqual(result['verification']['command'], [])
                self.assertFalse(result['verification']['cheat']['entered'])
                self.assertEqual(read_json(run / '.debug/output_trace.json')['status'], 'unsupported')
                self.assertEqual([stage for stage, _ in client.calls],
                                 ['agent1-req-round1'])
                self.assertFalse((run / 'agent3').exists())
                self.assertEqual((run / '.debug/program.rs').read_text(), source)
        self.verifier.assert_not_called()

    def test_generation_materializes_the_library_before_any_verifier_call(self):
        sample = self.sample('fn solve() { println!("{}", 7); }\n')
        run_stage('agent1', sample, self.run, self.client)
        run_stage('agent2', sample, self.run, self.client)
        source = (self.run / 'agent2/verification.rs').read_text()
        library = self.run / 'agent2/_carina_output.rs'
        self.assertIn('#[path = "_carina_output.rs"]\nmod _carina_output;', source)
        self.assertNotIn('impl Integer for', source)
        self.assertIn('impl Integer for i64', library.read_text())
        self.verifier.assert_not_called()

    def test_repair_round_and_latest_mirror_keep_their_own_library(self):
        sample = self.sample('fn solve() { println!("{}", 7); }\n')
        complete = self.client.complete_json

        def respond(stage, function_id, prompt, payload, validator, schema):
            if stage == 'agent3-diagnose':
                value = {'kind': 'proof_config'}
            elif stage == 'agent3-repair-PS1':
                value = {'reason': 'Synthetic proof-setting patch for orchestration.',
                         'functions': [{'name': 'solve', 'attributes': ['#[verifier::rlimit(10)]']}]}
            else:
                return complete(stage, function_id, prompt, payload, validator, schema)
            validator(value)
            return value

        def verify(verifier, source, directory):
            self.assertTrue((source.parent / '_carina_output.rs').is_file())
            result = self.record_verification(verifier, source, directory)
            if len(self.submissions) == 1:
                result['status'] = 'unproved'
                result['counts'] = {'verified': 0, 'errors': 1}
            return result

        self.verifier.side_effect = verify
        with patch.object(self.client, 'complete_json', side_effect=respond):
            run_pipeline(sample, self.run, self.client)
        original_library = (self.run / 'agent2/_carina_output.rs').read_bytes()
        for folder in ('.debug', 'agent3/round1', 'agent3'):
            self.assertEqual((self.run / folder / '_carina_output.rs').read_bytes(), original_library)
        self.assertEqual(len(self.submissions), 2)
        initial = (self.run / 'agent2/verification.rs').read_text()
        repaired = (self.run / 'agent3/verification.rs').read_text()
        self.assertEqual(repaired.replace('\n#[verifier::rlimit(10)]\n', ''), initial)
        summary = read_json(self.run / 'result.json')
        self.assertEqual(summary['artifacts']['output_support_library'], 'agent3/_carina_output.rs')

    def test_selected_core_with_unsupported_format_does_not_verify_the_original_full_program(self):
        source = ('fn solve() { println!("{:02}", 7); }\n'
                  'fn main() { solve(); }\n')
        result = run_pipeline(self.sample(source, 'solve'), self.run, self.client, cheat=True)
        self.assertEqual(result['verification']['status'], 'unsupported')
        self.assertEqual(result['verification']['verification_outcome'], 'inconclusive')
        self.assertEqual(result['verification']['command'], [])
        self.verifier.assert_not_called()
        self.assertFalse((self.run / 'agent3').exists())

    def test_printing_core_can_exclude_unneeded_standard_imports_and_stdin_entry(self):
        source = ('use std::io::{self, Read};\n'
                  'fn solve() { println!("{}", 7); }\n'
                  'fn main() {\n'
                  '    let mut input = String::new();\n'
                  '    io::stdin().read_to_string(&mut input).unwrap();\n'
                  '    solve();\n}\n')
        result = run_pipeline(self.sample(source, 'solve'), self.run, self.client)
        self.assertEqual((self.run / '.debug/program.rs').read_text(), source)
        selected = (self.run / '.debug/target_function.rs').read_text()
        self.assertNotIn('use std::io', selected)
        self.assertNotIn('fn main', selected)
        self.assertIn('println!', selected)
        self.assertEqual(self.submissions[0]['crate_type'], 'lib')
        self.assertNotIn('fn main', self.submissions[0]['source'])
        self.assertEqual(result['verification']['target_function'], 'solve')
        self.assertFalse(result['verification']['whole_program_requirement_proved'])

    def test_core_extraction_rejects_aliases_custom_types_and_other_macros(self):
        for source in (
                'use std::println as output; fn solve() { println!("7"); }',
                'type Number = i64; fn solve(x: Number) { println!("{}", x); }',
                'macro_rules! output { () => {} } fn solve() { println!("7"); }',
                'fn solve() { let _values = vec![7]; println!("7"); }'):
            with self.subTest(source=source), self.assertRaises(SourceError):
                extract_function_source(source, 'solve')
        self.verifier.assert_not_called()

    def test_nonprinting_source_retains_the_return_value_binding_path(self):
        source = 'fn solve(x: i64) -> i64 { x }\n'
        self.client.requirement = '1. Return the input integer.'
        self.client.specification = 'pub open spec fn identity(x: int) -> int { x }'
        self.client.mapping = [{'concept': 'input', 'spec_symbols': ['identity.x']}]
        self.client.contract = 'ensures result == _carina_spec_solve::identity(x as int),'
        result = run_pipeline(self.sample(source), self.run, self.client)
        binding = next(payload for stage, payload in self.client.calls if stage == 'agent2-spec-round2')
        self.assertNotIn('output_trace', binding)
        self.assertEqual(binding['source'], '1 | ' + source.rstrip())
        self.assertNotIn('output_trace', result['verification'])
        self.assertFalse((self.run / '.debug/output_trace.json').exists())
        self.assertIn('-> (result: i64)', self.submissions[0]['source'])
        self.assertIn('{ x }', self.submissions[0]['source'])
        self.verifier.assert_called_once()


if __name__ == '__main__':
    unittest.main()
