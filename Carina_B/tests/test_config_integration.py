"""Configuration reaches CLI, repair orchestration and the Verus adapter."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b import config
from Carina_B.carina_b.cli import main
from Carina_B.carina_b.dataset import Sample
from Carina_B.carina_b.pipeline import run_pipeline, run_stage
from Carina_B.carina_b.storage import read_json
from Carina_B.carina_b.verifier import RustVerifier, classify_verification, discover_verus
from Carina_B.tests.test_pipeline import RecordedClient


class RunConfigIntegrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.file = self.root / 'run.config'
        self.out = self.root / 'run1'
        self.sample = Sample('config-fixture', 'Return the successor of an integer.',
                             'fn solve(x: i32) -> i32 { x + 1 }\nfn main() {}',
                             str(self.root / 'sample.json'), 0, {'correctness': True}, 'solve')
        for patcher in (patch.object(config, 'CONFIG_FILE', self.file),
                        patch.dict(os.environ, {}, clear=True),
                        patch('Carina_B.carina_b.cli.logging.basicConfig')):
            patcher.start()
            self.addCleanup(patcher.stop)

    def settings(self, text):
        self.file.write_text(text, encoding='utf-8')

    def invoke(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(list(args))
        return code, stdout.getvalue(), stderr.getvalue()

    def prepare(self):
        client = RecordedClient()
        # Keep the mathematical helper live while exercising configuration.
        client.specs['solve'] = {
            'contract': ('requires 0 <= x < 10, '
                         'ensures result as int == _carina_spec_solve::successor(x as int),'),
            'attributes': [],
        }
        run_stage('agent1', self.sample, self.out, client)
        run_stage('agent2', self.sample, self.out, client)
        client.calls.clear()
        return client

    @staticmethod
    def verify_result(source, directory):
        log = directory / 'verification.log'
        log.write_text('Recorded initial unproved\n', encoding='utf-8')
        return classify_verification({'status': 'unproved', 'unit': str(source), 'log': str(log)})

    def test_cli_uses_file_defaults_and_explicit_false_zero_override_them(self):
        self.settings('[repair]\niterations=5\ncheat_enabled=true\ncheat_iterations=4\n')
        with patch('Carina_B.carina_b.cli.select_sample', return_value=self.sample), \
                patch('Carina_B.carina_b.cli.find_run', return_value=self.out), \
                patch('Carina_B.carina_b.cli.run_stage', return_value={'status': 'proved'}) as stage:
            code, _, error = self.invoke('verify')
            self.assertEqual((code, error), (0, ''))
            stage.assert_called_once_with('verify', self.sample, self.out,
                                           repair_iterations=0, cheat=True, cheat_iterations=4)
            stage.reset_mock()
            code, _, error = self.invoke('verify', '--iter', '0')
            self.assertEqual((code, error), (0, ''))
            stage.assert_called_once_with('verify', self.sample, self.out,
                                           repair_iterations=0, cheat=False, cheat_iterations=0)

    def test_invalid_file_does_not_select_case_or_allocate_output(self):
        self.settings('[repair]\niterations=-1\n')
        with patch('Carina_B.carina_b.cli.select_sample') as select, \
                patch('Carina_B.carina_b.cli.allocate_run') as allocate:
            code, _, error = self.invoke('analyze', '--new-run')
        self.assertEqual(code, 1)
        self.assertIn('run.config', error)
        self.assertIn('iterations', error)
        select.assert_not_called()
        allocate.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_positive_cli_iter_runs_only_ex1_through_the_real_pipeline(self):
        self.settings('[repair]\niterations=7\ncheat_enabled=false\ncheat_iterations=6\n')
        client = self.prepare()

        def no_change(out, code, specification, initial, verifier, model, sample_id,
                      implementation, max_iterations, **options):
            return {**initial, 'cheat': {'iterations': max_iterations,
                                        'max_iterations': max_iterations,
                                        'applied': False, 'stop_reason': 'iteration_limit'}}

        with patch('Carina_B.carina_b.cli.select_sample', return_value=self.sample), \
                patch('Carina_B.carina_b.cli.find_run', return_value=self.out), \
                patch('Carina_B.carina_b.pipeline.create_client', return_value=client), \
                patch('Carina_B.carina_b.verifier.RustVerifier.verify', side_effect=self.verify_result), \
                patch('Carina_B.carina_b.repair.run_repairs') as normal, \
                patch('Carina_B.carina_b.cheat_repair.run_cheat_repairs', side_effect=no_change) as cheat:
            code, _, error = self.invoke('verify', '--iter', '2')
        self.assertEqual((code, error), (0, ''))
        normal.assert_not_called()
        cheat.assert_called_once()
        self.assertEqual(cheat.call_args.kwargs['max_iterations'], 2)
        snapshot = read_json(self.out / '.debug/execution_settings.json')
        self.assertEqual(snapshot['repair'], {'iterations': 0, 'cheat_enabled': True,
                                              'cheat_iterations': 2})

    def test_unsafe_verus_configuration_is_rejected_before_case_selection(self):
        self.settings('[verus]\ncommand=verus --no-verify\n')
        with patch('Carina_B.carina_b.cli.select_sample') as select, \
                patch('Carina_B.carina_b.cli.allocate_run') as allocate:
            code, _, error = self.invoke('analyze', '--new-run')
        self.assertEqual(code, 1)
        self.assertIn('must not skip proof checking', error)
        select.assert_not_called()
        allocate.assert_not_called()

    def test_invalid_timeout_environment_is_rejected_before_case_selection(self):
        for timeout in ('not-a-number', '-1', 'nan', 'inf'):
            with self.subTest(timeout=timeout), \
                    patch.dict(os.environ, {'CARINA_VERUS_TIMEOUT': timeout}), \
                    patch('Carina_B.carina_b.cli.select_sample') as select:
                code, _, error = self.invoke('verify')
            self.assertEqual(code, 1)
            self.assertIn('CARINA_VERUS_TIMEOUT', error)
            select.assert_not_called()

    def test_standalone_stage_respects_file_zero_and_explicit_false(self):
        self.settings('[repair]\niterations=0\ncheat_enabled=true\ncheat_iterations=0\n'
                      '[verus]\ntimeout=23\n')
        client = self.prepare()
        before = (self.out / 'agent2/verification.rs').read_bytes()
        with patch('Carina_B.carina_b.verifier.RustVerifier.verify', side_effect=self.verify_result), \
                patch('Carina_B.carina_b.repair.run_repairs') as normal, \
                patch('Carina_B.carina_b.cheat_repair.run_cheat_repairs') as cheat:
            result = run_stage('verify', self.sample, self.out, client)
            normal.assert_not_called()
            cheat.assert_not_called()
            self.assertTrue(result['cheat']['enabled'])
            self.assertEqual(result['cheat']['max_iterations'], 0)
            result = run_stage('verify', self.sample, self.out, client,
                               repair_iterations=0, cheat=False, cheat_iterations=0)
        self.assertNotIn('cheat', result)
        self.assertEqual((self.out / 'agent2/verification.rs').read_bytes(), before)
        snapshot = read_json(self.out / '.debug/execution_settings.json')
        self.assertEqual(snapshot, {'agent1': {'round2_enabled': False},
                                    'repair': {'iterations': 0, 'cheat_enabled': False,
                                               'cheat_iterations': 0},
                                    'verus': {'timeout': 23.0}})
        self.assertEqual(client.calls, [])

    def test_standalone_stage_passes_configured_iteration_budget_to_repair(self):
        self.settings('[repair]\niterations=7\n')
        client = self.prepare()

        def no_change(out, code, specification, result, verifier, model, function_id,
                      max_iterations):
            return {**result, 'repair': {'iterations': 1, 'max_iterations': max_iterations,
                    'applied': False, 'stop_reason': 'no_change'}}

        with patch('Carina_B.carina_b.verifier.RustVerifier.verify', side_effect=self.verify_result), \
                patch('Carina_B.carina_b.repair.run_repairs', side_effect=no_change) as repair:
            result = run_stage('verify', self.sample, self.out, client)
        self.assertEqual(repair.call_args.kwargs['max_iterations'], 7)
        self.assertEqual(result['repair']['max_iterations'], 7)

    def test_pipeline_freezes_file_settings_across_all_stages(self):
        self.settings('[repair]\niterations=2\n')
        seen = []

        def stage(name, *args, **kwargs):
            seen.append((name, config.get_config().repair_iterations, kwargs))
            if name == 'agent1':
                self.settings('[repair]\niterations=9\n')

        with patch('Carina_B.carina_b.pipeline.run_stage', side_effect=stage), \
                patch('Carina_B.carina_b.pipeline._summary',
                      return_value={'verification': {'execution_status': 'complete'}}):
            run_pipeline(self.sample, self.out, RecordedClient())
        self.assertEqual([item[1] for item in seen], [2, 2, 2])
        self.assertTrue(all(item[2]['repair_iterations'] == 2 for item in seen))
        self.assertEqual(config.get_config().repair_iterations, 9)

    def test_verifier_uses_file_then_environment_then_explicit_settings(self):
        self.settings('[verus]\ntimeout=23\ncommand=file-verus --verify {file}\n')
        verifier = RustVerifier()
        self.assertEqual(verifier.timeout, 23)
        self.assertEqual(verifier.command, ['file-verus', '--verify', '{file}'])
        with patch.dict(os.environ, {'CARINA_VERUS_TIMEOUT': '31',
                                     'CARINA_VERUS_CMD': 'environment-verus {file}'}):
            verifier = RustVerifier()
            self.assertEqual(verifier.timeout, 31)
            self.assertEqual(verifier.command, ['environment-verus', '{file}'])
            explicit = RustVerifier(command='explicit-verus', timeout=5)
            self.assertEqual(explicit.timeout, 5)
            self.assertEqual(explicit.command, ['explicit-verus'])

    def test_command_safety_remains_enforced_when_read_from_file(self):
        self.settings('[verus]\ncommand=verus --no-verify\n')
        with self.assertRaisesRegex(ValueError, 'must not skip proof checking'):
            discover_verus()
        verifier = RustVerifier()
        source = self.root / 'source.rs'
        source.write_text('fn main() {}', encoding='utf-8')
        with patch('Carina_B.carina_b.verifier.run_process') as process:
            result = verifier.verify(source, self.root / 'verification')
        process.assert_not_called()
        self.assertEqual(result['status'], 'configuration_error')
        self.assertEqual(result['execution_status'], 'error')


if __name__ == '__main__':
    unittest.main()
