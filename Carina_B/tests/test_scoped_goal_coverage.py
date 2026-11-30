"""Scope exclusions are audited separately from missing variable bindings.

Model replies are fixed protocol fixtures. Verus integration tests below invoke
the installed local verifier; they are not claims about a dataset submission.
"""
import copy
import json
import tempfile
import unittest
from pathlib import Path

from Carina_B.carina_b.config import RunConfig, config_scope
from Carina_B.carina_b.dataset import load_sample
from Carina_B.carina_b.llm import LLMClient
from Carina_B.carina_b.pipeline import _binding_coverage, run_stage
from Carina_B.carina_b.spec_bindings import bind_specification, specification_goals
from Carina_B.carina_b.storage import read_json
from Carina_B.carina_b.verifier import discover_verus


def first_specification():
    return {
        'spec': ('pub open spec fn successor(n: int) -> int { n + 1 }\n'
                 'pub open spec fn decimal_bytes(n: nat) -> Seq<u8>\n'
                 '    decreases n\n'
                 '{\n'
                 '    if n < 10 { seq![(48 + n) as u8] }\n'
                 '    else { decimal_bytes(n / 10).push(((n % 10) + 48) as u8) }\n'
                 '}'),
        'contract': ('requires 0 <= {{input_n}} && {{input_n}} < 10,\n'
                     'ensures {{result}} == {{spec}}::successor({{input_n}}),\n'
                     '{{stdout}} == {{spec}}::decimal_bytes({{result}} as nat).push(10u8),'),
        'concept_mapping': [
            {'concept': '输入整数', 'spec_symbols': ['input_n']},
            {'concept': '返回的整数', 'spec_symbols': ['result']},
            {'concept': '打印的 UTF-8 字节序列', 'spec_symbols': ['stdout']}],
        'annotations': [],
        'attributes': [],
    }


def binding_response(mode='outside'):
    value = {'bindings': [
        {'symbol': 'input_n', 'expression': 'n as int'},
        {'symbol': 'result', 'expression': 'result as int'},
        {'symbol': 'stdout', 'expression': None}], 'locations': []}
    if mode == 'outside':
        value['excluded'] = [{'target': 'contract.ensures.1',
                              'reason': '计算函数只返回整数，打印由调用者完成。'}]
    elif mode == 'all_outside':
        value['excluded'] = [{'target': item['id'],
                              'reason': '该固定测试将目标标记在当前函数范围外。'}
                             for item in specification_goals(first_specification())]
    return value


class ScopedClient:
    model = 'fixed-scope-protocol-fixture'

    def __init__(self, mode='outside', repair=False):
        self.mode = mode
        self.repair = repair
        self.calls = []

    def complete_json(self, stage, function_id, prompt, payload, validator, schema):
        self.calls.append((stage, copy.deepcopy(payload)))
        if stage == 'agent1-req-round1':
            value = {'requirement': '1. 输入为零到九的整数。\n2. 计算输入加一。\n3. 打印计算结果并换行。'}
        elif stage == 'agent2-spec-round1':
            value = first_specification()
        elif stage == 'agent2-spec-round2':
            value = binding_response(self.mode)
        elif stage == 'agent3-repair-EX1' and self.repair:
            # EX1 is explicitly allowed to evolve the spec. This fixture tests
            # routing and scope bookkeeping, not original-requirement fidelity.
            value = {'functions': [{'name': 'solve', 'spec':
                                    first_specification()['spec'].replace('n + 1', 'n + 2')}],
                     'annotations': []}
        else:
            raise AssertionError('Unexpected model request: ' + stage)
        LLMClient._schema_check(value, schema)
        validator(value)
        return copy.deepcopy(value)


class ScopedCoverageTests(unittest.TestCase):
    def coverage(self, mode):
        first = first_specification()
        group = bind_specification(first, binding_response(mode), 'solve', [])
        return _binding_coverage({'functions': [group]}, first), group

    def test_outside_scope_is_complete_for_selected_function_but_not_for_whole_requirement(self):
        coverage, group = self.coverage('outside')
        self.assertTrue(coverage['complete'])
        self.assertFalse(coverage['all_goals_covered'])
        self.assertEqual(coverage['unbound'], [])
        self.assertEqual(coverage['outside_scope'], ['contract.ensures.1'])
        self.assertEqual(coverage['bound']['contract.ensures.0'], ['solve'])
        self.assertEqual(coverage['excluded'][0]['template'],
                         '{{stdout}} == {{spec}}::decimal_bytes({{result}} as nat).push(10u8)')
        self.assertTrue(group['contract'])

    def test_null_without_scope_exclusion_remains_an_unresolved_requirement(self):
        coverage, group = self.coverage('pending')
        self.assertFalse(coverage['complete'])
        self.assertFalse(coverage['all_goals_covered'])
        self.assertEqual(coverage['outside_scope'], [])
        self.assertEqual(coverage['unbound'], ['contract.ensures.1'])
        self.assertIn('_carina_spec_solve::successor((n as int))', group['contract'])
        self.assertEqual(group['unbound'][0]['symbols'], ['stdout'])

    def test_all_targets_outside_scope_cannot_create_a_proved_empty_task(self):
        coverage, group = self.coverage('all_outside')
        self.assertFalse(coverage['complete'])
        self.assertFalse(coverage['all_goals_covered'])
        self.assertFalse(coverage['unbound'])
        self.assertEqual(len(coverage['outside_scope']), 3)
        self.assertEqual(group['contract'], '')
        self.assertEqual(len(group['excluded']), 3)

    def test_goal_bound_to_one_function_is_not_lost_when_another_function_excludes_it(self):
        first = first_specification()
        compute = bind_specification(first, binding_response('outside'), 'solve', [])
        unrelated = bind_specification(first, binding_response('all_outside'), 'other', [])
        coverage = _binding_coverage({'functions': [compute, unrelated]}, first)
        self.assertTrue(coverage['complete'])
        self.assertFalse(coverage['all_goals_covered'])
        self.assertEqual(coverage['bound']['contract.requires.0'], ['solve'])
        self.assertEqual(coverage['outside_scope'], ['contract.ensures.1'])


@unittest.skipUnless(discover_verus(), 'Verus is not installed')
class ScopedGoalPipelineTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='carina-scoped-goal-fixture-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        configuration = config_scope(RunConfig(req_round2_enabled=False,
                                               repair_iterations=0, cheat=False))
        configuration.__enter__()
        self.addCleanup(configuration.__exit__, None, None, None)

    def prepare(self, body='n + 1', mode='outside', repair=False):
        path = self.root / 'case.json'
        path.write_text(json.dumps({'sample_id': 'scoped-computation-fixture',
                                    'description': 'For 0 <= n < 10, compute n + 1 and print it.',
                                    'code': 'fn solve(n: i64) -> i64 { ' + body + ' }',
                                    'correctness': body == 'n + 1'}), encoding='utf-8')
        sample = load_sample(path)
        sample.function = 'solve'
        run = self.root / 'run1'
        client = ScopedClient(mode, repair)
        run_stage('agent1', sample, run, client)
        run_stage('agent2', sample, run, client)
        return sample, run, client

    def test_actual_verus_proves_numeric_target_while_stdout_remains_explicitly_outside_scope(self):
        sample, run, client = self.prepare()
        first = read_json(run / 'agent2/spec_round1.json')
        source = (run / 'agent2/verification.rs').read_bytes()
        result = run_stage('verify', sample, run, client)
        self.assertEqual(result['status'], 'proved')
        self.assertTrue(result['binding_coverage']['complete'])
        self.assertFalse(result['binding_coverage']['all_goals_covered'])
        self.assertFalse(result['whole_program_requirement_proved'])
        self.assertEqual(result['binding_coverage']['outside_scope'], ['contract.ensures.1'])
        self.assertEqual((run / 'agent2/verification.rs').read_bytes(), source)
        self.assertEqual(read_json(run / 'agent2/spec_round1.json'), first)
        self.assertIn(b'fn decimal_bytes', source)
        self.assertIn(b'ensures', source)
        self.assertNotIn(b'== _carina_spec_solve::decimal_bytes', source)

    def test_applicable_but_unbound_stdout_blocks_a_proved_conclusion(self):
        sample, run, client = self.prepare(mode='pending')
        result = run_stage('verify', sample, run, client, cheat=True, cheat_iterations=1)
        self.assertEqual(result['status'], 'partial')
        self.assertFalse(result['binding_coverage']['complete'])
        self.assertEqual(result['binding_coverage']['unbound'], ['contract.ensures.1'])
        self.assertIsNone(result['proven'])
        self.assertFalse(any(stage.startswith('agent3') for stage, _ in client.calls))

    def test_all_excluded_targets_are_not_credited_as_function_correctness(self):
        sample, run, client = self.prepare(body='0', mode='all_outside')
        result = run_stage('verify', sample, run, client)
        self.assertNotEqual(result['status'], 'proved')
        self.assertFalse(result['binding_coverage']['complete'])
        self.assertFalse(result['whole_program_requirement_proved'])

    def test_outside_stdout_does_not_block_actual_ex1_reverification_of_numeric_goal(self):
        sample, run, client = self.prepare(body='n + 2', repair=True)
        result = run_stage('verify', sample, run, client, cheat=True, cheat_iterations=1)
        self.assertEqual(result['status'], 'unproved')
        cheating = result['cheat_verification']
        self.assertEqual(cheating['status'], 'proved')
        self.assertTrue(cheating['cheat']['applied'])
        self.assertFalse(cheating['whole_program_requirement_proved'])
        self.assertEqual(cheating['binding_coverage']['outside_scope'], ['contract.ensures.1'])
        self.assertEqual([stage for stage, _ in client.calls if stage.startswith('agent3')],
                         ['agent3-repair-EX1'])
        self.assertIn('n + 2', (run / 'agent3/EX1/verification.rs').read_text())


if __name__ == '__main__':
    unittest.main()
