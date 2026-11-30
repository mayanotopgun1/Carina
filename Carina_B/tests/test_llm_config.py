"""LLM configuration is read from temporary files, with HTTP fully mocked."""
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from Carina_B.carina_b import config, llm


FAKE_KEY = 'sk-fake-run-config-test-credential'
SCHEMA = {'type': 'object', 'properties': {'answer': {'type': 'string'}},
          'required': ['answer'], 'additionalProperties': False}


def response(answer):
    return io.BytesIO(json.dumps({
        'model': 'recorded-config-fixture-model', 'usage': {'total_tokens': 8},
        'choices': [{'finish_reason': 'stop',
                     'message': {'content': json.dumps({'answer': answer})}}],
    }).encode())


class LLMConfigTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / 'run.config'
        self.key_file = self.root / 'local-api.env'
        for patcher in (
                patch.dict(os.environ, {}, clear=True),
                patch.object(config, 'CONFIG_FILE', self.path),
                patch.object(llm, 'KEY_FILE', self.key_file)):
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(llm, 'urlopen', side_effect=AssertionError('Unexpected HTTP request'))
        self.opening = patcher.start()
        self.addCleanup(patcher.stop)
        self.write_config()

    def write_config(self, backend='dmx-deepseek', max_tokens=49152,
                     deepseek_model='configured-deepseek', kimi_model='configured-kimi',
                     endpoints=True, reuse_cache=False):
        self.path.write_text(
            '[llm]\n'
            'backend = ' + backend + '\n'
            'deepseek_model = ' + deepseek_model + '\n'
            'kimi_model = ' + kimi_model + '\n'
            'thinking = disabled\n'
            'max_tokens = ' + str(max_tokens) + '\n'
            'timeout = 27.5\n'
            'retries = 2\n'
            'reuse_cache = ' + str(reuse_cache).lower() + '\n'
            '[endpoints]\n'
            'deepseek = ' + ('https://direct-config.invalid/v1/chat/completions' if endpoints else '') + '\n'
            'dmx = ' + ('https://dmx-config.invalid/v1/chat/completions' if endpoints else '') + '\n'
            'kimi = ' + ('https://kimi-config.invalid/v1/chat/completions' if endpoints else '') + '\n',
            encoding='utf-8')

    def client(self, **kwargs):
        return llm.create_client(out_dir=self.root / 'out', **kwargs)

    def invoke(self, client):
        return client.complete_json('config-test', 'local-id', 'Return JSON.',
                                    {'question': 'Recorded configuration fixture.'}, schema=SCHEMA)

    def test_file_selects_backend_and_its_model_endpoint_and_request_limits(self):
        cases = (
            ('deepseek', 'configured-deepseek', 'https://direct-config.invalid/v1/chat/completions'),
            ('dmx-deepseek', 'configured-deepseek', 'https://dmx-config.invalid/v1/chat/completions'),
            ('kimi', 'configured-kimi', 'https://kimi-config.invalid/v1/chat/completions'),
        )
        for backend, model, endpoint in cases:
            with self.subTest(backend=backend):
                self.write_config(backend=backend)
                client = self.client()
                self.assertEqual(client.backend, backend)
                self.assertEqual(client.model, model)
                self.assertEqual(client.api_url, endpoint)
                self.assertEqual(client.timeout, 27.5)
                self.assertEqual(client.retries, 2)
                if backend == 'kimi':
                    self.assertNotIn('thinking', client.generation)
                    self.assertNotIn('max_tokens', client.generation)
                else:
                    self.assertEqual(client.generation['max_tokens'], 49152)
                    self.assertEqual(client.generation['thinking'], {'type': 'disabled'})
                    if backend == 'dmx-deepseek':
                        self.assertIs(client.generation['enable_thinking'], False)
        self.opening.assert_not_called()

    def test_file_configuration_reaches_http_and_uses_separate_local_key_file(self):
        self.key_file.write_text('DMX_API_KEY=' + FAKE_KEY + '\n', encoding='utf-8')
        self.opening.side_effect = [response('configured')]
        client = self.client()
        self.assertEqual(self.invoke(client), {'answer': 'configured'})
        request = self.opening.call_args.args[0]
        body = json.loads(request.data)
        self.assertEqual(request.full_url, 'https://dmx-config.invalid/v1/chat/completions')
        self.assertEqual(request.get_header('Authorization'), 'Bearer ' + FAKE_KEY)
        self.assertEqual(body['model'], 'configured-deepseek')
        self.assertEqual(body['max_tokens'], 49152)
        self.assertEqual(body['thinking'], {'type': 'disabled'})
        self.assertIs(body['enable_thinking'], False)
        self.assertEqual(self.opening.call_args.kwargs['timeout'], 27.5)
        self.assertNotIn(FAKE_KEY, self.path.read_text())
        self.assertNotIn(FAKE_KEY, request.data.decode())
        self.assertNotIn('DMX_API_KEY', os.environ)

    def test_environment_overrides_file_and_explicit_arguments_override_environment(self):
        os.environ.update({
            'CARINA_LLM_BACKEND': 'kimi', 'KIMI_MODEL': 'environment-kimi',
            'MOONSHOT_API_URL': 'https://environment-kimi.invalid/chat/completions',
            'CARINA_LLM_TIMEOUT': '19', 'CARINA_LLM_RETRIES': '1',
            'DEEPSEEK_MODEL': 'environment-deepseek',
            'DEEPSEEK_API_URL': 'https://environment-direct.invalid/chat/completions',
            'DEEPSEEK_MAX_TOKENS': '65536', 'DEEPSEEK_THINKING': 'enabled',
        })
        environment_client = self.client()
        self.assertEqual(environment_client.backend, 'kimi')
        self.assertEqual(environment_client.model, 'environment-kimi')
        self.assertEqual(environment_client.api_url, 'https://environment-kimi.invalid/chat/completions')
        self.assertEqual(environment_client.timeout, 19)
        self.assertEqual(environment_client.retries, 1)
        explicit = self.client(backend='deepseek', model='explicit-model',
                               api_url='https://explicit.invalid/chat/completions', timeout=12, retries=0)
        self.assertEqual(explicit.backend, 'deepseek')
        self.assertEqual(explicit.model, 'explicit-model')
        self.assertEqual(explicit.api_url, 'https://explicit.invalid/chat/completions')
        self.assertEqual(explicit.timeout, 12)
        self.assertEqual(explicit.retries, 0)
        self.assertEqual(explicit.generation['max_tokens'], 65536)
        self.assertEqual(explicit.generation['thinking'], {'type': 'enabled'})
        selected = self.client(backend='deepseek')
        self.assertEqual(selected.model, 'environment-deepseek')
        self.assertEqual(selected.api_url, 'https://environment-direct.invalid/chat/completions')
        self.opening.assert_not_called()

    def test_independent_clients_read_saved_config_changes_and_separate_caches(self):
        first = self.client(key_loader=lambda: FAKE_KEY, reuse_cache=True)
        self.write_config(max_tokens=65536)
        second = self.client(key_loader=lambda: FAKE_KEY, reuse_cache=True)
        self.assertEqual(first.generation['max_tokens'], 49152)
        self.assertEqual(second.generation['max_tokens'], 65536)
        self.assertNotEqual(first.cache_identity, second.cache_identity)
        self.opening.side_effect = [response('first-budget'), response('second-budget')]
        self.assertEqual(self.invoke(first), {'answer': 'first-budget'})
        self.assertEqual(self.invoke(second), {'answer': 'second-budget'})
        self.assertEqual(self.invoke(first), {'answer': 'first-budget'})
        self.assertEqual(self.invoke(second), {'answer': 'second-budget'})
        self.assertEqual(self.opening.call_count, 2)
        self.assertEqual([json.loads(call.args[0].data)['max_tokens'] for call in self.opening.call_args_list],
                         [49152, 65536])
        self.assertEqual(len(list(first.cache_dir.glob('*.json'))), 2)

    def test_cache_reuse_is_opt_in_and_explicit_setting_overrides_config(self):
        self.assertFalse(self.client().reuse_cache)
        self.write_config(reuse_cache=True)
        enabled = self.client()
        disabled = self.client(reuse_cache=False)
        self.assertTrue(enabled.reuse_cache)
        self.assertFalse(disabled.reuse_cache)
        self.assertEqual(enabled.cache_identity, disabled.cache_identity)
        self.write_config(reuse_cache=False)
        self.assertFalse(self.client().reuse_cache)
        self.assertTrue(self.client(reuse_cache=True).reuse_cache)

    def test_backend_changes_keep_shared_deepseek_model_and_choose_kimi_model(self):
        direct = self.client(backend='deepseek')
        self.write_config(backend='dmx-deepseek')
        routed = self.client()
        self.write_config(backend='kimi')
        kimi = self.client()
        self.assertEqual(direct.model, routed.model)
        self.assertEqual(kimi.model, 'configured-kimi')
        self.assertNotEqual(direct.cache_identity, routed.cache_identity)
        self.opening.assert_not_called()

    def test_blank_endpoints_preserve_provider_defaults(self):
        self.write_config(endpoints=False, deepseek_model='deepseek-flash')
        expected = (
            ('deepseek', 'https://api.deepseek.com/chat/completions', 'deepseek-flash'),
            ('dmx-deepseek', 'https://www.dmxapi.cn/v1/chat/completions', 'deepseek-v4.1-flash-1017'),
            ('kimi', llm.API_URL, 'configured-kimi'),
        )
        for backend, endpoint, request_model in expected:
            with self.subTest(backend=backend):
                client = self.client(backend=backend)
                self.assertEqual(client.api_url, endpoint)
                self.assertEqual(client.request_model, request_model)
        self.opening.assert_not_called()

    def test_invalid_config_fails_before_http_or_key_loading(self):
        self.path.write_text('[llm]\nbackend = nonexistent\n', encoding='utf-8')
        loader = Mock(return_value=FAKE_KEY)
        with self.assertRaisesRegex((ValueError, llm.LLMError), 'backend'):
            self.client(key_loader=loader)
        loader.assert_not_called()
        self.opening.assert_not_called()


if __name__ == '__main__':
    unittest.main()
