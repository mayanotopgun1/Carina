"""Normal proof completion fixtures, independent of dataset labels and models."""
import copy
import tempfile
import unittest
from pathlib import Path

from Carina_B.carina_b.repair import run_repairs
from Carina_B.carina_b.storage import read_json, write_json
from Carina_B.carina_b.verifier import (RustVerifier, classify_verification,
                                       compose_verus, discover_verus)


class CompletionClient:
    model = 'recorded-proof-completion-fixture'

    def __init__(self, texts):
        self.texts = iter(texts)
        self.calls = []
        self.diagnosis_calls = []

    def complete_json(self, stage, function_id, system, payload, validator, schema):
        if stage == 'agent3-diagnose':
            self.diagnosis_calls.append(copy.deepcopy(payload))
            result = {'kind': 'proof_completion'}
            validator(result)
            return result
        self.calls.append((stage, copy.deepcopy(payload)))
        text = next(self.texts)
        if stage == 'agent3-repair-PS1':
            result = {'reason': 'Recorded empty proof setting suggestion.', 'functions': []}
        else:
            if not text:
                result = {'reason': 'No local proof change selected.', 'annotations': []}
                validator(result)
                return result
            site = next(site for site in payload['sites']
                        if site['kind'] == ('invariant' if 'invariant' in text else 'proof'))
            result = {'reason': 'Recorded local proof annotation.', 'annotations': [
                {'site': site['id'], 'kind': site['kind'], 'text': text}]}
        validator(result)
        return result


class CompletionVerifier:
    def __init__(self, statuses):
        self.statuses = iter(statuses)
        self.sources = []

    def verify(self, path, directory):
        self.sources.append(path.read_text())
        status = next(self.statuses)
        log = directory / 'verification.log'
        if status == 'spec_error' and 'unknown_local' in path.read_text():
            line = next(number for number, text in enumerate(path.read_text().splitlines(), 1)
                        if 'unknown_local' in text)
            diagnostic = ('error[E0425]: cannot find value `unknown_local` in this scope\n'
                          ' --> ' + str(path) + ':' + str(line) + ':1\n')
        else:
            diagnostic = 'Recorded ' + status + '\n'
        log.write_text(diagnostic)
        result = classify_verification({'status': status, 'unit': str(path), 'log': str(log)})
        write_json(directory / 'verification.json', result)
        return result


class ProofCompletionTests(unittest.TestCase):
    code = ('fn solve(n: u32) -> u32 {\n'
            '    let mut i = 0u32;\n'
            '    while i < n {\n'
            '        i = i + 1;\n'
            '    }\n'
            '    i\n}\n')
    invariant = 'invariant i <= n, n <= 100,\ndecreases n - i,'

    def prepare(self, root, code=None, manual=False):
        out = Path(root) / 'run1'
        (out / '.debug').mkdir(parents=True)
        (out / 'agent2').mkdir()
        code = self.code if code is None else code
        spec = {'functions': [{'name': 'solve', 'spec': '', 'attributes': [],
                               'contract': 'requires n <= 100,\nensures result == n,'}]}
        source = compose_verus(code, spec)
        if manual:
            source = '// retained manual note\r\n' + source.replace('\n', '\r\n')
        path = out / 'agent2/verification.rs'
        path.write_bytes(source.encode())
        (out / '.debug/verification_input.rs').write_bytes(source.encode())
        (out / 'agent2/verification.log').write_text('Recorded initial unproved\n')
        write_json(out / 'agent2/spec_round2.json', spec)
        initial = classify_verification({'status': 'unproved', 'unit': str(path),
                                         'log': str(out / 'agent2/verification.log'),
                                         'input_modified': manual})
        write_json(out / 'agent2/verification.json', initial)
        return out, code, spec, initial, source

    def test_strategy_names_include_other_and_keep_legacy_alias(self):
        from Carina_B.carina_b.strategies import STRATEGIES, strategy_code
        self.assertEqual({len(name) for code, name in STRATEGIES.items() if code != 'PS4'}, {4})
        self.assertEqual(STRATEGIES['PS4'], '其他')
        self.assertEqual(strategy_code('PS4'), 'PS4')
        self.assertEqual(strategy_code('S4'), 'PS3')

    def test_next_round_receives_latest_annotations_source_and_diagnostics(self):
        from Carina_B.carina_b.proof_annotations import strip_annotations
        with tempfile.TemporaryDirectory() as tmp:
            out, code, spec, initial, original = self.prepare(tmp)
            client = CompletionClient(['invariant unknown_local <= n,', self.invariant])
            verifier = CompletionVerifier(['spec_error', 'proved'])
            result = run_repairs(out, code, spec, initial, verifier, client, 'fixture', 3)
            self.assertEqual([item[0] for item in client.calls],
                             ['agent3-repair-PS3', 'agent3-repair-PS3'])
            self.assertEqual(len(client.diagnosis_calls), 2)
            self.assertEqual(client.calls[1][1]['source'], verifier.sources[0])
            self.assertEqual(client.calls[1][1]['verification_log'],
                             (out / 'agent3/round1/verification.log').read_text())
            self.assertIn('unknown_local', client.calls[1][1]['annotations'][0]['text'])
            self.assertNotIn('unknown_local', verifier.sources[1])
            self.assertEqual(strip_annotations(verifier.sources[1]), original)
            self.assertEqual(read_json(out / 'agent3/spec.json'), spec)
            self.assertEqual(result['repair']['situation'], 'PS3')
            self.assertEqual(result['repair']['label'], '证明补全')
            self.assertEqual(result['repair']['iterations'], 2)
            self.assertEqual(result['status'], 'proved')
            self.assertTrue((out / 'agent3/round2/annotations.json').is_file())
            self.assertEqual((out / 'agent2/verification.rs').read_bytes(), original.encode())

    def test_empty_local_proof_retries_with_the_same_diagnostic_and_last_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, code, spec, initial, _ = self.prepare(tmp, 'fn solve(n: u32) -> u32 { n }')
            client = CompletionClient(['', 'assert(true);'])
            verifier = CompletionVerifier(['proved'])
            result = run_repairs(out, code, spec, initial, verifier, client, 'fixture', 3)
            self.assertEqual([item[0] for item in client.calls],
                             ['agent3-repair-PS3', 'agent3-repair-PS3'])
            self.assertEqual(len(client.diagnosis_calls), 2)
            self.assertEqual(client.calls[1][1]['source'], client.calls[0][1]['source'])
            self.assertEqual(client.calls[1][1]['verification_log'], client.calls[0][1]['verification_log'])
            self.assertNotIn('strategy', client.calls[1][1]['previous_attempt'])
            self.assertEqual(client.calls[1][1]['previous_attempt']['outcome'], 'no_change')
            self.assertEqual(client.diagnosis_calls[1]['history'][0]['outcome']['status'], 'no_change')
            self.assertFalse((out / 'agent3/round1/verification.json').exists())
            self.assertEqual(len(verifier.sources), 1)
            self.assertEqual(result['repair']['iterations'], 2)
            self.assertEqual(result['status'], 'proved')

    def test_completion_retains_manual_source_and_line_endings(self):
        from Carina_B.carina_b.proof_annotations import strip_annotations
        with tempfile.TemporaryDirectory() as tmp:
            out, code, spec, initial, original = self.prepare(tmp, manual=True)
            result = run_repairs(out, code, spec, initial, CompletionVerifier(['proved']),
                                 CompletionClient([self.invariant]), 'fixture', 1)
            actual = Path(result['unit']).read_bytes().decode()
            self.assertEqual(strip_annotations(actual), original)
            self.assertFalse((out / 'agent3/spec.json').exists())
            self.assertTrue(result['input_modified'])

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_actual_verus_checks_invariant_without_changing_implementation_or_goal(self):
        from Carina_B.carina_b.proof_annotations import strip_annotations
        with tempfile.TemporaryDirectory() as tmp:
            out, code, spec, _, original = self.prepare(tmp)
            verifier = RustVerifier(timeout=60, crate_type='lib')
            initial = verifier.verify(out / 'agent2/verification.rs', out / 'agent2')
            self.assertIn(initial['status'], {'unproved', 'spec_error'}, initial)
            initial['input_modified'] = False
            result = run_repairs(out, code, spec, initial, verifier,
                                 CompletionClient([self.invariant]), 'fixture', 3)
            self.assertEqual(result['status'], 'proved', result)
            self.assertEqual(strip_annotations(Path(result['unit']).read_text()), original)
            self.assertEqual(read_json(out / 'agent3/spec.json'), spec)

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_added_proof_cannot_make_an_incorrect_return_satisfy_the_fixed_contract(self):
        from Carina_B.carina_b.proof_annotations import strip_annotations
        with tempfile.TemporaryDirectory() as tmp:
            bad_code = self.code.replace('    i\n}', '    i + 1\n}')
            out, code, spec, _, original = self.prepare(tmp, bad_code)
            verifier = RustVerifier(timeout=60, crate_type='lib')
            initial = verifier.verify(out / 'agent2/verification.rs', out / 'agent2')
            initial['input_modified'] = False
            result = run_repairs(out, code, spec, initial, verifier,
                                 CompletionClient([self.invariant]), 'fixture', 1)
            self.assertEqual(result['status'], 'unproved', result)
            self.assertEqual(strip_annotations(Path(result['unit']).read_text()), original)
            self.assertEqual(read_json(out / 'agent3/spec.json'), spec)


if __name__ == '__main__':
    unittest.main()
