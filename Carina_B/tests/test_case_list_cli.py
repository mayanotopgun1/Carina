"""Named-list CLI regression tests using local fixtures and a stubbed stage."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.cli import main
from Carina_B.carina_b.storage import initialize_run, read_json


class CaseListCLITests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runs = self.root / 'runs'
        self.lists = self.root / 'case_lists'
        self.lists.mkdir()
        self.dataset = self.root / 'records.jsonl'
        self.dataset.write_text(''.join(json.dumps({
            'sample_id': f'case-{row}', 'description': f'Return {row}.',
            'code': f'fn solve() -> i32 {{ {row} }}\nfn main() {{}}',
            'correctness': True,
        }) + '\n' for row in range(4)), encoding='utf-8')
        self.write_list('list1')
        for patcher in (
            patch('Carina_B.carina_b.storage.RUNS_ROOT', self.runs),
            patch('Carina_B.carina_b.case_lists.LISTS_ROOT', self.lists),
            patch('Carina_B.carina_b.cli.logging.basicConfig'),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        stage_patcher = patch('Carina_B.carina_b.cli.run_stage', side_effect=self.record_stage)
        self.stage = stage_patcher.start()
        self.addCleanup(stage_patcher.stop)

    def write_list(self, name):
        manifest = {'name': name, 'dataset': str(self.dataset), 'cases': [
            {'row': row, 'sample_id': f'case-{row}', 'function': 'solve',
             'title': 'Local review only', 'correctness': True, 'judge_status': 'Accepted'}
            for row in (2, 0)
        ]}
        (self.lists / (name + '.json')).write_text(json.dumps(manifest), encoding='utf-8')

    @staticmethod
    def record_stage(stage, sample, run):
        initialize_run(run, sample)
        return {'status': 'complete'}

    def invoke(self, *extra, stage='agent1', expected=0):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main([stage, '--input', str(self.dataset), *extra])
        self.assertEqual(code, expected, stdout.getvalue() + stderr.getvalue())
        return stdout.getvalue(), stderr.getvalue()

    def entry(self):
        state = read_json(self.runs / '.current_case.json')
        return state[str(self.dataset.resolve())]

    def run_names(self):
        return sorted(path.name for path in self.runs.glob('run*') if path.is_dir())

    def selected_rows(self):
        return [call.args[1].row for call in self.stage.call_args_list]

    def test_named_switches_follow_list_order_and_ordinary_reruns_keep_current_case(self):
        stdout, _ = self.invoke('--new-run', 'list1')
        self.assertIn('当前 case: case-2（row 2）', stdout)
        self.assertIn('名单 list1：第 1/2 个 case', stdout)
        self.assertIn('验证范围：函数 solve', stdout)
        before = (self.runs / '.current_case.json').read_bytes()
        self.invoke()
        self.assertEqual((self.runs / '.current_case.json').read_bytes(), before)
        stdout, _ = self.invoke('--new-run', 'list1')
        self.assertIn('当前 case: case-0（row 0）', stdout)
        self.assertIn('名单 list1：第 2/2 个 case', stdout)
        before = (self.runs / '.current_case.json').read_bytes()
        self.invoke()
        self.assertEqual((self.runs / '.current_case.json').read_bytes(), before)
        self.assertEqual(self.selected_rows(), [2, 2, 0, 0])
        self.assertEqual([call.args[1].function for call in self.stage.call_args_list], ['solve'] * 4)
        self.assertEqual(self.entry()['case_lists']['list1']['next_index'], 2)
        self.assertEqual(self.run_names(), ['run1', 'run2', 'run3', 'run4'])

    def test_all_three_flag_spellings_accept_a_list_name(self):
        for index, flag in enumerate(('--new-run', '--newrun', '-newrun')):
            name = f'alias-{index}'
            self.write_list(name)
            with self.subTest(flag=flag):
                stdout, _ = self.invoke(flag, name, stage='agent1_round1')
                self.assertIn(f'名单 {name}：第 1/2 个 case', stdout)
                stdout, _ = self.invoke(flag, name, stage='agent1_round1')
                self.assertIn(f'名单 {name}：第 2/2 个 case', stdout)
                self.assertEqual(self.entry()['case_lists'][name]['next_index'], 2)
        self.assertEqual(self.selected_rows(), [2, 0] * 3)
        self.assertEqual([call.args[0] for call in self.stage.call_args_list], ['agent1_round1'] * 6)

    def test_unnamed_switches_still_choose_randomly_without_advancing_list_progress(self):
        self.invoke('--new-run', 'list1')
        progress = self.entry()['case_lists']
        with patch('Carina_B.carina_b.selection.random.randrange', return_value=0) as choosing:
            for flag in ('--new-run', '--newrun', '-newrun'):
                with self.subTest(flag=flag):
                    stdout, _ = self.invoke(flag)
                    self.assertNotIn('名单 list1', stdout)
                    self.assertEqual(self.entry()['case_lists'], progress)
            self.assertEqual(choosing.call_count, 3)
            choosing.assert_called_with(3)
        self.assertEqual(self.selected_rows(), [2, 0, 1, 0])
        self.assertTrue(all(call.args[1].function is None for call in self.stage.call_args_list[1:]))
        self.invoke('--new-run', 'list1')
        self.assertEqual(self.entry()['case_lists']['list1']['next_index'], 2)
        self.assertEqual(self.stage.call_args.args[1].function, 'solve')

    def test_exhausted_list_does_not_allocate_a_run_or_call_a_stage(self):
        self.invoke('--new-run', 'list1')
        self.invoke('--new-run', 'list1')
        before = (self.runs / '.current_case.json').read_bytes()
        runs_before = self.run_names()
        self.stage.reset_mock()
        with patch('Carina_B.carina_b.cli.allocate_run') as allocate:
            stdout, stderr = self.invoke('--new-run', 'list1', expected=1)
        self.assertIn('名单 list1 的 2 条 case 已用完', stderr)
        self.assertNotIn('运行目录:', stdout)
        allocate.assert_not_called()
        self.stage.assert_not_called()
        self.assertEqual(self.run_names(), runs_before)
        self.assertEqual((self.runs / '.current_case.json').read_bytes(), before)

    def test_later_stage_without_flag_uses_current_list_case_and_existing_run(self):
        self.invoke('--new-run', 'list1')
        before = (self.runs / '.current_case.json').read_bytes()
        self.invoke(stage='agent1_round2')
        self.assertEqual(self.selected_rows(), [2, 2])
        self.assertEqual(self.stage.call_args.args[2], self.runs / 'run1')
        self.assertEqual(self.run_names(), ['run1'])
        self.assertEqual((self.runs / '.current_case.json').read_bytes(), before)

    def test_named_switch_conflicts_with_explicit_row_or_run_for_all_aliases(self):
        for flag in ('--new-run', '--newrun', '-newrun'):
            for extra in (['--row', '0'], ['--run', str(self.runs / 'run1')]):
                with self.subTest(flag=flag, extra=extra):
                    with contextlib.redirect_stderr(io.StringIO()):
                        with self.assertRaises(SystemExit) as raised:
                            main(['agent1', '--input', str(self.dataset), flag, 'list1', *extra])
                    self.assertEqual(raised.exception.code, 2)
        self.stage.assert_not_called()
        self.assertEqual(self.run_names(), [])
        self.assertFalse((self.runs / '.current_case.json').exists())


if __name__ == '__main__':
    unittest.main()
