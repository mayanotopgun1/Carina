"""Core selection fixtures; these are not dataset verification outcomes."""
import unittest

from Carina_B.carina_b.core_selection import select_core_function


class CoreSelectionTests(unittest.TestCase):
    def test_prefers_named_computation_entry_over_helpers(self):
        source = ('fn helper(x: i64) -> i64 { x + 1 }\n'
                  'fn solve(x: i64) -> i64 { x * 2 }\n'
                  'fn main() {}')
        selected = select_core_function(source)
        self.assertEqual(selected['function'], 'solve')
        self.assertIn('solve', selected['reason'])

    def test_preferred_names_have_a_deterministic_order(self):
        for name in ('solve', 'solution', 'compute', 'calculate'):
            with self.subTest(name=name):
                source = 'fn ' + name + '(x: i32) -> i32 { x }\nfn helper(x: i32) -> i32 { x }'
                self.assertEqual(select_core_function(source)['function'], name)
        source = ('fn calculate(x: i32) -> i32 { x }\n'
                  'fn solve(x: i32) -> i32 { x }')
        self.assertEqual(select_core_function(source)['function'], 'solve')

    def test_preferred_dependency_failure_does_not_choose_a_helper(self):
        source = ('fn helper(x: i64) -> i64 { x + 1 }\n'
                  'fn solve(x: i64) -> i64 { helper(x) }\nfn main() {}')
        result = select_core_function(source)
        self.assertIsNone(result['function'])
        self.assertIn('solve', result['reason'])
        self.assertIn('提取', result['reason'])

    def test_preferred_nonparameterized_function_does_not_choose_a_helper(self):
        source = 'fn solve() {}\nfn helper(x: i32) -> i32 { x }\nfn main() {}'
        result = select_core_function(source)
        self.assertIsNone(result['function'])
        self.assertIn('没有显式输入参数', result['reason'])

    def test_unique_parameterized_function_is_selected_without_correctness_inference(self):
        for expression in ('a + b', 'a - b', '0'):
            with self.subTest(expression=expression):
                source = 'fn sum(a: i64, b: i64) -> i64 { ' + expression + ' }\nfn main() {}'
                result = select_core_function(source)
                self.assertEqual(result['function'], 'sum')
                self.assertIn('唯一', result['reason'])

    def test_multiple_candidates_require_an_explicit_choice(self):
        source = 'fn alpha(x: i32) -> i32 { x }\nfn beta(x: i32) -> i32 { x + 1 }\nfn main() {}'
        result = select_core_function(source)
        self.assertIsNone(result['function'])
        self.assertIn('alpha', result['reason'])
        self.assertIn('beta', result['reason'])
        self.assertEqual(select_core_function(source, 'beta')['function'], 'beta')

    def test_printing_core_can_drop_unused_unrenamed_standard_imports(self):
        source = ('use std::io;\nfn main() { let input = io::stdin(); }\n'
                  'fn solve(r: i64) {\n'
                  '    if r < 10 { println!("small"); } else { println!("large"); }\n'
                  '}')
        self.assertEqual(select_core_function(source)['function'], 'solve')

    def test_shared_aliases_or_context_are_reported_as_unsupported(self):
        for prefix in ('use std::primitive::u64 as i64;\n', 'type Item = i64;\n',
                       'macro_rules! say { () => { println!("x") } }\n'):
            with self.subTest(prefix=prefix):
                source = prefix + 'fn solve(x: i64) { println!("{}", x); }\nfn main() {}'
                result = select_core_function(source)
                self.assertIsNone(result['function'])
                self.assertIn('solve', result['reason'])

    def test_independent_main_without_input_can_be_selected(self):
        result = select_core_function('fn main() { println!("ready"); }')
        self.assertEqual(result['function'], 'main')
        self.assertIn('不读取输入', result['reason'])

    def test_main_reading_stdin_or_other_input_is_not_a_computational_core(self):
        for body in ('let source = std::io::stdin();',
                     'let mut s = String::new(); std::io::stdin().read_line(&mut s);',
                     'let mut file = std::fs::File::open("in").unwrap(); file.read_to_end(&mut vec);'):
            with self.subTest(body=body):
                result = select_core_function('fn main() { ' + body + ' }')
                self.assertIsNone(result['function'])
                self.assertIn('输入', result['reason'])

    def test_explicit_selection_keeps_extraction_and_input_boundaries(self):
        source = 'fn solve(x: i32) -> i32 { x }\nfn read() { std::io::stdin(); }'
        self.assertEqual(select_core_function(source, 'solve')['function'], 'solve')
        self.assertIsNone(select_core_function(source, 'read')['function'])
        self.assertIsNone(select_core_function(source, 'missing')['function'])
        self.assertIsNone(select_core_function(source, '')['function'])

    def test_nested_function_and_method_names_do_not_become_targets(self):
        for source in ('fn main() { fn solve(x: i32) -> i32 { x } }',
                       'struct S; impl S { fn solve(x: i32) -> i32 { x } }\nfn main() {}'):
            with self.subTest(source=source):
                self.assertIsNone(select_core_function(source, 'solve')['function'])
                self.assertIsNone(select_core_function(source)['function'])

    def test_raw_identifiers_and_comments_preserve_selection(self):
        source = ('// fn solve(fake: i32) {}\n'
                  'fn r#solve(x: i32) -> i32 { let text = "std::io::stdin()"; x }\nfn main() {}')
        self.assertEqual(select_core_function(source)['function'], 'r#solve')
        self.assertEqual(select_core_function(source, 'solve')['function'], 'r#solve')

    def test_parse_failure_or_no_functions_returns_a_reason(self):
        for source in ('fn broken() {', '// no functions', None):
            with self.subTest(source=source):
                selected = select_core_function(source)
                self.assertIsNone(selected['function'])
                self.assertTrue(selected['reason'])


if __name__ == '__main__':
    unittest.main()
