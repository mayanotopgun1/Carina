"""Per-problem batch sampling with temporary data and no model/tool execution."""
import contextlib
import csv
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.batch import run_batch
from Carina_B.carina_b.config import RunConfig, config_scope
from Carina_B.carina_b.llm import LLMTokenLimitError
from Carina_B.carina_b.storage import initialize_run, read_json, write_json
from Carina_B.carina_b.verifier import classify_verification


class BatchProblemPairTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runs = self.root / 'runs'
        self.dataset = self.root / 'samples.jsonl'
        self.records = [
            {'sample_id': 'case-' + str(row), 'description': 'Return input x for problem ' + problem + '.',
             'code': 'fn solve(x: i32) -> i32 { x }', 'correctness': correctness}
            for row, (problem, correctness) in enumerate((
                ('A', False), ('A', False), ('A', True), ('A', True),
                ('B', True), ('B', True), ('C', False), ('C', False)))
        ]
        self.write_records()
        for manager in (patch('Carina_B.carina_b.storage.RUNS_ROOT', self.runs),
                        config_scope(RunConfig(backend='dmx-deepseek', repair_iterations=2))):
            manager.__enter__()
            self.addCleanup(manager.__exit__, None, None, None)

    def write_records(self):
        self.dataset.write_text(''.join(json.dumps(record) + '\n' for record in self.records), encoding='utf-8')

    @staticmethod
    def result(sample, out):
        initialize_run(out, sample)
        verification = classify_verification({'status': 'proved',
                                              'reason': 'Synthetic fixture; no verifier executed.'})
        result = {'run_status': 'complete', 'sample_id': sample.sample_id, 'verification': verification}
        write_json(out / 'result.json', result)
        return result

    def invoke(self, pipeline=None, **kwargs):
        pipeline = pipeline or (lambda sample, out, **settings: self.result(sample, out))
        with patch('Carina_B.carina_b.batch.run_pipeline', side_effect=pipeline), \
                contextlib.redirect_stdout(io.StringIO()):
            return run_batch(self.dataset, **kwargs)

    @staticmethod
    def entries(result):
        return [json.loads(line) for line in Path(result['results']).read_text().splitlines()]

    def test_same_problem_uses_at_most_one_submission_of_each_class(self):
        before = self.dataset.read_bytes()
        calls = []

        def pipeline(sample, out, **settings):
            calls.append((sample.row, sample.baseline['correctness']))
            self.assertNotIn('correctness', sample.agent_input())
            return self.result(sample, out)

        result = self.invoke(pipeline)
        self.assertEqual(calls, [(0, False), (2, True), (4, True), (6, False)])
        self.assertEqual(result['processed'], 4)
        self.assertEqual([entry['row'] for entry in self.entries(result)], [0, 2, 4, 6])
        selection = read_json(Path(result['batch']) / 'selection.json')
        self.assertEqual([entry['row'] for entry in selection['entries']], [0, 2, 4, 6])
        self.assertEqual(self.dataset.read_bytes(), before)

    def test_single_class_problem_does_not_fill_its_other_slot_with_duplicates(self):
        result = self.invoke()
        entries = self.entries(result)
        self.assertEqual([entry['sample_id'] for entry in entries if entry['row'] in {4, 5}], ['case-4'])
        self.assertEqual([entry['sample_id'] for entry in entries if entry['row'] in {6, 7}], ['case-6'])

    def test_failed_selected_submission_does_not_trigger_replacement_sampling(self):
        calls = []

        def pipeline(sample, out, **settings):
            calls.append(sample.row)
            initialize_run(out, sample)
            if sample.row == 0:
                raise LLMTokenLimitError('Synthetic fixture after exhausted bounded retries.')
            return self.result(sample, out)

        result = self.invoke(pipeline)
        self.assertEqual(calls, [0, 2, 4, 6])
        self.assertEqual(result['counts']['failed'], 1)
        self.assertEqual(self.entries(result)[0]['status'], 'failed')
        self.assertEqual(self.entries(result)[0]['execution_status'], 'error')
        self.assertEqual(result['processed'], 4)

    def test_resume_handles_noncontiguous_rows_without_repeating_completed_models(self):
        calls = []

        def interrupted(sample, out, **settings):
            calls.append((sample.row, out))
            initialize_run(out, sample)
            if sample.row == 2:
                (out / '.debug/saved_round.txt').write_text('Synthetic completed round checkpoint.')
                raise KeyboardInterrupt()
            return self.result(sample, out)

        first = self.invoke(interrupted)
        self.assertEqual(first['status'], 'interrupted')
        self.assertEqual(first['processed'], 1)
        self.assertEqual(first['next_row'], 2)

        def resumed(sample, out, **settings):
            calls.append((sample.row, out))
            if sample.row == 2:
                self.assertTrue((out / '.debug/saved_round.txt').is_file())
            return self.result(sample, out)

        final = self.invoke(resumed, resume=Path(first['batch']))
        self.assertEqual(final['processed'], 4)
        self.assertEqual([row for row, _out in calls], [0, 2, 2, 4, 6])
        self.assertEqual(calls[1][1], calls[2][1])
        self.assertEqual([entry['row'] for entry in self.entries(final)], [0, 2, 4, 6])

    def test_limit_counts_selected_cases_instead_of_raw_input_rows(self):
        result = self.invoke(limit=3)
        self.assertEqual(result['processed'], 3)
        self.assertEqual([entry['row'] for entry in self.entries(result)], [0, 2, 4])

    def test_metadata_problem_id_keeps_distinct_problems_with_identical_text_separate(self):
        self.dataset = self.root / 'records.jsonl'
        self.records = self.records[:4]
        for record in self.records:
            record['description'] = 'The same prose appears under two separate problem IDs.'
        self.write_records()
        with (self.root / 'metadata.csv').open('w', encoding='utf-8', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=[
                'row_id', 's_id', 'p_id', 'status', 'code_sha256', 'description_sha256'])
            writer.writeheader()
            for row, record in enumerate(self.records):
                writer.writerow({
                    'row_id': row, 's_id': record['sample_id'], 'p_id': 'p' + str(row % 2),
                    'status': 'Accepted' if record['correctness'] else 'Wrong Answer',
                    'code_sha256': hashlib.sha256(record['code'].encode()).hexdigest(),
                    'description_sha256': hashlib.sha256(record['description'].encode()).hexdigest(),
                })
        result = self.invoke()
        self.assertEqual([entry['row'] for entry in self.entries(result)], [0, 1, 2, 3])
        self.assertEqual(result['processed'], 4)


if __name__ == '__main__':
    unittest.main()
