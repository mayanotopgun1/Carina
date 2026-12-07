"""The source round can edit Verus fragments while retaining the requirement goals."""
import copy
import unittest
from unittest.mock import Mock

from Carina_B.arifact.agent.Agent2_SpecGen.agent import SpecAgent, validate_spec
from Carina_B.carina_b.llm import LLMError
from Carina_B.carina_b.proof_annotations import strip_annotations
from Carina_B.carina_b.spec_bindings import apply_initial_annotations
from Carina_B.carina_b.verifier import compose_verus


class SpecAgentTests(unittest.TestCase):
    SPEC = ('pub open spec fn valid_input(input: int) -> bool { 0 <= input && input < 10 }\n'
            'pub open spec fn identity(input: int, output: int) -> bool { output == input }\n'
            'pub open spec fn unused_helper(input: int) -> int { input + 100 }')
    CONTRACT = ('requires {{spec}}::valid_input({{input_value}}),\n'
                'ensures {{spec}}::identity({{input_value}}, {{returned_value}}),')
    MAPPING = [
        {'concept': 'The supplied integer', 'spec_symbols': ['input_value']},
        {'concept': 'The returned integer', 'spec_symbols': ['returned_value']},
    ]

    def first(self):
        return {'spec': self.SPEC, 'contract': self.CONTRACT,
                'concept_mapping': copy.deepcopy(self.MAPPING)}

    def bindings(self, actual='actual'):
        return {'bindings': [
            {'symbol': 'input_value', 'expression': actual + ' as int'},
            {'symbol': 'returned_value', 'expression': 'result as int'},
        ], 'locations': []}

    def client(self, first=None, response=None):
        first = self.first() if first is None else first
        response = self.bindings() if response is None else response
        calls = []

        def complete(stage, sample_id, prompt, payload, validator, schema):
            calls.append((stage, sample_id, prompt, copy.deepcopy(payload), schema))
            result = copy.deepcopy(first if stage == 'agent2-spec-round1' else response)
            validator(result)
            return result

        client = Mock()
        client.complete_json.side_effect = complete
        return client, calls

    def test_round1_receives_only_atomic_requirements_and_owns_abstract_contract(self):
        requirement = {
            'sample_id': 'isolated-requirement', 'requirement': 'Return the supplied integer.',
            'original_requirement': 'Original narrative must stay local.',
            'code': 'fn source_must_stay_local() {}', 'correctness': False,
            'status': 'Wrong Answer', 'functions': [
                {'name': 'hidden_name', 'signature': 'fn hidden_name()',
                 'description': 'Implementation-derived description.',
                 'variable_mapping': [{'concept': 'input', 'binding': 'hidden_binding'}]}],
        }
        client, calls = self.client()
        result = SpecAgent(client).round1(requirement)
        self.assertEqual(result, self.first())
        stage, sample_id, prompt, payload, schema = calls[0]
        self.assertEqual((stage, sample_id), ('agent2-spec-round1', 'isolated-requirement'))
        self.assertEqual(payload, {'requirement': requirement['requirement']})
        self.assertEqual(set(schema['required']), {'spec', 'contract', 'concept_mapping'})
        self.assertFalse(schema['additionalProperties'])
        self.assertIn('requires', result['contract'])
        self.assertIn('ensures', result['contract'])
        self.assertIn('{{input_value}}', result['contract'])
        for hidden in ('source_must_stay_local', 'hidden_name', 'hidden_binding', 'Wrong Answer'):
            self.assertNotIn(hidden, str(payload))

    def test_round2_supplies_bindings_and_local_render_preserves_all_goal_literals(self):
        source = ('fn helper(value: i32) -> i32 { value }\n'
                  'fn copy(actual: i32) -> i32 { helper(actual) }')
        function = {'name': 'copy', 'signature': 'fn copy(invented: bool) -> bool',
                    'variable_mapping': [{'concept': 'input', 'binding': 'wrong_variable'}]}
        requirement = {'sample_id': 'source-binding', 'requirement': 'Return the supplied integer.',
                       'functions': [function], 'correctness': False}
        first = self.first()
        before = copy.deepcopy(first)
        client, calls = self.client()
        result = SpecAgent(client).round2(requirement, function, first, source)
        self.assertEqual(first, before)
        self.assertEqual(result['spec'], first['spec'])
        self.assertEqual(result['concept_mapping'], first['concept_mapping'])
        expected = first['contract'].replace('{{spec}}', '_carina_spec_copy').replace(
            '{{input_value}}', '(actual as int)').replace('{{returned_value}}', '(result as int)')
        self.assertEqual(result['contract'], expected)
        self.assertIn('unused_helper', result['spec'])
        self.assertEqual(result['attributes'], [])
        self.assertEqual(result['unbound'], [])
        stage, sample_id, _prompt, payload, schema = calls[0]
        self.assertEqual((stage, sample_id), ('agent2-spec-round2', 'source-binding__copy'))
        self.assertEqual(payload['target'], {'name': 'copy', 'signature': 'fn copy(actual: i32) -> (result: i32)'})
        self.assertEqual(payload['source'], '\n'.join(str(number) + ' | ' + line
                         for number, line in enumerate(source.splitlines(), 1)))
        self.assertEqual(payload['contract'], first['contract'])
        self.assertEqual(payload['spec'], first['spec'])
        self.assertEqual(payload['concept_mapping'], first['concept_mapping'])
        self.assertTrue(payload['source'].startswith('1 | '))
        self.assertIn('sites', payload)
        self.assertEqual(payload['goals'], [
            {'id': 'contract.requires.0', 'kind': 'requires',
             'text': '{{spec}}::valid_input({{input_value}})'},
            {'id': 'contract.ensures.0', 'kind': 'ensures',
             'text': '{{spec}}::identity({{input_value}}, {{returned_value}})'}])
        self.assertEqual(set(schema['required']), {'bindings', 'locations'})
        for optional in ('spec', 'attributes', 'rewrites', 'annotations', 'decreases'):
            self.assertIn(optional, schema['properties'])
        for forbidden in ('contract', 'concept_mapping', 'source'):
            self.assertNotIn(forbidden, schema['properties'])

    def test_round2_rejects_wholesale_replacement_of_the_goal_list_or_implementation(self):
        for field, value in (
                ('contract', 'requires false, ensures true,'),
                ('concept_mapping', []), ('goals', []),
                ('source', 'fn copy(actual: i32) -> i32 { 0 }')):
            first = self.first()
            client = Mock()
            client.complete_json.return_value = {**self.bindings(), field: value}
            with self.subTest(field=field), self.assertRaises(ValueError):
                SpecAgent(client).round2({'requirement': 'Return the input.'}, {'name': 'copy'},
                                        first, 'fn copy(actual: i32) -> i32 { actual }')
            self.assertEqual(first, self.first())

    def test_round2_repairs_verus_text_and_records_the_unchanged_round1_goals(self):
        source = 'fn copy(actual: i32) -> i32 { actual }'
        first = self.first()
        first['contract'] = first['contract'].replace('{{spec}}::valid_input', 'valid_input')
        first['annotations'] = [{
            'kind': 'proof', 'text': 'assert({{input_value}} >= 0);',
            'description': 'Check the nonnegative input.',
        }]
        original = copy.deepcopy(first)
        response = self.bindings()
        response.update(
            spec=self.SPEC.replace('fn identity(', 'fn same_value('),
            attributes=['#[verifier::nonlinear]'],
            rewrites=[
                {'target': 'contract.requires.0', 'text': '{{spec}}::valid_input({{input_value}})'},
                {'target': 'contract.ensures.0', 'text': '{{spec}}::same_value({{input_value}}, {{returned_value}})'},
                {'target': 'annotation:0', 'text': 'assert(0 <= {{input_value}});'},
            ],
            locations=[{'annotation': 0, 'site': 'copy.entry'}],
            annotations=[{'site': 'copy.entry', 'kind': 'proof', 'text': 'assert(actual < 10);'}],
        )
        client, _calls = self.client(first=first, response=response)
        result = SpecAgent(client).round2({'requirement': 'Return the input.'}, {'name': 'copy'}, first, source)

        self.assertEqual(first, original)
        self.assertEqual(result['spec'], response['spec'])
        self.assertEqual(result['attributes'], response['attributes'])
        self.assertEqual(result['binding'], response)
        self.assertIn('_carina_spec_copy::valid_input((actual as int))', result['contract'])
        self.assertIn('_carina_spec_copy::same_value((actual as int), (result as int))', result['contract'])
        goals = {goal['target']: goal for goal in result['goals']}
        self.assertEqual(set(goals), {'contract.requires.0', 'contract.ensures.0', 'annotation:0'})
        self.assertEqual(goals['contract.requires.0']['template'], 'valid_input({{input_value}})')
        self.assertEqual(goals['annotation:0']['template'], first['annotations'][0]['text'])
        for rewrite in response['rewrites']:
            self.assertEqual(goals[rewrite['target']]['rewritten_template'], rewrite['text'])
            self.assertEqual(goals[rewrite['target']]['status'], 'bound')

        specification = {'functions': [result]}
        base = compose_verus(source, specification)
        rendered = apply_initial_annotations(base, specification)
        self.assertIn('{ actual }', base)
        self.assertIn('assert(0 <= (actual as int));', rendered)
        self.assertIn('assert(actual < 10);', rendered)
        self.assertEqual(strip_annotations(rendered), base)

    def test_round2_request_mutation_cannot_change_frozen_contract_or_definitions(self):
        first = self.first()
        first['concept_mapping'].append({'concept': 'Historical reserved module entry', 'spec_symbols': ['spec']})
        original = copy.deepcopy(first)
        client = Mock()

        def complete(stage, sample_id, prompt, payload, validator, schema):
            payload['contract'] = 'ensures true,'
            payload['spec'] = 'pub open spec fn fake() -> bool { true }'
            payload['concept_mapping'][0]['spec_symbols'].append('changed')
            payload['target']['name'] = 'invented_target'
            payload['goals'][0]['text'] = 'false'
            return self.bindings()

        client.complete_json.side_effect = complete
        result = SpecAgent(client).round2({'requirement': 'Return the input.'}, {'name': 'copy'},
                                         first, 'fn copy(actual: i32) -> i32 { actual }')
        self.assertEqual(first, original)
        self.assertEqual(result['name'], 'copy')
        self.assertEqual(result['spec'], self.SPEC)
        self.assertEqual(result['concept_mapping'], self.MAPPING)
        self.assertIn('_carina_spec_copy::identity', result['contract'])
        self.assertNotIn('ensures true', result['contract'])
        self.assertNotIn('false', result['contract'])
        result['concept_mapping'][0]['concept'] = 'Caller-local edit'
        self.assertEqual(first, original)

    def test_round2_selects_a_registered_position_and_preserves_unchanged_proof_text(self):
        first = self.first()
        first['annotations'] = [{
            'kind': 'proof', 'text': 'assert({{input_value}} >= 0);',
            'description': 'Check the requirement-derived lower bound at the available input state.',
        }]
        response = self.bindings()
        response['locations'] = [{'annotation': 0, 'site': 'copy.entry'}]
        client, calls = self.client(first=first, response=response)
        result = SpecAgent(client).run_function(
            {'requirement': 'Return the supplied nonnegative integer.'}, {'name': 'copy'},
            'fn copy(actual: i32) -> i32 { actual }')
        self.assertEqual(result['annotations'], [{
            'site': 'copy.entry', 'kind': 'proof', 'text': 'assert((actual as int) >= 0);'}])
        self.assertEqual(result['unbound'], [])
        self.assertEqual(calls[1][3]['annotations'], first['annotations'])
        self.assertTrue(any(site['id'] == 'copy.entry' and site['line'] == 1
                            for site in calls[1][3]['sites']))
        self.assertEqual(first['annotations'][0]['text'], 'assert({{input_value}} >= 0);')

    def test_round1_response_is_not_shared_with_the_model_client(self):
        raw = self.first()
        client = Mock()
        client.complete_json.return_value = raw
        generated = SpecAgent(client).round1({'requirement': 'Return the input.'})
        generated['contract'] = 'ensures true,'
        generated['concept_mapping'][0]['concept'] = 'local edit'
        self.assertEqual(raw, self.first())

    def test_round1_is_shared_but_each_function_only_maps_the_same_abstract_goal(self):
        source = 'fn first(left: i32) -> i32 { left }\nfn second(right: i32) -> i32 { right }'
        calls = []

        def complete(stage, sample_id, prompt, payload, validator, schema):
            calls.append((stage, sample_id, copy.deepcopy(payload)))
            value = self.first() if stage == 'agent2-spec-round1' else self.bindings(
                'left' if payload['target']['name'] == 'first' else 'right')
            validator(value)
            return copy.deepcopy(value)

        client = Mock()
        client.complete_json.side_effect = complete
        result = SpecAgent(client).run({'sample_id': 'two-functions', 'requirement': 'Return the input.'}, source)
        self.assertEqual([stage for stage, *_ in calls], [
            'agent2-spec-round1', 'agent2-spec-round2', 'agent2-spec-round2'])
        self.assertEqual([group['name'] for group in result['functions']], ['first', 'second'])
        for group, actual in zip(result['functions'], ('left', 'right')):
            self.assertEqual(group['spec'], self.SPEC)
            self.assertIn('(' + actual + ' as int)', group['contract'])
            self.assertIn('::identity', group['contract'])
        self.assertEqual(calls[1][2]['contract'], calls[2][2]['contract'])

    def test_source_determines_target_without_old_req_function_analysis(self):
        requirement = {'requirement': 'Return the input.', 'functions': [{'name': 'invented'}]}
        client, calls = self.client(response=self.bindings('value'))
        result = SpecAgent(client).run(requirement, 'fn actual(value: i32) -> i32 { value }')
        self.assertEqual([group['name'] for group in result['functions']], ['actual'])
        self.assertEqual(calls[0][3], {'requirement': requirement['requirement']})
        self.assertEqual(calls[1][3]['target'], {'name': 'actual', 'signature': 'fn actual(value: i32) -> (result: i32)'})

    def test_missing_target_or_source_fails_before_a_request(self):
        client = Mock()
        agent = SpecAgent(client)
        for source in ('', 'fn other() {}', 'fn duplicate() {}\nfn duplicate() {}'):
            with self.subTest(source=source), self.assertRaises(LLMError):
                agent.run_function({'requirement': 'Return the input.'}, {'name': 'duplicate'}, source)
        client.complete_json.assert_not_called()

    def test_round1_cannot_omit_abstract_contract(self):
        client = Mock()
        client.complete_json.return_value = {'spec': self.SPEC, 'concept_mapping': self.MAPPING}
        with self.assertRaises(ValueError):
            SpecAgent(client).round1({'requirement': 'Return the input.'})

    def test_round1_requires_meaning_for_each_placeholder(self):
        first = self.first()
        first['concept_mapping'] = [self.MAPPING[0]]
        client = Mock()
        client.complete_json.return_value = first
        with self.assertRaises(ValueError):
            SpecAgent(client).round1({'requirement': 'Return the input.'})

    def test_mapping_may_report_an_explicit_unbound_symbol_without_erasing_original_goal(self):
        response = self.bindings()
        response['bindings'][0]['expression'] = None
        client, _calls = self.client(response=response)
        first = self.first()
        result = SpecAgent(client).round2({'requirement': 'Return the input.'}, {'name': 'copy'}, first,
                                         'fn copy(actual: i32) -> i32 { actual }')
        self.assertTrue(result['unbound'])
        self.assertEqual(first['contract'], self.CONTRACT)
        self.assertNotIn('{{', result['contract'])

    def test_round2_inherits_round1_proof_attributes_when_not_replaced(self):
        first = self.first()
        first['attributes'] = ['#[verifier::nonlinear]']
        client, _calls = self.client(first=first)
        generated = SpecAgent(client).run_function({'requirement': 'Return the input.'}, {'name': 'copy'},
                                                   'fn copy(actual: i32) -> i32 { actual }')
        self.assertEqual(generated['attributes'], first['attributes'])
        self.assertEqual(first['attributes'], ['#[verifier::nonlinear]'])
        unit = compose_verus('fn copy(actual: i32) -> i32 { actual }', {'functions': [generated]})
        self.assertIn('#[verifier::nonlinear]', unit)
        self.assertIn('{ actual }', unit)

    def test_scope_filter_preserves_computational_goals_and_records_output_as_outside_scope(self):
        first = self.first()
        first['contract'] += '\nensures {{stdout}} == seq![], '
        first['concept_mapping'].append({'concept': '输出字节', 'spec_symbols': ['stdout']})
        original = copy.deepcopy(first)
        response = self.bindings()
        response['bindings'].append({'symbol': 'stdout', 'expression': None})
        response['excluded'] = [{'target': 'contract.ensures.1',
                                 'reason': '目标函数仅返回整数，打印由调用者负责'}]
        client, calls = self.client(first=first, response=response)
        result = SpecAgent(client).round2(
            {'requirement': 'Return the supplied integer and print it.'}, {'name': 'copy'},
            first, 'fn copy(actual: i32) -> i32 { actual }')
        self.assertEqual(first, original)
        self.assertEqual(result['spec'], original['spec'])
        self.assertEqual(result['binding'], response)
        self.assertIn('_carina_spec_copy::valid_input((actual as int))', result['contract'])
        self.assertIn('_carina_spec_copy::identity((actual as int), (result as int))', result['contract'])
        self.assertNotIn('stdout', result['contract'])
        self.assertEqual(result['unbound'], [])
        self.assertEqual(result['excluded'][0]['target'], 'contract.ensures.1')
        self.assertEqual(result['excluded'][0]['reason'], response['excluded'][0]['reason'])
        self.assertEqual(result['goals'][-1]['status'], 'outside_scope')
        self.assertEqual(calls[0][3]['goals'][-1], {
            'id': 'contract.ensures.1', 'kind': 'ensures', 'text': '{{stdout}} == seq![]'})

    def test_contract_return_symbol_cannot_map_to_a_function_body_local(self):
        response = self.bindings()
        response['bindings'][1]['expression'] = 'tmp as int'
        client, _calls = self.client(response=response)
        first = self.first()
        with self.assertRaisesRegex(ValueError, 'tmp'):
            SpecAgent(client).round2(
                {'requirement': 'Return the input integer.'}, {'name': 'copy'}, first,
                'fn copy(actual: i32) -> i32 { let tmp = actual; tmp }')
        self.assertEqual(first, self.first())

    def test_final_validator_accepts_historical_concrete_specs(self):
        old = {'spec': self.SPEC, 'contract': 'ensures true,', 'attributes': []}
        validate_spec(old)
        with self.assertRaises(ValueError):
            validate_spec({**old, 'unexpected': 1})
        with self.assertRaises(ValueError):
            validate_spec({**old, 'contract': []})

    def test_round2_strips_user_comments_while_preserving_strings_and_line_numbers(self):
        source = (
            '// secret author comment: WA\n'
            '/* multi-line\n'
            '   /* nested */ comment */\n'
            'fn copy(actual: i32) -> i32 {\n'
            '    let _s = "keep // not a comment"; // trailing hint\n'
            '    let _r = r#"keep /* also string */"#;\n'
            '    actual\n'
            '}\n'
        )
        client, calls = self.client()
        SpecAgent(client).round2({'requirement': 'Return the input.'}, {'name': 'copy'},
                                 self.first(), source)
        sent_source = calls[0][3]['source']
        self.assertNotIn('secret author comment', sent_source)
        self.assertNotIn('nested', sent_source)
        self.assertNotIn('trailing hint', sent_source)
        self.assertIn('"keep // not a comment"', sent_source)
        self.assertIn('r#"keep /* also string */"#', sent_source)
        self.assertEqual(len(sent_source.splitlines()), len(source.splitlines()))
        self.assertIn('4 | fn copy(actual: i32) -> i32 {', sent_source)
        for site in calls[0][3]['sites']:
            self.assertNotIn('trailing hint', site['context'])


if __name__ == '__main__':
    unittest.main()
