"""EX1 orchestration fixtures; no external models or CodeNet experiment results."""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.cheat_repair import run_cheat_repairs
from Carina_B.carina_b.llm import LLMError
from Carina_B.carina_b.proof_annotations import (
    apply_annotations, current_annotations, discover_sites, strip_annotations,
)
from Carina_B.carina_b.repair import merge_proof_attributes, merge_syntax_repair
from Carina_B.carina_b.storage import read_json, write_json
from Carina_B.carina_b.verifier import (
    RustVerifier, classify_verification, compose_verus, discover_verus,
)


class ScriptedClient:
    model = 'recorded-cheat-repair-fixture'

    def __init__(self, decisions):
        self.decisions = iter(decisions)
        self.calls = []

    def complete_json(self, stage, function_id, system, payload, validator, schema):
        self.calls.append((stage, function_id, copy.deepcopy(payload)))
        decision = next(self.decisions)
        if isinstance(decision, Exception):
            raise decision
        validator(decision)
        return copy.deepcopy(decision)


class RecordedVerifier:
    """Write explicitly recorded artifacts for testing orchestration only."""
    def __init__(self, statuses):
        self.statuses = iter(statuses)
        self.calls = []

    def verify(self, path, out_dir):
        path, out_dir = Path(path).resolve(), Path(out_dir).resolve()
        self.calls.append((path, path.read_bytes()))
        status = next(self.statuses)
        if isinstance(status, Exception):
            raise status
        out_dir.mkdir(parents=True, exist_ok=True)
        log = out_dir / 'verification.log'
        log.write_text('Recorded fixture verifier: ' + status + '\n', encoding='utf-8')
        result = classify_verification({
            'status': status, 'unit': str(path), 'log': str(log),
            'reason': 'Recorded orchestration fixture only',
            'returncode': 0 if status == 'proved' else 1,
        })
        write_json(out_dir / 'verification.json', result)
        return result


class CheatRepairTests(unittest.TestCase):
    code = 'fn solve(x: u32) -> u32 {\n    x + 2\n}\n'
    implementation = code + 'fn main() { println!("{}", solve(1)); }\n'

    def specification(self):
        return {'functions': [{
            'name': 'solve',
            'spec': 'pub open spec fn goal(x: int) -> int { x + 1 }',
            'contract': ('requires x <= 10,\n'
                         'ensures result as int == _carina_spec_solve::goal(x as int),'),
            'attributes': [],
        }]}

    def decision(self, delta=2):
        return {'reason': 'Match the contract to the unchanged fixture body.',
                'functions': [{'name': 'solve',
                               'spec': 'pub open spec fn goal(x: int) -> int { x + ' + str(delta) + ' }'}]}

    def prepare(self, root, status='unproved', source=None):
        out = root / 'run1'
        directory = out / 'agent2'
        directory.mkdir(parents=True)
        spec = self.specification()
        source = compose_verus(self.code, spec) if source is None else source
        path = directory / 'verification.rs'
        path.write_bytes(source.encode('utf-8'))
        write_json(directory / 'spec.json', spec)
        result = RecordedVerifier([status]).verify(path, directory)
        result.update(target_function='solve', input_modified=source != compose_verus(self.code, spec),
                      proof_scope='selected_source_function', source_lines={'start': 1, 'end': 3},
                      whole_program_requirement_proved=False)
        write_json(directory / 'verification.json', result)
        return out, spec, result

    def normal_snapshot(self, out):
        return {path.relative_to(out).as_posix(): path.read_bytes()
                for stage in ('agent2', 'agent3') for path in (out / stage).rglob('*')
                if path.is_file() and 'EX1' not in path.relative_to(out / stage).parts}

    def run_engine(self, out, spec, normal, verifier, client, **kwargs):
        return run_cheat_repairs(out, self.code, spec, normal, verifier, client,
                                 'fixture-only', self.implementation, **kwargs)

    def assert_cheat_marks(self, result):
        self.assertEqual(result['verification_mode'], 'cheat')
        self.assertIs(result['cheat_mode'], True)
        self.assertIs(result['requirements_fidelity'], False)
        self.assertEqual(result['proof_scope'], 'cheat_contracts')
        self.assertIs(result['program_proved'], False)
        self.assertIs(result['whole_program_requirement_proved'], False)

    def test_two_rounds_use_latest_source_log_and_spec_without_overwriting_normal(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, spec, normal = self.prepare(Path(tmp))
            before = self.normal_snapshot(out)
            client = ScriptedClient([self.decision(3), self.decision(2)])
            verifier = RecordedVerifier(['unproved', 'proved'])
            with self.assertLogs('Carina_B.carina_b.cheat_repair', level='WARNING') as logs:
                result = self.run_engine(out, spec, normal, verifier, client)
            self.assertEqual(before, self.normal_snapshot(out))
            self.assertEqual(len(client.calls), 2)
            self.assertEqual(len(verifier.calls), 2)
            self.assertIn('\033[1;31m', logs.output[0])
            self.assertIn('1/2', logs.output[0])
            self.assertIn('2/2', logs.output[1])
            first, second = (call[2] for call in client.calls)
            self.assertEqual(first['source'], (out / 'agent2/verification.rs').read_text())
            self.assertEqual(first['implementation'], self.implementation)
            self.assertEqual(second['source'], (out / 'agent3/EX1/round1/verification.rs').read_text())
            self.assertEqual(second['verification_log'], (out / 'agent3/EX1/round1/verification.log').read_text())
            self.assertIn('x + 3', second['specification']['functions'][0]['spec'])
            for number in (1, 2):
                directory = out / ('agent3/EX1/round' + str(number))
                for artifact in ('repair_EX1.json', 'verification.rs', 'verification.log', 'verification.json'):
                    self.assertTrue((directory / artifact).is_file(), artifact)
                self.assertIn('{\n    x + 2\n}', (directory / 'verification.rs').read_text())
                self.assert_cheat_marks(read_json(directory / 'verification.json'))
            self.assertEqual(result['status'], 'proved')
            self.assertEqual(result['cheat']['iterations'], 2)
            self.assertEqual(result['cheat']['max_iterations'], 2)
            self.assertEqual(result['cheat']['stop_reason'], 'proved')
            self.assertIs(result['cheat']['applied'], True)
            self.assertEqual(result['unit'], str(out / 'agent3/EX1/round2/verification.rs'))
            self.assertEqual((out / 'agent3/EX1/verification.rs').read_bytes(), verifier.calls[-1][1])
            self.assertEqual(result, read_json(out / 'agent3/EX1/verification.json'))
            self.assertEqual(spec, self.specification())
            self.assertEqual(normal['status'], 'unproved')

    def test_replays_completed_normal_decisions_and_preserves_manual_body(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, original, normal = self.prepare(Path(tmp))
            first = {'reason': 'Ordinary proof setting.', 'functions': [
                {'name': 'solve', 'attributes': ['#[verifier::spinoff_prover]']}]}
            second = {'reason': 'Ordinary mathematical syntax repair.', 'functions': [
                {'name': 'solve', 'spec': 'pub open spec fn goal(x: int) -> int { x + 2 }'}]}
            current = original
            for number, decision in ((1, first), (2, second)):
                situation = 'PS1' if number == 1 else 'PS2'
                current = (merge_proof_attributes if number == 1 else merge_syntax_repair)(current, decision)
                directory = out / ('agent3/round' + str(number))
                directory.mkdir(parents=True)
                write_json(directory / ('repair_' + situation + '.json'), decision)
                edited_source = compose_verus(self.code, current).replace(
                    '    x + 2\n', '    x + 3 // manual experiment retained\n')
                path = directory / 'verification.rs'
                path.write_text(edited_source, encoding='utf-8')
                normal = RecordedVerifier(['unproved']).verify(path, directory)
                normal.update(input_modified=True, repair={
                    'situation': situation, 'iterations': number, 'max_iterations': 3,
                    'applied': True, 'last_applied': True, 'stop_reason': 'iteration_limit'})
                write_json(directory / 'verification.json', normal)
            # An unverified third-round suggestion must never become the base.
            write_json(out / 'agent3/round3/repair_PS2.json', self.decision(99))
            for name in ('verification.rs', 'verification.log', 'verification.json'):
                (out / 'agent3' / name).write_bytes((out / 'agent3/round2' / name).read_bytes())
            before = self.normal_snapshot(out)
            client = ScriptedClient([{
                'reason': 'Cheating output relation for the current manual body.',
                'functions': [{'name': 'solve', 'contract':
                               'requires x <= 10,\nensures result as int == x as int + 3,'}],
            }])
            result = self.run_engine(out, original, normal, RecordedVerifier(['proved']), client)
            payload = client.calls[0][2]
            self.assertEqual(payload['source'], (out / 'agent3/round2/verification.rs').read_text())
            self.assertEqual(payload['verification_log'], (out / 'agent3/round2/verification.log').read_text())
            self.assertEqual(payload['specification'], current)
            repaired = Path(result['unit']).read_text()
            self.assertIn('#[verifier::spinoff_prover]', repaired)
            self.assertIn('pub open spec fn goal(x: int) -> int { x + 2 }', repaired)
            self.assertIn('x + 3 // manual experiment retained', repaired)
            self.assertNotIn('x + 99', repaired)
            self.assertEqual(before, self.normal_snapshot(out))
            self.assertIs(result['input_modified'], True)
            self.assertFalse((out / 'agent3/EX1/spec.json').exists())
            self.assertFalse((out / 'agent3/EX1/round1/spec.json').exists())

    def test_manual_contract_conflict_preserves_input_and_avoids_a_verifier_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            canonical = compose_verus(self.code, self.specification())
            edited = canonical.replace('ensures result as int == _carina_spec_solve::goal(x as int),',
                                       'ensures result as int == x as int + 9,')
            out, spec, normal = self.prepare(Path(tmp), source=edited)
            before = self.normal_snapshot(out)
            client = ScriptedClient([{'reason': 'Alternate relation.', 'functions': [
                {'name': 'solve', 'contract': 'requires x <= 10,\nensures result as int == x as int + 2,'}]}])
            verifier = RecordedVerifier([])
            result = self.run_engine(out, spec, normal, verifier, client)
            self.assertEqual(result['cheat']['stop_reason'], 'conflict')
            self.assertFalse(result['cheat']['applied'])
            self.assertEqual(result['unit'], normal['unit'])
            self.assertEqual(verifier.calls, [])
            self.assertEqual(before, self.normal_snapshot(out))
            self.assertFalse((out / 'agent3/EX1/verification.log').exists())

    def test_inherits_normal_proof_annotations_across_a_round_without_reverification(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, original, normal = self.prepare(Path(tmp))
            # A PS1 suggestion without a change consumed a normal attempt but
            # produced no verification. Replay must not demand a round1 proof.
            write_json(out / 'agent3/round1/repair_PS1.json', {
                'reason': 'No configuration change.', 'functions': [],
            })
            base = compose_verus(self.code, original)
            entry = next(site for site in discover_sites(base, ['solve'])
                         if site['id'] == 'solve.entry')
            annotation = {'site': entry['id'], 'kind': 'proof', 'text': 'assert(x <= 10);'}
            proof_decision = {'reason': 'Expose the fixed input bound.', 'annotations': [annotation]}
            source = apply_annotations(base, proof_decision, ['solve'])
            directory = out / 'agent3/round2'
            directory.mkdir(parents=True)
            path = directory / 'verification.rs'
            path.write_text(source, encoding='utf-8')
            write_json(directory / 'repair_PS3.json', proof_decision)
            normal = RecordedVerifier(['unproved']).verify(path, directory)
            normal.update(input_modified=False, repair={
                'situation': 'PS3', 'iterations': 2, 'max_iterations': 3,
                'applied': True, 'last_applied': True,
                'decision': 'agent3/round2/repair_PS3.json', 'stop_reason': 'iteration_limit',
            })
            write_json(directory / 'verification.json', normal)
            for name in ('verification.rs', 'verification.log', 'verification.json'):
                (out / 'agent3' / name).write_bytes((directory / name).read_bytes())
            before = self.normal_snapshot(out)
            client = ScriptedClient([self.decision(2)])
            result = self.run_engine(out, original, normal, RecordedVerifier(['proved']), client)
            self.assertEqual(result['status'], 'proved')
            self.assertEqual(client.calls[0][2]['specification'], original)
            proposed = Path(result['unit']).read_text(encoding='utf-8')
            self.assertEqual(current_annotations(proposed), [annotation])
            self.assertEqual(strip_annotations(proposed), compose_verus(self.code, {
                'functions': [{**original['functions'][0],
                               'spec': 'pub open spec fn goal(x: int) -> int { x + 2 }'}],
            }))
            self.assertEqual(read_json(out / 'agent3/EX1/annotations.json'), {'annotations': [annotation]})
            self.assertEqual(before, self.normal_snapshot(out))

    def test_replays_historical_strategy_codes_without_renaming_old_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, original, normal = self.prepare(Path(tmp))
            decision = {'reason': 'Historical proof configuration.', 'functions': [
                {'name': 'solve', 'attributes': ['#[verifier::spinoff_prover]']}]}
            current = merge_proof_attributes(original, decision)
            directory = out / 'agent3/round1'
            directory.mkdir(parents=True)
            path = directory / 'verification.rs'
            path.write_text(compose_verus(self.code, current), encoding='utf-8')
            write_json(directory / 'repair_S1.json', decision)
            normal = RecordedVerifier(['unproved']).verify(path, directory)
            normal.update(input_modified=False, repair={
                'situation': 'S1', 'iterations': 1, 'applied': True,
                'decision': 'agent3/round1/repair_S1.json', 'stop_reason': 'iteration_limit',
            })
            write_json(directory / 'verification.json', normal)
            before = self.normal_snapshot(out)
            client = ScriptedClient([self.decision(2)])
            result = self.run_engine(out, original, normal, RecordedVerifier(['proved']), client)
            self.assertEqual(result['status'], 'proved')
            self.assertEqual(client.calls[0][2]['specification'], current)
            self.assertEqual(before, self.normal_snapshot(out))
            self.assertFalse((directory / 'repair_PS1.json').exists())

    def test_no_change_stops_and_does_not_invent_a_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, spec, normal = self.prepare(Path(tmp))
            client = ScriptedClient([{'reason': 'No contract change supplied.', 'functions': []}])
            verifier = RecordedVerifier([])
            result = self.run_engine(out, spec, normal, verifier, client)
            self.assertEqual(result['cheat']['stop_reason'], 'no_change')
            self.assertEqual(result['cheat']['iterations'], 1)
            self.assertFalse(result['cheat']['applied'])
            self.assertEqual(result['unit'], normal['unit'])
            self.assertEqual(verifier.calls, [])
            self.assertFalse((out / 'agent3/EX1/round1/verification.rs').exists())
            self.assertFalse((out / 'agent3/EX1/verification.log').exists())
            self.assertFalse((out / 'agent3/EX1/verification.json').exists())
            self.assertEqual(read_json(out / 'agent3/EX1/repair_status.json')['cheat']['stop_reason'], 'no_change')

    def test_no_change_after_real_round_retains_that_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, spec, normal = self.prepare(Path(tmp))
            client = ScriptedClient([self.decision(3), {'reason': 'No further change.', 'functions': []}])
            verifier = RecordedVerifier(['unproved'])
            result = self.run_engine(out, spec, normal, verifier, client)
            self.assertEqual(len(verifier.calls), 1)
            self.assertEqual(result['cheat']['stop_reason'], 'no_change')
            self.assertEqual(result['cheat']['iterations'], 2)
            self.assertTrue(result['cheat']['applied'])
            self.assertEqual(result['unit'], str(out / 'agent3/EX1/round1/verification.rs'))
            self.assertFalse((out / 'agent3/EX1/round2/verification.json').exists())

    def test_model_or_verifier_failure_keeps_the_last_real_s3_result_and_normal_material(self):
        for failure in ('model', 'verifier'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                out, spec, normal = self.prepare(Path(tmp))
                before = self.normal_snapshot(out)
                client = ScriptedClient([self.decision(3),
                                         LLMError('fixture request failed') if failure == 'model' else self.decision(2)])
                verifier = RecordedVerifier(['unproved', RuntimeError('fixture verifier failed')])
                with self.assertRaises(LLMError if failure == 'model' else RuntimeError):
                    self.run_engine(out, spec, normal, verifier, client)
                saved = read_json(out / 'agent3/EX1/verification.json')
                self.assertEqual(saved['status'], 'unproved')
                self.assertEqual(saved['unit'], str(out / 'agent3/EX1/round1/verification.rs'))
                self.assertTrue(saved['cheat']['applied'])
                self.assertEqual(saved['cheat']['stop_reason'], 'error')
                self.assertEqual(saved['cheat']['iterations'], 2)
                self.assertEqual((out / 'agent3/EX1/verification.rs').read_bytes(), verifier.calls[0][1])
                self.assertTrue((out / 'agent3/EX1/round2/error.json').is_file())
                self.assertEqual(before, self.normal_snapshot(out))
                self.assert_cheat_marks(saved)

    def test_capability_execution_and_normal_model_errors_never_start_cheating(self):
        for status in ('proved', 'unsupported', 'no_goals', 'tool_error', 'timeout', 'unavailable'):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                out, spec, normal = self.prepare(Path(tmp), status=status)
                client = ScriptedClient([])
                verifier = RecordedVerifier([])
                result = self.run_engine(out, spec, normal, verifier, client)
                self.assertEqual(result['cheat']['stop_reason'], 'not_applicable')
                self.assertFalse(result['cheat']['applied'])
                self.assertEqual(client.calls, [])
                self.assertEqual(verifier.calls, [])
                self.assertFalse((out / 'agent3/EX1').exists())
        with tempfile.TemporaryDirectory() as tmp:
            out, spec, normal = self.prepare(Path(tmp))
            normal['repair'] = {'stop_reason': 'error', 'applied': False}
            client = ScriptedClient([])
            result = self.run_engine(out, spec, normal, RecordedVerifier([]), client)
            self.assertEqual(result['cheat']['stop_reason'], 'not_applicable')
            self.assertEqual(client.calls, [])

    def test_zero_iterations_and_missing_code_never_call_models(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, spec, normal = self.prepare(Path(tmp))
            before = self.normal_snapshot(out)
            client = ScriptedClient([])
            verifier = RecordedVerifier([])
            disabled = self.run_engine(out, spec, normal, verifier, client, max_iterations=0)
            self.assertEqual(disabled['cheat']['stop_reason'], 'disabled')
            missing = run_cheat_repairs(out, None, spec, normal, verifier, client,
                                        'fixture-only', self.implementation)
            self.assertEqual(missing['cheat']['stop_reason'], 'conflict')
            self.assertFalse(missing['cheat']['applied'])
            self.assertEqual(missing['cheat']['iterations'], 0)
            self.assertEqual(client.calls, [])
            self.assertEqual(verifier.calls, [])
            self.assertEqual(before, self.normal_snapshot(out))
            for value in (-1, True, 2.5, '2'):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    self.run_engine(out, spec, normal, verifier, client, max_iterations=value)

    def test_verifier_environment_failure_stops_without_a_second_model_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, spec, normal = self.prepare(Path(tmp))
            client = ScriptedClient([self.decision()])
            verifier = RecordedVerifier(['tool_error'])
            result = self.run_engine(out, spec, normal, verifier, client)
            self.assertEqual(result['status'], 'tool_error')
            self.assertEqual(result['execution_status'], 'error')
            self.assertEqual(result['cheat']['stop_reason'], 'tool_error')
            self.assertEqual(len(client.calls), 1)
            self.assertEqual(len(verifier.calls), 1)

    def test_cached_response_cannot_replace_an_implementation(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, spec, normal = self.prepare(Path(tmp))
            before = self.normal_snapshot(out)
            verifier = RecordedVerifier([])
            invalid = {'reason': 'Invalid fixture response.', 'functions': [
                {'name': 'solve', 'source': 'fn solve(x: u32) -> u32 { x + 1 }'}]}
            with patch('Carina_B.carina_b.cheat_repair.checkpoint', return_value=invalid):
                with self.assertRaises(ValueError):
                    self.run_engine(out, spec, normal, verifier, ScriptedClient([]))
            self.assertEqual(verifier.calls, [])
            self.assertEqual(before, self.normal_snapshot(out))

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_actual_verus_proves_changed_contract_while_body_and_normal_failure_remain(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, spec, _ = self.prepare(Path(tmp))
            verifier = RustVerifier(timeout=60, crate_type='lib')
            normal = verifier.verify(out / 'agent2/verification.rs', out / 'agent2')
            self.assertEqual(normal['status'], 'unproved', normal)
            before = self.normal_snapshot(out)
            client = ScriptedClient([self.decision()])
            result = self.run_engine(out, spec, normal, verifier, client)
            self.assertEqual(result['status'], 'proved', result)
            self.assertEqual(result['cheat']['iterations'], 1)
            self.assertEqual(result['verification_outcome'], 'proved')
            self.assertIn('{\n    x + 2\n}', Path(result['unit']).read_text())
            self.assertEqual(before, self.normal_snapshot(out))
            self.assertEqual(read_json(out / 'agent2/verification.json')['status'], 'unproved')
            self.assert_cheat_marks(result)


if __name__ == '__main__':
    unittest.main()
