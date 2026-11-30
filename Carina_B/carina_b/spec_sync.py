"""Read saved Verus contracts without rewriting their implementation source.

The generated mathematical modules identify each function's definitions. All
returned source fragments are copied from the submitted file; existing concept
mappings and other local metadata are retained without model inference.
"""
from __future__ import annotations

import copy
import re
from typing import Any, Dict, Mapping

from .inventory import SourceError, function_declaration_start, mask_source, spec_namespace


_PAIRS = {'(': ')', '[': ']', '{': '}'}
_CLAUSE = re.compile(
    r'\b(?:requires|ensures|recommends|decreases|opens_invariants|no_unwind|returns)\b')
_ITEM = re.compile(
    r'(?:#|(?:pub|fn|mod|use|impl|spec|proof|exec|const|static|struct|enum|trait|'
    r'unsafe|extern|async|broadcast|global|assume_specification)\b)')


def _close(clean: str, start: int) -> int:
    expected = []
    for position in range(start, len(clean)):
        char = clean[position]
        if char in _PAIRS:
            expected.append(_PAIRS[char])
        elif char in ')]}':
            if not expected or expected.pop() != char:
                raise SourceError('规约同步无法识别配对的 Rust 分隔符')
            if not expected:
                return position
    raise SourceError('规约同步发现未闭合的 Rust 分隔符')


def _skip(clean: str, position: int) -> int:
    while position < len(clean) and clean[position].isspace():
        position += 1
    return position


def _parameter_end(clean: str, start: int, name: str) -> int:
    # Generic Fn(...) bounds may occur before the actual parameter list.
    position = start
    angle = 0
    while position < len(clean):
        char = clean[position]
        if char == '<':
            angle += 1
        elif char == '>' and angle and clean[position - 1:position + 1] != '->':
            angle -= 1
        elif char == '(' and angle == 0:
            return _close(clean, position)
        elif char in ';{}' and angle == 0:
            break
        position += 1
    raise SourceError('规约同步无法定位函数参数：' + name)


def _body(clean: str, position: int, name: str, *, allow_declaration: bool = False):
    """Skip braced contract expressions before choosing the function body.

    A braced quantifier, match arm or if expression continues with an operator,
    comma, another clause or the actual body. The completed implementation is
    followed by a source item, enclosing brace or EOF. The pruning scanner may
    also accept a bodyless declaration, returned as (None, semicolon_position).
    """
    while position < len(clean):
        char = clean[position]
        if (allow_declaration
                and (position == 0 or not re.match(r'[\w#]', clean[position - 1]))
                and re.match(r'(?:pub|fn|mod|use|impl|spec|proof|exec|const|static|'
                             r'struct|enum|trait|extern|unsafe|async|broadcast|global|'
                             r'assume_specification)\b', clean[position:])):
            raise SourceError('数学函数声明在下一项之前缺少函数体或分号：' + name)
        if char in '([':
            position = _close(clean, position) + 1
        elif char == '{':
            end = _close(clean, position)
            following = _skip(clean, end + 1)
            tail = clean[following:]
            if not tail or tail.startswith('}') or _ITEM.match(tail):
                return position, end
            if not (tail.startswith((',', '{', '.', '?', '[', '('))
                    or allow_declaration and tail.startswith(';')
                    or _CLAUSE.match(tail)
                    or re.match(r'(?:else|by|when|via)\b|[+*/%&|^<>=!\-]', tail)):
                raise SourceError('规约同步无法确定花括号属于合约还是函数体：' + name)
            position = end + 1
        elif char == ';' and allow_declaration:
            return None, position
        elif char in ';)]}':
            raise SourceError('规约同步无法识别函数实现边界：' + name)
        else:
            position += 1
    raise SourceError('规约同步无法定位函数实现：' + name)


def _clause_start(clean: str, position: int, body: int) -> int:
    while position < body:
        clause = _CLAUSE.match(clean, position)
        if clause is not None:
            return position
        if clean[position] in '([':
            position = _close(clean, position) + 1
        else:
            position += 1
    return body


def _preserve_equal(previous: Any, current: str) -> str:
    return previous if isinstance(previous, str) and previous.strip() == current.strip() else current


def _definitions(source: str, clean: str, namespace: str):
    declarations = list(re.finditer(r'\bmod\s+' + re.escape(namespace) + r'\s*\{', clean))
    if len(declarations) != 1:
        raise SourceError('规约同步需要唯一的数学定义模块：' + namespace)
    start = declarations[0].end() - 1
    end = _close(clean, start)
    begin = start + 1
    # This import belongs to compose_verus rather than the mathematical text.
    owned_import = re.match(r'\s*use\s+super\s*::\s*\*\s*;', clean[begin:end])
    if owned_import is not None:
        begin += owned_import.end()
    return source[begin:end].strip(), (declarations[0].start(), end + 1)


def extract_specification(source: str, previous: Mapping[str, Any]) -> Dict[str, Any]:
    """Copy the current file's contracts/definitions over saved local metadata.

    This function has no filesystem side effects. Ambiguous or incomplete
    boundaries raise SourceError before the caller can replace either JSON.
    """
    if not isinstance(source, str) or not isinstance(previous, Mapping):
        raise SourceError('规约同步需要 Rust 源码和已有规约对象')
    groups = previous.get('functions')
    if not isinstance(groups, list):
        raise SourceError('规约同步需要已有 functions 数组')
    if not groups:
        return copy.deepcopy(dict(previous))
    clean = mask_source(source)
    # Confirm complete outer delimiters, rather than accepting a truncated
    # final module after successfully extracting earlier functions.
    position = 0
    while position < len(clean):
        if clean[position] in _PAIRS:
            position = _close(clean, position) + 1
        elif clean[position] in ')]}':
            raise SourceError('规约同步发现多余的 Rust 结束分隔符')
        else:
            position += 1
    ignored = []
    for macro in re.finditer(r'\b(?:macro_rules\s*!\s*\w+|[A-Za-z_]\w*\s*!)\s*([({\[])', clean):
        if re.match(r'verus\s*!', clean[macro.start():]):
            continue
        ignored.append((macro.start(), _close(clean, macro.end() - 1) + 1))
    definitions = {}
    seen = set()
    for group in groups:
        if not isinstance(group, Mapping) or not isinstance(group.get('name'), str):
            raise SourceError('规约同步需要每个函数的名称')
        name = group['name']
        if name in seen:
            raise SourceError('规约同步发现重复的函数名称：' + name)
        seen.add(name)
        definitions[name], bounds = _definitions(source, clean, spec_namespace(name))
        ignored.append(bounds)
    result = copy.deepcopy(dict(previous))
    for group in result['functions']:
        name = group['name']
        matches = [match for match in re.finditer(r'\bfn\s+' + re.escape(name) + r'\b', clean)
                   if not any(start <= match.start() < end for start, end in ignored)]
        if len(matches) != 1:
            raise SourceError('规约同步需要唯一的函数定义：' + name)
        match = matches[0]
        end_params = _parameter_end(clean, match.end(), name)
        body, _end = _body(clean, end_params + 1, name)
        clause = _clause_start(clean, end_params + 1, body)
        declaration = function_declaration_start(source, match.start())
        prefix = clean[declaration:match.start()]
        if re.search(r'\b(?:spec|proof)\s*$', prefix):
            raise SourceError('规约同步的目标已不是执行函数：' + name)
        attributes = []
        for attr in re.finditer(r'#\s*\[', prefix):
            opening = declaration + attr.end() - 1
            ending = _close(clean, opening)
            if re.match(r'\s*verifier\s*::', clean[opening + 1:ending]):
                attributes.append(source[declaration + attr.start():ending + 1].strip())
        group['signature'] = source[match.start():clause].strip()
        group['contract'] = _preserve_equal(group.get('contract'), source[clause:body].strip())
        group['spec'] = _preserve_equal(group.get('spec'), definitions[name])
        group['attributes'] = attributes
    return result
