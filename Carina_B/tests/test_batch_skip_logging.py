"""Compact local-skip logs and durable counters without APIs or Verus."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b import batch
from Carina_B.carina_b.config import RunConfig, config_scope
from Carina_B.carina_b.llm import LLMTokenLimitError
from Carina_B.carina_b.storage import initialize_run, read_json, write_json
from Carina_B.carina_b.verifier import classify_verification


class BatchSkipLoggingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runs = self.root / 'runs'
        self.dataset = self.root / 'samples.jsonl'
        blocked = ('use std::io; fn main() { let mut text = String::new(); '
                   'io::stdin().read_line(&mut text).unwrap(); }')
        self.records = [
            {'sample_id': 'skip-case-' + str(row) if row < 2 else 'real-case',
             'description': 'Unique fixture problem ' + str(row),
             'code': blocked if row < 2 else 'fn solve(x: i32) -> i32 { x }',
             'correctness': row % 2 == 0}
            for row in range(3)]
        self.write_records()
        for manager in (patch('Carina_B.carina_b.storage.RUNS_ROOT', self.runs),
                        config_scope(RunConfig(backend='dmx-deepseek'))):
            manager.__enter__()
            self.addCleanup(manager.__exit__, None, None, None)

    def write_records(self):
        self.dataset.write_text(''.join(json.dumps(record) + '\n' for record in self.records),
                                encoding='utf-8')

    @staticmethod
    def outcome(sample, out, status='proved'):
        initialize_run(out, sample)
        verification = classify_verification({'status': status, 'reason': 'Fixture diagnostic.'})
        result = {'run_status': 'complete', 'verification': verification}
        write_json(out / 'result.json', result)
        return result

    def invoke(self, pipeline=None, **kwargs):
        output = io.StringIO()
        pipeline = pipeline or (lambda sample, out, **settings: self.outcome(sample, out))
        with patch('Carina_B.carina_b.batch.run_pipeline', side_effect=pipeline) as called, \
                contextlib.redirect_stdout(output):
            result = batch.run_batch(self.dataset, **kwargs)
        return result, output.getvalue(), called

    @staticmethod
    def entries(result):
        return [json.loads(line) for line in Path(result['results']).read_text().splitlines()]

    def test_two_skips_keep_journal_diagnostics_without_allocating_runs(self):
        result, output, pipeline = self.invoke()
        self.assertEqual(pipeline.call_count, 1)
        self.assertEqual(output.count('\033[33m【跳过：'), 2)
        self.assertIn('\033[33m【跳过：1】\033[0m\n', output)
        self.assertIn('\033[33m【跳过：2】\033[0m\n', output)
        self.assertNotIn('skip-case-', output)
        self.assertNotIn('[row 0]', output)
        self.assertNotIn('[row 1]', output)
        self.assertNotIn(str(self.runs / 'run2'), output)
        self.assertNotIn('无法独立提取', output)
        self.assertIn('[row 2] real-case → ' + str(self.runs / 'run1'), output)
        self.assertEqual(sorted(path.name for path in self.runs.glob('run*')), ['run1'])
        self.assertEqual(result['skipped'], 2)
        self.assertEqual(result['counts']['unsupported'], 2)
        self.assertEqual(result['counts']['proved'], 1)
        self.assertEqual(read_json(Path(result['progress']))['skipped'], 2)
        self.assertEqual(read_json(Path(result['summary']))['skipped'], 2)
        for entry in self.entries(result)[:2]:
            self.assertIsNone(entry['run'])
            self.assertFalse(entry['pipeline_executed'])
            self.assertTrue(entry['reason'])
            self.assertIn('本地预筛选跳过，未进入验证', entry['reason'])
            self.assertNotIn(entry['reason'], output)

    def test_all_skipped_cases_create_only_batch_records_and_never_allocate_a_run(self):
        self.records[2]['code'] = self.records[0]['code']
        self.write_records()
        with patch.object(batch._RunAllocator, 'allocate') as allocate:
            result, output, pipeline = self.invoke()
        allocate.assert_not_called()
        pipeline.assert_not_called()
        self.assertEqual(result['skipped'], 3)
        self.assertEqual(result['processed'], 3)
        self.assertEqual(result['counts']['unsupported'], 3)
        self.assertIn('\033[33m【跳过：3】\033[0m', output)
        self.assertEqual(list(self.runs.glob('run*')), [])
        self.assertTrue(all(entry['run'] is None for entry in self.entries(result)))
        self.assertIsNone(read_json(Path(result['progress']))['current'])

    def test_resume_continues_skip_numbers_after_an_interruption(self):
        select = batch.separate_main
        calls = []

        def interrupt_second(code, **kwargs):
            calls.append(code)
            if len(calls) == 2:
                raise KeyboardInterrupt()
            return select(code, **kwargs)

        with patch('Carina_B.carina_b.batch.separate_main', side_effect=interrupt_second):
            first, first_output, _ = self.invoke()
        self.assertEqual(first['status'], 'interrupted')
        self.assertEqual(first['skipped'], 1)
        self.assertIn('\033[33m【跳过：1】\033[0m', first_output)
        self.assertEqual(list(self.runs.glob('run*')), [])
        final, final_output, pipeline = self.invoke(resume=Path(first['batch']))
        self.assertEqual(final['skipped'], 2)
        self.assertEqual(pipeline.call_count, 1)
        self.assertIn('\033[33m【跳过：2】\033[0m', final_output)
        self.assertNotIn('【跳过：1】', final_output)
        self.assertEqual([entry['row'] for entry in self.entries(final)], [0, 1, 2])
        self.assertEqual(sorted(path.name for path in self.runs.glob('run*')), ['run1'])
        self.assertEqual(self.entries(final)[2]['run'], str(self.runs / 'run1'))

    def test_journal_recovers_skips_before_progress_update_without_replaying_them(self):
        append = batch._append_result

        def interrupt_after_durable_entry(directory, entry):
            append(directory, entry)
            raise KeyboardInterrupt()

        with patch('Carina_B.carina_b.batch._append_result', side_effect=interrupt_after_durable_entry):
            first, first_output, _ = self.invoke()
        self.assertEqual(first['processed'], 0)
        self.assertEqual(first['skipped'], 0)
        self.assertNotIn('【跳过：', first_output)
        self.assertEqual(list(self.runs.glob('run*')), [])
        progress = Path(first['progress'])
        state = read_json(progress)
        state['skipped'] = 999  # Resume must use the durable journal, not stale counters.
        write_json(progress, state)
        with Path(first['results']).open('ab') as stream:
            stream.write(b'{"row":')
        final, output, pipeline = self.invoke(resume=Path(first['batch']))
        self.assertEqual(final['processed'], 3)
        self.assertEqual(final['skipped'], 2)
        self.assertEqual(final['counts']['unsupported'], 2)
        self.assertEqual(pipeline.call_count, 1)
        self.assertIn('\033[33m【跳过：2】\033[0m', output)
        self.assertNotIn('【跳过：1】', output)
        self.assertNotIn('【跳过：1000】', output)
        self.assertEqual([entry['row'] for entry in self.entries(final)], [0, 1, 2])
        self.assertEqual(sorted(path.name for path in self.runs.glob('run*')), ['run1'])
        self.assertTrue(all(entry['run'] is None for entry in self.entries(final)[:2]))

    def test_resume_preserves_historical_skip_run_without_replaying_or_deleting_it(self):
        select = batch.separate_main
        calls = []

        def interrupt_second(code, **kwargs):
            calls.append(code)
            if len(calls) == 2:
                raise KeyboardInterrupt()
            return select(code, **kwargs)

        with patch.object(batch, 'separate_main', side_effect=interrupt_second):
            first, _, _ = self.invoke()
        old_run = self.runs / 'run1'
        old_run.mkdir()
        marker = old_run / 'historical.txt'
        marker.write_text('An existing preflight artifact remains unchanged.')
        historical = self.entries(first)[0]
        historical['run'] = str(old_run)
        journal = Path(first['results'])
        journal.write_text(json.dumps(historical) + '\n')
        journal_before = journal.read_bytes()

        final, output, pipeline = self.invoke(resume=Path(first['batch']))
        self.assertEqual(pipeline.call_count, 1)
        self.assertEqual(final['skipped'], 2)
        self.assertIn('\033[33m【跳过：2】\033[0m', output)
        self.assertNotIn('【跳过：1】', output)
        self.assertEqual(marker.read_text(), 'An existing preflight artifact remains unchanged.')
        self.assertTrue(journal.read_bytes().startswith(journal_before))
        self.assertEqual([entry['row'] for entry in self.entries(final)], [0, 1, 2])
        self.assertEqual([entry['run'] for entry in self.entries(final)],
                         [str(old_run), None, str(self.runs / 'run2')])

    def test_pipeline_failures_unproved_and_verus_unsupported_are_not_local_skips(self):
        for record in self.records:
            record['code'] = 'fn solve(x: i32) -> i32 { x }'
        self.write_records()

        def pipeline(sample, out, **settings):
            if sample.row == 1:
                raise LLMTokenLimitError('Fixture exhausted model output.')
            return self.outcome(sample, out, 'unproved' if sample.row == 0 else 'unsupported')

        with self.assertLogs(batch.logger, level='ERROR'):
            result, output, called = self.invoke(pipeline)
        self.assertEqual(called.call_count, 3)
        self.assertEqual(result['skipped'], 0)
        self.assertEqual(read_json(Path(result['progress']))['skipped'], 0)
        self.assertNotIn('【跳过：', output)
        self.assertEqual([entry['status'] for entry in self.entries(result)],
                         ['unproved', 'failed', 'unsupported'])
        self.assertTrue(all(entry['run'] is not None for entry in self.entries(result)))
        self.assertEqual(sorted(path.name for path in self.runs.glob('run*')), ['run1', 'run2', 'run3'])
        resumed, resume_output, _ = self.invoke(resume=Path(result['batch']))
        self.assertEqual(resumed['skipped'], 0)
        self.assertNotIn('【跳过：', resume_output)


if __name__ == '__main__':
    unittest.main()
