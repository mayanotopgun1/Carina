import csv
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from Carina_B.carina_b.dataset import load_sample
from Carina_B.carina_b.storage import allocate_run, checkpoint, find_run, initialize_run, read_json


class DatasetStorageTests(unittest.TestCase):
    def sample(self, root):
        path = root / 'input.json'
        path.write_text(json.dumps({'description': 'Print the sum.', 'code': 'fn main() {}',
                                    'correctness': False}))
        return load_sample(path)

    def test_labels_are_not_agent_input_and_modified_source_cannot_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample = self.sample(root)
            self.assertEqual(set(sample.agent_input()), {'sample_id', 'description', 'code'})
            run = allocate_run(root / 'runs')
            initialize_run(run, sample)
            self.assertEqual(find_run(sample, root / 'runs'), run)
            self.assertIs(read_json(run / '.debug/baseline.json')['correctness'], False)
            sample.code = 'fn main() { println!("different"); }'
            with self.assertRaises(ValueError):
                initialize_run(run, sample)
            self.assertIsNone(find_run(sample, root / 'runs'))

    def test_round_checkpoint_is_durable_after_next_round_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            artifact = run / 'agent1/req_round1.json'
            calls = []
            def operation():
                calls.append(1)
                return {'requirement': 'kept'}
            with self.assertLogs('Carina_B.carina_b.storage', level='INFO') as generated:
                first = checkpoint(run, artifact, {'source': 'a'}, operation)
            self.assertEqual([record.getMessage() for record in generated.records],
                             ['开始生成：agent1/req_round1.json'])
            try:
                raise RuntimeError('round2 overloaded')
            except RuntimeError:
                pass
            with self.assertLogs('Carina_B.carina_b.storage', level='INFO') as reused:
                second = checkpoint(run, artifact, {'source': 'a'}, operation)
            self.assertEqual([record.getMessage() for record in reused.records],
                             ['复用已保存结果：agent1/req_round1.json（本次未调用模型）'])
            self.assertEqual(first, second)
            self.assertEqual(len(calls), 1)
            with self.assertLogs('Carina_B.carina_b.storage', level='INFO') as changed:
                checkpoint(run, artifact, {'source': 'b'}, operation)
            self.assertEqual([record.getMessage() for record in changed.records],
                             ['开始生成：agent1/req_round1.json'])
            self.assertEqual(len(calls), 2)

    def test_metadata_hash_prevents_wrong_record_join(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'records.jsonl').write_text(json.dumps({'description': 'd', 'code': 'fn main() {}', 'correctness': True})+'\n')
            with (root / 'metadata.csv').open('w', newline='') as f:
                writer = csv.DictWriter(f, fieldnames=['row_id', 's_id', 'code_sha256'])
                writer.writeheader()
                writer.writerow({'row_id': 0, 's_id': 's1', 'code_sha256': hashlib.sha256(b'wrong code').hexdigest()})
            with self.assertRaises(ValueError):
                load_sample(root / 'records.jsonl')

    def test_run_numbers_and_corrupt_run_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample = self.sample(root)
            first = allocate_run(root / 'runs')
            initialize_run(first, sample)
            second = allocate_run(root / 'runs')
            (second / '.debug').mkdir()
            (second / '.debug/state.json').write_text('{bad')
            self.assertEqual(second.name, 'run2')
            self.assertEqual(find_run(sample, root / 'runs'), first)


if __name__ == '__main__':
    unittest.main()
