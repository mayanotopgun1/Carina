"""Exercise opt-in EX1 CLI reporting without models, datasets or a verifier."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.cli import main
from Carina_B.carina_b.config import RunConfig
from Carina_B.carina_b.dataset import Sample


class CheatCLITests(unittest.TestCase):
    def setUp(self):
        configuration = patch('Carina_B.carina_b.cli.load_config',
                              return_value=RunConfig(repair_iterations=3, cheat=False))
        configuration.start()
        self.addCleanup(configuration.stop)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.run = self.root / 'run1'
        self.run.mkdir()
        self.sample = Sample('cli-example', 'Return the input integer.',
                             'fn solve(x: i32) -> i32 { x }',
                             str(self.root / 'sample.json'), 0,
                             {'correctness': False}, 'solve')
        self.patches = {}
        for name, value in (('select_sample', self.sample),
                            ('find_run', self.run), ('allocate_run', self.run)):
            patcher = patch('Carina_B.carina_b.cli.' + name, return_value=value)
            self.patches[name] = patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch('Carina_B.carina_b.cli.logging.basicConfig')
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def verification(status):
        return {'status': status, 'reason': 'Recorded verifier diagnostic.'}

    def invoke(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main([*args, '--json'])
        output = stdout.getvalue()
        result = json.loads(output[output.index('\n{') + 1:])
        self.assertEqual(stderr.getvalue(), '')
        return code, output, result

    def test_verify_ignores_normal_repair_budget_and_respects_disabled_ex1(self):
        with patch('Carina_B.carina_b.cli.run_stage',
                   return_value=self.verification('unproved')) as stage:
            code, _, report = self.invoke('verify')
        self.assertEqual(code, 0)
        stage.assert_called_once_with('verify', self.sample, self.run,
                                      repair_iterations=0, cheat=False, cheat_iterations=2)
        self.assertEqual(report['verification_outcome'], 'unproved')
        self.assertNotEqual(report.get('cheat_verification_outcome'), 'proved')

    def test_positive_iter_enables_only_ex1_with_the_requested_limit(self):
        with patch('Carina_B.carina_b.cli.run_stage',
                   return_value=self.verification('unproved')) as stage:
            self.invoke('verify', '--iter', '2')
        stage.assert_called_once_with('verify', self.sample, self.run,
                                      repair_iterations=0, cheat=True, cheat_iterations=2)

    def test_positive_iter_keeps_ps_disabled_for_verify_and_analyze(self):
        for command in ('verify', 'analyze'):
            with self.subTest(command=command), \
                    patch('Carina_B.carina_b.cli.load_config', return_value=RunConfig(
                        repair_iterations=8, cheat=False, cheat_iterations=5)):
                operation = 'run_stage' if command == 'verify' else 'run_pipeline'
                result = (self.verification('unproved') if command == 'verify' else
                          {'run_status': 'complete', 'verification': self.verification('unproved')})
                with patch('Carina_B.carina_b.cli.' + operation, return_value=result) as run:
                    self.invoke(command, '--iter', '3')
                expected = ('verify', self.sample, self.run) if command == 'verify' else (self.sample, self.run)
                run.assert_called_once_with(*expected, repair_iterations=0, cheat=True,
                                            cheat_iterations=3)

    def test_no_cheat_remains_an_explicit_override_of_positive_iter(self):
        with patch('Carina_B.carina_b.cli.run_stage',
                   return_value=self.verification('unproved')) as stage:
            self.invoke('verify', '--iter', '2', '--no-cheat')
        stage.assert_called_once_with('verify', self.sample, self.run,
                                     repair_iterations=0, cheat=False, cheat_iterations=2)

    def test_explicit_zero_disables_all_repair_for_verify_and_analyze(self):
        for command in ('verify', 'analyze'):
            for extra in ((), ('--cheat',)):
                with self.subTest(command=command, extra=extra), \
                        patch('Carina_B.carina_b.cli.load_config', return_value=RunConfig(
                            repair_iterations=3, cheat=True, cheat_iterations=2)):
                    operation = 'run_stage' if command == 'verify' else 'run_pipeline'
                    result = (self.verification('unproved') if command == 'verify' else
                              {'run_status': 'complete', 'verification': self.verification('unproved')})
                    with patch('Carina_B.carina_b.cli.' + operation, return_value=result) as run:
                        code, _, _ = self.invoke(command, '--iter', '0', *extra)
                    self.assertEqual(code, 0)
                    expected = ('verify', self.sample, self.run) if command == 'verify' else (self.sample, self.run)
                    run.assert_called_once_with(*expected, repair_iterations=0, cheat=False,
                                                cheat_iterations=0)

    def test_omitted_iter_uses_ex1_settings_and_keeps_ps_frozen(self):
        for command in ('verify', 'analyze'):
            with self.subTest(command=command), \
                    patch('Carina_B.carina_b.cli.load_config', return_value=RunConfig(
                        repair_iterations=7, cheat=True, cheat_iterations=2)):
                operation = 'run_stage' if command == 'verify' else 'run_pipeline'
                result = (self.verification('unproved') if command == 'verify' else
                          {'run_status': 'complete', 'verification': self.verification('unproved')})
                with patch('Carina_B.carina_b.cli.' + operation, return_value=result) as run:
                    self.invoke(command)
                expected = ('verify', self.sample, self.run) if command == 'verify' else (self.sample, self.run)
                run.assert_called_once_with(*expected, repair_iterations=0, cheat=True,
                                            cheat_iterations=2)

    def test_zero_cheat_iterations_is_accepted(self):
        with patch('Carina_B.carina_b.cli.run_stage',
                   return_value=self.verification('unproved')) as stage:
            self.invoke('verify', '--cheat', '--cheat-iter', '0')
        self.assertEqual(stage.call_args.kwargs['cheat_iterations'], 0)

    def test_legacy_cheat_iter_alias_enables_only_ex1(self):
        with patch('Carina_B.carina_b.cli.run_stage',
                   return_value=self.verification('unproved')) as stage:
            self.invoke('verify', '--cheat-iter', '5')
        self.assertTrue(stage.call_args.kwargs['cheat'])
        self.assertEqual(stage.call_args.kwargs['repair_iterations'], 0)
        self.assertEqual(stage.call_args.kwargs['cheat_iterations'], 5)

    def test_iteration_aliases_share_one_budget_and_last_value_wins(self):
        for options, budget in ((['--iter', '1', '--cheat-iter', '4'], 4),
                                (['--cheat-iter', '4', '--iter', '1'], 1)):
            with self.subTest(options=options), \
                    patch('Carina_B.carina_b.cli.run_stage',
                          return_value=self.verification('unproved')) as stage:
                self.invoke('verify', *options)
            stage.assert_called_once_with('verify', self.sample, self.run,
                                         repair_iterations=0, cheat=True, cheat_iterations=budget)

    def test_cheat_proof_keeps_normal_failure_as_primary_verify_outcome(self):
        normal = self.verification('unproved')
        normal['cheat_verification'] = self.verification('proved')
        with patch('Carina_B.carina_b.cli.run_stage', return_value=normal):
            code, output, report = self.invoke('verify', '--cheat')
        self.assertEqual(code, 0)
        self.assertEqual(report['verification_outcome'], 'unproved')
        self.assertEqual(report['detail_status'], 'unproved')
        self.assertEqual(report['cheat_verification_outcome'], 'proved')
        self.assertIn('EX1', output)
        self.assertIn('作弊', output)
        self.assertIn('需求', output)

    def test_analyze_uses_same_budgets_and_reports_cheat_separately(self):
        normal = self.verification('spec_error')
        result = {'run_status': 'complete', 'verification': normal,
                  'cheat_verification': self.verification('proved')}
        with patch('Carina_B.carina_b.cli.run_pipeline', return_value=result) as pipeline:
            code, _, report = self.invoke('analyze', '--iter', '2', '--cheat', '--cheat-iter', '1')
        pipeline.assert_called_once_with(self.sample, self.run, repair_iterations=0,
                                         cheat=True, cheat_iterations=1)
        self.assertEqual(code, 0)
        self.assertEqual(report['verification_outcome'], 'inconclusive')
        self.assertEqual(report['detail_status'], 'spec_error')
        self.assertEqual(report['cheat_verification_outcome'], 'proved')

    def test_analyze_default_output_is_concise_without_json_dump(self):
        result = {
            'run_status': 'complete',
            'verification': self.verification('proved'),
            'final_verdict': {
                'verdict': 'consistent',
                'verdict_label': '满足需求（consistent）',
                'category': 'case_1_proved_consistent',
                'category_label': '① 形式化验证通过，且规约与原需求一致',
                'reason': 'ok',
            },
            'token_usage': {
                'calls': 5, 'total_tokens': 12376, 'cost': '¥0.2568',
                'by_agent': {'agent1': {'calls': 1, 'total_tokens': 941}},
            },
        }
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch('Carina_B.carina_b.cli.run_pipeline', return_value=result):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = main(['analyze'])
        self.assertEqual(code, 0)
        out = stdout.getvalue()
        self.assertIn('最终裁决: 满足需求（consistent）｜① 形式化验证通过，且规约与原需求一致', out)
        self.assertIn('总计消耗: 12,376 tokens｜约 ¥0.2568', out)
        self.assertNotIn('"by_agent"', out)
        self.assertNotIn('\n{', out)

    def test_negative_repair_budgets_are_rejected_before_selecting_a_case(self):
        for option in ('--iter', '--cheat-iter'):
            with self.subTest(option=option):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as caught:
                        main(['analyze', '--new-run', option, '-1'])
                self.assertEqual(caught.exception.code, 2)
        self.patches['select_sample'].assert_not_called()
        self.patches['allocate_run'].assert_not_called()
        self.assertEqual(list(self.run.iterdir()), [])

    def test_agent1_stage_does_not_accept_cheat_flags(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                main(['agent1', '--cheat'])
        self.assertEqual(caught.exception.code, 2)
        self.patches['select_sample'].assert_not_called()


if __name__ == '__main__':
    unittest.main()
