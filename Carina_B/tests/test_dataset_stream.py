"""Streaming dataset ingestion fixtures; no agent or verifier is executed."""
import csv
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.dataset import iter_samples, load_sample


class DatasetStreamTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.dataset = self.root / 'records.jsonl'
        self.records = [
            {'sample_id': 'record-' + str(row), 'description': 'Return integer ' + str(row) + '.',
             'code': 'fn solve() -> i64 { ' + str(row) + ' }',
             'correctness': row % 2 == 0}
            for row in range(4)
        ]
        self.write_records()

    def write_records(self, lines=None):
        if lines is None:
            lines = [json.dumps(record) for record in self.records]
        self.dataset.write_text('\n'.join(lines) + '\n', encoding='utf-8')

    def metadata(self, entries=None):
        if entries is None:
            entries = [{
                'row_id': str(row), 's_id': 'metadata-' + str(row), 'p_id': 'p' + str(row),
                'status': 'Accepted' if record['correctness'] else 'Wrong Answer',
                'code_sha256': hashlib.sha256(record['code'].encode()).hexdigest(),
                'description_sha256': hashlib.sha256(record['description'].encode()).hexdigest(),
            } for row, record in enumerate(self.records)]
        with (self.root / 'metadata.csv').open('w', encoding='utf-8', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=[
                'row_id', 's_id', 'p_id', 'status', 'code_sha256', 'description_sha256'])
            writer.writeheader()
            writer.writerows(entries)
        return entries

    def test_stream_matches_single_record_loading_and_keeps_labels_local(self):
        self.metadata()
        entries = list(iter_samples(self.dataset))
        self.assertEqual([entry.row for entry in entries], list(range(4)))
        for entry in entries:
            self.assertIsNone(entry.error)
            sample = entry.sample
            selected = load_sample(self.dataset, entry.row)
            self.assertEqual(sample, selected)
            self.assertEqual(sample.sample_id, 'metadata-' + str(entry.row))
            self.assertEqual(set(sample.agent_input()), {'sample_id', 'description', 'code'})
            self.assertIs(sample.baseline['correctness'], entry.row % 2 == 0)
            self.assertNotIn('status', sample.agent_input())

    def test_invalid_json_row_consumes_its_metadata_and_next_row_still_matches(self):
        self.metadata()
        lines = [json.dumps(record) for record in self.records]
        lines[1] = '{not valid JSON'
        self.write_records(lines)
        entries = list(iter_samples(self.dataset))
        self.assertEqual(len(entries), 4)
        self.assertIsNone(entries[1].sample)
        self.assertIn('JSONDecodeError', entries[1].error)
        self.assertEqual(entries[2].sample.sample_id, 'metadata-2')
        self.assertEqual(entries[2].sample.code, self.records[2]['code'])
        self.assertEqual(entries[3].sample.sample_id, 'metadata-3')

    def test_bad_metadata_is_one_failed_row_without_relabeling_later_code(self):
        rows = self.metadata()
        rows[1]['code_sha256'] = hashlib.sha256(b'different source').hexdigest()
        rows[2]['row_id'] = 'wrong row'
        self.metadata(rows)
        entries = list(iter_samples(self.dataset))
        self.assertIn('code_sha256', entries[1].error)
        self.assertIn('row_id', entries[2].error)
        self.assertIsNone(entries[1].sample)
        self.assertIsNone(entries[2].sample)
        self.assertEqual(entries[3].sample.sample_id, 'metadata-3')
        self.assertEqual(entries[3].sample.baseline['p_id'], 'p3')

    def test_record_validation_and_blank_lines_are_isolated_physical_rows(self):
        self.write_records([
            '[]', json.dumps({'description': '', 'code': 'fn main() {}'}), '',
            json.dumps({'description': 'd', 'code': 1}),
            json.dumps({'description': 'd', 'code': 'fn main() {}', 'correctness': 'false'}),
            json.dumps(self.records[0]),
        ])
        entries = list(iter_samples(self.dataset))
        self.assertEqual([entry.row for entry in entries], list(range(6)))
        self.assertTrue(all(entry.sample is None and entry.error for entry in entries[:5]))
        self.assertEqual(entries[5].sample.sample_id, 'record-0')
        self.assertIsNone(entries[5].error)

    def test_invalid_utf8_is_local_to_one_row(self):
        self.dataset.write_bytes(json.dumps(self.records[0]).encode() + b'\n\xff\n' +
                                 json.dumps(self.records[2]).encode() + b'\n')
        entries = list(iter_samples(self.dataset))
        self.assertEqual([entry.row for entry in entries], [0, 1, 2])
        self.assertIn('UnicodeDecodeError', entries[1].error)
        self.assertEqual(entries[2].sample.sample_id, 'record-2')

    def test_start_row_advances_metadata_without_parsing_or_yielding_prefix(self):
        self.metadata()
        lines = [json.dumps(record) for record in self.records]
        lines[0] = '{invalid prefix'
        self.write_records(lines)
        entries = list(iter_samples(self.dataset, start_row=2))
        self.assertEqual([entry.row for entry in entries], [2, 3])
        self.assertEqual([entry.sample.sample_id for entry in entries], ['metadata-2', 'metadata-3'])
        self.assertEqual(list(iter_samples(self.dataset, start_row=4)), [])

    def test_missing_metadata_rows_are_explicit_failures(self):
        rows = self.metadata()
        self.metadata(rows[:2])
        entries = list(iter_samples(self.dataset))
        self.assertEqual(entries[1].sample.sample_id, 'metadata-1')
        for entry in entries[2:]:
            self.assertIsNone(entry.sample)
            self.assertIn('没有对应的元数据行', entry.error)

    def test_metadata_convention_does_not_attach_to_an_arbitrary_jsonl(self):
        rows = self.metadata()
        rows[0]['code_sha256'] = 'wrong'
        self.metadata(rows)
        other = self.root / 'fixtures.jsonl'
        other.write_bytes(self.dataset.read_bytes())
        entry = next(iter_samples(other))
        self.assertEqual(entry.sample.sample_id, 'record-0')
        self.assertEqual(entry.sample.baseline, {'correctness': True})

    def test_iterator_is_lazy_and_opens_each_stream_only_once(self):
        self.metadata()
        opening = Path.open
        opened = []

        def tracked_open(path, *args, **kwargs):
            opened.append(Path(path).name)
            return opening(path, *args, **kwargs)

        from Carina_B.carina_b import dataset
        with patch.object(Path, 'open', new=tracked_open), \
                patch.object(dataset, '_sample_from_record', wraps=dataset._sample_from_record) as parsing, \
                patch.object(dataset, 'load_sample', side_effect=AssertionError('No repeated row scans')):
            entries = iter_samples(self.dataset)
            self.assertEqual(opened, [])
            self.assertEqual(next(entries).row, 0)
            self.assertEqual(parsing.call_count, 1)
            self.assertEqual(next(entries).row, 1)
            self.assertEqual(parsing.call_count, 2)
            self.assertEqual([entry.row for entry in entries], [2, 3])
        self.assertEqual(opened.count('records.jsonl'), 1)
        self.assertEqual(opened.count('metadata.csv'), 1)

    def test_invalid_batch_input_is_rejected_before_iteration(self):
        for row in (-1, True, 1.5, '0', None):
            with self.subTest(row=row), self.assertRaisesRegex(ValueError, '--start-row'):
                iter_samples(self.dataset, start_row=row)
        with self.assertRaisesRegex(ValueError, '不存在'):
            iter_samples(self.root / 'missing.jsonl')
        single = self.root / 'sample.json'
        single.write_text(json.dumps(self.records[0]))
        with self.assertRaisesRegex(ValueError, 'JSONL'):
            iter_samples(single)
        with self.assertRaises(ValueError):
            iter_samples(self.root)


if __name__ == '__main__':
    unittest.main()
