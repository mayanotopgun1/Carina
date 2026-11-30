import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.dataset import digest, load_sample
from Carina_B.carina_b.selection import select_sample
from Carina_B.carina_b.storage import allocate_run, initialize_run, read_json, write_json


class CaseSelectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runs = self.root / 'runs'
        patcher = patch('Carina_B.carina_b.storage.RUNS_ROOT', self.runs)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.records = [{'sample_id': f'case-{row}', 'description': f'Print integer {row}.',
                         'code': f'fn main() {{ println!("{row}"); }}', 'correctness': True}
                        for row in range(3)]
        self.dataset = self.root / 'records.jsonl'
        self.write_records()

    def write_records(self):
        self.dataset.write_text(''.join(json.dumps(record) + '\n' for record in self.records),
                                encoding='utf-8')

    def test_missing_state_starts_at_zero_and_explicit_choice_is_persisted(self):
        with patch('Carina_B.carina_b.selection.random.randrange') as random:
            self.assertEqual(select_sample(self.dataset).row, 0)
            chosen = select_sample(self.dataset, row=2)
            self.assertEqual(select_sample(self.dataset).identity, chosen.identity)
            random.assert_not_called()
        entry = read_json(self.runs / '.current_case.json')[str(self.dataset.resolve())]
        self.assertEqual(entry, {'row': 2, 'sample_id': chosen.sample_id,
                                 'fingerprint': chosen.identity['fingerprint']})

    def test_each_random_switch_excludes_current_row_and_remembers_new_row(self):
        for current in range(3):
            alternatives = set()
            for draw in range(2):
                with self.subTest(current=current, draw=draw):
                    select_sample(self.dataset, row=current)
                    with patch('Carina_B.carina_b.selection.random.randrange', return_value=draw) as random:
                        changed = select_sample(self.dataset, change=True)
                    random.assert_called_once_with(2)
                    self.assertNotEqual(changed.row, current)
                    self.assertEqual(select_sample(self.dataset).identity, changed.identity)
                    alternatives.add(changed.row)
            self.assertEqual(alternatives, set(range(3)) - {current})

    def test_selections_are_independent_for_each_dataset(self):
        other = self.root / 'other.jsonl'
        other.write_bytes(self.dataset.read_bytes())
        select_sample(self.dataset, row=2)
        select_sample(other, row=1)
        self.assertEqual(select_sample(self.dataset).row, 2)
        self.assertEqual(select_sample(other).row, 1)

    def test_single_record_json_and_jsonl_cannot_switch_cases(self):
        for suffix in ('.json', '.jsonl'):
            with self.subTest(suffix=suffix):
                path = self.root / ('single' + suffix)
                path.write_text(json.dumps(self.records[0]) + '\n', encoding='utf-8')
                self.assertEqual(select_sample(path).row, 0)
                self.assertEqual(select_sample(path, row=0).row, 0)
                saved = read_json(self.runs / '.current_case.json')
                with self.assertRaises(ValueError):
                    select_sample(path, change=True)
                self.assertEqual(read_json(self.runs / '.current_case.json'), saved)

    def test_explicit_run_selects_original_case_and_rejects_conflicting_inputs(self):
        original = load_sample(self.dataset, 2)
        run = allocate_run()
        initialize_run(run, original)
        select_sample(self.dataset, row=0)
        self.assertEqual(select_sample(self.dataset, run=run).identity, original.identity)
        self.assertEqual(select_sample(self.dataset).row, 2)
        other = self.root / 'other.jsonl'
        other.write_bytes(self.dataset.read_bytes())
        for path, row in ((self.dataset, 0), (other, None)):
            with self.subTest(path=path, row=row), self.assertRaises(ValueError):
                select_sample(path, row=row, run=run)

    def test_saved_case_cannot_silently_change_when_dataset_content_changes(self):
        original = select_sample(self.dataset, row=1)
        self.records[1]['code'] = 'fn main() { println!("changed"); }'
        self.write_records()
        with self.assertRaises(ValueError):
            select_sample(self.dataset)
        explicit = select_sample(self.dataset, row=1)
        self.assertNotEqual(explicit.identity['fingerprint'], original.identity['fingerprint'])
        self.assertEqual(select_sample(self.dataset).identity, explicit.identity)

    def test_reading_an_explicit_run_without_remembering_keeps_the_active_input(self):
        original = load_sample(self.dataset, 2)
        run = allocate_run()
        initialize_run(run, original)
        other = self.root / 'other.jsonl'
        other.write_bytes(self.dataset.read_bytes())
        select_sample(self.dataset, row=0)
        select_sample(other, row=1)
        state = self.runs / '.current_case.json'
        before = state.read_bytes()
        selected = select_sample(run=run, remember=False)
        self.assertEqual(selected.identity, original.identity)
        self.assertEqual(state.read_bytes(), before)
        self.assertEqual(read_json(state)['_active_input'], str(other.resolve()))

    def test_reading_a_run_without_remembering_does_not_create_a_current_case(self):
        original = load_sample(self.dataset, 2)
        run = allocate_run()
        initialize_run(run, original)
        selected = select_sample(run=run, remember=False)
        self.assertEqual(selected.identity, original.identity)
        self.assertFalse((self.runs / '.current_case.json').exists())

    def test_named_selection_without_remembering_does_not_advance_saved_progress(self):
        select_sample(self.dataset, row=2)
        manifest = {'name': 'list1', 'dataset': str(self.dataset), 'cases': [
            {'row': 1, 'sample_id': 'case-1', 'function': 'main'},
            {'row': 0, 'sample_id': 'case-0', 'function': 'main'},
        ]}
        state = self.runs / '.current_case.json'
        saved = read_json(state)
        saved[str(self.dataset.resolve())]['case_lists'] = {
            'list1': {'next_index': 0, 'fingerprint': digest(manifest)}}
        write_json(state, saved)
        before = state.read_bytes()
        with patch('Carina_B.carina_b.selection.load_case_list', return_value=manifest):
            selected = select_sample(self.dataset, change=True, case_list='list1', remember=False)
        self.assertEqual((selected.row, selected.function), (1, 'main'))
        self.assertEqual(state.read_bytes(), before)

    def test_clean_removes_runs_and_keeps_current_case_selection(self):
        selected = select_sample(self.dataset, row=2)
        run = allocate_run()
        initialize_run(run, selected)
        script = self.root / 'clean.sh'
        script.write_bytes((Path(__file__).resolve().parents[1] / 'clean.sh').read_bytes())
        state_before = (self.runs / '.current_case.json').read_bytes()
        subprocess.run(['bash', str(script)], check=True, capture_output=True, text=True)
        self.assertFalse(run.exists())
        self.assertEqual((self.runs / '.current_case.json').read_bytes(), state_before)
        self.assertEqual(select_sample(self.dataset).identity, selected.identity)


if __name__ == '__main__':
    unittest.main()
