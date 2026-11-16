"""Source merging checks use local text fixtures, rather than model responses."""
import unittest

from Carina_B.carina_b.source_merge import RepairConflict, merge_verification_source


class SourceMergeTests(unittest.TestCase):
    def setUp(self):
        self.base = ('use vstd::prelude::*;\n\nverus! {\n'
                     'fn solve(a: i32) -> (result: i32)\n'
                     'requires a >= 0,\nensures result == expected(a),\n'
                     '{\n    a + 1\n}\n\n'
                     'spec fn expected(a: int) -> int {\n    a + 1\n}\n}\n')

    def test_attribute_repair_preserves_body_contract_and_comment_edits(self):
        current = self.base.replace('requires a >= 0,', 'requires 0 <= a <= 10,')
        current = current.replace('    a + 1\n}\n\n', '    /* local implementation */\n    a + 2\n}\n\n', 1)
        current = '// my experiment\n' + current
        repaired = self.base.replace('fn solve(', '#[verifier::nonlinear]\nfn solve(', 1)
        result = merge_verification_source(self.base, current, repaired)
        self.assertEqual(result, current.replace('fn solve(', '#[verifier::nonlinear]\nfn solve(', 1))

    def test_spec_repair_preserves_separate_local_contract_and_body(self):
        current = self.base.replace('requires a >= 0,', 'requires a >= 2,')
        current = current.replace('    a + 1\n}\n\n', '    a + 5\n}\n\n', 1)
        repaired = self.base.replace('spec fn expected(a: int)', 'pub open spec fn expected(a: int)')
        result = merge_verification_source(self.base, current, repaired)
        self.assertEqual(result, current.replace('spec fn expected(a: int)', 'pub open spec fn expected(a: int)'))

    def test_conflicting_edit_raises_without_a_reconstructed_result(self):
        current = self.base.replace('requires a >= 0,', 'requires a >= 10,')
        repaired = self.base.replace('requires a >= 0,', 'requires a >= 20,')
        with self.assertRaisesRegex(RepairConflict, 'base lines 5-5'):
            merge_verification_source(self.base, current, repaired)
        self.assertIn('requires a >= 10,', current)

    def test_identical_change_is_not_repeated(self):
        repaired = self.base.replace('fn solve(', '#[verifier::nonlinear]\nfn solve(', 1)
        current = repaired.replace('    a + 1\n}\n\n', '    a + 3\n}\n\n', 1)
        self.assertEqual(merge_verification_source(self.base, current, repaired), current)

    def test_same_line_replacement_is_already_applied(self):
        repaired = self.base.replace('requires a >= 0,', 'requires a >= 3,')
        self.assertEqual(merge_verification_source(self.base, repaired, repaired), repaired)

    def test_inserted_and_deleted_local_lines_are_mapped(self):
        current = '// added first line\n' + self.base
        current = current.replace('    a + 1\n}\n\n', '    a + 1\n}\n', 1)
        repaired = self.base.replace('spec fn expected(a: int)', 'pub open spec fn expected(a: int)')
        self.assertEqual(merge_verification_source(self.base, current, repaired),
                         current.replace('spec fn expected(a: int)', 'pub open spec fn expected(a: int)'))

    def test_multiple_nonconflicting_repairs_apply_together(self):
        current = self.base.replace('    a + 1\n}\n\n', '    a + 8\n}\n\n', 1)
        repaired = self.base.replace('fn solve(', '#[verifier::nonlinear]\nfn solve(', 1)
        repaired = repaired.replace('spec fn expected(a: int)', 'pub open spec fn expected(a: int)')
        expected = current.replace('fn solve(', '#[verifier::nonlinear]\nfn solve(', 1)
        expected = expected.replace('spec fn expected(a: int)', 'pub open spec fn expected(a: int)')
        self.assertEqual(merge_verification_source(self.base, current, repaired), expected)

    def test_any_conflict_rejects_the_entire_set(self):
        current = self.base.replace('requires a >= 0,', 'requires a >= 10,')
        repaired = self.base.replace('fn solve(', '#[verifier::nonlinear]\nfn solve(', 1)
        repaired = repaired.replace('requires a >= 0,', 'requires a >= 20,')
        with self.assertRaises(RepairConflict):
            merge_verification_source(self.base, current, repaired)
        self.assertNotIn('#[verifier::nonlinear]', current)

    def test_crlf_current_is_kept_and_new_lines_use_crlf(self):
        current = self.base.replace('    a + 1\n}\n\n', '    a + 2\n}\n\n', 1).replace('\n', '\r\n')
        repaired = self.base.replace('fn solve(', '#[verifier::nonlinear]\nfn solve(', 1)
        result = merge_verification_source(self.base, current, repaired)
        self.assertEqual(result, current.replace('fn solve(', '#[verifier::nonlinear]\r\nfn solve(', 1))
        self.assertNotIn('\n', result.replace('\r\n', ''))

    def test_unrelated_mixed_line_endings_are_preserved(self):
        current = self.base.replace('\n', '\r\n').replace('use vstd::prelude::*;\r\n', 'use vstd::prelude::*;\n')
        repaired = self.base.replace('spec fn expected(a: int)', 'pub open spec fn expected(a: int)')
        self.assertEqual(merge_verification_source(self.base, current, repaired),
                         current.replace('spec fn expected(a: int)', 'pub open spec fn expected(a: int)'))

    def test_final_newline_information_is_preserved(self):
        self.assertEqual(merge_verification_source('a', 'a', 'a\nb'), 'a\nb')
        self.assertEqual(merge_verification_source('a\n', 'a\n', 'a\nb\n'), 'a\nb\n')
        self.assertEqual(merge_verification_source('a\n', 'a\r\n', 'a\nb'), 'a\r\nb')

    def test_empty_input_and_no_repair(self):
        self.assertEqual(merge_verification_source('', '', 'new\n'), 'new\n')
        self.assertEqual(merge_verification_source(self.base, '// local\n' + self.base, self.base),
                         '// local\n' + self.base)

    def test_different_insertions_at_the_same_boundary_conflict(self):
        current = self.base.replace('fn solve(', '#[inline]\nfn solve(', 1)
        repaired = self.base.replace('fn solve(', '#[verifier::nonlinear]\nfn solve(', 1)
        with self.assertRaises(RepairConflict):
            merge_verification_source(self.base, current, repaired)


if __name__ == '__main__':
    unittest.main()
