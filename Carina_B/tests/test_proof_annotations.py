"""Local PS3 source composition, including actual Verus loop proof fixtures."""
import tempfile
import unittest
from pathlib import Path

from Carina_B.carina_b.inventory import SourceError
from Carina_B.carina_b.proof_annotations import (
    apply_annotations, current_annotations, discover_sites, strip_annotations,
    validate_annotations,
)
from Carina_B.carina_b.verifier import RustVerifier, compose_verus, discover_verus


class ProofAnnotationTests(unittest.TestCase):
    code = ('fn solve(n: u32) -> u32 {\n'
            '    let mut i = 0u32;\n'
            '    while i < n { i = i + 1; }\n'
            '    i\n}\n')

    def source(self):
        return compose_verus(self.code, {'functions': [{
            'name': 'solve', 'spec': '',
            'contract': 'requires n <= 10,\nensures result == n,',
        }]})

    @staticmethod
    def patch(site='solve.loop1', kind='invariant', text='invariant i <= n, n <= 10,'):
        return {'reason': 'Supply the induction information for the fixed loop.',
                'annotations': [{'site': site, 'kind': kind, 'text': text}]}

    def test_public_sites_have_local_boundaries_and_no_internal_offsets(self):
        source = self.source()
        sites = discover_sites(source, ['solve'])
        by_id = {site['id']: site for site in sites}
        self.assertEqual(by_id['solve.entry']['kind'], 'proof')
        self.assertEqual(by_id['solve.loop1']['kind'], 'invariant')
        self.assertEqual(by_id['solve.loop1.entry']['kind'], 'proof')
        for site in sites:
            self.assertEqual(set(site), {'id', 'function', 'kind', 'line', 'context'})
            self.assertEqual(site['function'], 'solve')
            self.assertGreater(site['line'], 0)

    def test_upsert_preserves_unspecified_annotations_and_supports_deletion(self):
        source = self.source()
        first = apply_annotations(source, self.patch(), ['solve'])
        second = apply_annotations(first, self.patch('solve.entry', 'proof', 'assert(n <= 10);'), ['solve'])
        self.assertEqual(len(current_annotations(second)), 2)
        third = apply_annotations(second, self.patch(text='invariant 0 <= i <= n, n <= 10,'), ['solve'])
        self.assertEqual(len(current_annotations(third)), 2)
        self.assertNotIn('invariant i <= n, n <= 10,', third)
        fourth = apply_annotations(third, self.patch('solve.entry', 'proof', ''), ['solve'])
        self.assertEqual(len(current_annotations(fourth)), 1)
        self.assertEqual(strip_annotations(fourth), source)
        empty = apply_annotations(fourth, self.patch(text=''), ['solve'])
        self.assertEqual(empty, source)

    def test_insertion_preserves_manual_changes_and_crlf_byte_for_byte(self):
        source = self.source().replace('i = i + 1;', 'i = i + 2; // user experiment\n')
        source = ('// 手工备注\n' + source).replace('\n', '\r\n')
        annotated = apply_annotations(source, self.patch(), ['solve'])
        self.assertIn('i = i + 2; // user experiment', annotated)
        self.assertEqual(strip_annotations(annotated).encode(), source.encode())

    def test_nested_for_while_loop_and_break_on_one_line(self):
        source = ('verus! { fn solve(n: u32) { '
                  'for i in 0..n { while i < n { loop { break; } break; } } } }')
        sites = discover_sites(source, ['solve'])
        loops = [site for site in sites if site['kind'] == 'invariant']
        self.assertEqual([site['id'] for site in loops], ['solve.loop1', 'solve.loop2', 'solve.loop3'])
        decision = {'reason': 'Loop proof fixture.', 'annotations': [
            {'site': site['id'], 'kind': 'invariant', 'text': 'invariant n <= 10,'}
            for site in loops]}
        annotated = apply_annotations(source, decision, ['solve'])
        self.assertEqual(strip_annotations(annotated), source)
        self.assertEqual(len(current_annotations(annotated)), 3)

    def test_unary_expression_after_loop_is_separate_from_the_loop_header(self):
        headers = ('for x in 1..1001', 'for (i, x) in xs.iter().enumerate()',
                   'while i < n', 'while values[i] < n', 'loop',
                   'for x in { items() }', 'while { ready() }')
        for header in headers:
            for separator in (' ', '\n', '\r\n// retained comment\r\n'):
                for tail in ('-1', '!flag', '*ptr', '&value'):
                    with self.subTest(header=header, separator=separator, tail=tail):
                        body = '{ break; }'
                        source = ('verus! { fn solve() { ' + header + ' ' + body
                                  + separator + tail + ' } }')
                        sites = discover_sites(source, ['solve'])
                        loop = next(site for site in sites if site['kind'] == 'invariant')
                        self.assertEqual(loop['context'], header)
                        annotated = apply_annotations(source, self.patch(text='invariant true,'), ['solve'])
                        self.assertIn('/* carina-ps3-end */\n' + body + separator + tail, annotated)
                        self.assertEqual(strip_annotations(annotated), source)

    def test_negative_tail_with_early_return_and_nested_loops(self):
        source = ('verus! { fn solve(a: usize, b: usize) -> (result: i32) {\n'
                  '    for x in 1..1001 {\n'
                  '        let aa = (x * 8) / 100;\n'
                  '        let bb = x / 10;\n'
                  '        if aa == a && bb == b { return x as i32; }\n'
                  '    }\n'
                  '    -1\n'
                  '} }')
        loop = next(site for site in discover_sites(source, ['solve']) if site['kind'] == 'invariant')
        self.assertEqual(loop['context'], 'for x in 1..1001')
        annotated = apply_annotations(source, self.patch(text='invariant true,'), ['solve'])
        self.assertEqual(strip_annotations(annotated), source)
        nested = 'verus! { fn solve(n: usize) { for x in 0..n { while x < n { break; } -1; } -1 } }'
        self.assertEqual([site['context'] for site in discover_sites(nested, ['solve'])
                          if site['kind'] == 'invariant'], ['for x in 0..n', 'while x < n'])

    def test_comments_literals_and_macro_token_trees_are_not_loop_sites(self):
        source = ('verus! { fn solve(n: u32) { '
                  '// while fake { }\n'
                  'let text = r#"for fake in () { loop {} }"#; '
                  'some_macro! { while false { loop {} } } '
                  'while n > 0 { break; } } }')
        sites = discover_sites(source, ['solve'])
        self.assertEqual([site['id'] for site in sites if site['kind'] == 'invariant'], ['solve.loop1'])

    def test_braced_quantifier_in_function_contract_is_not_implementation(self):
        source = ('verus! { fn solve(n: u32) -> (r: u32)\n'
                  'requires forall|k: int| { k == k },\n'
                  'ensures { r == n },\n'
                  '{ let mut i = 0; while i < n { i += 1; } i }\n'
                  'mod helper { spec fn condition(x: int) -> bool { x == x } } }')
        sites = discover_sites(source, ['solve'])
        self.assertEqual(len([site for site in sites if site['kind'] == 'invariant']), 1)
        annotated = apply_annotations(source, self.patch('solve.entry', 'proof', 'assert(n == n);'), ['solve'])
        self.assertIn('{\n/* carina-ps3-begin:solve.entry:proof */', annotated)
        self.assertIn('requires forall|k: int| { k == k },', annotated)
        self.assertEqual(strip_annotations(annotated), source)

    def test_site_ids_survive_contract_and_attribute_reformatting(self):
        source = self.source()
        patched = apply_annotations(source, self.patch(), ['solve'])
        reformatted = strip_annotations(patched).replace('requires n <= 10,', 'requires\n    n <= 10,')
        reformatted = reformatted.replace('fn solve', '#[verifier::spinoff_prover]\nfn solve')
        replayed = apply_annotations(reformatted,
                                     {'reason': 'Reapply after contract composition.',
                                      'annotations': current_annotations(patched)}, ['solve'])
        self.assertEqual(current_annotations(replayed), current_annotations(patched))
        self.assertEqual(strip_annotations(replayed), reformatted)

    def test_general_statement_boundaries_cover_assignments_calls_branches_and_tail_expressions(self):
        source = (
            'verus! {\n'
            'fn solve(l: i64) -> (result: i64)\n'
            'requires 1 <= l <= 1000,\n'
            '{\n'
            '    let mut a = l / 3;\n'
            '    a += 1;\n'
            '    if a > 0 { a = a - 1; }\n'
            '    match a { 0 => {}, _ => {} }\n'
            '    a * a * a\n'
            '}\n'
            '}\n'
        )
        sites = discover_sites(source, ['solve'])
        stmt_contexts = [site['context'] for site in sites if '.stmt' in site['id']]
        self.assertEqual(stmt_contexts, [
            'let mut a = l / 3;',
            'a += 1;',
            'if a > 0 { a = a - 1; }',
            'a = a - 1;',
            'match a { 0 => {}, _ => {} }',
            'a * a * a',
        ])
        tail_site = next(site for site in sites if site['context'] == 'a * a * a')
        annotated = apply_annotations(
            source,
            self.patch(tail_site['id'], 'proof', 'assert(0 <= a && a <= 333);'),
            ['solve'],
        )
        self.assertIn('a * a * a', annotated.split('/* carina-ps3-end */\n', 1)[1])
        self.assertEqual(strip_annotations(annotated), source)

    def test_only_registered_locations_and_matching_kinds_are_accepted(self):
        source = self.source()
        for decision in (self.patch('solve.arbitrary'), self.patch(kind='proof'),
                         {'reason': 'Duplicate.', 'annotations': self.patch()['annotations'] * 2},
                         {'reason': 'Replacement source.', 'annotations': [], 'source': 'fn solve() {}'}):
            with self.subTest(decision=decision), self.assertRaises(ValueError):
                apply_annotations(source, decision, ['solve'])

    def test_fragments_cannot_escape_or_modify_runtime_behavior(self):
        texts = [
            ('invariant', 'invariant true, } fn replacement() {} {'),
            ('invariant', 'invariant true, /*'),
            ('invariant', 'invariant true,\nrequires false,'),
            ('invariant', 'invariant true, { helper(); }'),
            ('proof', 'assert(true); i = 0;'),
            ('proof', 'proof { i += 1; }'),
            ('proof', 'proof { return; }'),
            ('proof', 'proof { break; }'),
            ('proof', 'proof { assume(false); }'),
            ('proof', 'proof { admit(); }'),
            ('proof', '#[verifier::external_body] proof {}'),
            ('proof', 'assert(true); // carina-ps3-end'),
            ('proof', 'assert({ i = 0; true });'),
            ('proof', 'proof { evil_macro!(); }'),
            ('invariant', 'invariant arbitrary_macro![i],'),
            ('proof', 'proof { other::arbitrary_macro! { } }'),
            ('proof', 'proof { macro_rules! replacement { () => {} } }'),
        ]
        for kind, text in texts:
            site = 'solve.loop1' if kind == 'invariant' else 'solve.entry'
            with self.subTest(text=text), self.assertRaises(ValueError):
                apply_annotations(self.source(), self.patch(site, kind, text), ['solve'])

    def test_unary_negation_after_clause_and_control_flow_keywords(self):
        source = self.source()
        for site, kind, text in (
            ('solve.loop1', 'invariant', 'invariant\n    !first(i) ==> !second(i),'),
            ('solve.loop1', 'invariant', 'invariant !(i > n),'),
            ('solve.entry', 'proof', 'proof { if !(n > 10) { assert(n <= 10); } }'),
        ):
            with self.subTest(text=text):
                patched = apply_annotations(source, self.patch(site, kind, text), ['solve'])
                self.assertIn(text, patched)
                self.assertEqual(strip_annotations(patched), source)

    def test_proof_blocks_and_assert_by_fragments(self):
        for text in ('assert(n <= 10);', 'proof { assert(n <= 10); }',
                     'proof { let k = n as int; assert(k <= 10); }',
                     'assert(n <= 10) by { assert(n <= 10); }',
                     'assert(n * n <= 100) by(nonlinear_arith);'):
            with self.subTest(text=text):
                source = self.source()
                result = apply_annotations(source, self.patch('solve.entry', 'proof', text), ['solve'])
                self.assertEqual(strip_annotations(result), source)

    def test_compound_loop_headers_are_located_or_explicitly_rejected(self):
        for header in ('while (Point { x: n }).x > 0',
                       'while Point { x: n }.x > 0',
                       'while if n > 0 { true } else { false }'):
            source = 'verus! { fn solve(n: u32) { ' + header + ' { break; } } }'
            sites = discover_sites(source, ['solve'])
            loop_site = next(site for site in sites if site['kind'] == 'invariant')
            self.assertIn(header, loop_site['context'])
            annotated = apply_annotations(source, self.patch(text='invariant true,'), ['solve'])
            self.assertEqual(strip_annotations(annotated), source)
            self.assertIn('/* carina-ps3-end */\n{ break; }', annotated)
        for header in ('while { n > 0 } && n < 10',
                       'while n > { limit } && flag',
                       'while if flag { true } && flag',
                       'while match n { _ => true } && flag',
                       'while unsafe { ready() } && flag',
                       'for x in { items() } + rest',
                       'while Point { x: n } == other',
                       'while Point { x: n } - other',
                       'while n < Point { x: n } - other',
                       'for x in Range { start: 0, end: n } + extra',
                       'for x in Range { start: 0, end: n } - extra'):
            ambiguous = 'verus! { fn solve(n: u32) { ' + header + ' { break; } } }'
            with self.subTest(header=header), self.assertRaises(SourceError):
                discover_sites(ambiguous, ['solve'])

    def test_marker_corruption_and_missing_source_definition_are_explicit(self):
        bad = '\n/* carina-ps3-begin:solve.entry:proof */\nassert(true);'
        for operation in (strip_annotations, current_annotations):
            with self.subTest(operation=operation), self.assertRaises(SourceError):
                operation(self.source() + bad)
        with self.assertRaises(SourceError):
            discover_sites(self.source(), ['missing'])
        with self.assertRaises(SourceError):
            discover_sites(self.source() + 'fn solve() {}', ['solve'])
        collision = ('fn solve() { let s = r#"'
                     '\n/* carina-ps3-begin:solve.entry:proof */\nassert(true);'
                     '\n/* carina-ps3-end */\n"#; }')
        with self.assertRaises(SourceError):
            strip_annotations(collision)

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_actual_verus_requires_and_checks_the_added_loop_invariant(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = self.source()
            original = root / 'original.rs'
            original.write_text(source)
            verifier = RustVerifier(timeout=60, crate_type='lib')
            first = verifier.verify(original, root / 'before')
            self.assertIn(first['status'], ('unproved', 'spec_error'), first)
            annotated = apply_annotations(source, self.patch(text='invariant i <= n, n <= 10,\ndecreases n - i,'), ['solve'])
            candidate = root / 'annotated.rs'
            candidate.write_text(annotated)
            second = verifier.verify(candidate, root / 'after')
            self.assertEqual(second['status'], 'proved', second)
            self.assertEqual(strip_annotations(candidate.read_text()), source)

    def test_while_loop_followed_by_lifted_output_block_locates_loop_head_correctly(self):
        source = (
            'fn solve(mut n: u64) {\n'
            '    let mut ans = 0;\n'
            '    while n > 0 {\n'
            '        ans += n / 10;\n'
            '        n /= 5;\n'
            '    }\n'
            '    {\n'
            '        let _tmp = ans;\n'
            '    }\n'
            '}\n'
        )
        annotated = apply_annotations(
            source,
            {'reason': 'Add loop decreases.', 'annotations': [
                {'site': 'solve.loop1', 'kind': 'invariant', 'text': 'decreases n,'}
            ]},
            ['solve'],
        )
        self.assertLess(annotated.index('decreases n,'), annotated.index('ans += n / 10;'))
        self.assertGreater(annotated.index('decreases n,'), annotated.index('while n > 0'))


if __name__ == '__main__':
    unittest.main()
