"""Reasoning effort reaches HTTP and separates paid-response caches."""
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b import config, llm


SCHEMA = {'type': 'object', 'properties': {'kind': {'type': 'string'}},
          'required': ['kind'], 'additionalProperties': False}


def response(kind):
    return io.BytesIO(json.dumps({'choices': [{'finish_reason': 'stop',
        'message': {'content': json.dumps({'kind': kind})}}]}).encode())


class ReasoningEffortTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.file = self.root / 'run.config'
        for patcher in (patch.dict(os.environ, {}, clear=True),
                        patch.object(config, 'CONFIG_FILE', self.file)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.settings()

    def settings(self, thinking='enabled', effort='low', stage_thinking=False):
        self.file.write_text(f'[llm]\nthinking={thinking}\nreasoning_effort={effort}\n'
                             f'stage_thinking={stage_thinking}\n', encoding='utf-8')

    def client(self, backend):
        return llm.LLMClient(out_dir=self.root / backend, backend=backend, retries=0,
                             key_loader=lambda: 'sk-fake-effort-test-credential', reuse_cache=True)

    def invoke(self, client, stage='agent3-diagnose'):
        return client.complete_json(stage, 'synthetic-fixture', 'Return a JSON kind.',
                                     {'source': 'fn f() {}', 'verification_log': 'Synthetic fixture.'},
                                     schema=SCHEMA)

    def test_file_low_effort_is_sent_without_lowering_the_output_budget(self):
        for backend in ('deepseek', 'dmx-deepseek'):
            with self.subTest(backend=backend):
                client = self.client(backend)
                with patch.object(llm, 'urlopen', return_value=response('proof_completion')) as opening:
                    self.assertEqual(self.invoke(client), {'kind': 'proof_completion'})
                body = json.loads(opening.call_args.args[0].data)
                self.assertEqual(body['thinking'], {'type': 'enabled'})
                self.assertEqual(body['reasoning_effort'], 'low')
                self.assertEqual(body['max_tokens'], 32768)
                if backend == 'dmx-deepseek':
                    self.assertIs(body['enable_thinking'], True)
                trace = json.loads(next(client.trace_dir.glob('*.jsonl')).read_text().splitlines()[0])
                self.assertEqual(trace['generation']['reasoning_effort'], 'low')

    def test_environment_effort_override_separates_cache_and_keeps_each_response(self):
        for backend in ('deepseek', 'dmx-deepseek'):
            with self.subTest(backend=backend):
                low = self.client(backend)
                with patch.dict(os.environ, {'DEEPSEEK_REASONING_EFFORT': ' HIGH '}):
                    high = self.client(backend)
                self.assertNotEqual(low.cache_identity, high.cache_identity)
                with patch.object(llm, 'urlopen', side_effect=[response('proof_completion'),
                                                             response('syntax')]) as opening:
                    for client, kind in ((low, 'proof_completion'), (high, 'syntax'),
                                         (low, 'proof_completion'), (high, 'syntax')):
                        self.assertEqual(self.invoke(client), {'kind': kind})
                self.assertEqual(opening.call_count, 2)
                self.assertEqual([json.loads(call.args[0].data)['reasoning_effort']
                                  for call in opening.call_args_list], ['low', 'high'])

    def test_disabled_thinking_and_kimi_omit_the_effort_parameter(self):
        self.settings(thinking='disabled')
        for backend in ('deepseek', 'dmx-deepseek', 'kimi'):
            with self.subTest(backend=backend):
                client = self.client(backend)
                with patch.object(llm, 'urlopen', return_value=response('syntax')) as opening:
                    self.invoke(client)
                self.assertNotIn('reasoning_effort', json.loads(opening.call_args.args[0].data))
                self.assertNotIn('reasoning_effort', client.cache_identity['generation'])
        with patch.dict(os.environ, {'DEEPSEEK_REASONING_EFFORT': 'invalid'}):
            self.client('kimi')  # Another provider's setting does not affect Kimi.

    def test_disabled_global_mode_enables_low_for_agent3_repairs_and_agent7(self):
        self.settings(thinking='disabled', effort='high', stage_thinking=True)
        stages = {
            'agent3-repair-EX1': True,
            'agent3-syntax-fix': True,
            'agent7-plan-hunt': True,
            'agent7-tighten': True,
            'agent2-spec-round2': False,
            'agent4-req-trans': False,
            'agent5-drift-check': False,
        }
        for backend in ('deepseek', 'dmx-deepseek'):
            with self.subTest(backend=backend):
                client = self.client(backend)
                with patch.object(llm, 'urlopen', side_effect=lambda *a, **kw: response('syntax')) as opening:
                    for stage in stages:
                        self.invoke(client, stage)
                bodies = [json.loads(call.args[0].data) for call in opening.call_args_list]
                self.assertEqual(len(bodies), len(stages))
                for (stage, enabled), body in zip(stages.items(), bodies):
                    generation = client.cache_identity_for_stage(stage)['generation']
                    self.assertEqual(body['thinking'], {'type': 'enabled' if enabled else 'disabled'})
                    self.assertEqual(body.get('reasoning_effort'), 'low' if enabled else None)
                    self.assertEqual(body['max_tokens'], 32768)
                    self.assertEqual(generation, {key: body[key] for key in generation})
                    if backend == 'dmx-deepseek':
                        self.assertIs(body['enable_thinking'], enabled)
                with patch.dict(os.environ, {'DEEPSEEK_THINKING': 'disabled'}):
                    overridden = self.client(backend)
                self.assertEqual(overridden.cache_identity_for_stage('agent7-tighten'), overridden.cache_identity)

    def test_invalid_environment_effort_fails_before_http(self):
        for backend in ('deepseek', 'dmx-deepseek'):
            for value in ('', 'medium', 'none', 'invalid'):
                with self.subTest(backend=backend, value=value), \
                        patch.dict(os.environ, {'DEEPSEEK_REASONING_EFFORT': value}), \
                        patch.object(llm, 'urlopen') as opening:
                    with self.assertRaisesRegex(llm.LLMError, 'DEEPSEEK_REASONING_EFFORT'):
                        self.client(backend)
                    opening.assert_not_called()


if __name__ == '__main__':
    unittest.main()
