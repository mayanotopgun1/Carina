"""Ordered case selection uses temporary fixtures, without model or Verus calls."""
import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.case_lists import load_case_list
from Carina_B.carina_b.dataset import digest
from Carina_B.carina_b.selection import select_sample
from Carina_B.carina_b.storage import allocate_run, initialize_run, read_json


class CaseListTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runs = self.root / 'runs'
        self.lists = self.root / 'case_lists'
        self.lists.mkdir()
        for target, value in (('Carina_B.carina_b.storage.RUNS_ROOT', self.runs),
                              ('Carina_B.carina_b.case_lists.LISTS_ROOT', self.lists)):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.records = [
            {'sample_id': f'case-{row}', 'description': f'Return {row}.',
             'code': f'fn solve() -> i32 {{ {row} }}\nfn other() -> i32 {{ 0 }}\nfn main() {{}}',
             'correctness': True}
            for row in range(4)
        ]
        self.dataset = self.root / 'records.jsonl'
        self.dataset.write_text(''.join(json.dumps(record) + '\n' for record in self.records),
                                encoding='utf-8')
        self.state = self.runs / '.current_case.json'

    def write_list(self, name='list1', rows=(2, 0, 3), dataset=None, cases=None):
        manifest = {'name': name, 'dataset': str(dataset or self.dataset),
                    'cases': cases if cases is not None else [
                        {'row': row, 'sample_id': f'case-{row}', 'function': 'solve',
                         'problem_id': f'p-{row}', 'title': 'Local title',
                         'correctness': True, 'judge_status': 'Accepted'}
                        for row in rows]}
        self.write_manifest(name, manifest)
        return manifest

    def write_manifest(self, name, manifest):
        (self.lists / (name + '.json')).write_text(json.dumps(manifest), encoding='utf-8')

    def entry(self, path=None):
        return read_json(self.state)[str((path or self.dataset).resolve())]

    def test_manifest_returns_original_labels_and_resolves_repo_relative_dataset(self):
        manifest = self.write_list(dataset='records.jsonl')
        with patch('Carina_B.carina_b.case_lists.ROOT', self.root):
            self.assertEqual(load_case_list('list1', self.dataset), manifest)
            selected = select_sample(self.dataset, change=True, case_list='list1')
        self.assertEqual(selected.row, 2)
        self.assertEqual(selected.function, 'solve')
        self.assertEqual(selected.agent_input(), {
            'sample_id': 'case-2', 'description': self.records[2]['description'],
            'code': self.records[2]['code'],
        })
        self.assertNotIn('judge_status', selected.baseline)
        self.assertNotIn('title', self.entry())

    def test_named_selection_follows_order_and_resume_does_not_advance(self):
        manifest = self.write_list()
        for index, row in enumerate((2, 0, 3), 1):
            with self.subTest(index=index):
                selected = select_sample(self.dataset, change=True, case_list='list1')
                self.assertEqual(selected.row, row)
                self.assertEqual(selected.function, 'solve')
                self.assertEqual(self.entry()['case_lists']['list1'], {
                    'next_index': index, 'fingerprint': digest(manifest),
                })
                before = self.state.read_bytes()
                self.assertEqual(select_sample(self.dataset).identity, selected.identity)
                self.assertEqual(self.state.read_bytes(), before)

    def test_resume_uses_saved_case_without_loading_or_advancing_its_list(self):
        self.write_list()
        chosen = select_sample(self.dataset, change=True, case_list='list1')
        before = self.state.read_bytes()
        (self.lists / 'list1.json').unlink()
        self.assertEqual(select_sample(self.dataset).identity, chosen.identity)
        self.assertEqual(self.state.read_bytes(), before)

    def test_row_run_and_random_choices_preserve_list_progress(self):
        self.write_list()
        select_sample(self.dataset, change=True, case_list='list1')
        progress = copy.deepcopy(self.entry()['case_lists'])
        explicit = select_sample(self.dataset, row=1, function='other')
        self.assertEqual(self.entry()['case_lists'], progress)
        run = allocate_run()
        initialize_run(run, explicit)
        select_sample(self.dataset, row=3)
        restored = select_sample(self.dataset, run=run)
        self.assertEqual(restored.identity, explicit.identity)
        self.assertEqual(self.entry()['case_lists'], progress)
        with patch('Carina_B.carina_b.selection.random.randrange', return_value=0) as random:
            changed = select_sample(self.dataset, change=True)
        random.assert_called_once_with(3)
        self.assertEqual(changed.row, 0)
        self.assertIsNone(changed.function)
        self.assertEqual(self.entry()['case_lists'], progress)
        self.assertEqual(select_sample(self.dataset, change=True, case_list='list1').row, 0)
        self.assertEqual(self.entry()['case_lists']['list1']['next_index'], 2)

    def test_different_lists_keep_independent_progress(self):
        self.write_list()
        self.write_list('second', rows=(1, 3))
        self.assertEqual(select_sample(self.dataset, change=True, case_list='list1').row, 2)
        self.assertEqual(select_sample(self.dataset, change=True, case_list='second').row, 1)
        self.assertEqual(select_sample(self.dataset, change=True, case_list='list1').row, 0)
        self.assertEqual(select_sample(self.dataset, change=True, case_list='second').row, 3)
        self.assertEqual({name: progress['next_index']
                          for name, progress in self.entry()['case_lists'].items()},
                         {'list1': 2, 'second': 2})

    def test_different_datasets_keep_their_saved_case_and_list_progress(self):
        other = self.root / 'other.jsonl'
        other.write_bytes(self.dataset.read_bytes())
        self.write_list()
        self.write_list('other', rows=(1, 3), dataset=other)
        select_sample(self.dataset, change=True, case_list='list1')
        first_entry = copy.deepcopy(self.entry())
        select_sample(other, change=True, case_list='other')
        self.assertEqual(self.entry(), first_entry)
        self.assertEqual(self.entry(other)['case_lists']['other']['next_index'], 1)
        before = self.state.read_bytes()
        with self.assertRaisesRegex(ValueError, '数据集不一致'):
            select_sample(other, change=True, case_list='list1')
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual(select_sample(self.dataset).row, 2)
        self.assertEqual(select_sample(other).row, 1)

    def test_same_list_name_has_independent_progress_for_each_dataset(self):
        other = self.root / 'other.jsonl'
        other.write_bytes(self.dataset.read_bytes())
        original = self.write_list()
        select_sample(self.dataset, change=True, case_list='list1')
        self.write_list(dataset=other)
        self.assertEqual(select_sample(other, change=True, case_list='list1').row, 2)
        self.write_manifest('list1', original)
        self.assertEqual(select_sample(self.dataset, change=True, case_list='list1').row, 0)
        self.assertEqual(self.entry(other)['case_lists']['list1']['next_index'], 1)

    def test_named_selection_can_replace_a_stale_current_case(self):
        self.write_list()
        select_sample(self.dataset, row=1)
        self.records[1]['code'] = 'fn main() { println!("changed"); }'
        self.dataset.write_text(''.join(json.dumps(record) + '\n' for record in self.records),
                                encoding='utf-8')
        self.assertEqual(select_sample(self.dataset, change=True, case_list='list1').row, 2)
        self.assertEqual(self.entry()['case_lists']['list1']['next_index'], 1)

    def test_twenty_entries_exhaust_without_looping_or_changing_state(self):
        records = self.records * 5
        self.dataset.write_text(''.join(json.dumps(record) + '\n' for record in records),
                                encoding='utf-8')
        self.write_list(cases=[{'row': row, 'sample_id': record['sample_id'], 'function': 'solve'}
                               for row, record in enumerate(records)])
        for row in range(20):
            self.assertEqual(select_sample(self.dataset, change=True, case_list='list1').row, row)
        before = self.state.read_bytes()
        with self.assertRaisesRegex(ValueError, '20 条 case 已用完'):
            select_sample(self.dataset, change=True, case_list='list1')
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual(select_sample(self.dataset).row, 19)

    def test_manifest_fingerprint_is_stable_across_formatting_and_key_order(self):
        manifest = self.write_list()
        select_sample(self.dataset, change=True, case_list='list1')
        reordered = dict(reversed(list(manifest.items())))
        (self.lists / 'list1.json').write_text(json.dumps(reordered, indent=4), encoding='utf-8')
        self.assertEqual(select_sample(self.dataset, change=True, case_list='list1').row, 0)

    def test_changed_manifest_requires_a_new_name_and_preserves_current_and_progress(self):
        manifest = self.write_list()
        select_sample(self.dataset, change=True, case_list='list1')
        before = self.state.read_bytes()
        manifest['cases'] = list(reversed(manifest['cases']))
        self.write_manifest('list1', manifest)
        with self.assertRaisesRegex(ValueError, '名单.*已改变.*新的名单名称'):
            select_sample(self.dataset, change=True, case_list='list1')
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual(select_sample(self.dataset).row, 2)
        self.write_list('replacement', rows=(3, 0))
        self.assertEqual(select_sample(self.dataset, change=True, case_list='replacement').row, 3)

    def test_function_override_must_match_and_row_or_run_cannot_be_combined(self):
        self.write_list()
        select_sample(self.dataset, row=1)
        before = self.state.read_bytes()
        for arguments in ({'function': 'other'}, {'row': 2}, {'run': self.root / 'unused'}):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                select_sample(self.dataset, change=True, case_list='list1', **arguments)
            self.assertEqual(self.state.read_bytes(), before)
        chosen = select_sample(self.dataset, change=True, case_list='list1', function='solve')
        self.assertEqual(chosen.function, 'solve')
        self.assertEqual(self.entry()['case_lists']['list1']['next_index'], 1)

    def test_bad_target_and_id_fail_without_changing_current_or_progress(self):
        invalid_cases = (
            {'row': 0, 'sample_id': 'wrong-id', 'function': 'solve'},
            {'row': 0, 'sample_id': 'case-0', 'function': 'missing'},
            {'row': 100, 'sample_id': 'case-100', 'function': 'solve'},
        )
        for index, invalid in enumerate(invalid_cases):
            name = f'bad-{index}'
            self.write_list(name, cases=[{'row': 2, 'sample_id': 'case-2', 'function': 'solve'},
                                         invalid])
            select_sample(self.dataset, change=True, case_list=name)
            before = self.state.read_bytes()
            with self.subTest(case=invalid), self.assertRaises(ValueError):
                select_sample(self.dataset, change=True, case_list=name)
            self.assertEqual(self.state.read_bytes(), before)

    def test_first_invalid_target_does_not_create_selection_state(self):
        self.write_list(cases=[{'row': 0, 'sample_id': 'case-0', 'function': 'missing'}])
        with self.assertRaises(ValueError):
            select_sample(self.dataset, change=True, case_list='list1')
        self.assertFalse(self.state.exists())

    def test_invalid_manifests_are_rejected_without_writing_state(self):
        valid = self.write_list()
        invalid = [None, [], {}, {**valid, 'name': 'different'},
                   {**valid, 'dataset': ''}, {**valid, 'dataset': 123},
                   {**valid, 'dataset': str(self.root / 'different.jsonl')},
                   {**valid, 'cases': []}, {**valid, 'cases': {}}, {**valid, 'cases': [None]}]
        for row in (-1, True, 0.5, '0', None):
            invalid.append({**valid, 'cases': [{**valid['cases'][0], 'row': row}]})
        invalid.append({**valid, 'cases': [valid['cases'][0], valid['cases'][0]]})
        for field in ('sample_id', 'function'):
            for value in ('', '  ', None, 42):
                invalid.append({**valid, 'cases': [{**valid['cases'][0], field: value}]})
        select_sample(self.dataset, row=1)
        before = self.state.read_bytes()
        for manifest in invalid:
            self.write_manifest('list1', manifest)
            with self.subTest(manifest=manifest), self.assertRaises(ValueError):
                select_sample(self.dataset, change=True, case_list='list1')
            self.assertEqual(self.state.read_bytes(), before)

    def test_missing_and_invalid_json_manifests_preserve_selection(self):
        select_sample(self.dataset, row=1)
        before = self.state.read_bytes()
        with self.assertRaisesRegex(ValueError, '无法读取名单'):
            select_sample(self.dataset, change=True, case_list='missing')
        (self.lists / 'list1.json').write_text('{invalid', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '无法读取名单'):
            select_sample(self.dataset, change=True, case_list='list1')
        self.assertEqual(self.state.read_bytes(), before)

    def test_unsafe_names_cannot_escape_the_list_directory(self):
        self.write_list('_Safe-123')
        self.assertEqual(load_case_list('_Safe-123', self.dataset)['name'], '_Safe-123')
        for name in ('', '.', '..', '../list1', 'nested/list1', '/tmp/list1',
                     'nested\\list1', 'list1.json', '名单', 'list 1'):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, '名单名称'):
                select_sample(self.dataset, change=True, case_list=name)
            self.assertFalse(self.state.exists())

    def test_invalid_saved_progress_does_not_reset_or_change_selection(self):
        self.write_list()
        select_sample(self.dataset, change=True, case_list='list1')
        original = read_json(self.state)
        key = str(self.dataset.resolve())
        for value in (-1, 4, True, '1', None):
            state = copy.deepcopy(original)
            state[key]['case_lists']['list1']['next_index'] = value
            self.state.write_text(json.dumps(state), encoding='utf-8')
            before = self.state.read_bytes()
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'next_index'):
                select_sample(self.dataset, change=True, case_list='list1')
            self.assertEqual(self.state.read_bytes(), before)
        state = copy.deepcopy(original)
        state[key]['case_lists']['list1'] = None
        self.state.write_text(json.dumps(state), encoding='utf-8')
        before = self.state.read_bytes()
        with self.assertRaisesRegex(ValueError, '进度记录格式错误'):
            select_sample(self.dataset, change=True, case_list='list1')
        self.assertEqual(self.state.read_bytes(), before)

    def test_clean_preserves_case_and_list_progress(self):
        self.write_list()
        selected = select_sample(self.dataset, change=True, case_list='list1')
        run = allocate_run()
        initialize_run(run, selected)
        script = self.root / 'clean.sh'
        script.write_bytes((Path(__file__).resolve().parents[1] / 'clean.sh').read_bytes())
        before = self.state.read_bytes()
        subprocess.run(['bash', str(script)], check=True, capture_output=True, text=True)
        self.assertFalse(run.exists())
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual(select_sample(self.dataset, change=True, case_list='list1').row, 0)

    def test_whole_program_list_entries_without_function_field_advance_cleanly(self):
        self.write_list('eval100', cases=[
            {'row': 2, 'sample_id': 'case-2'},
            {'row': 0, 'sample_id': 'case-0'},
        ])
        first = select_sample(self.dataset, change=True, case_list='eval100')
        self.assertEqual(first.row, 2)
        self.assertIsNone(first.function)
        second = select_sample(self.dataset, change=True, case_list='eval100')
        self.assertEqual(second.row, 0)
        self.assertIsNone(second.function)


if __name__ == '__main__':
    unittest.main()
