"""Real syn parsing and source-bound spans, without model or verifier calls."""
import unittest

from Carina_B.carina_b.inventory import SourceError
from Carina_B.carina_b.rust_syntax import parse_rust


class RustASTTests(unittest.TestCase):
    def test_utf8_ranges_index_original_python_source(self):
        source = '// 中文🙂\nfn emit(value: i64) { println!("值={}", value); }\n'
        parsed = parse_rust(source)
        self.assertEqual(parsed['offset_unit'], 'unicode_codepoints')
        function = parsed['functions'][0]
        self.assertEqual(function['name'], 'emit')
        self.assertEqual(function['params'], [{'name': 'value', 'pattern': 'value', 'type': 'i64'}])
        self.assertEqual(source[function['body_start']:function['body_end']],
                         '{ println!("值={}", value); }')
        output = function['prints'][0]
        self.assertEqual(source[output['start']:output['end']], 'println!("值={}", value)')
        self.assertEqual(source.encode()[output['byte_start']:output['byte_end']].decode(),
                         source[output['start']:output['end']])
        self.assertGreater(output['byte_start'], output['start'])

    def test_format_decoding_handles_raw_strings_escape_sequences_and_empty_newline(self):
        source = r'''fn main() {
            print!("a\n\u{4e2d}{{}}{}");
            println!(r#"raw\n{value}"#);
            println!();
        }'''
        function = parse_rust(source)['functions'][0]
        self.assertEqual([entry['format'] for entry in function['prints']],
                         ['a\n中{{}}{}', r'raw\n{value}', ''])
        self.assertEqual([entry['macro'] for entry in function['prints']],
                         ['print', 'println', 'println'])
        self.assertEqual(function['prints'][1]['args'], [])

    def test_arguments_keep_evaluation_order_names_and_original_side_effect_source(self):
        source = 'fn main() { println!("{1}:{0}:{named}", next(), value + 1, named = other()); }'
        function = parse_rust(source)['functions'][0]
        arguments = function['prints'][0]['args']
        self.assertEqual([entry['source'] for entry in arguments], ['next()', 'value + 1', 'other()'])
        self.assertEqual([entry['name'] for entry in arguments], [None, None, 'named'])
        self.assertEqual([entry['kind'] for entry in arguments], ['call', 'binary', 'call'])
        self.assertEqual([call['callee'] for call in function['calls']], ['next', 'other'])
        for entry in arguments:
            self.assertEqual(source[entry['start']:entry['end']], entry['source'])

    def test_statement_and_expression_print_context_are_distinct(self):
        source = 'fn main() { println!("first"); let unit = print!("second"); }'
        function = parse_rust(source)['functions'][0]
        self.assertEqual([entry['context'] for entry in function['prints']],
                         ['statement', 'expression'])
        self.assertIn('embedded in an expression', function['unsupported'][0]['reason'])

    def test_nested_output_in_argument_is_reported_without_expanding_macros(self):
        source = 'fn main() { println!("{}", { println!("inside"); 1 }); }'
        function = parse_rust(source)['functions'][0]
        self.assertEqual(len(function['prints']), 2)
        self.assertTrue(any(entry['in_print_argument'] for entry in function['prints']))
        self.assertTrue(any('nested output' in entry['reason'] for entry in function['unsupported']))

    def test_returns_and_all_loop_bodies_have_exact_spans(self):
        source = ('fn emit(n: i64) { if n < 0 { return; } '
                  'for i in 0..n { print!("{}", i); } '
                  'while false { println!(); } loop { break; } }')
        function = parse_rust(source)['functions'][0]
        self.assertEqual(function['returns'][0]['expression'], None)
        self.assertEqual(source[function['returns'][0]['start']:function['returns'][0]['end']], 'return')
        self.assertEqual([entry['kind'] for entry in function['loops']], ['for', 'while', 'loop'])
        for entry in function['loops']:
            self.assertTrue(source[entry['body_start']:entry['body_end']].startswith('{'))
            self.assertTrue(source[entry['body_start']:entry['body_end']].endswith('}'))

    def test_unknown_macros_calls_methods_and_top_level_items_are_visible(self):
        source = 'use std::io; fn emit() { opaque!(); helper(); sink.write_all(b"x"); } fn main() {}'
        parsed = parse_rust(source)
        function = parsed['functions'][0]
        self.assertTrue(parsed['has_main'])
        self.assertEqual([entry['kind'] for entry in parsed['items']], ['use', 'function', 'function'])
        self.assertEqual(function['macros'][0]['path'], 'opaque')
        self.assertEqual(function['calls'][0]['callee'], 'helper')
        self.assertEqual(function['method_calls'][0]['method'], 'write_all')
        self.assertEqual(function['method_calls'][0]['receiver'], 'sink')

    def test_nonliteral_format_and_untrusted_macro_paths_are_not_misidentified(self):
        first = parse_rust('fn emit() { println!(FORMAT); }')['functions'][0]['prints'][0]
        self.assertIn('fixed string format', first['error'])
        second = parse_rust('fn emit() { custom::println!("x"); }')['functions'][0]['prints'][0]
        self.assertIn('not the standard stdout', second['error'])
        standard = parse_rust('fn emit() { std::println!("x"); }')['functions'][0]['prints'][0]
        self.assertNotIn('error', standard)

    def test_nested_function_macro_definition_and_early_exit_operator_are_reported(self):
        source = 'fn emit() { fn nested() { println!("x"); } macro_rules! hidden { () => {}; } call()?; }'
        function = parse_rust(source)['functions'][0]
        self.assertEqual(len(function['prints']), 0)
        self.assertEqual(len(function['unsupported']), 3)

    def test_invalid_rust_has_a_concrete_parse_diagnostic(self):
        with self.assertRaisesRegex(SourceError, 'Rust AST parse error'):
            parse_rust('fn broken( {')


if __name__ == '__main__':
    unittest.main()
