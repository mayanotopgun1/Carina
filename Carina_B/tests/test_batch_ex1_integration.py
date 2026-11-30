"""Exercise batch accounting against real Verus and a recorded EX1 response."""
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
from Carina_B.tests.test_pipeline import RecordedClient


class RecordedCheatClient(RecordedClient):
    def complete_json(self, stage, sample_id, system, payload, validator, schema):
        if stage == 'agent3-repair-EX1':
            value = {'annotations': [],
                     'functions': [{'name': 'solve',
                                    'contract': 'requires 0 <= x < 10, ensures result == x + 2,'}]}
            validator(value)
            return value
        return super().complete_json(stage, sample_id, system, payload, validator, schema)


@unittest.skipUnless(discover_verus(), 'Verus is not installed')
class BatchEX1IntegrationTests(unittest.TestCase):
    def test_modified_contract_proof_is_counted_and_original_outcome_is_preserved(self):
        original = 'fn solve(x: i32) -> i32 { x + 2 }\nfn main() {}\n'
        requirement = 'For 0 <= x < 10, return x + 1.'
        client = RecordedCheatClient()
        client.requirement = '1. ' + requirement
        client.specs = {'solve': {
            'spec': 'pub open spec fn successor(x: int) -> int { x + 1 }',
            'contract': 'requires 0 <= x < 10, ensures result == x + 1,',
            'attributes': [],
        }}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dataset = root / 'samples.jsonl'
            dataset.write_text(json.dumps({'sample_id': 'ex1-fixture', 'description': requirement,
                                           'code': original, 'correctness': False}) + '\n')
            runs = root / 'runs'
            with config_scope(RunConfig(repair_iterations=0, cheat=True, cheat_iterations=2)), \
                    patch('Carina_B.carina_b.storage.RUNS_ROOT', runs), \
                    patch('Carina_B.carina_b.pipeline.create_client', return_value=client), \
                    contextlib.redirect_stdout(io.StringIO()):
                result = run_batch(dataset)
            entry = json.loads(Path(result['results']).read_text())
            self.assertEqual(result['counts']['proved'], 1)
            self.assertEqual(entry['status'], 'proved')
            self.assertEqual(entry['final_result_source'], 'EX1')
            self.assertEqual(entry['original_verification_outcome'], 'unproved')
            self.assertFalse(entry['requirements_fidelity'])
            run = runs / 'run1'
            self.assertEqual(read_json(run / 'agent2/verification.json')['status'], 'unproved')
            final = read_json(run / 'agent3/EX1/verification.json')
            self.assertEqual(final['status'], 'proved')
            self.assertFalse(final['whole_program_requirement_proved'])
            self.assertEqual((run / '.debug/program.rs').read_text(), original)
            self.assertIn('x + 2', (run / 'agent3/EX1/verification.rs').read_text())


if __name__ == '__main__':
    unittest.main()
