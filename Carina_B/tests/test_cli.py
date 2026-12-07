import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.cli import main
from Carina_B.carina_b.config import RunConfig
from Carina_B.carina_b.llm import LLMError
from Carina_B.carina_b.storage import read_json, write_json
from Carina_B.tests.test_pipeline import recorded_abstract_spec, recorded_source_bindings
from Carina_B.carina_b.verifier import discover_verus


class RecordedClient:
    """Exercise the real agent and pipeline with recorded model responses."""

    model = 'cli-test-client'

    def __init__(self):
        self.calls = []
        self.diagnosis_calls = []
        self.fail_round2 = False
        self.fail_repair = False
        self.repair = {'reason': 'No additional proof annotation selected.', 'functions': []}
        self.syntax_repair = {'reason': 'No syntax correction selected.', 'functions': []}
        self.proof_completion = {'reason': 'No local proof addition selected.', 'annotations': []}
        self.cheat_repair = {'functions': [], 'annotations': []}
        self.cheat_decisions = None

    def complete_json(self, stage, sample_id, system, payload, validator, schema):
        if stage == 'agent3-diagnose':
            self.diagnosis_calls.append(payload)
            result = {'kind': 'proof_completion'}
            validator(result)
            return result
        self.calls.append((stage, payload))
        if stage == 'agent1-req-round1':
            result = {'requirement': '1. Return the successor of an integer below 10.'}
        elif stage == 'agent1-req-round2':
            if self.fail_round2:
                raise LLMError('Recorded temporary provider failure')
            result = {'functions': [
                {'name': 'solve', 'signature': 'fn solve(x: i32) -> i32',
                 'description': 'Return the successor of input x.',
                 'variable_mapping': [{'concept': 'input integer', 'binding': 'parameter x: i32'}]},
                {'name': 'main', 'signature': 'fn main()',
                 'description': 'Program entry with no returned value.', 'variable_mapping': []},
            ]}
        elif stage == 'agent2-spec-round1':
            result = recorded_abstract_spec(
                'pub open spec fn successor(x: int) -> int { x + 1 }',
                'requires 0 <= x < 10, '
                'ensures result as int == _carina_spec_solve::successor(x as int),')
        elif stage == 'agent2-spec-round2':
            result = recorded_source_bindings(payload)
        elif stage == 'agent3-repair-PS1':
            if self.fail_repair:
                raise LLMError('Recorded repair provider failure')
            result = self.repair
        elif stage == 'agent3-repair-PS2':
            if self.fail_repair:
                raise LLMError('Recorded repair provider failure')
            result = self.syntax_repair
        elif stage == 'agent3-repair-PS3':
            if self.fail_repair:
                raise LLMError('Recorded repair provider failure')
            result = self.proof_completion
        elif stage == 'agent3-repair-EX1':
            if self.fail_repair:
                raise LLMError('Recorded repair provider failure')
            result = next(self.cheat_decisions) if self.cheat_decisions is not None else self.cheat_repair
        elif stage == 'agent4-req-trans':
            result = {'requirement': '1. Return the successor of an integer below 10.'}
        elif stage == 'agent5-drift-check':
            result = {'verdict': 'consistent', 'summary': '无实质语义偏移。', 'differences': []}
        elif stage == 'agent6-test-gen':
            result = {'mode': 'stdin_stdout', 'cases': [
                {'id': 'T1', 'diff_id': 'D1', 'purpose': 'smoke', 'stdin': '1\n',
                 'oracle': {'kind': 'tokens', 'expected': '2'}}]}
        else:
            raise AssertionError(stage)
        validator(result)
        return result


class CLIRunSelectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runs = self.root / 'runs'
        self.input = self.root / 'sample.json'
        self.input.write_text(json.dumps({
            'description': 'For 0 <= x < 10, return x + 1.',
            'code': 'fn solve(x: i32) -> i32 { x + 1 }\nfn main() {}',
            'correctness': True,
        }), encoding='utf-8')
        self.client = RecordedClient()
        for patcher in (
            patch('Carina_B.carina_b.cli.load_config', return_value=RunConfig(req_round2_enabled=True)),
            patch('Carina_B.carina_b.storage.RUNS_ROOT', self.runs),
            patch('Carina_B.carina_b.pipeline.create_client', return_value=self.client),
            patch('Carina_B.carina_b.cli.logging.basicConfig'),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def invoke(self, stage, *extra, **options):
        stdout, stderr = io.StringIO(), io.StringIO()
        args = [stage, '--json', '--input', str(options.get('input_path', self.input)), *extra]
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(args)
        self.assertEqual(code, options.get('expected', 0), stdout.getvalue() + stderr.getvalue())
        return stdout.getvalue(), stderr.getvalue()

    def run_names(self):
        if not self.runs.exists():
            return []
        return sorted(path.name for path in self.runs.iterdir()
                      if path.is_dir() and path.name.startswith('run') and path.name[3:].isdigit())

    def multi_record_input(self):
        path = self.root / 'samples.jsonl'
        record = read_json(self.input)
        records = [{**record, 'sample_id': f'sample-{row}',
                    'description': f'Case {row}: for 0 <= x < 10, return x + 1.'}
                   for row in range(3)]
        path.write_text(''.join(json.dumps(item) + '\n' for item in records), encoding='utf-8')
        return path

    def selected_row(self, run_name):
        return read_json(self.runs / run_name / '.debug/state.json')['identity']['row']

    def terminal_result(self, stdout):
        return json.loads(stdout[stdout.index('\n{') + 1:])

    def recorded_verifier(self, response):
        """Persist the diagnostics consumed by the real repair orchestration."""
        def verify(source, out_dir):
            out_dir = Path(out_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
            log = out_dir / 'verification.log'
            log.write_text('Recorded ' + response['status'] + '\n', encoding='utf-8')
            result = {**response, 'unit': str(source), 'log': str(log)}
            write_json(out_dir / 'verification.json', result)
            return result
        return verify

    def test_repeating_agent1_allocates_new_runs_and_calls_both_rounds(self):
        self.invoke('agent1')
        self.invoke('agent1')
        self.assertEqual(self.run_names(), ['run1', 'run2'])
        self.assertEqual([stage for stage, _ in self.client.calls],
                         ['agent1-req-round1', 'agent1-req-round2'] * 2)
        for name in ('run1', 'run2'):
            result = read_json(self.runs / name / 'agent1/req.json')
            self.assertEqual(result['original_requirement'], read_json(self.input)['description'])
            self.assertEqual([item['name'] for item in result['functions']], ['solve', 'main'])

    def test_round1_starts_new_runs_and_round2_continues_latest(self):
        self.invoke('agent1_round1')
        self.invoke('agent1_round1')
        self.invoke('agent1_round2')
        self.assertEqual([stage for stage, _ in self.client.calls],
                         ['agent1-req-round1', 'agent1-req-round1', 'agent1-req-round2'])
        self.assertFalse((self.runs / 'run1/agent1/req.json').exists())
        self.assertTrue((self.runs / 'run2/agent1/req.json').is_file())
        self.assertEqual(self.run_names(), ['run1', 'run2'])

    def test_agent2_uses_latest_matching_record_instead_of_allocating(self):
        self.invoke('agent1')
        self.invoke('agent1')
        other = self.root / 'other.json'
        record = read_json(self.input)
        record['description'] = 'For integers from 1 to 9, compute the successor.'
        other.write_text(json.dumps(record), encoding='utf-8')
        self.invoke('agent1', input_path=other)
        self.invoke('agent2')
        self.assertEqual(self.run_names(), ['run1', 'run2', 'run3'])
        self.assertTrue((self.runs / 'run2/agent2/spec_round1.json').is_file())
        self.assertTrue((self.runs / 'run2/agent2/spec_round2.json').is_file())
        self.assertFalse((self.runs / 'run2/agent2/spec.json').exists())
        self.assertFalse((self.runs / 'run1/agent2/spec_round2.json').exists())
        self.assertFalse((self.runs / 'run3/agent2/spec_round2.json').exists())
        self.assertEqual([payload['target']['name'] for stage, payload in self.client.calls
                          if stage == 'agent2-spec-round2'], ['solve'])

    def test_explicit_run_resumes_failed_round2_without_repeating_round1(self):
        self.client.fail_round2 = True
        self.invoke('agent1', expected=1)
        self.assertTrue((self.runs / 'run1/agent1/req_round1.json').is_file())
        self.assertFalse((self.runs / 'run1/agent1/req.json').exists())
        self.client.fail_round2 = False
        self.invoke('agent1', '--run', str(self.runs / 'run1'))
        self.assertEqual([stage for stage, _ in self.client.calls],
                         ['agent1-req-round1', 'agent1-req-round2', 'agent1-req-round2'])
        self.assertTrue((self.runs / 'run1/agent1/req.json').is_file())
        self.assertEqual(self.run_names(), ['run1'])

    def test_each_analyze_call_allocates_a_new_run(self):
        self.invoke('agent1')
        with patch('Carina_B.carina_b.cli.run_pipeline',
                   return_value={'run_status': 'complete',
                                 'verification': {'status': 'proved', 'proven': True}}) as pipeline:
            self.invoke('analyze')
            self.invoke('analyze')
        self.assertEqual([call.args[1] for call in pipeline.call_args_list],
                         [self.runs / 'run2', self.runs / 'run3'])
        self.assertTrue(all(call.kwargs == {'repair_iterations': 0, 'cheat': False,
                                           'cheat_iterations': 2}
                            for call in pipeline.call_args_list))
        self.assertEqual(self.run_names(), ['run1', 'run2', 'run3'])

    def test_verify_exit_status_distinguishes_inconclusive_results_from_tool_failure(self):
        self.invoke('agent1')
        self.invoke('agent2')
        for detail, execution, outcome, exitcode in (
            ('unproved', 'complete', 'unproved', 0),
            ('unsupported', 'complete', 'inconclusive', 0),
            ('spec_error', 'complete', 'inconclusive', 0),
            ('tool_error', 'error', 'inconclusive', 1),
        ):
            response = {'status': detail, 'reason': 'Recorded ' + detail}
            with self.subTest(detail=detail), patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                                                   side_effect=self.recorded_verifier(response)):
                stdout, _ = self.invoke('verify', expected=exitcode)
            payload = self.terminal_result(stdout)
            self.assertEqual(payload['status'], 'complete' if exitcode == 0 else 'failed')
            self.assertEqual(payload['execution_status'], execution)
            self.assertEqual(payload['verification_outcome'], outcome)
            self.assertEqual(payload['detail_status'], detail)
            self.assertIn('Recorded ' + detail, payload['reason'])
            self.assertEqual(payload['stage'], 'verify')
            self.assertEqual(payload['run'], str(self.runs / 'run1'))
            self.assertIn('当前 case:', stdout)

    def test_analyze_exit_status_uses_execution_status_separately_from_verification_outcome(self):
        for number, (detail, execution, outcome, exitcode) in enumerate((
            ('unproved', 'complete', 'unproved', 0),
            ('unsupported', 'complete', 'inconclusive', 0),
            ('spec_error', 'complete', 'inconclusive', 0),
            ('tool_error', 'error', 'inconclusive', 1),
        ), start=1):
            response = {'status': detail, 'reason': 'Recorded ' + detail}
            with self.subTest(detail=detail), patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                                                   side_effect=self.recorded_verifier(response)):
                stdout, _ = self.invoke('analyze', expected=exitcode)
            payload = self.terminal_result(stdout)
            expected_status = 'complete' if exitcode == 0 else 'failed'
            self.assertEqual(payload['status'], expected_status)
            self.assertEqual(payload['execution_status'], execution)
            self.assertEqual(payload['verification_outcome'], outcome)
            self.assertEqual(payload['detail_status'], detail)
            self.assertIn('Recorded ' + detail, payload['reason'])
            self.assertEqual(payload['stage'], 'analyze')
            self.assertTrue(Path(payload['run']).name.endswith(f'run{number}'))
            summary = read_json(Path(payload['result']))
            self.assertEqual(summary['run_status'], expected_status)
            self.assertEqual(summary['verification']['status'], detail)

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_real_verus_proof_failure_is_a_completed_analysis_with_exit_zero(self):
        record = read_json(self.input)
        record['code'] = 'fn solve(x: i32) -> i32 { x - 1 }\nfn main() {}'
        self.input.write_text(json.dumps(record), encoding='utf-8')
        stdout, _ = self.invoke('analyze')
        payload = self.terminal_result(stdout)
        self.assertEqual(payload['status'], 'complete')
        self.assertEqual(payload['execution_status'], 'complete')
        self.assertEqual(payload['verification_outcome'], 'unproved')
        self.assertEqual(payload['detail_status'], 'unproved')
        self.assertTrue(Path(payload['run']).name.endswith('run1'))
        summary = read_json(Path(payload['result']))
        self.assertEqual(summary['run_status'], 'complete')
        verification = summary['verification']
        self.assertEqual(verification['status'], 'unproved')
        self.assertIs(verification['proven'], False)
        self.assertGreater(verification['counts']['errors'], 0)
        self.assertTrue(verification['command'])
        self.assertFalse(verification['whole_program_requirement_proved'])
        self.assertEqual([stage for stage, _ in self.client.calls].count('agent3-repair-PS1'), 0)
        self.assertEqual([stage for stage, _ in self.client.calls].count('agent3-repair-PS3'), 0)
        self.assertEqual(self.client.diagnosis_calls, [])

    def test_repair_provider_failure_returns_nonzero_and_preserves_initial_result(self):
        self.invoke('agent1')
        self.invoke('agent2')
        self.client.fail_repair = True
        response = {'status': 'unproved', 'reason': 'Recorded unproved'}
        with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                   side_effect=self.recorded_verifier(response)) as verify:
            _, stderr = self.invoke('verify', '--iter', '2', expected=1)
        verify.assert_called_once()
        self.assertIn('Recorded repair provider failure', stderr)
        run = self.runs / 'run1'
        self.assertEqual(read_json(run / 'agent2/verification.json')['status'], 'unproved')
        self.assertEqual(read_json(run / '.debug/stages.json')['verify']['status'], 'failed')
        self.assertEqual(read_json(run / 'result.json')['run_status'], 'failed')

    def test_zero_repair_iterations_runs_initial_verification_without_a_model(self):
        self.invoke('agent1')
        self.invoke('agent2')
        self.client.calls.clear()
        response = {'status': 'unproved', 'reason': 'Recorded unproved'}
        with patch('Carina_B.carina_b.cli.load_config', return_value=RunConfig(
                repair_iterations=3, cheat=True, cheat_iterations=2)), \
                patch('Carina_B.carina_b.pipeline.create_client') as client, \
                patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                      side_effect=self.recorded_verifier(response)) as verify:
            stdout, _ = self.invoke('verify', '--iter', '0')
        client.assert_not_called()
        verify.assert_called_once()
        self.assertEqual(self.client.calls, [])
        self.assertEqual(self.terminal_result(stdout)['detail_status'], 'unproved')
        self.assertFalse(list((self.runs / 'run1/agent3').glob('repair_*.json')))
        self.assertFalse(list((self.runs / 'run1/agent3').glob('round*')))
        self.assertFalse((self.runs / 'run1/agent3/EX1').exists())
        self.assertEqual(read_json(self.runs / 'run1/.debug/execution_settings.json')['repair'],
                         {'iterations': 0, 'cheat_enabled': False, 'cheat_iterations': 0})

    def test_verify_and_analyze_apply_iteration_limits_only_to_ex1(self):
        self.invoke('agent1')
        self.invoke('agent2')
        response = {'status': 'proved', 'proven': True}
        with patch('Carina_B.carina_b.cli.run_stage', return_value=response) as stage:
            self.invoke('verify', '--iter', '2')
        self.assertEqual(stage.call_args.kwargs,
                         {'repair_iterations': 0, 'cheat': True, 'cheat_iterations': 2})
        with patch('Carina_B.carina_b.cli.run_pipeline', return_value={
                'run_status': 'complete', 'verification': response}) as pipeline:
            self.invoke('analyze', '--iter', '2')
        self.assertEqual(pipeline.call_args.kwargs,
                         {'repair_iterations': 0, 'cheat': True, 'cheat_iterations': 2})

    def test_verify_keeps_normal_repairs_frozen_even_when_the_config_has_a_budget(self):
        self.invoke('agent1')
        self.invoke('agent2')
        with patch('Carina_B.carina_b.cli.run_stage',
                   return_value={'status': 'proved', 'proven': True}) as stage:
            self.invoke('verify')
        self.assertEqual(stage.call_args.kwargs,
                         {'repair_iterations': 0, 'cheat': False, 'cheat_iterations': 2})

    def test_positive_iterations_run_only_ex1_and_continue_its_latest_source_and_log(self):
        self.invoke('agent1')
        self.invoke('agent2')
        self.client.calls.clear()
        self.client.cheat_decisions = iter([
            {'functions': [{'name': 'solve',
                            'contract': 'requires 0 <= x < 9, ensures result == x + 1,'}],
             'annotations': []},
            {'functions': [{'name': 'solve',
                            'contract': 'requires 0 <= x < 8, ensures result == x + 1,'}],
             'annotations': []},
        ])
        run = self.runs / 'run1'
        initial_source = (run / 'agent2/verification.rs').read_bytes()
        calls = []

        def verify(source, directory):
            calls.append((Path(source), Path(source).read_bytes()))
            response = self.recorded_verifier({
                'status': 'unproved', 'reason': 'Recorded failure ' + str(len(calls)),
            })(source, directory)
            Path(response['log']).write_text('Recorded diagnostic ' + str(len(calls)), encoding='utf-8')
            return response

        with patch('Carina_B.carina_b.verifier.RustVerifier.verify', side_effect=verify):
            stdout, _ = self.invoke('verify', '--iter', '2')
        self.assertEqual(len(calls), 3)
        self.assertEqual([stage for stage, _ in self.client.calls], ['agent3-repair-EX1'] * 2)
        self.assertEqual(self.client.diagnosis_calls, [])
        first, second = [payload for _, payload in self.client.calls]
        self.assertEqual(first['source'], initial_source.decode('utf-8'))
        self.assertEqual(second['source'], (run / 'agent3/EX1/round1/verification.rs').read_text())
        self.assertEqual(second['verification_log'], (run / 'agent3/EX1/round1/verification.log').read_text())
        self.assertIn('x < 9', second['specification']['functions'][0]['contract'])
        self.assertEqual((run / 'agent2/verification.rs').read_bytes(), initial_source)
        self.assertFalse((run / 'agent3/round1/diagnosis.json').exists())
        self.assertEqual(read_json(run / '.debug/execution_settings.json')['repair'],
                         {'iterations': 0, 'cheat_enabled': True, 'cheat_iterations': 2})
        self.assertEqual(read_json(run / 'agent3/EX1/verification.json')['cheat']['iterations'], 2)
        report = self.terminal_result(stdout)
        self.assertEqual(report['verification_outcome'], 'unproved')
        self.assertEqual(report['cheat_verification_outcome'], 'unproved')

    def test_negative_repair_limit_does_not_change_case_progress_or_allocate_a_run(self):
        self.invoke('agent1')
        state = self.runs / '.current_case.json'
        value = read_json(state)
        value[str(self.input.resolve())]['case_lists'] = {
            'list1': {'next_index': 1, 'fingerprint': 'recorded-list-fingerprint'}}
        write_json(state, value)
        before = state.read_bytes()
        runs = self.run_names()
        calls = list(self.client.calls)
        for stage, extra in (('verify', []), ('analyze', ['--new-run', 'list1'])):
            with self.subTest(stage=stage), contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    main([stage, '--input', str(self.input), *extra, '--iter', '-1'])
            self.assertEqual(raised.exception.code, 2)
            self.assertEqual(state.read_bytes(), before)
            self.assertEqual(self.run_names(), runs)
            self.assertEqual(self.client.calls, calls)

    def test_unspecified_row_keeps_selected_case_across_cli_invocations(self):
        dataset = self.multi_record_input()
        self.invoke('agent1', '--row', '2', input_path=dataset)
        self.invoke('agent1', input_path=dataset)
        self.invoke('agent2', input_path=dataset)
        self.assertEqual(self.run_names(), ['run1', 'run2'])
        self.assertEqual([self.selected_row(name) for name in self.run_names()], [2, 2])
        self.assertFalse((self.runs / 'run1/agent2/spec_round2.json').exists())
        self.assertTrue((self.runs / 'run2/agent2/spec_round2.json').is_file())
        self.assertEqual([stage for stage, _ in self.client.calls],
                         ['agent1-req-round1', 'agent1-req-round2'] * 2 +
                         ['agent2-spec-round1', 'agent2-spec-round2'])

    def test_new_run_switches_case_and_subsequent_commands_keep_it(self):
        dataset = self.multi_record_input()
        self.invoke('agent1', input_path=dataset)
        with patch('Carina_B.carina_b.selection.random.randrange', return_value=0) as choosing:
            self.invoke('agent1', '--new-run', input_path=dataset)
            self.assertEqual(choosing.call_count, 1)
        self.invoke('agent1', input_path=dataset)
        self.invoke('agent2', input_path=dataset)
        with patch('Carina_B.carina_b.selection.random.randrange', return_value=0) as choosing:
            self.invoke('agent1', '--new-run', input_path=dataset)
            self.assertEqual(choosing.call_count, 1)
        self.assertEqual(self.run_names(), ['run1', 'run2', 'run3', 'run4'])
        self.assertEqual([self.selected_row(name) for name in self.run_names()], [0, 1, 1, 0])
        self.assertTrue((self.runs / 'run3/agent2/spec_round2.json').is_file())
        for name in ('run1', 'run2', 'run4'):
            self.assertFalse((self.runs / name / 'agent2/spec_round2.json').exists())

    def test_explicit_run_uses_its_case_after_current_selection_changed(self):
        dataset = self.multi_record_input()
        self.invoke('agent1', '--row', '2', input_path=dataset)
        self.invoke('agent1', '--row', '0', input_path=dataset)
        calls = list(self.client.calls)
        self.invoke('agent1', '--run', str(self.runs / 'run1'), input_path=dataset)
        self.assertEqual(self.client.calls[:len(calls)], calls)
        self.assertEqual([stage for stage, _ in self.client.calls[len(calls):]],
                         ['agent1-req-round1', 'agent1-req-round2'])
        self.assertEqual(self.selected_row('run1'), 2)
        self.assertEqual(self.selected_row('run2'), 0)
        self.assertEqual(self.run_names(), ['run1', 'run2'])

    def test_case_switch_flag_conflicts_with_explicit_row_or_run(self):
        for extra in (['--row', '0', '--new-run'],
                      ['--run', str(self.runs / 'run1'), '--new-run']):
            with self.subTest(extra=extra), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    main(['agent1', '--input', str(self.input), *extra])
                self.assertEqual(raised.exception.code, 2)
        self.assertEqual(self.run_names(), [])
        self.assertEqual(self.client.calls, [])

    def test_single_json_can_resume_but_cannot_switch_to_another_case(self):
        self.invoke('agent1')
        self.invoke('agent1', '--row', '0')
        calls = list(self.client.calls)
        self.invoke('agent1', '--new-run', expected=1)
        self.assertEqual(self.client.calls, calls)
        self.assertEqual(self.run_names(), ['run1', 'run2'])


if __name__ == '__main__':
    unittest.main()
