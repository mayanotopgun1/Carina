"""Unit tests for ghost-erasure function body preservation in body_guard.py."""
import unittest

from Carina_B.carina_b.body_guard import (
    erase_ghost_proofs,
    exec_tokens,
    extract_function_bodies,
    replace_and_verify_bodies,
    verify_function_body,
)
from Carina_B.carina_b.inventory import SourceError


SAMPLE_SOURCE = """use vstd::prelude::*;
verus! {
fn find(n: i32, v: i32) -> (result: Option<(i32, i32, i32)>)
requires
    0 <= n <= 2000,
ensures
    true,
{
    for a in 0..=n {
        for b in 0..(n - a) {
            let c = n - a - b;
            if a * 10000 + b * 5000 + c * 1000 == v {
                return Some((a, b, c));
            }
        }
    }
    None
}
}
"""


class BodyGuardTests(unittest.TestCase):
    def test_accepts_rich_verus_proof_constructs_without_micromanaging(self):
        original = extract_function_bodies(SAMPLE_SOURCE, ['find'])['find']
        annotated = """{
    let ghost orig_n: int = n as int;
    broadcast use vstd::arithmetic::mul::group_mul_properties;
    for a in 0..=n
        invariant
            0 <= a <= n + 1,
            orig_n == n as int,
    {
        proof {
            assert(a as int >= 0);
        }
        for b in 0..(n - a)
            invariant
                0 <= b <= n - a,
            decreases (n - a) - b,
        {
            let c = n - a - b;
            assert(a as int + b as int + c as int == n as int) by (nonlinear_arith)
                requires c == n - a - b;
            if a * 10000 + b * 5000 + c * 1000 == v {
                assert forall|x: int| x == a as int implies x >= 0 by {
                    assert(a >= 0);
                };
                return Some((a, b, c));
            }
        }
    }
    reveal(find_ok);
    None
}"""
        verify_function_body(original, annotated, 'find')
        rewritten = replace_and_verify_bodies(SAMPLE_SOURCE, {'find': annotated}, ['find'])
        self.assertIn('broadcast use vstd::arithmetic::mul::group_mul_properties;', rewritten)
        self.assertIn('assert forall|x: int|', rewritten)

    def test_rejects_subtle_exec_mutation_in_loop_bound(self):
        original = extract_function_bodies(SAMPLE_SOURCE, ['find'])['find']
        sneaky = original.replace('0..(n - a)', '0..=(n - a)')
        with self.assertRaisesRegex(SourceError, '改动了原程序可执行代码'):
            verify_function_body(original, sneaky, 'find')

    def test_rejects_string_literal_content_mutation(self):
        original = """{
    let s = "Yes";
    s
}"""
        mutated = """{
    let s = "No!";
    s
}"""
        with self.assertRaisesRegex(SourceError, '改动了原程序可执行代码'):
            verify_function_body(original, mutated, 'greet')

    def test_rejects_trust_escapes_and_new_unsafe(self):
        original = extract_function_bodies(SAMPLE_SOURCE, ['find'])['find']
        for bad_stmt in (
            'proof { assume(false); }',
            'proof { admit(); }',
            'unsafe { }',
        ):
            candidate = '{\n    ' + bad_stmt + '\n' + original[1:]
            with self.subTest(bad_stmt=bad_stmt), self.assertRaises(SourceError):
                verify_function_body(original, candidate, 'find')

    def test_preserves_output_trace_blocks_and_blocks_their_deletion(self):
        original = """{
    let _carina_output_stmt_1: () = {
        proof {
            reveal_strlit("Yes");
            _carina_output_trace = _carina_output_trace + _carina_output::render("Yes");
        }
    };
}"""
        valid = """{
    proof { assert(true); }
    let _carina_output_stmt_1: () = {
        proof {
            reveal_strlit("Yes");
            _carina_output_trace = _carina_output_trace + _carina_output::render("Yes");
        }
    };
}"""
        verify_function_body(original, valid, '_carina_core')

        deleted_trace = """{
    let _carina_output_stmt_1: () = {
    };
}"""
        with self.assertRaisesRegex(SourceError, '改动了原程序可执行代码'):
            verify_function_body(original, deleted_trace, '_carina_core')

    def test_user_variable_named_decreases_in_while_head_is_preserved(self):
        original = """{
    let mut decreases = n;
    while decreases > 0 {
        decreases -= 1;
    }
    decreases
}"""
        annotated = """{
    let mut decreases = n;
    while decreases > 0
        invariant decreases >= 0,
        decreases decreases,
    {
        assert(decreases > 0);
        decreases -= 1;
    }
    decreases
}"""
        verify_function_body(original, annotated, 'countdown')
        self.assertEqual(
            exec_tokens(erase_ghost_proofs(original)),
            exec_tokens(erase_ghost_proofs(annotated)),
        )

    def test_rejects_non_body_signature_or_unbalanced_braces(self):
        original = '{ 1 }'
        with self.assertRaises(SourceError):
            verify_function_body(original, 'fn f() -> i32 { 1 }', 'f')
        with self.assertRaises(SourceError):
            verify_function_body(original, '{ 1 ', 'f')


if __name__ == '__main__':
    unittest.main()
