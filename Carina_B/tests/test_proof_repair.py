"""Repair orchestration checks; synthetic fixtures are not CodeNet experiments."""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.dataset import load_sample
from Carina_B.carina_b.llm import LLMError
from Carina_B.carina_b.pipeline import run_stage
from Carina_B.carina_b.proof_annotations import current_annotations, strip_annotations
from Carina_B.carina_b.repair import merge_proof_attributes
from Carina_B.carina_b.storage import read_json, write_json
from Carina_B.carina_b.verifier import SourceError, classify_verification, discover_verus
from Carina_B.tests.test_pipeline import RecordedClient


class ProofRepairPipelineTests(unittest.TestCase):
    def setUp(self):
        from Carina_B.carina_b.config import RunConfig, config_scope
        configuration = config_scope(RunConfig())
        configuration.__enter__()
        self.addCleanup(configuration.__exit__, None, None, None)

    def prepare(self, root, body='a * b', attributes=None, spec=None):
        path = root / 'product.json'
        code = ('fn solve(a: i32, b: i32) -> i32 {\n'
                '    ' + body + '\n'
                '}\n'
                'fn main() { println!("outside the selected function"); }\n')
        path.write_text(json.dumps({
            'sample_id': 'synthetic-proof-repair-fixture',
            'description': 'For integers a and b in [1, 100], return their product.',
            'code': code,
            'correctness': False,
        }), encoding='utf-8')
        sample = load_sample(path)
        sample.function = 'solve'
        client = RecordedClient()
        client.diagnosis = 'proof_config'
        client.requirement = '1. Inputs are integers in [1, 100].\n2. Return their product.'
        client.functions = [
            {'name': 'solve', 'signature': 'fn solve(a: i32, b: i32) -> i32',
             'description': 'Return the product of the supplied integers.',
             'variable_mapping': [{'concept': 'input integers', 'binding': 'parameters a: i32 and b: i32'}]},
            {'name': 'main', 'signature': 'fn main()',
             'description': 'Print output.', 'variable_mapping': []},
        ]
        client.specs['solve'] = {
            'spec': spec if spec is not None else 'pub open spec fn product(a: int, b: int) -> int { a * b }',
            'contract': ('requires 1 <= a <= 100, 1 <= b <= 100,\n'
                         'ensures result as int == _carina_spec_solve::product(a as int, b as int),'),
            'attributes': list(attributes or []),
        }
        client.repair = {
            'reason': 'Enable nonlinear integer reasoning for the bounded product.',
            'functions': [{'name': 'solve', 'attributes': ['#[verifier::nonlinear]']}],
        }
        run = root / 'run1'
        run_stage('agent1', sample, run, client)
        run_stage('agent2', sample, run, client)
        client.calls.clear()
        return sample, run, client

    def recorded_verifier(self, statuses, resource_limit=True):
        """Produce real artifacts for simulated orchestration results only."""
        responses = iter(statuses)

        def verify(path, out_dir):
            path, out_dir = Path(path), Path(out_dir)
            self.assertTrue(path.is_file())
            out_dir.mkdir(parents=True, exist_ok=True)
            status = next(responses)
            counts = {'verified': 1 if status == 'proved' else 0,
                      'proved': 1 if status == 'proved' else 0,
                      'errors': 1 if status == 'unproved' else 0,
                      'total': 1 if status in {'proved', 'unproved'} else 0}
            log = out_dir / 'verification.log'
            reason = 'Recorded verifier response: ' + status
            if status == 'unproved' and resource_limit:
                reason = 'error: resource limit exceeded'
            log.write_text(reason + '\n', encoding='utf-8')
            result = classify_verification({
                'status': status, 'unit': str(path), 'log': str(log), 'counts': counts,
                'reason': reason, 'returncode': 0 if status == 'proved' else 1,
            })
            write_json(out_dir / 'verification.json', result)
            return result

        return verify

    def assert_preserved(self, sample, run, original_spec, proof_completion=False):
        self.assertEqual((run / 'agent2/spec_round2.json').read_bytes(), original_spec)
        self.assertEqual((run / '.debug/program.rs').read_text(), sample.code)
        initial = (run / 'agent2/verification.rs').read_text()
        repaired = (run / 'agent3/verification.rs').read_text()
        original_function = (run / '.debug/target_function.rs').read_text()
        original_body = original_function[original_function.index('{'):]
        self.assertIn(original_body, initial)
        self.assertIn(original_body, strip_annotations(repaired))
        group = read_json(run / 'agent2/spec_round2.json')['functions'][0]
        self.assertIn(group['spec'], repaired)
        self.assertIn(group['contract'], repaired)
        self.assertNotIn('#[verifier::nonlinear]', initial)
        if proof_completion:
            self.assertEqual(strip_annotations(repaired), initial)
            self.assertTrue(current_annotations(repaired))
            self.assertIn('by(nonlinear_arith)', repaired)
        else:
            self.assertRegex(repaired, r'#\[verifier::nonlinear\]\s+fn solve')

    @staticmethod
    def product_proof():
        return {'reason': 'Prove bounds on the variable product locally.', 'annotations': [{
            'site': 'solve.entry', 'kind': 'proof',
            'text': ('proof { assert(1 <= (a as int) * (b as int) && (a as int) * (b as int) <= 10000) '
                     'by(nonlinear_arith) requires 1 <= a as int <= 100, 1 <= b as int <= 100; }'),
        }]}

    def test_initial_success_never_calls_repair_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run, client = self.prepare(Path(tmp))
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=self.recorded_verifier(['proved'])) as verify:
                result = run_stage('verify', sample, run, client)
            verify.assert_called_once()
            self.assertEqual(client.calls, [])
            self.assertEqual(result['status'], 'proved')
            self.assertFalse((run / 'agent3/repair_PS1.json').exists())
            summary = read_json(run / 'result.json')
            self.assertEqual(summary['artifacts']['verification_source'], 'agent2/verification.rs')
            self.assertEqual(summary['artifacts']['verification_log'], 'agent2/verification.log')

    def test_execution_and_capability_errors_do_not_route_to_a_repair_situation(self):
        for status in ('unsupported', 'tool_error', 'timeout', 'no_goals'):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                sample, run, client = self.prepare(Path(tmp))
                with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                           side_effect=self.recorded_verifier([status])) as verify:
                    result = run_stage('verify', sample, run, client)
                verify.assert_called_once()
                self.assertEqual(client.calls, [])
                self.assertEqual(result['status'], status)
                self.assertFalse(list((run / 'agent3').glob('repair_*.json')))

    def test_syntax_error_routes_to_s2_and_empty_patch_keeps_the_initial_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run, client = self.prepare(Path(tmp))
            client.diagnosis = 'syntax'
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=self.recorded_verifier(['spec_error'])) as verify:
                result = run_stage('verify', sample, run, client)
            verify.assert_called_once()
            self.assertEqual([stage for stage, _ in client.calls], ['agent3-repair-PS2'] * 3)
            self.assertEqual(read_json(run / 'agent3/repair_PS2.json'), client.syntax_repair)
            self.assertFalse((run / 'agent3/repair_PS1.json').exists())
            self.assertFalse((run / 'agent3/verification.rs').exists())
            self.assertEqual(result['status'], 'spec_error')
            self.assertFalse(result['repair']['applied'])
            summary = read_json(run / 'result.json')
            self.assertEqual(summary['artifacts']['repair_decision'], 'agent3/round3/repair_PS2.json')
            self.assertEqual(summary['artifacts']['verification_source'], 'agent2/verification.rs')

    def test_no_annotation_decision_keeps_initial_result_without_rechecking(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run, client = self.prepare(Path(tmp))
            client.diagnosis = 'proof_completion'
            client.repair = {'reason': 'No additional function proof annotations are needed.', 'functions': []}
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=self.recorded_verifier(['unproved'], resource_limit=False)) as verify:
                result = run_stage('verify', sample, run, client)
            verify.assert_called_once()
            self.assertEqual([stage for stage, _ in client.calls],
                             ['agent3-repair-PS3'] * 3)
            self.assertFalse((run / 'agent3/repair_PS1.json').exists())
            self.assertEqual(read_json(run / 'agent3/repair_PS3.json'), client.proof_completion)
            self.assertEqual(result['repair']['iterations'], 3)
            self.assertEqual(len(client.diagnosis_calls), 3)
            self.assertEqual(result['repair']['stop_reason'], 'no_change')
            self.assertFalse((run / 'agent3/verification.rs').exists())
            self.assertEqual(result['status'], 'unproved')
            summary = read_json(run / 'result.json')
            self.assertEqual(summary['verification']['status'], 'unproved')
            self.assertEqual(summary['run_status'], 'complete')
            self.assertEqual(summary['artifacts']['verification_source'], 'agent2/verification.rs')

    def test_proposing_the_existing_annotation_does_not_repeat_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run, client = self.prepare(Path(tmp), attributes=['#[verifier::nonlinear]'])
            original_spec = (run / 'agent2/spec_round2.json').read_bytes()
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=self.recorded_verifier(['unproved'])) as verify:
                result = run_stage('verify', sample, run, client)
            verify.assert_called_once()
            self.assertEqual([stage for stage, _ in client.calls],
                             ['agent3-repair-PS1'] * 3)
            self.assertFalse(result['repair']['applied'])
            self.assertFalse((run / 'agent3/verification.rs').exists())
            self.assertEqual((run / 'agent2/spec_round2.json').read_bytes(), original_spec)
            self.assertEqual(result['status'], 'unproved')

    def test_merge_replaces_same_resource_setting_and_preserves_original_material(self):
        specification = {'functions': [{
            'name': 'solve', 'spec': 'pub open spec fn value(x: int) -> int { x }',
            'contract': 'ensures result == value(x),',
            'attributes': ['#[verifier::rlimit(5)]', '#[verifier::spinoff_prover]'],
            'concept_mapping': [
                {'concept': 'input value', 'spec_symbols': ['value.x']},
                {'concept': 'returned value', 'spec_symbols': ['value.result']},
            ],
        }]}
        original = copy.deepcopy(specification)
        decision = {'reason': 'Increase the proof resource allowance.', 'functions': [
            {'name': 'solve', 'attributes': ['#[verifier::rlimit(20)]']},
        ]}
        repaired = merge_proof_attributes(specification, decision)
        self.assertEqual(specification, original)
        expected = copy.deepcopy(original)
        expected['functions'][0]['attributes'][0] = '#[verifier::rlimit(20)]'
        self.assertEqual(repaired, expected)
        repaired['functions'][0]['concept_mapping'][0]['spec_symbols'].append('caller_local_edit')
        self.assertEqual(specification, original)

    def test_merge_rejects_repeated_resource_settings_in_one_decision(self):
        specification = {'functions': [{'name': 'solve', 'spec': '', 'contract': '', 'attributes': []}]}
        decision = {'reason': 'Resource settings.', 'functions': [{
            'name': 'solve', 'attributes': ['#[verifier::rlimit(5)]', '#[verifier::rlimit(20)]'],
        }]}
        with self.assertRaises(SourceError):
            merge_proof_attributes(specification, decision)

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_local_nonlinear_proof_completes_actual_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run, client = self.prepare(Path(tmp))
            client.diagnosis = 'proof_completion'
            client.proof_completion = self.product_proof()
            original_spec = (run / 'agent2/spec_round2.json').read_bytes()
            result = run_stage('verify', sample, run, client)
            self.assertEqual(read_json(run / 'agent2/verification.json')['status'], 'unproved',
                             (run / 'agent2/verification.log').read_text())
            self.assertEqual(result['status'], 'proved', (run / 'agent3/verification.log').read_text())
            self.assertEqual(read_json(run / 'agent3/verification.json')['status'], 'proved')
            self.assertEqual([stage for stage, _ in client.calls], ['agent3-repair-PS3'])
            self.assert_preserved(sample, run, original_spec, proof_completion=True)
            payload = client.calls[0][1]
            self.assertEqual(set(payload), {'source', 'verification_log', 'functions', 'sites', 'annotations'})
            self.assertEqual(payload['source'], (run / 'agent2/verification.rs').read_text())
            self.assertEqual(payload['verification_log'], (run / 'agent2/verification.log').read_text())
            self.assertEqual(payload['functions'], ['solve'])
            self.assertNotIn('synthetic-proof-repair-fixture', json.dumps(payload))
            self.assertNotIn('correctness', json.dumps(payload))
            self.assertNotIn('baseline', json.dumps(payload))
            summary = read_json(run / 'result.json')
            self.assertEqual(summary['verification']['status'], 'proved')
            self.assertEqual(summary['artifacts']['verification_source'], 'agent3/verification.rs')
            self.assertEqual(summary['artifacts']['verification_log'], 'agent3/verification.log')
            self.assertFalse(result['whole_program_requirement_proved'])
            self.assertEqual(result['proof_scope'], 'selected_source_function')

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_local_nonlinear_proof_does_not_make_wrong_body_satisfy_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run, client = self.prepare(Path(tmp), body='a + b')
            client.diagnosis = 'proof_completion'
            client.proof_completion = self.product_proof()
            original_spec = (run / 'agent2/spec_round2.json').read_bytes()
            result = run_stage('verify', sample, run, client, repair_iterations=1)
            self.assertEqual(read_json(run / 'agent2/verification.json')['status'], 'unproved')
            self.assertEqual(result['status'], 'unproved', (run / 'agent3/verification.log').read_text())
            self.assertEqual(read_json(run / 'agent3/verification.json')['status'], 'unproved')
            self.assertEqual([stage for stage, _ in client.calls], ['agent3-repair-PS3'])
            self.assert_preserved(sample, run, original_spec, proof_completion=True)
            self.assertEqual(read_json(run / 'result.json')['verification']['status'], 'unproved')

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_syntax_patch_reaches_actual_proof_and_keeps_the_original_body_and_contract(self):
        broken_spec = 'pub open spec fn product(a int, b: int) -> int { a * b }'
        fixed_spec = 'pub open spec fn product(a: int, b: int) -> int { a * b }'
        # The returned syntax patch is an explicit model-response fixture;
        # both the first compiler diagnostic and the subsequent proof are real.
        for body, expected in (('a * b', 'proved'), ('a + b', 'unproved')):
            with self.subTest(body=body), tempfile.TemporaryDirectory() as tmp:
                sample, run, client = self.prepare(
                    Path(tmp), body=body, attributes=['#[verifier::nonlinear]'], spec=broken_spec)
                client.diagnosis = 'syntax'
                original_spec = (run / 'agent2/spec_round2.json').read_bytes()
                original_group = read_json(run / 'agent2/spec_round2.json')['functions'][0]
                client.syntax_repair = {
                    'reason': 'Restore the missing parameter type separator in the generated specification.',
                    'functions': [{'name': 'solve', 'spec': fixed_spec}],
                }
                result = run_stage('verify', sample, run, client, repair_iterations=1)
                self.assertEqual(read_json(run / 'agent2/verification.json')['status'], 'spec_error',
                                 (run / 'agent2/verification.log').read_text())
                self.assertEqual(result['status'], expected, (run / 'agent3/verification.log').read_text())
                self.assertEqual([stage for stage, _ in client.calls], ['agent3-repair-PS2'])
                self.assertEqual(read_json(run / 'agent3/repair_PS2.json'), client.syntax_repair)
                self.assertFalse((run / 'agent3/repair_PS1.json').exists())
                self.assertEqual((run / 'agent2/spec_round2.json').read_bytes(), original_spec)
                expected_specification = copy.deepcopy(read_json(run / 'agent2/spec_round2.json'))
                expected_specification['functions'][0]['spec'] = fixed_spec
                self.assertEqual(read_json(run / 'agent3/spec.json'), expected_specification)
                self.assertEqual((run / '.debug/program.rs').read_text(), sample.code)
                initial = (run / 'agent2/verification.rs').read_text()
                repaired = (run / 'agent3/verification.rs').read_text()
                selected_source = (run / '.debug/target_function.rs').read_text()
                original_body = selected_source[selected_source.index('{'):]
                self.assertIn(original_body, initial)
                self.assertIn(original_body, repaired)
                self.assertIn(original_group['contract'], repaired)
                self.assertIn('#[verifier::nonlinear]', repaired)
                self.assertIn(fixed_spec, repaired)
                self.assertNotIn(broken_spec, repaired)
                payload = client.calls[0][1]
                self.assertEqual(set(payload), {'source', 'verification_log', 'functions', 'specification'})
                self.assertEqual(payload['source'], initial)
                self.assertEqual(payload['verification_log'], (run / 'agent2/verification.log').read_text())
                expected_payload_specification = {'functions': [
                    {key: group[key] for key in ('name', 'spec', 'contract', 'attributes')}
                    for group in read_json(run / 'agent2/spec_round2.json')['functions']
                ]}
                self.assertEqual(payload['specification'], expected_payload_specification)
                self.assertNotIn('concept_mapping', json.dumps(payload))
                self.assertEqual(payload['functions'], ['solve'])
                self.assertNotIn('synthetic-proof-repair-fixture', json.dumps(payload))
                self.assertNotIn('correctness', json.dumps(payload))
                self.assertNotIn('baseline', json.dumps(payload))
                summary = read_json(run / 'result.json')
                self.assertEqual(summary['verification']['status'], expected)
                self.assertEqual(summary['artifacts']['repair_decision'], 'agent3/round1/repair_PS2.json')
                self.assertEqual(summary['artifacts']['verification_source'], 'agent3/verification.rs')
                self.assertEqual(summary['artifacts']['specification'], 'agent3/spec.json')
                self.assertEqual(summary['artifacts']['initial_specification'], 'agent2/spec_round2.json')
                self.assertEqual(result['proof_scope'], 'selected_source_function')
                self.assertFalse(result['whole_program_requirement_proved'])

    def test_s2_one_iteration_limit_stops_after_second_result(self):
        for second, execution, outcome in (
                ('unproved', 'complete', 'unproved'),
                ('spec_error', 'complete', 'inconclusive'),
                ('unsupported', 'complete', 'inconclusive'),
                ('tool_error', 'error', 'inconclusive')):
            with self.subTest(second=second), tempfile.TemporaryDirectory() as tmp:
                sample, run, client = self.prepare(Path(tmp))
                client.diagnosis = 'syntax'
                client.syntax_repair = {
                    'reason': 'Correct the generated mathematical declaration.',
                    'functions': [{'name': 'solve',
                                   'spec': 'pub open spec fn product(a: int, b: int) -> int { b * a }'}],
                }
                original_first = (run / 'agent2/spec_round1.json').read_bytes()
                original_final = (run / 'agent2/spec_round2.json').read_bytes()
                original_specification = read_json(run / 'agent2/spec_round2.json')
                self.assertTrue(original_specification['functions'][0]['concept_mapping'])
                with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                           side_effect=self.recorded_verifier(['spec_error', second])) as verify:
                    result = run_stage('verify', sample, run, client, repair_iterations=1)
                self.assertEqual(verify.call_count, 2)
                self.assertEqual([stage for stage, _ in client.calls], ['agent3-repair-PS2'])
                self.assertEqual(result['status'], second)
                self.assertEqual(result['execution_status'], execution)
                self.assertEqual(result['verification_outcome'], outcome)
                self.assertEqual(read_json(run / 'agent2/verification.json')['status'], 'spec_error')
                expected_specification = copy.deepcopy(original_specification)
                expected_specification['functions'][0]['spec'] = client.syntax_repair['functions'][0]['spec']
                self.assertEqual(read_json(run / 'agent3/spec.json'), expected_specification)
                self.assertEqual((run / 'agent2/spec_round1.json').read_bytes(), original_first)
                self.assertEqual((run / 'agent2/spec_round2.json').read_bytes(), original_final)
                payload = client.calls[0][1]
                self.assertEqual(payload['specification'], {'functions': [
                    {key: group[key] for key in ('name', 'spec', 'contract', 'attributes')}
                    for group in original_specification['functions']
                ]})
                self.assertNotIn('concept_mapping', json.dumps(payload))
                self.assertFalse((run / 'agent3/repair_PS1.json').exists())

    def test_one_iteration_limit_stops_after_one_repair(self):
        for second, execution, outcome in (
                ('unproved', 'complete', 'unproved'),
                ('spec_error', 'complete', 'inconclusive'),
                ('unsupported', 'complete', 'inconclusive'),
                ('tool_error', 'error', 'inconclusive')):
            with self.subTest(second=second), tempfile.TemporaryDirectory() as tmp:
                sample, run, client = self.prepare(Path(tmp))
                with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                           side_effect=self.recorded_verifier(['unproved', second])) as verify:
                    result = run_stage('verify', sample, run, client, repair_iterations=1)
                self.assertEqual(verify.call_count, 2)
                self.assertEqual([stage for stage, _ in client.calls], ['agent3-repair-PS1'])
                self.assertEqual(result['status'], second)
                self.assertEqual(result['execution_status'], execution)
                self.assertEqual(result['verification_outcome'], outcome)
                self.assertEqual(read_json(run / 'agent2/verification.json')['status'], 'unproved')
                summary = read_json(run / 'result.json')
                self.assertEqual(summary['verification']['status'], second)
                self.assertEqual(summary['run_status'], 'failed' if execution == 'error' else 'complete')
                self.assertEqual(summary['artifacts']['verification_source'], 'agent3/verification.rs')

    def test_repair_llm_failure_retains_initial_evidence_and_fails_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run, client = self.prepare(Path(tmp))
            client.fail_repair = True
            original_source = (run / 'agent2/verification.rs').read_bytes()
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=self.recorded_verifier(['unproved'])) as verify:
                with self.assertRaises(LLMError):
                    run_stage('verify', sample, run, client)
            verify.assert_called_once()
            self.assertEqual((run / 'agent2/verification.rs').read_bytes(), original_source)
            self.assertEqual(read_json(run / 'agent2/verification.json')['status'], 'unproved')
            self.assertTrue((run / 'agent2/verification.log').is_file())
            self.assertFalse((run / 'agent3/verification.rs').exists())
            self.assertEqual(read_json(run / '.debug/stages.json')['verify']['status'], 'failed')
            summary = read_json(run / 'result.json')
            self.assertEqual(summary['run_status'], 'failed')
            self.assertEqual(summary['verification']['status'], 'unproved')
            self.assertIn('LLMError', summary['error'])

    def test_s2_llm_failure_retains_the_initial_compiler_diagnostic(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run, client = self.prepare(Path(tmp))
            client.diagnosis = 'syntax'
            client.fail_repair = True
            original_source = (run / 'agent2/verification.rs').read_bytes()
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=self.recorded_verifier(['spec_error'])) as verify:
                with self.assertRaises(LLMError):
                    run_stage('verify', sample, run, client)
            verify.assert_called_once()
            self.assertEqual([stage for stage, _ in client.calls], ['agent3-repair-PS2'])
            self.assertEqual((run / 'agent2/verification.rs').read_bytes(), original_source)
            self.assertEqual(read_json(run / 'agent2/verification.json')['status'], 'spec_error')
            self.assertFalse((run / 'agent3/verification.rs').exists())
            ledger = read_json(run / '.debug/stages.json')
            self.assertEqual(ledger['verify']['status'], 'failed')
            self.assertEqual(ledger['agent3']['status'], 'failed')
            summary = read_json(run / 'result.json')
            self.assertEqual(summary['run_status'], 'failed')
            self.assertEqual(summary['verification']['status'], 'spec_error')

    def test_old_repair_success_is_archived_and_cannot_replace_new_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run, client = self.prepare(Path(tmp))
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=self.recorded_verifier(['unproved', 'proved'])):
                first = run_stage('verify', sample, run, client)
            self.assertEqual(first['status'], 'proved')
            client.calls.clear()
            client.repair = {'reason': 'The new proof feedback needs no additional function annotations.',
                             'functions': []}
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=self.recorded_verifier(['unproved'])) as verify:
                second = run_stage('verify', sample, run, client)
            verify.assert_called_once()
            self.assertEqual(second['status'], 'unproved')
            self.assertEqual([stage for stage, _ in client.calls],
                             ['agent3-repair-PS1'] * 3)
            self.assertEqual(read_json(run / 'agent3/repair_PS1.json'), client.repair)
            self.assertFalse((run / 'agent3/verification.json').exists())
            summary = read_json(run / 'result.json')
            self.assertEqual(summary['verification']['status'], 'unproved')
            self.assertEqual(summary['artifacts']['verification_source'], 'agent2/verification.rs')
            archived = list((run / '.debug/superseded').glob('*/verification.json'))
            self.assertTrue(any(read_json(path)['status'] == 'proved' for path in archived))

    def test_previous_s1_success_cannot_replace_a_new_s2_diagnostic(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run, client = self.prepare(Path(tmp))
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=self.recorded_verifier(['unproved', 'proved'])):
                run_stage('verify', sample, run, client)
            client.calls.clear()
            client.diagnosis = 'syntax'
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=self.recorded_verifier(['spec_error'])) as verify:
                result = run_stage('verify', sample, run, client)
            verify.assert_called_once()
            self.assertEqual([stage for stage, _ in client.calls], ['agent3-repair-PS2'] * 3)
            self.assertEqual(result['status'], 'spec_error')
            self.assertFalse((run / 'agent3/repair_PS1.json').exists())
            self.assertEqual(read_json(run / 'agent3/repair_PS2.json'), client.syntax_repair)
            self.assertFalse((run / 'agent3/verification.json').exists())
            summary = read_json(run / 'result.json')
            self.assertEqual(summary['verification']['status'], 'spec_error')
            self.assertEqual(summary['artifacts']['repair_decision'], 'agent3/round3/repair_PS2.json')
            self.assertEqual(summary['artifacts']['verification_source'], 'agent2/verification.rs')


if __name__ == '__main__':
    unittest.main()
