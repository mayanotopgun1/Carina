"""Independent contract conditions retain their formulas and nested grammar."""
import unittest

from Carina_B.carina_b.contract_goals import assemble_contract, contract_goals


class ContractGoalTests(unittest.TestCase):
    def test_run9_contract_exposes_independent_numeric_and_output_goals(self):
        source = ('requires\n    1 <= {{input_n}} && {{input_n}} <= 86,\n'
                  'ensures\n    {{result}} == {{spec}}::lucas({{input_n}} as nat),\n'
                  '    {{stdout}} == {{spec}}::decimal_bytes({{result}} as nat),\n'
                  '    {{result}} < 1000000000000000000,')
        goals = contract_goals(source)
        self.assertEqual([goal['id'] for goal in goals], [
            'contract.requires.0', 'contract.ensures.0',
            'contract.ensures.1', 'contract.ensures.2'])
        self.assertEqual(goals[0]['text'], '1 <= {{input_n}} && {{input_n}} <= 86')
        self.assertEqual(goals[2]['text'], '{{stdout}} == {{spec}}::decimal_bytes({{result}} as nat)')
        selected = [goal for goal in goals if goal['id'] != 'contract.ensures.1']
        rendered = assemble_contract(selected)
        self.assertNotIn('stdout', rendered)
        self.assertEqual(rendered.count('requires'), 1)
        self.assertEqual(rendered.count('ensures'), 1)
        self.assertEqual([goal['text'] for goal in contract_goals(rendered)],
                         [goal['text'] for goal in selected])

    def test_grouped_expressions_tuples_arrays_and_blocks_keep_their_commas(self):
        expressions = ['f(a, b)', 'result == (a, b)', 'xs == seq![1, 2, 3]',
                       'if a > 0 { p(a, b) } else { q(a, b) }']
        source = 'ensures ' + ',\n'.join(expressions) + ','
        self.assertEqual([goal['text'] for goal in contract_goals(source)], expressions)

    def test_quantifier_and_choose_binders_do_not_become_contract_separators(self):
        expressions = ['forall|i: int, j: int| i <= j ==> f(i, j)',
                       'exists |a: int, b: int| { a + b == n }',
                       'p(choose|a: int, b: int| a == b)', 'result >= 0']
        source = 'ensures ' + ',\n'.join(expressions) + ','
        self.assertEqual([goal['text'] for goal in contract_goals(source)], expressions)

    def test_closure_binder_commas_and_bitwise_operators_are_distinguished(self):
        source = 'ensures |a: int, b: int| a + b, flags | other == expected, done,'
        self.assertEqual([goal['text'] for goal in contract_goals(source)],
                         ['|a: int, b: int| a + b', 'flags | other == expected', 'done'])

    def test_boolean_or_and_empty_binders_are_not_unclosed_parameter_lists(self):
        source = 'ensures forall|| true, p || q, exists|x: int| p(x) || q(x), ready,'
        self.assertEqual(len(contract_goals(source)), 4)
        self.assertTrue(all(goal['kind'] == 'ensures' for goal in contract_goals(source)))

    def test_move_closure_binders_and_explicit_return_type_generics_are_kept(self):
        expressions = ['move |a: int, b: int| a + b',
                       'async move |a: int, b: int| { a + b }',
                       '|a: int, b: int| -> Map<int, Seq<(int, int)>> { build(a, b) }',
                       'result >= 0']
        self.assertEqual([goal['text'] for goal in contract_goals(
            'ensures ' + ',\n'.join(expressions) + ',')], expressions)

    def test_trigger_attributes_and_nested_typed_binder_are_kept(self):
        expression = ('forall|m: Map<int, Seq<(int, int)>>, n: int| '
                      '#[trigger] lookup(m, n) >= 0')
        goals = contract_goals('ensures ' + expression + ', result >= 0,')
        self.assertEqual([goal['text'] for goal in goals], [expression, 'result >= 0'])

    def test_explicit_generic_arguments_and_type_casts_are_kept(self):
        expressions = ['f::<int, Seq<int>>(a, b)', 'x as Map<int, int> == expected',
                       'x as crate::Thing<int, Seq<(int, int)>> == expected',
                       '<T as Trait<int, int>>::holds(x)',
                       'result == <T as Trait<int, Seq<int>>>::make(x)']
        goals = contract_goals('ensures ' + ',\n'.join(expressions) + ',')
        self.assertEqual([goal['text'] for goal in goals], expressions)

    def test_const_generic_groups_and_function_types_do_not_expose_commas(self):
        expressions = ['f::<Array<{ 1 + 2 }, (int, int)>, int>(x)',
                       'f::<fn(int, int) -> int, int>(x)', 'result > 0']
        self.assertEqual([goal['text'] for goal in contract_goals(
            'ensures ' + ', '.join(expressions) + ',')], expressions)

    def test_comparisons_and_shifts_are_not_mistaken_for_type_arguments(self):
        source = 'requires a<b, c>d, x<=y, z>=0, x<<2==y, z>>1==x, ensures done,'
        goals = contract_goals(source)
        self.assertEqual([goal['text'] for goal in goals],
                         ['a<b', 'c>d', 'x<=y', 'z>=0', 'x<<2==y', 'z>>1==x', 'done'])

    def test_comments_strings_raw_strings_and_character_literals_are_opaque(self):
        expressions = ['out == "a,b requires ensures"', 'out == r###"a,b"###',
                       "separator == ','", '/* a,b */ result > 0']
        source = '// requires fake,\nensures ' + ',\n'.join(expressions) + ', // final,\n'
        self.assertEqual([goal['text'] for goal in contract_goals(source)], expressions)

    def test_assembly_places_comma_before_trailing_comment_without_damaging_literal(self):
        goals = [{'id': 'contract.ensures.0', 'kind': 'ensures',
                  'text': 'out == "x,y" // keep this comment'},
                 {'id': 'contract.ensures.1', 'kind': 'ensures',
                  'text': 'out == r#"hello,world"# /* trailing */'}]
        result = assemble_contract(goals)
        self.assertIn('out == "x,y", // keep this comment', result)
        self.assertIn('out == r#"hello,world"#, /* trailing */', result)
        self.assertEqual(len(contract_goals(result)), 2)

    def test_repeated_clause_kind_has_stable_ids_and_one_assembled_keyword(self):
        goals = contract_goals('requires p, ensures q, requires r, ensures s,')
        self.assertEqual([goal['id'] for goal in goals], [
            'contract.requires.0', 'contract.ensures.0',
            'contract.requires.1', 'contract.ensures.1'])
        result = assemble_contract(goals)
        self.assertEqual(result.count('requires'), 1)
        self.assertEqual(result.count('ensures'), 1)
        self.assertEqual(set(goal['text'] for goal in contract_goals(result)), {'p', 'q', 'r', 's'})

    def test_missing_final_comma_and_clause_boundary_are_supported(self):
        goals = contract_goals('requires 0 <= n\nensures result == n')
        self.assertEqual([goal['text'] for goal in goals], ['0 <= n', 'result == n'])

    def test_empty_or_only_comments_has_no_goal(self):
        for source in ('', ' \n ', '// "comment",\n/* nested /* requires */ comment */'):
            with self.subTest(source=source):
                self.assertEqual(contract_goals(source), [])
        self.assertEqual(assemble_contract([]), '')

    def test_unsupported_clauses_and_ambiguous_input_remain_whole(self):
        sources = ['requires p, recommends q, ensures r,', 'decreases n,',
                   'no_unwind', 'ensures f::<int,int(x),',
                   'requires p,, ensures q,', 'ensures forall|a:int,b:int p(a),',
                   'ensures f(a,b,', 'requires', 'ensures p; ensures q,']
        for source in sources:
            with self.subTest(source=source):
                self.assertEqual(contract_goals(source),
                                 [{'id': 'contract', 'kind': 'contract', 'text': source}])
                self.assertEqual(assemble_contract(contract_goals(source)), source)

    def test_whole_contract_fallback_cannot_be_mixed_with_other_conditions(self):
        with self.assertRaises(ValueError):
            assemble_contract([{'id': 'contract', 'kind': 'contract', 'text': 'no_unwind'},
                               {'id': 'contract.ensures.0', 'kind': 'ensures', 'text': 'true'}])

    def test_invalid_types_are_rejected(self):
        with self.assertRaises(TypeError):
            contract_goals(None)
        with self.assertRaises(TypeError):
            assemble_contract(None)


if __name__ == '__main__':
    unittest.main()
