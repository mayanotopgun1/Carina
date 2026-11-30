"""Local problem-pair sampling fixtures; no model or verifier is executed."""
import csv
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.problem_selection import build_problem_selection


class ProblemSelectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / 'records.jsonl'

    def metadata_dataset(self, items):
        records = [{'description': 'Identical wording shared by several problem IDs.',
                    'code': 'fn solve(x: i32) -> i32 { x }',
                    'correctness': status == 'Accepted'} for problem, status in items]
        self.path.write_text(''.join(json.dumps(record) + '\n' for record in records))
        with (self.root / 'metadata.csv').open('w', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=['row_id', 's_id', 'p_id', 'status'])
            writer.writeheader()
            writer.writerows({'row_id': str(row), 's_id': 'submission-' + str(row),
                              'p_id': problem, 'status': status}
                             for row, (problem, status) in enumerate(items))

    def generic_dataset(self, records):
        path = self.root / 'fixtures.jsonl'
        path.write_text(''.join(json.dumps({'sample_id': 'record-' + str(row),
                                           'description': description,
                                           'code': 'fn solve(x: i32) -> i32 { x }',
                                           'correctness': correctness}) + '\n'
                                for row, (description, correctness) in enumerate(records)))
        return path

    def test_metadata_problem_ids_win_over_identical_natural_language(self):
        self.metadata_dataset([('p1', 'Accepted'), ('p2', 'Accepted'),
                               ('p1', 'Wrong Answer'), ('p2', 'Wrong Answer')])
        with patch('Carina_B.carina_b.problem_selection.iter_samples',
                   side_effect=AssertionError('Metadata selection must not decode all code records')):
            plan = build_problem_selection(self.path)
        self.assertEqual(plan['grouping'], 'metadata.p_id')
        self.assertEqual([entry['row'] for entry in plan['entries']], [0, 1, 2, 3])
        self.assertEqual(plan['statistics']['problem_count'], 2)
        for problem in ('p1', 'p2'):
            self.assertEqual({entry['correctness'] for entry in plan['entries']
                              if entry['problem_id'] == problem}, {True, False})

    def test_keeps_one_of_each_class_and_prefers_wrong_answer_for_negative(self):
        self.metadata_dataset([('p1', 'Compile Error'), ('p1', 'Accepted'),
                               ('p1', 'Wrong Answer'), ('p1', 'Wrong Answer'),
                               ('p2', 'Accepted'), ('p2', 'Accepted'),
                               ('p3', 'Runtime Error'), ('p3', 'Time Limit Exceeded'),
                               ('p4', 'Judge Not Available')])
        before = {path.name: path.read_bytes() for path in self.root.iterdir()}
        plan = build_problem_selection(self.path)
        self.assertEqual([entry['row'] for entry in plan['entries']], [1, 2, 4, 6])
        self.assertEqual([entry['sample_id'] for entry in plan['entries']],
                         ['submission-1', 'submission-2', 'submission-4', 'submission-6'])
        self.assertEqual(plan['statistics']['correct_count'], 2)
        self.assertEqual(plan['statistics']['incorrect_count'], 2)
        self.assertEqual(plan['statistics']['singleton_problems'], 2)
        self.assertEqual(plan['statistics']['unknown_rows_excluded'], 1)
        self.assertEqual({path.name: path.read_bytes() for path in self.root.iterdir()}, before)
        self.assertEqual(plan, build_problem_selection(self.path))

    def test_generic_records_group_by_exact_description_and_keep_singletons(self):
        path = self.generic_dataset([('Question one.', True), ('Question one.', True),
                                     ('Question one.', False), ('Question two.', False),
                                     ('Question two.', False), ('Question three.', True),
                                     ('Question unknown.', None)])
        plan = build_problem_selection(path)
        self.assertEqual(plan['grouping'], 'description.sha256')
        self.assertEqual([entry['row'] for entry in plan['entries']], [0, 2, 3, 5])
        self.assertEqual(plan['statistics']['singleton_problems'], 2)
        self.assertTrue(all(count <= 2 for count in Counter(
            entry['problem_id'] for entry in plan['entries']).values()))
        self.assertTrue(all('code' not in entry and 'description' not in entry
                            for entry in plan['entries']))

    def test_start_row_selects_representatives_only_from_remaining_rows(self):
        self.metadata_dataset([('p1', 'Accepted'), ('p1', 'Wrong Answer'),
                               ('p1', 'Accepted'), ('p1', 'Wrong Answer'),
                               ('p2', 'Accepted')])
        plan = build_problem_selection(self.path, start_row=2)
        self.assertEqual([entry['row'] for entry in plan['entries']], [2, 3, 4])
        self.assertEqual(plan['statistics']['source_rows'], 5)

    def test_bad_json_row_remains_a_visible_input_failure(self):
        path = self.generic_dataset([('Question.', True), ('Question.', False)])
        lines = path.read_text().splitlines()
        path.write_text(lines[0] + '\n{broken json\n' + lines[1] + '\n')
        plan = build_problem_selection(path)
        self.assertEqual([entry['row'] for entry in plan['entries']], [0, 1, 2])
        self.assertIn('error', plan['entries'][1])
        self.assertIsNone(plan['entries'][1]['correctness'])
        self.assertEqual(plan['statistics']['input_error_count'], 1)

    def test_completed_class_uses_its_slot_without_repeating_it(self):
        self.metadata_dataset([('p1', 'Wrong Answer'), ('p1', 'Wrong Answer'),
                               ('p1', 'Accepted'), ('p1', 'Accepted'),
                               ('p2', 'Accepted')])
        plan = build_problem_selection(self.path, start_row=1, completed=[{'row': 0}])
        first_problem = [entry for entry in plan['entries'] if entry['problem_id'] == 'p1']
        self.assertEqual([entry['row'] for entry in first_problem], [0, 2])
        self.assertTrue(first_problem[0]['legacy'])
        self.assertEqual(plan['statistics']['legacy_count'], 1)

    def test_two_legacy_negatives_are_preserved_without_adding_a_third_submission(self):
        self.metadata_dataset([('p1', 'Wrong Answer'), ('p1', 'Wrong Answer'),
                               ('p1', 'Accepted'), ('p2', 'Accepted'),
                               ('p2', 'Wrong Answer')])
        plan = build_problem_selection(self.path, start_row=2,
                                       completed=[{'row': 0}, {'row': 1}])
        self.assertEqual([entry['row'] for entry in plan['entries']], [0, 1, 3, 4])
        self.assertTrue(all(entry.get('legacy') for entry in plan['entries'][:2]))
        self.assertEqual(plan['statistics']['legacy_exception_problems'], 1)
        self.assertEqual(plan['statistics']['legacy_count'], 2)

    def test_generic_history_recovers_problem_and_label_from_source_rows(self):
        path = self.generic_dataset([('Question.', True), ('Question.', True),
                                     ('Question.', False), ('Another question.', True)])
        plan = build_problem_selection(path, start_row=1,
                                       completed=[{'row': 0, 'sample_id': 'old-local-id'}])
        self.assertEqual([entry['row'] for entry in plan['entries']], [0, 2, 3])
        self.assertIs(plan['entries'][0]['correctness'], True)
        self.assertEqual(plan['entries'][0]['sample_id'], 'record-0')

    def test_bad_metadata_row_is_not_used_to_relabel_another_submission(self):
        self.metadata_dataset([('p1', 'Accepted'), ('p1', 'Wrong Answer')])
        metadata = self.root / 'metadata.csv'
        text = metadata.read_text().replace('0,submission-0', 'wrong,submission-0')
        metadata.write_text(text)
        plan = build_problem_selection(self.path)
        self.assertIn('error', plan['entries'][0])
        self.assertEqual(plan['entries'][1]['row'], 1)
        self.assertIs(plan['entries'][1]['correctness'], False)

    def test_invalid_parameters_and_missing_completed_rows_fail_without_writing(self):
        path = self.generic_dataset([('Question.', True)])
        for value in (-1, True, '0', 1.5):
            with self.subTest(start=value), self.assertRaises(ValueError):
                build_problem_selection(path, start_row=value)
        for completed in ({}, [{'row': True}], [{'row': 0}, {'row': 0}], [{'row': 9}]):
            with self.subTest(completed=completed), self.assertRaises(ValueError):
                build_problem_selection(path, completed=completed)


if __name__ == '__main__':
    unittest.main()
