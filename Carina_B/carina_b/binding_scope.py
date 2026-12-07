"""Check that function contracts do not bind symbols to body-local values.

This is a conservative lexical check for explicit Rust bindings, rather than a
Rust name resolver. Parameters and source-level objects remain available at the
function boundary; body-local values are available only to body annotations.
Unrecognized names are still diagnosed by Verus's normal name/type checking.
"""
from __future__ import annotations

import re
from typing import Any, Mapping

from .inventory import SourceError, inspect_source, mask_source
from .spec_bindings import revised_contract_goals
from .spec_sync import _close


_IDENT = re.compile(r'(?:r#)?[A-Za-z_]\w*')
_SLOT = re.compile(r'\{\{\s*([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?)\s*\}\}')
_PAIRS = {'(': ')', '[': ']', '{': '}'}
_PATTERN_WORDS = {'mut', 'ref', 'box', 'true', 'false', '_'}
_TYPE_WORDS = {'as', 'int', 'nat', 'bool', 'char', 'str', 'Self',
               'u8', 'u16', 'u32', 'u64', 'u128', 'usize',
               'i8', 'i16', 'i32', 'i64', 'i128', 'isize', 'f32', 'f64'}


def _name(value: str) -> str:
    return value[2:] if value.startswith('r#') else value


def _pattern_end(text: str, position: int, *, for_loop: bool = False) -> int:
    """Find a pattern's type/initializer boundary, skipping destructuring."""
    while position < len(text):
        char = text[position]
        if char in _PAIRS:
            position = _close(text, position) + 1
            continue
        if char == ':' and text[position - 1:position + 1] != '::' and text[position:position + 2] != '::':
            return position
        if char in '=;':
            return position
        if for_loop and re.match(r'in\b', text[position:]) and (
                position == 0 or not re.match(r'[\w#]', text[position - 1])):
            return position
        position += 1
    return position


def _pattern_names(pattern: str) -> set:
    result = set()
    for match in _IDENT.finditer(pattern):
        name = _name(match.group())
        before, after = pattern[:match.start()], pattern[match.end():]
        if name in _PATTERN_WORDS:
            continue
        # Paths/constructors and explicit struct field labels are not binders.
        if (re.search(r'::\s*$', before) or re.match(r'\s*::', after)
                or re.match(r'\s*[({]', after)
                or re.match(r'\s*:(?!:)', after)):
            continue
        # A bare capitalized pattern can denote a constant or a unit variant.
        if name != 'self' and name[:1].isupper():
            continue
        result.add(name)
    return result


def _parameter_names(clean: str, function: Mapping[str, Any]) -> set:
    start = function['start_offset']
    declaration = re.match(r'fn\s+(?:r#)?[A-Za-z_]\w*', clean[start:])
    if declaration is None:
        raise SourceError('无法确定目标函数的参数作用域')
    position = start + declaration.end()
    angle = 0
    while position < function['body_start']:
        char = clean[position]
        if char == '<':
            angle += 1
        elif char == '>' and angle and clean[position - 1:position + 1] != '->':
            angle -= 1
        elif char == '(' and not angle:
            opening = position
            ending = _close(clean, opening)
            break
        position += 1
    else:
        raise SourceError('无法确定目标函数的参数列表')
    # Parameter types may contain commas, function pointers or const generics.
    content = clean[opening + 1:ending]
    parameters, item_start, position, angle = [], 0, 0, 0
    while position < len(content):
        char = content[position]
        if char in _PAIRS:
            position = _close(content, position) + 1
            continue
        if char == '<':
            angle += 1
        elif char == '>' and angle and content[position - 1:position + 1] != '->':
            angle -= 1
        elif char == ',' and not angle:
            parameters.append(content[item_start:position])
            item_start = position + 1
        position += 1
    parameters.append(content[item_start:])
    names = set()
    for parameter in parameters:
        names.update(_pattern_names(parameter[:_pattern_end(parameter, 0)]))
    return names


def _without_macros(body: str) -> str:
    chars = list(body)
    macros = re.compile(r'\b(?:macro_rules\s*!\s*(?:r#)?[A-Za-z_]\w*|'
                        r'(?:r#)?[A-Za-z_]\w*\s*!)\s*([({\[])')
    for match in macros.finditer(body):
        end = _close(body, match.end() - 1) + 1
        for position in range(match.start(), end):
            if chars[position] != '\n':
                chars[position] = ' '
    return ''.join(chars)


def _local_names(clean: str, function: Mapping[str, Any]) -> set:
    body = _without_macros(clean[function['body_start'] + 1:function['end_offset'] - 1])
    names = set()
    for match in re.finditer(r'\b(let|for)\b', body):
        start = match.end()
        # for<'a> in a type is not a loop binding.
        if match.group(1) == 'for' and body[start:].lstrip().startswith('<'):
            continue
        end = _pattern_end(body, start, for_loop=match.group(1) == 'for')
        names.update(_pattern_names(body[start:end]))
    names.update(_name(match.group(1)) for match in re.finditer(
        r'\b(?:const|static(?:\s+mut)?)\s+((?:r#)?[A-Za-z_]\w*)\s*:', body))
    return names


def _boundary_items(clean: str, functions: list) -> set:
    """Explicit source objects can share names with body-local shadowing."""
    chars = list(clean)
    for function in functions:
        for position in range(function['body_start'], function['end_offset']):
            if chars[position] != '\n':
                chars[position] = ' '
    outside = ''.join(chars)
    result = {_name(match.group(1)) for match in re.finditer(
        r'\b(?:const|static(?:\s+mut)?|fn)\s+((?:r#)?[A-Za-z_]\w*)\b', outside)}
    # An imported value can be shadowed inside the body without disappearing
    # from the function boundary. Keep imported aliases conservatively.
    for match in re.finditer(r'\buse\s+([^;]+);', outside):
        clause = match.group(1)
        for leaf in re.finditer(r'((?:r#)?[A-Za-z_]\w*)'
                                r'(?:\s+as\s+((?:r#)?[A-Za-z_]\w*))?'
                                r'\s*(?=[,}]|$)', clause):
            result.add(_name(leaf.group(2) or leaf.group(1)))
    return result


def _value_references(expression: str) -> set:
    clean = mask_source(expression)
    result = set()
    for match in _IDENT.finditer(clean):
        name = _name(match.group())
        before, after = clean[:match.start()], clean[match.end():]
        if name in _TYPE_WORDS:
            continue
        # A field, associated item, module path or cast type is not a reference
        # to a same-named body-local value.
        if (re.search(r'(?:\.|::)\s*$', before) or re.match(r'\s*::', after)
                or re.search(r'\bas\s+$', before)):
            continue
        result.add(name)
    return result


def validate_contract_binding_scope(response: Mapping[str, Any], first: Mapping[str, Any],
                                    code: str, name: str) -> None:
    """Reject known out-of-scope values used by applicable contract targets.

    Body annotations are intentionally not checked against boundary scope.
    Their positions and names are checked by the insertion guards and Verus.
    """
    inventory = inspect_source(code)
    matches = [function for function in inventory['functions'] if function['name'] == name]
    if len(matches) != 1:
        raise SourceError('合约变量作用域需要唯一的目标函数：' + name)
    function = matches[0]
    clean = mask_source(code)
    parameters = _parameter_names(clean, function)
    boundary = _boundary_items(clean, inventory['functions']) | parameters
    locals_only = _local_names(clean, function) - boundary
    has_result = function['return_type'].strip() not in {'', '()', '!'}
    bindings = {item['symbol']: item['expression'] for item in response.get('bindings', [])}
    excluded = {item['target'] for item in response.get('excluded', [])}
    for goal in revised_contract_goals(first, response):
        if goal['id'] in excluded:
            continue
        for slot in _SLOT.finditer(mask_source(goal['text'])):
            symbol = slot.group(1)
            expression = bindings.get(symbol)
            if symbol == 'spec' or expression is None:
                continue
            references = _value_references(expression)
            kind = goal['kind']
            if kind == 'contract':
                # An unsupported clause can keep the whole contract as
                # one conservative goal. Still recognize whether this
                # slot precedes the return-time ensures section.
                prefix = mask_source(goal['text'])[:slot.start()]
                clauses = list(re.finditer(r'(?<![\w#])(?:requires|ensures)\b', prefix))
                if clauses:
                    kind = clauses[-1].group()
            allowed_return = {'result'} if kind == 'ensures' and has_result else set()
            illegal = sorted((references & locals_only) - allowed_return)
            if illegal:
                raise ValueError('合约目标 ' + goal['id'] + ' 的占位符 ' + symbol
                                 + ' 对应了函数体内局部变量 ' + ', '.join(illegal)
                                 + '；合约使用函数参数、全局对象及 ensures 中的命名返回值 result')
            if 'result' in references and 'result' not in boundary:
                if kind in {'requires', 'decreases'}:
                    raise ValueError(kind + ' 中的占位符 ' + symbol
                                     + ' 不能对应返回值 result；该值仅在函数返回后可用')
                if not has_result:
                    raise ValueError('目标函数 ' + name + ' 没有可绑定的返回值 result')
