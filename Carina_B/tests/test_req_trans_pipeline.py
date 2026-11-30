"""Persist and select requirement back-translations with recorded model output."""
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.cli import main
from Carina_B.carina_b.config import RunConfig, config_scope
from Carina_B.carina_b.dataset import Sample
from Carina_B.carina_b.pipeline import run_stage
from Carina_B.carina_b.storage import read_json, write_json
from Carina_B.tests.test_req_trans import RecordedClient


class ReqTransPipelineTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.out = self.root / 'run1'
        self.sample = Sample('translation-fixture', 'Original prose must stay local.',
                             'fn solve(x: i32) -> i32 { x + 2 }\nfn main() {}',
                             str(self.root / 'case.json'), 0,
                             {'correctness': False, 'status': 'Wrong Answer'})
        self.spec = {'functions': [{
            'name': 'solve',
            'spec': 'pub open spec fn successor(x: int) -> int { x + 1 }',
            'contract': 'requires 0 <= x < 10, ensures result == _carina_spec_solve::successor(x as int),',
            'attributes': [],
            'concept_mapping': [
                {'concept': '输入整数', 'spec_symbols': ['successor.x']},
                {'concept': '输入的后继', 'spec_symbols': ['successor.result']},
            ],
        }]}
        self.client = RecordedClient()
        configuration = config_scope(RunConfig(repair_iterations=0, req_round2_enabled=False))
        configuration.__enter__()
        self.addCleanup(configuration.__exit__, None, None, None)

    def prepare(self, filename='spec_round2.json'):
        write_json(self.out / 'agent2' / filename, self.spec)
        write_json(self.out / 'agent1/req.json', {'requirement': self.sample.description})
        (self.out / 'agent2/verification.rs').write_text(self.sample.code, encoding='utf-8')

    def test_stage_persists_translation_with_source_and_does_not_regenerate_upstream(self):
        self.prepare()
        before = {path.relative_to(self.out): path.read_bytes()
                  for stage in ('agent1', 'agent2') for path in (self.out / stage).rglob('*')
                  if path.is_file()}
        result = run_stage('agent4', self.sample, self.out, self.client)
        self.assertEqual(result['requirement'], self.client.response['requirement'])
        self.assertEqual(read_json(self.out / 'agent4/req.json'), result)
        self.assertEqual((self.out / 'agent4/requirement.md').read_text(), result['requirement'] + '\n')
        self.assertEqual(result['sample_id'], self.sample.sample_id)
        self.assertEqual(result['source_spec'], 'agent2/spec_round2.json')
        self.assertEqual(read_json(self.out / '.debug/stages.json')['agent4']['status'], 'complete')
        self.assertEqual({path: (self.out / path).read_bytes() for path in before}, before)
        payload = self.client.calls[0]['payload']
        self.assertEqual(payload['functions'][0]['signature'], 'fn solve(x: i32) -> (result: i32)')
        self.assertIn(self.spec['functions'][0]['spec'], payload['functions'][0]['spec'])
        self.assertTrue(payload['functions'][0]['spec'].startswith('mod _carina_spec_solve {'))
        self.assertEqual(payload['functions'][0]['concept_mapping'],
                         self.spec['functions'][0]['concept_mapping'])
        self.assertNotIn('Original prose', str(payload))
        self.assertNotIn('Wrong Answer', str(payload))
        self.assertNotIn('x + 2', str(payload))

    def test_checkpoint_tracks_the_selected_contract_instead_of_reusing_stale_translation(self):
        self.prepare()
        run_stage('agent4', self.sample, self.out, self.client)
        with config_scope(RunConfig(repair_iterations=0, reuse_cache=True)):
            run_stage('agent4', self.sample, self.out, self.client)
        self.assertEqual(len(self.client.calls), 1)
        self.spec['functions'][0]['contract'] = 'requires 0 <= x < 10, ensures result == x + 3,'
        write_json(self.out / 'agent2/spec_round2.json', self.spec)
        self.client.response = {'requirement': '1. 输入为零到九的整数。\n2. 返回输入与三的和。'}
        result = run_stage('agent4', self.sample, self.out, self.client)
        self.assertEqual(len(self.client.calls), 2)
        self.assertIn('x + 3', self.client.calls[-1]['payload']['functions'][0]['contract'])
        self.assertEqual(result['requirement'], self.client.response['requirement'])

    def test_repeating_a_completed_translation_requests_a_new_result_by_default(self):
        self.prepare()
        run_stage('agent4', self.sample, self.out, self.client)
        before = (self.out / 'agent2/spec_round2.json').read_bytes()
        self.client.response = {'requirement': '1. 输入范围是零到九。\n2. 输出为输入的后继。'}
        result = run_stage('agent4', self.sample, self.out, self.client)
        self.assertEqual(len(self.client.calls), 2)
        self.assertEqual(self.client.calls[0]['payload'], self.client.calls[1]['payload'])
        self.assertEqual(result['requirement'], self.client.response['requirement'])
        self.assertEqual((self.out / 'agent2/spec_round2.json').read_bytes(), before)

    def test_saved_mapping_change_refreshes_translation_without_regenerating_agent2(self):
        self.prepare()
        run_stage('agent4', self.sample, self.out, self.client)
        self.spec['functions'][0]['concept_mapping'][0]['concept'] = '待计算后继的输入整数'
        write_json(self.out / 'agent2/spec_round2.json', self.spec)
        saved = (self.out / 'agent2/spec_round2.json').read_bytes()
        run_stage('agent4', self.sample, self.out, self.client)
        self.assertEqual(len(self.client.calls), 2)
        self.assertEqual([call['stage'] for call in self.client.calls], ['agent4-req-trans'] * 2)
        self.assertEqual(self.client.calls[-1]['payload']['functions'][0]['concept_mapping'],
                         read_json(self.out / 'agent2/spec_round2.json')['functions'][0]['concept_mapping'])
        self.assertEqual((self.out / 'agent2/spec_round2.json').read_bytes(), saved)

    def test_different_model_does_not_reuse_a_previous_models_translation(self):
        self.prepare()
        run_stage('agent4', self.sample, self.out, self.client)
        self.client.model = 'another-translation-test-client'
        self.client.response = {'requirement': '1. 输入范围为零到九。\n2. 输出比输入大一的整数。'}
        result = run_stage('agent4', self.sample, self.out, self.client)
        self.assertEqual(len(self.client.calls), 2)
        self.assertEqual(result['requirement'], self.client.response['requirement'])

    def test_default_prefers_ex1_when_present_while_explicit_spec_can_select_agent2(self):
        self.prepare()
        changed = {'functions': [{**self.spec['functions'][0], 'contract': 'ensures result == x + 2,'}]}
        ex1_path = self.out / 'agent3/EX1/spec.json'
        write_json(ex1_path, changed)
        result = run_stage('agent4', self.sample, self.out, self.client)
        self.assertEqual(self.client.calls[-1]['payload']['functions'][0]['contract'],
                         changed['functions'][0]['contract'])
        self.assertEqual(result['source_spec'], 'agent3/EX1/spec.json')
        agent2_path = self.out / 'agent2/spec_round2.json'
        explicit = run_stage('agent4', self.sample, self.out, self.client, translation_spec=agent2_path)
        self.assertEqual(self.client.calls[-1]['payload']['functions'][0]['contract'],
                         self.spec['functions'][0]['contract'])
        self.assertEqual(explicit['source_spec'], 'agent2/spec_round2.json')

    def test_legacy_spec_filename_is_supported(self):
        del self.spec['functions'][0]['concept_mapping']
        self.prepare('spec.json')
        result = run_stage('agent4', self.sample, self.out, self.client)
        self.assertEqual(result['source_spec'], 'agent2/spec.json')
        self.assertNotIn('concept_mapping', self.client.calls[0]['payload']['functions'][0])

    def test_missing_spec_records_failure_without_requesting_translation(self):
        with self.assertRaises(ValueError):
            run_stage('agent4', self.sample, self.out, self.client)
        self.assertEqual(self.client.calls, [])
        self.assertFalse((self.out / 'agent4/req.json').is_file())
        self.assertEqual(read_json(self.out / '.debug/stages.json')['agent4']['status'], 'failed')

    def test_cli_dispatches_optional_specification_path_to_agent4(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        specification = self.out / 'agent3/EX1/spec.json'
        with patch('Carina_B.carina_b.cli.load_config', return_value=RunConfig()), \
                patch('Carina_B.carina_b.cli.select_sample', return_value=self.sample), \
                patch('Carina_B.carina_b.cli.find_run', return_value=self.out), \
                patch('Carina_B.carina_b.cli.run_stage', return_value={
                    'sample_id': self.sample.sample_id, 'source_spec': 'agent3/EX1/spec.json',
                    **self.client.response}) as stage, \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(['agent4', '--spec', str(specification)])
        self.assertEqual((code, stderr.getvalue()), (0, ''))
        stage.assert_called_once_with('agent4', self.sample, self.out, translation_spec=specification)


if __name__ == '__main__':
    unittest.main()
