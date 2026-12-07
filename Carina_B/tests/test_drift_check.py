"""Unit tests for Agent5 semantic drift analysis and pipeline/CLI integration."""
import contextlib
import copy
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.arifact.agent.Agent5_DriftCheck.agent import DriftCheckAgent, validate_drift_analysis
from Carina_B.carina_b.cli import main
from Carina_B.carina_b.config import RunConfig, config_scope
from Carina_B.carina_b.dataset import Sample
from Carina_B.carina_b.drift_check import drift_input, render_drift_markdown
from Carina_B.carina_b.llm import LLMError
from Carina_B.carina_b.pipeline import run_stage
from Carina_B.carina_b.storage import read_json, write_json


class RecordedDriftClient:
    model = 'drift-test-client'

    def __init__(self, response=None):
        self.response = response if response is not None else {
            'verdict': 'inconsistent',
            'summary': '最终规约将实数除法改为整数除法，导致非 3 倍数输入结果偏移。',
            'differences': [{
                'id': 'D1',
                'category': 'algorithm_mismatch',
                'severity': 'high',
                'baseline_behavior': '按实数计算 (L / 3)^3',
                'final_behavior': '按整数除法计算 (l / 3)^3',
                'spec_evolution': 'optimal_side 从 (l as real) / 3.0 改为 (l / 3) as real',
                'likely_cause': 'implementation_bug',
                'test_hint': {
                    'target_condition': '选择不能被 3 整除的合法整数 L',
                    'suggested_inputs': ['L = 1', 'L = 4'],
                },
            }],
        }
        self.calls = []

    def complete_json(self, stage, sample_id, prompt, payload, validator, schema):
        self.calls.append({'stage': stage, 'sample_id': sample_id,
                           'prompt': prompt, 'payload': copy.deepcopy(payload), 'schema': schema})
        result = copy.deepcopy(self.response)
        validator(result)
        return result


class DriftCheckTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.out = self.root / 'run14'
        self.sample = Sample(
            's718255614',
            'The original statement allows every integer from 1 to 1000.',
            'fn solve(l: i64) -> i64 {\n    let a = l / 3;\n    a * a * a\n}\nfn main() {}\n',
            str(self.root / 'case.json'),
            0,
            {'correctness': False, 'status': 'Wrong Answer'},
        )
        self.initial_spec = {'functions': [{
            'name': 'solve',
            'spec': 'pub open spec fn optimal_side(l: int) -> real { (l as real) / 3.0 }',
            'contract': 'requires 1 <= l <= 1000, ensures result as real == _carina_spec_solve::optimal_side(l as int),',
            'attributes': [],
            'concept_mapping': [{'concept': '输入整数 L', 'spec_symbols': ['l']}],
        }]}
        self.final_spec = {'functions': [{
            'name': 'solve',
            'spec': 'pub open spec fn optimal_side(l: int) -> real { (l / 3) as real }',
            'contract': 'requires 1 <= l <= 1000, ensures result as real == _carina_spec_solve::optimal_side(l as int),',
            'attributes': [],
            'concept_mapping': [{'concept': '输入整数 L', 'spec_symbols': ['l']}],
        }]}
        configuration = config_scope(RunConfig(repair_iterations=0, req_round2_enabled=False))
        configuration.__enter__()
        self.addCleanup(configuration.__exit__, None, None, None)

    def prepare(self):
        write_json(self.out / 'agent1/req.json', {
            'sample_id': self.sample.sample_id,
            'requirement': '1. 输入整数 L 满足 1 <= L <= 1000。\n2. 返回 (L / 3)^3 的实数结果。',
            'original_requirement': self.sample.description,
            'correctness': False,
        })
        write_json(self.out / 'agent2/spec_round2.json', self.initial_spec)
        write_json(self.out / 'agent3/EX1/spec.json', self.final_spec)
        write_json(self.out / 'agent4/req.json', {
            'sample_id': self.sample.sample_id,
            'requirement': '1. 输入整数 l 满足 1 <= l <= 1000。\n2. 返回 (l / 3)^3（整数除法）。',
            'source_spec': 'agent3/EX1/spec.json',
        })

    def test_drift_input_uses_agent4_source_spec_and_hides_source_body_and_labels(self):
        self.prepare()
        materials, sources = drift_input(self.out, self.sample.code)
        self.assertEqual(sources, {
            'baseline_requirement': 'agent1/req.json',
            'initial_spec': 'agent2/spec_round2.json',
            'final_spec': 'agent3/EX1/spec.json',
            'translated_requirement': 'agent4/req.json',
        })
        self.assertIn('(l as real) / 3.0', materials['baseline']['functions'][0]['spec'])
        self.assertIn('(l / 3) as real', materials['final']['functions'][0]['spec'])
        self.assertEqual(materials['baseline']['original_requirement'], self.sample.description)
        for hidden in ('let a = l / 3', 'Wrong Answer', self.sample.sample_id):
            self.assertNotIn(hidden, str(materials))

    def test_agent5_receives_original_round1_even_after_manual_spec_sync(self):
        self.prepare()
        original_round1 = {
            'spec': 'spec fn target(x: int) -> int { x }',
            'contract': 'requires 1 <= {{input}} <= 1000, ensures {{result}} == {{input}},',
            'concept_mapping': [{'concept': '输入', 'spec_symbols': ['input'], 'label': 'SECRET_LABEL'}],
            'annotations': [{'kind': 'proof', 'text': 'assert({{input}} >= 1);', 'description': '输入范围',
                             'implementation': 'SECRET_BODY'}],
            'correctness': False,
        }
        generated = '.debug/spec_sync/generated_spec_round1.json'
        write_json(self.out / generated, original_round1)
        write_json(self.out / 'agent2/spec_round1.json', {**original_round1, 'contract': 'ensures true,'})

        client = RecordedDriftClient()
        result = run_stage('agent5', self.sample, self.out, client)
        baseline = client.calls[0]['payload']['baseline']
        self.assertEqual(baseline['original_requirement'], self.sample.description)
        self.assertEqual(baseline['round1_spec'], {
            'spec': original_round1['spec'], 'contract': original_round1['contract'],
            'concept_mapping': [{'concept': '输入', 'spec_symbols': ['input']}],
            'annotations': [{'kind': 'proof', 'text': 'assert({{input}} >= 1);', 'description': '输入范围'}],
        })
        self.assertEqual(result['sources']['round1_spec'], generated)
        self.assertIn(generated, (self.out / 'agent5/drift.md').read_text(encoding='utf-8'))

    def test_agent5_receives_goal_rewrites_and_current_proof_text(self):
        self.prepare()
        rewrite = {'target': 'annotation:0', 'kind': 'proof', 'status': 'bound',
                   'site': 'solve.entry', 'rewritten_template': 'assert(l >= 1);'}
        for relative, annotation in (
            ('agent2/spec_round2.json', 'assert(l >= 1);'),
            ('agent3/EX1/spec.json', 'assert(l >= 2);'),
        ):
            path = self.out / relative
            saved = read_json(path)
            saved['functions'][0].update(
                goals=[{**rewrite, 'template': 'assert({{l}} >= 1);'}],
                annotations=[{'site': 'solve.entry', 'kind': 'proof', 'text': annotation}],
                binding={'bindings': [], 'locations': [], 'spec': 'duplicate helper text'},
            )
            write_json(path, saved)

        client = RecordedDriftClient()
        run_stage('agent5', self.sample, self.out, client)
        payload = client.calls[0]['payload']
        initial = payload['baseline']['functions'][0]
        final = payload['final']['functions'][0]
        self.assertEqual(initial['goals'], [rewrite])
        self.assertEqual(initial['annotations'][0]['text'], 'assert(l >= 1);')
        self.assertEqual(final['annotations'][0]['text'], 'assert(l >= 2);')
        self.assertNotIn('spec', initial['binding'])

    def test_validator_rejects_malformed_or_empty_inconsistent_reports(self):
        with self.assertRaises(ValueError):
            validate_drift_analysis({'verdict': 'inconsistent', 'summary': 'bad', 'differences': []})
        with self.assertRaises(ValueError):
            validate_drift_analysis({'verdict': 'unknown', 'summary': 'bad', 'differences': []})
        # Consistent with empty differences is valid.
        validate_drift_analysis({'verdict': 'consistent', 'summary': '无实质语义偏移。', 'differences': []})

    def test_agent5_stage_persists_json_and_markdown_and_updates_result_artifacts(self):
        self.prepare()
        client = RecordedDriftClient()
        result = run_stage('agent5', self.sample, self.out, client)
        self.assertEqual(result['verdict'], 'inconsistent')
        self.assertEqual(result['sources']['final_spec'], 'agent3/EX1/spec.json')
        self.assertEqual(read_json(self.out / 'agent5/drift.json'), result)
        markdown = (self.out / 'agent5/drift.md').read_text(encoding='utf-8')
        self.assertIn('Agent5 需求偏移分析报告', markdown)
        self.assertIn('D1', markdown)
        self.assertIn('L = 1', markdown)
        summary = read_json(self.out / 'result.json')
        self.assertEqual(summary['artifacts']['drift_report'], 'agent5/drift.md')
        self.assertEqual(summary['artifacts']['drift_json'], 'agent5/drift.json')
        self.assertEqual(client.calls[0]['stage'], 'agent5-drift-check')

    def test_missing_agent4_fails_before_calling_llm(self):
        self.prepare()
        (self.out / 'agent4/req.json').unlink()
        client = RecordedDriftClient()
        with self.assertRaises(ValueError):
            run_stage('agent5', self.sample, self.out, client)
        self.assertEqual(client.calls, [])

    def test_agent5_cli_dispatches_optional_spec(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        spec_path = self.out / 'agent3/EX1/spec.json'
        canned = {
            'sample_id': self.sample.sample_id,
            'verdict': 'inconsistent',
            'summary': '存在算法偏移。',
            'differences': [{'id': 'D1'}],
            'sources': {'final_spec': 'agent3/EX1/spec.json'},
        }
        with patch('Carina_B.carina_b.cli.load_config', return_value=RunConfig()), \
                patch('Carina_B.carina_b.cli.select_sample', return_value=self.sample), \
                patch('Carina_B.carina_b.cli.find_run', return_value=self.out), \
                patch('Carina_B.carina_b.cli.run_stage', return_value=canned) as stage, \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(['agent5', '--spec', str(spec_path)])
        self.assertEqual((code, stderr.getvalue()), (0, ''))
        stage.assert_called_once_with('agent5', self.sample, self.out, translation_spec=spec_path)

    def test_render_markdown_for_consistent_report(self):
        text = render_drift_markdown({'verdict': 'consistent', 'summary': '一致', 'differences': []})
        self.assertIn('基本一致', text)
        self.assertIn('未发现实质语义偏移', text)

    def test_drift_input_prefers_saved_generated_baseline_when_agent2_was_edited(self):
        self.prepare()
        write_json(self.out / '.debug/spec_sync/generated_spec_round2.json', self.initial_spec)
        write_json(self.out / 'agent2/spec_round2.json', self.final_spec)
        write_json(self.out / 'agent4/req.json', {
            'sample_id': self.sample.sample_id,
            'requirement': '1. 输入整数 l 满足 1 <= l <= 1000。\n2. 返回 (l / 3)^3（整数除法）。',
            'source_spec': 'agent2/spec_round2.json',
        })
        materials, sources = drift_input(self.out, self.sample.code)
        self.assertEqual(sources['initial_spec'], '.debug/spec_sync/generated_spec_round2.json')
        self.assertEqual(sources['final_spec'], 'agent2/spec_round2.json')
        self.assertIn('(l as real) / 3.0', materials['baseline']['functions'][0]['spec'])
        self.assertIn('(l / 3) as real', materials['final']['functions'][0]['spec'])


if __name__ == '__main__':
    unittest.main()
