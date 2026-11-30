"""Reachability pruning keeps executable and proof roots, including dead cycles."""
import unittest

from Carina_B.carina_b.inventory import SourceError
from Carina_B.carina_b.spec_prune import prune_specifications
from Carina_B.carina_b.spec_sync import _body


def unit(definitions, contract='ensures result == _carina_spec_solve::answer(x as int),',
         body='x', extra=''):
    return ('use vstd::prelude::*;\nverus! {\n'
            'fn solve(x: i32) -> (result: i32)\n' + contract + '\n{\n' + body + '\n}\n'
            'mod _carina_spec_solve {\nuse super::*;\n' + definitions + '\n}\n' + extra + '\n}\n')


def names(info):
    return set(info['removed'])


class SpecPruneTests(unittest.TestCase):
    def test_contract_root_retains_transitive_math_dependencies(self):
        source = unit('''pub open spec fn answer(x: int) -> int { step(x) }
pub open spec fn step(x: int) -> int { x + 1 }
pub open spec fn unused(x: int) -> int { x - 1 }''')
        cleaned, info = prune_specifications(source)
        self.assertEqual(info['status'], 'pruned')
        self.assertEqual(names(info), {'_carina_spec_solve::unused'})
        self.assertIn('spec fn answer(', cleaned)
        self.assertIn('spec fn step(', cleaned)
        self.assertNotIn('spec fn unused(', cleaned)
        again, repeated = prune_specifications(cleaned)
        self.assertEqual(again, cleaned)
        self.assertEqual(repeated['status'], 'unchanged')
        self.assertEqual(names(repeated), set())

    def test_self_and_mutually_recursive_dead_islands_are_removed(self):
        source = unit('''pub open spec fn answer(x: int) -> int { x }
pub open spec fn alone(x: nat) -> nat
    decreases x
{ if x == 0 { 0 } else { alone(x - 1) } }
pub open spec fn left(x: nat) -> nat
    decreases x
{ if x == 0 { 0 } else { right(x - 1) } }
pub open spec fn right(x: nat) -> nat
    decreases x
{ if x == 0 { 0 } else { left(x - 1) } }''')
        cleaned, info = prune_specifications(source)
        self.assertEqual(names(info), {
            '_carina_spec_solve::alone', '_carina_spec_solve::left',
            '_carina_spec_solve::right'})
        self.assertIn('spec fn answer(', cleaned)
        for dead in ('alone', 'left', 'right'):
            self.assertNotIn('spec fn ' + dead + '(', cleaned)

    def test_unreachable_output_chain_does_not_keep_itself_alive(self):
        source = unit('''pub open spec fn answer(x: int) -> int { x }
pub open spec fn decimal_digits(n: nat) -> Seq<u8>
    decreases n
{ if n < 10 { seq![(n + 48) as u8] } else { decimal_digits(n / 10) } }
pub open spec fn output_bytes(x: int) -> Seq<u8> { decimal_digits(answer(x) as nat) }
pub open spec fn correct_output(x: int, out: Seq<u8>) -> bool { out == output_bytes(x) }''')
        cleaned, info = prune_specifications(source)
        self.assertEqual(names(info), {
            '_carina_spec_solve::decimal_digits', '_carina_spec_solve::output_bytes',
            '_carina_spec_solve::correct_output'})
        self.assertIn('spec fn answer(', cleaned)

    def test_proof_assert_reveal_and_loop_invariants_are_live_roots(self):
        body = '''proof {
    reveal(_carina_spec_solve::opaque_bound);
    assert(_carina_spec_solve::asserted(x as int));
}
let mut i = 0;
while i < x
    invariant _carina_spec_solve::loop_ok(i as int),
{ i += 1; }
i'''
        source = unit('''pub open spec fn answer(x: int) -> int { x }
pub closed spec fn opaque_bound(x: int) -> bool { x >= 0 }
pub open spec fn asserted(x: int) -> bool { x == x }
pub open spec fn loop_ok(x: int) -> bool { x >= 0 }
pub open spec fn unused(x: int) -> int { x }''', body=body)
        cleaned, info = prune_specifications(source)
        self.assertEqual(names(info), {'_carina_spec_solve::unused'})
        self.assertIn(body, cleaned)
        for live in ('opaque_bound', 'asserted', 'loop_ok'):
            self.assertIn('spec fn ' + live + '(', cleaned)

    def test_reference_from_proof_function_is_live_even_if_proof_is_not_called(self):
        source = unit('''pub open spec fn answer(x: int) -> int { x }
pub open spec fn fact(x: int) -> bool { x == x }
proof fn lemma(x: int)
    ensures fact(x),
{ assert(fact(x)); }
pub open spec fn unused(x: int) -> int { x }''')
        cleaned, info = prune_specifications(source)
        self.assertEqual(names(info), {'_carina_spec_solve::unused'})
        self.assertIn('proof fn lemma(', cleaned)
        self.assertIn('spec fn fact(', cleaned)

    def test_comments_and_strings_are_not_live_references(self):
        body = '''// _carina_spec_solve::unused(x)
/* nested /* unused */ unused */
let text = "unused _carina_spec_solve::unused(x)";
let raw = r###"unused"###;
x'''
        source = unit('''pub open spec fn answer(x: int) -> int { x }
pub open spec fn unused(x: int) -> int { x + 42 }''', body=body)
        cleaned, info = prune_specifications(source)
        self.assertEqual(names(info), {'_carina_spec_solve::unused'})
        self.assertIn(body, cleaned)

    def test_only_owned_modules_are_pruned_and_implementation_bytes_are_preserved(self):
        body = '''    let selected = x;
    // Keep this user formatting and expression exactly.
    selected'''
        unrelated = '''mod ordinary_helpers {
    pub open spec fn unrelated(x: int) -> int { x - 99 }
}'''
        source = unit('''pub open spec fn answer(x: int) -> int { x }
pub open spec fn unused(x: int) -> int { x + 42 }''', body=body, extra=unrelated)
        cleaned, info = prune_specifications(source)
        self.assertEqual(names(info), {'_carina_spec_solve::unused'})
        self.assertEqual(cleaned[:cleaned.index('mod _carina_spec_solve')],
                         source[:source.index('mod _carina_spec_solve')])
        self.assertIn(unrelated, cleaned)

    def test_braced_contract_expression_is_a_root_and_not_a_definition_body(self):
        contract = '''ensures forall|i: int| {
    i >= 0 ==> _carina_spec_solve::bound(i)
},'''
        source = unit('''pub open spec fn bound(i: int) -> bool { i + 1 > i }
pub open spec fn unused(i: int) -> int { i }''', contract=contract)
        cleaned, info = prune_specifications(source)
        self.assertEqual(names(info), {'_carina_spec_solve::unused'})
        self.assertIn(contract, cleaned)

    def test_cross_module_reference_keeps_its_target(self):
        extra = '''mod _carina_spec_helper {
use super::*;
pub open spec fn remote(x: int) -> int { x }
pub open spec fn orphan(x: int) -> int { x - 1 }
}'''
        source = unit('''pub open spec fn answer(x: int) -> int {
    crate::_carina_spec_helper::remote(x)
}''', extra=extra)
        cleaned, info = prune_specifications(source)
        self.assertEqual(names(info), {'_carina_spec_helper::orphan'})
        self.assertIn('spec fn remote(', cleaned)
        self.assertIn('spec fn answer(', cleaned)

    def test_malformed_source_is_preserved(self):
        source = unit('pub open spec fn answer(x: int) -> int { x }')[:-2]
        cleaned, info = prune_specifications(source)
        self.assertEqual(cleaned, source)
        self.assertEqual(info['status'], 'unavailable')
        self.assertEqual(names(info), set())

    def test_no_generated_mathematical_module_is_unchanged(self):
        source = 'fn solve(x: i32) -> i32 { x + 1 }\n'
        cleaned, info = prune_specifications(source)
        self.assertEqual(cleaned, source)
        self.assertEqual(info['status'], 'unchanged')
        self.assertEqual(names(info), set())

    def test_unknown_expansion_or_global_directive_preserves_all_definitions(self):
        definitions = '''pub open spec fn answer(x: int) -> int { x }
pub open spec fn unused(x: int) -> int { x + 1 }'''
        variants = (
            unit(definitions, body='hidden_expansion!(x); x'),
            unit(definitions, extra='#[custom_attribute]\nproof fn custom() {}'),
            unit(definitions, extra='broadcast use some_global_lemma;'),
        )
        for source in variants:
            with self.subTest(source=source):
                cleaned, info = prune_specifications(source)
                self.assertEqual(cleaned, source)
                self.assertEqual(info['status'], 'unavailable')
                self.assertEqual(names(info), set())
                self.assertTrue(info.get('reason'))

    def test_known_quantifier_trigger_attribute_keeps_analysis_available(self):
        source = unit('''pub open spec fn answer(x: int) -> int { x }
pub open spec fn bound(x: int) -> bool { x == x }
pub open spec fn unused(x: int) -> int { x }''',
                      body='proof { assert(forall|i: int| #[trigger] _carina_spec_solve::bound(i)); }\nx')
        cleaned, info = prune_specifications(source)
        self.assertEqual(info['status'], 'pruned')
        self.assertEqual(names(info), {'_carina_spec_solve::unused'})
        self.assertIn('spec fn bound(', cleaned)
        self.assertIn('#[trigger]', cleaned)

    def test_raw_identifiers_are_retained_by_reference(self):
        source = unit('''pub open spec fn answer(x: int) -> int { r#type(x) }
pub open spec fn r#type(x: int) -> int { x }
pub open spec fn unused(x: int) -> int { x }''')
        cleaned, info = prune_specifications(source)
        self.assertEqual(names(info), {'_carina_spec_solve::unused'})
        self.assertIn('spec fn r#type(', cleaned)

    def test_duplicate_generated_module_name_is_preserved_as_ambiguous(self):
        source = unit('pub open spec fn answer(x: int) -> int { x }',
                      extra='mod _carina_spec_solve { pub open spec fn other() -> int { 1 } }')
        cleaned, info = prune_specifications(source)
        self.assertEqual(cleaned, source)
        self.assertEqual(info['status'], 'unavailable')
        self.assertEqual(names(info), set())

    def test_conditional_attributes_preserve_all_definitions(self):
        definitions = '''pub open spec fn answer(x: int) -> int { x }
pub open spec fn unused(x: int) -> int { x + 1 }'''
        for attribute in ('#[cfg(any())]', '#[cfg_attr(feature = "custom", custom_attribute)]'):
            source = unit(definitions, extra=attribute + '\nproof fn conditional() {}')
            with self.subTest(attribute=attribute):
                cleaned, info = prune_specifications(source)
                self.assertEqual(cleaned, source)
                self.assertEqual(info['status'], 'unavailable')
                self.assertEqual(names(info), set())

    def test_public_generated_module_exports_preserve_all_definitions(self):
        definitions = '''pub open spec fn answer(x: int) -> int { x }
pub open spec fn unused(x: int) -> int { x + 1 }'''
        exports = (
            'pub use _carina_spec_solve::*;',
            'pub use _carina_spec_solve::{*};',
            'pub use _carina_spec_solve as public_spec;',
            'pub(crate) use _carina_spec_solve::*;',
        )
        sources = [unit(definitions, extra=export) for export in exports]
        sources.append(unit(definitions).replace('mod _carina_spec_solve', 'pub mod _carina_spec_solve'))
        for source in sources:
            with self.subTest(source=source):
                cleaned, info = prune_specifications(source)
                self.assertEqual(cleaned, source)
                self.assertEqual(info['status'], 'unavailable')
                self.assertEqual(names(info), set())

    def test_hidden_verifier_associations_preserve_all_definitions(self):
        definitions = '''pub open spec fn answer(x: int) -> int { x }
pub open spec fn unused(x: int) -> int { x + 1 }'''
        for attribute in ('when_used_as_spec(answer)', 'export_as_global_forall', 'broadcast_forall'):
            source = unit(definitions, extra='#[verifier::' + attribute + ']\nproof fn automatic() {}')
            with self.subTest(attribute=attribute):
                cleaned, info = prune_specifications(source)
                self.assertEqual(cleaned, source)
                self.assertEqual(info['status'], 'unavailable')
                self.assertEqual(names(info), set())

    def test_module_inner_attribute_survives_removing_its_first_function(self):
        source = unit('''pub open spec fn unused(x: int) -> int { x + 1 }
pub open spec fn answer(x: int) -> int { x }''').replace(
            'mod _carina_spec_solve {\nuse super::*;\n',
            'mod _carina_spec_solve {\n#![allow(dead_code)]\n')
        cleaned, info = prune_specifications(source)
        self.assertEqual(info['status'], 'pruned')
        self.assertEqual(names(info), {'_carina_spec_solve::unused'})
        self.assertIn('mod _carina_spec_solve {\n#![allow(dead_code)]', cleaned)
        self.assertIn('spec fn answer(', cleaned)

    def test_nested_generated_modules_are_preserved_as_ambiguous(self):
        source = unit('''pub open spec fn answer(x: int) -> int { x }
mod _carina_spec_inner {
    pub open spec fn unused(x: int) -> int { x + 1 }
}''')
        cleaned, info = prune_specifications(source)
        self.assertEqual(cleaned, source)
        self.assertEqual(info['status'], 'unavailable')
        self.assertEqual(names(info), set())

    def test_duplicate_raw_and_plain_identifiers_are_preserved_as_ambiguous(self):
        source = unit('''pub open spec fn answer(x: int) -> int { x }
pub open spec fn duplicate(x: int) -> int { x + 1 }
pub open spec fn r#duplicate(x: int) -> int { x - 1 }''')
        cleaned, info = prune_specifications(source)
        self.assertEqual(cleaned, source)
        self.assertEqual(info['status'], 'unavailable')
        self.assertEqual(names(info), set())

    def test_dead_bodyless_declaration_and_its_wrapper_are_removed_together(self):
        source = unit('''pub open spec fn answer(x: int) -> int { x }
pub open spec fn is_decimal_with_newline(n: int, out: Seq<u8>) -> bool;
pub open spec fn output_spec(x: int, out: Seq<u8>) -> bool {
    is_decimal_with_newline(answer(x), out)
}''')
        cleaned, info = prune_specifications(source)
        self.assertEqual(info['status'], 'pruned')
        self.assertEqual(names(info), {
            '_carina_spec_solve::is_decimal_with_newline',
            '_carina_spec_solve::output_spec'})
        self.assertIn('spec fn answer(', cleaned)
        self.assertNotIn('spec fn is_decimal_with_newline(', cleaned)
        self.assertNotIn('spec fn output_spec(', cleaned)

    def test_bodyless_declaration_reachable_from_contract_or_helper_is_retained(self):
        declaration = 'pub open spec fn abstract_value(x: int) -> int;'
        variants = (
            unit(declaration + '\npub open spec fn unused(x: int) -> int { x }',
                 contract='ensures result as int == _carina_spec_solve::abstract_value(x as int),'),
            unit(declaration + '''
pub open spec fn answer(x: int) -> int { abstract_value(x) }
pub open spec fn unused(x: int) -> int { x }'''),
        )
        for source in variants:
            with self.subTest(source=source):
                cleaned, info = prune_specifications(source)
                self.assertEqual(info['status'], 'pruned')
                self.assertEqual(names(info), {'_carina_spec_solve::unused'})
                self.assertIn(declaration, cleaned)

    def test_declarations_and_definitions_in_mixed_order_have_separate_boundaries(self):
        source = unit('''pub open spec fn dead_before(x: int) -> int;
pub open spec fn answer(x: int) -> int { live_after(x) }
pub open spec fn live_after(x: int) -> int;
pub open spec fn dead_after(x: int) -> int { x + 1 }''')
        cleaned, info = prune_specifications(source)
        self.assertEqual(info['status'], 'pruned')
        self.assertEqual(names(info), {
            '_carina_spec_solve::dead_before', '_carina_spec_solve::dead_after'})
        self.assertIn('pub open spec fn answer(x: int) -> int { live_after(x) }', cleaned)
        self.assertIn('pub open spec fn live_after(x: int) -> int;', cleaned)

    def test_braced_recommends_on_bodyless_declaration_preserves_its_dependencies(self):
        declaration = '''pub open spec fn abstract_value(x: int) -> int
    recommends forall|i: int| { i >= x ==> guard(i) };
'''
        source = unit(declaration + '''pub open spec fn guard(i: int) -> bool { i >= 0 }
pub open spec fn unused(x: int) -> int { x }''',
                      contract='ensures result as int == _carina_spec_solve::abstract_value(x as int),')
        cleaned, info = prune_specifications(source)
        self.assertEqual(info['status'], 'pruned')
        self.assertEqual(names(info), {'_carina_spec_solve::unused'})
        self.assertIn(declaration.rstrip(), cleaned)
        self.assertIn('spec fn guard(', cleaned)

    def test_semicolons_inside_real_spec_body_do_not_end_the_item(self):
        answer = '''pub open spec fn answer(x: int) -> int {
    let pair = [x; 2];
    let selected = pair[0];
    selected
}'''
        source = unit(answer + '\npub open spec fn unused(x: int) -> int;')
        cleaned, info = prune_specifications(source)
        self.assertEqual(info['status'], 'pruned')
        self.assertEqual(names(info), {'_carina_spec_solve::unused'})
        self.assertIn(answer, cleaned)

    def test_bodyless_declaration_missing_terminator_is_preserved_as_malformed(self):
        variants = (
            'pub open spec fn incomplete(x: int) -> bool',
            '''pub open spec fn incomplete(x: int) -> bool
pub open spec fn answer(x: int) -> int { x }''',
        )
        for definitions in variants:
            source = unit(definitions)
            with self.subTest(source=source):
                cleaned, info = prune_specifications(source)
                self.assertEqual(info['status'], 'unavailable')
                self.assertEqual(cleaned, source)
                self.assertEqual(names(info), set())

    def test_execution_body_scanner_requires_explicit_declaration_opt_in(self):
        tail = ' -> bool;'
        with self.assertRaises(SourceError):
            _body(tail, 0, 'abstract_predicate')
        self.assertEqual(_body(tail, 0, 'abstract_predicate', allow_declaration=True),
                         (None, tail.index(';')))


if __name__ == '__main__':
    unittest.main()
