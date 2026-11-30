"""Batch command routing; fixtures never read CodeNet or call a model."""
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.cli import main
from Carina_B.carina_b.config import RunConfig
from Carina_B.carina_b.dataset import DEFAULT_DATASET


class BatchCLITests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.batch_directory = self.root / 'runs/batch1'
        self.summary = {
            'stage': 'batch', 'status': 'complete',
            'batch': str(self.batch_directory), 'processed': 3,
            'counts': {'proved': 1, 'unproved': 1, 'unsupported': 1, 'failed': 0},
        }
        for patcher in (
            patch('Carina_B.carina_b.cli.load_config', return_value=RunConfig(
                backend='dmx-deepseek', reasoning_effort='low',
                repair_iterations=2, cheat=False)),
            patch('Carina_B.carina_b.cli.logging.basicConfig'),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        batch = patch('Carina_B.carina_b.cli.run_batch', return_value=self.summary, create=True)
        self.batch = batch.start()
        self.addCleanup(batch.stop)
        selection = patch('Carina_B.carina_b.cli.select_sample')
        self.selection = selection.start()
        self.addCleanup(selection.stop)
        pipeline = patch('Carina_B.carina_b.cli.run_pipeline')
        self.pipeline = pipeline.start()
        self.addCleanup(pipeline.stop)

    def invoke(self, *arguments, expected=0):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                exitcode = main(['batch', *arguments])
            except SystemExit as exc:
                exitcode = exc.code
        self.assertEqual(exitcode, expected, stdout.getvalue() + stderr.getvalue())
        return stdout.getvalue(), stderr.getvalue()

    def test_defaults_process_the_dataset_with_configured_repair_settings(self):
        stdout, _ = self.invoke()
        self.batch.assert_called_once_with(
            DEFAULT_DATASET, start_row=0, limit=None, resume=None, function=None,
            repair_iterations=0, cheat=False, cheat_iterations=2)
        self.assertIn('batch', stdout)
        self.selection.assert_not_called()
        self.pipeline.assert_not_called()

    def test_help_explains_default_scope_and_ex1_budget(self):
        stdout, _ = self.invoke('--help')
        self.assertIn('默认仅验证非 main 函数', stdout)
        self.assertIn('EX1', stdout)
        self.assertIn('--iter', stdout)
        self.assertIn('--cheat-iter', stdout)
        self.batch.assert_not_called()
        self.selection.assert_not_called()

    def test_explicit_input_limits_and_repair_options_are_forwarded(self):
        dataset = self.root / 'records.jsonl'
        self.invoke('--input', str(dataset), '--start-row', '12', '--limit', '5',
                    '--function', 'solve', '--iter', '1', '--cheat', '--cheat-iter', '4')
        self.batch.assert_called_once_with(
            dataset, start_row=12, limit=5, resume=None, function='solve',
            repair_iterations=0, cheat=True, cheat_iterations=4)
        self.selection.assert_not_called()

    def test_no_cheat_overrides_an_enabled_config(self):
        with patch('Carina_B.carina_b.cli.load_config', return_value=RunConfig(
                repair_iterations=2, cheat=True, cheat_iterations=3)):
            self.invoke('--no-cheat')
        self.assertFalse(self.batch.call_args.kwargs['cheat'])
        self.assertEqual(self.batch.call_args.kwargs['cheat_iterations'], 3)

    def test_explicit_zero_disables_all_batch_repair_even_with_cheat_enabled(self):
        for extra in ((), ('--cheat',)):
            with self.subTest(extra=extra), \
                    patch('Carina_B.carina_b.cli.load_config', return_value=RunConfig(
                        repair_iterations=2, cheat=True, cheat_iterations=3)):
                self.batch.reset_mock()
                self.invoke('--iter', '0', *extra)
                self.batch.assert_called_once_with(
                    DEFAULT_DATASET, start_row=0, limit=None, resume=None, function=None,
                    repair_iterations=0, cheat=False, cheat_iterations=0)

    def test_omitted_iter_keeps_batch_configured_for_cheat_only(self):
        with patch('Carina_B.carina_b.cli.load_config', return_value=RunConfig(
                repair_iterations=0, cheat=True, cheat_iterations=2)):
            self.invoke()
        self.batch.assert_called_once_with(
            DEFAULT_DATASET, start_row=0, limit=None, resume=None, function=None,
            repair_iterations=0, cheat=True, cheat_iterations=2)

    def test_positive_iter_uses_only_ex1_even_if_normal_repair_is_configured(self):
        with patch('Carina_B.carina_b.cli.load_config', return_value=RunConfig(
                repair_iterations=7, cheat=False, cheat_iterations=5)):
            self.invoke('--iter', '2')
        self.batch.assert_called_once_with(
            DEFAULT_DATASET, start_row=0, limit=None, resume=None, function=None,
            repair_iterations=0, cheat=True, cheat_iterations=2)

    def test_resume_passes_the_batch_directory_without_selecting_an_interactive_case(self):
        self.invoke('--resume', str(self.batch_directory), '--iter', '2', '--no-cheat')
        self.assertIsNone(self.batch.call_args.args[0])
        self.assertEqual(self.batch.call_args.kwargs['resume'], self.batch_directory)
        self.selection.assert_not_called()
        self.pipeline.assert_not_called()

    def test_bad_ranges_and_single_case_flags_fail_before_any_work(self):
        for arguments in (
            ('--start-row', '-1'), ('--limit', '-1'), ('--limit', '0'),
            ('--iter', '-1'), ('--cheat-iter', '-1'),
            ('--row', '0'), ('--new-run', 'list1'), ('--case', 'myCase1'),
        ):
            with self.subTest(arguments=arguments):
                self.invoke(*arguments, expected=2)
                self.batch.assert_not_called()
                self.selection.assert_not_called()

    def test_completed_batch_with_individual_failures_still_returns_zero(self):
        self.batch.return_value = {**self.summary, 'status': 'complete_with_errors',
                                   'counts': {'proved': 1, 'failed': 2}}
        self.invoke()
        self.batch.assert_called_once()

    def test_keyboard_interrupt_is_reported_as_interrupted(self):
        self.batch.side_effect = KeyboardInterrupt()
        self.invoke(expected=130)
        self.batch.assert_called_once()
        self.selection.assert_not_called()


if __name__ == '__main__':
    unittest.main()
