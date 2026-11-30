"""Read independent Verus contract conditions without changing their meaning.

This is a conservative source scanner, not a Verus parser. Standard requires
and ensures lists are split at grammar-level commas only. Unsupported clause
syntax is retained as one whole-contract goal instead of guessing boundaries.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List

from .inventory import SourceError, mask_source


_PAIRS = {'(': ')', '[': ']', '{': '}'}
_CLAUSE = re.compile(
    r'(?:requires|ensures|recommends|decreases|returns|opens_invariants|no_unwind)\b')
_SUPPORTED = {'requires', 'ensures'}
_RAW = re.compile(r'(?:br|cr|r)(#{0,255})"')
_CHAR = re.compile(r"'(?:\\(?:u\{[0-9a-fA-F_]+\}|x[0-9a-fA-F]{2}|.)|[^'\\\n])'")


class _Uncertain(ValueError):
    pass


def _without_comments(text: str) -> str:
    """Keep literal tokens when distinguishing an expression from comments."""
    result = list(text)
    position = 0
    while position < len(text):
        start = position
        if text.startswith('//', position):
            position = text.find('\n', position)
            position = len(text) if position < 0 else position
        elif text.startswith('/*', position):
            position += 2
            depth = 1
            while position < len(text) and depth:
                if text.startswith('/*', position):
                    depth += 1
                    position += 2
                elif text.startswith('*/', position):
                    depth -= 1
                    position += 2
                else:
                    position += 1
            if depth:
                raise _Uncertain('unterminated comment')
        else:
            raw = _RAW.match(text, position)
            if raw and (position == 0 or not (text[position - 1].isalnum()
                                             or text[position - 1] == '_')):
                marker = '"' + raw.group(1)
                ending = text.find(marker, raw.end())
                if ending < 0:
                    raise _Uncertain('unterminated raw literal')
                position = ending + len(marker)
            elif text[position] == '"':
                position += 1
                while position < len(text):
                    if text[position] == '\\':
                        position += 2
                    elif text[position] == '"':
                        position += 1
                        break
                    else:
                        position += 1
                else:
                    raise _Uncertain('unterminated string literal')
            elif text[position] == "'" and _CHAR.match(text, position):
                position = _CHAR.match(text, position).end()
            else:
                position += 1
            continue
        for index in range(start, position):
            if result[index] != '\n':
                result[index] = ' '
    return ''.join(result)


def _group_end(clean: str, opening: int) -> int:
    expected = []
    for position in range(opening, len(clean)):
        char = clean[position]
        if char in _PAIRS:
            expected.append(_PAIRS[char])
        elif char in ')]}':
            if not expected or expected.pop() != char:
                raise _Uncertain('unbalanced group')
            if not expected:
                return position
    raise _Uncertain('unclosed group')


def _angle_end(clean: str, opening: int) -> int:
    depth, position = 1, opening + 1
    while position < len(clean):
        char = clean[position]
        if char in _PAIRS:
            position = _group_end(clean, position) + 1
            continue
        if char == '<':
            depth += 1
        elif char == '>' and clean[position - 1:position + 1] != '->':
            depth -= 1
            if depth == 0:
                return position
        elif char in ';)]}':
            raise _Uncertain('uncertain generic arguments')
        position += 1
    raise _Uncertain('unclosed generic arguments')


def _generic_start(clean: str, position: int, condition: int) -> bool:
    if clean[position:position + 2] in {'<<', '<='}:
        return False
    prefix = clean[condition:position].rstrip()
    if prefix.endswith('::'):
        return True
    if not prefix or prefix[-1] in '=!:&|+-*/%':
        try:
            ending = _angle_end(clean, position)
        except _Uncertain:
            pass
        else:
            if clean[ending + 1:].lstrip().startswith('::'):
                return True  # Qualified path: <T as Trait<A,B>>::member.
    # Expression generics require turbofish. Plain generic syntax is possible
    # after a cast, including qualified types such as `as crate::Map<int,int>`.
    return re.search(r'(?:\b(?:as|is)\s+|->\s*)(?:[&*]\s*)?(?:const\s+|mut\s+)?'
                     r'(?:[A-Za-z_]\w*\s*::\s*)*[A-Za-z_]\w*\s*$', prefix) is not None


def _pipe_start(clean: str, position: int, condition: int) -> bool:
    prefix = clean[condition:position].rstrip()
    if re.search(r'\b(?:forall|exists|choose|move|async)\s*$', prefix):
        return True
    # A closure can start a condition or follow an expression operator. A
    # single bitwise `|` following an operand is not a parameter binder.
    return not prefix or prefix[-1] in '=!:&'


def _fallback(text: str) -> List[Dict[str, str]]:
    return [{'id': 'contract', 'kind': 'contract', 'text': text}]


def contract_goals(text: str) -> List[Dict[str, str]]:
    """Return ordered independent conditions, or one unchanged fallback goal.

    IDs are stable within each clause kind, starting at zero. Literals,
    comments, grouped expressions, quantifier binders and explicit generic
    arguments do not expose separators to the condition list scanner.
    """
    if not isinstance(text, str):
        raise TypeError('contract 必须是文本')
    try:
        if not _without_comments(text).strip():
            return []
        clean = mask_source(text)
        position = len(clean) - len(clean.lstrip())
        initial = _CLAUSE.match(clean, position)
        if initial is None or initial.group() not in _SUPPORTED:
            return _fallback(text)
        current = initial.group()
        condition = position = initial.end()
        counts = {}
        goals = []
        binder = False

        def append(ending: int, separator: bool = False) -> None:
            expression = text[condition:ending].strip()
            if not _without_comments(expression).strip():
                if separator:
                    raise _Uncertain('empty condition before comma')
                return
            number = counts.get(current, 0)
            counts[current] = number + 1
            goals.append({'id': 'contract.' + current + '.' + str(number),
                          'kind': current, 'text': expression})

        while position < len(clean):
            char = clean[position]
            if char in _PAIRS:
                position = _group_end(clean, position) + 1
                continue
            if char in ')]};':
                raise _Uncertain('unsupported or incomplete expression')
            if char == '|' and clean[position:position + 2] == '||':
                position += 2
                continue
            if char == '|':
                if binder:
                    binder = False
                elif _pipe_start(clean, position, condition):
                    binder = True
                position += 1
                continue
            if binder:
                position += 1
                continue
            if char == '<' and _generic_start(clean, position, condition):
                position = _angle_end(clean, position) + 1
                continue
            if char == ',':
                append(position, separator=True)
                position += 1
                condition = position
                continue
            clause = _CLAUSE.match(clean, position)
            previous = clean[position - 1:position]
            if clause and not re.match(r'[\w#.:]', previous):
                append(position)
                current = clause.group()
                if current not in _SUPPORTED:
                    return _fallback(text)
                condition = position = clause.end()
                continue
            position += 1
        if binder:
            raise _Uncertain('unclosed parameter binder')
        append(len(text))
        return goals if goals else _fallback(text)
    except (SourceError, _Uncertain):
        return _fallback(text)


def _terminated(expression: str) -> str:
    """Put a separator before trailing comments, retaining literal tokens."""
    expression = expression.strip()
    visible = _without_comments(expression).rstrip()
    if not visible:
        raise ValueError('合约条件不能为空')
    last = len(visible) - 1
    if visible[last] == ',':
        return expression
    return expression[:last + 1] + ',' + expression[last + 1:]


def assemble_contract(goals: List[Dict[str, Any]]) -> str:
    """Assemble selected complete conditions without inventing new formulas."""
    if not isinstance(goals, list):
        raise TypeError('goals 必须是数组')
    if not goals:
        return ''
    if any(goal.get('kind') == 'contract' for goal in goals):
        if len(goals) != 1 or not isinstance(goals[0].get('text'), str):
            raise ValueError('完整合约目标不能与拆分条件混合')
        return goals[0]['text']
    clauses = {}
    for goal in goals:
        kind, expression = goal.get('kind'), goal.get('text')
        if kind not in _SUPPORTED or not isinstance(expression, str):
            raise ValueError('合约目标需要 requires/ensures 类型和条件文本')
        clauses.setdefault(kind, []).append(_terminated(expression))
    return '\n'.join(kind + '\n' + '\n'.join(expressions)
                     for kind, expressions in clauses.items())
