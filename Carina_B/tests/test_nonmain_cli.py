"""Optional non-main scope routing, with no model or verification execution."""
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.cli import main
from Carina_B.carina_b.config import RunConfig
from Carina_B.carina_b.dataset import Sample
from Carina_B.carina_b.storage import write_json


class NonMainCLITests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.run = Path(temporary.name) / 'run1'
        self.run.mkdir()
        self.sample = Sample('scope-cli-fixture', 'Return the input integer.',
                             'fn solve(x: i32) -> i32 { x }\nfn main() {}',
                             'synthetic-fixture', 0, {})
        self.select = self.enter(patch('Carina_B.carina_b.cli.select_sample', return_value=self.sample))
        self.enter(patch('Carina_B.carina_b.cli.load_config', return_value=RunConfig()))
        self.enter(patch('Carina_B.carina_b.cli.allocate_run', return_value=self.run))
        self.enter(patch('Carina_B.carina_b.cli.find_run', return_value=self.run))
        self.enter(patch('Carina_B.carina_b.cli.discover_verus', return_value=['synthetic-verus']))
        self.enter(patch('Carina_B.carina_b.cli.logging.basicConfig'))

    def enter(self, manager):
        result = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)
        return result

    def invoke(self, arguments):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            result = main(arguments)
        return result, output.getvalue()

    def test_analyze_explicitly_passes_non_main_scope(self):
        result = {'run_status': 'complete', 'verification': {'status': 'proved'}}
        with patch('Carina_B.carina_b.cli.run_pipeline', return_value=result) as run:
            status, output = self.invoke(['analyze', '--non-main', '--iter', '2', '--no-cheat'])
        self.assertEqual(status, 0)
        self.assertEqual(run.call_args.kwargs,
                         {'repair_iterations': 0, 'cheat': False, 'cheat_iterations': 2,
                          'exclude_main': True})
        self.assertIn('验证范围：全部非 main 函数（main 保留，未参与证明）', output)

    def test_individual_stage_passes_the_scope_only_when_explicit(self):
        with patch('Carina_B.carina_b.cli.run_stage', return_value={'status': 'complete'}) as run:
            status, _ = self.invoke(['agent2', '--non-main'])
        self.assertEqual(status, 0)
        run.assert_called_once_with('agent2', self.sample, self.run, exclude_main=True)

    def test_verify_uses_saved_scope_without_overriding_pipeline_inheritance(self):
        write_json(self.run / '.debug/verification_scope.json', {'mode': 'non_main_functions'})
        with patch('Carina_B.carina_b.cli.run_stage', return_value={'status': 'unproved'}) as run:
            status, output = self.invoke(['verify', '--iter', '0', '--no-cheat'])
        self.assertEqual(status, 0)
        self.assertNotIn('exclude_main', run.call_args.kwargs)
        self.assertIn('验证范围：全部非 main 函数（main 保留，未参与证明）', output)

    def test_conflicting_explicit_scopes_fail_before_case_selection(self):
        with self.assertRaises(SystemExit) as stopped:
            self.invoke(['analyze', '--non-main', '--function', 'solve'])
        self.assertEqual(stopped.exception.code, 2)
        self.select.assert_not_called()


if __name__ == '__main__':
    unittest.main()
