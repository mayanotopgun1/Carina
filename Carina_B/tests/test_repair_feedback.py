"""Synthetic LLM feedback orchestration; no models, datasets or Verus runs."""
import copy
import tempfile
import unittest
from pathlib import Path

from Carina_B.carina_b.dataset import Sample
from Carina_B.carina_b.llm import LLMError
from Carina_B.carina_b.pipeline import _summary
from Carina_B.carina_b.proof_annotations import current_annotations, strip_annotations
from Carina_B.carina_b.repair import run_repairs
from Carina_B.carina_b.storage import read_json, write_json
from Carina_B.carina_b.verifier import classify_verification, compose_verus


DIAGNOSE = 'agent3-diagnose'
CONFIGURE = 'agent3-repair-PS1'
COMPLETE = 'agent3-repair-PS3'


def synthetic_log(message):
    return 'Synthetic fixture only; no Verus process executed.\n' + message + '\n'


class FeedbackClient:
    """Every model call consumes one explicitly selected stage and response."""
    model = 'synthetic-feedback-fixture'

    def __init__(self, steps, validate_responses=True):
        self.steps = list(steps)
        self.calls = []
        self.validate_responses = validate_responses

    def complete_json(self, stage, local_id, system, payload, validator, schema):
        self.calls.append({'stage': stage, 'payload': copy.deepcopy(payload)})
        if not self.steps:
            raise AssertionError('Unexpected model call: ' + stage)
        expected_stage, value = self.steps.pop(0)
        if stage != expected_stage:
            raise AssertionError('Expected ' + expected_stage + ', received ' + stage)
        if isinstance(value, Exception):
            raise value
        if self.validate_responses:
            validator(value)
        return copy.deepcopy(value)


class FeedbackVerifier:
    """Record submitted source and emit only explicitly configured fixtures."""
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def verify(self, path, directory):
        self.calls.append({'path': path, 'source': path.read_text(encoding='utf-8')})
        if not self.responses:
            raise AssertionError('Unexpected synthetic verification call')
        status, log_text = self.responses.pop(0)
        log = directory / 'verification.log'
        log.write_text(log_text, encoding='utf-8')
        result = classify_verification({
            'status': status, 'unit': str(path), 'log': str(log),
            'reason': 'Synthetic fixture verification result: ' + status,
            'counts': {'verified': int(status == 'proved'), 'errors': int(status == 'unproved')},
        })
        write_json(directory / 'verification.json', result)
        return result


class RepairFeedbackTests(unittest.TestCase):
    code = 'fn solve(n: u32) -> u32 {\n    let answer = n;\n    answer\n}\n'
    initial_log = synthetic_log('error: postcondition not satisfied\n'
                                'verification results:: 0 verified, 1 errors')
    proved_log = synthetic_log('verification results:: 1 verified, 0 errors')
    configuration = {'reason': 'Synthetic fixture: request a larger proof budget.',
                     'functions': [{'name': 'solve', 'attributes': ['#[verifier::rlimit(20)]']}]}
    empty_proof = {'reason': 'Synthetic fixture: no applicable proof change.', 'annotations': []}

    def fixture(self, temporary):
        out = Path(temporary) / 'feedback-fixture'
        (out / '.debug').mkdir(parents=True)
        (out / 'agent2').mkdir()
        specification = {'functions': [{'name': 'solve', 'spec': '', 'attributes': [],
                                       'contract': 'requires n <= 10,\nensures result == n,'}]}
        source = compose_verus(self.code, specification)
        path = out / 'agent2/verification.rs'
        path.write_text(source, encoding='utf-8')
        (out / '.debug/verification_input.rs').write_text(source, encoding='utf-8')
        (out / 'agent2/verification.log').write_text(self.initial_log, encoding='utf-8')
        initial = classify_verification({
            'status': 'unproved', 'unit': str(path), 'log': str(out / 'agent2/verification.log'),
            'reason': 'Synthetic fixture initial proof failure.', 'input_modified': False,
            'counts': {'verified': 0, 'errors': 1},
        })
        write_json(out / 'agent2/verification.json', initial)
        return out, specification, source, initial

    def proof(self, site='solve.entry', text='assert(n <= 10);'):
        return {'reason': 'Synthetic fixture: add a local proof step.',
                'annotations': [{'site': site, 'kind': 'proof', 'text': text}]}

    def assert_no_verification(self, directory):
        for name in ('verification.rs', 'verification.log', 'verification.json'):
            self.assertFalse((directory / name).exists(), str(directory / name))

    def assert_original_result(self, result, initial):
        self.assertEqual({key: value for key, value in result.items() if key != 'repair'}, initial)

    def test_same_source_and_feedback_allow_model_to_choose_either_proof_strategy(self):
        payloads = []
        for kind, stage, patch in (('proof_config', CONFIGURE, self.configuration),
                                   ('proof_completion', COMPLETE, self.proof())):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temporary:
                out, specification, source, initial = self.fixture(temporary)
                client = FeedbackClient([(DIAGNOSE, {'kind': kind}), (stage, patch)])
                verifier = FeedbackVerifier([('proved', self.proved_log)])
                result = run_repairs(out, self.code, specification, initial, verifier, client,
                                     'synthetic-feedback', max_iterations=1)
                payloads.append(client.calls[0]['payload'])
                self.assertEqual([call['stage'] for call in client.calls], [DIAGNOSE, stage])
                self.assertEqual(client.steps, [])
                self.assertEqual(result['status'], 'proved')
                self.assertEqual(len(verifier.calls), 1)
                self.assertNotEqual(verifier.calls[0]['source'], source)
                self.assertEqual(client.calls[1]['payload']['source'], source)
                self.assertEqual(client.calls[1]['payload']['verification_log'], self.initial_log)
                if kind == 'proof_config':
                    self.assertIn('#[verifier::rlimit(20)]', verifier.calls[0]['source'])
                else:
                    self.assertIn('assert(n <= 10);', verifier.calls[0]['source'])
        self.assertEqual(payloads[0], payloads[1])
        self.assertNotIn('while ', payloads[0]['source'])

    def test_no_change_is_reported_to_next_diagnosis_and_model_changes_strategy(self):
        with tempfile.TemporaryDirectory() as temporary:
            out, specification, source, initial = self.fixture(temporary)
            client = FeedbackClient([
                (DIAGNOSE, {'kind': 'proof_completion'}), (COMPLETE, self.empty_proof),
                (DIAGNOSE, {'kind': 'proof_config'}), (CONFIGURE, self.configuration),
            ])
            verifier = FeedbackVerifier([('proved', self.proved_log)])
            result = run_repairs(out, self.code, specification, initial, verifier, client,
                                 'synthetic-feedback', max_iterations=2)
            second_diagnosis = client.calls[2]['payload']
            self.assertEqual(second_diagnosis['source'], source)
            self.assertEqual(second_diagnosis['verification_log'], self.initial_log)
            self.assertEqual(len(second_diagnosis['history']), 1)
            attempt = second_diagnosis['history'][0]
            self.assertEqual(attempt['diagnosis'], {'kind': 'proof_completion'})
            self.assertEqual(attempt['decision'], self.empty_proof)
            self.assertEqual(attempt['outcome']['status'], 'no_change')
            self.assertEqual(client.calls[3]['payload']['source'], source)
            self.assertEqual(client.calls[3]['payload']['verification_log'], self.initial_log)
            self.assertEqual(len(verifier.calls), 1)
            self.assertIn('round2', str(verifier.calls[0]['path']))
            self.assert_no_verification(out / 'agent3/round1')
            self.assertEqual(read_json(out / 'agent3/round1/repair_PS3.json'), self.empty_proof)
            self.assertEqual(result['status'], 'proved')
            self.assertEqual(client.steps, [])

    def test_next_diagnosis_and_repair_use_latest_verified_source_and_log(self):
        failure_log = synthetic_log('error: assertion failed after the first synthetic patch\n'
                                    'verification results:: 0 verified, 1 errors')
        first = self.proof(text='assert(n >= 0);')
        second = self.proof(site='solve.stmt1')
        with tempfile.TemporaryDirectory() as temporary:
            out, specification, source, initial = self.fixture(temporary)
            client = FeedbackClient([
                (DIAGNOSE, {'kind': 'proof_completion'}), (COMPLETE, first),
                (DIAGNOSE, {'kind': 'proof_completion'}), (COMPLETE, second),
            ])
            verifier = FeedbackVerifier([('unproved', failure_log), ('proved', self.proved_log)])
            result = run_repairs(out, self.code, specification, initial, verifier, client,
                                 'synthetic-feedback', max_iterations=2)
            for call in client.calls[2:]:
                self.assertEqual(call['payload']['source'], verifier.calls[0]['source'])
                self.assertEqual(call['payload']['verification_log'], failure_log)
            history = client.calls[2]['payload']['history']
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]['decision'], first)
            self.assertEqual(history[0]['outcome']['status'], 'unproved')
            self.assertEqual(history[0]['outcome']['reason'],
                             read_json(out / 'agent3/round1/verification.json')['reason'])
            self.assertEqual(client.calls[3]['payload']['annotations'], first['annotations'])
            final_source = verifier.calls[1]['source']
            self.assertEqual(current_annotations(final_source), first['annotations'] + second['annotations'])
            self.assertEqual(strip_annotations(final_source), source)
            self.assertEqual((out / 'agent3/verification.rs').read_text(), final_source)
            self.assertEqual((out / 'agent3/verification.log').read_text(), self.proved_log)
            self.assertEqual(result['status'], 'proved')
            self.assertEqual(client.steps, [])

    def test_other_diagnosis_records_ps4_without_patch_or_new_verification(self):
        with tempfile.TemporaryDirectory() as temporary:
            out, specification, source, initial = self.fixture(temporary)
            client = FeedbackClient([(DIAGNOSE, {'kind': 'other'})])
            verifier = FeedbackVerifier([])
            result = run_repairs(out, self.code, specification, initial, verifier, client,
                                 'synthetic-feedback', max_iterations=3)
            self.assertEqual([call['stage'] for call in client.calls], [DIAGNOSE])
            self.assertEqual(verifier.calls, [])
            self.assert_original_result(result, initial)
            self.assertEqual(result['repair']['situation'], 'PS4')
            self.assertEqual(result['repair']['label'], '其他')
            self.assertEqual(result['repair']['stop_reason'], 'other')
            self.assertFalse(result['repair']['applied'])
            self.assertEqual(read_json(out / 'agent3/round1/diagnosis.json'), {'kind': 'other'})
            self.assertEqual((out / 'agent2/verification.rs').read_text(), source)
            self.assertEqual(read_json(out / 'agent2/verification.json'), initial)
            self.assertEqual(list((out / 'agent3').rglob('repair_PS*.json')), [])
            self.assert_no_verification(out / 'agent3/round1')
            self.assert_no_verification(out / 'agent3')

    def test_other_after_applied_repair_preserves_latest_actual_source_log_and_verdict(self):
        failure_log = synthetic_log('error: postcondition still not satisfied after the synthetic patch')
        with tempfile.TemporaryDirectory() as temporary:
            out, specification, source, initial = self.fixture(temporary)
            client = FeedbackClient([
                (DIAGNOSE, {'kind': 'proof_completion'}), (COMPLETE, self.proof()),
                (DIAGNOSE, {'kind': 'other'}),
            ])
            verifier = FeedbackVerifier([('unproved', failure_log)])
            result = run_repairs(out, self.code, specification, initial, verifier, client,
                                 'synthetic-feedback', max_iterations=3)
            self.assertEqual([call['stage'] for call in client.calls], [DIAGNOSE, COMPLETE, DIAGNOSE])
            self.assertEqual(len(verifier.calls), 1)
            self.assertEqual(result['status'], 'unproved')
            self.assertEqual(result['verification_outcome'], 'unproved')
            self.assertEqual(result['unit'], str(out / 'agent3/round1/verification.rs'))
            self.assertEqual(result['repair']['iterations'], 2)
            self.assertEqual(result['repair']['situation'], 'PS4')
            self.assertEqual(result['repair']['label'], '其他')
            self.assertEqual(result['repair']['stop_reason'], 'other')
            self.assertTrue(result['repair']['applied'])
            self.assertFalse(result['repair']['last_applied'])
            self.assertEqual(result['repair']['decision'], 'agent3/round1/repair_PS3.json')
            self.assertEqual(result['repair']['diagnosis'], 'agent3/round2/diagnosis.json')
            self.assertEqual(client.calls[-1]['payload']['source'], verifier.calls[0]['source'])
            self.assertEqual(client.calls[-1]['payload']['verification_log'], failure_log)
            self.assertEqual((out / 'agent3/verification.rs').read_text(), verifier.calls[0]['source'])
            self.assertEqual((out / 'agent3/verification.log').read_text(), failure_log)
            self.assertEqual(read_json(out / 'agent3/verification.json'), result)
            self.assertEqual((out / 'agent2/verification.rs').read_text(), source)
            self.assertEqual(read_json(out / 'agent2/verification.json'), initial)
            self.assertEqual(list((out / 'agent3/round2').glob('repair_*.json')), [])
            self.assert_no_verification(out / 'agent3/round2')
            self.assertFalse((out / 'agent3/round3').exists())
            self.assertEqual(client.steps, [])

    def test_diagnosis_error_or_invalid_response_stops_without_fallback(self):
        for response, exception in ((LLMError('Synthetic diagnosis provider failure'), LLMError),
                                    ({'kind': 'unrecognized'}, ValueError),
                                    ({'kind': 'proof_config', 'reason': 'extra field'}, ValueError)):
            with self.subTest(response=response), tempfile.TemporaryDirectory() as temporary:
                out, specification, _, initial = self.fixture(temporary)
                # The agent must validate even if a provider ignores its schema.
                client = FeedbackClient([(DIAGNOSE, response)], validate_responses=False)
                verifier = FeedbackVerifier([])
                with self.assertRaises(exception):
                    run_repairs(out, self.code, specification, initial, verifier, client,
                                'synthetic-feedback', max_iterations=3)
                self.assertEqual([call['stage'] for call in client.calls], [DIAGNOSE])
                self.assertEqual(verifier.calls, [])
                self.assertEqual(read_json(out / 'agent2/verification.json'), initial)
                error = read_json(out / 'agent3/round1/error.json')
                self.assertEqual(error['status'], 'failed')
                self.assertIn(exception.__name__, error['error'])
                self.assert_no_verification(out / 'agent3/round1')
                self.assert_no_verification(out / 'agent3')

    def test_later_diagnosis_error_retains_the_last_actual_verification(self):
        failure_log = synthetic_log('error: assertion failed after a synthetic patch')
        with tempfile.TemporaryDirectory() as temporary:
            out, specification, _, initial = self.fixture(temporary)
            client = FeedbackClient([
                (DIAGNOSE, {'kind': 'proof_completion'}), (COMPLETE, self.proof()),
                (DIAGNOSE, LLMError('Synthetic second diagnosis failure')),
            ])
            verifier = FeedbackVerifier([('unproved', failure_log)])
            with self.assertRaises(LLMError):
                run_repairs(out, self.code, specification, initial, verifier, client,
                            'synthetic-feedback', max_iterations=3)
            saved = read_json(out / 'agent3/verification.json')
            self.assertEqual(saved['status'], 'unproved')
            self.assertIn('/round1/', saved['unit'])
            self.assertEqual(saved['repair']['stop_reason'], 'error')
            self.assertEqual(saved['repair']['iterations'], 2)
            self.assertEqual((out / 'agent3/verification.rs').read_text(), verifier.calls[0]['source'])
            self.assertEqual((out / 'agent3/verification.log').read_text(), failure_log)
            self.assertTrue((out / 'agent3/round2/error.json').is_file())
            self.assert_no_verification(out / 'agent3/round2')
            self.assertEqual(len(verifier.calls), 1)

    def test_first_patch_failure_keeps_diagnosis_reviewable_without_a_new_verdict(self):
        with tempfile.TemporaryDirectory() as temporary:
            out, specification, _, initial = self.fixture(temporary)
            client = FeedbackClient([
                (DIAGNOSE, {'kind': 'proof_completion'}),
                (COMPLETE, LLMError('Synthetic repair provider failure')),
            ])
            verifier = FeedbackVerifier([])
            with self.assertRaises(LLMError):
                run_repairs(out, self.code, specification, initial, verifier, client,
                            'synthetic-feedback', max_iterations=3)
            baseline = {'correctness': True}
            write_json(out / '.debug/baseline.json', baseline)
            sample = Sample('synthetic-feedback', 'Return the input.', self.code,
                            'synthetic-fixture', 0, baseline)
            summary = _summary(sample, out)
            self.assertEqual(summary['artifacts']['repair_diagnosis'],
                             'agent3/round1/diagnosis.json')
            self.assertEqual(summary['verification'], initial)
            self.assertEqual(verifier.calls, [])
            self.assert_no_verification(out / 'agent3/round1')
            self.assert_no_verification(out / 'agent3')

    def test_three_no_change_rounds_grow_history_without_verification(self):
        with tempfile.TemporaryDirectory() as temporary:
            out, specification, source, initial = self.fixture(temporary)
            client = FeedbackClient([
                step for _ in range(3)
                for step in ((DIAGNOSE, {'kind': 'proof_completion'}), (COMPLETE, self.empty_proof))
            ])
            verifier = FeedbackVerifier([])
            result = run_repairs(out, self.code, specification, initial, verifier, client,
                                 'synthetic-feedback', max_iterations=3)
            self.assertEqual([call['stage'] for call in client.calls], [DIAGNOSE, COMPLETE] * 3)
            for index in range(3):
                diagnosis = client.calls[index * 2]['payload']
                repair = client.calls[index * 2 + 1]['payload']
                self.assertEqual(diagnosis['source'], source)
                self.assertEqual(diagnosis['verification_log'], self.initial_log)
                self.assertEqual(len(diagnosis['history']), index)
                for attempt in diagnosis['history']:
                    self.assertEqual(attempt['decision'], self.empty_proof)
                    self.assertEqual(attempt['outcome']['status'], 'no_change')
                if index:
                    self.assertEqual(repair['previous_attempt'],
                                     {'outcome': 'no_change', 'decision': self.empty_proof})
                self.assert_no_verification(out / 'agent3' / ('round' + str(index + 1)))
            self.assertEqual(verifier.calls, [])
            self.assert_original_result(result, initial)
            self.assertEqual(result['repair']['iterations'], 3)
            self.assertEqual(result['repair']['stop_reason'], 'no_change')
            self.assertFalse(result['repair']['applied'])
            self.assert_no_verification(out / 'agent3')
            self.assertEqual(client.steps, [])


if __name__ == '__main__':
    unittest.main()
