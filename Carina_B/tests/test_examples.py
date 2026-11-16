import errno
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.examples import case_info_text, save_example


class ExampleArchiveTests(unittest.TestCase):
    def fixture(self, root, number=1):
        run = root / 'runs' / ('run' + str(number))
        (run / '.debug').mkdir(parents=True)
        (run / 'agent2').mkdir()
        (run / '.debug/state.json').write_text(json.dumps({
            'sample_id': 's-example', 'identity': {'row': 42, 'function': 'solve'},
        }), encoding='utf-8')
        (run / '.debug/evidence.bin').write_bytes(b'\x00\xff\r\n')
        (run / 'agent2/verification.rs').write_bytes(b'// manual edit\r\nfn solve() {}\r\n')
        (run / 'result.json').write_bytes(b'{"unit":"/old/runs/run1/agent2/verification.rs"}\n')
        return run

    def snapshot(self, path):
        return {file.relative_to(path).as_posix(): file.read_bytes()
                for file in path.rglob('*') if file.is_file()}

    def test_moves_entire_directory_preserving_existing_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = self.fixture(root)
            before = self.snapshot(run)
            destination = save_example(run, root / 'examples')
            self.assertEqual(destination, root / 'examples/Example1')
            self.assertFalse(run.exists())
            after = self.snapshot(destination)
            self.assertEqual({name: after[name] for name in before}, before)
            self.assertEqual(set(after) - set(before), {'case_info.txt'})
            self.assertFalse((destination / 'run1').exists())
            note = (destination / 'case_info.txt').read_text()
            for item in ('case_id: s-example', 'row: 42', 'function: solve', 'original_run: run1'):
                self.assertIn(item, note)

    def test_uses_next_number_and_preserves_existing_note(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = save_example(self.fixture(root, 1), root / 'examples')
            original = self.snapshot(first)
            run = self.fixture(root, 2)
            (run / 'case_info.txt').write_text('My existing note', encoding='utf-8')
            second = save_example(run, root / 'examples')
            self.assertEqual(second.name, 'Example2')
            self.assertEqual(self.snapshot(first), original)
            self.assertEqual((second / 'case_info.txt').read_text(), 'My existing note')
            self.assertIn('original_run: run2', (second / 'case_info_2.txt').read_text())

    def test_original_false_label_is_preserved_with_edited_proved_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = self.fixture(root)
            (run / '.debug/baseline.json').write_text(json.dumps({
                'correctness': False, 'p_id': 'p-example', 'status': 'Wrong Answer',
            }), encoding='utf-8')
            (run / 'result.json').write_text(json.dumps({'verification': {
                'verification_outcome': 'proved', 'proof_scope': 'edited_verification_unit',
                'input_modified': True,
            }}), encoding='utf-8')

            destination = save_example(run, root / 'examples')
            note = (destination / 'case_info.txt').read_text(encoding='utf-8')
            for item in ('problem_id: p-example', 'dataset_correctness: false',
                         'dataset_status: Wrong Answer', 'verification_outcome: proved',
                         'proof_scope: edited_verification_unit', 'input_modified: true'):
                self.assertIn(item, note)

    def test_accepted_label_can_be_read_from_result_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = self.fixture(Path(tmp))
            (run / 'result.json').write_text(json.dumps({'dataset_baseline': {
                'correctness': True, 'p_id': 'p-accepted', 'status': 'Accepted',
            }}), encoding='utf-8')

            note = case_info_text(run)
            for item in ('problem_id: p-accepted', 'dataset_correctness: true',
                         'dataset_status: Accepted', 'verification_outcome: not-run'):
                self.assertIn(item, note)

    def test_cheat_proof_is_separate_from_normal_failure_and_dataset_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = self.fixture(root)
            (run / 'result.json').write_text(json.dumps({
                'dataset_baseline': {'correctness': False, 'status': 'Wrong Answer'},
                'verification': {'status': 'unproved', 'verification_outcome': 'unproved',
                                 'proof_scope': 'selected_source_function', 'input_modified': False},
                'cheat': {'enabled': True, 'entered': True, 'iterations': 1,
                          'max_iterations': 2, 'stop_reason': 'proved'},
                'cheat_verification': {'status': 'proved', 'verification_outcome': 'proved',
                                       'requirements_fidelity': False},
            }), encoding='utf-8')

            destination = save_example(run, root / 'examples')
            note = (destination / 'case_info.txt').read_text(encoding='utf-8')
            fields = dict(line.split(': ', 1) for line in note.splitlines() if ': ' in line)
            self.assertTrue(fields['dataset_correctness'].startswith('false'))
            self.assertEqual(fields['dataset_status'], 'Wrong Answer')
            self.assertTrue(fields['verification_outcome'].startswith('unproved'))
            self.assertTrue(fields['cheat_enabled'].startswith('true'))
            self.assertTrue(fields['cheat_entered'].startswith('true'))
            self.assertEqual(fields['cheat_iterations'], '1')
            self.assertEqual(fields['cheat_max_iterations'], '2')
            self.assertTrue(fields['cheat_verification_outcome'].startswith('proved'))
            self.assertTrue(fields['requirements_fidelity'].startswith('false'))

    def test_entered_cheat_without_reverification_is_not_a_proof(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = self.fixture(Path(tmp))
            (run / 'result.json').write_text(json.dumps({
                'verification': {'status': 'unproved', 'verification_outcome': 'unproved',
                                 'cheat': {'enabled': True, 'entered': True, 'iterations': 1,
                                           'max_iterations': 2, 'stop_reason': 'no_changes'}},
            }), encoding='utf-8')

            note = case_info_text(run)
            fields = dict(line.split(': ', 1) for line in note.splitlines() if ': ' in line)
            self.assertTrue(fields['verification_outcome'].startswith('unproved'))
            self.assertTrue(fields['cheat_entered'].startswith('true'))
            self.assertTrue(fields['cheat_verification_outcome'].startswith('not-run'))
            self.assertTrue(fields['dataset_correctness'].startswith('unknown'))

    def test_missing_evidence_stays_unknown_and_proved_does_not_supply_a_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = self.fixture(Path(tmp))
            note = case_info_text(run)
            for item in ('dataset_correctness: unknown', 'dataset_status: unknown',
                         'verification_outcome: not-run', 'proof_scope: unknown',
                         'input_modified: unknown'):
                self.assertIn(item, note)

            (run / 'result.json').write_text(json.dumps({'verification': {
                'verification_outcome': 'proved', 'proof_scope': 'selected_source_function',
                'input_modified': False,
            }}), encoding='utf-8')
            note = case_info_text(run)
            self.assertIn('dataset_correctness: unknown', note)
            self.assertIn('dataset_status: unknown', note)
            self.assertIn('verification_outcome: proved', note)

    def test_invalid_case_identity_does_not_move(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = self.fixture(root)
            (run / '.debug/state.json').write_text('{"identity":{"row":42}}')
            before = self.snapshot(run)
            with self.assertRaises(ValueError):
                save_example(run, root / 'examples')
            self.assertEqual(self.snapshot(run), before)
            self.assertFalse((root / 'examples').exists())

    def test_cross_device_failure_preserves_source_and_removes_reservation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = self.fixture(root)
            before = self.snapshot(run)
            with patch.object(Path, 'rename', side_effect=OSError(errno.EXDEV, 'different devices')):
                with self.assertRaisesRegex(ValueError, '同一文件系统'):
                    save_example(run, root / 'examples')
            self.assertEqual(self.snapshot(run), before)
            self.assertEqual(list((root / 'examples').iterdir()), [])

    def test_rename_failure_preserves_all_source_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = self.fixture(root)
            before = self.snapshot(run)
            with patch.object(Path, 'rename', side_effect=PermissionError('denied')):
                with self.assertRaises(PermissionError):
                    save_example(run, root / 'examples')
            self.assertEqual(self.snapshot(run), before)
            self.assertEqual(list((root / 'examples').iterdir()), [])


if __name__ == '__main__':
    unittest.main()
