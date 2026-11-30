"""Explicit non-main proof boundaries, retaining source dependencies."""
import tempfile
import unittest
from pathlib import Path

from Carina_B.carina_b.function_scope import separate_main, validate_non_main_verification
from Carina_B.carina_b.inventory import SourceError
from Carina_B.carina_b.verifier import RustVerifier, compose_verus, discover_verus


class NonMainScopeTests(unittest.TestCase):
    def test_edited_verus_scope_rejects_actual_main_inside_macro_and_ignores_literals(self):
        for source in (
            'use vstd::prelude::*; verus! { fn solve() {} } fn main() {}',
            'use vstd::prelude::*; verus! { fn solve() {} }',
            '// verus! { fn main() {} }\nverus! { fn solve() {} } fn main() {}',
            'const TEXT: &str = r###"verus! { fn main() {} }"###;\n'
            'verus! { fn solve() {} } fn main() {}',
            'verus! { fn solve() { let text = "} fn main() {"; } } fn main() {}',
        ):
            with self.subTest(source=source):
                validate_non_main_verification(source)
        for source in ('verus! { fn solve() {} fn main() {} }',
                       'verus!(fn r#main() {});',
                       'verus! { fn solve() { let text = "}"; } fn main() {} }'):
            with self.subTest(source=source), self.assertRaisesRegex(SourceError, 'rerun agent2'):
                validate_non_main_verification(source)

    def test_main_moves_verbatim_while_other_source_positions_are_unchanged(self):
        source = ('// 中文🙂\nuse std::io;\nconst SHIFT: u64 = 1;\ntype Number = u64;\n'
                  'fn helper(x: Number) -> Number { x + SHIFT }\n'
                  '#[allow(dead_code)]\nfn main() { let _ = io::stdin(); println!("entry"); }\n'
                  'fn solve(x: Number) -> Number { helper(x) }\n')
        scope = separate_main(source)
        self.assertEqual([item['name'] for item in scope.functions], ['helper', 'solve'])
        self.assertEqual(scope.main_source,
                         '#[allow(dead_code)]\nfn main() { let _ = io::stdin(); println!("entry"); }')
        excluded = scope.manifest['excluded_functions'][0]
        self.assertEqual(source[excluded['start']:excluded['end']], scope.main_source)
        self.assertEqual(len(scope.proof_source), len(source))
        self.assertEqual(scope.proof_source.count('\n'), source.count('\n'))
        self.assertNotIn('fn main', scope.proof_source)
        for fragment in ('use std::io;', 'const SHIFT: u64 = 1;', 'type Number = u64;',
                         'fn helper(x: Number) -> Number { x + SHIFT }',
                         'fn solve(x: Number) -> Number { helper(x) }'):
            self.assertEqual(scope.proof_source.index(fragment), source.index(fragment))

    def test_scope_can_cover_a_file_without_main_but_rejects_empty_or_complex_function_layouts(self):
        source = 'fn solve(x: i32) -> i32 { x }'
        scope = separate_main(source)
        self.assertEqual(scope.proof_source, source)
        self.assertEqual(scope.main_source, '')
        self.assertEqual(scope.manifest['excluded_functions'], [])
        for source in ('fn main() {}', '#![no_std]\nfn solve() {}',
                       '#![cfg(any())]\nfn solve() {}',
                       '#![cfg_attr(any(), allow(dead_code))]\nfn solve() {}',
                       'fn main() {} fn main() {} fn solve() {}',
                       'mod nested { fn solve() {} } fn main() {}',
                       'struct X; impl X { fn solve() {} } fn main() {}'):
            with self.subTest(source=source), self.assertRaises(SourceError):
                separate_main(source)

    def test_crate_lint_attributes_move_verbatim_to_root_and_keep_source_offsets(self):
        attributes = ('#![allow(dead_code, unused_imports)]\n'
                      '#![warn(unused_variables)]\n'
                      '#![deny(unsafe_code)]\n'
                      '#![forbid(non_ascii_idents)]\n')
        source = ('// 中文🙂\n' + attributes + 'use std::io;\n'
                  'fn solve() -> u64 { 1 }\n'
                  'fn main() { let _ = io::stdin(); println!("{}", solve()); }')
        scope = separate_main(source)
        self.assertEqual(scope.crate_attributes, attributes)
        self.assertEqual(len(scope.proof_source), len(source))
        self.assertEqual(scope.proof_source.count('\n'), source.count('\n'))
        self.assertNotIn('#![', scope.proof_source)
        self.assertEqual(scope.proof_source.index('fn solve'), source.index('fn solve'))
        self.assertEqual([item['name'] for item in scope.manifest['crate_attributes']],
                         ['allow', 'warn', 'deny', 'forbid'])
        material = {'functions': [{'name': 'solve', 'spec': '', 'contract': 'ensures result == 1,'}]}
        unit = compose_verus(source, material, exclude_main=True)
        self.assertTrue(unit.startswith(attributes))
        self.assertEqual(unit.count('#![allow(dead_code, unused_imports)]'), 1)
        self.assertLess(unit.index('#![forbid'), unit.index('verus!'))
        self.assertTrue(unit.endswith(scope.main_source + '\n'))

    def test_main_is_not_lifted_and_cannot_receive_a_contract_in_this_scope(self):
        source = ('use std::io;\nfn solve(x: u64) -> u64 { x }\n'
                  'fn main() { let _ = io::stdin(); println!("{}", solve(1)); }')
        material = {'functions': [{'name': 'solve', 'spec': '', 'contract': 'ensures result == x,'}]}
        unit = compose_verus(source, material, exclude_main=True)
        self.assertNotIn('Ghost<Seq<u8>>', unit)
        self.assertNotIn('mod _carina_output;', unit)
        self.assertTrue(unit.endswith(separate_main(source).main_source + '\n'))
        self.assertIn('fn solve(x: u64) -> (result: u64)', unit)
        self.assertIn('use std::io;', unit)
        with self.assertRaisesRegex(SourceError, 'main is outside'):
            compose_verus(source, {'functions': [{'name': 'main', 'spec': '', 'contract': ''}]},
                          exclude_main=True)

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_real_verus_checks_both_computing_functions_with_stdio_main_preserved(self):
        source = ('#![allow(dead_code, unused_imports)]\n'
                  '#![warn(unused_variables)]\n'
                  '#![deny(unsafe_code)]\n'
                  '#![forbid(non_ascii_idents)]\n'
                  'use std::io::{self, Read};\n'
                  'const SHIFT: u64 = 1;\ntype Number = u64;\n'
                  'fn helper(x: Number) -> Number { x + SHIFT }\n'
                  'fn solve(x: Number) -> Number { helper(x) }\n'
                  'fn constant() -> u64 { 1 }\n'
                  'fn main() {\n'
                  '    let mut input = String::new();\n'
                  '    io::stdin().read_to_string(&mut input).unwrap();\n'
                  '    let x: u64 = input.trim().parse().unwrap();\n'
                  '    println!("{}", solve(x));\n}\n')
        groups = [{'name': name, 'spec': '',
                   'contract': 'requires x < 10, ensures result == x + 1,'}
                  for name in ('helper', 'solve')]
        groups.append({'name': 'constant', 'spec': '', 'contract': 'ensures result == 1,'})
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for label, submitted, expected in (
                ('correct', source, 'proved'),
                ('incorrect', source.replace('x + SHIFT', 'x'), 'unproved'),
            ):
                with self.subTest(label=label):
                    path = root / (label + '.rs')
                    unit = compose_verus(submitted, {'functions': groups}, exclude_main=True)
                    path.write_text(unit, encoding='utf-8')
                    result = RustVerifier(timeout=30).verify(path, root / label)
                    self.assertEqual(result['status'], expected, Path(result['log']).read_text())
                    self.assertIn(separate_main(source).main_source, unit)
                    if label == 'correct':
                        # The retained constant initializer is checked too.
                        self.assertGreaterEqual(result['counts']['verified'], 2)

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_main_still_gets_ordinary_rust_type_checking(self):
        source = 'fn solve(x: u64) -> u64 { x }\nfn main() { let wrong: bool = solve(1); }'
        unit = compose_verus(source, {'functions': [{'name': 'solve', 'spec': '',
                                                   'contract': 'ensures result == x,'}]},
                             exclude_main=True)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'main_type_error.rs'
            path.write_text(unit)
            result = RustVerifier(timeout=30).verify(path, Path(temporary) / 'proof')
            self.assertEqual(result['status'], 'spec_error', Path(result['log']).read_text())
            self.assertIn('mismatched types', Path(result['log']).read_text())


if __name__ == '__main__':
    unittest.main()
