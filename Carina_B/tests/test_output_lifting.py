"""Check the deterministic stdout bridge against Rust and real Verus."""
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.output_lifting import OutputTraceUnsupported, prepare_output_trace
from Carina_B.carina_b.process import run_process
from Carina_B.carina_b.verifier import RustVerifier, compose_verus, discover_verus


class OutputLiftingTests(unittest.TestCase):
    def native_output(self, source, invocation='emit();'):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path, binary = root / 'original.rs', root / 'original'
            path.write_text(source + '\nfn main() { ' + invocation + ' }\n', encoding='utf-8')
            compiled = run_process([shutil.which('rustc'), '--edition', '2021', str(path),
                                    '-o', str(binary)], timeout=30, memory_mb=4096)
            self.assertEqual(compiled['status'], 'ok', compiled['stderr'])
            executed = run_process([str(binary)], timeout=5)
            self.assertEqual(executed['status'], 'ok', executed['stderr'])
            return executed['stdout']

    def verify(self, source, contract, expected='proved', proof_support=''):
        plan = prepare_output_trace(source)
        verification_source = plan.verification_source
        if proof_support:
            # Ordinary proof support in an engineering fixture, separate from
            # the deterministic transformation and any real model response.
            verification_source = verification_source.replace(
                '\nGhost(_carina_output_trace)\n}', '\nproof { ' + proof_support +
                ' }\nGhost(_carina_output_trace)\n}', 1)
        unit = compose_verus(verification_source, {'functions': [
            {'name': 'emit', 'spec': '', 'contract': contract, 'attributes': []}]})
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / 'lifted.rs'
            path.write_text(unit, encoding='utf-8')
            result = RustVerifier(crate_type='lib').verify(path, root / 'proof')
            self.assertEqual(result['status'], expected, Path(result['log']).read_text())
        return plan

    @staticmethod
    def bytes(text):
        return 'seq![' + ', '.join(str(byte) + 'u8' for byte in text.encode('utf-8')) + ']'

    def test_source_without_output_is_an_identity_without_compiler_or_parser_calls(self):
        source = 'fn solve() { let text = "println!(not output)"; /* print!("comment") */ }'
        with patch('Carina_B.carina_b.output_lifting.parse_rust') as parser, \
                patch('Carina_B.carina_b.output_lifting._native_check') as compiler:
            plan = prepare_output_trace(source)
        parser.assert_not_called()
        compiler.assert_not_called()
        self.assertFalse(plan.active)
        self.assertEqual(plan.source, source)
        self.assertEqual(plan.verification_source, source)
        self.assertEqual(plan.functions, {})

    def test_native_checked_plan_records_source_spans_and_complete_output_interface(self):
        source = '// 中文\nfn emit(value: i64) { println!("值={}", value); }'
        plan = prepare_output_trace(source)
        self.assertTrue(plan.active)
        self.assertEqual(plan.functions['emit']['expression'], 'result@')
        self.assertEqual(plan.functions['emit']['type'], 'Seq<u8>')
        self.assertEqual(plan.functions['emit']['encoding'], 'UTF-8')
        self.assertEqual([item['returncode'] for item in plan.manifest['checks']], [0, 0])
        site = plan.manifest['print_sites'][0]
        self.assertEqual(source[site['start']:site['end']], site['original'])
        self.assertEqual(site['format'], '值={}')
        self.assertIn(site['replacement'], plan.source)
        self.assertNotIn('mod _carina_output', plan.source)
        self.assertIn('mod _carina_output', plan.verification_source)
        self.assertIs(prepare_output_trace(source), plan)

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_literal_integer_utf8_escapes_and_newlines_match_real_rust_stdout(self):
        source = 'fn emit() { println!("中{{}}:\\t{}", -12i64); print!("\\n"); }'
        text = self.native_output(source)
        self.assertEqual(text, '中{}:\t-12\n\n')
        self.verify(source, 'ensures result@ =~= ' + self.bytes(text) + ',',
                    proof_support='reveal_with_fuel(_carina_output::unsigned_decimal, 2);')

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_reordered_repeated_named_and_captured_fields_evaluate_arguments_once(self):
        source = '''fn emit() {
    let captured = 9i64;
    let mut counter = 1i64;
    println!("{1}|{0}|{1}|{named}|{captured}",
             { counter += 1; counter },
             { counter += 1; counter },
             named = { counter += 1; counter });
}'''
        text = self.native_output(source)
        self.assertEqual(text, '3|2|3|4|9\n')
        plan = self.verify(source, 'ensures result@ =~= ' + self.bytes(text) + ',')
        material = plan.manifest['print_sites'][0]
        self.assertEqual(len(material['arguments']), 4)
        self.assertEqual([item['captured'] for item in material['arguments']],
                         [False, False, False, True])
        self.assertEqual([value for kind, value in material['parts'] if kind == 'argument'],
                         [1, 0, 1, 2, 3])
        self.assertEqual(plan.source.count('counter += 1'), 3)

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_explicit_unit_early_returns_keep_the_trace_of_each_path(self):
        source = 'fn emit(early: bool) -> () { if early { println!("1"); return (); } println!("2"); }'
        self.assertEqual(self.native_output(source, 'emit(true);'), '1\n')
        self.assertEqual(self.native_output(source, 'emit(false);'), '2\n')
        plan = self.verify(source,
                           'ensures result@ =~= if early { seq![49u8, 10u8] } else { seq![50u8, 10u8] },')
        self.assertIn('return Ghost(_carina_output_trace)', plan.source)

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_missing_expected_output_bytes_are_not_proved(self):
        source = 'fn emit() { println!("{}x{}", 1i64, 1i64); }'
        self.assertEqual(self.native_output(source), '1x1\n')
        self.verify(source, 'ensures result@ =~= ' + self.bytes('1x1=1\n') + ',', 'unproved')

    def test_noninteger_arguments_are_explicitly_unsupported(self):
        for expression in ('true', '1.5f64', "'x'", 'String::from("text")'):
            with self.subTest(expression=expression), self.assertRaisesRegex(
                    OutputTraceUnsupported, '整数类型'):
                prepare_output_trace('fn emit() { println!("{}", ' + expression + '); }')
        lifted = prepare_output_trace('fn emit() { println!("{}", "text"); }')
        self.assertTrue(lifted.active)
        tail_if = prepare_output_trace('fn emit(b: bool) { if b { println!("Yes") } else { println!("No") } }')
        self.assertTrue(tail_if.active)

    def test_source_alias_cannot_redefine_the_integer_type_probe(self):
        with self.assertRaisesRegex(OutputTraceUnsupported, '整数类型'):
            prepare_output_trace('type i64 = bool; fn emit() { println!("{}", true); }')

    def test_format_flags_nonunit_returns_shadowing_and_hidden_output_are_unsupported(self):
        sources = (
            'fn emit() { println!("{:04}", 1i64); }',
            'fn emit() { println!("{:x}", 1i64); }',
            'fn emit() -> i64 { println!("x"); 1 }',
            'macro_rules! println { () => {}; } fn emit() { println!(); }',
            'fn emit() { println!("x"); } fn main() { emit(); }',
            'fn emit() { let f = || { println!("x"); }; f(); }',
            'fn emit() { let unit = println!("x"); }',
            'fn emit() { println!("{}", { println!("nested"); 1i64 }); }',
            'fn emit() { println!("x"); opaque!(); }',
        )
        for source in sources:
            with self.subTest(source=source), self.assertRaises(OutputTraceUnsupported):
                prepare_output_trace(source)

    def test_original_invalid_format_is_not_repaired_by_the_transformation(self):
        with self.assertRaisesRegex(OutputTraceUnsupported, '原始 Rust'):
            prepare_output_trace('fn emit() { println!("{} {}", 1i64); }')

    def test_debug_format_supports_integers_and_rejects_str(self):
        plan = prepare_output_trace('fn emit(x: i32) { println!("{:?}", x); }')
        self.assertTrue(plan.active)
        self.assertIn('_carina_output::render(_carina_output_arg_0_0)', plan.source)
        with self.assertRaisesRegex(OutputTraceUnsupported, '整数类型'):
            prepare_output_trace('fn emit(s: &str) { println!("{:?}", s); }')


if __name__ == '__main__':
    unittest.main()
