"""Manual verification-file checks; synthetic fixtures are not dataset results."""

import hashlib
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.dataset import load_sample
from Carina_B.carina_b.pipeline import run_stage
from Carina_B.carina_b.storage import read_json
from Carina_B.carina_b.verifier import discover_verus
from Carina_B.tests.test_pipeline import RecordedClient, recorded_verifier


class ManualVerificationTests(unittest.TestCase):
    def setUp(self):
        from Carina_B.carina_b.config import RunConfig, config_scope
        configuration = config_scope(RunConfig())
        configuration.__enter__()
        self.addCleanup(configuration.__exit__, None, None, None)

    def prepare(self, root, body='x + 1', spec=None):
        dataset = root / 'sample.json'
        code = 'fn solve(x: i32) -> i32 { ' + body + ' }\nfn main() {}'
        dataset.write_text(json.dumps({
            'description': 'For 0 <= x < 10, return x + 1.',
            'code': code,
            'correctness': False,
        }), encoding='utf-8')
        sample = load_sample(dataset)
        sample.function = 'solve'
        client = RecordedClient()
        # Preservation tests use a live mathematical helper. Unreachable
        # definition removal is exercised separately by test_spec_prune_pipeline.
        definitions = (spec if spec is not None else
                       'pub open spec fn successor(x: int) -> int { x + 1 }')
        helper = re.search(r'\bspec\s+fn\s+(\w+)', definitions).group(1)
        client.specs['solve'] = {
            'spec': definitions,
            'contract': ('requires 0 <= x < 10, ensures result == x + 1, '
                         'result as int == _carina_spec_solve::' + helper + '(x as int),'),
            'attributes': [],
        }
        run = root / 'run1'
        run_stage('agent1', sample, run, client)
        run_stage('agent2', sample, run, client)
        client.calls.clear()
        return sample, run, client

    def assert_input_record(self, run, result, content):
        self.assertEqual((run / '.debug/verification_input.rs').read_bytes(), content)
        self.assertEqual(result['input_sha256'], hashlib.sha256(content).hexdigest())
        self.assertTrue(result['input_modified'])
        self.assertEqual(result['proof_scope'], 'edited_verification_unit')
        self.assertFalse(result['program_proved'])
        self.assertFalse(result['whole_program_requirement_proved'])
        summary = read_json(run / 'result.json')
        saved = summary['verification']
        self.assertEqual(saved['input_sha256'], result['input_sha256'])
        self.assertTrue(saved['input_modified'])
        self.assertEqual(saved['proof_scope'], 'edited_verification_unit')
        if result.get('spec_sync', {}).get('status') == 'synchronized':
            self.assertEqual(summary['artifacts']['generated_specification'],
                             '.debug/spec_sync/generated_spec_round2.json')
            self.assertEqual(summary['artifacts']['specification'], 'agent2/spec_round2.json')
        else:
            self.assertEqual(summary['artifacts']['generated_specification'], 'agent2/spec_round2.json')
            self.assertNotIn('specification', summary['artifacts'])

    def recorded_results(self, statuses):
        results = iter(statuses)

        def verify(source, directory):
            status = next(results)
            response = {'status': status}
            if status == 'unproved':
                response['reason'] = 'error: resource limit exceeded'
            return recorded_verifier(response)(source, directory)

        return verify

    def test_historical_spec_filename_still_verifies_the_existing_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            sample, run, client = self.prepare(Path(temporary))
            named = run / 'agent2/spec_round2.json'
            historical = run / 'agent2/spec.json'
            named.rename(historical)
            source = run / 'agent2/verification.rs'
            edited = source.read_bytes() + b'\n// Preserve the historical run edit.\n'
            source.write_bytes(edited)
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=recorded_verifier({'status': 'proved'})) as verify:
                result = run_stage('verify', sample, run, client)
            verify.assert_called_once()
            self.assertTrue(result['input_modified'])
            self.assertEqual(source.read_bytes(), edited)
            self.assertEqual(client.calls, [])
            self.assertFalse(named.exists())
            self.assertEqual(read_json(run / 'result.json')['artifacts']['generated_specification'],
                             '.debug/spec_sync/generated_spec_round2.json')
            self.assertEqual(read_json(run / 'result.json')['artifacts']['specification'], 'agent2/spec.json')

    def test_verify_reads_the_current_file_bytes_and_keeps_edits_across_repeats(self):
        with tempfile.TemporaryDirectory() as temporary:
            sample, run, client = self.prepare(Path(temporary))
            source = run / 'agent2/verification.rs'
            content = source.read_text(encoding='utf-8')
            content = content.replace('requires 0 <= x < 10,', 'requires 1 <= x <= 5,')
            content = content.replace('fn solve(', '#[verifier::rlimit(20)]\nfn solve(', 1)
            edited = ('// 手动调整合约与证明额度\r\n' + content.replace('\n', '\r\n')).encode('utf-8')
            source.write_bytes(edited)
            original_program = (run / '.debug/program.rs').read_bytes()
            original_spec = (run / 'agent2/spec_round2.json').read_bytes()
            calls = []
            response = recorded_verifier({'status': 'proved'})

            def verify(path, directory):
                calls.append(path.read_bytes())
                return response(path, directory)

            for _ in range(2):
                with patch('Carina_B.carina_b.verifier.RustVerifier.verify', side_effect=verify):
                    result = run_stage('verify', sample, run, client)
                self.assertEqual(source.read_bytes(), edited)
                self.assert_input_record(run, result, edited)
            self.assertEqual(calls, [edited, edited])
            self.assertEqual(client.calls, [])
            self.assertEqual((run / '.debug/program.rs').read_bytes(), original_program)
            synchronized = read_json(run / 'agent2/spec_round2.json')['functions'][0]
            self.assertIn('requires 1 <= x <= 5,', synchronized['contract'])
            self.assertEqual(synchronized['attributes'], ['#[verifier::rlimit(20)]'])
            self.assertEqual((run / '.debug/spec_sync/generated_spec_round2.json').read_bytes(), original_spec)

    def test_changed_prompt_does_not_regenerate_or_block_existing_verification_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sample, run, client = self.prepare(root)
            source = run / 'agent2/verification.rs'
            edited = source.read_bytes() + b'\n// Inspect this exact input.\n'
            source.write_bytes(edited)
            changed_prompt = root / 'changed.prompt'
            changed_prompt.write_text('A new prompt affects the next generation.', encoding='utf-8')
            with patch('Carina_B.carina_b.pipeline.resources', return_value=[changed_prompt]), \
                    patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                          side_effect=recorded_verifier({'status': 'proved'})) as verify:
                result = run_stage('verify', sample, run, client)
            verify.assert_called_once()
            self.assertEqual(client.calls, [])
            self.assertEqual(source.read_bytes(), edited)
            self.assert_input_record(run, result, edited)

    def test_empty_repair_decision_does_not_restore_the_old_body_or_contract(self):
        with tempfile.TemporaryDirectory() as temporary:
            sample, run, client = self.prepare(Path(temporary))
            source = run / 'agent2/verification.rs'
            content = source.read_text(encoding='utf-8')
            content = content.replace('{ x + 1 }', '{ x + 2 }')
            content = content.replace('requires 0 <= x < 10,', 'requires 2 <= x < 8,')
            edited = content.encode('utf-8')
            source.write_bytes(edited)
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=recorded_verifier({'status': 'unproved'})) as verify:
                result = run_stage('verify', sample, run, client)
            verify.assert_called_once()
            self.assertEqual(result['status'], 'unproved')
            self.assertEqual(source.read_bytes(), edited)
            self.assertEqual([stage for stage, _ in client.calls],
                             ['agent3-repair-PS3'] * 3)
            self.assertEqual(client.calls[0][1]['source'], content)
            self.assert_input_record(run, result, edited)
            self.assertFalse((run / 'agent3/verification.rs').exists())

    def test_s1_repair_keeps_manual_body_contract_and_comment(self):
        with tempfile.TemporaryDirectory() as temporary:
            sample, run, client = self.prepare(Path(temporary))
            client.diagnosis = 'proof_config'
            source = run / 'agent2/verification.rs'
            edited = source.read_text(encoding='utf-8').replace('{ x + 1 }', '{ x + 2 }')
            edited = '// User experiment stays in both inputs.\n' + edited.replace(
                'requires 0 <= x < 10,', 'requires 2 <= x < 8,')
            source.write_text(edited, encoding='utf-8')
            client.repair = {
                'reason': 'Use an isolated prover instance for this diagnostic.',
                'functions': [{'name': 'solve', 'attributes': ['#[verifier::spinoff_prover]']}],
            }
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=self.recorded_results(['unproved', 'unproved'])) as verify:
                result = run_stage('verify', sample, run, client, repair_iterations=1)
            self.assertEqual(verify.call_count, 2)
            self.assertEqual(source.read_text(encoding='utf-8'), edited)
            repaired = (run / 'agent3/verification.rs').read_text(encoding='utf-8')
            self.assertIn('// User experiment stays in both inputs.', repaired)
            self.assertIn('{ x + 2 }', repaired)
            self.assertIn('requires 2 <= x < 8,', repaired)
            self.assertNotIn('{ x + 1 }', repaired)
            self.assertIn('#[verifier::spinoff_prover]', repaired)
            self.assertTrue(result['repair']['applied'])
            self.assertTrue(result['input_modified'])
            self.assertEqual(result['proof_scope'], 'edited_verification_unit')
            self.assertEqual(result['status'], 'unproved')
            self.assertEqual(client.calls[0][1]['source'], edited)

    def test_s2_repair_only_changes_spec_and_keeps_manual_body_and_contract(self):
        broken_spec = 'pub open spec fn expected(x int) -> int { x + 1 }'
        fixed_spec = 'pub open spec fn expected(x: int) -> int { x + 1 }'
        with tempfile.TemporaryDirectory() as temporary:
            sample, run, client = self.prepare(Path(temporary), spec=broken_spec)
            client.diagnosis = 'syntax'
            source = run / 'agent2/verification.rs'
            edited = '// Preserve the manual experiment.\n' + source.read_text(encoding='utf-8')
            edited = edited.replace('{ x + 1 }', '{ x + 2 }', 1)
            edited = edited.replace('requires 0 <= x < 10,', 'requires 2 <= x < 8,')
            source.write_text(edited, encoding='utf-8')
            client.syntax_repair = {
                'reason': 'Correct the generated parameter type separator.',
                'functions': [{'name': 'solve', 'spec': fixed_spec}],
            }
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=self.recorded_results(['spec_error', 'unproved'])) as verify:
                result = run_stage('verify', sample, run, client, repair_iterations=1)
            self.assertEqual(verify.call_count, 2)
            self.assertEqual(source.read_text(encoding='utf-8'), edited)
            repaired = (run / 'agent3/verification.rs').read_text(encoding='utf-8')
            self.assertIn('// Preserve the manual experiment.', repaired)
            self.assertIn('{ x + 2 }', repaired)
            self.assertIn('requires 2 <= x < 8,', repaired)
            self.assertIn(fixed_spec, repaired)
            self.assertNotIn(broken_spec, repaired)
            self.assertFalse((run / 'agent3/spec.json').exists())
            self.assertTrue(result['repair']['applied'])
            self.assertTrue(result['input_modified'])
            self.assertEqual(result['proof_scope'], 'edited_verification_unit')
            self.assertEqual([stage for stage, _ in client.calls], ['agent3-repair-PS2'])

    def test_s2_patch_uses_the_synced_manual_contract_as_its_merge_base(self):
        with tempfile.TemporaryDirectory() as temporary:
            sample, run, client = self.prepare(Path(temporary))
            client.diagnosis = 'syntax'
            source = run / 'agent2/verification.rs'
            edited = source.read_text(encoding='utf-8').replace(
                'ensures result == x + 1,', 'ensures result == x + 2,')
            source.write_text(edited, encoding='utf-8')
            client.syntax_repair = {
                'reason': 'Recorded patch against the synchronized contract for orchestration testing.',
                'functions': [{'name': 'solve', 'contract':
                               'requires 0 <= x < 10, ensures (result == x + 2),'}],
            }
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=self.recorded_results(['spec_error', 'unproved'])) as verify:
                result = run_stage('verify', sample, run, client, repair_iterations=1)
            self.assertEqual(verify.call_count, 2)
            self.assertEqual(source.read_text(encoding='utf-8'), edited)
            self.assertEqual(result['status'], 'unproved')
            self.assertEqual(result['execution_status'], 'complete')
            self.assertTrue(result['repair']['applied'])
            self.assertFalse(result['repair'].get('conflict', False))
            self.assertEqual(read_json(run / 'result.json')['run_status'], 'complete')
            self.assertIn('ensures result == x + 2,',
                          read_json(run / 'agent2/spec_round2.json')['functions'][0]['contract'])
            self.assertIn('ensures (result == x + 2),',
                          (run / 'agent3/verification.rs').read_text(encoding='utf-8'))
            self.assertEqual([stage for stage, _ in client.calls], ['agent3-repair-PS2'])

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_manually_corrected_body_is_proved_only_as_the_edited_verification_unit(self):
        with tempfile.TemporaryDirectory() as temporary:
            sample, run, client = self.prepare(Path(temporary), body='x - 1')
            source = run / 'agent2/verification.rs'
            edited = source.read_text(encoding='utf-8').replace('{ x - 1 }', '{ x + 1 }').encode('utf-8')
            source.write_bytes(edited)
            original_program = (run / '.debug/program.rs').read_bytes()
            result = run_stage('verify', sample, run, client)
            self.assertEqual(result['status'], 'proved', (run / 'agent2/verification.log').read_text())
            self.assertEqual(client.calls, [])
            self.assertEqual(source.read_bytes(), edited)
            self.assert_input_record(run, result, edited)
            self.assertEqual((run / '.debug/program.rs').read_bytes(), original_program)
            self.assertIn(b'{ x - 1 }', original_program)
            self.assertEqual(read_json(run / 'result.json')['dataset_baseline']['correctness'], False)

    def test_missing_verification_file_is_reported_without_rebuilding_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            sample, run, client = self.prepare(Path(temporary))
            source = run / 'agent2/verification.rs'
            source.unlink()
            try:
                result = run_stage('verify', sample, run, client)
            except (ValueError, FileNotFoundError) as exc:
                self.assertRegex(str(exc), 'verification.rs|验证源码|验证文件')
            else:
                self.assertEqual(result['status'], 'source_error')
                self.assertEqual(result['execution_status'], 'error')
            self.assertFalse(source.exists())
            self.assertEqual(client.calls, [])
            self.assertEqual(read_json(run / 'result.json')['run_status'], 'failed')


if __name__ == '__main__':
    unittest.main()
