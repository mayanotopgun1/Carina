"""Non-main scope orchestration fixtures; these are not dataset outcomes."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_B.carina_b.config import RunConfig, config_scope
from Carina_B.carina_b.dataset import Sample
from Carina_B.carina_b.inventory import SourceError
from Carina_B.carina_b.pipeline import run_pipeline, run_stage
from Carina_B.carina_b.storage import read_json, write_json
from Carina_B.carina_b.verifier import classify_verification, discover_verus
from Carina_B.tests import test_pipeline as fixtures


SOURCE = '''use std::io;
fn helper(x: i32) -> i32 { x + 1 }
fn solve(x: i32) -> i32 { helper(x) }
fn main() {
    let mut text = String::new();
    io::stdin().read_line(&mut text).unwrap();
    println!("{}", solve(1));
}
'''


class NonMainPipelineTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.run = Path(temporary.name) / 'run1'
        scope = config_scope(RunConfig(req_round2_enabled=False, repair_iterations=2, cheat=False))
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        self.sample = Sample('synthetic-nonmain-scope', 'For 0 <= x < 10, return x+1.',
                             SOURCE, 'synthetic-fixture', 0, {'correctness': None})
        self.client = fixtures.RecordedClient()
        self.client.diagnosis = 'proof_config'
        self.client.specs = {
            name: {'spec': 'pub open spec fn successor(x: int) -> int { x + 1 }',
                   'contract': 'requires 0 <= x < 10, ensures result == x + 1,', 'attributes': []}
            for name in ('helper', 'solve')}
        self.client.repair = {'reason': 'Synthetic proof configuration for orchestration.',
                              'functions': [{'name': 'solve', 'attributes': ['#[verifier::rlimit(10)]']}]}

    def generate(self):
        run_stage('agent1', self.sample, self.run, self.client, exclude_main=True)
        run_stage('agent2', self.sample, self.run, self.client)

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_actual_verus_checks_interdependent_functions_and_preserves_the_io_entry(self):
        result = run_pipeline(self.sample, self.run, self.client, exclude_main=True, repair_iterations=0)
        self.assertEqual(result['verification']['status'], 'proved')
        self.assertEqual(result['verification']['proof_scope'], 'non_main_functions')
        self.assertEqual(result['verification']['verified_functions'], ['helper', 'solve'])
        self.assertEqual(result['verification']['excluded_functions'], ['main'])
        self.assertFalse(result['verification']['whole_program_requirement_proved'])
        self.assertEqual((self.run / '.debug/program.rs').read_text(), SOURCE)
        self.assertFalse((self.run / '.debug/output_trace.json').exists())
        self.assertEqual([group['name'] for group in read_json(self.run / 'agent2/spec_round2.json')['functions']],
                         ['helper', 'solve'])
        unit = (self.run / 'agent2/verification.rs').read_text()
        self.assertTrue(unit.rstrip().endswith(SOURCE[SOURCE.index('fn main()'):].rstrip()))
        self.assertIn('fn solve(x: i32)', unit)

    def test_later_verify_and_repair_inherit_the_scope_without_rewrapping_main(self):
        self.generate()
        submitted = []

        def verify(path, directory):
            submitted.append(path.read_text())
            log = directory / 'verification.log'
            log.write_text('Synthetic diagnostic for orchestration.\n')
            result = classify_verification({'status': 'unproved' if len(submitted) == 1 else 'proved',
                                            'unit': str(path), 'log': str(log)})
            write_json(directory / 'verification.json', result)
            return result

        with patch('Carina_B.carina_b.verifier.RustVerifier.verify', side_effect=verify):
            result = run_stage('verify', self.sample, self.run, self.client, repair_iterations=1)
        self.assertEqual(result['status'], 'proved')
        self.assertEqual(len(submitted), 2)
        main = SOURCE[SOURCE.index('fn main()'):].rstrip()
        for unit in submitted:
            self.assertTrue(unit.rstrip().endswith(main))
            self.assertIn('io::stdin()', unit)
        self.assertEqual(result['excluded_functions'], ['main'])
        self.assertEqual(result['verified_functions'], ['helper', 'solve'])
        self.assertIn('#[verifier::rlimit(10)]', submitted[-1])

    def test_edited_main_inside_verus_cannot_be_reported_as_excluded(self):
        self.generate()
        path = self.run / 'agent2/verification.rs'
        source = path.read_text()
        main = SOURCE[SOURCE.index('fn main()'):].rstrip()
        proof = source[:source.index(main)].rstrip()
        edited = proof[:-1] + '\n' + main + '\n}\n'
        path.write_text(edited)
        with patch('Carina_B.carina_b.verifier.RustVerifier.verify') as verify:
            with self.assertRaisesRegex(SourceError, 'main is inside verus'):
                run_stage('verify', self.sample, self.run, self.client)
        verify.assert_not_called()
        self.assertEqual(path.read_text(), edited)


if __name__ == '__main__':
    unittest.main()
