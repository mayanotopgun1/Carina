"""Real Verus checks behind the batch gateway, with recorded model fixtures."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.batch import run_batch
from Carina_B.carina_b.config import RunConfig, config_scope
from Carina_B.carina_b.storage import read_json
from Carina_B.carina_b.verifier import discover_verus
from Carina_B.tests import test_pipeline as fixtures


@unittest.skipUnless(discover_verus(), 'Verus is not installed')
class BatchNonMainIntegrationTests(unittest.TestCase):
    def test_default_batch_proves_all_nonmain_functions_in_the_preserved_file(self):
        original = '''use std::io;
fn helper(x: i32) -> i32 { x + 1 }
fn solve(x: i32) -> i32 { helper(x) }
fn main() {
    let mut text = String::new();
    io::stdin().read_line(&mut text).unwrap();
    println!("{}", solve(1));
}
'''
        client = fixtures.RecordedClient()
        client.requirement = '1. For 0 <= x < 10, return x + 1.'
        client.specs = {
            name: {'spec': 'pub open spec fn successor(x: int) -> int { x + 1 }',
                   'contract': 'requires 0 <= x < 10, ensures result == x + 1,', 'attributes': []}
            for name in ('helper', 'solve')}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dataset = root / 'samples.jsonl'
            rows = [
                {'sample_id': 'main-only-fixture', 'description': 'Main-only fixture.',
                 'code': 'fn main() { println!("ready"); }', 'correctness': True},
                {'sample_id': 'interdependent-fixture', 'description': client.requirement,
                 'code': original, 'correctness': True},
            ]
            dataset.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            runs = root / 'runs'
            output = io.StringIO()
            with config_scope(RunConfig(repair_iterations=0, cheat=True, cheat_iterations=2)), \
                    patch('Carina_B.carina_b.storage.RUNS_ROOT', runs), \
                    patch('Carina_B.carina_b.pipeline.create_client', return_value=client), \
                    contextlib.redirect_stdout(output):
                result = run_batch(dataset)
            self.assertEqual(result['status'], 'complete')
            self.assertEqual(result['verification_scope'], 'non_main_functions')
            self.assertEqual(result['processed'], 2)
            self.assertEqual(result['skipped'], 1)
            self.assertEqual(result['counts']['proved'], 1)
            self.assertEqual(sorted(path.name for path in runs.glob('run*')), ['run1'])
            entries = [json.loads(line) for line in Path(result['results']).read_text().splitlines()]
            self.assertIsNone(entries[0]['run'])
            self.assertEqual(entries[1]['target_functions'], ['helper', 'solve'])
            run = runs / 'run1'
            verification = read_json(run / 'agent2/verification.json')
            self.assertEqual(verification['status'], 'proved')
            self.assertEqual(verification['proof_scope'], 'non_main_functions')
            self.assertEqual(verification['excluded_functions'], ['main'])
            self.assertFalse(verification['whole_program_requirement_proved'])
            self.assertEqual((run / '.debug/program.rs').read_text(), original)
            generated = (run / 'agent2/verification.rs').read_text()
            self.assertIn('use std::io;', generated)
            self.assertTrue(generated.rstrip().endswith(original[original.index('fn main()'):].rstrip()))
            self.assertFalse((run / 'agent3').exists())
            self.assertEqual({payload['target']['name'] for stage, payload in client.calls
                              if stage == 'agent2-spec-round2'}, {'helper', 'solve'})


if __name__ == '__main__':
    unittest.main()
