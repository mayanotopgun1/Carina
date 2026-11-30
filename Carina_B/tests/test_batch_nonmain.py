"""Batch scope routing uses local fixtures, with no API or verifier calls."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b import batch
from Carina_B.carina_b.config import RunConfig, config_scope
from Carina_B.carina_b.storage import initialize_run, read_json, write_json
from Carina_B.carina_b.verifier import classify_verification


MULTI_FUNCTION_SOURCE = '''use std::io;
fn helper(x: i32) -> i32 { x + 1 }
fn solve() { let _ = helper(1); }
fn main() { let mut input = String::new(); io::stdin().read_line(&mut input).unwrap(); solve(); }
'''


class BatchNonMainTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runs = self.root / 'runs'
        self.dataset = self.root / 'samples.jsonl'
        self.records = [
            {'sample_id': 'scope-' + str(row), 'description': 'Unique scope fixture ' + str(row),
             'code': MULTI_FUNCTION_SOURCE, 'correctness': row == 0}
            for row in range(2)]
        self.save_records()
        for manager in (patch('Carina_B.carina_b.storage.RUNS_ROOT', self.runs),
                        config_scope(RunConfig(backend='dmx-deepseek', repair_iterations=0,
                                               cheat=True, cheat_iterations=2))):
            manager.__enter__()
            self.addCleanup(manager.__exit__, None, None, None)

    def save_records(self):
        self.dataset.write_text(''.join(json.dumps(record) + '\n' for record in self.records))

    @staticmethod
    def complete(sample, out):
        initialize_run(out, sample)
        result = {'run_status': 'complete', 'verification': classify_verification({
            'status': 'proved', 'proof_scope': 'non_main_functions',
            'reason': 'Synthetic fixture; no proof process executed.'})}
        write_json(out / 'result.json', result)
        return result

    def invoke(self, operation=None, **kwargs):
        output = io.StringIO()
        operation = operation or (lambda sample, out, **settings: self.complete(sample, out))
        with patch.object(batch, 'run_pipeline', side_effect=operation) as calls, \
                contextlib.redirect_stdout(output):
            result = batch.run_batch(self.dataset, **kwargs)
        return result, output.getvalue(), calls

    @staticmethod
    def entries(result):
        return [json.loads(line) for line in Path(result['results']).read_text().splitlines()]

    def test_shared_imports_interdependent_functions_and_parameterless_solve_enter_pipeline(self):
        captured = []

        def operation(sample, out, **settings):
            captured.append((sample.function, sample.code, dict(settings)))
            return self.complete(sample, out)

        with patch.object(batch, 'select_core_function', side_effect=AssertionError('old selector invoked')):
            result, output, calls = self.invoke(operation)
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(result['skipped'], 0)
        self.assertEqual(result['verification_scope'], 'non_main_functions')
        self.assertIn('全部非 main 函数', output)
        for function, source, settings in captured:
            self.assertIsNone(function)
            self.assertEqual(source, MULTI_FUNCTION_SOURCE)
            self.assertEqual(settings, {'repair_iterations': 0, 'cheat': True,
                                        'cheat_iterations': 2, 'exclude_main': True})
        for entry in self.entries(result):
            self.assertEqual(entry['target_functions'], ['helper', 'solve'])
            self.assertIsNone(entry['function'])
            self.assertTrue(entry['pipeline_executed'])
            self.assertEqual(entry['verification_scope'], 'non_main_functions')
        self.assertEqual(read_json(Path(result['progress']))['verification_scope'], 'non_main_functions')

    def test_new_scope_resume_reuses_the_pending_run_and_keeps_full_source(self):
        attempted = []

        def interrupted(sample, out, **settings):
            attempted.append(out)
            initialize_run(out, sample)
            if sample.row == 0:
                (out / '.debug/round.txt').write_text('saved checkpoint')
                raise KeyboardInterrupt()
            return self.complete(sample, out)

        first, _, _ = self.invoke(interrupted)
        self.assertEqual(first['status'], 'interrupted')

        def resumed(sample, out, **settings):
            attempted.append(out)
            self.assertIsNone(sample.function)
            self.assertEqual(sample.code, MULTI_FUNCTION_SOURCE)
            self.assertTrue(settings['exclude_main'])
            if sample.row == 0:
                self.assertEqual((out / '.debug/round.txt').read_text(), 'saved checkpoint')
            return self.complete(sample, out)

        final, _, _ = self.invoke(resumed, resume=Path(first['batch']))
        self.assertEqual(final['status'], 'complete')
        self.assertEqual(final['verification_scope'], 'non_main_functions')
        self.assertEqual(attempted[0], attempted[1])
        self.assertEqual([entry['row'] for entry in self.entries(final)], [0, 1])

    def test_old_batch_without_scope_keeps_single_function_routing_and_journal(self):
        for record in self.records:
            record['code'] = 'fn solve(x: i32) -> i32 { x }\nfn main() {}'
        self.save_records()

        def interrupted(sample, out, **settings):
            initialize_run(out, sample)
            if sample.row == 1:
                (out / '.debug/legacy.txt').write_text('legacy checkpoint')
                raise KeyboardInterrupt()
            return self.complete(sample, out)

        first, _, _ = self.invoke(interrupted, function='solve')
        directory = Path(first['batch'])
        before = Path(first['results']).read_bytes()
        state = read_json(Path(first['progress']))
        state.pop('verification_scope')
        state['function'] = None  # Legacy automatic core selection.
        write_json(Path(first['progress']), state)
        captured = []

        def resumed(sample, out, **settings):
            captured.append((sample.function, settings))
            self.assertEqual((out / '.debug/legacy.txt').read_text(), 'legacy checkpoint')
            return self.complete(sample, out)

        final, output, _ = self.invoke(resumed, resume=directory)
        self.assertEqual(final['verification_scope'], 'legacy_core_selection')
        self.assertEqual(captured[0][0], 'solve')
        self.assertNotIn('exclude_main', captured[0][1])
        self.assertIn('旧单函数筛选范围', output)
        self.assertIn('新建批次', output)
        self.assertTrue(Path(first['results']).read_bytes().startswith(before))
        self.assertEqual([entry['row'] for entry in self.entries(final)], [0, 1])

    def test_explicit_function_keeps_the_existing_single_function_override(self):
        for record in self.records:
            record['code'] = 'fn alpha(x: i32) -> i32 { x }\nfn beta(x: i32) -> i32 { x + 1 }'
        self.save_records()
        captured = []

        def operation(sample, out, **settings):
            captured.append((sample.function, settings))
            return self.complete(sample, out)

        result, _, _ = self.invoke(operation, function='beta')
        self.assertEqual(result['verification_scope'], 'selected_source_function')
        self.assertEqual([function for function, _ in captured], ['beta', 'beta'])
        self.assertTrue(all('exclude_main' not in settings for _, settings in captured))
        self.assertTrue(all(entry['target_functions'] == ['beta'] for entry in self.entries(result)))

    def test_pipeline_failure_keeps_execution_flag_and_later_cases_continue(self):
        def operation(sample, out, **settings):
            initialize_run(out, sample)
            if sample.row == 0:
                raise RuntimeError('Synthetic execution failure')
            return self.complete(sample, out)

        with self.assertLogs(batch.logger, level='ERROR'):
            result, _, calls = self.invoke(operation)
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(result['skipped'], 0)
        entries = self.entries(result)
        self.assertEqual([entry['status'] for entry in entries], ['failed', 'proved'])
        self.assertTrue(all(entry['pipeline_executed'] is True for entry in entries))
        self.assertTrue(all(entry['target_functions'] == ['helper', 'solve'] for entry in entries))

    def test_unknown_saved_scope_is_rejected_before_processing(self):
        first, _, _ = self.invoke(limit=1)
        state = read_json(Path(first['progress']))
        state['verification_scope'] = 'unknown_scope'
        write_json(Path(first['progress']), state)
        with patch.object(batch, 'run_pipeline') as pipeline:
            with self.assertRaisesRegex(ValueError, '验证范围'):
                batch.run_batch(self.dataset, resume=Path(first['batch']))
        pipeline.assert_not_called()


if __name__ == '__main__':
    unittest.main()
