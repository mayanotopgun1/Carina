"""Iteration-engine fixtures exercise orchestration, not dataset selection."""
import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from Carina_B.carina_b.llm import LLMError
from Carina_B.carina_b.proof_annotations import strip_annotations
from Carina_B.carina_b.repair import run_repairs
from Carina_B.carina_b.storage import read_json, write_json
from Carina_B.carina_b.verifier import (RustVerifier, classify_verification,
                                       compose_verus, discover_verus)


class SequenceClient:
    model = 'iteration-test-client'

    def __init__(self, responses, diagnoses=None):
        self.responses = iter(responses)
        self.diagnoses = iter(diagnoses) if diagnoses is not None else None
        self.diagnosis_calls = []
        self.calls = []

    def complete_json(self, stage, local_id, system, payload, validator, schema):
        if stage == 'agent3-diagnose':
            self.diagnosis_calls.append(copy.deepcopy(payload))
            value = {'kind': next(self.diagnoses) if self.diagnoses is not None else 'syntax'}
            validator(value)
            return value
        self.calls.append((stage, local_id, copy.deepcopy(payload)))
        value = next(self.responses)
        if isinstance(value, Exception):
            raise value
        validator(value)
        return copy.deepcopy(value)


class SequenceVerifier:
    def __init__(self, statuses):
        self.statuses = iter(statuses)
        self.sources = []

    def verify(self, path, directory):
        self.sources.append(path.read_text())
        response = next(self.statuses)
        status, diagnostic = response if isinstance(response, tuple) else (response, 'Recorded ' + response)
        log = directory / 'verification.log'
        log.write_text(diagnostic + '\n', encoding='utf-8')
        result = classify_verification({
            'status': status, 'unit': str(path), 'log': str(log),
            'counts': {'verified': int(status == 'proved'), 'errors': int(status == 'unproved')},
        })
        write_json(directory / 'verification.json', result)
        return result


class RepairIterationTests(unittest.TestCase):
    broken_spec = 'pub open spec fn product(a int, b: int) -> int { a * b }'
    fixed_spec = 'pub open spec fn product(a: int, b: int) -> int { a * b }'
    broken_contract = ('requires 1 <= a <= 100,\nrequires 1 <= b <= 100,\n'
                       'ensures result as int == _carina_spec_solve::product(a as int, b as int),')
    fixed_contract = ('requires 1 <= a <= 100, 1 <= b <= 100,\n'
                      'ensures result as int == _carina_spec_solve::product(a as int, b as int),')

    def fixture(self, directory, body='a * b', modified=False):
        out = Path(directory) / 'run1'
        (out / '.debug').mkdir(parents=True)
        (out / 'agent2').mkdir()
        code = 'fn solve(a: i32, b: i32) -> i32 { ' + body + ' }'
        specification = {'functions': [{'name': 'solve', 'spec': self.broken_spec,
                                       'contract': self.broken_contract, 'attributes': []}]}
        source = compose_verus(code, specification)
        if modified:
            source = '// user note\n' + source.replace('{ ' + body + ' }', '{ a + b }', 1)
            source = source.replace('1 <= a <= 100', '2 <= a <= 100')
        (out / '.debug/verification_input.rs').write_bytes(source.encode())
        (out / 'agent2/verification.rs').write_bytes(source.encode())
        (out / 'agent2/verification.log').write_text('Recorded initial spec_error\n')
        write_json(out / 'agent2/spec_round2.json', specification)
        initial = classify_verification({'status': 'spec_error',
                                         'unit': str(out / 'agent2/verification.rs'),
                                         'log': str(out / 'agent2/verification.log')})
        initial.update(input_modified=modified, target_function='solve',
                       proof_scope='edited_verification_unit' if modified else 'selected_source_function',
                       whole_program_requirement_proved=False, program_proved=False)
        return out, code, specification, initial

    def decisions(self):
        return [
            {'reason': 'Repair the contract declaration.',
             'functions': [{'name': 'solve', 'contract': self.fixed_contract}]},
            {'reason': 'Repair the parameter declaration.',
             'functions': [{'name': 'solve', 'spec': self.fixed_spec}]},
            {'reason': 'Enable nonlinear arithmetic.',
             'functions': [{'name': 'solve', 'attributes': ['#[verifier::nonlinear]']}]},
        ]

    def test_three_rounds_use_latest_feedback_and_accumulate_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, code, spec, initial = self.fixture(tmp)
            original = {p.name: p.read_bytes() for p in (out / 'agent2').iterdir()}
            client = SequenceClient(self.decisions(), ['syntax', 'syntax', 'proof_config'])
            verifier = SequenceVerifier(['spec_error', ('unproved', 'error: resource limit exceeded'), 'proved'])
            with self.assertLogs('Carina_B.carina_b.repair', level='WARNING') as logs:
                result = run_repairs(out, code, spec, initial, verifier, client, 'local-id')
            self.assertEqual([call[0] for call in client.calls],
                             ['agent3-repair-PS2', 'agent3-repair-PS2', 'agent3-repair-PS1'])
            self.assertEqual(len(client.diagnosis_calls), 3)
            for index in range(3):
                self.assertTrue(any('\033[1;31m' in line and f'{index + 1}/3' in line
                                    for line in logs.output))
            self.assertEqual(client.calls[1][2]['verification_log'], 'Recorded spec_error\n')
            self.assertEqual(client.calls[2][2]['verification_log'], 'error: resource limit exceeded\n')
            self.assertEqual(client.calls[1][2]['specification']['functions'][0]['contract'],
                             self.fixed_contract)
            self.assertIn(self.fixed_contract, verifier.sources[1])
            self.assertIn(self.fixed_spec, verifier.sources[2])
            self.assertIn('#[verifier::nonlinear]', verifier.sources[2])
            self.assertEqual(result['status'], 'proved')
            self.assertEqual(result['repair']['iterations'], 3)
            self.assertEqual(result['repair']['stop_reason'], 'proved')
            self.assertEqual(result['repair']['decision'], 'agent3/round3/repair_PS1.json')
            self.assertIn('/round3/', result['unit'])
            self.assertEqual(result['input_sha256'], hashlib.sha256(verifier.sources[-1].encode()).hexdigest())
            self.assertEqual(read_json(out / 'agent3/spec.json')['functions'][0]['attributes'],
                             ['#[verifier::nonlinear]'])
            for number in range(1, 4):
                round_dir = out / 'agent3' / ('round' + str(number))
                self.assertTrue((round_dir / 'verification.json').is_file())
                self.assertNotIn(b'\033', (round_dir / 'verification.log').read_bytes())
            self.assertEqual((out / 'agent3/verification.rs').read_bytes(),
                             (out / 'agent3/round3/verification.rs').read_bytes())
            self.assertEqual(original, {p.name: p.read_bytes() for p in (out / 'agent2').iterdir()})

    def test_empty_later_decision_preserves_last_real_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, code, spec, initial = self.fixture(tmp)
            client = SequenceClient([self.decisions()[0],
                                     {'reason': 'No further syntax change.', 'functions': []},
                                     {'reason': 'No further syntax change.', 'functions': []}])
            verifier = SequenceVerifier(['spec_error'])
            result = run_repairs(out, code, spec, initial, verifier, client, 'id')
            self.assertEqual(len(verifier.sources), 1)
            self.assertEqual(result['repair']['iterations'], 3)
            self.assertTrue(result['repair']['applied'])
            self.assertFalse(result['repair']['last_applied'])
            self.assertEqual(result['repair']['stop_reason'], 'no_change')
            self.assertIn('/round1/', result['unit'])
            self.assertEqual(result['repair']['decision'], 'agent3/round3/repair_PS2.json')
            self.assertFalse((out / 'agent3/round2/verification.json').exists())
            self.assertEqual(read_json(out / 'agent3/verification.json'), result)

    def test_iteration_limit_retains_failure_and_zero_does_not_call_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, code, spec, initial = self.fixture(tmp)
            client = SequenceClient(self.decisions())
            verifier = SequenceVerifier(['spec_error'])
            result = run_repairs(out, code, spec, initial, verifier, client, 'id', max_iterations=1)
            self.assertEqual(len(client.calls), 1)
            self.assertEqual(result['status'], 'spec_error')
            self.assertEqual(result['repair']['stop_reason'], 'iteration_limit')
        with tempfile.TemporaryDirectory() as tmp:
            out, code, spec, initial = self.fixture(tmp)
            client = SequenceClient([])
            verifier = SequenceVerifier([])
            self.assertEqual(run_repairs(out, code, spec, initial, verifier, client, 'id',
                                         max_iterations=0), initial)
            self.assertEqual(client.calls, [])
            self.assertFalse((out / 'agent3').exists())
            for limit in (-1, True, 1.5):
                with self.subTest(limit=limit), self.assertRaises(ValueError):
                    run_repairs(out, code, spec, initial, verifier, client, 'id', max_iterations=limit)

    def test_provider_failure_keeps_the_previous_actual_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, code, spec, initial = self.fixture(tmp)
            client = SequenceClient([self.decisions()[0], LLMError('recorded provider failure')])
            verifier = SequenceVerifier(['spec_error'])
            with self.assertRaises(LLMError):
                run_repairs(out, code, spec, initial, verifier, client, 'id')
            saved = read_json(out / 'agent3/verification.json')
            self.assertEqual(saved['status'], 'spec_error')
            self.assertIn('/round1/', saved['unit'])
            self.assertEqual(saved['repair']['iterations'], 2)
            self.assertEqual(saved['repair']['stop_reason'], 'error')
            self.assertTrue((out / 'agent3/round2/error.json').is_file())
            self.assertFalse((out / 'agent3/round2/verification.log').exists())

    def test_manual_body_and_contract_survive_multiple_nonconflicting_repairs(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, code, spec, initial = self.fixture(tmp, modified=True)
            original_source = (out / 'agent2/verification.rs').read_bytes()
            client = SequenceClient([
                {'reason': 'Repair the parameter declaration.',
                 'functions': [{'name': 'solve', 'spec': self.fixed_spec}]},
                {'reason': 'Enable nonlinear arithmetic.',
                 'functions': [{'name': 'solve', 'attributes': ['#[verifier::nonlinear]']}]},
            ], ['syntax', 'proof_config'])
            verifier = SequenceVerifier([('unproved', 'error: resource limit exceeded'), 'proved'])
            result = run_repairs(out, code, spec, initial, verifier, client, 'id')
            self.assertEqual(result['repair']['iterations'], 2)
            self.assertEqual(result['proof_scope'], 'edited_verification_unit')
            for source in verifier.sources:
                self.assertIn('// user note', source)
                self.assertIn('{ a + b }', source)
                self.assertIn('2 <= a <= 100', source)
            self.assertEqual((out / 'agent2/verification.rs').read_bytes(), original_source)
            self.assertFalse((out / 'agent3/spec.json').exists())
            self.assertFalse(list((out / 'agent3').glob('round*/spec.json')))

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_real_verus_can_reach_third_round_without_changing_original_body(self):
        for body, expected in (('a * b', 'proved'), ('a + b', 'unproved')):
            with self.subTest(body=body), tempfile.TemporaryDirectory() as tmp:
                out, code, spec, initial = self.fixture(tmp, body=body)
                verifier = RustVerifier(crate_type='lib')
                actual = verifier.verify(out / 'agent2/verification.rs', out / 'agent2')
                self.assertEqual(actual['status'], 'spec_error')
                actual.update(input_modified=False, proof_scope='selected_source_function',
                              whole_program_requirement_proved=False)
                proof = {'reason': 'Establish product bounds with a local nonlinear proof.',
                         'annotations': [{'site': 'solve.entry', 'kind': 'proof', 'text':
                         'proof { assert(1 <= (a as int) * (b as int) && (a as int) * (b as int) <= 10000) '
                         'by(nonlinear_arith) requires 1 <= a as int <= 100, 1 <= b as int <= 100; }'}]}
                client = SequenceClient(self.decisions()[:2] + [proof],
                                        ['syntax', 'syntax', 'proof_completion'])
                result = run_repairs(out, code, spec, actual, verifier, client, 'id')
                self.assertEqual([call[0] for call in client.calls],
                                 ['agent3-repair-PS2', 'agent3-repair-PS2', 'agent3-repair-PS3'])
                self.assertEqual(result['status'], expected,
                                 (out / 'agent3/verification.log').read_text())
                self.assertEqual(result['repair']['iterations'], 3)
                self.assertIn('{ ' + body + ' }', strip_annotations((out / 'agent3/verification.rs').read_text()))


if __name__ == '__main__':
    unittest.main()
