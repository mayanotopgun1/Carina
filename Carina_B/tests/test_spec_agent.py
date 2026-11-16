import copy
import unittest
from unittest.mock import Mock

from Carina_B.arifact.agent.Agent2_SpecGen.agent import SpecAgent
from Carina_B.carina_b.verifier import compose_verus


class SpecAgentTests(unittest.TestCase):
    def test_generated_contract_content_is_returned_unchanged(self):
        function = {'name': 'main', 'signature': 'fn main()',
                    'description': 'Program entry with unit return type.', 'variable_mapping': []}
        requirement = {'sample_id': 'unit-test-sample', 'requirement': 'Output the input.',
                       'functions': [function]}
        for contract in ('ensures true,', 'requires false, ensures true,'):
            with self.subTest(contract=contract):
                generated = {'spec': '', 'contract': contract, 'attributes': []}

                def respond(stage, sample_id, prompt, payload, validator, schema):
                    validator(generated)
                    return generated

                client = Mock()
                client.complete_json.side_effect = respond
                self.assertEqual(SpecAgent(client).run(requirement), {
                    'functions': [{'name': 'main', **generated}]})

    def test_each_request_contains_only_its_function_and_own_mapping(self):
        functions = [
            {'name': 'first', 'signature': 'fn first()', 'description': 'Read the first value.',
             'variable_mapping': [{'concept': 'first input',
                                   'binding': 'local value in first, read from standard input'}]},
            {'name': 'second', 'signature': 'fn second()', 'description': 'Read the second value.',
             'variable_mapping': [{'concept': 'second input',
                                   'binding': 'local value in second, read from standard input'}]},
        ]
        requirement = {'sample_id': 'two-functions', 'requirement': 'Read two integers.',
                       'functions': functions, 'correctness': False, 'status': 'Wrong Answer',
                       'code': 'source must not be sent to the Spec Agent'}
        calls = []

        def respond(stage, sample_id, prompt, payload, validator, schema):
            calls.append((stage, sample_id, copy.deepcopy(payload)))
            generated = {'spec': '', 'contract': 'ensures true,', 'attributes': []}
            validator(generated)
            return generated

        client = Mock()
        client.complete_json.side_effect = respond
        result = SpecAgent(client).run(requirement)
        self.assertEqual([fn['name'] for fn in result['functions']], ['first', 'second'])
        for index, (stage, sample_id, payload) in enumerate(calls):
            self.assertEqual(stage, 'agent2-spec')
            self.assertEqual(sample_id, 'two-functions__' + functions[index]['name'])
            self.assertEqual(set(payload), {'requirement', 'function', 'spec_namespace'})
            self.assertEqual(payload['spec_namespace'], '_carina_spec_' + functions[index]['name'])
            self.assertEqual(payload['function'], functions[index])
            self.assertEqual(payload['requirement'], requirement['requirement'])
            self.assertNotIn('correctness', payload)
            self.assertNotIn('status', payload)
            self.assertNotIn('code', payload)

    def test_model_selected_function_attribute_is_preserved_during_composition(self):
        function = {'name': 'multiply', 'signature': 'fn multiply(a: i32, b: i32) -> i32',
                    'description': 'Return the product of the supplied integers.', 'variable_mapping': []}
        requirement = {'sample_id': 'product-fixture',
                       'requirement': 'For two integers in [1, 100], return their product.',
                       'functions': [function]}
        generated = {'spec': '', 'contract': 'requires 1 <= a <= 100, 1 <= b <= 100,\n'
                     'ensures result == a * b,', 'attributes': ['#[verifier::nonlinear]']}
        original = copy.deepcopy(generated)

        def respond(stage, sample_id, prompt, payload, validator, schema):
            validator(generated)
            return generated

        client = Mock()
        client.complete_json.side_effect = respond
        result = SpecAgent(client).run(requirement)
        self.assertEqual(result, {'functions': [{'name': 'multiply', **original}]})
        unit = compose_verus('fn multiply(a: i32, b: i32) -> i32 { a * b }', result)
        self.assertRegex(unit, r'#\[verifier::nonlinear\]\s+fn multiply')
        self.assertIn(original['contract'], unit)
        self.assertIn('{ a * b }', unit)
        self.assertEqual(generated, original)


if __name__ == '__main__':
    unittest.main()
