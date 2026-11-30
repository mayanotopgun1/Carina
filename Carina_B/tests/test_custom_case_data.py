"""Custom-case loading without model calls or rewriting user inputs."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.dataset import load_custom_sample, load_sample, resolve_custom_case


class CustomCaseDataTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.patch = patch('Carina_B.carina_b.dataset.CUSTOM_CASES_ROOT', self.root)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def case(self, name='myCase1', label='incorrect'):
        case = self.root / name
        case.mkdir()
        (case / 'req.txt').write_text('Return the largest nonempty-subarray product.\n', encoding='utf-8')
        (case / '1.rs').write_text('fn solve(xs: &[i64]) -> Option<i64> { xs.first().copied() }\n', encoding='utf-8')
        if label is not None:
            (case / 'correctness.txt').write_text(label, encoding='utf-8')
        return case

    def test_reads_original_files_and_keeps_label_outside_agent_input(self):
        case = self.case()
        before = {path.name: path.read_bytes() for path in case.iterdir()}
        sample = load_sample(case)
        self.assertEqual(sample.sample_id, 'myCase1')
        self.assertEqual(sample.dataset, str(case.resolve()))
        self.assertEqual(sample.row, 0)
        self.assertIsNone(sample.function)
        self.assertEqual(sample.description, (case / 'req.txt').read_text())
        self.assertEqual(sample.code, (case / '1.rs').read_text())
        self.assertEqual(sample.baseline, {'correctness': False})
        self.assertEqual(set(sample.agent_input()), {'sample_id', 'description', 'code'})
        self.assertEqual({path.name: path.read_bytes() for path in case.iterdir()}, before)

    def test_known_labels_and_unknown_or_missing_label(self):
        for number, (label, expected) in enumerate((('correct', True), ('incorrect', False),
                                                   (' TRUE \n', True), ('False', False),
                                                   ('UnKnOwN', None), (None, None))):
            with self.subTest(label=label):
                sample = load_custom_sample(self.case('case' + str(number), label))
                self.assertIs(sample.baseline['correctness'], expected)

    def test_preserves_source_and_requirement_line_endings(self):
        case = self.case()
        requirement = b'Return the input.\r\nSecond line.\r\n'
        source = b'fn solve(n: i64) -> i64 {\r\n    n\r\n}\r\n'
        (case / 'req.txt').write_bytes(requirement)
        (case / '1.rs').write_bytes(source)
        sample = load_sample(case)
        self.assertEqual(sample.description.encode('utf-8'), requirement)
        self.assertEqual(sample.code.encode('utf-8'), source)

    def test_label_changes_do_not_change_source_identity_or_model_input(self):
        case = self.case()
        first = load_sample(case)
        (case / 'correctness.txt').write_text('correct')
        second = load_sample(case)
        self.assertEqual(first.identity, second.identity)
        self.assertEqual(first.agent_input(), second.agent_input())
        self.assertIs(first.baseline['correctness'], False)
        self.assertIs(second.baseline['correctness'], True)

    def test_rejects_bad_labels_and_nonzero_rows(self):
        for number, label in enumerate(('', 'yes', 'maybe')):
            with self.subTest(label=label), self.assertRaisesRegex(ValueError, 'correctness.txt'):
                load_sample(self.case('case' + str(number), label))
        case = self.case()
        with self.assertRaisesRegex(ValueError, '--row 0'):
            load_sample(case, row=1)

    def test_requires_nonempty_requirement_and_one_nonempty_rust_file(self):
        for number, edit in enumerate((
                lambda case: (case / 'req.txt').unlink(),
                lambda case: (case / 'req.txt').write_text(' \n'),
                lambda case: (case / '1.rs').unlink(),
                lambda case: (case / '2.rs').write_text('fn extra() {}'),
                lambda case: (case / '1.rs').write_text(' \n'))):
            with self.subTest(edit=number):
                case = self.case('case' + str(number))
                edit(case)
                with self.assertRaises(ValueError):
                    load_sample(case)

    def test_resolves_exact_or_unique_case_insensitive_names(self):
        case = self.case()
        self.assertEqual(resolve_custom_case('myCase1'), case.resolve())
        self.assertEqual(resolve_custom_case('mycase1'), case.resolve())
        self.assertEqual(resolve_custom_case('MYCASE1'), case.resolve())

    def test_rejects_ambiguous_missing_and_non_directory_names(self):
        self.case('Case1')
        self.case('case1')
        self.assertEqual(resolve_custom_case('Case1'), self.root / 'Case1')
        with self.assertRaisesRegex(ValueError, '多个目录'):
            resolve_custom_case('CASE1')
        (self.root / 'not_a_case').write_text('file')
        for name in ('missing', 'not_a_case'):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, '不存在'):
                resolve_custom_case(name)
        for name in ('', '.', '..', '../myCase1', '/tmp/case', 'nested/case',
                     'nested\\case', ' case', 'case\n'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                resolve_custom_case(name)

    def test_rejects_a_directory_link_outside_the_cases_root(self):
        with tempfile.TemporaryDirectory() as outside:
            (self.root / 'linked').symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, '直接子目录'):
                resolve_custom_case('linked')


if __name__ == '__main__':
    unittest.main()
