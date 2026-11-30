"""Unit tests for deterministic main() core-logic extraction and &str output lifting."""
import tempfile
import unittest
from pathlib import Path

from Carina_B.carina_b.function_scope import separate_main
from Carina_B.carina_b.main_lifting import CORE_FUNCTION, extract_main_core
from Carina_B.carina_b.output_lifting import prepare_output_trace
from Carina_B.carina_b.output_support import materialize_output_support
from Carina_B.carina_b.verifier import RustVerifier, compose_verus, discover_verus


RUN9_SOURCE = '''fn serial(y:u32, m:u32, d:u32) -> u32 {
    d+m*30+y*30*12
}

fn main() {
    let mut buf = String::new();
    std::io::stdin().read_line(&mut buf).unwrap();
    let mut iter = buf.split('/');
    let y: u32 = iter.next().unwrap().parse().unwrap();
    let m: u32 = iter.next().unwrap().parse().unwrap();
    let d: u32 = iter.next().unwrap().trim().parse().unwrap();

    let heisei = serial(2019, 4, 30);

    let ans = if serial(y, m, d) <= heisei {
        "heisei"
    }
    else {
        "TBD"
    };

    println!("{}", ans);
}
'''

PRINT_MAIN = '''fn main() {
    let mut input = String::new();
    std::io::stdin().read_line(&mut input).unwrap();
    let v: Vec<i64> = input.split_whitespace().map(|value| value.parse().unwrap()).collect();
    OUTPUT
}
'''
SUM_HELPER = 'fn solve(a: i64, b: i64) -> i64 { a + b }\n'


class MainLiftingTests(unittest.TestCase):
    def test_extracts_core_after_stdin_prefix_on_run9_and_lifts_str_output(self):
        plan = extract_main_core(RUN9_SOURCE)
        self.assertTrue(plan.active)
        self.assertEqual(plan.core_function, CORE_FUNCTION)
        self.assertEqual([p['name'] for p in plan.params], ['y', 'm', 'd'])
        self.assertEqual([p['type'] for p in plan.params], ['u32', 'u32', 'u32'])
        self.assertIn('fn _carina_core(y: u32, m: u32, d: u32)', plan.source)
        self.assertIn('_carina_core(y, m, d);', plan.source)

        scope = separate_main(plan.source)
        self.assertEqual([fn['name'] for fn in scope.functions], ['serial', '_carina_core'])
        trace = prepare_output_trace(scope.proof_source)
        self.assertTrue(trace.active)
        self.assertIn('_carina_core', trace.functions)
        self.assertIn('_carina_output::render(', trace.source)

    def test_stays_inactive_when_main_has_no_stdin_io(self):
        simple = 'fn solve(x: i32) -> i32 { x + 1 }\nfn main() { let _ = solve(1); }\n'
        plan = extract_main_core(simple)
        self.assertFalse(plan.active)
        self.assertEqual(plan.source, simple)

    def test_single_print_of_existing_helper_on_parsed_elements_stays_in_main(self):
        source = SUM_HELPER + PRINT_MAIN.replace('OUTPUT', 'println!("{}", solve(v[0], v[1]));')
        plan = extract_main_core(source)
        self.assertFalse(plan.active)
        self.assertEqual(plan.source, source)
        self.assertEqual([fn['name'] for fn in separate_main(plan.source).functions], ['solve'])

    def test_single_print_with_computation_or_changed_format_gets_lifted(self):
        for helper, statement in (
            ('', 'println!("{}", v[0] + v[1]);'),
            (SUM_HELPER, 'println!("{}", solve(v[0], v[1]) + 1);'),
            (SUM_HELPER, 'println!("{}", solve(v[0] + 1, v[1]));'),
            (SUM_HELPER, 'println!("answer: {}", solve(v[0], v[1]));'),
        ):
            with self.subTest(statement=statement):
                plan = extract_main_core(helper + PRINT_MAIN.replace('OUTPUT', statement))
                self.assertTrue(plan.active)
                self.assertEqual(plan.params, [{'name': 'v', 'type': 'Vec<i64>', 'mut': False}])
                scope = separate_main(plan.source)
                self.assertIn(statement, scope.proof_source)
                self.assertIn('_carina_core(v);', scope.main_source)
                trace = prepare_output_trace(scope.proof_source)
                self.assertIn(CORE_FUNCTION, trace.functions)

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_lifted_run9_core_and_str_output_verifies_in_verus(self):
        plan = extract_main_core(RUN9_SOURCE)
        scope = separate_main(plan.source)
        trace = prepare_output_trace(scope.proof_source)
        self.assertTrue(trace.active)
        spec = {'functions': [
            {
                'name': 'serial',
                'spec': '',
                'contract': 'requires y <= 3000, m <= 12, d <= 31, ensures result == d + m * 30 + y * 30 * 12,',
                'attributes': [],
            },
            {
                'name': '_carina_core',
                'spec': '',
                'contract': 'requires y == 2019, 1 <= m <= 12, 1 <= d <= 31,',
                'attributes': [],
            },
        ]}
        unit = compose_verus(plan.source, spec, exclude_main=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / 'verification.rs'
            materialize_output_support(target, unit)
            target.write_text(unit, encoding='utf-8')
            result = RustVerifier(timeout=60).verify(target, root)
            self.assertEqual(result['status'], 'proved', result)


if __name__ == '__main__':
    unittest.main()
