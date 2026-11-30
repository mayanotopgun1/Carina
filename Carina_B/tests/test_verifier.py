import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.inventory import (SourceError, extract_function_source,
                                        inspect_source, spec_namespace)
from Carina_B.carina_b.verifier import (RustVerifier, UnsupportedSource, classify_verification,
                                       compose_verus, parse_verus_output, discover_verus,
                                       validate_function_attributes)


class VerusTests(unittest.TestCase):
    def test_function_proof_attributes_preserve_supported_settings_verbatim(self):
        attributes = ['#[verifier::nonlinear]', '#[verifier::spinoff_prover]',
                      ' #[verifier :: loop_isolation ( false )] ',
                      '#[verifier::loop_isolation(true)]', '#[verifier::rlimit(10)]',
                      '#[verifier::rlimit(0.5)]']
        self.assertEqual(validate_function_attributes(attributes), attributes)
        self.assertIsNot(validate_function_attributes(attributes), attributes)
        self.assertEqual(validate_function_attributes([]), [])

    def test_function_proof_attributes_reject_trust_and_arbitrary_source(self):
        for value in (None, '#[verifier::nonlinear]', [1], ['#[verifier::external_body]'],
                      ['#[cfg(any())]'], ['#[verifier::trusted]'], ['#[verifier::no_verify]'],
                      ['#[verifier::nonlinear]\n#[verifier::external_body]'],
                      ['#[verifier::nonlinear]\nfn injected() {}'], ['admit();'],
                      ['#[verifier::rlimit(0)]'], ['#[verifier::rlimit(-1)]'],
                      ['#[verifier::rlimit(inf)]']):
            with self.subTest(value=value), self.assertRaises(SourceError):
                validate_function_attributes(value)
        source = 'fn solve(a:u32)->u32 { a }'
        with self.assertRaises(SourceError):
            compose_verus(source, {'functions': [{'name': 'solve', 'spec': '', 'contract': '',
                                                  'attributes': ['#[verifier::external_body]']}]})

    def test_function_proof_attributes_attach_before_modifiers_not_a_same_line_sibling(self):
        source = ('pub fn first() {} #[inline] pub(crate) const unsafe extern "C" '
                  'fn solve(a:i32,b:i32)->i32 { a*b }')
        material = {'functions': [{'name': 'solve', 'spec': '',
                                  'contract': 'requires 1 <= a <= 100, 1 <= b <= 100, ensures result == a*b,',
                                  'attributes': ['#[verifier::nonlinear]']}]}
        unit = compose_verus(source, material)
        self.assertIn('pub fn first() {}\n#[verifier::nonlinear]\n #[inline] '
                      'pub(crate) const unsafe extern "C" fn solve', unit)
        self.assertIn('{ a*b }', unit)
        self.assertEqual(unit.count('#[verifier::nonlinear]'), 1)
        self.assertLess(unit.index('fn first'), unit.index('#[verifier::nonlinear]'))

    def test_function_proof_attributes_are_kept_without_contract_and_old_groups_remain_valid(self):
        source = 'fn first() {} fn solve(a:i32)->i32 { a }'
        old = {'functions': [{'name': 'solve', 'spec': '', 'contract': ''}]}
        self.assertIn(source, compose_verus(source, old))
        new = {'functions': [{**old['functions'][0], 'attributes': ['#[verifier::spinoff_prover]']}]}
        unit = compose_verus(source, new)
        self.assertIn('fn first() {}\n#[verifier::spinoff_prover]\n fn solve', unit)
        self.assertIn('{ a }', unit)

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_generated_nonlinear_attribute_is_checked_without_changing_executable_body(self):
        material = {'functions': [{'name': 'product', 'spec': '',
                                  'contract': 'requires 1 <= a <= 100, 1 <= b <= 100, ensures result == a*b,',
                                  'attributes': ['#[verifier::nonlinear]',
                                                 '#[verifier::loop_isolation(false)]',
                                                 '#[verifier::rlimit(10)]']}]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for label, body, expected in (('correct', 'a*b', 'proved'), ('incorrect', 'a+b', 'unproved')):
                with self.subTest(label=label):
                    code = 'pub fn product(a:i32,b:i32)->i32 { ' + body + ' }'
                    unit = root / (label + '.rs')
                    unit.write_text(compose_verus(code, material))
                    result = RustVerifier(crate_type='lib').verify(unit, root / label)
                    self.assertEqual(result['status'], expected, Path(result['log']).read_text())
                    self.assertIn('{ ' + body + ' }', unit.read_text())
                    self.assertIn('#[verifier::nonlinear]', unit.read_text())

    def test_function_extraction_preserves_original_modifiers_attributes_and_body(self):
        target = ('\n/// Compute a numeric result.\n#[inline]\n#[allow(dead_code)]\n'
                  'pub(crate) const unsafe extern "C" fn solve(a: i32, b: i32) -> i32 {\n'
                  '    let total = a + b;\n    total / 2\n}')
        source = 'fn read() { println!("input"); }' + target + '\nfn main() {}'
        self.assertEqual(extract_function_source(source, 'solve'), target)
        self.assertIn(extract_function_source(source, 'solve'), source)

    def test_function_extraction_rejects_non_top_level_or_ambiguous_targets(self):
        for source in (
            'fn main() { fn solve(a:i32)->i32 { a } }',
            'mod nested { pub fn solve(a:i32)->i32 { a } }',
            'struct X; impl X { fn solve(a:i32)->i32 { a } }',
            'fn solve(a:i32)->i32 { a }\nfn solve(a:i32)->i32 { a + 1 }',
        ):
            with self.subTest(source=source), self.assertRaises(SourceError):
                extract_function_source(source, 'solve')
        with self.assertRaises(SourceError):
            extract_function_source('fn main() {}', 'solve')

    def test_function_extraction_rejects_shared_context_instead_of_dropping_it(self):
        target = 'fn solve(a:i32,b:i32)->i32 { a + b }'
        for prefix in (
            '#![cfg(any())]\n', '#![no_std]\n', 'use other::i32;\n',
            'type i32 = u64;\n', 'const LIMIT: i32 = 10;\n',
            'static LIMIT: i32 = 10;\n', 'mod other;\n',
            'macro_rules! value { () => { 1 } }\n',
        ):
            with self.subTest(prefix=prefix), self.assertRaises(SourceError):
                extract_function_source(prefix + target, 'solve')

    def test_function_extraction_does_not_substitute_missing_calls_or_macros(self):
        for source in (
            'fn drop(a:i32)->i32 { a + 1 }\nfn solve(a:i32)->i32 { drop(a) }',
            'fn solve(a:i32)->i32 { value!(a) }',
            'fn solve(a: Custom)->i32 { a.value }',
        ):
            with self.subTest(source=source), self.assertRaises(SourceError):
                extract_function_source(source, 'solve')

    def test_spec_namespace_uses_the_function_name_without_raw_identifier_prefix(self):
        self.assertEqual(spec_namespace('increment'), '_carina_spec_increment')
        self.assertEqual(spec_namespace('r#type'), '_carina_spec_type')

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_installed_verus_accepts_and_rejects_original_bodies(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            contract = {'functions': [{'name': 'successor', 'spec': '',
                        'contract': 'requires 1 <= x <= 10, ensures result == x + 1,'}]}
            for label, body, expected in [('valid', 'x + 1', 'proved'), ('invalid', 'x - 1', 'unproved')]:
                unit = root / (label + '.rs')
                unit.write_text(compose_verus('fn successor(x:u32)->u32 {' + body + '}\nfn main() {}', contract))
                result = RustVerifier(timeout=60).verify(unit, root / label)
                self.assertEqual(result['status'], expected, Path(result['log']).read_text())
                self.assertEqual(result['execution_status'], 'complete')
                self.assertEqual(result['verification_outcome'], expected)
                self.assertIs(result['proven'], expected == 'proved')
                self.assertTrue(result['reason'])
                self.assertFalse(result['program_proved'])

    def test_inventory_ignores_comments_raw_strings_and_macro_templates(self):
        source = '''
// fn bogus() {}
macro_rules! fake { () => { fn templated() {} } }
fn add<'a, T: Fn(u32) -> u32>(x: &'a str, y: T) -> u32 where T: Copy {
    let braces = r###"{ fn also_bogus() {} }"###;
    /* outer { /* nested } */ } */
    y(1)
}
fn main() {}
'''
        inventory = inspect_source(source)
        self.assertEqual([fn['name'] for fn in inventory['functions']], ['add', 'main'])
        self.assertEqual(inventory['functions'][0]['return_type'], 'u32')
        self.assertTrue(inventory['has_main'])

    def test_composition_binds_result_and_preserves_entire_original_bodies(self):
        source = 'pub fn add(x:u32, y:u32) -> u32 { x+y }\nfn main() { let _ = add(1,2); }'
        result = compose_verus(source, {'functions': [
            {'name': 'add', 'spec': '', 'contract': 'requires x < 10, y < 10,\nensures result == x+y,'}]})
        self.assertIn('-> (result: u32)', result)
        self.assertIn('{ x+y }', result)
        self.assertIn('fn main() { let _ = add(1,2); }', result)
        self.assertIn('use vstd::prelude::*;', result)

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_function_groups_attach_contracts_to_their_own_source_functions(self):
        source = ('fn increment(x:u32)->u32 { x + 1 }\n'
                  'fn double(x:u32)->u32 { x * 2 }\nfn main() {}')
        groups = {'functions': [
            {'name': 'increment', 'spec': 'pub open spec fn successor_of(x:int)->int { x + 1 }',
             'contract': 'requires x < 10, ensures result == _carina_spec_increment::successor_of(x as int),'},
            {'name': 'double', 'spec': 'pub open spec fn twice(x:int)->int { x * 2 }',
             'contract': 'requires x < 20, ensures result == _carina_spec_double::twice(x as int),'},
            {'name': 'main', 'spec': '', 'contract': ''},
        ]}
        unit_text = compose_verus(source, groups)
        first, second = unit_text.split('fn double', 1)
        self.assertIn('ensures result == _carina_spec_increment::successor_of(x as int),', first)
        self.assertNotIn('ensures result == _carina_spec_double::twice(x as int),', first)
        self.assertIn('ensures result == _carina_spec_double::twice(x as int),', second)
        self.assertIn('{ x + 1 }', unit_text)
        self.assertIn('{ x * 2 }', unit_text)
        self.assertIn('fn main() {}', unit_text)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            unit = root / 'grouped.rs'
            unit.write_text(unit_text)
            result = RustVerifier(timeout=60).verify(unit, root / 'out')
            self.assertEqual(result['status'], 'proved', Path(result['log']).read_text())
            self.assertFalse(result['program_proved'])

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_function_spec_modules_isolate_same_named_helpers_and_import_source_types(self):
        source = ('type Input = u32;\n'
                  'fn increment(x:Input)->Input { x + 1 }\n'
                  'fn double(x:Input)->Input { x * 2 }\nfn main() {}')
        increment_spec = '\npub open spec fn expected(x:Input)->int { x as int + 1 }\n'
        double_spec = '\npub open spec fn expected(x:Input)->int { x as int * 2 }\n'
        groups = {'functions': [
            {'name': 'increment', 'spec': increment_spec,
             'contract': 'requires x < 10, ensures result == _carina_spec_increment::expected(x),'},
            {'name': 'double', 'spec': double_spec,
             'contract': 'requires x < 20, ensures result == _carina_spec_double::expected(x),'},
        ]}
        unit_text = compose_verus(source, groups)
        for name, spec in [('increment', increment_spec), ('double', double_spec)]:
            self.assertIn('mod ' + spec_namespace(name) + ' {\nuse super::*;\n' + spec + '\n}', unit_text)
        self.assertEqual(unit_text.count('pub open spec fn expected('), 2)
        self.assertIn('{ x + 1 }', unit_text)
        self.assertIn('{ x * 2 }', unit_text)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            unit = root / 'isolated.rs'
            unit.write_text(unit_text)
            result = RustVerifier(timeout=60).verify(unit, root / 'out')
            self.assertEqual(result['status'], 'proved', Path(result['log']).read_text())

    def test_empty_function_contracts_keep_original_source_and_mathematical_spec(self):
        source = 'fn f(x:u32)->u32 { x }\nfn main() {}'
        math = 'spec fn expected(x:int)->int { x }'
        for groups in ({'functions': []}, {'functions': [
                {'name': 'f', 'spec': math, 'contract': ''}]}):
            with self.subTest(groups=groups):
                unit = compose_verus(source, groups)
                self.assertIn(source, unit)
                if groups['functions']:
                    self.assertIn(math, unit)

    def test_unchecked_proofs_and_replacement_functions_are_rejected(self):
        source = 'fn f(x:u32) -> u32 { x }\nfn main() {}'
        for spec in ('#[verifier::external_body] proof fn cheat() {}', 'fn f(x:u32) -> u32 { 0 }'):
            with self.assertRaises(SourceError):
                compose_verus(source, {'functions': [{'name': 'f', 'spec': spec, 'contract': 'ensures result == x,'}]})

    def test_generated_contract_clauses_are_preserved_for_review(self):
        source = 'fn f(x:u32) -> u32 { x }\nfn main() {}'
        for contract in ('requires false,\nensures result == x,', 'ensures true,',
                         '\n    requires x < 10,\n    ensures result == x,\n    '):
            with self.subTest(contract=contract):
                unit = compose_verus(source, {'functions': [
                    {'name': 'f', 'spec': '', 'contract': contract}]})
                self.assertIn(contract, unit)
                self.assertIn('{ x }', unit)

    def test_success_requires_a_nonempty_successful_verus_summary(self):
        self.assertEqual(parse_verus_output('', 0)['status'], 'tool_error')
        self.assertEqual(parse_verus_output('verification results:: 0 verified, 0 errors', 0)['status'], 'no_goals')
        good = parse_verus_output('verification results:: 2 verified, 0 errors', 0)
        self.assertEqual(good['status'], 'proved')
        self.assertFalse(good['program_proved'])
        self.assertEqual(parse_verus_output('verification results:: 1 verified, 1 errors', 1)['status'], 'unproved')
        self.assertEqual(parse_verus_output('error: unsupported feature', 1)['status'], 'unsupported')
        self.assertEqual(parse_verus_output("verus: /lib/libc.so.6: version `GLIBC_2.39' not found", 1)['status'], 'environment_error')

    def test_verifier_diagnostics_are_separate_from_proof_verdicts(self):
        cases = [
            ('error: postcondition not satisfied\nverification results:: 0 verified, 1 errors',
             1, 'unproved', 'complete', 'unproved'),
            ('error: postcondition not satisfied\n  --> input.rs:4:5\n'
             '  | ensures result == unsupported(x)\nverification results:: 0 verified, 1 errors',
             1, 'unproved', 'complete', 'unproved'),
            ('error[E0308]: mismatched types\n  --> input.rs:4:5\n'
             '  | fn unsupported() -> u32 { true }',
             1, 'spec_error', 'complete', 'inconclusive'),
            ('error[E0425]: cannot find function `unsupported` in this scope',
             1, 'spec_error', 'complete', 'inconclusive'),
            ('error: invariant not satisfied at end of loop body\nverification results:: 0 verified, 1 errors',
             1, 'unproved', 'complete', 'unproved'),
            ('error: decreases not satisfied at end of loop\nverification results:: 0 verified, 1 errors',
             1, 'unproved', 'complete', 'unproved'),
            ('error: `std::io::_print` is not supported',
             1, 'unsupported', 'complete', 'inconclusive'),
            ('error[E0425]: cannot find value `result` in this scope',
             1, 'spec_error', 'complete', 'inconclusive'),
            ('error: expected `,`, found `;`',
             1, 'spec_error', 'complete', 'inconclusive'),
            ('verification results:: 0 verified, 0 errors',
             0, 'no_goals', 'complete', 'inconclusive'),
            ('', 0, 'tool_error', 'error', 'inconclusive'),
            ('unrecognized verifier failure', 1, 'tool_error', 'error', 'inconclusive'),
            ('error: postcondition not satisfied', 1, 'tool_error', 'error', 'inconclusive'),
            ('', -11, 'tool_error', 'error', 'inconclusive'),
            ('verification results:: 2 verified, 0 errors',
             3, 'tool_error', 'error', 'inconclusive'),
            ('verification results:: 2 verified, 0 errors',
             1, 'tool_error', 'error', 'inconclusive'),
            ("thread 'main' panicked at verifier.rs:123\nverification results:: 2 verified, 0 errors",
             1, 'tool_error', 'error', 'inconclusive'),
            ('verification results:: 2 verified, 0 errors\n'
             'error: unsupported feature',
             0, 'unsupported', 'complete', 'inconclusive'),
            ('verification results:: 2 verified, 0 errors\n'
             'error[E0308]: mismatched types',
             0, 'spec_error', 'complete', 'inconclusive'),
            ('verification results:: 1 verified, 1 errors\n'
             'error[E0308]: mismatched types',
             1, 'spec_error', 'complete', 'inconclusive'),
            ('verification results:: 2 verified, 0 errors\n'
             'verification results:: 0 verified, 1 errors',
             1, 'tool_error', 'error', 'inconclusive'),
            ("verification results:: 2 verified, 0 errors\n"
             "verus: version `GLIBC_2.39' not found",
             1, 'environment_error', 'error', 'inconclusive'),
        ]
        for output, code, status, execution, outcome in cases:
            with self.subTest(output=output, code=code):
                result = parse_verus_output(output, code)
                self.assertEqual(result['status'], status)
                self.assertEqual(result['execution_status'], execution)
                self.assertEqual(result['verification_outcome'], outcome)
                self.assertTrue(result['reason'])
                if outcome == 'inconclusive':
                    self.assertIsNone(result['proven'])
                else:
                    self.assertIs(result['proven'], outcome == 'proved')

    def test_classification_is_repeatable_and_preserves_diagnostic_details(self):
        for status in ('unavailable', 'environment_error', 'configuration_error', 'source_error',
                       'tool_error', 'timeout', 'output_limit', 'unsupported', 'spec_error',
                       'partial', 'no_goals'):
            with self.subTest(status=status):
                original = {'status': status, 'reason': 'Original diagnostic', 'returncode': 1}
                result = classify_verification(original)
                self.assertEqual(result, classify_verification(result))
                self.assertEqual(result['returncode'], original['returncode'])
                self.assertIn(original['reason'], result['reason'])
                self.assertNotIn('execution_status', original)
                self.assertIsNone(result['proven'])

    def test_core_selection_skip_is_distinct_from_a_verus_unsupported_diagnostic(self):
        skipped = classify_verification({
            'status': 'unsupported', 'proof_scope': 'core_selection',
            'reason': '候选核心函数仍包含输入读取', 'command': [],
        })
        self.assertEqual(skipped, classify_verification(skipped))
        self.assertEqual(skipped['reason'], '本地预筛选跳过，未进入验证：候选核心函数仍包含输入读取')
        self.assertEqual(skipped['verification_outcome'], 'inconclusive')
        self.assertIsNone(skipped['proven'])
        verifier_result = classify_verification({
            'status': 'unsupported', 'reason': 'unsupported feature',
        })
        self.assertTrue(verifier_result['reason'].startswith('Verus 不支持'))

    def test_failed_summary_establishes_proof_outcome_independently_of_error_wording(self):
        outputs = [
            ('verification results:: 0 verified, 1 errors\n'
             'error: possible arithmetic underflow/overflow\n'
             '  --> verification.rs:13:5\n   |\n13 |     a * b\n   |     ^^^^^\n\n'
             'error: aborting due to 1 previous error\n'),
            ('verification results:: 1 verified, 1 errors\n'
             'error: a new prover diagnostic with wording the parser has never seen'),
        ]
        for output in outputs:
            with self.subTest(output=output):
                result = parse_verus_output(output, 1)
                self.assertEqual(result['status'], 'unproved')
                self.assertEqual(result['execution_status'], 'complete')
                self.assertEqual(result['verification_outcome'], 'unproved')
                self.assertIs(result['proven'], False)
                self.assertEqual(result['counts']['errors'], 1)
                self.assertIn('未证明', result['reason'])

    def test_failed_summary_still_yields_to_explicit_compiler_or_execution_errors(self):
        summary = 'verification results:: 0 verified, 1 errors\n'
        for diagnostic, returncode, expected in (
            ('error[E0308]: mismatched types', 1, 'spec_error'),
            ('error: unsupported feature', 1, 'unsupported'),
            ("thread 'main' panicked at verifier.rs:12", 1, 'tool_error'),
            ('error: possible arithmetic underflow/overflow', -11, 'tool_error'),
        ):
            with self.subTest(diagnostic=diagnostic, code=returncode):
                result = parse_verus_output(summary + diagnostic, returncode)
                self.assertEqual(result['status'], expected)
                self.assertEqual(result['verification_outcome'], 'inconclusive')
                self.assertIsNone(result['proven'])

    def test_process_failures_override_an_earlier_success_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'unit.rs'
            source.write_text('fn main() {}')
            for status in ('timeout', 'output_limit', 'unavailable'):
                with self.subTest(status=status), patch('Carina_B.carina_b.verifier.run_process',
                        return_value={'status': status, 'returncode': 0,
                                      'stdout': 'verification results:: 2 verified, 0 errors',
                                      'stderr': '', 'duration_seconds': .1}):
                    result = RustVerifier([sys.executable]).verify(source, root / status)
                self.assertEqual(result['status'], status)
                self.assertEqual(result['execution_status'], 'error')
                self.assertEqual(result['verification_outcome'], 'inconclusive')
                self.assertIsNone(result['proven'])
                self.assertIn('2 verified', Path(result['log']).read_text())

    def test_os_failure_is_execution_error_and_input_error_is_diagnostic(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'unit.rs'
            source.write_text('fn main() {}')
            for failure, status, execution in ((OSError('cannot execute verifier'), 'tool_error', 'error'),
                                                (SourceError('invalid generated input'), 'spec_error', 'complete')):
                with self.subTest(status=status), patch('Carina_B.carina_b.verifier.run_process', side_effect=failure):
                    result = RustVerifier([sys.executable]).verify(source, root / status)
                self.assertEqual(result['status'], status)
                self.assertEqual(result['execution_status'], execution)
                self.assertEqual(result['verification_outcome'], 'inconclusive')
                self.assertIsNone(result['proven'])

    def test_skip_verification_flags_are_rejected_before_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'unit.rs'
            source.write_text('fn main() {}')
            result = RustVerifier([sys.executable, '--no-verify']).verify(source, root / 'out')
            self.assertEqual(result['status'], 'configuration_error')
            self.assertFalse(result['proven'])
            self.assertTrue(Path(result['log']).is_file())

    def test_cfg_excluded_function_cannot_be_reported_as_checked(self):
        source = '#[cfg(any())]\nfn hidden(x: u32) -> u32 {x+1}\nfn main() {}'
        with self.assertRaises(UnsupportedSource):
            compose_verus(source, {'functions': [
                {'name': 'hidden', 'spec': '', 'contract': 'requires x < 100,\nensures result == x,'}]})

    def test_cfg_macro_cannot_change_execution_between_rustc_and_verus(self):
        source = 'fn hidden() -> u32 {if cfg!(verus_keep_ghost) {0} else {1}}\nfn main() {}'
        with self.assertRaises(UnsupportedSource):
            compose_verus(source, {'functions': [
                {'name': 'hidden', 'spec': '', 'contract': 'ensures result == 0,'}]})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            unit = root / 'verification.rs'
            unit.write_text(source)
            result = RustVerifier([sys.executable, '-c', 'print("verification results:: 2 verified, 0 errors")']).verify(unit, root / 'out')
            self.assertEqual(result['status'], 'unsupported')
            self.assertFalse(result['proven'])
            self.assertEqual(result['command'], [])

    def test_real_subprocess_output_is_logged_and_restricted_scope_not_promoted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / 'verus.py'
            script.write_text('print("verification results:: 1 verified, 0 errors")')
            source = root / 'unit.rs'
            source.write_text('fn main() {}')
            result = RustVerifier([sys.executable, str(script), '--verify-function', 'helper']).verify(source, root / 'out')
            self.assertEqual(result['status'], 'partial')
            self.assertFalse(result['program_proved'])
            self.assertIn('1 verified', Path(result['log']).read_text())


if __name__ == '__main__':
    unittest.main()
