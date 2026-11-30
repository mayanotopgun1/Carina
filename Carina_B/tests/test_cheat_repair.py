"""EX1 orchestration fixtures; no external models or CodeNet experiment results."""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.cheat_repair import run_cheat_repairs
from Carina_B.carina_b.inventory import strip_comments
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
        return {'annotations': [],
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
        write_json(directory / 'spec_round2.json', spec)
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
            write_json(out / 'agent3/round3/repair_PS2.json', {
                'reason': 'Unverified normal suggestion.', 'functions': self.decision(99)['functions']})
            for name in ('verification.rs', 'verification.log', 'verification.json'):
                (out / 'agent3' / name).write_bytes((out / 'agent3/round2' / name).read_bytes())
            before = self.normal_snapshot(out)
            client = ScriptedClient([{
                'annotations': [],
                'functions': [{'name': 'solve', 'contract':
                               'requires x <= 10,\nensures result as int == x as int + 3,'}],
            }])
            result = self.run_engine(out, original, normal, RecordedVerifier(['proved']), client)
            payload = client.calls[0][2]
            self.assertEqual(payload['source'], strip_comments((out / 'agent3/round2/verification.rs').read_text()))
            self.assertNotIn('manual experiment retained', payload['source'])
            self.assertEqual(payload['verification_log'], (out / 'agent3/round2/verification.log').read_text())
            self.assertEqual(payload['specification'], current)
            repaired = Path(result['unit']).read_text()
            self.assertIn('#[verifier::spinoff_prover]', repaired)
            # Unreferenced mathematical helpers remain available for a later
            # proof iteration even when this contract spells out x + 3.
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
            client = ScriptedClient([{'annotations': [], 'functions': [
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

    def test_empty_patches_recheck_and_use_the_remaining_rounds(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, spec, normal = self.prepare(Path(tmp))
            client = ScriptedClient([{'annotations': [], 'functions': []}] * 3)
            verifier = RecordedVerifier(['unproved'] * 3)
            result = self.run_engine(out, spec, normal, verifier, client, max_iterations=3)
            self.assertEqual(len(client.calls), 3)
            self.assertEqual(len(verifier.calls), 3)
            self.assertEqual(result['cheat']['stop_reason'], 'iteration_limit')
            self.assertEqual(result['cheat']['iterations'], 3)
            self.assertEqual(result['unit'], str(out / 'agent3/EX1/round3/verification.rs'))
            self.assertTrue(all(source == Path(normal['unit']).read_bytes()
                                for _, source in verifier.calls))

    def test_empty_patch_after_an_edit_still_rechecks_the_latest_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, spec, normal = self.prepare(Path(tmp))
            client = ScriptedClient([self.decision(3), {'annotations': [], 'functions': []}])
            verifier = RecordedVerifier(['unproved', 'unproved'])
            result = self.run_engine(out, spec, normal, verifier, client)
            self.assertEqual(len(verifier.calls), 2)
            self.assertEqual(verifier.calls[0][1], verifier.calls[1][1])
            self.assertEqual(result['cheat']['stop_reason'], 'iteration_limit')
            self.assertEqual(result['cheat']['iterations'], 2)
            self.assertTrue(result['cheat']['applied'])
            self.assertEqual(result['unit'], str(out / 'agent3/EX1/round2/verification.rs'))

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

    def test_ps4_classification_also_stops_direct_cheat_entry_without_new_artifacts(self):
        for status in ('unproved', 'spec_error'):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                out, spec, normal = self.prepare(Path(tmp), status=status)
                normal['repair'] = {'situation': 'PS4', 'label': '其他',
                                    'stop_reason': 'other', 'applied': False}
                write_json(out / 'agent2/verification.json', normal)
                before = self.normal_snapshot(out)
                client = ScriptedClient([])
                verifier = RecordedVerifier([])
                result = self.run_engine(out, spec, normal, verifier, client)
                self.assertEqual(result['status'], status)
                self.assertEqual(result['unit'], normal['unit'])
                self.assertEqual(result['log'], normal['log'])
                self.assertEqual(result['repair'], normal['repair'])
                self.assertEqual(result['cheat']['stop_reason'], 'other')
                self.assertEqual(result['cheat']['iterations'], 0)
                self.assertFalse(result['cheat']['applied'])
                self.assertEqual(client.calls, [])
                self.assertEqual(verifier.calls, [])
                self.assertEqual(before, self.normal_snapshot(out))
                self.assertFalse((out / 'agent3').exists())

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
            invalid = {'annotations': [], 'functions': [
                {'name': 'solve', 'source': 'fn solve(x: u32) -> u32 { x + 1 }'}]}
            with patch('Carina_B.carina_b.cheat_repair.checkpoint', return_value=invalid):
                with self.assertRaises(ValueError):
                    self.run_engine(out, spec, normal, verifier, ScriptedClient([]))
            self.assertEqual(verifier.calls, [])
            self.assertEqual(before, self.normal_snapshot(out))

    def test_proof_only_change_reverifies_without_altering_the_contract_or_body(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, spec, normal = self.prepare(Path(tmp))
            before = self.normal_snapshot(out)
            source = (out / 'agent2/verification.rs').read_text()
            proof = {'site': 'solve.entry', 'kind': 'proof', 'text': 'assert(x <= 10);'}
            client = ScriptedClient([{'functions': [], 'annotations': [proof]}])
            verifier = RecordedVerifier(['proved'])
            result = self.run_engine(out, spec, normal, verifier, client)
            self.assertEqual(result['status'], 'proved')
            self.assertEqual(len(verifier.calls), 1)
            self.assertEqual(strip_annotations(Path(result['unit']).read_text()), source)
            self.assertEqual(current_annotations(Path(result['unit']).read_text()), [proof])
            self.assertEqual(read_json(out / 'agent3/EX1/spec.json'), spec)
            self.assertEqual(before, self.normal_snapshot(out))
            payload = client.calls[0][2]
            self.assertIn('solve.entry', [site['id'] for site in payload['sites']])
            self.assertEqual(payload['annotations'], [])
            decision = read_json(out / 'agent3/EX1/repair_EX1.json')
            self.assertEqual(set(decision), {'functions', 'annotations'})

    def test_specification_and_proof_changes_are_applied_in_the_same_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, spec, normal = self.prepare(Path(tmp))
            before = self.normal_snapshot(out)
            proof = {'site': 'solve.entry', 'kind': 'proof', 'text': 'assert(x <= 10);'}
            decision = {**self.decision(), 'annotations': [proof]}
            client = ScriptedClient([decision])
            verifier = RecordedVerifier(['proved'])
            result = self.run_engine(out, spec, normal, verifier, client)
            updated = copy.deepcopy(spec)
            updated['functions'][0]['spec'] = decision['functions'][0]['spec']
            proposed = Path(result['unit']).read_text()
            self.assertEqual(strip_annotations(proposed), compose_verus(self.code, updated))
            self.assertEqual(current_annotations(proposed), [proof])
            self.assertEqual(len(verifier.calls), 1)
            self.assertEqual(before, self.normal_snapshot(out))

    def test_each_round_can_update_and_remove_the_previous_rounds_owned_proof(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, spec, normal = self.prepare(Path(tmp))
            source = (out / 'agent2/verification.rs').read_text()
            first = {'site': 'solve.entry', 'kind': 'proof', 'text': 'assert(x <= 10);'}
            second = {**first, 'text': 'assert(x <= 10);\nassert(x + 2 <= 12);'}
            removed = {**first, 'text': ''}
            client = ScriptedClient([
                {'functions': [], 'annotations': [first]},
                {'functions': [], 'annotations': [second]},
                {'functions': [], 'annotations': [removed]},
            ])
            verifier = RecordedVerifier(['unproved', 'unproved', 'unproved'])
            result = self.run_engine(out, spec, normal, verifier, client, max_iterations=3)
            self.assertEqual(len(verifier.calls), 3)
            self.assertEqual(client.calls[1][2]['annotations'], [first])
            self.assertEqual(client.calls[2][2]['annotations'], [second])
            self.assertEqual(client.calls[1][2]['source'], verifier.calls[0][1].decode())
            self.assertEqual(client.calls[2][2]['source'], verifier.calls[1][1].decode())
            self.assertEqual(Path(result['unit']).read_text(), source)
            self.assertEqual(read_json(out / 'agent3/EX1/annotations.json'), {'annotations': []})

    def loop_fixture(self, root):
        code = ('fn solve(n: u32) -> u32 {\n    let mut i = 0u32;\n'
                '    while i < n {\n        i += 1;\n    }\n    i\n}\n')
        specification = {'functions': [{'name': 'solve', 'spec': '',
                                        'contract': 'ensures result == n,', 'attributes': []}]}
        out = root / 'run1'
        directory = out / 'agent2'
        directory.mkdir(parents=True)
        source = directory / 'verification.rs'
        source.write_text(compose_verus(code, specification))
        write_json(directory / 'spec_round2.json', specification)
        normal = RecordedVerifier(['unproved']).verify(source, directory)
        normal.update(input_modified=False, target_function='solve')
        write_json(directory / 'verification.json', normal)
        return out, specification, normal, code

    def test_loop_invariant_is_inserted_at_the_registered_loop_and_keeps_its_body(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, spec, normal, code = self.loop_fixture(Path(tmp))
            source = (out / 'agent2/verification.rs').read_text()
            annotation = {'site': 'solve.loop1', 'kind': 'invariant', 'text': 'invariant i <= n,'}
            client = ScriptedClient([{'functions': [], 'annotations': [annotation]}])
            verifier = RecordedVerifier(['proved'])
            result = run_cheat_repairs(out, code, spec, normal, verifier, client,
                                      'loop-fixture', code, max_iterations=1)
            proposed = Path(result['unit']).read_text()
            self.assertEqual(strip_annotations(proposed), source)
            self.assertIn('while i < n', proposed)
            self.assertIn('invariant i <= n,', proposed)
            self.assertIn('i += 1;', proposed)
            self.assertEqual(current_annotations(proposed), [annotation])
            site = next(item for item in client.calls[0][2]['sites'] if item['id'] == 'solve.loop1')
            self.assertEqual(site['kind'], 'invariant')
            self.assertEqual(len(verifier.calls), 1)

    def test_cached_proof_with_an_unknown_site_cannot_reach_the_verifier(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, spec, normal = self.prepare(Path(tmp))
            before = self.normal_snapshot(out)
            invalid = {'functions': [], 'annotations': [
                {'site': 'missing', 'kind': 'proof', 'text': 'assert(true);'}]}
            verifier = RecordedVerifier([])
            with patch('Carina_B.carina_b.cheat_repair.checkpoint', return_value=invalid):
                with self.assertRaises(ValueError):
                    self.run_engine(out, spec, normal, verifier, ScriptedClient([]))
            self.assertEqual(verifier.calls, [])
            self.assertEqual(before, self.normal_snapshot(out))

    def test_handwritten_loop_invariant_can_be_replaced_then_removed_across_rounds(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, spec, normal, code = self.loop_fixture(Path(tmp))
            source_path = out / 'agent2/verification.rs'
            original = source_path.read_text().replace(
                'while i < n {', 'while i < n\n        invariant i <= n + 1,\n    {')
            source_path.write_text(original)
            normal['input_modified'] = True
            write_json(out / 'agent2/verification.json', normal)
            before = self.normal_snapshot(out)
            fixed = {'site': 'solve.existingInvariant1', 'kind': 'invariant',
                     'text': 'invariant i <= n,\ndecreases n as int - i as int,'}
            client = ScriptedClient([
                {'functions': [], 'annotations': [fixed]},
                {'functions': [], 'annotations': [{**fixed, 'text': ''}]},
            ])
            verifier = RecordedVerifier(['unproved', 'unproved'])
            result = run_cheat_repairs(out, code, spec, normal, verifier, client,
                                      'handwritten-loop-fixture', code, max_iterations=2)
            self.assertEqual(len(verifier.calls), 2)
            self.assertEqual(client.calls[0][2]['annotations'], [{
                **fixed, 'text': 'invariant i <= n + 1,'}])
            self.assertEqual(client.calls[1][2]['annotations'], [fixed])
            first_source = verifier.calls[0][1].decode()
            self.assertIn(fixed['text'], first_source)
            self.assertNotIn('invariant i <= n + 1,', first_source)
            final_source = Path(result['unit']).read_text()
            self.assertNotIn('invariant', final_source)
            self.assertNotIn('decreases', final_source)
            self.assertIn('i += 1;', final_source)
            self.assertEqual(''.join(final_source.split()),
                             ''.join(original.replace('invariant i <= n + 1,', '').split()))
            self.assertEqual(read_json(out / 'agent3/EX1/annotations.json'), {'annotations': []})
            self.assertEqual(before, self.normal_snapshot(out))

    def test_same_round_updates_spec_and_handwritten_proof_while_preserving_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, spec, normal, code = self.loop_fixture(Path(tmp))
            old_math = 'pub open spec fn allowance(n: int) -> bool { n <= 10 }'
            new_math = 'pub open spec fn allowance(n: int) -> bool { n <= 5 }'
            spec['functions'][0].update(
                spec=old_math,
                contract='requires _carina_spec_solve::allowance(n as int),\nensures result == n,')
            source_path = out / 'agent2/verification.rs'
            original = compose_verus(code, spec).replace(
                'while i < n {', 'while i < n\n        invariant i <= n + 1,\n    {')
            source_path.write_text(original)
            write_json(out / 'agent2/spec_round2.json', spec)
            normal['input_modified'] = True
            write_json(out / 'agent2/verification.json', normal)
            before = self.normal_snapshot(out)
            proof = {'site': 'solve.existingInvariant1', 'kind': 'invariant',
                     'text': 'invariant i <= n,\ndecreases n as int - i as int,'}
            client = ScriptedClient([{'functions': [{'name': 'solve', 'spec': new_math}],
                                      'annotations': [proof]}])
            verifier = RecordedVerifier(['proved'])
            result = run_cheat_repairs(out, code, spec, normal, verifier, client,
                                      'joint-handwritten-fixture', code, max_iterations=1)
            self.assertEqual(result['status'], 'proved')
            self.assertEqual(len(verifier.calls), 1)
            proposed = Path(result['unit']).read_text()
            self.assertIn(new_math, proposed)
            self.assertIn(proof['text'], proposed)
            self.assertNotIn('invariant i <= n + 1,', proposed)
            normalized = proposed.replace(new_math, old_math).replace(proof['text'], '')
            self.assertEqual(''.join(normalized.split()),
                             ''.join(original.replace('invariant i <= n + 1,', '').split()))
            self.assertEqual(before, self.normal_snapshot(out))

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_actual_verus_proves_a_loop_after_a_proof_only_ex1_patch(self):
        # Both model output and program are fixed engineering fixtures; Verus
        # actually checks the original and annotated units without an API call.
        with tempfile.TemporaryDirectory() as tmp:
            out, spec, _, code = self.loop_fixture(Path(tmp))
            verifier = RustVerifier(timeout=60, crate_type='lib')
            normal = verifier.verify(out / 'agent2/verification.rs', out / 'agent2')
            self.assertEqual(normal['status'], 'spec_error', normal)
            self.assertIn('decreases', (out / 'agent2/verification.log').read_text())
            normal['input_modified'] = False
            original = (out / 'agent2/verification.rs').read_text()
            annotation = {'site': 'solve.loop1', 'kind': 'invariant',
                          'text': 'invariant i <= n,\ndecreases n as int - i as int,'}
            client = ScriptedClient([{'functions': [], 'annotations': [annotation]}])
            result = run_cheat_repairs(out, code, spec, normal, verifier, client,
                                      'real-verus-loop-fixture', code, max_iterations=1)
            self.assertEqual(result['status'], 'proved', result)
            self.assertEqual(strip_annotations(Path(result['unit']).read_text()), original)
            self.assertEqual((out / 'agent2/verification.rs').read_text(), original)
            self.assertEqual(read_json(out / 'agent3/EX1/spec.json'), spec)
            self.assert_cheat_marks(result)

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
