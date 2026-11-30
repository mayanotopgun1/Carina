"""Source-bound EX1 edits cover handwritten proofs without replacing execution."""
import tempfile
import unittest
from pathlib import Path

from Carina_B.carina_b.ex1_proofs import (
    apply_proof_updates, proof_context, restore_owned_proofs,
)
from Carina_B.carina_b.proof_annotations import (
    apply_annotations, current_annotations, strip_annotations,
)
from Carina_B.carina_b.verifier import RustVerifier, discover_verus


class ExistingProofTests(unittest.TestCase):
    source = '''fn solve(n: u32) -> u32 {
 let mut i = 0;
 while i < n
 invariant i <= n,
 {
  assert(i < n);
  proof { let ghost old_i = i; assert(old_i == i); }
  i += 1;
 }
 i
}
'''

    def test_context_includes_raw_proofs_and_only_public_site_fields(self):
        sites, annotations = proof_context(self.source, ['solve'])
        for site in sites:
            self.assertEqual(set(site), {'id', 'function', 'kind', 'line', 'context'})
        self.assertEqual({item['site'] for item in annotations}, {
            'solve.existingInvariant1', 'solve.existingProof1', 'solve.existingProof2'})
        self.assertEqual(apply_proof_updates(self.source, [], ['solve']), self.source)

    def test_handwritten_invariant_assertion_and_proof_block_can_be_replaced_or_deleted(self):
        changed = apply_proof_updates(self.source, [
            {'site': 'solve.existingInvariant1', 'kind': 'invariant', 'text': 'invariant i <= n + 1,'},
            {'site': 'solve.existingProof1', 'kind': 'proof', 'text': ''},
            {'site': 'solve.existingProof2', 'kind': 'proof', 'text': 'assert(i <= n);'},
        ], ['solve'])
        self.assertIn('invariant i <= n + 1,', changed)
        self.assertNotIn('assert(i < n);', changed)
        self.assertNotIn('let ghost old_i', changed)
        self.assertIn('assert(i <= n);', changed)
        self.assertIn('i += 1;', changed)
        self.assertIn('let mut i = 0;', changed)

    def test_mixed_raw_and_owned_updates_can_be_applied_again_next_round(self):
        owned = apply_annotations(self.source, {'reason': 'fixture', 'annotations': [
            {'site': 'solve.loop1.entry', 'kind': 'proof', 'text': 'assert(i <= n);'},
        ]}, ['solve'])
        changed = apply_proof_updates(owned, [
            {'site': 'solve.existingProof2', 'kind': 'proof', 'text': ''},
            {'site': 'solve.loop1.entry', 'kind': 'proof', 'text': 'assert(i <= n + 1);'},
            {'site': 'solve.entry', 'kind': 'proof', 'text': 'assert(n >= 0);'},
        ], ['solve'])
        sites, _annotations = proof_context(changed, ['solve'])
        self.assertIn('solve.loop1.entry', {site['id'] for site in sites})
        again = apply_proof_updates(changed, [
            {'site': 'solve.loop1.entry', 'kind': 'proof', 'text': 'assert(i <= n + 2);'},
        ], ['solve'])
        self.assertIn('assert(i <= n + 2);', again)
        self.assertIn('assert(n >= 0);', again)
        self.assertIn('i += 1;', again)
        self.assertEqual(len(current_annotations(again)), 2)

    def test_bad_proof_payload_cannot_assign_or_change_control_flow(self):
        for text in ('i += 2;', 'return 0;', 'proof { i = 7; }', '} i += 3; {'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                apply_proof_updates(self.source, [{'site': 'solve.existingProof1',
                                                   'kind': 'proof', 'text': text}], ['solve'])

    def test_rust_assert_macro_is_kept_outside_editable_proof_ranges(self):
        source = 'fn solve(x: u32) -> u32 { assert!(x < 10); x + 1 }'
        sites, annotations = proof_context(source, ['solve'])
        self.assertEqual(annotations, [])
        changed = apply_proof_updates(source, [{'site': 'solve.entry', 'kind': 'proof',
                                                'text': 'assert(x >= 0);'}], ['solve'])
        self.assertIn('assert!(x < 10); x + 1', changed)

    def test_output_trace_proof_block_is_protected_from_ex1_edits(self):
        source = (
            'fn _carina_core(x: usize) -> (result: Ghost<Seq<u8>>) {\n'
            '    let ghost mut _carina_output_trace: Seq<u8> = Seq::empty();\n'
            '    let _carina_output_unit: () = {\n'
            '        proof { assert(x >= 0); }\n'
            '        {\n'
            '            let _carina_output_arg_0_0 = (x);\n'
            '            proof {\n'
            '                _carina_output_trace = _carina_output_trace + _carina_output::render(_carina_output_arg_0_0) + seq![10u8];\n'
            '            }\n'
            '        };\n'
            '    };\n'
            '    Ghost(_carina_output_trace)\n'
            '}\n'
        )
        sites, annotations = proof_context(source, ['_carina_core'])
        self.assertEqual([item['site'] for item in annotations], ['_carina_core.existingProof1'])
        self.assertNotIn('_carina_output_trace', annotations[0]['text'])
        self.assertFalse(any('_carina_output_trace' in site['context'] and 'existingProof' in site['id'] for site in sites))
        changed = apply_proof_updates(source, [
            {'site': '_carina_core.existingProof1', 'kind': 'proof', 'text': ''},
        ], ['_carina_core'])
        self.assertNotIn('assert(x >= 0);', changed)
        self.assertIn('_carina_output_trace = _carina_output_trace + _carina_output::render(_carina_output_arg_0_0) + seq![10u8];', changed)

    def test_lifted_return_gets_a_proof_site_without_renumbering_outer_sites(self):
        source = '''fn solve(n: i64) -> Ghost<Seq<u8>> {
    let ghost mut _carina_output_trace: Seq<u8> = Seq::empty();
    let _carina_output_unit: () = {
        for i in 1..n {
            if i == 1 {
                let _carina_output_stmt_0: () = {
                    proof { _carina_output_trace = _carina_output_trace + seq![49u8, 10u8]; }
                };
                return Ghost(_carina_output_trace);
            }
        }
    };
    Ghost(_carina_output_trace)
}
'''
        sites, annotations = proof_context(source, ['solve'])
        self.assertEqual(annotations, [])
        by_id = {site['id']: site for site in sites}
        self.assertEqual(by_id['solve.stmt3']['context'], 'Ghost(_carina_output_trace)')
        return_context = 'return Ghost(_carina_output_trace);'
        return_site = next(site for site in sites if site['context'] == return_context)
        self.assertEqual(return_site['kind'], 'proof')
        changed = apply_proof_updates(source, [
            {'site': return_site['id'], 'kind': 'proof', 'text': 'assert(i == 1);'},
        ], ['solve'])
        self.assertIn('assert(i == 1);\n/* carina-ps3-end */\n' + return_context, changed)
        self.assertEqual(strip_annotations(changed), source)

    def test_owned_marker_keeps_physical_location_after_math_or_contract_change(self):
        source = 'fn solve(x: u32) -> u32 requires x < 10, { x + 1 }'
        owned = apply_annotations(source, {'reason': 'fixture', 'annotations': [
            {'site': 'solve.entry', 'kind': 'proof', 'text': 'assert(x < 10);'},
        ]}, ['solve'])
        plain = strip_annotations(owned).replace('x < 10,', 'x < 20,')
        restored = restore_owned_proofs(owned, plain)
        self.assertEqual(strip_annotations(restored), plain)
        self.assertEqual(current_annotations(restored), current_annotations(owned))
        self.assertIn('x + 1', restored)

    def test_existing_quantified_invariant_can_be_seen_and_deleted(self):
        source = self.source.replace('invariant i <= n,',
                                     'invariant forall|j: int| { j >= 0 ==> j + 1 > 0 },')
        _sites, annotations = proof_context(source, ['solve'])
        self.assertTrue(any('forall' in item['text'] for item in annotations))
        changed = apply_proof_updates(source, [{'site': 'solve.existingInvariant1',
                                                'kind': 'invariant', 'text': ''}], ['solve'])
        self.assertNotIn('forall', changed)
        self.assertIn('i += 1;', changed)

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_actual_verus_proves_the_same_implementation_after_repairing_a_raw_assertion(self):
        source = '''use vstd::prelude::*;
verus! {
fn solve(x: u32) -> (result: u32)
 requires x <= 10,
 ensures result == x + 1,
{
 assert(x > 20);
 x + 1
}
}
'''
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            before, after = root / 'before', root / 'after'
            before.mkdir()
            after.mkdir()
            first = before / 'verification.rs'
            first.write_text(source, encoding='utf-8')
            verifier = RustVerifier(timeout=60, crate_type='lib')
            initial = verifier.verify(first, before)
            self.assertEqual(initial['status'], 'unproved', initial)
            changed = apply_proof_updates(source, [{'site': 'solve.existingProof1',
                                                    'kind': 'proof', 'text': 'assert(x <= 10);'}], ['solve'])
            self.assertEqual(changed.replace('assert(x <= 10);', 'assert(x > 20);'), source)
            second = after / 'verification.rs'
            second.write_text(changed, encoding='utf-8')
            result = verifier.verify(second, after)
            self.assertEqual(result['status'], 'proved', result)


if __name__ == '__main__':
    unittest.main()
