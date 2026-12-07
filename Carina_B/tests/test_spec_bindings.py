"""Render source-round bindings and edits against the original requirement goals."""
import copy
import tempfile
import unittest
from pathlib import Path

from Carina_B.carina_b.inventory import SourceError
from Carina_B.carina_b.proof_annotations import discover_sites, strip_annotations
from Carina_B.carina_b.spec_bindings import (
    apply_initial_annotations, bind_specification, required_symbols,
    validate_abstract_spec, validate_binding_response,
)
from Carina_B.carina_b.verifier import RustVerifier, compose_verus, discover_verus


def abstract_spec():
    return {
        'spec': '\n// Requirement-derived helper, preserved verbatim.\n'
                'pub open spec fn successor(input: int) -> int { input + 1 }\n',
        'contract': ('requires 0 <= {{input_value}} && {{input_value}} < 10,\n'
                     'ensures {{returned_value}} == {{spec}}::successor({{input_value}}),'),
        'concept_mapping': [
            {'concept': '输入整数', 'spec_symbols': ['input_value']},
            {'concept': '返回的整数', 'spec_symbols': ['returned_value']},
        ],
    }


def response(input_expression='x as int', output_expression='result as int'):
    return {'bindings': [
        {'symbol': 'input_value', 'expression': input_expression},
        {'symbol': 'returned_value', 'expression': output_expression},
    ], 'locations': []}


class SpecBindingTests(unittest.TestCase):
    def test_complete_abstract_contract_and_math_definitions_are_validated(self):
        first = abstract_spec()
        original = copy.deepcopy(first)
        validate_abstract_spec(first)
        self.assertEqual(required_symbols(first), {'input_value', 'returned_value'})
        self.assertEqual(first, original)

    def test_required_contract_field_cannot_be_omitted_as_in_old_protocol(self):
        first = abstract_spec()
        del first['contract']
        with self.assertRaisesRegex(ValueError, 'contract'):
            validate_abstract_spec(first)

    def test_symbol_meaning_must_be_declared_before_source_binding(self):
        first = abstract_spec()
        first['contract'] += '\nensures {{forgotten_property}},'
        with self.assertRaisesRegex(ValueError, 'forgotten_property'):
            validate_abstract_spec(first)

    def test_mathematical_function_parameters_are_not_code_variable_placeholders(self):
        first = abstract_spec()
        first['spec'] = 'pub open spec fn f(n: int) -> int { {{input_value}} }'
        with self.assertRaisesRegex(ValueError, '占位符仅用于'):
            validate_abstract_spec(first)

    def test_only_explicit_slots_are_replaced_and_math_is_untouched(self):
        first = abstract_spec()
        first['contract'] += '\n// literal example {{unused_comment}}\n'
        first['contract'] += 'ensures "{{literal_text}}" == "{{literal_text}}",'
        original, mapping = copy.deepcopy(first), response()
        before_mapping = copy.deepcopy(mapping)
        bound = bind_specification(first, mapping, 'solve', [])
        self.assertEqual(bound['spec'], first['spec'])
        self.assertEqual(bound['contract'],
                         'requires 0 <= (x as int) && (x as int) < 10,\n'
                         'ensures (result as int) == _carina_spec_solve::successor((x as int)),\n'
                         '// literal example {{unused_comment}}\n'
                         'ensures "{{literal_text}}" == "{{literal_text}}",')
        self.assertEqual(bound['attributes'], [])
        self.assertEqual(bound['unbound'], [])
        self.assertEqual(first, original)
        self.assertEqual(mapping, before_mapping)
        bound['concept_mapping'][0]['concept'] = 'caller change'
        bound['binding']['bindings'][0]['expression'] = 'caller change'
        self.assertEqual(first, original)
        self.assertEqual(mapping, before_mapping)

    def test_simple_identifiers_stay_readable_and_compound_expressions_are_parenthesized(self):
        simple = bind_specification(abstract_spec(), response('x', 'result'), 'copy', [])
        self.assertIn('requires 0 <= x && x < 10,', simple['contract'])
        self.assertIn('ensures result == _carina_spec_copy::successor(x),', simple['contract'])
        compound = bind_specification(abstract_spec(), response('x + 1', 'result@'), 'copy', [])
        self.assertIn('0 <= (x + 1)', compound['contract'])
        self.assertIn('ensures (result@)', compound['contract'])

    def test_round2_rejects_unknown_top_level_fields_and_accepts_direct_contract(self):
        for name, value in (('source', 'fn solve() {}'), ('concept_mapping', [])):
            patched = {**response(), name: value}
            with self.subTest(field=name), self.assertRaises(ValueError):
                validate_binding_response(patched, abstract_spec(), [])
        adapted = bind_specification(
            abstract_spec(),
            {'bindings': response()['bindings'], 'contract': 'requires 0 <= {{input_value}},\nensures {{returned_value}} == {{input_value}},'},
            'copy',
        )
        self.assertIn('requires 0 <= (x as int),', adapted['contract'])
        self.assertIn('ensures (result as int) == (x as int),', adapted['contract'])

    def test_rewrites_require_unique_existing_targets_and_one_condition(self):
        item = {'target': 'contract.requires.0', 'text': '0 <= {{input_value}} < 10'}
        invalid = (
            [{**item, 'target': 'contract.requires.9'}],
            [item, item],
            [{**item, 'text': '  '}],
            [{**item, 'text': 'ensures {{input_value}} < 10'}],
            [{**item, 'text': '{{input_value}} < 10, true'}],
        )
        for rewrites in invalid:
            with self.subTest(rewrites=rewrites), self.assertRaises(ValueError):
                validate_binding_response({**response(), 'rewrites': rewrites}, abstract_spec(), [])

    def test_rewrites_bind_symbols_used_in_the_resulting_templates(self):
        first = abstract_spec()
        first['concept_mapping'][0]['spec_symbols'].append('input_alias')
        second = response()
        second['bindings'][0]['symbol'] = 'input_alias'
        second['rewrites'] = [
            {'target': 'contract.requires.0', 'text': '0 <= {{input_alias}} && {{input_alias}} < 10'},
            {'target': 'contract.ensures.0', 'text': '{{returned_value}} == {{spec}}::successor({{input_alias}})'},
        ]
        bound = bind_specification(first, second, 'solve', [])
        self.assertIn('0 <= (x as int) && (x as int) < 10', bound['contract'])
        self.assertIn('_carina_spec_solve::successor((x as int))', bound['contract'])
        self.assertEqual(bound['unbound'], [])
        self.assertIn('{{input_value}}', bound['goals'][0]['template'])
        self.assertIn('{{input_alias}}', bound['goals'][0]['rewritten_template'])
        with self.assertRaises(ValueError):
            validate_binding_response({**second, 'bindings': response()['bindings']}, first, [])

    def test_binding_response_requires_every_symbol_once_and_only_declared_symbols(self):
        variants = [response(), response(), response(), response()]
        variants[0]['bindings'].pop()
        variants[1]['bindings'].append({'symbol': 'input_value', 'expression': 'x'})
        variants[2]['bindings'].append({'symbol': 'spec', 'expression': 'other_namespace'})
        variants[3]['bindings'][0]['symbol'] = 'invented_symbol'
        for value in variants:
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_binding_response(value, abstract_spec(), [])

    def test_null_binding_preserves_unbound_target_instead_of_fabricating_a_goal(self):
        first = abstract_spec()
        bound = bind_specification(first, response(None), 'solve', [])
        self.assertEqual(bound['contract'], '')
        self.assertEqual(bound['spec'], first['spec'])
        self.assertEqual([item['target'] for item in bound['unbound']],
                         ['contract.requires.0', 'contract.ensures.0'])
        self.assertTrue(all(item['symbols'] == ['input_value'] for item in bound['unbound']))
        self.assertIsNone(bound['binding']['bindings'][0]['expression'])

    def test_unbound_proof_location_preserves_original_template_and_meaning(self):
        first = abstract_spec()
        first['annotations'] = [{'kind': 'proof', 'text': 'assert({{input_value}} >= 0);',
                                 'description': '输入在此状态仍为非负数。'}]
        mapping = response()
        mapping['locations'] = [{'annotation': 0, 'site': None}]
        bound = bind_specification(first, mapping, 'solve', [])
        self.assertTrue(bound['contract'])
        self.assertEqual(bound['annotations'], [])
        self.assertEqual(bound['unbound'][0]['target'], 'annotation:0')
        self.assertEqual(bound['unbound'][0]['template'], first['annotations'][0]['text'])
        self.assertEqual(bound['unbound'][0]['description'], first['annotations'][0]['description'])

    def scoped_specification(self):
        return {
            'spec': ('pub open spec fn expected(n: int) -> int { n + 1 }\n'
                     'pub open spec fn render(n: int) -> Seq<u8> { seq![] }'),
            'contract': ('requires\n    1 <= {{input_n}} && {{input_n}} <= 86,\n'
                         'ensures\n'
                         '    {{result}} == {{spec}}::expected({{input_n}}),\n'
                         '    {{stdout}} == {{spec}}::render({{result}}),\n'
                         '    {{result}} < 1000000000000000000,'),
            'concept_mapping': [
                {'concept': '输入整数', 'spec_symbols': ['input_n']},
                {'concept': '返回整数', 'spec_symbols': ['result']},
                {'concept': '标准输出', 'spec_symbols': ['stdout']}],
        }

    def scoped_response(self, excluded=False):
        value = {'bindings': [
            {'symbol': 'input_n', 'expression': 'n as int'},
            {'symbol': 'result', 'expression': 'result as int'},
            {'symbol': 'stdout', 'expression': None}], 'locations': []}
        if excluded:
            value['excluded'] = [{
                'target': 'contract.ensures.1',
                'reason': '该计算函数返回数值，标准输出由调用者负责。'}]
        return value

    def test_one_unmapped_output_condition_keeps_independent_computation_conditions(self):
        first, mapping = self.scoped_specification(), self.scoped_response()
        before = copy.deepcopy(first)
        bound = bind_specification(first, mapping, 'calc', [])
        self.assertIn('1 <= (n as int) && (n as int) <= 86', bound['contract'])
        self.assertIn('(result as int) == _carina_spec_calc::expected((n as int))',
                      bound['contract'])
        self.assertIn('(result as int) < 1000000000000000000', bound['contract'])
        self.assertNotIn('_carina_spec_calc::render', bound['contract'])
        self.assertEqual([item['target'] for item in bound['unbound']],
                         ['contract.ensures.1'])
        self.assertEqual(bound['unbound'][0]['template'],
                         '{{stdout}} == {{spec}}::render({{result}})')
        self.assertEqual(bound['unbound'][0]['symbols'], ['stdout'])
        self.assertEqual(first, before)
        self.assertEqual(bound['spec'], before['spec'])

    def test_scope_exclusion_is_recorded_with_original_condition_without_rewriting_other_goals(self):
        first, mapping = self.scoped_specification(), self.scoped_response(excluded=True)
        before, before_mapping = copy.deepcopy(first), copy.deepcopy(mapping)
        bound = bind_specification(first, mapping, 'calc', [])
        self.assertEqual(bound['unbound'], [])
        self.assertEqual(len(bound['excluded']), 1)
        excluded = bound['excluded'][0]
        self.assertEqual(excluded['target'], 'contract.ensures.1')
        self.assertEqual(excluded['template'], '{{stdout}} == {{spec}}::render({{result}})')
        self.assertEqual(excluded['reason'], mapping['excluded'][0]['reason'])
        self.assertEqual({item['target']: item['status'] for item in bound['goals']}, {
            'contract.requires.0': 'bound', 'contract.ensures.0': 'bound',
            'contract.ensures.1': 'outside_scope', 'contract.ensures.2': 'bound'})
        self.assertIn('_carina_spec_calc::expected((n as int))', bound['contract'])
        self.assertIn('1000000000000000000', bound['contract'])
        self.assertEqual(bound['binding'], before_mapping)
        self.assertEqual(first, before)

    def test_outside_scope_is_distinct_from_an_applicable_but_unmapped_condition(self):
        mapping = self.scoped_response(excluded=True)
        mapping['bindings'][0]['expression'] = None
        bound = bind_specification(self.scoped_specification(), mapping, 'calc', [])
        self.assertEqual([item['target'] for item in bound['excluded']],
                         ['contract.ensures.1'])
        self.assertEqual([item['target'] for item in bound['unbound']],
                         ['contract.requires.0', 'contract.ensures.0'])
        self.assertIn('(result as int) < 1000000000000000000', bound['contract'])

    def test_excluded_targets_require_real_ids_unique_entries_and_specific_reasons(self):
        original = self.scoped_response(excluded=True)
        variants = []
        for key, replacement in (('target', 'invented'), ('reason', ''), ('reason', None)):
            value = copy.deepcopy(original)
            value['excluded'][0][key] = replacement
            variants.append(value)
        value = copy.deepcopy(original)
        value['excluded'].append(copy.deepcopy(value['excluded'][0]))
        variants.append(value)
        variants.append({**original, 'excluded': {}})
        for value in variants:
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_binding_response(value, self.scoped_specification(), [])

    def test_unplaced_annotation_can_be_explicitly_classified_outside_scope(self):
        first = abstract_spec()
        first['annotations'] = [{'kind': 'invariant',
                                 'text': 'invariant {{input_value}} >= 0,',
                                 'description': '用于有循环状态的函数。'}]
        mapping = response()
        mapping['locations'] = [{'annotation': 0, 'site': None}]
        mapping['excluded'] = [{'target': 'annotation:0',
                                'reason': '该函数直接返回，无对应循环。'}]
        bound = bind_specification(first, mapping, 'copy', [])
        self.assertEqual(bound['unbound'], [])
        self.assertEqual(bound['annotations'], [])
        self.assertEqual(bound['excluded'][0]['template'], first['annotations'][0]['text'])
        self.assertEqual(bound['goals'][-1]['status'], 'outside_scope')

    def test_proof_templates_are_bound_and_inserted_without_touching_execution(self):
        first = abstract_spec()
        first['annotations'] = [{'kind': 'proof', 'text': 'assert({{input_value}} >= 0);',
                                 'description': '输入为非负整数。'}]
        code = 'fn solve(x: i32) -> i32 { x + 1 }'
        sites = discover_sites(code, ['solve'])
        mapping = response()
        mapping['locations'] = [{'annotation': 0, 'site': 'solve.entry'}]
        group = bind_specification(first, mapping, 'solve', sites)
        self.assertEqual(group['annotations'], [
            {'site': 'solve.entry', 'kind': 'proof', 'text': 'assert((x as int) >= 0);'}])
        specification = {'functions': [group]}
        base = compose_verus(code, specification)
        actual = apply_initial_annotations(base, specification)
        self.assertIn('assert((x as int) >= 0);', actual)
        self.assertEqual(strip_annotations(actual), base)
        self.assertIn('{\n', actual)
        self.assertEqual(group['unbound'], [])

    def test_annotations_must_use_matching_registered_sites_and_complete_indexes(self):
        first = abstract_spec()
        first['annotations'] = [{'kind': 'invariant', 'text': 'invariant {{input_value}} >= 0,',
                                 'description': '循环中的需求状态。'}]
        sites = [{'id': 'solve.entry', 'kind': 'proof'},
                 {'id': 'solve.loop1', 'kind': 'invariant'}]
        variants = ([], [{'annotation': 0, 'site': 'solve.entry'}],
                    [{'annotation': True, 'site': 'solve.loop1'}],
                    [{'annotation': 1, 'site': 'solve.loop1'}],
                    [{'annotation': 0, 'site': 'invented'}],
                    [{'annotation': 0, 'site': None}, {'annotation': 0, 'site': None}])
        for locations in variants:
            value = response()
            value['locations'] = locations
            with self.subTest(locations=locations), self.assertRaises(ValueError):
                validate_binding_response(value, first, sites)

    def test_multiple_goals_at_the_same_site_are_all_retained(self):
        first = abstract_spec()
        first['annotations'] = [
            {'kind': 'proof', 'text': 'assert({{input_value}} >= 0);', 'description': '非负。'},
            {'kind': 'proof', 'text': 'assert({{input_value}} < 10);', 'description': '上界。'},
        ]
        mapping = response()
        mapping['locations'] = [{'annotation': 0, 'site': 'solve.entry'},
                                {'annotation': 1, 'site': 'solve.entry'}]
        bound = bind_specification(first, mapping, 'solve', [{'id': 'solve.entry', 'kind': 'proof'}])
        self.assertEqual(len(bound['annotations']), 1)
        self.assertEqual(bound['annotations'][0]['text'],
                         'assert((x as int) >= 0);\nassert((x as int) < 10);')

    def loop_specification(self):
        return {
            'spec': '',
            'contract': 'requires {{limit}} <= 10, ensures {{returned}} == {{limit}},',
            'concept_mapping': [
                {'concept': '循环上界', 'spec_symbols': ['limit']},
                {'concept': '当前计数', 'spec_symbols': ['counter']},
                {'concept': '最终结果', 'spec_symbols': ['returned']},
            ],
            'annotations': [
                {'kind': 'invariant',
                 'text': 'invariant {{counter}} <= {{limit}},\ndecreases {{limit}} - {{counter}},',
                 'description': '计数边界与进度。'},
                {'kind': 'invariant', 'text': 'invariant {{limit}} <= 10,',
                 'description': '输入范围持续成立。'},
            ],
        }

    def bind_loop(self, first=None):
        code = 'fn count(n: u32) -> u32 { let mut i = 0; while i < n { i += 1; } i }'
        first = self.loop_specification() if first is None else first
        mapping = {'bindings': [
            {'symbol': 'limit', 'expression': 'n'},
            {'symbol': 'counter', 'expression': 'i'},
            {'symbol': 'returned', 'expression': 'result'},
        ], 'locations': [
            {'annotation': number, 'site': 'count.loop1'}
            for number in range(len(first['annotations']))]}
        bound = bind_specification(first, mapping, 'count', discover_sites(code, ['count']))
        return code, bound

    def test_multiple_invariant_templates_share_one_clause_per_keyword(self):
        _code, bound = self.bind_loop()
        text = bound['annotations'][0]['text']
        self.assertEqual(text, 'invariant\ni <= n,\nn <= 10,\ndecreases\nn - i,')
        self.assertEqual(text.count('invariant'), 1)
        self.assertEqual(text.count('decreases'), 1)
        self.assertEqual(bound['unbound'], [])

    def test_loop_clause_merging_preserves_grouped_keywords_and_trailing_comments(self):
        first = self.loop_specification()
        first['annotations'][0]['text'] = (
            'invariant {{counter}} <= {{limit}},\n'
            '(({{counter}} <= {{limit}}) && true), // decreases is only a comment\n'
            'decreases {{limit}} - {{counter}},')
        first['annotations'][1]['text'] = 'invariant {{limit}} <= 10 // bound comment'
        _code, bound = self.bind_loop(first)
        text = bound['annotations'][0]['text']
        self.assertIn('((i <= n) && true), // decreases is only a comment', text)
        self.assertIn('n <= 10, // bound comment', text)
        self.assertEqual(text.count('\ndecreases\n'), 1)

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_real_verus_accepts_a_termination_measure_added_in_round2(self):
        code = 'fn lower(x: u32) -> u32 { if x == 0 { 0 } else { lower(x - 1) } }'
        first = abstract_spec()
        first['contract'] = ('requires 0 <= {{input_value}} && {{input_value}} < 10,\n'
                             'ensures {{returned_value}} == 0,')
        bound = bind_specification(first, {**response(), 'decreases': '{{input_value}}'}, 'lower', [])
        unit = compose_verus(code, {'functions': [bound]})
        self.assertEqual(len(bound['goals']), 2)
        self.assertIn('{ if x == 0 { 0 } else { lower(x - 1) } }', unit)
        with tempfile.TemporaryDirectory(prefix='carina-round2-termination-fixture-') as temporary:
            directory = Path(temporary)
            source = directory / 'verification.rs'
            source.write_text(unit, encoding='utf-8')
            result = RustVerifier(timeout=30, crate_type='lib').verify(source, directory)
            self.assertEqual(result['status'], 'proved', (directory / 'verification.log').read_text())

    @unittest.skipUnless(discover_verus(), 'Verus is not installed')
    def test_real_verus_accepts_two_bound_invariant_templates_at_one_loop(self):
        code, bound = self.bind_loop()
        specification = {'functions': [bound]}
        base = compose_verus(code, specification)
        unit = apply_initial_annotations(base, specification)
        self.assertEqual(strip_annotations(unit), base)
        with tempfile.TemporaryDirectory(prefix='carina-initial-invariant-fixture-') as temporary:
            directory = Path(temporary)
            source = directory / 'verification.rs'
            source.write_text(unit, encoding='utf-8')
            result = RustVerifier(timeout=30, crate_type='lib').verify(source, directory)
            self.assertEqual(result['status'], 'proved', (directory / 'verification.log').read_text())

    def test_binding_expressions_cannot_escape_into_statements_or_change_program_state(self):
        bad = ('x; return 0', 'x = 0', 'x += 1', '(x', 'x)', 'proof { assert(true); }',
               'unsafe { x }', 'if true { x } else { 0 }', 'untrusted!()',
               'assume(false)', '{{input_value}}', '')
        for expression in bad:
            with self.subTest(expression=expression), self.assertRaises(ValueError):
                validate_binding_response(response(expression), abstract_spec(), [])

    def test_malformed_template_and_reserved_namespace_declaration_are_rejected(self):
        first = abstract_spec()
        first['contract'] += '\nensures {{input_value},'
        with self.assertRaises(ValueError):
            validate_abstract_spec(first)

    def test_nested_verus_braces_are_not_confused_with_template_slots(self):
        first = abstract_spec()
        first['contract'] += ('\nensures forall|i: int| { if i > 0 { i >= 0 } else { true } },')
        first['annotations'] = [{
            'kind': 'proof', 'description': '嵌套数学断言。',
            'text': 'proof {{ assert(forall|i: int| { if i > 0 { i >= 0 } else { true } }); }}',
        }]
        mapping = response()
        mapping['locations'] = [{'annotation': 0, 'site': 'solve.entry'}]
        bound = bind_specification(first, mapping, 'solve', [{'id': 'solve.entry', 'kind': 'proof'}])
        self.assertTrue(bound['annotations'][0]['text'].endswith('}}'))
        self.assertIn('forall|i: int|', bound['contract'])
        first = abstract_spec()
        first['concept_mapping'].append({'concept': 'module override', 'spec_symbols': ['spec']})
        with self.assertRaises(ValueError):
            validate_abstract_spec(first)

    def test_empty_targets_remain_empty_instead_of_inventing_tautologies(self):
        first = {'spec': '', 'contract': '', 'concept_mapping': []}
        bound = bind_specification(first, {'bindings': [], 'locations': []}, 'solve', [])
        self.assertEqual(bound['spec'], '')
        self.assertEqual(bound['contract'], '')
        self.assertEqual(bound['annotations'], [])

    def test_abstract_annotations_cannot_contain_executable_replacements(self):
        first = abstract_spec()
        for text in ('return 0;', 'proof { x = 0; }', 'proof { assume(false); }'):
            first['annotations'] = [{'kind': 'proof', 'text': text, 'description': 'invalid'}]
            with self.subTest(text=text), self.assertRaises(ValueError):
                validate_abstract_spec(first)


if __name__ == '__main__':
    unittest.main()
