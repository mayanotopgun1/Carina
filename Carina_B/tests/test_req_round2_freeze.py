"""Round2 remains available, while normal execution spends only one Req call."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.arifact.agent.Agent1_ReqGen.agent import PROMPT1, SCHEMA1, ReqAgent
from Carina_B.carina_b.config import ConfigError, RunConfig, config_scope, load_config
from Carina_B.carina_b.dataset import Sample
from Carina_B.carina_b.pipeline import resources, run_pipeline, run_stage
from Carina_B.carina_b.storage import checkpoint, initialize_run, read_json
from Carina_B.tests.test_pipeline import RecordedClient, recorded_verifier


class ReqRound2FreezeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.run = self.root / 'run1'
        self.sample = Sample('req-freeze-fixture', 'For 0 <= x < 10, return x + 1.',
                             'fn solve(x: i32) -> i32 { x + 1 }\nfn main() {}',
                             str(self.root / 'sample.json'), 0, {'correctness': False}, 'solve')
        self.client = RecordedClient()
        configuration = config_scope(RunConfig(repair_iterations=0))
        configuration.__enter__()
        self.addCleanup(configuration.__exit__, None, None, None)

    def test_configuration_defaults_to_frozen_and_can_explicitly_restore_round2(self):
        self.assertFalse(RunConfig().req_round2_enabled)
        path = self.root / 'run.config'
        self.assertFalse(load_config(path).req_round2_enabled)
        path.write_text('[agent1]\nround2_enabled=true\n')
        self.assertTrue(load_config(path).req_round2_enabled)
        path.write_text('[agent1]\nround2_enabled=false\n')
        self.assertFalse(load_config(path).req_round2_enabled)
        path.write_text('[agent1]\nround2_enabled=maybe\n')
        with self.assertRaisesRegex(ConfigError, 'round2_enabled'):
            load_config(path)

    def test_agent1_calls_only_round1_and_assembles_the_final_requirement_locally(self):
        result = run_stage('agent1', self.sample, self.run, self.client)
        self.assertEqual([stage for stage, _ in self.client.calls], ['agent1-req-round1'])
        first = read_json(self.run / 'agent1/req_round1.json')
        self.assertEqual(result, first)
        self.assertEqual(read_json(self.run / 'agent1/req.json'), first)
        self.assertNotIn('functions', result)
        self.assertEqual(result['original_requirement'], self.sample.description)
        self.assertIs(result['correctness'], False)
        self.assertEqual((self.run / 'agent1/requirement.md').read_text(), first['requirement'] + '\n')
        self.assertEqual(read_json(self.run / '.debug/stages.json')['agent1']['round2'], 'frozen')
        self.assertFalse(read_json(self.run / '.debug/execution_settings.json')['agent1']['round2_enabled'])
        for stage, payload in self.client.calls:
            self.assertNotIn('correctness', json.dumps(payload))
            self.assertNotIn('sample_id', payload)
        state = read_json(self.run / '.debug/checkpoints/agent1__req_round1.json.json')
        self.assertEqual(set(state['resources_digest']), {str(PROMPT1), str(SCHEMA1)})

    def test_a_failing_round2_does_not_block_default_agent1_or_agent2(self):
        self.client.fail_round2 = True
        run_stage('agent1', self.sample, self.run, self.client)
        result = run_stage('agent2', self.sample, self.run, self.client)
        self.assertEqual([stage for stage, _ in self.client.calls],
                         ['agent1-req-round1', 'agent2-spec-round1', 'agent2-spec-round2'])
        self.assertEqual([group['name'] for group in result['functions']], ['solve'])
        self.assertTrue((self.run / 'agent2/verification.rs').is_file())

    def test_full_pipeline_uses_the_frozen_path_and_keeps_the_actual_proof_result(self):
        with patch('Carina_B.carina_b.verifier.RustVerifier.verify',
                   side_effect=recorded_verifier({'status': 'unproved'})) as verifier:
            result = run_pipeline(self.sample, self.run, self.client)
        verifier.assert_called_once()
        self.assertEqual(result['verification']['verification_outcome'], 'unproved')
        self.assertEqual([stage for stage, _ in self.client.calls],
                         ['agent1-req-round1', 'agent2-spec-round1', 'agent2-spec-round2'])

    def test_explicit_round2_stage_is_blocked_before_constructing_a_model_client(self):
        run_stage('agent1_round1', self.sample, self.run, self.client)
        with patch('Carina_B.carina_b.pipeline.create_client') as client:
            with self.assertRaisesRegex(ValueError, 'Round2 已冻结'):
                run_stage('agent1_round2', self.sample, self.run)
        client.assert_not_called()
        self.assertEqual([stage for stage, _ in self.client.calls], ['agent1-req-round1'])

    def test_switch_can_restore_the_existing_second_round(self):
        with config_scope(RunConfig(req_round2_enabled=True, repair_iterations=0)):
            result = run_stage('agent1', self.sample, self.run, self.client)
        self.assertEqual([stage for stage, _ in self.client.calls],
                         ['agent1-req-round1', 'agent1-req-round2'])
        self.assertIn('functions', result)
        self.assertEqual([group['name'] for group in result['functions']], ['solve', 'main'])
        self.assertTrue(read_json(self.run / '.debug/execution_settings.json')['agent1']['round2_enabled'])

    def test_historical_full_requirement_is_readable_when_round2_is_now_frozen(self):
        with config_scope(RunConfig(req_round2_enabled=True, repair_iterations=0)):
            run_stage('agent1', self.sample, self.run, self.client)
        calls = list(self.client.calls)
        run_stage('agent2', self.sample, self.run, self.client)
        self.assertEqual(self.client.calls[:len(calls)], calls)
        self.assertEqual(sum(stage == 'agent1-req-round2' for stage, _ in self.client.calls), 1)

    def test_freezing_round2_preserves_existing_agent2_edits_when_requirement_is_unchanged(self):
        with config_scope(RunConfig(req_round2_enabled=True, repair_iterations=0)):
            run_stage('agent1', self.sample, self.run, self.client)
            run_stage('agent2', self.sample, self.run, self.client)
        source = self.run / 'agent2/verification.rs'
        source.write_bytes(source.read_bytes() + b'\n// retained review edit\n')
        original = source.read_bytes()
        specification = (self.run / 'agent2/spec_round2.json').read_bytes()
        self.client.calls.clear()
        run_stage('agent1', self.sample, self.run, self.client)
        self.assertEqual([stage for stage, _ in self.client.calls], ['agent1-req-round1'])
        self.assertNotIn('functions', read_json(self.run / 'agent1/req.json'))
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual((self.run / 'agent2/spec_round2.json').read_bytes(), specification)

    def test_legacy_round1_checkpoint_migrates_without_an_additional_model_request(self):
        initialize_run(self.run, self.sample)
        first = ReqAgent(self.client).round1(self.sample.agent_input())
        inputs = {'sample_id': self.sample.sample_id, 'description': self.sample.description,
                  'llm': {'model': self.client.model}}
        checkpoint(self.run, self.run / 'agent1/req_round1.json', inputs,
                   lambda: first, resources('Agent1_ReqGen'))
        calls = list(self.client.calls)
        run_stage('agent1', self.sample, self.run, self.client)
        self.assertEqual(self.client.calls, calls)
        state = read_json(self.run / '.debug/checkpoints/agent1__req_round1.json.json')
        self.assertEqual(set(state['resources_digest']), {str(PROMPT1), str(SCHEMA1)})


if __name__ == '__main__':
    unittest.main()
