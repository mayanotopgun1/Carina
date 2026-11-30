"""Bounded generation-budget recovery without accepting truncated output."""
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from Carina_B.carina_b.config import RunConfig, config_scope
from Carina_B.carina_b.llm import LLMClient, LLMTokenLimitError


TEST_KEY = 'sk-fake-token-limit-test-credential'


def exhausted(content='', usage=None):
    envelope = {'model': 'reported-model', 'usage': usage,
                'choices': [{'finish_reason': 'length', 'message': {'content': content}}]}
    return io.BytesIO(json.dumps(envelope).encode())


def completed(value):
    return io.BytesIO(json.dumps({'model': 'reported-model', 'choices': [
        {'finish_reason': 'stop', 'message': {'content': json.dumps(value)}}]}).encode())


class TokenLimitTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = patch.dict(os.environ, {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        settings = config_scope(RunConfig(reasoning_effort='low'))
        settings.__enter__()
        self.addCleanup(settings.__exit__, None, None, None)

    def client(self, backend='deepseek', retries=2, budget=32768):
        with patch.dict(os.environ, {'DEEPSEEK_MAX_TOKENS': str(budget)}):
            return LLMClient(out_dir=self.root, backend=backend,
                             key_loader=lambda: TEST_KEY, retries=retries, reuse_cache=True)

    def invoke(self, client, validator=None):
        return client.complete_json('fixture-stage', 'fixture', 'Return a JSON object.',
                                    {'task': 'Recorded response fixture.'}, validator=validator)

    def traces(self):
        return [json.loads(line) for path in (self.root / 'llm_traces').glob('*.jsonl')
                for line in path.read_text().splitlines()]

    def test_default_recovery_keeps_traces_without_writing_or_reusing_responses(self):
        client = LLMClient(out_dir=self.root, backend='deepseek',
                           key_loader=lambda: TEST_KEY, retries=1)
        with patch('Carina_B.carina_b.llm.urlopen', side_effect=[
                exhausted(), completed({'generation': 1}), completed({'generation': 2})]) as opening, \
                patch('Carina_B.carina_b.llm.time.sleep'):
            self.assertEqual(self.invoke(client), {'generation': 1})
            self.assertEqual(self.invoke(client), {'generation': 2})
        self.assertEqual(opening.call_count, 3)
        self.assertEqual([json.loads(call.args[0].data)['max_tokens']
                          for call in opening.call_args_list], [32768, 65536, 32768])
        self.assertFalse(client.cache_dir.exists())
        self.assertFalse(list(self.root.rglob('*.recovery')))
        self.assertEqual([trace['status'] for trace in self.traces()].count('ok'), 2)

    def test_default_client_ignores_a_saved_budget_recovery_response(self):
        client = self.client()
        with patch('Carina_B.carina_b.llm.urlopen', side_effect=[
                exhausted(), completed({'old': True})]), patch('Carina_B.carina_b.llm.time.sleep'):
            self.assertEqual(self.invoke(client), {'old': True})
        before = {path.name: path.read_bytes() for path in client.cache_dir.iterdir()}
        fresh = LLMClient(out_dir=self.root, backend='deepseek',
                          key_loader=lambda: TEST_KEY, retries=2)
        with patch('Carina_B.carina_b.llm.urlopen', return_value=completed({'new': True})) as opening:
            self.assertEqual(self.invoke(fresh), {'new': True})
        opening.assert_called_once()
        self.assertEqual(json.loads(opening.call_args.args[0].data)['max_tokens'], 32768)
        self.assertEqual({path.name: path.read_bytes() for path in client.cache_dir.iterdir()}, before)
        self.assertNotIn('cache-hit', [trace['status'] for trace in self.traces()])

    def test_exhaustion_can_raise_budget_and_recover_without_changing_client_settings(self):
        usage = {'completion_tokens': 32768,
                 'completion_tokens_details': {'reasoning_tokens': 32768}}
        client = self.client()
        identity = json.loads(json.dumps(client.cache_identity))
        validator = Mock()
        with patch('Carina_B.carina_b.llm.urlopen', side_effect=[exhausted(usage=usage),
                                                                 completed({'ok': True})]) as opening, \
                patch('Carina_B.carina_b.llm.time.sleep') as sleeping:
            self.assertEqual(self.invoke(client, validator), {'ok': True})
        bodies = [json.loads(call.args[0].data) for call in opening.call_args_list]
        self.assertEqual([body['max_tokens'] for body in bodies], [32768, 65536])
        self.assertEqual(bodies[0]['messages'], bodies[1]['messages'])
        self.assertEqual([body['reasoning_effort'] for body in bodies], ['low', 'low'])
        self.assertEqual(bodies[0]['model'], bodies[1]['model'])
        self.assertEqual(client.cache_identity, identity)
        sleeping.assert_called_once()
        validator.assert_called_once_with({'ok': True})
        traces = {trace['status']: trace for trace in self.traces()}
        self.assertEqual(set(traces), {'token-limit', 'ok'})
        self.assertEqual(traces['token-limit']['usage'], usage)
        self.assertEqual(traces['ok']['generation']['max_tokens'], 65536)
        self.assertEqual(traces['ok']['requested_generation']['max_tokens'], 32768)
        self.assertNotEqual(traces['ok']['digest'], traces['token-limit']['digest'])
        cached = list(client.cache_dir.glob('*.json'))
        self.assertEqual(len(cached), 1)
        self.assertEqual(cached[0].stem, traces['ok']['digest'])

    def test_recovered_response_is_reused_with_its_actual_budget_identity(self):
        client = self.client('dmx-deepseek')
        with patch('Carina_B.carina_b.llm.urlopen', side_effect=[exhausted(), completed({'ok': True})]) as opening, \
                patch('Carina_B.carina_b.llm.time.sleep'):
            self.assertEqual(self.invoke(client), {'ok': True})
            self.assertEqual(self.invoke(self.client('dmx-deepseek')), {'ok': True})
        self.assertEqual(opening.call_count, 2)
        bodies = [json.loads(call.args[0].data) for call in opening.call_args_list]
        self.assertEqual({body['model'] for body in bodies}, {'deepseek-v4.1-flash-1017'})
        hit = next(trace for trace in self.traces() if trace['status'] == 'cache-hit')
        success = next(trace for trace in self.traces() if trace['status'] == 'ok')
        self.assertEqual(hit['digest'], success['digest'])
        self.assertEqual(hit['generation']['max_tokens'], 65536)
        self.assertEqual(hit['requested_generation']['max_tokens'], 32768)
        self.assertEqual(hit['request_model'], 'deepseek-v4.1-flash-1017')

    def test_partial_content_is_neither_cached_nor_used_as_continuation(self):
        content = '{"answer": "' + TEST_KEY
        client = self.client('dmx-deepseek')
        with patch('Carina_B.carina_b.llm.urlopen', side_effect=[exhausted(content),
                                                                 completed({'ok': True})]) as opening, \
                patch('Carina_B.carina_b.llm.time.sleep'):
            self.assertEqual(self.invoke(client), {'ok': True})
        second = json.loads(opening.call_args_list[1].args[0].data)
        self.assertEqual(len(second['messages']), 2)
        self.assertNotIn(content, json.dumps(second))
        limit = next(trace for trace in self.traces() if trace['status'] == 'token-limit')
        self.assertIn('[REDACTED]', limit['raw_response'])
        self.assertEqual([json.loads(path.read_text()) for path in client.cache_dir.glob('*.json')],
                         [{'ok': True}])
        for path in self.root.rglob('*'):
            if path.is_file():
                self.assertNotIn(TEST_KEY, path.read_text())

    def test_generation_cap_stops_repeated_exhaustion_before_spending_remaining_retries(self):
        client = self.client(retries=5)
        with patch('Carina_B.carina_b.llm.urlopen', side_effect=[exhausted(), exhausted()]) as opening, \
                patch('Carina_B.carina_b.llm.time.sleep') as sleeping:
            with self.assertRaisesRegex(LLMTokenLimitError, '65536'):
                self.invoke(client)
        self.assertEqual(opening.call_count, 2)
        sleeping.assert_called_once()
        traces = self.traces()
        self.assertEqual(sum(trace['status'] == 'token-limit' for trace in traces), 2)
        final = next(trace for trace in traces if trace['status'] == 'error')
        self.assertEqual(final['attempts'], 2)
        self.assertEqual(final['generation']['max_tokens'], 65536)
        self.assertFalse(list(client.cache_dir.iterdir()))

    def test_zero_retry_budget_still_reports_exhaustion_without_http_retry(self):
        usage = {'completion_tokens': 32768,
                 'completion_tokens_details': {'reasoning_tokens': 32768}}
        validator = Mock()
        with patch('Carina_B.carina_b.llm.urlopen', return_value=exhausted(usage=usage)) as opening, \
                patch('Carina_B.carina_b.llm.time.sleep') as sleeping:
            with self.assertRaises(LLMTokenLimitError) as raised:
                self.invoke(self.client(retries=0), validator)
        opening.assert_called_once()
        sleeping.assert_not_called()
        validator.assert_not_called()
        for text in ('32768', '思考', '未收到 JSON 正文', 'DEEPSEEK_MAX_TOKENS'):
            self.assertIn(text, str(raised.exception))
        self.assertFalse(list((self.root / 'llm_cache').glob('*.json')))

    def test_already_large_budget_is_not_raised_or_lowered(self):
        for budget in (65536, 131072):
            with self.subTest(budget=budget), \
                    patch('Carina_B.carina_b.llm.urlopen', return_value=exhausted()) as opening:
                with self.assertRaisesRegex(LLMTokenLimitError, str(budget)):
                    self.invoke(self.client(budget=budget))
                opening.assert_called_once()
                self.assertEqual(json.loads(opening.call_args.args[0].data)['max_tokens'], budget)

    def test_missing_usage_does_not_invent_reasoning_counts(self):
        with patch('Carina_B.carina_b.llm.urlopen', return_value=exhausted()) as opening:
            with self.assertRaises(LLMTokenLimitError) as raised:
                self.invoke(self.client(retries=0))
        opening.assert_called_once()
        self.assertIn('未收到 JSON 正文', str(raised.exception))
        self.assertNotIn('全部用于思考', str(raised.exception))
        self.assertIsNone(next(trace for trace in self.traces() if trace['status'] == 'token-limit')['usage'])

    def test_length_is_never_accepted_even_if_the_truncated_json_parses(self):
        validator = Mock()
        with patch('Carina_B.carina_b.llm.urlopen', side_effect=[exhausted('{"ok":false}'),
                                                                 completed({'ok': True})]), \
                patch('Carina_B.carina_b.llm.time.sleep'):
            self.assertEqual(self.invoke(self.client(), validator), {'ok': True})
        validator.assert_called_once_with({'ok': True})
        cached = next((self.root / 'llm_cache').glob('*.json'))
        self.assertEqual(json.loads(cached.read_text()), {'ok': True})

    def test_retry_budget_is_shared_by_network_and_token_limit_recovery(self):
        error = HTTPError('https://example.invalid/chat/completions', 429, 'overloaded', {},
                          io.BytesIO(b'{"error":{"type":"engine_overloaded_error"}}'))
        with patch('Carina_B.carina_b.llm.urlopen', side_effect=[error, exhausted(),
                                                                 completed({'ok': True})]) as opening, \
                patch('Carina_B.carina_b.llm.time.sleep') as sleeping:
            self.assertEqual(self.invoke(self.client(retries=2)), {'ok': True})
        self.assertEqual(opening.call_count, 3)
        self.assertEqual(sleeping.call_count, 2)
        self.assertEqual([json.loads(call.args[0].data)['max_tokens']
                          for call in opening.call_args_list], [32768, 32768, 65536])

    def test_no_remaining_retry_after_transient_failure_keeps_token_limit_error(self):
        error = HTTPError('https://example.invalid/chat/completions', 429, 'overloaded', {},
                          io.BytesIO(b'{"error":{"type":"engine_overloaded_error"}}'))
        with patch('Carina_B.carina_b.llm.urlopen', side_effect=[error, exhausted()]) as opening, \
                patch('Carina_B.carina_b.llm.time.sleep'):
            with self.assertRaises(LLMTokenLimitError):
                self.invoke(self.client(retries=1))
        self.assertEqual(opening.call_count, 2)
        final = next(trace for trace in self.traces() if trace['status'] == 'error')
        self.assertEqual(final['attempts'], 2)
        self.assertEqual(final['generation']['max_tokens'], 32768)

    def test_kimi_exhaustion_does_not_claim_deepseek_budget_or_retry_parameters(self):
        with patch('Carina_B.carina_b.llm.urlopen', return_value=exhausted()) as opening:
            with self.assertRaises(LLMTokenLimitError) as raised:
                self.invoke(self.client('kimi'))
        opening.assert_called_once()
        self.assertIn('供应商配置', str(raised.exception))
        self.assertNotIn('DEEPSEEK_MAX_TOKENS', str(raised.exception))
        self.assertNotIn('max_tokens', json.loads(opening.call_args.args[0].data))

    def test_unrelated_larger_budget_cache_does_not_replace_an_initial_request(self):
        large = self.client(budget=65536)
        default = self.client()
        with patch('Carina_B.carina_b.llm.urlopen', side_effect=[completed({'large': True}),
                                                                 completed({'small': True})]) as opening:
            self.assertEqual(self.invoke(large), {'large': True})
            self.assertEqual(self.invoke(default), {'small': True})
        self.assertEqual(opening.call_count, 2)
        self.assertEqual(len(list(default.cache_dir.glob('*.json'))), 2)


if __name__ == '__main__':
    unittest.main()
