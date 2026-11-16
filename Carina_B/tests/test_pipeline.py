import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.dataset import digest, load_sample
from Carina_B.carina_b.llm import LLMError
from Carina_B.carina_b.pipeline import run_pipeline, run_stage
from Carina_B.carina_b.storage import read_json, validate_checkpoint, write_json
from Carina_B.carina_b.verifier import discover_verus


class RecordedClient:
    def __init__(self):
        self.model = 'unit-test-client'
        self.calls = []
        self.fail_round2 = False
        self.fail_spec = False
        self.fail_function = None
        self.functions = None
        self.specs = {}
        self.repair = {'reason': 'No additional proof annotation selected.', 'functions': []}
        self.syntax_repair = {'reason': 'No syntax correction selected.', 'functions': []}
        self.proof_completion = {'reason': 'No local proof addition selected.', 'annotations': []}
        self.fail_repair = False
        self.requirement = 'For any integer below 10, return its successor.'

    def complete_json(self, stage, sample_id, system, payload, validator, schema):
        self.calls.append((stage, payload))
        if stage == 'agent1-req-round1':
            value = {'requirement': self.requirement}
        elif stage == 'agent1-req-round2':
            if self.fail_round2:
                raise LLMError('unit-test temporary failure')
            value = {'functions': self.functions if self.functions is not None else [
                {'name': 'solve', 'signature': 'fn solve(x: i32) -> i32',
                 'description': 'Compute the requested result for x.',
                 'variable_mapping': [{'concept': 'input', 'binding': 'parameter x in solve'}]},
                {'name': 'main', 'signature': 'fn main()',
                 'description': 'Program entry, with unit return type.', 'variable_mapping': []},
            ]}
        elif stage == 'agent2-spec':
            name = payload['function']['name']
            if self.fail_spec or name == self.fail_function:
                raise LLMError('unit-test temporary spec failure')
            value = self.specs.get(name, {
                'spec': '', 'contract': 'requires 0 <= x < 10, ensures result == x + 1,'
                if name == 'solve' else 'ensures true,', 'attributes': []})
        elif stage == 'agent3-repair-PS1':
            if self.fail_repair:
                raise LLMError('unit-test temporary repair failure')
            value = self.repair
        elif stage == 'agent3-repair-PS2':
            if self.fail_repair:
                raise LLMError('unit-test temporary repair failure')
            value = self.syntax_repair
        elif stage == 'agent3-repair-PS3':
            if self.fail_repair:
                raise LLMError('unit-test temporary repair failure')
            value = self.proof_completion
        else:
            raise AssertionError(stage)
        validator(value)
        return value


def recorded_verifier(response):
    """Persist the mock diagnostic so feedback processing reads actual files."""
    def verify(source, directory):
        directory.mkdir(parents=True, exist_ok=True)
        log = directory / 'verification.log'
        log.write_text(response.get('reason', 'Recorded ' + response['status']) + '\n', encoding='utf-8')
        return {**response, 'unit': str(source), 'log': str(log)}
    return verify


class PipelineTests(unittest.TestCase):
    def fixture(self, root):
        path = root / 'sample.json'
        path.write_text(json.dumps({'description': 'For 0<=x<10, return x+1.',
                                    'code': 'fn solve(x: i32) -> i32 { x + 1 }\nfn main() {}',
                                    'correctness': False}))
        return load_sample(path), root / 'run1'

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_full_pipeline_ends_at_verus(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            result = run_pipeline(sample, run, client)
            self.assertEqual(result['run_status'], 'complete')
            self.assertEqual(result['verification']['status'], 'proved')
            self.assertEqual(result['verification']['execution_status'], 'complete')
            self.assertEqual(result['verification']['verification_outcome'], 'proved')
            self.assertEqual([stage for stage, _ in client.calls],
                             ['agent1-req-round1', 'agent1-req-round2', 'agent2-spec', 'agent2-spec'])
            self.assertEqual(set(read_json(run / '.debug/stages.json')), {'agent1', 'agent2', 'verify'})
            self.assertEqual(set(path.name for path in run.iterdir()),
                             {'.debug', 'agent1', 'agent2', 'result.json'})

    def test_full_pipeline_separates_verification_outcome_from_execution_failure(self):
        # These are recorded verifier responses for orchestration regression,
        # rather than claims about any dataset submission.
        cases = (
            ('unproved', 'complete', 'unproved', False),
            ('unsupported', 'complete', 'inconclusive', None),
            ('spec_error', 'complete', 'inconclusive', None),
            ('no_goals', 'complete', 'inconclusive', None),
            ('tool_error', 'error', 'inconclusive', None),
        )
        for detail, execution, outcome, proven in cases:
            with self.subTest(detail=detail), tempfile.TemporaryDirectory() as tmp:
                sample, run = self.fixture(Path(tmp))
                response = {'status': detail, 'proven': proven, 'reason': 'Recorded ' + detail}
                with patch('Carina_B.carina_b.verifier.RustVerifier.verify', side_effect=recorded_verifier(response)) as verify:
                    result = run_pipeline(sample, run, RecordedClient())
                verify.assert_called_once()
                expected_run = 'complete' if execution == 'complete' else 'failed'
                self.assertEqual(result['run_status'], expected_run)
                verification = result['verification']
                self.assertEqual(verification['status'], detail)
                self.assertEqual(verification['execution_status'], execution)
                self.assertEqual(verification['verification_outcome'], outcome)
                self.assertIs(verification['proven'], proven)
                self.assertIn('Recorded ' + detail, verification['reason'])
                self.assertEqual(read_json(run / '.debug/stages.json')['verify']['status'], expected_run)
                self.assertEqual(read_json(run / 'result.json')['run_status'], expected_run)

    def test_verify_stage_summary_reports_completion_without_claiming_a_proof(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            run_stage('agent1', sample, run, client)
            run_stage('agent2', sample, run, client)
            calls = list(client.calls)
            for detail, expected_run, execution, outcome in (
                ('unproved', 'complete', 'complete', 'unproved'),
                ('spec_error', 'complete', 'complete', 'inconclusive'),
                ('unsupported', 'complete', 'complete', 'inconclusive'),
                ('tool_error', 'failed', 'error', 'inconclusive'),
            ):
                with self.subTest(detail=detail), patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                                                       side_effect=recorded_verifier({'status': detail})):
                    result = run_stage('verify', sample, run, client)
                self.assertEqual(result['execution_status'], execution)
                self.assertEqual(result['verification_outcome'], outcome)
                summary = read_json(run / 'result.json')
                self.assertEqual(summary['run_status'], expected_run)
                self.assertEqual(summary['last_stage'], 'verify')
                self.assertEqual(summary['verification']['status'], detail)
                self.assertEqual(read_json(run / '.debug/stages.json')['verify']['status'], expected_run)
            self.assertEqual(client.calls[:-3], calls)
            self.assertEqual([stage for stage, _ in client.calls[-3:]],
                             ['agent3-repair-PS1', 'agent3-repair-PS3', 'agent3-repair-PS2'])

    def test_actual_round_boundary_survives_failed_second_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            client.fail_round2 = True
            with self.assertRaises(LLMError):
                run_stage('agent1', sample, run, client)
            self.assertTrue((run / 'agent1/req_round1.json').is_file())
            self.assertFalse((run / 'agent1/req.json').exists())
            self.assertEqual(read_json(run / 'result.json')['run_status'], 'failed')
            client.fail_round2 = False
            run_stage('agent1', sample, run, client)
            self.assertEqual(sum(s == 'agent1-req-round1' for s, p in client.calls), 1)
            self.assertNotIn('correctness', json.dumps(client.calls))

    def test_cached_requirements_gain_display_metadata_without_regeneration(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            run_stage('agent1', sample, run, client)
            run_stage('agent2', sample, run, client)
            spec = (run / 'agent2/spec.json').read_bytes()
            calls = list(client.calls)
            paths = [run / 'agent1' / name for name in ('req_round1.json', 'req.json')]
            # Reproduce checkpoints written before the local display field existed.
            for path in paths:
                value = read_json(path)
                del value['original_requirement']
                del value['correctness']
                write_json(path, value)
                state_path = run / '.debug/checkpoints' / ('agent1__' + path.name + '.json')
                state = read_json(state_path)
                state['artifact_digest'] = digest(value)
                write_json(state_path, state)
            run_stage('agent1', sample, run, client)
            self.assertEqual(client.calls, calls)
            self.assertEqual((run / 'agent2/spec.json').read_bytes(), spec)
            resources = sorted((Path(__file__).resolve().parents[1] /
                                'arifact/agent/Agent1_ReqGen/prompt').glob('*'))
            for path in paths:
                result = validate_checkpoint(run, path, resources)
                self.assertEqual(result['original_requirement'], sample.description)
                self.assertIs(result['correctness'], False)
                self.assertEqual(result['requirement'], client.requirement)
            run_stage('agent2', sample, run, client)
            self.assertEqual(client.calls, calls)
            self.assertNotIn('correctness', json.dumps(client.calls))

    def test_new_requirement_invalidates_old_public_downstream_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            run_stage('agent1', sample, run, client)
            run_stage('agent2', sample, run, client)
            self.assertTrue((run / 'agent2/verification.rs').is_file())
            client.model = 'changed-model'
            client.requirement += ' Preserve the stated input range.'
            run_stage('agent1', sample, run, client)
            self.assertFalse((run / 'agent2/spec.json').exists())
            self.assertTrue(any((run / '.debug/superseded').iterdir()))

    def test_switching_backend_does_not_reuse_another_backend_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            client.cache_identity = {'backend': 'kimi', 'model': client.model}
            run_stage('agent1', sample, run, client)
            client.cache_identity = {'backend': 'deepseek', 'model': client.model}
            run_stage('agent1', sample, run, client)
            self.assertEqual([stage for stage, _ in client.calls],
                             ['agent1-req-round1', 'agent1-req-round2'] * 2)

    def test_failed_generation_does_not_cache_a_successful_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            run_stage('agent1', sample, run, client)
            client.fail_spec = True
            for _ in range(2):
                with self.assertRaises(LLMError):
                    run_stage('agent2', sample, run, client)
            self.assertEqual(sum(stage == 'agent2-spec' for stage, _ in client.calls), 2)
            self.assertFalse((run / 'agent2/spec.json').exists())
            self.assertEqual(read_json(run / '.debug/stages.json')['agent2']['status'], 'failed')

    def test_failed_second_function_resumes_without_repeating_first_function(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample, run = self.fixture(Path(tmp))
            client = RecordedClient()
            run_stage('agent1', sample, run, client)
            client.fail_function = 'main'
            with self.assertRaises(LLMError):
                run_stage('agent2', sample, run, client)
            self.assertTrue((run / '.debug/spec_functions/solve.json').is_file())
            self.assertFalse((run / '.debug/spec_functions/main.json').exists())
            self.assertFalse((run / 'agent2/spec.json').exists())
            client.fail_function = None
            run_stage('agent2', sample, run, client)
            names = [payload['function']['name'] for stage, payload in client.calls
                     if stage == 'agent2-spec']
            self.assertEqual(names, ['solve', 'main', 'main'])
            self.assertEqual([fn['name'] for fn in read_json(run / 'agent2/spec.json')['functions']],
                             ['solve', 'main'])
            unit = (run / 'agent2/verification.rs').read_text()
            self.assertIn('requires 0 <= x < 10, ensures result == x + 1,', unit)
            self.assertIn('ensures true,', unit)

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_empty_and_comment_only_contracts_still_submit_to_verus(self):
        for contract in ('', '// requires valid input; ensures the specified output.\n'
                             '/* requires and ensures here are explanatory comments. */'):
            with self.subTest(contract=contract), tempfile.TemporaryDirectory() as tmp:
                sample, run = self.fixture(Path(tmp))
                client = RecordedClient()
                client.specs = {
                    'solve': {'spec': 'spec fn expected_output(x: int) -> int { missing_spec_helper(x) }',
                              'contract': contract, 'attributes': []},
                    'main': {'spec': '', 'contract': contract, 'attributes': []},
                }
                result = run_pipeline(sample, run, client)
                verification = result['verification']
                self.assertEqual(verification['status'], 'spec_error')
                self.assertEqual(result['run_status'], 'complete')
                self.assertEqual(verification['execution_status'], 'complete')
                self.assertEqual(verification['verification_outcome'], 'inconclusive')
                self.assertIsNone(verification['proven'])
                self.assertTrue(verification['command'])
                self.assertIn('missing_spec_helper', (run / 'agent2/verification.log').read_text())
                unit = (run / 'agent2/verification.rs').read_text()
                self.assertIn('{ x + 1 }', unit)
                self.assertIn(client.specs['solve']['spec'], unit)
                self.assertIn(contract, unit)
                saved = read_json(run / 'agent2/spec.json')['functions']
                self.assertEqual([fn['contract'] for fn in saved], [contract, contract])
                self.assertEqual(verification['contracted_functions'], [])
                self.assertEqual(verification['scope'], 'source_and_spec')
                self.assertFalse(verification['whole_program_requirement_proved'])

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_verus_success_without_contracts_does_not_claim_requirement_proved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / 'sample.json'
            # An isolated successor specification does not constrain this
            # identity implementation, even when Verus accepts the whole unit.
            path.write_text(json.dumps({'description': 'For 0<=x<10, return x+1.',
                                        'code': 'fn solve(x: i32) -> i32 { x }\nfn main() {}',
                                        'correctness': False}))
            sample, run = load_sample(path), root / 'run1'
            client = RecordedClient()
            client.specs = {
                'solve': {'spec': 'spec fn expected_output(x: int) -> int { x + 1 }',
                          'contract': '', 'attributes': []},
                'main': {'spec': '', 'contract': '', 'attributes': []},
            }
            result = run_pipeline(sample, run, client)
            verification = result['verification']
            self.assertEqual(verification['status'], 'proved',
                             (run / 'agent2/verification.log').read_text())
            self.assertEqual(verification['contracted_functions'], [])
            self.assertEqual(verification['proof_scope'], 'submitted_verus_unit')
            self.assertFalse(verification['whole_program_requirement_proved'])
            self.assertFalse(verification['program_proved'])
            self.assertIn(sample.code, (run / 'agent2/verification.rs').read_text())


if __name__ == '__main__':
    unittest.main()
