"""Status-only gates; no models, source parsing, datasets or verifier runs."""
import copy
import unittest

from Carina_B.carina_b.repair_diagnostics import diagnostic_gate
from Carina_B.carina_b.verifier import classify_verification


class DiagnosticGateTests(unittest.TestCase):
    def assert_gate(self, result, eligible, category=None):
        gate = diagnostic_gate(result)
        self.assertIs(gate['eligible'], eligible)
        self.assertEqual(set(gate), {'eligible', 'category', 'reason'})
        self.assertTrue(gate['reason'])
        if category:
            self.assertEqual(gate['category'], category)
        return gate

    def test_only_unproved_and_spec_error_are_eligible(self):
        for status in ('unproved', 'spec_error'):
            with self.subTest(status=status):
                self.assert_gate({'status': status}, True, status)
                self.assert_gate(classify_verification({'status': status}), True, status)

    def test_completed_terminal_states_stop(self):
        for status in ('proved', 'partial', 'no_goals', 'unsupported'):
            with self.subTest(status=status):
                self.assert_gate(classify_verification({'status': status}), False, status)

    def test_execution_failure_statuses_stop(self):
        for status in ('unavailable', 'environment_error', 'configuration_error',
                       'source_error', 'tool_error', 'timeout', 'output_limit',
                       'process_error', 'missing_tool'):
            with self.subTest(status=status):
                self.assert_gate({'status': status}, False, 'execution_error')
                self.assert_gate({'status': status, 'detail_status': 'unproved'},
                                 False, 'execution_error')

    def test_execution_status_takes_priority_over_repairable_detail(self):
        for execution in ('error', 'failed', 'running', 'timeout'):
            with self.subTest(execution=execution):
                self.assert_gate({'status': 'unproved', 'execution_status': execution},
                                 False, 'execution_error')
                self.assert_gate({'status': 'complete', 'detail_status': 'spec_error',
                                  'execution_status': execution}, False, 'execution_error')

    def test_terminal_report_wrappers_use_detail_status(self):
        for status in ('unproved', 'spec_error', 'proved', 'partial', 'no_goals',
                       'unsupported', 'missing_tool'):
            with self.subTest(status=status):
                self.assert_gate({'status': 'complete', 'detail_status': status,
                                  'execution_status': 'complete'},
                                 status in {'unproved', 'spec_error'})

    def test_missing_or_unknown_verification_status_stops(self):
        for result in ({}, {'status': None}, {'status': 'complete'},
                       {'status': 'new_status'}, {'status': 'error'},
                       {'status': 'complete', 'detail_status': 'new_status'}):
            with self.subTest(result=result):
                self.assert_gate(result, False, 'unknown')

    def test_detail_does_not_override_a_terminal_or_unknown_outer_status(self):
        self.assert_gate({'status': 'proved', 'detail_status': 'unproved'}, False, 'proved')
        self.assert_gate({'status': 'unsupported', 'detail_status': 'spec_error'}, False, 'unsupported')
        self.assert_gate({'status': 'new_status', 'detail_status': 'unproved'}, False, 'unknown')
        self.assert_gate({'status': 'error', 'detail_status': 'unproved'}, False, 'unknown')
        self.assert_gate({'status': 'unproved', 'detail_status': 'timeout'}, False, 'execution_error')

    def test_diagnostic_text_does_not_override_status_or_choose_strategy(self):
        for reason in ("error[E0463]: can't find crate for `vstd`",
                       'error[E0433]: unresolved helper `_carina_spec_typo`',
                       'error: resource limit exceeded',
                       'error: unsupported feature',
                       'error: postcondition not satisfied',
                       'unknown diagnostic wording'):
            with self.subTest(reason=reason):
                self.assert_gate({'status': 'spec_error', 'reason': reason}, True, 'spec_error')
                self.assert_gate({'status': 'unproved', 'reason': reason}, True, 'unproved')

    def test_other_proof_fields_do_not_replace_verifier_status(self):
        self.assert_gate({'status': 'no_goals', 'proven': False,
                          'verification_outcome': 'unproved'}, False, 'no_goals')
        self.assert_gate({'status': 'unproved', 'proven': True,
                          'verification_outcome': 'proved'}, True, 'unproved')

    def test_input_result_is_preserved(self):
        result = classify_verification({'status': 'unproved', 'counts': {'errors': 1}})
        original = copy.deepcopy(result)
        self.assert_gate(result, True, 'unproved')
        self.assertEqual(result, original)


if __name__ == '__main__':
    unittest.main()
