"""Exercise opt-in EX1 CLI reporting without models, datasets or a verifier."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.cli import main
from Carina_B.carina_b.dataset import Sample


class CheatCLITests(unittest.TestCase):
    def setUp(self):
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
            code = main(list(args))
        output = stdout.getvalue()
        result = json.loads(output[output.index('\n{') + 1:])
        self.assertEqual(stderr.getvalue(), '')
        return code, output, result

    def test_verify_defaults_leave_cheat_disabled_and_use_separate_budgets(self):
        with patch('Carina_B.carina_b.cli.run_stage',
                   return_value=self.verification('unproved')) as stage:
            code, _, report = self.invoke('verify')
        self.assertEqual(code, 0)
        stage.assert_called_once_with('verify', self.sample, self.run,
                                      repair_iterations=3, cheat=False, cheat_iterations=2)
        self.assertEqual(report['verification_outcome'], 'unproved')
        self.assertNotEqual(report.get('cheat_verification_outcome'), 'proved')

    def test_verify_explicitly_enables_cheat_with_its_own_limit(self):
        with patch('Carina_B.carina_b.cli.run_stage',
                   return_value=self.verification('unproved')) as stage:
            self.invoke('verify', '--iter', '1', '--cheat', '--cheat-iter', '4')
        stage.assert_called_once_with('verify', self.sample, self.run,
                                      repair_iterations=1, cheat=True, cheat_iterations=4)

    def test_zero_cheat_iterations_is_accepted(self):
        with patch('Carina_B.carina_b.cli.run_stage',
                   return_value=self.verification('unproved')) as stage:
            self.invoke('verify', '--cheat', '--cheat-iter', '0')
        self.assertEqual(stage.call_args.kwargs['cheat_iterations'], 0)

    def test_setting_cheat_budget_alone_does_not_enable_mode(self):
        with patch('Carina_B.carina_b.cli.run_stage',
                   return_value=self.verification('unproved')) as stage:
            self.invoke('verify', '--cheat-iter', '5')
        self.assertFalse(stage.call_args.kwargs['cheat'])
        self.assertEqual(stage.call_args.kwargs['cheat_iterations'], 5)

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
        pipeline.assert_called_once_with(self.sample, self.run, repair_iterations=2,
                                         cheat=True, cheat_iterations=1)
        self.assertEqual(code, 0)
        self.assertEqual(report['verification_outcome'], 'inconclusive')
        self.assertEqual(report['detail_status'], 'spec_error')
        self.assertEqual(report['cheat_verification_outcome'], 'proved')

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
