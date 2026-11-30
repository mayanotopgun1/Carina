"""Unit tests for the complete verdict taxonomy, Agent7 refinement, and MCC summary."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from Carina_B.carina_b.refinement import run_refinement
from Carina_B.carina_b.storage import read_json, write_json
from Carina_B.carina_b.test_execution import discover_rustc
from Carina_B.carina_b.verdict import compute_final_verdict, is_case3_candidate
from Carina_B.tools.eval_mcc import _summarize


class VerdictTaxonomyTests(unittest.TestCase):
    def test_all_eight_canonical_categories_and_guardrails(self):
        # ① Proved + consistent -> consistent
        v1 = compute_final_verdict({
            'verification': {'status': 'proved', 'binding_coverage': {'complete': True, 'unbound': []}},
            'drift': {'verdict': 'consistent'},
            'test_verification': {'outcome': 'skipped'},
        })
        self.assertEqual((v1['verdict'], v1['category']), ('consistent', 'case_1_proved_consistent'))

        # Guardrail: Proved with unbound goal MUST NOT be consistent
        v_unbound = compute_final_verdict({
            'verification': {'status': 'proved', 'binding_coverage': {'complete': False, 'unbound': ['x']}},
            'drift': {'verdict': 'consistent'},
            'test_verification': {'outcome': 'skipped'},
        })
        self.assertEqual((v_unbound['verdict'], v_unbound['category']), ('unknown', 'case_5b_unproved_untested'))

        # Guardrail (run2 regression): spec_error + drift=consistent + test=skipped MUST be unknown
        v_run2 = compute_final_verdict({
            'verification': {'status': 'spec_error'},
            'drift': {'verdict': 'consistent'},
            'test_verification': {'outcome': 'skipped'},
        })
        self.assertEqual((v_run2['verdict'], v_run2['category']), ('unknown', 'case_5b_unproved_untested'))

        # ② Proved + drift=inconsistent + counterexample_found -> inconsistent
        v2 = compute_final_verdict({
            'verification': {'status': 'unproved'},
            'cheat_verification': {'status': 'proved'},
            'drift': {'verdict': 'inconsistent'},
            'test_verification': {'outcome': 'counterexample_found'},
        })
        self.assertEqual((v2['verdict'], v2['category']), ('inconsistent', 'case_2_proved_counterexample'))

        # ③a Proved + no_counterexample + Agent7 counterexample_found -> inconsistent
        base_case3 = {
            'verification': {'status': 'unproved'},
            'cheat_verification': {'status': 'proved'},
            'drift': {'verdict': 'inconsistent'},
            'test_verification': {'outcome': 'no_counterexample'},
        }
        self.assertTrue(is_case3_candidate(base_case3))
        v3a = compute_final_verdict({**base_case3, 'refinement': {'status': 'counterexample_found'}})
        self.assertEqual((v3a['verdict'], v3a['category']), ('inconsistent', 'case_3a_refined_counterexample'))

        # ③b Proved + no_counterexample + Agent7 proved_consistent -> consistent
        v3b = compute_final_verdict({**base_case3, 'refinement': {'status': 'proved_consistent'}})
        self.assertEqual((v3b['verdict'], v3b['category']), ('consistent', 'case_3b_refined_consistent'))

        # ③c Proved + no_counterexample + Agent7 unresolved -> unknown
        v3c = compute_final_verdict({**base_case3, 'refinement': {'status': 'unresolved'}})
        self.assertEqual((v3c['verdict'], v3c['category']), ('unknown', 'case_3c_refined_unknown'))

        # ④ Unproved + Best-Effort counterexample_found -> inconsistent
        v4 = compute_final_verdict({
            'verification': {'status': 'unproved'},
            'drift': {'verdict': 'inconsistent'},
            'test_verification': {'outcome': 'counterexample_found'},
        })
        self.assertEqual((v4['verdict'], v4['category']), ('inconsistent', 'case_4_unproved_counterexample'))

        # ⑤a Unproved + Best-Effort no_counterexample -> unknown
        v5a = compute_final_verdict({
            'verification': {'status': 'unproved'},
            'drift': {'verdict': 'inconsistent'},
            'test_verification': {'outcome': 'no_counterexample'},
        })
        self.assertEqual((v5a['verdict'], v5a['category']), ('unknown', 'case_5a_unproved_no_counterexample'))

    def test_eval_mcc_summarize_counts_unknown_and_categories(self):
        records = [
            {'status': 'ok', 'ground_truth_correct': True, 'final_verdict': 'consistent',
             'verdict_category': 'case_1_proved_consistent'},
            {'status': 'ok', 'ground_truth_correct': True, 'final_verdict': 'consistent',
             'verdict_category': 'case_3b_refined_consistent'},
            {'status': 'ok', 'ground_truth_correct': False, 'final_verdict': 'inconsistent',
             'verdict_category': 'case_2_proved_counterexample'},
            {'status': 'ok', 'ground_truth_correct': False, 'final_verdict': 'unknown',
             'verdict_category': 'case_5b_unproved_untested'},
        ]
        metrics = _summarize(records)
        self.assertEqual((metrics['tp'], metrics['tn'], metrics['fp'], metrics['fn']), (1, 2, 0, 0))
        self.assertEqual(metrics['unknown'], 1)
        self.assertEqual(metrics['coverage'], 0.75)
        self.assertEqual(metrics['mcc'], 1.0)
        self.assertEqual(metrics['category_counts']['case_3b_refined_consistent'], 1)

    def test_rename_run_with_verdict_preserves_numbering_and_lookup(self):
        from Carina_B.carina_b.dataset import Sample
        from Carina_B.carina_b.storage import (
            allocate_run, find_run, initialize_run, rename_run_with_verdict,
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample = Sample(sample_id='s1', row=0, dataset=str(root / 'd.jsonl'),
                            description='desc', code='fn main() {}', baseline={})
            r1 = allocate_run(root)
            self.assertEqual(r1.name, 'run1')
            initialize_run(r1, sample)
            write_json(r1 / 'result.json', {'run': str(r1)})
            renamed = rename_run_with_verdict(
                r1, {'verdict': 'consistent', 'category': 'case_3b_refined_consistent'},
                root=root,
            )
            self.assertEqual(renamed.name, 'consistent_case3b_run1')
            self.assertFalse(r1.exists())
            self.assertEqual(read_json(renamed / 'result.json')['run'], str(renamed))
            self.assertEqual(find_run(sample, root=root), renamed)
            r2 = allocate_run(root)
            self.assertEqual(r2.name, 'run2')
            r2_inc = rename_run_with_verdict(
                r2, {'verdict': 'inconsistent', 'category': 'case_2_proved_counterexample'},
                root=root,
            )
            self.assertEqual(r2_inc.name, 'inconsistent_case2_run2')
            r3 = allocate_run(root)
            self.assertEqual(r3.name, 'run3')
            r3_unk = rename_run_with_verdict(
                r3, {'verdict': 'unknown', 'category': 'case_5a_unproved_no_counterexample'},
                root=root,
            )
            self.assertEqual(r3_unk.name, 'unknown_case5a_run3')
            self.assertEqual(allocate_run(root).name, 'run4')

    def test_double_view_deduplication_and_string_literal_reveal_and_local_ghost_mut(self):
        from Carina_B.carina_b.output_lifting import prepare_output_trace
        from Carina_B.carina_b.proof_annotations import _validate_fragment
        from Carina_B.carina_b.spec_bindings import bind_specification

        # 1. Double-@ deduplication: {{result}}@ bound to result@ -> (result@), never (result@)@
        first = {
            'spec': 'pub open spec fn ok(s: Seq<u8>) -> bool { true }',
            'contract': 'ensures {{spec}}::ok({{result}}@),',
            'concept_mapping': [{'concept': '输出字节', 'spec_symbols': ['result']}],
            'annotations': [],
            'attributes': [],
        }
        bound = bind_specification(
            first,
            {'bindings': [{'symbol': 'result', 'expression': 'result@'}], 'locations': []},
            'emit', [],
        )
        self.assertNotIn('@@', bound['contract'])
        self.assertNotIn(')@', bound['contract'])
        self.assertIn('(result@)', bound['contract'])

        # 2. Auto reveal_strlit for &str literals in println!
        plan = prepare_output_trace('fn emit(b: bool) { println!("{}", if b { "Yes" } else { "No" }); }')
        self.assertIn('reveal_strlit("Yes");', plan.source)
        self.assertIn('reveal_strlit("No");', plan.source)

        # 3. Proof validator accepts local ghost mut updates and reveal calls
        _validate_fragment(
            'proof { let ghost mut acc: int = 0; acc = acc + 1; reveal_strlit("Yes"); assert(acc == 1); }',
            'proof',
        )
        _validate_fragment('reveal_strlit("No"); assert(true);', 'proof')

    def test_syntax_fix_prepass_does_not_consume_proof_iterations_and_stage_thinking_routes(self):
        import io
        import json
        from unittest.mock import patch
        from Carina_B.carina_b import llm
        from Carina_B.carina_b.cheat_repair import run_cheat_repairs
        from Carina_B.carina_b.config import RunConfig, config_scope
        from Carina_B.carina_b.verifier import compose_verus

        # Stage-adaptive thinking routing when stage_thinking=True
        with tempfile.TemporaryDirectory() as tmp:
            with config_scope(RunConfig(thinking='enabled', reasoning_effort='low', stage_thinking=True)):
                client = llm.LLMClient(
                    out_dir=Path(tmp), backend='dmx-deepseek', retries=0,
                    key_loader=lambda: 'sk-test-dummy-key',
                )
                gen_req1 = client._generation_for_stage('agent1-req-round1')
                gen_syn = client._generation_for_stage('agent3-syntax-fix')
                gen_ex1 = client._generation_for_stage('agent3-repair-EX1')
                gen_ag7 = client._generation_for_stage('agent7-tighten')
                self.assertEqual(gen_req1['thinking'], {'type': 'disabled'})
                self.assertNotIn('reasoning_effort', gen_req1)
                self.assertEqual((gen_syn['thinking'], gen_syn['reasoning_effort']),
                                 ({'type': 'enabled'}, 'low'))
                self.assertEqual((gen_ex1['thinking'], gen_ex1['reasoning_effort']),
                                 ({'type': 'enabled'}, 'low'))
                self.assertEqual((gen_ag7['thinking'], gen_ag7['reasoning_effort']),
                                 ({'type': 'enabled'}, 'low'))

        # Syntax pre-pass preserves full 2 proof rounds when initial status is spec_error
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'run1'
            (out / 'agent2').mkdir(parents=True)
            code = 'fn solve(x: u32) -> u32 {\n    x + 1\n}\n'
            spec = {'functions': [{'name': 'solve', 'spec': '', 'contract': 'ensures result > 0,', 'attributes': []}]}
            src = compose_verus(code, spec)
            (out / 'agent2/verification.rs').write_text(src, encoding='utf-8')
            (out / 'agent2/verification.log').write_text('error: syntax error\n', encoding='utf-8')
            normal = {'status': 'spec_error', 'unit': str(out / 'agent2/verification.rs'),
                      'log': str(out / 'agent2/verification.log'), 'input_modified': False}
            stages_called = []

            class DummyClient:
                model = 'dummy'
                def complete_json(self, stage, fid, sys_p, payload, validator, schema):
                    stages_called.append(stage)
                    idx = len(stages_called)
                    ans = {'functions': [{'name': 'solve', 'contract': f'ensures result >= {idx},'}],
                           'annotations': []}
                    validator(ans)
                    return ans

            statuses = iter(['unproved', 'unproved', 'proved'])

            class DummyVerifier:
                def verify(self, path, d):
                    st = next(statuses)
                    d.mkdir(parents=True, exist_ok=True)
                    (d / 'verification.log').write_text(st + '\n', encoding='utf-8')
                    return {'status': st, 'unit': str(path), 'log': str(d / 'verification.log'), 'reason': st}

            res = run_cheat_repairs(out, code, spec, normal, DummyVerifier(), DummyClient(),
                                    's1', code, max_iterations=2)
            self.assertEqual(res['status'], 'proved')
            self.assertEqual(stages_called, ['agent3-syntax-fix', 'agent3-repair-EX1', 'agent3-repair-EX1'])
            self.assertEqual(res['cheat']['syntax_fixes'], 1)
            self.assertEqual(res['cheat']['iterations'], 2)


class RefinementOrchestrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)

    def _seed_case3_run(self, raw_code: str, base_code: str) -> dict:
        write_json(self.out / 'agent1/req.json', {
            'sample_id': 's_demo',
            'original_requirement': 'Given integer x (0 <= x <= 100), return x + 1.',
            'requirement': '1. 输入整数 x 满足 0 <= x <= 100。\n2. 返回 x + 1。',
        })
        init_spec = {
            'functions': [{
                'name': 'solve',
                'spec': 'pub open spec fn expected(x: int) -> int { x + 1 }',
                'contract': 'requires 0 <= x && x <= 100,\nensures result as int == _carina_spec_solve::expected(x as int),',
                'attributes': [],
            }]
        }
        ex1_spec = {
            'functions': [{
                'name': 'solve',
                'spec': 'pub open spec fn expected(x: int) -> int { x + 1 }',
                'contract': 'requires 0 <= x && x <= 100,\nensures result >= 0,',
                'attributes': [],
            }]
        }
        write_json(self.out / 'agent2/spec_round2.json', init_spec)
        write_json(self.out / 'agent3/EX1/spec.json', ex1_spec)
        from Carina_B.carina_b.verifier import compose_verus
        ex1_unit = compose_verus(base_code, ex1_spec)
        (self.out / 'agent3/EX1').mkdir(parents=True, exist_ok=True)
        (self.out / 'agent3/EX1/verification.rs').write_text(ex1_unit, encoding='utf-8')
        write_json(self.out / 'agent5/drift.json', {
            'verdict': 'inconsistent',
            'summary': '后置条件从精确等于 x+1 弱化为仅要求非负。',
            'differences': [{
                'id': 'D1',
                'category': 'postcondition_weakened',
                'severity': 'high',
                'baseline_behavior': '返回 x + 1',
                'final_behavior': '返回任意非负整数',
                'spec_evolution': 'ensures 弱化为 result >= 0',
                'likely_cause': 'spec_limitation',
                'test_hint': {'target_condition': '检查边界值', 'suggested_inputs': ['0', '1']},
            }],
        })
        write_json(self.out / 'agent6/execution.json', {
            'outcome': 'no_counterexample',
            'reason': '首轮测试通过',
            'summary': {'total': 1, 'passed': 1, 'counterexamples': 0, 'compile_errors': 0},
            'results': [{'id': 'T1', 'stdin': '', 'stdout': '1\n'}],
        })
        return {
            'verification': {'status': 'unproved'},
            'cheat_verification': {
                'status': 'proved',
                'unit': str(self.out / 'agent3/EX1/verification.rs'),
                'binding_coverage': {'complete': True, 'all_goals_covered': True, 'unbound': []},
            },
            'drift': {'verdict': 'inconsistent'},
            'test_verification': {'outcome': 'no_counterexample'},
        }

    def test_non_case3_runs_skip_with_zero_llm_calls(self):
        client = Mock()
        verifier = Mock()
        for summary in (
            {'verification': {'status': 'proved'}, 'drift': {'verdict': 'consistent'},
             'test_verification': {'outcome': 'skipped'}},
            {'verification': {'status': 'unproved'}, 'drift': {'verdict': 'inconsistent'},
             'test_verification': {'outcome': 'no_counterexample'}},
            {'cheat_verification': {'status': 'proved'}, 'drift': {'verdict': 'inconsistent'},
             'test_verification': {'outcome': 'counterexample_found'}},
        ):
            res = run_refinement(self.out, 's_skip', 'fn solve(x: i32) -> i32 { x + 1 }',
                                 'fn solve(x: i32) -> i32 { x + 1 }', summary, verifier, client)
            self.assertEqual(res['status'], 'skipped')
            self.assertFalse(res['triggered'])
        client.complete_json.assert_not_called()
        verifier.verify.assert_not_called()

    @unittest.skipUnless(discover_rustc(), 'rustc is required for binary counterexample test')
    def test_step1_counterexample_short_circuits_in_single_llm_call(self):
        buggy_code = 'fn solve(x: i32) -> i32 { if x == 100 { 999 } else { x + 1 } }\n'
        summary = self._seed_case3_run(buggy_code, buggy_code)
        calls = []

        def complete(stage, sid, prompt, payload, validator, schema):
            calls.append(stage)
            ans = {
                'diagnosis': 'missed_witness',
                'summary': '首轮未测上界 x=100。',
                'tighten_guidance': '恢复 ensures result == x + 1。',
                'cases': [{
                    'id': 'T1',
                    'diff_id': 'D1',
                    'purpose': '测试上界 x=100',
                    'stdin': '',
                    'harness_code': 'fn main() { println!("{}", solve(100)); }',
                    'oracle': {'kind': 'tokens', 'expected': '101'},
                }],
            }
            validator(ans)
            return ans

        client = Mock()
        client.complete_json.side_effect = complete
        verifier = Mock()
        res = run_refinement(self.out, 's_demo', buggy_code, buggy_code, summary, verifier, client)
        self.assertEqual(res['status'], 'counterexample_found')
        self.assertEqual(calls, ['agent7-plan-hunt'])
        verifier.verify.assert_not_called()

    def test_step2_tighten_unproved_skips_recheck_tokens_and_returns_unresolved(self):
        good_code = 'fn solve(x: i32) -> i32 { x + 1 }\n'
        summary = self._seed_case3_run(good_code, good_code)
        calls = []

        def complete(stage, sid, prompt, payload, validator, schema):
            calls.append(stage)
            if stage == 'agent7-plan-hunt':
                ans = {
                    'diagnosis': 'over_weakened',
                    'summary': 'EX1 过度弱化了后置条件。',
                    'tighten_guidance': '恢复 result == x + 1。',
                    'cases': [],
                }
            elif stage == 'agent7-tighten':
                ans = {
                    'functions': [{
                        'name': 'solve',
                        'contract': 'requires 0 <= x && x <= 100,\nensures result as int == _carina_spec_solve::expected(x as int),',
                    }],
                    'annotations': [],
                }
            else:
                raise AssertionError('Should not invoke recheck when Verus is unproved: ' + stage)
            validator(ans)
            return ans

        client = Mock()
        client.complete_json.side_effect = complete
        verifier = Mock()
        verifier.verify.return_value = {
            'status': 'unproved', 'reason': 'postcondition not satisfied',
            'unit': '', 'log': '', 'counts': {'verified': 0, 'errors': 1},
        }
        res = run_refinement(self.out, 's_demo', good_code, good_code, summary, verifier, client,
                             max_iterations=1)
        self.assertEqual(res['status'], 'unresolved')
        self.assertEqual(calls, ['agent7-plan-hunt', 'agent7-tighten'])

    def test_step2_tighten_proved_and_rechecked_upgrades_to_proved_consistent(self):
        good_code = 'fn solve(x: i32) -> i32 { x + 1 }\n'
        summary = self._seed_case3_run(good_code, good_code)
        calls = []

        def complete(stage, sid, prompt, payload, validator, schema):
            calls.append(stage)
            if stage == 'agent7-plan-hunt':
                ans = {
                    'diagnosis': 'over_weakened',
                    'summary': 'EX1 过度弱化了后置条件。',
                    'tighten_guidance': '恢复 result == x + 1。',
                    'cases': [],
                }
            elif stage == 'agent7-tighten':
                ans = {
                    'functions': [{
                        'name': 'solve',
                        'contract': 'requires 0 <= x && x <= 100,\nensures result as int == _carina_spec_solve::expected(x as int),',
                    }],
                    'annotations': [],
                }
            elif stage == 'agent4-req-trans':
                ans = {'requirement': '1. 输入整数 x 满足 0 <= x <= 100。\n2. 返回 x + 1。'}
            elif stage == 'agent5-drift-check':
                ans = {'verdict': 'consistent', 'summary': '收紧后规约与原始需求完全等价。', 'differences': []}
            else:
                raise AssertionError('Unexpected stage: ' + stage)
            validator(ans)
            return ans

        client = Mock()
        client.complete_json.side_effect = complete
        verifier = Mock()
        verifier.verify.return_value = {
            'status': 'proved', 'reason': 'proved',
            'unit': '', 'log': '', 'counts': {'verified': 1, 'errors': 0},
        }
        res = run_refinement(self.out, 's_demo', good_code, good_code, summary, verifier, client,
                             max_iterations=1)
        self.assertEqual(res['status'], 'proved_consistent')
        self.assertEqual(calls, ['agent7-plan-hunt', 'agent7-tighten', 'agent4-req-trans', 'agent5-drift-check'])
        fv = compute_final_verdict({**summary, 'refinement': res})
        self.assertEqual((fv['verdict'], fv['category']), ('consistent', 'case_3b_refined_consistent'))


if __name__ == '__main__':
    unittest.main()
