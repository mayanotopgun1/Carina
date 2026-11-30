"""Pipeline EX1 routing tests with recorded, temporary-only verification data."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.config import RunConfig, config_scope
from Carina_B.carina_b.dataset import load_sample
from Carina_B.carina_b.llm import LLMError
from Carina_B.carina_b.pipeline import run_stage
from Carina_B.carina_b.storage import read_json, write_json
from Carina_B.carina_b.verifier import classify_verification
from Carina_B.tests.test_pipeline import RecordedClient


class CheatRepairPipelineTests(unittest.TestCase):
    def setUp(self):
        configuration = config_scope(RunConfig(repair_iterations=3, cheat=False))
        configuration.__enter__()
        self.addCleanup(configuration.__exit__, None, None, None)

    def prepare(self, root):
        path = root / 'fixture.json'
        path.write_text(json.dumps({
            'sample_id': 'synthetic-cheat-pipeline-fixture',
            'description': 'For an integer x in [0, 10], return x + 1.',
            'code': 'fn solve(x: i32) -> i32 { x + 2 }\nfn main() {}\n',
            'correctness': False,
        }), encoding='utf-8')
        sample = load_sample(path)
        sample.function = 'solve'
        out = root / 'run1'
        client = RecordedClient()
        client.requirement = '1. The input is an integer in [0, 10].\n2. Return its successor.'
        # This fixture tests repair routing rather than removal of unused math.
        client.specs['solve'] = {
            'contract': ('requires 0 <= x < 10, '
                         'ensures result as int == _carina_spec_solve::successor(x as int),'),
            'attributes': [],
        }
        run_stage('agent1', sample, out, client)
        run_stage('agent2', sample, out, client)
        client.calls.clear()
        return sample, out, client

    def initial_verification(self, status='unproved', events=None):
        def verify(source, directory):
            if events is not None:
                events.append('initial')
            directory.mkdir(parents=True, exist_ok=True)
            log = directory / 'verification.log'
            log.write_text('Recorded initial verification: ' + status + '\n', encoding='utf-8')
            return classify_verification({
                'status': status, 'unit': str(source), 'log': str(log),
                'reason': 'Synthetic orchestration fixture, initial ' + status,
            })
        return verify

    def normal_repair(self, status='unproved', events=None, applied=False):
        def repair(out, code, specification, initial, verifier, client, function_id,
                   max_iterations=3):
            if events is not None:
                events.append('normal')
            result = classify_verification({**initial, 'status': status})
            result['repair'] = {
                'iterations': max_iterations, 'max_iterations': max_iterations,
                'situation': 'PS1', 'applied': applied,
                'stop_reason': 'iteration_limit' if status in {'unproved', 'spec_error'} else status,
            }
            if applied:
                directory = Path(out) / 'agent3'
                directory.mkdir(parents=True, exist_ok=True)
                source = directory / 'verification.rs'
                source.write_bytes(Path(initial['unit']).read_bytes())
                log = directory / 'verification.log'
                log.write_text('Recorded normal repair verification: ' + status + '\n', encoding='utf-8')
                result.update(unit=str(source), log=str(log))
                write_json(directory / 'verification.json', result)
            return result
        return repair

    def cheat_repair(self, status='proved', applied=True, events=None, error=None):
        def repair(out, code, specification, normal, verifier, client, function_id,
                   implementation, max_iterations=2):
            if events is not None:
                events.append('cheat')
            result = classify_verification({**normal, 'status': status if applied else normal['status']})
            result.update(
                verification_mode='cheat', cheat_mode=True, requirements_fidelity=False,
                proof_scope='cheat_contracts', program_proved=False,
                whole_program_requirement_proved=False,
                cheat={'iterations': 1, 'max_iterations': max_iterations, 'applied': applied,
                       'stop_reason': 'error' if error else status if applied else 'no_change'},
            )
            directory = Path(out) / 'agent3/EX1'
            directory.mkdir(parents=True, exist_ok=True)
            if applied:
                round_directory = directory / 'round1'
                round_directory.mkdir()
                source = round_directory / 'verification.rs'
                source.write_bytes(Path(normal['unit']).read_bytes())
                log = round_directory / 'verification.log'
                log.write_text('Recorded cheating verification: ' + status + '\n', encoding='utf-8')
                result.update(unit=str(source), log=str(log))
                for name in ('verification.rs', 'verification.log'):
                    (directory / name).write_bytes((round_directory / name).read_bytes())
                write_json(round_directory / 'verification.json', result)
            write_json(directory / 'repair_status.json', {'cheat': result['cheat']})
            if applied:
                write_json(directory / 'verification.json', result)
            if error is not None:
                raise error
            return result
        return repair

    def test_normal_only_configuration_keeps_cheat_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, out, client = self.prepare(Path(tmp))
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=self.initial_verification()), \
                    patch('Carina_B.carina_b.repair.run_repairs',
                          side_effect=self.normal_repair()) as normal, \
                    patch('Carina_B.carina_b.cheat_repair.run_cheat_repairs') as cheat:
                result = run_stage('verify', sample, out, client)
            normal.assert_called_once()
            cheat.assert_not_called()
            self.assertEqual(result['status'], 'unproved')
            self.assertFalse(result.get('cheat', {}).get('enabled', False))
            self.assertNotIn('cheat_verification', result)
            summary = read_json(out / 'result.json')
            self.assertEqual(summary['verification']['status'], 'unproved')
            self.assertNotIn('cheat_verification', summary)
            self.assertFalse((out / 'agent3/EX1').exists())

    def test_cheat_only_configuration_routes_initial_failure_directly_to_ex1(self):
        for status in ('unproved', 'spec_error'):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp, \
                    config_scope(RunConfig(repair_iterations=0, cheat=True, cheat_iterations=2)):
                sample, out, client = self.prepare(Path(tmp))
                original = (out / 'agent2/verification.rs').read_bytes()
                events = []
                with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                           side_effect=self.initial_verification(status, events=events)), \
                        patch('Carina_B.carina_b.repair.run_repairs') as normal, \
                        patch('Carina_B.carina_b.cheat_repair.run_cheat_repairs',
                              side_effect=self.cheat_repair(events=events)) as cheat:
                    result = run_stage('verify', sample, out, client)
                normal.assert_not_called()
                cheat.assert_called_once()
                self.assertEqual(events, ['initial', 'cheat'])
                self.assertEqual(cheat.call_args.kwargs['max_iterations'], 2)
                self.assertEqual(result['repair']['max_iterations'], 0)
                self.assertEqual(result['repair']['stop_reason'], 'disabled')
                self.assertTrue(result['cheat']['entered'])
                self.assertEqual(result['cheat_verification']['status'], 'proved')
                self.assertEqual((out / 'agent2/verification.rs').read_bytes(), original)

    def test_opt_in_runs_after_normal_repairs_and_keeps_normal_verdict_primary(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, out, client = self.prepare(Path(tmp))
            events = []
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=self.initial_verification(events=events)), \
                    patch('Carina_B.carina_b.repair.run_repairs',
                          side_effect=self.normal_repair(events=events, applied=True)) as normal, \
                    patch('Carina_B.carina_b.cheat_repair.run_cheat_repairs',
                          side_effect=self.cheat_repair(events=events)) as cheat:
                result = run_stage('verify', sample, out, client, cheat=True, cheat_iterations=2)
            self.assertEqual(events, ['initial', 'normal', 'cheat'])
            normal.assert_called_once()
            cheat.assert_called_once()
            self.assertEqual(cheat.call_args.kwargs.get('max_iterations'), 2)
            # The full implementation context is distinct from the selected
            # source used to compose the function-level Verus unit.
            self.assertEqual(cheat.call_args.kwargs['implementation'], sample.code)
            self.assertEqual(result['status'], 'unproved')
            self.assertEqual(result['verification_outcome'], 'unproved')
            self.assertTrue(result['cheat']['enabled'])
            self.assertTrue(result['cheat']['entered'])
            self.assertEqual(result['cheat']['iterations'], 1)
            cheating = result['cheat_verification']
            self.assertEqual(cheating['status'], 'proved')
            self.assertEqual(cheating['verification_mode'], 'cheat')
            self.assertFalse(cheating['requirements_fidelity'])
            self.assertFalse(cheating['program_proved'])
            self.assertFalse(cheating['whole_program_requirement_proved'])
            summary = read_json(out / 'result.json')
            self.assertEqual(summary['verification']['status'], 'unproved')
            self.assertEqual(summary['cheat_verification']['status'], 'proved')
            self.assertEqual(summary['run_status'], 'complete')
            self.assertIsNone(summary['all_paths_correct'])
            self.assertEqual(read_json(out / 'agent2/verification.json')['status'], 'unproved')
            self.assertEqual(read_json(out / 'agent3/verification.json')['status'], 'unproved')
            self.assertIn('agent3', summary['artifacts']['verification_source'])
            self.assertNotIn('/EX1/', summary['artifacts']['verification_source'])

    def test_initial_success_or_capability_and_execution_errors_do_not_enter_s3(self):
        for status in ('proved', 'unsupported', 'no_goals', 'tool_error', 'timeout', 'unavailable'):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                sample, out, client = self.prepare(Path(tmp))
                with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                           side_effect=self.initial_verification(status)), \
                        patch('Carina_B.carina_b.repair.run_repairs') as normal, \
                        patch('Carina_B.carina_b.cheat_repair.run_cheat_repairs') as cheat:
                    result = run_stage('verify', sample, out, client, cheat=True)
                normal.assert_not_called()
                cheat.assert_not_called()
                self.assertEqual(result['status'], status)
                self.assertTrue(result['cheat']['enabled'])
                self.assertFalse(result['cheat']['entered'])
                self.assertNotIn('cheat_verification', result)
                self.assertNotIn('cheat_verification', read_json(out / 'result.json'))

    def test_ordinary_repair_success_or_tool_failure_prevents_s3(self):
        for status in ('proved', 'tool_error'):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                sample, out, client = self.prepare(Path(tmp))
                with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                           side_effect=self.initial_verification()), \
                        patch('Carina_B.carina_b.repair.run_repairs',
                              side_effect=self.normal_repair(status, applied=True)) as normal, \
                        patch('Carina_B.carina_b.cheat_repair.run_cheat_repairs') as cheat:
                    result = run_stage('verify', sample, out, client, cheat=True)
                normal.assert_called_once()
                cheat.assert_not_called()
                self.assertEqual(result['status'], status)
                self.assertFalse(result['cheat']['entered'])
                self.assertNotIn('cheat_verification', result)
                self.assertEqual(read_json(out / 'result.json')['run_status'],
                                 'failed' if status == 'tool_error' else 'complete')

    def test_normal_model_failure_prevents_cheating_and_reports_execution_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, out, client = self.prepare(Path(tmp))
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=self.initial_verification()), \
                    patch('Carina_B.carina_b.repair.run_repairs',
                          side_effect=LLMError('Recorded normal API failure')), \
                    patch('Carina_B.carina_b.cheat_repair.run_cheat_repairs') as cheat:
                with self.assertRaises(LLMError):
                    run_stage('verify', sample, out, client, cheat=True)
            cheat.assert_not_called()
            summary = read_json(out / 'result.json')
            self.assertEqual(summary['run_status'], 'failed')
            self.assertEqual(summary['verification']['status'], 'unproved')
            self.assertNotIn('cheat_verification', summary)

    def test_zero_cheat_iterations_do_not_enter_s3(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, out, client = self.prepare(Path(tmp))
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=self.initial_verification()), \
                    patch('Carina_B.carina_b.repair.run_repairs',
                          side_effect=self.normal_repair()), \
                    patch('Carina_B.carina_b.cheat_repair.run_cheat_repairs') as cheat:
                result = run_stage('verify', sample, out, client, cheat=True, cheat_iterations=0)
            cheat.assert_not_called()
            self.assertEqual(result['status'], 'unproved')
            self.assertFalse(result['cheat']['entered'])
            self.assertEqual(result['cheat']['stop_reason'], 'disabled')
            self.assertNotIn('cheat_verification', result)
            self.assertFalse((out / 'agent3/EX1').exists())

    def test_generated_spec_error_is_eligible_after_ordinary_repair(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, out, client = self.prepare(Path(tmp))
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=self.initial_verification('spec_error')), \
                    patch('Carina_B.carina_b.repair.run_repairs',
                          side_effect=self.normal_repair('spec_error')) as normal, \
                    patch('Carina_B.carina_b.cheat_repair.run_cheat_repairs',
                          side_effect=self.cheat_repair(status='unproved')) as cheat:
                result = run_stage('verify', sample, out, client, cheat=True)
            normal.assert_called_once()
            cheat.assert_called_once()
            self.assertEqual(cheat.call_args.kwargs['max_iterations'], 2)
            self.assertEqual(result['status'], 'spec_error')
            self.assertEqual(result['verification_outcome'], 'inconclusive')
            self.assertEqual(result['cheat_verification']['status'], 'unproved')

    def test_empty_s3_decision_has_metadata_but_no_cheating_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, out, client = self.prepare(Path(tmp))
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=self.initial_verification()), \
                    patch('Carina_B.carina_b.repair.run_repairs',
                          side_effect=self.normal_repair()), \
                    patch('Carina_B.carina_b.cheat_repair.run_cheat_repairs',
                          side_effect=self.cheat_repair(applied=False)) as cheat:
                result = run_stage('verify', sample, out, client, cheat=True)
            cheat.assert_called_once()
            self.assertEqual(result['status'], 'unproved')
            self.assertTrue(result['cheat']['entered'])
            self.assertEqual(result['cheat']['iterations'], 1)
            self.assertEqual(result['cheat']['stop_reason'], 'no_change')
            self.assertNotIn('cheat_verification', result)
            summary = read_json(out / 'result.json')
            self.assertNotIn('cheat_verification', summary)
            self.assertEqual(summary['verification']['status'], 'unproved')
            self.assertEqual(summary['run_status'], 'complete')

    def test_s3_tool_failure_keeps_normal_verdict_and_marks_run_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, out, client = self.prepare(Path(tmp))
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=self.initial_verification()), \
                    patch('Carina_B.carina_b.repair.run_repairs',
                          side_effect=self.normal_repair()), \
                    patch('Carina_B.carina_b.cheat_repair.run_cheat_repairs',
                          side_effect=self.cheat_repair(status='tool_error')):
                result = run_stage('verify', sample, out, client, cheat=True)
            self.assertEqual(result['status'], 'unproved')
            self.assertEqual(result['cheat_verification']['status'], 'tool_error')
            self.assertEqual(result['cheat_verification']['execution_status'], 'error')
            summary = read_json(out / 'result.json')
            self.assertEqual(summary['verification']['status'], 'unproved')
            self.assertEqual(summary['cheat_verification']['status'], 'tool_error')
            self.assertEqual(summary['run_status'], 'failed')
            self.assertEqual(read_json(out / '.debug/stages.json')['verify']['status'], 'failed')

    def test_s3_api_failure_without_verification_never_fabricates_a_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, out, client = self.prepare(Path(tmp))
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=self.initial_verification()), \
                    patch('Carina_B.carina_b.repair.run_repairs',
                          side_effect=self.normal_repair()), \
                    patch('Carina_B.carina_b.cheat_repair.run_cheat_repairs',
                          side_effect=self.cheat_repair(applied=False, error=LLMError('Recorded EX1 API failure'))):
                with self.assertRaises(LLMError):
                    run_stage('verify', sample, out, client, cheat=True)
            summary = read_json(out / 'result.json')
            self.assertEqual(summary['run_status'], 'failed')
            self.assertEqual(summary['verification']['status'], 'unproved')
            self.assertEqual(summary['cheat']['iterations'], 1)
            self.assertNotIn('cheat_verification', summary)
            self.assertFalse((out / 'agent3/EX1/verification.log').exists())

    def test_s3_api_failure_retains_a_prior_actual_s3_verdict_separately(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, out, client = self.prepare(Path(tmp))
            with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                       side_effect=self.initial_verification()), \
                    patch('Carina_B.carina_b.repair.run_repairs',
                          side_effect=self.normal_repair()), \
                    patch('Carina_B.carina_b.cheat_repair.run_cheat_repairs',
                          side_effect=self.cheat_repair(status='unproved', error=LLMError('Recorded later EX1 API failure'))):
                with self.assertRaises(LLMError):
                    run_stage('verify', sample, out, client, cheat=True)
            summary = read_json(out / 'result.json')
            self.assertEqual(summary['run_status'], 'failed')
            self.assertEqual(summary['verification']['status'], 'unproved')
            self.assertEqual(summary['cheat']['iterations'], 1)
            self.assertEqual(summary['cheat_verification']['status'], 'unproved')
            self.assertTrue(summary['cheat_verification']['cheat']['applied'])
            self.assertEqual(summary['cheat_verification']['cheat']['stop_reason'], 'error')
            self.assertTrue((out / 'agent3/EX1/verification.log').is_file())


if __name__ == '__main__':
    unittest.main()
