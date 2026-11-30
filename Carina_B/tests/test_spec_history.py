"""Visible specification backups retain exact bytes and version grouping."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.spec_history import backup_specification


class SpecHistoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name) / 'agent2'

    def snapshot(self, label):
        return (('// ' + label + '\r\nfn solve() {}\r\n').encode(),
                ('{"spec": "' + label + '"}\r\n').encode(),
                ('{"functions": ["' + label + '"]}\n').encode())

    def contents(self, directory):
        return {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()}

    def test_first_snapshot_and_repetition_keep_exact_bytes_without_history(self):
        given = self.snapshot('first')
        old = backup_specification(self.directory, *given)
        self.assertEqual(self.contents(old), dict(zip(
            ('old_verification.rs', 'old_spec_round1.json', 'old_spec_round2.json'), given)))
        backup_specification(self.directory, *given)
        self.assertEqual(sorted(path.name for path in old.iterdir()),
                         ['old_spec_round1.json', 'old_spec_round2.json', 'old_verification.rs'])

    def test_changed_snapshots_archive_prior_sets_without_replacing_versions(self):
        old = backup_specification(self.directory, *self.snapshot('first'))
        first = self.contents(old)
        backup_specification(self.directory, *self.snapshot('second'))
        second = self.contents(old)
        self.assertEqual(self.contents(old / 'version1'), first)
        (old / 'version2').mkdir()
        (old / 'version2/keep.txt').write_text('reserved')
        backup_specification(self.directory, *self.snapshot('third'))
        self.assertEqual(self.contents(old / 'version1'), first)
        self.assertEqual(self.contents(old / 'version3'), second)
        self.assertEqual((old / 'version2/keep.txt').read_text(), 'reserved')

    def test_missing_json_does_not_mix_versions_or_create_empty_files(self):
        old = backup_specification(self.directory, *self.snapshot('first'))
        first = self.contents(old)
        new_source = b'fn next() {}\n'
        backup_specification(self.directory, new_source, None, None)
        self.assertEqual(self.contents(old), {'old_verification.rs': new_source})
        self.assertEqual(self.contents(old / 'version1'), first)

    def test_invalid_input_does_not_create_or_rotate_any_backup(self):
        with self.assertRaises(ValueError):
            backup_specification(self.directory, b'source', b'', None)
        self.assertFalse(self.directory.exists())
        old = backup_specification(self.directory, *self.snapshot('first'))
        before = self.contents(old)
        with self.assertRaises(ValueError):
            backup_specification(self.directory, b'source', b'{}', 'wrong type')
        self.assertEqual(self.contents(old), before)
        self.assertFalse((old / 'version1').exists())

    def test_install_failure_restores_the_whole_previous_snapshot(self):
        old = backup_specification(self.directory, *self.snapshot('first'))
        before = self.contents(old)
        original = Path.rename

        def rename(path, destination):
            if path.parent.name.startswith('.pending_') and path.name == 'old_spec_round1.json':
                raise OSError('Recorded install failure')
            return original(path, destination)

        with patch.object(Path, 'rename', rename), self.assertRaises(OSError):
            backup_specification(self.directory, *self.snapshot('second'))
        self.assertEqual(self.contents(old), before)
        self.assertFalse((old / 'version1').exists())


if __name__ == '__main__':
    unittest.main()
