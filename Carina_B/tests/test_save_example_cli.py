"""Save-example CLI checks use temporary runs, without model or Verus calls."""

import contextlib
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.cli import main
from Carina_B.carina_b.dataset import load_sample
from Carina_B.carina_b.selection import select_sample
from Carina_B.carina_b.storage import allocate_run, initialize_run, read_json
from Carina_B.tests.test_cli import RecordedClient


class SaveExampleCLITests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runs = self.root / 'runs'
        self.examples = self.root / 'motivatedExample'
        self.input = self.root / 'samples.jsonl'
        records = [{
            'sample_id': 'case-' + str(row),
            'description': 'Case ' + str(row) + ': return the successor of an integer below 10.',
            'code': 'fn solve(x: i32) -> i32 { x + 1 }\nfn main() {}',
            'correctness': True,
        } for row in range(3)]
        self.input.write_text(''.join(json.dumps(record) + '\n' for record in records), encoding='utf-8')
        for patcher in (
            patch('Carina_B.carina_b.storage.RUNS_ROOT', self.runs),
            patch('Carina_B.carina_b.examples.EXAMPLES_ROOT', self.examples),
            patch('Carina_B.carina_b.cli.logging.basicConfig'),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fixture_run(self, row=0, function='solve'):
        sample = load_sample(self.input, row)
        sample.function = function
        run = allocate_run()
        initialize_run(run, sample)
        source = run / 'agent2/verification.rs'
        source.parent.mkdir()
        source.write_bytes(('// local edits in ' + run.name + '\r\nfn solve() {}\r\n').encode('utf-8'))
        return run

    def invoke(self, stage='save-example', *extra, expected=0):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = main([stage, '--input', str(self.input), *extra])
        self.assertEqual(result, expected, stdout.getvalue() + stderr.getvalue())
        return stdout.getvalue(), stderr.getvalue()

    def save_without_analysis(self, *extra, expected=0):
        with patch('Carina_B.carina_b.pipeline.create_client') as client, \
                patch('Carina_B.carina_b.cli.run_stage') as stage, \
                patch('Carina_B.carina_b.cli.run_pipeline') as pipeline, \
                patch('Carina_B.carina_b.verifier.RustVerifier.verify') as verifier:
            result = self.invoke('save-example', *extra, expected=expected)
        client.assert_not_called()
        stage.assert_not_called()
        pipeline.assert_not_called()
        verifier.assert_not_called()
        return result

    def test_default_moves_latest_run_matching_current_case_and_function(self):
        first = self.fixture_run(row=0)
        other_case = self.fixture_run(row=1)
        other_scope = self.fixture_run(row=0, function=None)
        selected = self.fixture_run(row=0)
        select_sample(self.input, row=0, function='solve')
        current = self.runs / '.current_case.json'
        current.write_text(json.dumps(read_json(current), separators=(',', ':')), encoding='utf-8')
        before = current.read_bytes()
        source = (selected / 'agent2/verification.rs').read_bytes()
        stdout, _ = self.save_without_analysis()
        archived = self.examples / 'Example1'
        self.assertFalse(selected.exists())
        self.assertTrue(all(path.is_dir() for path in (first, other_case, other_scope)))
        self.assertEqual((archived / 'agent2/verification.rs').read_bytes(), source)
        self.assertTrue((archived / '.debug/state.json').is_file())
        info = (archived / 'case_info.txt').read_text(encoding='utf-8')
        self.assertIn('case-0', info)
        self.assertIn('solve', info)
        self.assertIn(selected.name, info)
        self.assertIn(str(archived), stdout)
        self.assertFalse((archived / selected.name).exists())
        self.assertEqual(current.read_bytes(), before)
        remembered = select_sample(self.input)
        self.assertEqual((remembered.row, remembered.function), (0, 'solve'))

    def test_explicit_run_saves_the_requested_older_run(self):
        older = self.fixture_run(row=0)
        newer = self.fixture_run(row=0)
        other = self.fixture_run(row=1)
        select_sample(self.input, row=1, function='solve')
        current = self.runs / '.current_case.json'
        saved = read_json(current)
        saved[str(self.input.resolve())]['case_lists'] = {
            'list2': {'next_index': 2, 'fingerprint': 'fixture-list-progress'}}
        current.write_text(json.dumps(saved, separators=(',', ':')), encoding='utf-8')
        before = current.read_bytes()
        self.save_without_analysis('--run', str(older))
        self.assertFalse(older.exists())
        self.assertTrue(newer.is_dir())
        self.assertTrue(other.is_dir())
        state = read_json(self.examples / 'Example1/.debug/state.json')
        self.assertEqual(state['sample_id'], 'case-0')
        self.assertEqual(state['identity']['row'], 0)
        self.assertEqual(current.read_bytes(), before)

    def test_explicit_save_without_a_selection_does_not_create_current_case(self):
        run = self.fixture_run(row=2)
        self.assertFalse((self.runs / '.current_case.json').exists())
        self.save_without_analysis('--run', str(run))
        self.assertTrue((self.examples / 'Example1/.debug/state.json').is_file())
        self.assertFalse((self.runs / '.current_case.json').exists())

    def test_saving_an_older_case_keeps_agent4_on_the_current_run(self):
        older = self.fixture_run(row=0)
        current_run = self.fixture_run(row=1)
        select_sample(self.input, row=1, function='solve')
        before = (self.runs / '.current_case.json').read_bytes()
        self.save_without_analysis('--run', str(older))
        self.assertEqual((self.runs / '.current_case.json').read_bytes(), before)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch('Carina_B.carina_b.cli.run_stage', return_value={
                'sample_id': 'case-1', 'requirement': '1. Return the successor.',
                'source_spec': 'agent2/spec_round2.json'}) as stage, \
                patch('Carina_B.carina_b.pipeline.create_client') as client, \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = main(['agent4'])
        self.assertEqual((status, stderr.getvalue()), (0, ''))
        self.assertEqual(stage.call_args.args[0], 'agent4')
        self.assertEqual(stage.call_args.args[1].sample_id, 'case-1')
        self.assertEqual(stage.call_args.args[2], current_run)
        client.assert_not_called()

    def test_repeated_saves_use_the_next_example_number(self):
        older = self.fixture_run(row=0)
        newer = self.fixture_run(row=0)
        select_sample(self.input, row=0, function='solve')
        self.save_without_analysis()
        first = (self.examples / 'Example1/agent2/verification.rs').read_bytes()
        self.save_without_analysis()
        self.assertEqual((self.examples / 'Example1/agent2/verification.rs').read_bytes(), first)
        self.assertIn(older.name, (self.examples / 'Example2/case_info.txt').read_text())
        self.assertIn(newer.name, (self.examples / 'Example1/case_info.txt').read_text())
        self.assertFalse(older.exists())
        self.assertFalse(newer.exists())

    def test_missing_matching_run_fails_without_creating_an_example(self):
        select_sample(self.input, row=0, function='solve')
        _, stderr = self.save_without_analysis(expected=1)
        self.assertIn('没有对应记录的运行', stderr)
        self.assertFalse(self.examples.exists())

    def test_agent1_keeps_the_case_and_does_not_reuse_a_saved_run_number(self):
        previous = self.fixture_run(row=2)
        select_sample(self.input, row=2, function='solve')
        self.save_without_analysis()
        client = RecordedClient()
        with patch('Carina_B.carina_b.pipeline.create_client', return_value=client):
            self.invoke('agent1')
        self.assertFalse(previous.exists())
        current = self.runs / 'run2'
        self.assertTrue(current.is_dir())
        state = read_json(current / '.debug/state.json')
        self.assertEqual(state['sample_id'], 'case-2')
        self.assertEqual(state['identity']['function'], 'solve')
        self.assertEqual([stage for stage, _ in client.calls], ['agent1-req-round1'])
        self.assertTrue((self.examples / 'Example1/agent2/verification.rs').is_file())

    def test_cleanup_removes_runs_but_keeps_saved_examples(self):
        project = self.root / 'project'
        project.mkdir()
        script = project / 'clean.sh'
        shutil.copyfile(Path(__file__).resolve().parents[1] / 'clean.sh', script)
        run = project / 'runs/run1'
        run.mkdir(parents=True)
        saved = project / 'motivatedExample/Example1'
        saved.mkdir(parents=True)
        marker = saved / 'case_info.txt'
        marker.write_text('case_id: preserved\n')
        subprocess.run(['bash', str(script)], check=True, capture_output=True, text=True)
        self.assertFalse(run.exists())
        self.assertEqual(marker.read_text(), 'case_id: preserved\n')


if __name__ == '__main__':
    unittest.main()
