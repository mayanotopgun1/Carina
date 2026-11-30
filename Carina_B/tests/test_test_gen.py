"""Unit tests for Agent6 targeted test generation and Rust execution."""
import contextlib
import copy
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.arifact.agent.Agent6_TestGen.agent import TestGenAgent, validate_test_suite
from Carina_B.carina_b.cli import main
from Carina_B.carina_b.config import RunConfig, config_scope
from Carina_B.carina_b.dataset import Sample
from Carina_B.carina_b.pipeline import run_stage
from Carina_B.carina_b.storage import read_json, write_json
from Carina_B.carina_b.test_execution import (
    discover_rustc, evaluate_oracle, execute_test_suite, render_test_report, test_gen_input,
)


class RecordedTestGenClient:
    model = 'testgen-test-client'

    def __init__(self, response=None):
        self.response = response if response is not None else {
            'mode': 'stdin_stdout',
            'cases': [
                {
                    'id': 'T1',
                    'diff_id': 'D1',
                    'purpose': 'L=1 不被 3 整除，检验 (1/3)^3 精度',
                    'stdin': '1\n',
                    'oracle': {'kind': 'float_tol', 'expected': '0.037037037037', 'abs_tol': 1e-6, 'rel_tol': 1e-6},
                },
                {
                    'id': 'T2',
                    'diff_id': 'D1',
                    'purpose': 'L=3 为 3 的倍数，检验正常基线',
                    'stdin': '3\n',
                    'oracle': {'kind': 'float_tol', 'expected': '1.0', 'abs_tol': 1e-6, 'rel_tol': 1e-6},
                },
            ],
        }
        self.calls = []

    def complete_json(self, stage, sample_id, prompt, payload, validator, schema):
        self.calls.append({'stage': stage, 'sample_id': sample_id,
                           'prompt': prompt, 'payload': copy.deepcopy(payload), 'schema': schema})
        result = copy.deepcopy(self.response)
        validator(result)
        return result


class TestGenTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.out = self.root / 'run14'
        self.buggy_code = (
            'fn main() {\n'
            '    let mut buf = String::new();\n'
            '    std::io::stdin().read_line(&mut buf).unwrap();\n'
            '    let l: i64 = buf.trim().parse().unwrap();\n'
            '    println!("{}", solve(l));\n'
            '}\n'
            'fn solve(l: i64) -> i64 {\n'
            '    let a = l / 3;\n'
            '    a * a * a\n'
            '}\n'
        )
        self.sample = Sample(
            's718255614',
            'Given integer L (1 <= L <= 1000), print maximum cuboid volume (L/3)^3 within 1e-6 error.',
            self.buggy_code,
            str(self.root / 'case.json'),
            0,
            {'correctness': False, 'status': 'Wrong Answer'},
        )
        configuration = config_scope(RunConfig(repair_iterations=0, req_round2_enabled=False))
        configuration.__enter__()
        self.addCleanup(configuration.__exit__, None, None, None)

    def prepare(self, verdict='inconsistent', differences=None):
        write_json(self.out / 'agent1/req.json', {
            'sample_id': self.sample.sample_id,
            'original_requirement': self.sample.description,
            'requirement': '1. 输入整数 L (1 <= L <= 1000)。\n2. 输出最大体积 (L/3)^3，误差 <= 1e-6。',
            'correctness': False,
        })
        write_json(self.out / 'agent5/drift.json', {
            'sample_id': self.sample.sample_id,
            'verdict': verdict,
            'summary': '整数除法偏移' if verdict == 'inconsistent' else '无偏移',
            'differences': differences if differences is not None else [{
                'id': 'D1',
                'category': 'algorithm_mismatch',
                'severity': 'high',
                'baseline_behavior': '实数 (L/3)^3',
                'final_behavior': '整除 (l/3)^3',
                'spec_evolution': 'l/3',
                'likely_cause': 'implementation_bug',
                'test_hint': {'target_condition': 'L % 3 != 0', 'suggested_inputs': ['1', '4']},
            }],
        })

    def test_oracle_evaluates_tokens_exact_and_float_tol(self):
        self.assertTrue(evaluate_oracle('  1   2 \n', {'kind': 'tokens', 'expected': '1 2'})[0])
        self.assertFalse(evaluate_oracle('1 3\n', {'kind': 'tokens', 'expected': '1 2'})[0])
        self.assertTrue(evaluate_oracle('hello\n', {'kind': 'exact', 'expected': 'hello'})[0])
        self.assertTrue(evaluate_oracle('1.0000001\n', {'kind': 'float_tol', 'expected': '1.0', 'abs_tol': 1e-6, 'rel_tol': 1e-6})[0])
        self.assertFalse(evaluate_oracle('0\n', {'kind': 'float_tol', 'expected': '0.037037037', 'abs_tol': 1e-6, 'rel_tol': 1e-6})[0])

    def test_validator_rejects_mismatched_mode_and_bad_float(self):
        client = RecordedTestGenClient()
        validate_test_suite(client.response, expected_mode='stdin_stdout')
        with self.assertRaises(ValueError):
            validate_test_suite(client.response, expected_mode='function_harness')
        bad = copy.deepcopy(client.response)
        bad['cases'][0]['oracle']['expected'] = 'not-a-number'
        with self.assertRaises(ValueError):
            validate_test_suite(bad, expected_mode='stdin_stdout')

    def test_input_hides_labels_and_skips_when_agent5_is_consistent(self):
        self.prepare(verdict='consistent', differences=[])
        materials, should_skip = test_gen_input(self.out, self.sample.code)
        self.assertTrue(should_skip)
        self.assertEqual(materials['mode'], 'stdin_stdout')
        self.assertNotIn('Wrong Answer', str(materials))
        self.assertNotIn('correctness', str(materials))
        client = RecordedTestGenClient()
        result = run_stage('agent6', self.sample, self.out, client)
        self.assertEqual(result['outcome'], 'skipped')
        self.assertEqual(client.calls, [])

    @unittest.skipUnless(discover_rustc(), 'rustc is not installed')
    def test_agent6_stage_compiles_and_finds_real_counterexample_on_buggy_rust(self):
        self.prepare()
        client = RecordedTestGenClient()
        result = run_stage('agent6', self.sample, self.out, client)
        self.assertEqual(result['outcome'], 'counterexample_found')
        self.assertEqual(result['summary']['total'], 2)
        self.assertEqual(result['summary']['passed'], 1)
        self.assertEqual(result['summary']['counterexamples'], 1)
        self.assertEqual(result['results'][0]['status'], 'counterexample')
        self.assertEqual(result['results'][1]['status'], 'passed')
        self.assertEqual(read_json(self.out / 'agent6/execution.json'), result)
        self.assertTrue((self.out / 'agent6/tests.json').is_file())
        report_md = (self.out / 'agent6/report.md').read_text(encoding='utf-8')
        self.assertIn('counterexample_found', report_md)
        self.assertIn('T1', report_md)
        summary = read_json(self.out / 'result.json')
        self.assertEqual(summary['artifacts']['test_report'], 'agent6/report.md')
        self.assertEqual(summary['artifacts']['test_execution'], 'agent6/execution.json')
        self.assertEqual(summary['artifacts']['generated_tests'], 'agent6/tests.json')

    @unittest.skipUnless(discover_rustc(), 'rustc is not installed')
    def test_function_harness_mode_runs_library_function_without_main(self):
        lib_code = 'fn add_one(x: i32) -> i32 { x + 2 }\n'
        suite = {
            'mode': 'function_harness',
            'cases': [{
                'id': 'T1',
                'diff_id': 'D1',
                'purpose': '检查 add_one(3) == 4',
                'stdin': '',
                'harness_code': 'fn main() { println!("{}", add_one(3)); }',
                'oracle': {'kind': 'tokens', 'expected': '4'},
            }],
        }
        execution = execute_test_suite(lib_code, suite)
        self.assertEqual(execution['outcome'], 'counterexample_found')
        self.assertEqual(execution['results'][0]['stdout'].strip(), '5')
        self.assertIn('T1', render_test_report(execution))

    def test_cli_dispatches_agent6(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        canned = {
            'sample_id': self.sample.sample_id,
            'outcome': 'counterexample_found',
            'reason': '发现反例',
            'summary': {'total': 1, 'passed': 0, 'counterexamples': 1, 'compile_errors': 0},
        }
        with patch('Carina_B.carina_b.cli.load_config', return_value=RunConfig()), \
                patch('Carina_B.carina_b.cli.select_sample', return_value=self.sample), \
                patch('Carina_B.carina_b.cli.find_run', return_value=self.out), \
                patch('Carina_B.carina_b.cli.run_stage', return_value=canned) as stage, \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(['agent6'])
        self.assertEqual((code, stderr.getvalue()), (0, ''))
        stage.assert_called_once_with('agent6', self.sample, self.out)

    @unittest.skipUnless(discover_rustc(), 'rustc is not installed')
    def test_analyze_pipeline_best_effort_runs_agent4_5_6_using_latest_ex1_spec_even_when_unproved(self):
        from Carina_B.carina_b.pipeline import run_pipeline

        class EndToEndClient:
            model = 'e2e-test-client'

            def __init__(self):
                self.calls = []

            def complete_json(self, stage, sample_id, prompt, payload, validator, schema):
                self.calls.append((stage, copy.deepcopy(payload)))
                if stage == 'agent1-req-round1':
                    res = {'requirement': '1. 输入整数 L (1 <= L <= 1000)。\n2. 返回实数 (L/3)^3，误差不超过 1e-6。'}
                elif stage == 'agent2-spec-round1':
                    res = {
                        'spec': 'pub open spec fn expected(l: int) -> real { ((l as real) / 3.0real) }',
                        'contract': 'requires 1 <= {{l}} <= 1000, ensures ({{result}} as real) == {{spec}}::expected({{l}}),',
                        'concept_mapping': [
                            {'concept': '输入整数 L', 'spec_symbols': ['l']},
                            {'concept': '输出结果', 'spec_symbols': ['result']},
                        ],
                        'annotations': [],
                        'attributes': [],
                    }
                elif stage == 'agent2-spec-round2':
                    name = payload['target']['name']
                    if name == 'solve':
                        res = {
                            'bindings': [
                                {'symbol': 'l', 'expression': 'l as int'},
                                {'symbol': 'result', 'expression': 'result'},
                            ],
                            'locations': [],
                            'excluded': [],
                        }
                    else:
                        res = {
                            'bindings': [
                                {'symbol': 'l', 'expression': None},
                                {'symbol': 'result', 'expression': None},
                            ],
                            'locations': [],
                            'excluded': [{'target': item['id'], 'reason': '由 solve 承担'} for item in payload['goals']],
                        }
                elif stage == 'agent3-repair-EX1':
                    res = {
                        'functions': [{
                            'name': 'solve',
                            'spec': 'pub open spec fn expected(l: int) -> real { ((l / 3) as real) }',
                        }],
                        'annotations': [],
                    }
                elif stage == 'agent4-req-trans':
                    res = {'requirement': '1. 输入整数 l (1 <= l <= 1000)。\n2. 返回整数除法 l / 3。'}
                elif stage == 'agent5-drift-check':
                    res = {
                        'verdict': 'inconsistent',
                        'summary': 'EX1 将实数除法改为整数除法。',
                        'differences': [{
                            'id': 'D1', 'category': 'algorithm_mismatch', 'severity': 'high',
                            'baseline_behavior': '实数 (L/3)^3',
                            'final_behavior': '整除 l/3',
                            'spec_evolution': 'EX1 改为 l/3',
                            'likely_cause': 'implementation_bug',
                            'test_hint': {'target_condition': 'L=1', 'suggested_inputs': ['1']},
                        }],
                    }
                elif stage == 'agent6-test-gen':
                    res = {
                        'mode': 'stdin_stdout',
                        'cases': [{
                            'id': 'T1', 'diff_id': 'D1', 'purpose': 'L=1 反例检查',
                            'stdin': '1\n',
                            'oracle': {'kind': 'float_tol', 'expected': '0.037037037037', 'abs_tol': 1e-6, 'rel_tol': 1e-6},
                        }],
                    }
                else:
                    raise AssertionError(stage)
                validator(res)
                return res

        def fake_verify(source, directory):
            directory.mkdir(parents=True, exist_ok=True)
            log = directory / 'verification.log'
            log.write_text('verification results:: 0 verified, 1 errors\n', encoding='utf-8')
            return {
                'status': 'unproved', 'reason': 'postcondition not satisfied',
                'unit': str(source), 'log': str(log), 'command': ['verus'],
                'returncode': 1, 'program_proved': False,
                'counts': {'verified': 0, 'proved': 0, 'errors': 1, 'total': 1},
            }

        client = EndToEndClient()
        run_dir = self.root / 'e2e_run'
        with patch('Carina_B.carina_b.verifier.discover_verus', return_value=['verus']), \
                patch('Carina_B.carina_b.verifier.RustVerifier.verify', side_effect=fake_verify):
            result = run_pipeline(self.sample, run_dir, client, repair_iterations=0, cheat=True, cheat_iterations=1)

        stages_called = [stage for stage, _ in client.calls]
        self.assertIn('agent3-repair-EX1', stages_called)
        self.assertIn('agent4-req-trans', stages_called)
        self.assertIn('agent5-drift-check', stages_called)
        self.assertIn('agent6-test-gen', stages_called)
        # Verify Agent4 used the latest EX1 repaired spec even though EX1 ended unproved.
        agent4_req = read_json(run_dir / 'agent4/req.json')
        self.assertEqual(agent4_req['source_spec'], 'agent3/EX1/spec.json')
        self.assertEqual(result['drift']['verdict'], 'inconsistent')
        self.assertEqual(result['test_verification']['outcome'], 'counterexample_found')


if __name__ == '__main__':
    unittest.main()
