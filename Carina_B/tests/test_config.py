"""User configuration is typed data, with no secrets or environment mutation."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b import config
from Carina_B.carina_b.config import ConfigError, RunConfig, config_scope, get_config, load_config


class RunConfigTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / 'run.config'

    def write(self, text):
        self.path.write_text(text, encoding='utf-8')
        return self.path

    def test_missing_empty_and_comment_only_file_keep_defaults(self):
        self.assertEqual(load_config(self.path), RunConfig())
        self.assertEqual(load_config(self.path).reasoning_effort, 'high')
        for text in ('', '\n  \n', '# Some notes\n; More notes\n'):
            with self.subTest(text=text):
                self.assertEqual(load_config(self.write(text)), RunConfig())

    def test_user_configuration_loads_as_typed_settings(self):
        settings = load_config()
        self.assertIsInstance(settings, RunConfig)
        self.assertIn(settings.backend, {'deepseek', 'dmx-deepseek', 'kimi'})
        self.assertIn(settings.thinking, {'enabled', 'disabled'})
        self.assertIsInstance(settings.repair_iterations, int)

    def test_complete_config_reads_every_field_and_accepts_inline_notes(self):
        settings = load_config(self.write('''
[llm]
backend = DMX-DEEPSEEK  # model routing
deepseek_model = same-deepseek-model
kimi_model = other-kimi-model
thinking = DISABLED
reasoning_effort = LOW
max_tokens = 65536
timeout = 305.5
retries = 2
reuse_cache = true
[repair]
iterations = 5
cheat_enabled = true
cheat_iterations = 4
[agent1]
round2_enabled = true
[verus]
timeout = 240.5
command = /some/tool --flag {file}
[endpoints]
deepseek = https://direct.invalid/chat/completions
dmx = https://relay.invalid/v1/chat/completions
kimi = https://kimi.invalid/v1/chat/completions
'''))
        self.assertEqual(settings, RunConfig(
            backend='dmx-deepseek', deepseek_model='same-deepseek-model',
            kimi_model='other-kimi-model', thinking='disabled', reasoning_effort='low', max_tokens=65536,
            llm_timeout=305.5, llm_retries=2, reuse_cache=True, repair_iterations=5, cheat=True,
            cheat_iterations=4, req_round2_enabled=True, verus_timeout=240.5,
            verus_command='/some/tool --flag {file}',
            deepseek_api_url='https://direct.invalid/chat/completions',
            dmx_api_url='https://relay.invalid/v1/chat/completions',
            kimi_api_url='https://kimi.invalid/v1/chat/completions'))

    def test_partial_config_preserves_unspecified_fields_and_zero_is_meaningful(self):
        settings = load_config(self.write('[repair]\niterations = 0\ncheat_enabled = false\ncheat_iterations = 0\n'))
        self.assertEqual(settings, RunConfig(repair_iterations=0, cheat_iterations=0))
        self.assertEqual(load_config(self.write('[llm]\nretries = 0\n')).llm_retries, 0)

    def test_reasoning_effort_accepts_supported_levels_and_ignores_environment(self):
        for level in ('low', 'high', 'max'):
            with self.subTest(level=level):
                settings = load_config(self.write('[llm]\nreasoning_effort = ' + level + '\n'))
                self.assertEqual(settings.reasoning_effort, level)
        with patch.dict(os.environ, {'DEEPSEEK_REASONING_EFFORT': 'low'}):
            self.assertEqual(load_config(self.write('[llm]\n')).reasoning_effort, 'high')
            self.assertEqual(load_config(self.write('[llm]\nreasoning_effort = max\n')).reasoning_effort, 'max')
            self.assertEqual(os.environ['DEEPSEEK_REASONING_EFFORT'], 'low')

    def test_invalid_reasoning_effort_reports_supported_levels_without_echoing_value(self):
        for value in ('medium', '', 'automatic', 'sk-PRIVATE-EFFORT-VALUE-DO-NOT-ECHO'):
            with self.subTest(value=value), self.assertRaises(ConfigError) as raised:
                load_config(self.write('[llm]\nreasoning_effort = ' + value + '\n'))
            message = str(raised.exception)
            self.assertIn(str(self.path), message)
            self.assertIn('[llm] reasoning_effort', message)
            for level in ('low', 'high', 'max'):
                self.assertIn(level, message)
            if value:
                self.assertNotIn(value, message)

    def test_invalid_field_values_point_to_the_field_and_never_echo_value(self):
        cases = [
            ('llm', 'backend', 'not-a-provider'), ('llm', 'thinking', 'sometimes'),
            ('llm', 'deepseek_model', ''), ('llm', 'kimi_model', ''),
            ('llm', 'max_tokens', '0'), ('llm', 'max_tokens', '-1'),
            ('llm', 'max_tokens', '1.5'), ('llm', 'timeout', 'nan'),
            ('llm', 'timeout', 'inf'), ('llm', 'timeout', '0'),
            ('llm', 'retries', '-1'), ('llm', 'retries', '6'),
            ('llm', 'reuse_cache', 'maybe'),
            ('repair', 'iterations', '-1'), ('repair', 'iterations', '1.5'),
            ('repair', 'cheat_enabled', 'maybe'), ('repair', 'cheat_iterations', '-1'),
            ('agent1', 'round2_enabled', 'maybe'),
            ('verus', 'timeout', '-1'), ('verus', 'timeout', '-inf'),
        ]
        for section, name, value in cases:
            with self.subTest(section=section, name=name, value=value):
                with self.assertRaises(ConfigError) as raised:
                    load_config(self.write(f'[{section}]\n{name} = {value}\n'))
                message = str(raised.exception)
                self.assertIn(str(self.path), message)
                self.assertIn('[' + section + ']', message)
                self.assertIn(name, message)
        secret = 'sk-PRIVATE-CONFIG-VALUE-DO-NOT-ECHO'
        for section, name in (('llm', 'backend'), ('llm', 'max_tokens'),
                              ('llm', 'timeout'), ('repair', 'cheat_enabled')):
            with self.subTest(section=section, name=name):
                with self.assertRaises(ConfigError) as raised:
                    load_config(self.write(f'[{section}]\n{name} = {secret}\n'))
                self.assertNotIn(secret, str(raised.exception))

    def test_unknown_sections_and_keys_report_available_names(self):
        with self.assertRaises(ConfigError) as raised:
            load_config(self.write('[wrong]\nbackend = kimi\n'))
        self.assertIn('[wrong]', str(raised.exception))
        self.assertIn('llm', str(raised.exception))
        self.assertIn('repair', str(raised.exception))
        with self.assertRaises(ConfigError) as raised:
            load_config(self.write('[llm]\nmodle = private-value\n'))
        self.assertIn('modle', str(raised.exception))
        self.assertIn('deepseek_model', str(raised.exception))
        self.assertNotIn('private-value', str(raised.exception))

    def test_duplicate_and_malformed_config_never_echo_secret_lines(self):
        secret = 'sk-PRIVATE-CONFIG-VALUE-DO-NOT-ECHO'
        samples = [
            ('[llm]\nbackend = deepseek\nbackend = ' + secret + '\n', 'backend'),
            ('[llm]\n[llm]\nbackend = ' + secret + '\n', 'llm'),
            ('backend = ' + secret + '\n', '格式错误'),
            ('[llm]\n' + secret + '\n', '格式错误'),
            ('[' + secret + ']\n', '未知分组'),
            ('[llm]\n' + secret + '= value\n', '未知字段'),
        ]
        for text, expected in samples:
            with self.subTest(expected=expected, text=text):
                with self.assertRaises(ConfigError) as raised:
                    load_config(self.write(text))
                self.assertIn(expected, str(raised.exception))
                self.assertIn(str(self.path), str(raised.exception))
                self.assertNotIn(secret, str(raised.exception))

    def test_default_section_cannot_inject_inherited_fields(self):
        for text in ('[DEFAULT]\nbackend = kimi\n[llm]\n', '[DEFAULT]\n'):
            with self.subTest(text=text), self.assertRaisesRegex(ConfigError, 'DEFAULT'):
                load_config(self.write(text))

    def test_credential_like_names_are_not_echoed_in_unknown_field_diagnostics(self):
        for secret in ('gho_PRIVATE_TEST_TOKEN_DO_NOT_ECHO',
                       'github_pat_PRIVATE_TEST_TOKEN_DO_NOT_ECHO'):
            for text in ('[' + secret + ']\n', '[llm]\n' + secret + '= value\n'):
                with self.subTest(text=text), self.assertRaises(ConfigError) as raised:
                    load_config(self.write(text))
                self.assertNotIn(secret, str(raised.exception))

    def test_config_is_literal_and_does_not_modify_environment_or_execute_commands(self):
        target = self.root / 'unexpected-command-output'
        text = ('[verus]\ncommand = $(touch ' + str(target) + ')\n'
                '[endpoints]\ndeepseek = https://example.invalid/%(API_KEY)s\n')
        before = dict(os.environ)
        settings = load_config(self.write(text))
        self.assertEqual(settings.verus_command, '$(touch ' + str(target) + ')')
        self.assertEqual(settings.deepseek_api_url, 'https://example.invalid/%(API_KEY)s')
        self.assertEqual(dict(os.environ), before)
        self.assertFalse(target.exists())

    def test_default_path_can_be_patched_and_each_read_sees_new_file_contents(self):
        with patch.object(config, 'CONFIG_FILE', self.write('[llm]\nbackend = kimi\n')):
            self.assertEqual(load_config().backend, 'kimi')
            self.write('[llm]\nbackend = dmx-deepseek\n')
            self.assertEqual(load_config().backend, 'dmx-deepseek')
            self.assertEqual(get_config().backend, 'dmx-deepseek')

    def test_scope_freezes_one_invocation_and_restores_nested_or_failed_scopes(self):
        first = RunConfig(backend='kimi', repair_iterations=7)
        nested = RunConfig(backend='dmx-deepseek', repair_iterations=1)
        with patch.object(config, 'CONFIG_FILE', self.write('[repair]\niterations = 2\n')):
            self.assertEqual(get_config().repair_iterations, 2)
            with config_scope(first):
                self.assertIs(get_config(), first)
                self.write('[repair]\niterations = 9\n')
                self.assertIs(get_config(), first)
                with self.assertRaisesRegex(RuntimeError, 'recorded'):
                    with config_scope(nested):
                        self.assertIs(get_config(), nested)
                        raise RuntimeError('recorded scope failure')
                self.assertIs(get_config(), first)
            self.assertEqual(get_config().repair_iterations, 9)

    def test_utf8_bom_is_supported_and_invalid_encoding_is_clear(self):
        self.path.write_bytes(b'\xef\xbb\xbf[llm]\nbackend = kimi\n')
        self.assertEqual(load_config(self.path).backend, 'kimi')
        self.path.write_bytes(b'\xff\xfe\xff')
        with self.assertRaisesRegex(ConfigError, 'UTF-8'):
            load_config(self.path)

    def test_model_config_is_immutable(self):
        with self.assertRaises(AttributeError):
            RunConfig().backend = 'kimi'


if __name__ == '__main__':
    unittest.main()
