"""Batch counts follow the last real verification, using local fixtures only."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b import batch
from Carina_B.carina_b.config import RunConfig, config_scope
from Carina_B.carina_b.llm import LLMError
from Carina_B.carina_b.storage import initialize_run, read_json, write_json
from Carina_B.carina_b.verifier import classify_verification


class BatchFinalOutcomeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runs = self.root / 'runs'
        self.dataset = self.root / 'records.jsonl'
        self.records = [
            {'sample_id': 'outcome-' + str(row), 'description': 'Unique problem ' + str(row),
             'code': 'fn solve(x: i32) -> i32 { x }', 'correctness': row % 2 == 0}
            for row in range(9)]
        self.dataset.write_text(''.join(json.dumps(item) + '\n' for item in self.records))
        for manager in (patch('Carina_B.carina_b.storage.RUNS_ROOT', self.runs),
                        config_scope(RunConfig(repair_iterations=0, cheat=True, cheat_iterations=2))):
            manager.__enter__()
            self.addCleanup(manager.__exit__, None, None, None)

    @staticmethod
    def verification(status, reason):
        return classify_verification({'status': status, 'reason': reason})

    def pipeline(self, sample, out, **settings):
        initialize_run(out, sample)
        if sample.row == 8:
            raise LLMError('Synthetic model failure; no network request.')
        initial, final, applied = {
            0: ('spec_error', 'proved', True),
            1: ('unproved', 'proved', True),
            2: ('unproved', 'unproved', True),
            3: ('unproved', 'spec_error', True),
            4: ('unproved', 'unsupported', True),
            5: ('unproved', None, False),
            6: ('unproved', 'tool_error', True),
            7: ('unproved', 'proved', False),
        }[sample.row]
        original = self.verification(initial, 'Synthetic original verification.')
        result = {'run_status': 'failed' if final == 'tool_error' else 'complete',
                  'verification': original}
        if final is not None:
            cheat = self.verification(final, 'Synthetic EX1 verification.')
            cheat.update(cheat={'applied': applied}, verification_mode='cheat',
                         requirements_fidelity=False, whole_program_requirement_proved=False)
            result['cheat_verification'] = cheat
            if applied:
                write_json(out / 'agent3/EX1/verification.json', cheat)
        write_json(out / 'result.json', result)
        return result

    def invoke(self, operation=None, **kwargs):
        output = io.StringIO()
        with patch.object(batch, 'run_pipeline', side_effect=operation or self.pipeline) as called, \
                contextlib.redirect_stdout(output):
            result = batch.run_batch(self.dataset, **kwargs)
        return result, output.getvalue(), called

    @staticmethod
    def entries(result):
        return [json.loads(line) for line in Path(result['results']).read_text().splitlines()]

    def test_final_ex1_proofs_count_as_proved_and_keep_original_outcomes(self):
        with self.assertLogs(batch.logger, level='ERROR'):
            result, _, called = self.invoke()
        self.assertEqual(called.call_count, 9)
        entries = self.entries(result)
        self.assertEqual([entry['status'] for entry in entries],
                         ['proved', 'proved', 'unproved', 'inconclusive', 'unsupported',
                          'unproved', 'failed', 'unproved', 'failed'])
        self.assertEqual(result['counts'], {'proved': 2, 'unproved': 3, 'unsupported': 1,
                                            'inconclusive': 1, 'failed': 2})
        self.assertEqual(result['outcome_policy'], 'final_verification_v1')
        self.assertEqual(result['legacy_original_entries'], 0)
        self.assertEqual(read_json(Path(result['summary']))['counts'], result['counts'])
        for row, original in ((0, 'inconclusive'), (1, 'unproved')):
            entry = entries[row]
            self.assertEqual(entry['final_result_source'], 'EX1')
            self.assertEqual(entry['verification_outcome'], 'proved')
            self.assertEqual(entry['original_verification_outcome'], original)
            self.assertEqual(entry['cheat_verification_outcome'], 'proved')
            self.assertIs(entry['requirements_fidelity'], False)
        self.assertEqual(entries[0]['original_detail_status'], 'spec_error')
        self.assertEqual(entries[1]['original_detail_status'], 'unproved')
        self.assertEqual(entries[3]['cheat_detail_status'], 'spec_error')
        self.assertEqual(entries[4]['cheat_detail_status'], 'unsupported')
        self.assertEqual(entries[5]['final_result_source'], 'original')
        self.assertEqual(entries[7]['final_result_source'], 'original')
        self.assertEqual(entries[6]['execution_status'], 'error')
        self.assertEqual(entries[8]['execution_status'], 'error')

    def test_resume_keeps_unknown_legacy_original_outcome_without_inventing_ex1_success(self):
        attempted = []

        def interrupted(sample, out, **settings):
            attempted.append(sample.row)
            if sample.row == 1:
                raise KeyboardInterrupt()
            return self.pipeline(sample, out, **settings)

        first, _, _ = self.invoke(interrupted)
        self.assertEqual(first['status'], 'interrupted')
        journal = Path(first['results'])
        legacy = self.entries(first)[0]
        for key in ('outcome_policy', 'final_result_source', 'original_verification_outcome',
                    'original_detail_status', 'cheat_verification_outcome', 'cheat_detail_status',
                    'requirements_fidelity'):
            legacy.pop(key, None)
        legacy.update(status='inconclusive', verification_outcome='inconclusive', detail_status='spec_error')
        journal.write_text(json.dumps(legacy, ensure_ascii=False) + '\n')
        before = journal.read_bytes()
        # Historical per-run results are missing; their former EX1 outcome is unknown.
        (self.runs / 'run1/result.json').unlink()
        (self.runs / 'run1/agent3/EX1/verification.json').unlink()
        final, _, _ = self.invoke(resume=Path(first['batch']))
        self.assertEqual(final['legacy_original_entries'], 1)
        self.assertEqual(read_json(Path(final['progress']))['legacy_original_entries'], 1)
        self.assertTrue(journal.read_bytes().startswith(before))
        self.assertEqual(self.entries(final)[0]['status'], 'inconclusive')
        self.assertEqual(final['counts']['proved'], 1)
        self.assertEqual(final['counts']['inconclusive'], 2)
        self.assertEqual(attempted, [0, 1])

    def test_durable_final_ex1_result_is_recovered_once_after_interrupted_progress_write(self):
        append = batch._append_result

        def interrupt_after_journal(directory, entry):
            append(directory, entry)
            raise KeyboardInterrupt()

        with patch.object(batch, '_append_result', side_effect=interrupt_after_journal):
            first, _, _ = self.invoke()
        self.assertEqual(first['processed'], 0)
        self.assertEqual(self.entries(first)[0]['status'], 'proved')
        with self.assertLogs(batch.logger, level='ERROR'):
            final, _, called = self.invoke(resume=Path(first['batch']))
        self.assertEqual(called.call_count, 8)
        self.assertEqual(final['counts']['proved'], 2)
        self.assertEqual(final['legacy_original_entries'], 0)
        self.assertEqual([entry['row'] for entry in self.entries(final)], list(range(9)))


if __name__ == '__main__':
    unittest.main()
