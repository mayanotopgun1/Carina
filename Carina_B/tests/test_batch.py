"""Batch orchestration fixtures; no dataset experiment, API or Verus process."""
import contextlib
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


class BatchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runs = self.root / 'runs'
        self.dataset = self.root / 'samples.jsonl'
        self.records = [{'sample_id': 'sample-' + str(row), 'description': 'Problem ' + str(row) + ': return input x.',
                         'code': 'fn solve(x: i32) -> i32 { x }', 'correctness': row % 2 == 0}
                        for row in range(3)]
        self.write_records()
        for manager in (patch('Carina_B.carina_b.storage.RUNS_ROOT', self.runs),
                        config_scope(RunConfig(backend='dmx-deepseek', repair_iterations=2))):
            manager.__enter__()
            self.addCleanup(manager.__exit__, None, None, None)

    def write_records(self):
        self.dataset.write_text(''.join(json.dumps(record) + '\n' for record in self.records), encoding='utf-8')

    @staticmethod
    def outcome(sample, out, status='proved'):
        initialize_run(out, sample)
        verification = classify_verification({'status': status, 'reason': 'Synthetic fixture result.'})
        result = {'run_status': 'complete', 'verification': verification, 'sample_id': sample.sample_id}
        write_json(out / 'result.json', result)
        return result

    def invoke(self, pipeline=None, **kwargs):
        pipeline = pipeline or (lambda sample, out, **settings: self.outcome(sample, out))
        with patch('Carina_B.carina_b.batch.run_pipeline', side_effect=pipeline), \
                contextlib.redirect_stdout(io.StringIO()):
            return run_batch(self.dataset, **kwargs)

    @staticmethod
    def entries(result):
        return [json.loads(line) for line in Path(result['results']).read_text().splitlines()]

    def test_each_case_has_an_independent_run_and_pipeline_settings(self):
        self.runs.mkdir()
        interactive = self.runs / '.current_case.json'
        interactive.write_text('{"interactive": "untouched"}\n')
        calls = []

        def pipeline(sample, out, **settings):
            calls.append((sample.sample_id, sample.function, out, settings))
            return self.outcome(sample, out)

        with patch('Carina_B.carina_b.storage.allocate_run', wraps=__import__(
                'Carina_B.carina_b.storage', fromlist=['allocate_run']).allocate_run) as allocate:
            result = self.invoke(pipeline, repair_iterations=2, cheat=False)
        self.assertEqual(result['processed'], 3)
        self.assertEqual(result['skipped'], 0)
        self.assertEqual(result['counts']['proved'], 3)
        self.assertEqual([entry['row'] for entry in self.entries(result)], [0, 1, 2])
        self.assertEqual([call[1] for call in calls], [None] * 3)
        self.assertEqual(result['verification_scope'], 'non_main_functions')
        self.assertTrue(all(entry['target_functions'] == ['solve'] for entry in self.entries(result)))
        self.assertEqual([call[2].name for call in calls], ['run1', 'run2', 'run3'])
        self.assertTrue(all(call[3] == {'repair_iterations': 2, 'cheat': False,
                                       'cheat_iterations': 2, 'exclude_main': True} for call in calls))
        allocate.assert_called_once()
        self.assertEqual(interactive.read_text(), '{"interactive": "untouched"}\n')

    def test_one_exhausted_generation_is_failed_without_stopping_later_cases(self):
        def pipeline(sample, out, **settings):
            initialize_run(out, sample)
            if sample.row == 0:
                raise LLMTokenLimitError('Synthetic exhausted generation after bounded recovery.')
            return self.outcome(sample, out, 'unproved' if sample.row == 1 else 'proved')

        result = self.invoke(pipeline)
        entries = self.entries(result)
        self.assertEqual(result['status'], 'complete')
        self.assertEqual(result['skipped'], 0)
        self.assertEqual([entry['status'] for entry in entries], ['failed', 'unproved', 'proved'])
        self.assertEqual(entries[0]['execution_status'], 'error')
        self.assertEqual(entries[0]['verification_outcome'], 'inconclusive')
        self.assertEqual(entries[1]['execution_status'], 'complete')
        self.assertEqual(entries[1]['verification_outcome'], 'unproved')
        self.assertTrue((self.runs / 'run1/.debug/batch_error.json').is_file())
        self.assertEqual(read_json(self.runs / 'run1/result.json')['run_status'], 'failed')

    def test_bad_data_row_does_not_shift_later_case_ids(self):
        lines = self.dataset.read_text().splitlines()
        lines[1] = '{broken json'
        self.dataset.write_text('\n'.join(lines) + '\n')
        result = self.invoke()
        entries = self.entries(result)
        self.assertEqual([entry['row'] for entry in entries], [0, 1, 2])
        self.assertEqual([entry['status'] for entry in entries], ['proved', 'failed', 'proved'])
        self.assertEqual(entries[2]['sample_id'], 'sample-2')
        self.assertIsNone(entries[1]['run'])

    def test_unavailable_core_is_an_unsupported_preflight_not_a_fake_proof(self):
        self.records[1]['code'] = ('use std::io; fn main() { let mut text = String::new(); '
                                   'io::stdin().read_line(&mut text).unwrap(); }')
        self.write_records()
        calls = []

        def pipeline(sample, out, **settings):
            calls.append(sample.row)
            return self.outcome(sample, out)

        result = self.invoke(pipeline)
        entry = self.entries(result)[1]
        self.assertEqual(calls, [0, 2])
        self.assertEqual(entry['status'], 'unsupported')
        self.assertEqual(entry['verification_outcome'], 'inconclusive')
        self.assertEqual(entry['execution_status'], 'complete')
        self.assertFalse(entry['pipeline_executed'])
        self.assertEqual(result['skipped'], 1)
        self.assertEqual(read_json(Path(result['progress']))['skipped'], 1)
        self.assertIsNone(entry['run'])
        self.assertIn('本地预筛选跳过，未进入验证', entry['reason'])
        self.assertEqual(sorted(path.name for path in self.runs.glob('run*')), ['run1', 'run2'])
        self.assertEqual([row['run'] for row in self.entries(result)],
                         [str(self.runs / 'run1'), None, str(self.runs / 'run2')])

    def test_interrupt_resumes_the_same_unfinished_run_and_keeps_completed_cases(self):
        attempted = []

        def interrupted(sample, out, **settings):
            attempted.append(out)
            initialize_run(out, sample)
            if sample.row == 1:
                (out / '.debug/completed_round.txt').write_text('Saved checkpoint fixture.')
                raise KeyboardInterrupt()
            return self.outcome(sample, out)

        first = self.invoke(interrupted)
        self.assertEqual(first['status'], 'interrupted')
        self.assertEqual(first['processed'], 1)
        self.assertEqual(first['next_row'], 1)
        batch = Path(first['batch'])
        pending = read_json(batch / 'progress.json')['current']
        self.assertEqual(Path(pending['run']), attempted[1])

        def resumed(sample, out, **settings):
            attempted.append(out)
            if sample.row == 1:
                self.assertTrue((out / '.debug/completed_round.txt').is_file())
            return self.outcome(sample, out)

        final = self.invoke(resumed, resume=batch)
        self.assertEqual(final['status'], 'complete')
        self.assertEqual(final['processed'], 3)
        self.assertEqual(attempted[1], attempted[2])
        self.assertEqual([entry['row'] for entry in self.entries(final)], [0, 1, 2])
        self.assertEqual(sorted(path.name for path in self.runs.glob('run*')), ['run1', 'run2', 'run3'])

    def test_journal_recovers_completed_cases_when_progress_write_was_interrupted(self):
        first = self.invoke(limit=1)
        batch = Path(first['batch'])
        state = read_json(batch / 'progress.json')
        state.update(processed=0, next_row=0, counts={}, status='interrupted',
                     current={'row': 0, 'run': str(self.runs / 'run1')})
        write_json(batch / 'progress.json', state)
        with (batch / 'results.jsonl').open('ab') as stream:
            stream.write(b'{"row":')
        calls = []

        def pipeline(sample, out, **settings):
            calls.append(sample.row)
            return self.outcome(sample, out)

        final = self.invoke(pipeline, resume=batch)
        self.assertEqual(final['processed'], 1)
        self.assertEqual(final['counts']['proved'], 1)
        self.assertEqual(calls, [])
        self.assertEqual(len(self.entries(final)), 1)

    def test_changed_dataset_rejects_resume_before_running_a_case(self):
        first = self.invoke(limit=1)
        self.dataset.write_text(self.dataset.read_text() + '\n')
        with self.assertRaisesRegex(ValueError, '数据集'), \
                patch('Carina_B.carina_b.batch.run_pipeline') as pipeline:
            run_batch(self.dataset, resume=Path(first['batch']))
        pipeline.assert_not_called()

    def test_start_and_limit_process_only_the_requested_contiguous_range(self):
        result = self.invoke(start_row=1, limit=1)
        self.assertEqual(result['processed'], 1)
        self.assertEqual(result['next_row'], 2)
        self.assertEqual([entry['row'] for entry in self.entries(result)], [1])
        self.assertEqual(self.entries(result)[0]['sample_id'], 'sample-1')

    def test_legacy_resume_keeps_history_and_skips_unselected_pending_submission(self):
        self.records = [
            {'sample_id': 'sample-' + str(row), 'description': 'Problem ' + problem,
             'code': 'fn solve(x: i32) -> i32 { x }', 'correctness': label}
            for row, problem, label in ((0, 'A', False), (1, 'A', True), (2, 'A', False),
                                         (3, 'B', True), (4, 'B', False))]
        self.write_records()
        first = self.invoke(limit=2)
        batch = Path(first['batch'])
        journal_before = (batch / 'results.jsonl').read_bytes()
        pending = self.runs / 'run3'
        pending.mkdir()
        (pending / 'manual.txt').write_text('Preserve this unfinished legacy case.')
        state = read_json(batch / 'progress.json')
        state.pop('verification_scope', None)
        state.update(version=1, limit=None, next_row=2, status='interrupted',
                     current={'row': 2, 'sample_id': 'sample-2', 'run': str(pending)})
        write_json(batch / 'progress.json', state)
        (batch / 'selection.json').unlink()
        calls = []

        def pipeline(sample, out, **settings):
            calls.append(sample.row)
            return self.outcome(sample, out)

        final = self.invoke(pipeline, resume=batch)
        self.assertEqual(calls, [3, 4])
        self.assertEqual([entry['row'] for entry in self.entries(final)], [0, 1, 3, 4])
        self.assertTrue((batch / 'results.jsonl').read_bytes().startswith(journal_before))
        self.assertEqual((pending / 'manual.txt').read_text(), 'Preserve this unfinished legacy case.')
        saved = read_json(batch / 'progress.json')
        self.assertEqual(saved['version'], 2)
        self.assertEqual(saved['excluded_pending']['row'], 2)
        self.assertEqual(final['selection']['statistics']['legacy_count'], 2)
        self.assertEqual(final['processed'], 4)


if __name__ == '__main__':
    unittest.main()
