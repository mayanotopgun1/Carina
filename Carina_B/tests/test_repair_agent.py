import copy
import json
import unittest
from unittest.mock import Mock

from Carina_B.arifact.agent.Agent3_ProofRepair.agent import (
    ProofRepairAgent, validate_cheat_repair, validate_diagnosis, validate_proof_completion,
    validate_repair, validate_syntax_repair,
)
from Carina_B.carina_b.llm import LLMError
from Carina_B.carina_b.inventory import SourceError


class ProofRepairAgentTests(unittest.TestCase):
    def test_diagnosis_reads_actual_material_and_returns_only_the_selected_kind(self):
        source, log = 'fn solve() {}', 'error: postcondition not satisfied'
        client = Mock()

        def respond(stage, local_id, prompt, payload, validator, schema):
            self.assertEqual(stage, 'agent3-diagnose')
            self.assertEqual(local_id, 'local-function-id')
            self.assertEqual(payload, {'source': source, 'verification_log': log, 'functions': ['solve']})
            self.assertEqual(set(schema['required']), {'kind'})
            self.assertFalse(schema['additionalProperties'])
            self.assertEqual(set(schema['properties']['kind']['enum']),
                             {'syntax', 'proof_config', 'proof_completion', 'other'})
            for header in ('【总结】', '【输入】', '【输出】'):
                self.assertIn(header, prompt)
            for token in ('#[verifier::nonlinear]', '#[verifier::rlimit(20)]', 'invariant', 'assert'):
                self.assertIn(token, prompt)
            self.assertNotRegex(prompt, r'\b(?:PS[1234]|EX1|Agent\d*|run|cache)\b')
            self.assertNotIn('local-function-id', prompt)
            self.assertNotIn('schema', payload)
            answer = {'kind': 'proof_completion'}
            validator(answer)
            return answer

        client.complete_json.side_effect = respond
        self.assertEqual(ProofRepairAgent(client).diagnose(source, log, ['solve'], 'local-function-id'),
                         {'kind': 'proof_completion'})
        client.complete_json.assert_called_once()

    def test_diagnosis_validates_the_exact_answer_even_without_client_validation(self):
        for kind in ('syntax', 'proof_config', 'proof_completion', 'other'):
            validate_diagnosis({'kind': kind})
        for answer in ({'kind': 'PS2'}, {'kind': 'blocked'}, {'kind': None}, {}, [], 'syntax',
                       {'kind': 'syntax', 'reason': 'Extra analysis.'},
                       {'kind': 'syntax', 'action': 'Extra advice.'}):
            client = Mock()
            client.complete_json.return_value = answer
            with self.subTest(answer=answer), self.assertRaises(ValueError):
                ProofRepairAgent(client).diagnose('fn solve() {}', 'log', ['solve'], 'id')

    def test_diagnosis_history_projects_public_fields_and_copies_nested_material(self):
        history = [{
            'diagnosis': {'kind': 'proof_config', 'strategy': 'PS1', 'sample_id': 'local-id'},
            'decision': {'reason': 'The setting was already present.', 'functions': [{
                'name': 'solve', 'attributes': ['#[verifier::nonlinear]'],
                'sample_id': 'local-id', 'api_key': 'local-private-metadata'}],
                'decision_path': '/local/round1/repair.json'},
            'outcome': {'status': 'no_change', 'reason': 'No source change was applied.',
                        'path': '/local/round1'},
            'strategy': 'PS1', 'run': '/local/run1', 'api_key': 'local-private-metadata',
        }, {
            'diagnosis': {'kind': 'proof_completion'},
            'decision': {'reason': 'Supply the loop induction relation.', 'annotations': [{
                'site': 'solve.loop1', 'kind': 'invariant', 'text': 'invariant i <= n,',
                'local_offset': 99}]},
            'outcome': {'status': 'unproved', 'reason': 'A postcondition remains unproved.'},
        }]
        original = copy.deepcopy(history)
        expected = [{
            'diagnosis': {'kind': 'proof_config'},
            'decision': {'reason': 'The setting was already present.', 'functions': [{
                'name': 'solve', 'attributes': ['#[verifier::nonlinear]']}]},
            'outcome': {'status': 'no_change', 'reason': 'No source change was applied.'},
        }, {
            'diagnosis': {'kind': 'proof_completion'},
            'decision': {'reason': 'Supply the loop induction relation.', 'annotations': [{
                'site': 'solve.loop1', 'kind': 'invariant', 'text': 'invariant i <= n,'}]},
            'outcome': {'status': 'unproved', 'reason': 'A postcondition remains unproved.'},
        }]
        client = Mock()

        def respond(stage, local_id, prompt, payload, validator, schema):
            self.assertEqual(payload['history'], expected)
            self.assertEqual(set(payload), {'source', 'verification_log', 'functions', 'history'})
            for private in ('local-id', 'local-private-metadata', '/local/', 'PS1', 'local_offset'):
                self.assertNotIn(private, str(payload))
            payload['history'][0]['decision']['functions'][0]['attributes'].append('payload mutation')
            payload['history'][1]['decision']['annotations'][0]['text'] = 'payload mutation'
            payload['history'][0]['outcome']['status'] = 'payload mutation'
            return {'kind': 'proof_completion'}

        client.complete_json.side_effect = respond
        result = ProofRepairAgent(client).diagnose('fn solve() {}', 'actual log', ['solve'], 'id', history)
        self.assertEqual(result, {'kind': 'proof_completion'})
        self.assertEqual(history, original)

    def test_diagnosis_accepts_history_without_a_suggestion_and_rejects_malformed_history(self):
        client = Mock()
        client.complete_json.return_value = {'kind': 'other'}
        history = [{'diagnosis': {'kind': 'other'}, 'outcome': {
            'status': 'other', 'reason': 'No supported repair was selected.'}}]
        self.assertEqual(ProofRepairAgent(client).diagnose('fn solve() {}', 'log', ['solve'], 'id', history),
                         {'kind': 'other'})
        self.assertEqual(ProofRepairAgent(client).diagnose('fn solve() {}', 'log', ['solve'], 'id', []),
                         {'kind': 'other'})
        self.assertEqual(client.complete_json.call_args.args[3]['history'], [])
        base = {'diagnosis': {'kind': 'syntax'},
                'decision': {'reason': 'Recorded suggestion.', 'functions': []},
                'outcome': {'status': 'no_change', 'reason': 'No source change.'}}
        cases = ['invalid', {}, [None], [[]], [{}],
                 [{**base, 'diagnosis': None}], [{**base, 'diagnosis': {'kind': 'PS2'}}],
                 [{**base, 'outcome': None}], [{**base, 'outcome': {'status': '', 'reason': 'Unknown.'}}],
                 [{**base, 'outcome': {'status': 'no_change'}}],
                 [{**base, 'decision': {'reason': 'Recorded.', 'annotations': []}}],
                 [{**base, 'diagnosis': {'kind': 'other'}}]]
        for invalid in cases:
            failing = Mock()
            with self.subTest(history=invalid), self.assertRaises(LLMError):
                ProofRepairAgent(failing).diagnose('fn solve() {}', 'log', ['solve'], 'id', invalid)
            failing.complete_json.assert_not_called()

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

    def test_model_validation_feedback_explains_fields_without_internal_strategy_names(self):
        cases = [
            ('PS1', {'reason': 'Proposed change.', 'functions': [], 'extra': True},
             ValueError, ('reason', 'functions')),
            ('PS1', {'reason': 'Proposed change.', 'functions': [{'name': 'solve'}]},
             ValueError, ('name', 'attributes')),
            ('PS2', {'reason': 'Proposed change.', 'functions': [{'name': 'solve'}]},
             ValueError, ('name', 'spec', 'contract', 'attributes')),
            ('PS3', {'reason': 'Proposed change.', 'annotations': [{'site': 'solve.loop1'}]},
             ValueError, ('site', 'kind', 'text')),
            ('PS3', {'reason': 'Proposed change.', 'annotations': [{
                'site': 'solve.loop1', 'kind': 'invariant', 'text': 'i = n;'}]},
             SourceError, ('proof annotation', 'assignment')),
        ]
        for strategy, invalid, error_type, fields in cases:
            with self.subTest(strategy=strategy, invalid=invalid):
                client = Mock()

                def respond(stage, local_id, prompt, payload, validator, schema):
                    with self.assertRaises(error_type) as raised:
                        validator(invalid)
                    self.assertIs(type(raised.exception), error_type)
                    feedback = str(raised.exception)
                    self.assertNotRegex(feedback, r'(?i)\b(?:PS\d+|Agent\d*|Round\d*)\b')
                    for field in fields:
                        self.assertIn(field, feedback)
                    field = 'annotations' if strategy == 'PS3' else 'functions'
                    answer = {'reason': 'No additional change.', field: []}
                    validator(answer)
                    return answer

                client.complete_json.side_effect = respond
                self.normal_call(strategy, client, None)
                client.complete_json.assert_called_once()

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
            'name': 'f', 'spec': 'pub open spec fn identity(x: int) -> int { x }',
            'contract': 'ensures true,', 'attributes': ['#[verifier::rlimit(10)]'],
            'status': 'local-only',
            'concept_mapping': [{'concept': 'returned value', 'spec_symbols': ['identity.result']}],
        }]}
        original = copy.deepcopy(specification)
        ProofRepairAgent(client).situation2('fn f() {}', 'syntax error', ['f'], 'id', specification)
        payload = client.complete_json.call_args.args[3]
        self.assertEqual(payload['specification'], {'functions': [{
            'name': 'f', 'spec': 'pub open spec fn identity(x: int) -> int { x }',
            'contract': 'ensures true,', 'attributes': ['#[verifier::rlimit(10)]'],
        }]})
        self.assertNotIn('concept_mapping', json.dumps(payload))
        self.assertEqual(specification, original)

    def test_cheat_request_uses_latest_source_full_implementation_and_local_field_patch(self):
        source = 'fn solve(x: i32) -> (result: i32) ensures result == x + 1, { x }'
        implementation = 'fn solve(x: i32) -> i32 { x }\nfn main() { println!("{}", solve(1)); }'
        log = 'error: postcondition not satisfied'
        specification = {'sample_id': 'local-case-id', 'correctness': False, 'functions': [{
            'name': 'solve', 'spec': '', 'contract': 'ensures result == x + 1,',
            'attributes': [], 'judge_status': 'local-only',
        }]}
        original = copy.deepcopy(specification)
        answer = {'annotations': [],
                  'functions': [{'name': 'solve', 'contract': 'ensures result == x,'}]}
        client = Mock()

        def respond(stage, local_id, prompt, payload, validator, schema):
            self.assertEqual(stage, 'agent3-repair-EX1')
            self.assertEqual(local_id, 'local-case-id')
            self.assertEqual(payload, {
                'source': source, 'verification_log': log, 'functions': ['solve'],
                'sites': [], 'annotations': [],
                'implementation': implementation,
                'specification': {'functions': [{
                    'name': 'solve', 'spec': '', 'contract': 'ensures result == x + 1,',
                    'attributes': [],
                }]},
            })
            self.assertNotIn('local-case-id', prompt)
            self.assertNotIn('correctness', str(payload))
            self.assertNotIn('judge_status', str(payload))
            self.assertIn('在给定规约的基础上', prompt)
            self.assertIn('沿用已有的功能概念和数学定义结构', prompt)
            self.assertIn('证明代码', prompt)
            self.assertNotIn('reason', prompt)
            self.assertEqual(set(schema['required']), {'annotations', 'functions'})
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
        validate_cheat_repair({'annotations': [], 'functions': [{
            'name': 'f', 'contract': 'requires x == 0, ensures result == 0,',
            'spec': '', 'attributes': ['#[verifier::nonlinear]'],
        }]}, ['f'])
        validate_cheat_repair({'annotations': [], 'functions': []}, ['f'])

    def test_cheat_response_cannot_replace_implementation_or_signature(self):
        for field in ('source', 'body', 'signature', 'implementation'):
            with self.subTest(field=field):
                answer = {'annotations': [], 'functions': [{'name': 'f', field: 'fn f() {}'}]}
                client = Mock()
                client.complete_json.return_value = answer
                with self.assertRaises(ValueError):
                    ProofRepairAgent(client).situation3(
                        'fn f() {}', 'proof failed', ['f'], 'id',
                        {'functions': [{'name': 'f', 'spec': '', 'contract': '', 'attributes': []}]},
                        'fn f() {}')
        for answer in ({'annotations': [], 'functions': [], 'source': 'replacement source'},
                       {'annotations': [], 'functions': [{'name': 'other', 'contract': ''}]},
                       {'annotations': [], 'functions': [{'name': 'f'}]}):
            with self.subTest(answer=answer), self.assertRaises(ValueError):
                validate_cheat_repair(answer, ['f'])

    def test_cheat_repair_keeps_proof_attribute_validation(self):
        for attribute in ('#[verifier::external_body]', '#[cfg(false)]',
                          '#[verifier::nonlinear]\nfn replacement() {}'):
            with self.subTest(attribute=attribute), self.assertRaises(SourceError):
                validate_cheat_repair({'annotations': [], 'functions': [{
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
                validate_cheat_repair({'annotations': [], 'functions': [{
                    'name': 'f', field: text,
                }]}, ['f'])

    def test_cheat_patch_accepts_balanced_quantifiers_math_functions_and_literals(self):
        validate_cheat_repair({'annotations': [], 'functions': [{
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

    def test_cheat_request_includes_current_proofs_and_public_sites_without_a_reason(self):
        source = 'fn solve(n: u32) -> u32 { n }'
        specification = {'functions': [{'name': 'solve', 'spec': '',
                                       'contract': 'ensures result == n,', 'attributes': []}]}
        sites = self.proof_sites()
        sites[0]['_offset'] = 42
        existing = [{'site': 'solve.loop1', 'kind': 'invariant', 'text': 'invariant i <= n,'}]
        before_sites, before_existing = copy.deepcopy(sites), copy.deepcopy(existing)
        answer = {'functions': [], 'annotations': [
            {'site': 'solve.entry', 'kind': 'proof', 'text': 'assert(n >= 0);'}]}
        client = Mock()
        client.complete_json.return_value = answer
        actual = ProofRepairAgent(client).situation3(
            source, 'current log', ['solve'], 'id', specification, source,
            sites=sites, annotations=existing)
        self.assertEqual(actual, answer)
        payload = client.complete_json.call_args.args[3]
        self.assertEqual(payload['sites'], self.proof_sites())
        self.assertEqual(payload['annotations'], existing)
        self.assertNotIn('_offset', str(payload))
        self.assertEqual(set(client.complete_json.call_args.args[5]['required']),
                         {'functions', 'annotations'})
        self.assertEqual((sites, existing), (before_sites, before_existing))

    def test_cheat_response_requires_two_arrays_and_rejects_explanation_or_unknown_proof(self):
        sites = self.proof_sites()
        valid = {'site': 'solve.entry', 'kind': 'proof', 'text': 'assert(true);'}
        for value in ({'functions': []}, {'annotations': []},
                      {'functions': [], 'annotations': [], 'reason': 'Extra explanation.'},
                      {'functions': [], 'annotations': [{**valid, 'site': 'missing'}]},
                      {'functions': [], 'annotations': [valid, valid]},
                      {'functions': [], 'annotations': [{**valid, 'kind': 'invariant'}]}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_cheat_repair(value, ['solve'], sites)
        with self.assertRaises(ValueError):
            validate_cheat_repair({'functions': [], 'annotations': [valid]}, ['solve'])

    def test_cheat_proof_cannot_change_executable_state_or_control_flow(self):
        for text in ('x = 0;', 'proof { x = 0; }', 'return 0;',
                     'proof { if true { return; } }', 'proof { assume(false); }'):
            with self.subTest(text=text), self.assertRaises(SourceError):
                validate_cheat_repair({'functions': [], 'annotations': [
                    {'site': 'solve.entry', 'kind': 'proof', 'text': text}]},
                    ['solve'], self.proof_sites())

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

    def normal_call(self, strategy, client, previous_attempt):
        agent = ProofRepairAgent(client)
        common = ('fn solve(n: u32) -> u32 { n }', 'current verification diagnostic',
                  ['solve'], 'local-function-id')
        if strategy == 'PS1':
            return agent.situation1(*common, previous_attempt=previous_attempt)
        if strategy == 'PS2':
            specification = {'functions': [{'name': 'solve', 'spec': '',
                                            'contract': 'ensures result == n,', 'attributes': []}]}
            return agent.situation2(*common, specification, previous_attempt=previous_attempt)
        return agent.proof_completion(*common, self.proof_sites(), [],
                                      previous_attempt=previous_attempt)

    def test_normal_retry_receives_the_previous_empty_decision_without_local_metadata(self):
        for strategy in ('PS1', 'PS2', 'PS3'):
            field = 'annotations' if strategy == 'PS3' else 'functions'
            prior_decision = {'reason': 'No additional change was selected.', field: []}
            previous = {'strategy': strategy, 'outcome': 'no_change',
                        'decision': {**prior_decision, 'sample_id': 'local-case-id',
                                     'api_key': 'local-private-metadata'},
                        'run': 'local-run-path', 'correctness': False,
                        'api_key': 'local-private-metadata'}
            original = copy.deepcopy(previous)
            answer = {'reason': 'No correction selected in this recorded response.', field: []}
            client = Mock()
            client.complete_json.return_value = answer
            with self.subTest(strategy=strategy):
                self.assertEqual(self.normal_call(strategy, client, previous), answer)
                stage, local_id, prompt, payload, _, schema = client.complete_json.call_args.args
                self.assertEqual(stage, 'agent3-repair-' + strategy)
                self.assertEqual(local_id, 'local-function-id')
                self.assertEqual(payload['previous_attempt'], {
                    'outcome': 'no_change', 'decision': prior_decision})
                self.assertIn('task.previous_attempt', prompt)
                self.assertIn('outcome=no_change', prompt)
                self.assertEqual(set(schema['required']), {'reason', field})
                self.assertNotIn('local-case-id', str(payload))
                self.assertNotIn('local-run-path', str(payload))
                self.assertNotIn('local-private-metadata', str(payload))
                self.assertNotIn(strategy, str(payload))
                self.assertNotRegex(prompt, r'\b(?:PS[123]|EX1|Agent\d*|run|cache)\b')
                self.assertEqual(previous, original)

    def test_previous_model_fields_are_projected_and_not_shared_with_mutable_payload(self):
        examples = {
            'PS1': {'name': 'solve', 'attributes': ['#[verifier::nonlinear]']},
            'PS2': {'name': 'solve', 'contract': 'ensures result == n,',
                    'attributes': ['#[verifier::nonlinear]']},
            'PS3': {'site': 'solve.loop1', 'kind': 'invariant', 'text': 'invariant i <= n,'},
        }
        for strategy, model_entry in examples.items():
            field = 'annotations' if strategy == 'PS3' else 'functions'
            previous = {'strategy': strategy, 'outcome': 'no_change', 'decision': {
                'reason': 'The previous proposal was already present.',
                field: [{**model_entry, 'local_offset': 99, 'sample_id': 'local-case-id',
                         'api_key': 'local-private-metadata'}]}}
            original = copy.deepcopy(previous)
            captured = []
            client = Mock()

            def respond(stage, local_id, prompt, payload, validator, schema):
                history = payload['previous_attempt']
                captured.append(copy.deepcopy(history))
                entry = history['decision'][field][0]
                if 'attributes' in entry:
                    entry['attributes'].append('payload mutation')
                else:
                    entry['text'] = 'payload mutation'
                answer = {'reason': 'Recorded empty response.', field: []}
                validator(answer)
                return answer

            client.complete_json.side_effect = respond
            with self.subTest(strategy=strategy):
                self.normal_call(strategy, client, previous)
                self.assertEqual(captured, [{'outcome': 'no_change',
                    'decision': {'reason': 'The previous proposal was already present.',
                                 field: [model_entry]}}])
                self.assertEqual(previous, original)

    def test_invalid_previous_attempt_is_rejected_before_request(self):
        for strategy in ('PS1', 'PS2', 'PS3'):
            field = 'annotations' if strategy == 'PS3' else 'functions'
            valid = {'strategy': strategy, 'outcome': 'no_change',
                     'decision': {'reason': 'Recorded proposal.', field: []}}
            cases = [[], 'invalid', {}, {**valid, 'strategy': 'EX1'},
                     {**valid, 'outcome': 'applied'}, {**valid, 'decision': None},
                     {**valid, 'decision': {'reason': '', field: []}},
                     {**valid, 'decision': {'reason': 'Recorded.', field: {}}},
                     {**valid, 'decision': {'reason': 'Recorded.', field: ['invalid']}},
                     {**valid, 'decision': {'reason': 'Recorded.', field: [{'source': 'replacement'}]}}]
            for previous in cases:
                client = Mock()
                with self.subTest(strategy=strategy, previous=previous):
                    with self.assertRaises(LLMError):
                        self.normal_call(strategy, client, previous)
                    client.complete_json.assert_not_called()


if __name__ == '__main__':
    unittest.main()
