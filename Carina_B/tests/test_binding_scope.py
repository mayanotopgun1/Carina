"""Contract bindings use boundary objects; body annotations can use locals."""
import copy
import unittest

from Carina_B.carina_b.binding_scope import validate_contract_binding_scope
from Carina_B.carina_b.inventory import SourceError


def first(contract='requires {{input}} >= 1, ensures {{answer}} >= 0,'):
    return {'spec': '', 'contract': contract, 'concept_mapping': [], 'annotations': []}


def response(input_expression='n as int', result_expression='result as int', excluded=None):
    value = {'bindings': [{'symbol': 'input', 'expression': input_expression},
                          {'symbol': 'answer', 'expression': result_expression}],
             'locations': []}
    if excluded is not None:
        value['excluded'] = excluded
    return value


class BindingScopeTests(unittest.TestCase):
    code = '''fn calc(n: i64) -> i64 {
    let mut f1 = 2;
    let mut f2 = 1;
    let mut tmp = 0;
    for index in 0..n - 1 {
        tmp = f1 + f2;
        f1 = f2;
        f2 = tmp;
    }
    tmp
}'''

    def test_run9_body_local_result_mapping_is_rejected_with_specific_feedback(self):
        with self.assertRaisesRegex(ValueError, r'answer.*局部变量 tmp'):
            validate_contract_binding_scope(response(result_expression='tmp as int'), first(),
                                            self.code, 'calc')

    def test_parameters_and_named_result_with_mathematical_casts_are_valid(self):
        original = response()
        frozen = copy.deepcopy(original)
        validate_contract_binding_scope(original, first(), self.code, 'calc')
        self.assertEqual(original, frozen)

    def test_loop_binding_is_not_a_function_contract_variable(self):
        with self.assertRaisesRegex(ValueError, '局部变量 index'):
            validate_contract_binding_scope(response(result_expression='index as int'), first(),
                                            self.code, 'calc')

    def test_tuple_destructuring_local_bindings_are_rejected(self):
        code = 'fn calc(n: i64) -> i64 { let (left, mut right): (i64, i64) = (n, 1); left + right }'
        for name in ('left', 'right'):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, '局部变量 ' + name):
                validate_contract_binding_scope(response(result_expression=name), first(), code, 'calc')

    def test_struct_destructuring_rejects_binding_but_not_field_label(self):
        code = 'fn calc(n: i64) -> i64 { let Point { x: tmp, y } = point(); tmp + y }'
        with self.assertRaisesRegex(ValueError, '局部变量 tmp'):
            validate_contract_binding_scope(response(result_expression='tmp'), first(), code, 'calc')
        with self.assertRaisesRegex(ValueError, '局部变量 y'):
            validate_contract_binding_scope(response(result_expression='y'), first(), code, 'calc')
        # `x` is only a field label in this pattern, not a known body-local.
        validate_contract_binding_scope(response(result_expression='x'), first(), code, 'calc')

    def test_body_local_symbols_used_only_in_annotations_are_allowed(self):
        abstract = first('requires {{input}} >= 1, ensures {{answer}} >= 0,')
        abstract['annotations'] = [{'kind': 'proof', 'text': 'assert({{state}} >= 0);',
                                    'description': '函数中间状态'}]
        value = response()
        value['bindings'].append({'symbol': 'state', 'expression': 'tmp as int'})
        value['locations'] = [{'annotation': 0, 'site': 'calc.loop1.entry'}]
        validate_contract_binding_scope(value, abstract, self.code, 'calc')

        value['rewrites'] = [{'target': 'contract.ensures.0', 'text': '{{answer}} == {{state}}'}]
        with self.assertRaisesRegex(ValueError, 'state.*局部变量 tmp'):
            validate_contract_binding_scope(value, abstract, self.code, 'calc')

    def test_explicitly_excluded_output_condition_does_not_apply_boundary_check(self):
        abstract = first('requires {{input}} >= 1, ensures {{answer}} >= 0, {{stdout}} == seq![],')
        value = response(excluded=[{'target': 'contract.ensures.1',
                                    'reason': '当前计算函数不负责标准输出'}])
        value['bindings'].append({'symbol': 'stdout', 'expression': 'tmp as int'})
        validate_contract_binding_scope(value, abstract, self.code, 'calc')

    def test_requires_cannot_use_the_function_return_value(self):
        with self.assertRaisesRegex(ValueError, 'requires.*返回值 result'):
            validate_contract_binding_scope(response(input_expression='result as int'), first(),
                                            self.code, 'calc')

    def test_whole_contract_fallback_still_checks_return_time_scope(self):
        abstract = first('requires {{input}} >= 1, decreases 1, ensures {{answer}} >= 0,')
        with self.assertRaisesRegex(ValueError, 'requires.*返回值 result'):
            validate_contract_binding_scope(response(input_expression='result'), abstract,
                                            self.code, 'calc')

    def test_unit_or_diverging_function_has_no_meaningful_named_return_value(self):
        for code in ('fn calc(n: i64) {}', 'fn calc(n: i64) -> () {}',
                     'fn calc(n: i64) -> ! { loop {} }'):
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, '没有可绑定的返回值'):
                validate_contract_binding_scope(response(), first(), code, 'calc')

    def test_body_shadowing_does_not_hide_a_parameter_from_the_contract(self):
        code = 'fn calc(n: i64) -> i64 { let n = n + 1; n }'
        validate_contract_binding_scope(response(), first(), code, 'calc')

    def test_destructured_parameters_and_self_are_boundary_bindings(self):
        code = 'fn calc((n, other): (i64, i64)) -> i64 { let n = other; n }'
        validate_contract_binding_scope(response(), first(), code, 'calc')
        code = 'impl Counter { fn calc(&self, n: i64) -> i64 { let tmp = n; tmp } }'
        validate_contract_binding_scope(response(input_expression='self.n as int'), first(), code, 'calc')

    def test_globals_and_global_shadowing_remain_available_at_the_boundary(self):
        code = ('const LIMIT: i64 = 100; static mut STATE: i64 = 1;\n'
                'fn calc(n: i64) -> i64 { let LIMIT = n; let tmp = STATE; tmp }')
        validate_contract_binding_scope(response(input_expression='LIMIT', result_expression='STATE'),
                                        first(), code, 'calc')

    def test_named_and_grouped_imports_remain_available_at_the_boundary(self):
        for declaration in ('use source::tmp;', 'use source::{LIMIT, tmp};',
                            'use source::{nested::{tmp}, LIMIT};',
                            'use source::{value as tmp, other};'):
            code = declaration + '\nfn calc(n: i64) -> i64 { let tmp = n; tmp }'
            with self.subTest(declaration=declaration):
                validate_contract_binding_scope(response(result_expression='tmp'), first(), code, 'calc')

    def test_body_local_constants_are_not_boundary_objects(self):
        code = 'fn calc(n: i64) -> i64 { const LOCAL: i64 = 1; static mut INNER: i64 = 2; n }'
        for name in ('LOCAL', 'INNER'):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, '局部变量 ' + name):
                validate_contract_binding_scope(response(result_expression=name), first(), code, 'calc')

    def test_field_names_module_paths_and_cast_types_are_not_local_value_lookups(self):
        code = 'fn calc(n: i64) -> i64 { let tmp = n; tmp }'
        for expression in ('state.tmp as int', 'tmp::LIMIT', 'n as tmp'):
            with self.subTest(expression=expression):
                validate_contract_binding_scope(response(result_expression=expression), first(), code, 'calc')
        with self.assertRaisesRegex(ValueError, '局部变量 tmp'):
            validate_contract_binding_scope(response(result_expression='tmp.field as int'), first(), code, 'calc')

    def test_comment_literal_and_macro_tokens_do_not_declare_body_local_values(self):
        code = ('fn calc(n: i64) -> i64 { // let hidden = 0;\n'
                'let text = "let hidden = 0;"; generate!(let hidden = 0;); n }')
        validate_contract_binding_scope(response(result_expression='hidden'), first(), code, 'calc')

    def test_a_const_inside_another_function_does_not_make_a_local_value_global(self):
        code = ('fn other() { const tmp: i64 = 1; }\n'
                'fn calc(n: i64) -> i64 { let tmp = n; tmp }')
        with self.assertRaisesRegex(ValueError, '局部变量 tmp'):
            validate_contract_binding_scope(response(result_expression='tmp'), first(), code, 'calc')

    def test_raw_identifier_binding_is_checked_but_a_same_named_field_is_not(self):
        code = 'fn calc(n: i64) -> i64 { let r#type = n; r#type }'
        with self.assertRaisesRegex(ValueError, '局部变量 type'):
            validate_contract_binding_scope(response(result_expression='r#type as int'), first(), code, 'calc')
        validate_contract_binding_scope(response(result_expression='object.r#type as int'), first(), code, 'calc')

    def test_missing_or_ambiguous_function_is_a_source_error(self):
        for code in ('fn other() {}', 'fn calc() {} fn calc() {}'):
            with self.subTest(code=code), self.assertRaises(SourceError):
                validate_contract_binding_scope(response(), first(), code, 'calc')


if __name__ == '__main__':
    unittest.main()
