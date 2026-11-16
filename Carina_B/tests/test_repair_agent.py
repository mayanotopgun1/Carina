import copy
import unittest
from unittest.mock import Mock

from Carina_B.arifact.agent.Agent3_ProofRepair.agent import (
    ProofRepairAgent, validate_cheat_repair, validate_proof_completion,
    validate_repair, validate_syntax_repair,
)
from Carina_B.carina_b.llm import LLMError
from Carina_B.carina_b.inventory import SourceError


class ProofRepairAgentTests(unittest.TestCase):
    def test_request_contains_actual_source_log_and_targets_only(self):
        source = 'fn multiply(a: i32, b: i32) -> i32 { a * b }'
        log = 'error: possible arithmetic underflow/overflow'
        answer = {'reason': '整数乘积的范围证明需要非线性算术推理。',
                  'functions': [{'name': 'multiply', 'attributes': ['#[verifier::nonlinear]']}]}
        expected = copy.deepcopy(answer)
        client = Mock()

        def respond(stage, local_id, prompt, payload, validator, schema):
            self.assertEqual(stage, 'agent3-repair-PS1')
            self.assertEqual(local_id, 'local-sample-id')
            self.assertEqual(payload, {'source': source, 'verification_log': log, 'functions': ['multiply']})
            self.assertNotIn('local-sample-id', prompt)
            self.assertNotIn('schema', payload)
            self.assertIn('#[verifier::nonlinear]', prompt)
            self.assertIn('#[verifier::rlimit(20)]', prompt)
            self.assertEqual(set(schema['required']), {'reason', 'functions'})
            self.assertFalse(schema['additionalProperties'])
            validator(answer)
            return answer

        client.complete_json.side_effect = respond
        result = ProofRepairAgent(client).situation1(source, log, ['multiply'], 'local-sample-id')
        self.assertEqual(result, expected)
        self.assertEqual(answer, expected)
        client.complete_json.assert_called_once()

    def test_no_annotation_needed_returns_empty_functions(self):
        answer = {'reason': '缺失的循环不变式无法通过函数证明注解补充。', 'functions': []}
        client = Mock()
        client.complete_json.return_value = answer
        self.assertEqual(ProofRepairAgent(client).situation1('fn f() {}', 'proof failed', ['f'], 'id'), answer)

    def test_resource_annotation_and_multiple_functions(self):
        answer = {'reason': '分别补充非线性推理与证明资源额度。', 'functions': [
            {'name': 'first', 'attributes': ['#[verifier::nonlinear]']},
            {'name': 'second', 'attributes': ['#[verifier::rlimit(20)]']},
        ]}
        validate_repair(answer, ['first', 'second'])

    def test_invalid_output_rejected_even_if_client_does_not_validate(self):
        cases = [
            {'reason': '需要注解', 'functions': [{'name': 'other', 'attributes': ['#[verifier::nonlinear]']}]},
            {'reason': '需要注解', 'functions': [{'name': 'f', 'attributes': []}]},
            {'reason': '需要注解', 'functions': [
                {'name': 'f', 'attributes': ['#[verifier::nonlinear]']},
                {'name': 'f', 'attributes': ['#[verifier::rlimit(20)]']},
            ]},
            {'reason': ' ', 'functions': []},
            {'reason': '依据', 'functions': [], 'source': 'replacement source'},
            {'reason': '依据', 'functions': [{'name': 'f', 'attributes': ['#[verifier::nonlinear]'], 'contract': 'ensures true,'}]},
        ]
        for answer in cases:
            with self.subTest(answer=answer):
                client = Mock()
                client.complete_json.return_value = answer
                with self.assertRaises(ValueError):
                    ProofRepairAgent(client).situation1('fn f() {}', 'proof failed', ['f'], 'id')

    def test_unchecked_assumptions_or_source_injection_rejected(self):
        for attribute in ('#[verifier::external_body]', '#[cfg(false)]',
                          '#[verifier::nonlinear]\nfn bypass() {}', '#[verifier::rlimit(0)]'):
            with self.subTest(attribute=attribute):
                answer = {'reason': '依据', 'functions': [{'name': 'f', 'attributes': [attribute]}]}
                with self.assertRaises(SourceError):
                    validate_repair(answer, ['f'])

    def test_missing_source_log_or_target_fails_before_request(self):
        client = Mock()
        for source, log, functions in [('', 'log', ['f']), ('fn f() {}', '', ['f']),
                                       ('fn f() {}', 'log', []), ('fn f() {}', 'log', ['f', 'f'])]:
            with self.subTest(source=source, log=log, functions=functions):
                with self.assertRaises(LLMError):
                    ProofRepairAgent(client).situation1(source, log, functions, 'id')
        client.complete_json.assert_not_called()

    def test_syntax_request_contains_current_material_and_preserves_partial_patch(self):
        source = 'fn increment(x: i32) -> i32 { x + 1 }'
        log = 'error: expected `,`'
        specification = {'functions': [{
            'name': 'increment', 'spec': '',
            'contract': 'ensures result as int == x as int + 1;', 'attributes': [],
        }]}
        original = copy.deepcopy(specification)
        answer = {'reason': '修正合约条款的分隔符。', 'functions': [{
            'name': 'increment', 'contract': 'ensures result as int == x as int + 1,',
        }]}
        client = Mock()

        def respond(stage, local_id, prompt, payload, validator, schema):
            self.assertEqual(stage, 'agent3-repair-PS2')
            self.assertEqual(local_id, 'local-id')
            self.assertEqual(payload, {'source': source, 'verification_log': log,
                                       'functions': ['increment'], 'specification': original})
            self.assertNotIn('local-id', prompt)
            self.assertNotIn('schema', payload)
            self.assertIn('task.specification', prompt)
            self.assertEqual(set(schema['required']), {'reason', 'functions'})
            self.assertFalse(schema['properties']['functions']['items']['additionalProperties'])
            validator(answer)
            return answer

        client.complete_json.side_effect = respond
        result = ProofRepairAgent(client).situation2(source, log, ['increment'], 'local-id', specification)
        self.assertEqual(result, answer)
        self.assertEqual(specification, original)
        self.assertNotIn('spec', result['functions'][0])
        client.complete_json.assert_called_once()

    def test_syntax_repair_accepts_each_generated_field_and_empty_decision(self):
        for fields in ({'spec': 'pub open spec fn zero() -> int { 0 }'},
                       {'contract': ''}, {'attributes': []},
                       {'spec': '', 'contract': 'ensures result == 0,',
                        'attributes': ['#[verifier::nonlinear]']}):
            with self.subTest(fields=fields):
                answer = {'reason': '修正规约写法。', 'functions': [{'name': 'f', **fields}]}
                validate_syntax_repair(answer, ['f'])
        validate_syntax_repair({'reason': '本次无需修改。', 'functions': []}, ['f'])

    def test_invalid_syntax_patch_rejected_even_without_client_validation(self):
        cases = [
            {'reason': '依据', 'functions': [{'name': 'f'}]},
            {'reason': '依据', 'functions': [{'name': 'other', 'spec': ''}]},
            {'reason': '依据', 'functions': [{'name': 'f', 'source': 'replacement source'}]},
            {'reason': '依据', 'functions': [], 'source': 'replacement source'},
            {'reason': '依据', 'functions': [{'name': 'f', 'contract': None}]},
            {'reason': '依据', 'functions': [{'name': 'f', 'spec': 1}]},
            {'reason': '依据', 'functions': [{'name': 'f', 'spec': ''}, {'name': 'f', 'contract': ''}]},
        ]
        specification = {'functions': [{'name': 'f', 'spec': '', 'contract': '', 'attributes': []}]}
        for answer in cases:
            with self.subTest(answer=answer):
                client = Mock()
                client.complete_json.return_value = answer
                with self.assertRaises(ValueError):
                    ProofRepairAgent(client).situation2('fn f() {}', 'syntax error', ['f'], 'id', specification)

    def test_syntax_patch_rejects_unchecked_attributes(self):
        answer = {'reason': '依据', 'functions': [{'name': 'f', 'attributes': ['#[verifier::external_body]']}]}
        with self.assertRaises(SourceError):
            validate_syntax_repair(answer, ['f'])

    def test_syntax_input_requires_matching_specification_and_filters_local_metadata(self):
        client = Mock()
        client.complete_json.return_value = {'reason': '无需修改。', 'functions': []}
        for specification in (None, {}, {'functions': []},
                              {'functions': [{'name': 'other', 'spec': '', 'contract': ''}]},
                              {'functions': [{'name': 'f', 'spec': None, 'contract': ''}]},
                              {'functions': [{'name': 'f', 'spec': '', 'contract': ''},
                                             {'name': 'f', 'spec': '', 'contract': ''}]}):
            with self.subTest(specification=specification):
                with self.assertRaises(LLMError):
                    ProofRepairAgent(client).situation2('fn f() {}', 'syntax error', ['f'], 'id', specification)
        client.complete_json.assert_not_called()
        specification = {'sample_id': 'local-only', 'correctness': False, 'functions': [{
            'name': 'f', 'spec': '', 'contract': '', 'attributes': [], 'status': 'local-only',
        }]}
        ProofRepairAgent(client).situation2('fn f() {}', 'syntax error', ['f'], 'id', specification)
        payload = client.complete_json.call_args.args[3]
        self.assertEqual(payload['specification'], {'functions': [{
            'name': 'f', 'spec': '', 'contract': '', 'attributes': [],
        }]})

    def test_cheat_request_uses_latest_source_full_implementation_and_local_field_patch(self):
        source = 'fn solve(x: i32) -> (result: i32) ensures result == x + 1, { x }'
        implementation = 'fn solve(x: i32) -> i32 { x }\nfn main() { println!("{}", solve(1)); }'
        log = 'error: postcondition not satisfied'
        specification = {'sample_id': 'local-case-id', 'correctness': False, 'functions': [{
            'name': 'solve', 'spec': '', 'contract': 'ensures result == x + 1,',
            'attributes': [], 'judge_status': 'local-only',
        }]}
        original = copy.deepcopy(specification)
        answer = {'reason': '按现有返回行为调整合约以通过本次验证。',
                  'functions': [{'name': 'solve', 'contract': 'ensures result == x,'}]}
        client = Mock()

        def respond(stage, local_id, prompt, payload, validator, schema):
            self.assertEqual(stage, 'agent3-repair-EX1')
            self.assertEqual(local_id, 'local-case-id')
            self.assertEqual(payload, {
                'source': source, 'verification_log': log, 'functions': ['solve'],
                'implementation': implementation,
                'specification': {'functions': [{
                    'name': 'solve', 'spec': '', 'contract': 'ensures result == x + 1,',
                    'attributes': [],
                }]},
            })
            self.assertNotIn('local-case-id', prompt)
            self.assertNotIn('correctness', str(payload))
            self.assertNotIn('judge_status', str(payload))
            self.assertIn('作弊修复', prompt)
            self.assertIn('实现是固定输入', prompt)
            self.assertEqual(set(schema['required']), {'reason', 'functions'})
            fields = schema['properties']['functions']['items']
            self.assertFalse(fields['additionalProperties'])
            self.assertEqual(set(fields['properties']), {'name', 'spec', 'contract', 'attributes'})
            validator(answer)
            return answer

        client.complete_json.side_effect = respond
        result = ProofRepairAgent(client).situation3(
            source, log, ['solve'], 'local-case-id', specification, implementation)
        self.assertEqual(result, answer)
        self.assertEqual(specification, original)
        self.assertNotIn('spec', result['functions'][0])
        client.complete_json.assert_called_once()

    def test_cheat_repair_accepts_specification_changes_and_empty_decision(self):
        validate_cheat_repair({'reason': '调整合约。', 'functions': [{
            'name': 'f', 'contract': 'requires x == 0, ensures result == 0,',
            'spec': '', 'attributes': ['#[verifier::nonlinear]'],
        }]}, ['f'])
        validate_cheat_repair({'reason': '没有可应用的调整。', 'functions': []}, ['f'])

    def test_cheat_response_cannot_replace_implementation_or_signature(self):
        for field in ('source', 'body', 'signature', 'implementation'):
            with self.subTest(field=field):
                answer = {'reason': '调整。', 'functions': [{'name': 'f', field: 'fn f() {}'}]}
                client = Mock()
                client.complete_json.return_value = answer
                with self.assertRaises(ValueError):
                    ProofRepairAgent(client).situation3(
                        'fn f() {}', 'proof failed', ['f'], 'id',
                        {'functions': [{'name': 'f', 'spec': '', 'contract': '', 'attributes': []}]},
                        'fn f() {}')
        for answer in ({'reason': '调整。', 'functions': [], 'source': 'replacement source'},
                       {'reason': '调整。', 'functions': [{'name': 'other', 'contract': ''}]},
                       {'reason': '调整。', 'functions': [{'name': 'f'}]}):
            with self.subTest(answer=answer), self.assertRaises(ValueError):
                validate_cheat_repair(answer, ['f'])

    def test_cheat_repair_keeps_proof_attribute_validation(self):
        for attribute in ('#[verifier::external_body]', '#[cfg(false)]',
                          '#[verifier::nonlinear]\nfn replacement() {}'):
            with self.subTest(attribute=attribute), self.assertRaises(SourceError):
                validate_cheat_repair({'reason': '调整。', 'functions': [{
                    'name': 'f', 'attributes': [attribute],
                }]}, ['f'])

    def test_cheat_patch_rejects_scope_escape_and_implementation_in_contract(self):
        cases = [
            ('spec', '}\nfn replacement() {}\nmod restored {'),
            ('spec', 'pub open spec fn truth() -> bool { true '),
            ('contract', 'ensures true, { false } fn decoy()'),
            ('contract', 'ensures true, } mod decoy {'),
            ('contract', 'ensures (true],'),
        ]
        for keyword in ('mod', 'use', 'impl', 'struct', 'enum', 'trait', 'const',
                        'static', 'extern', 'proof', 'exec'):
            cases.append(('contract', 'ensures true, ' + keyword + ' injected'))
        for field, text in cases:
            with self.subTest(field=field, text=text), self.assertRaises(SourceError):
                validate_cheat_repair({'reason': '调整。', 'functions': [{
                    'name': 'f', field: text,
                }]}, ['f'])

    def test_cheat_patch_accepts_balanced_quantifiers_math_functions_and_literals(self):
        validate_cheat_repair({'reason': '调整数学定义和量词合约。', 'functions': [{
            'name': 'f',
            'spec': ('pub open spec fn all_nonnegative(xs: Seq<int>) -> bool {\n'
                     '    forall|i: int| 0 <= i < xs.len() ==> #[trigger] xs[i] >= 0\n'
                     '}\nproof fn identity(x: int) ensures x == x {}'),
            'contract': ('ensures forall|i: int| 0 <= i < xs.len() ==> '
                         '#[trigger] xs[i] >= 0,\n'
                         '    { let n = xs.len(); n >= 0 },\n'
                         '    "fn proof {[(" == "fn proof {[(",\n'
                         '/* } fn replacement() { */'),
        }]}, ['f'])

    def test_cheat_input_requires_full_implementation_before_request(self):
        client = Mock()
        specification = {'functions': [{'name': 'f', 'spec': '', 'contract': '', 'attributes': []}]}
        for implementation in (None, '', '  ', {'code': 'fn f() {}'}):
            with self.subTest(implementation=implementation), self.assertRaises(LLMError):
                ProofRepairAgent(client).situation3(
                    'fn f() {}', 'proof failed', ['f'], 'id', specification, implementation)
        client.complete_json.assert_not_called()

    def proof_sites(self):
        return [
            {'id': 'solve.loop1', 'function': 'solve', 'kind': 'invariant',
             'line': 3, 'context': 'while i < n {'},
            {'id': 'solve.entry', 'function': 'solve', 'kind': 'proof',
             'line': 1, 'context': 'fn solve(n: u32) -> u32 {'},
        ]

    def test_proof_completion_reads_current_source_log_sites_and_owned_annotations(self):
        source = ('fn solve(n: u32) -> u32 {\nlet mut i = 0;\n'
                  'while i < n { i += 1; }\ni\n}')
        log = 'error: postcondition not satisfied'
        sites = self.proof_sites()
        sites[0]['local_offset'] = 42
        annotations = [{'site': 'solve.loop1', 'kind': 'invariant', 'text': 'invariant i <= n,'}]
        original_sites, original_annotations = copy.deepcopy(sites), copy.deepcopy(annotations)
        answer = {'reason': '用循环进度连接最终返回值与目标上界。', 'annotations': [
            {'site': 'solve.loop1', 'kind': 'invariant', 'text': 'invariant 0 <= i <= n,'},
        ]}
        client = Mock()

        def respond(stage, local_id, prompt, payload, validator, schema):
            self.assertEqual(stage, 'agent3-repair-PS3')
            self.assertEqual(local_id, 'local-id')
            self.assertEqual(payload, {
                'source': source, 'verification_log': log, 'functions': ['solve'],
                'sites': self.proof_sites(), 'annotations': original_annotations,
            })
            self.assertNotIn('local-id', prompt)
            self.assertNotIn('local_offset', str(payload))
            self.assertIn('task.sites', prompt)
            self.assertIn('task.annotations', prompt)
            self.assertIn('既有规约', prompt)
            self.assertEqual(set(schema['required']), {'reason', 'annotations'})
            self.assertFalse(schema['properties']['annotations']['items']['additionalProperties'])
            validator(answer)
            return answer

        client.complete_json.side_effect = respond
        actual = ProofRepairAgent(client).proof_completion(
            source, log, ['solve'], 'local-id', sites, annotations)
        self.assertEqual(actual, answer)
        self.assertEqual(sites, original_sites)
        self.assertEqual(annotations, original_annotations)
        client.complete_json.assert_called_once()

    def test_proof_completion_accepts_local_updates_removals_and_empty_decision(self):
        sites = self.proof_sites()
        for annotations in ([], [{'site': 'solve.loop1', 'kind': 'invariant', 'text': ''}],
                            [{'site': 'solve.entry', 'kind': 'proof', 'text': 'assert(n >= 0);'}]):
            with self.subTest(annotations=annotations):
                validate_proof_completion({'reason': '更新证明材料。', 'annotations': annotations}, sites)

    def test_proof_completion_rejects_unknown_fields_sites_kinds_and_duplicates(self):
        valid = {'site': 'solve.loop1', 'kind': 'invariant', 'text': 'invariant i <= n,'}
        cases = [
            {'reason': '依据', 'annotations': [], 'source': 'replacement source'},
            {'reason': '依据', 'annotations': [{**valid, 'body': 'i = n;'}]},
            {'reason': '依据', 'annotations': [{**valid, 'site': 'other.loop1'}]},
            {'reason': '依据', 'annotations': [{**valid, 'kind': 'proof'}]},
            {'reason': '依据', 'annotations': [valid, dict(valid)]},
            {'reason': '依据', 'annotations': [{**valid, 'text': None}]},
            {'reason': ' ', 'annotations': []},
            {'reason': '依据', 'functions': []},
        ]
        for answer in cases:
            with self.subTest(answer=answer):
                client = Mock()
                client.complete_json.return_value = answer
                with self.assertRaises(ValueError):
                    ProofRepairAgent(client).proof_completion(
                        'fn solve() {}', 'proof failed', ['solve'], 'id', self.proof_sites(), [])

    def test_proof_completion_rejects_invalid_site_context_before_request(self):
        client = Mock()
        sites = self.proof_sites()
        invalid_sites = [None, [], [sites[0], dict(sites[0])],
                         [{**sites[0], 'function': 'other'}],
                         [{**sites[0], 'line': True}], [{**sites[0], 'line': 0}],
                         [{**sites[0], 'context': ''}], [{**sites[0], 'kind': 'source'}]]
        for value in invalid_sites:
            with self.subTest(sites=value), self.assertRaises(LLMError):
                ProofRepairAgent(client).proof_completion(
                    'fn solve() {}', 'proof failed', ['solve'], 'id', value, [])
        with self.assertRaises(LLMError):
            ProofRepairAgent(client).proof_completion(
                'fn solve() {}', 'proof failed', ['solve'], 'id', sites, None)
        client.complete_json.assert_not_called()

    def test_proof_completion_validates_owned_annotations_before_request(self):
        client = Mock()
        with self.assertRaises(ValueError):
            ProofRepairAgent(client).proof_completion(
                'fn solve() {}', 'proof failed', ['solve'], 'id', self.proof_sites(),
                [{'site': 'missing', 'kind': 'proof', 'text': 'assert(true);'}])
        client.complete_json.assert_not_called()


if __name__ == '__main__':
    unittest.main()
