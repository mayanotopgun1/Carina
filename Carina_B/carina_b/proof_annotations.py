"""Insert owned Verus proof fragments at locally identified source positions.

The model supplies annotations, never replacement Rust. Removing the owned
fragments recovers the input byte for byte, including manual source edits.
This small scanner deliberately rejects an ambiguous target rather than
guessing where its implementation begins.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping

from .inventory import SourceError, mask_source
from .verifier import _reject_trusted

_MARKER = 'carina-ps3-'
_OWNED = re.compile(
    r'\n/\* carina-ps3-begin:([A-Za-z_][A-Za-z_0-9.#-]*):(invariant|proof) \*/\n'
    r'(.*?)\n/\* carina-ps3-end \*/\n', re.S)
_PAIRS = {'(': ')', '[': ']', '{': '}'}
_CLAUSES = re.compile(r'(?:invariant(?:_except_break)?|decreases|ensures|requires)\b')


def _owned(source: str):
    found = list(_OWNED.finditer(source))
    remainder = _OWNED.sub('', source)
    if _MARKER in remainder:
        raise SourceError('PS3 annotation markers are incomplete or occur in unowned source')
    seen = set()
    for match in found:
        # A byte-identical marker inside a string or an enclosing comment is
        # source data, not one of our insertion boundaries. Prefix masking
        # rejects the unfinished literal/comment before any bytes are removed.
        mask_source(source[:match.start() + 1])
        key = match.group(1)
        if key in seen or _MARKER in match.group(3):
            raise SourceError('PS3 annotation markers are duplicated or nested')
        seen.add(key)
    return found


def strip_annotations(source: str) -> str:
    """Remove exactly the insertions owned by PS3, preserving all other bytes."""
    _owned(source)
    return _OWNED.sub('', source)


def current_annotations(source: str) -> List[Dict[str, str]]:
    return [{'site': match.group(1), 'kind': match.group(2), 'text': match.group(3)}
            for match in _owned(source)]


def _close(clean: str, start: int) -> int:
    expected = []
    for offset in range(start, len(clean)):
        char = clean[offset]
        if char in _PAIRS:
            expected.append(_PAIRS[char])
        elif char in ')]}':
            if not expected or expected.pop() != char:
                raise SourceError('PS3 cannot locate a balanced Rust source boundary')
            if not expected:
                return offset
    raise SourceError('PS3 cannot locate a complete Rust source boundary')


def _skip(clean: str, offset: int) -> int:
    while offset < len(clean) and clean[offset].isspace():
        offset += 1
    return offset


def _function_body(clean: str, start: int, name: str):
    paren = clean.find('(', start)
    if paren < 0:
        raise SourceError('PS3 cannot locate function parameters: ' + name)
    offset = _close(clean, paren) + 1
    while offset < len(clean):
        char = clean[offset]
        if char in '([':
            offset = _close(clean, offset) + 1
        elif char == '{':
            end = _close(clean, offset)
            following = _skip(clean, end + 1)
            tail = clean[following:]
            # Braced contract expressions precede another clause, a comma,
            # operator or the actual body. A completed function precedes an
            # item boundary, its enclosing brace or EOF.
            if not tail or tail.startswith('}') or re.match(
                    r'(?:#|(?:pub|fn|mod|use|impl|spec|proof|exec|const|static|'
                    r'struct|enum|trait|unsafe|extern|async)\b)', tail):
                return offset, end
            offset = end + 1
        elif char == ';':
            raise SourceError('PS3 target is a declaration without a body: ' + name)
        elif char in ')]}':
            raise SourceError('PS3 cannot identify the implementation body: ' + name)
        else:
            offset += 1
    raise SourceError('PS3 cannot identify the implementation body: ' + name)


def _complete_loop_head(head: str, kind: str) -> bool:
    """Recognize a conservative subset of complete iterator/condition syntax.

    A loop statement may be followed by a unary tail expression, even on the
    same line. Its first token therefore cannot alone decide whether the
    preceding braces belonged to the loop head or the implementation body.
    """
    if kind == 'for':
        delimiter = re.search(r'(?<![\w#])in\b', head)
        if delimiter is None:
            return False
        head = head[delimiter.end():]
    offset = 0
    needs_operand = True
    pending_blocks = {'if', 'else', 'match', 'unsafe', 'async', 'const',
                      'try', 'move', 'loop', 'while', 'for', 'let',
                      'return', 'break', 'continue', 'yield'}
    while (offset := _skip(head, offset)) < len(head):
        char = head[offset]
        if char in '([{':
            # Calls and indexing may follow an operand. A braced expression
            # is accepted only in operand position, never as a struct suffix.
            if char == '{' and not needs_operand:
                return False
            offset = _close(head, offset) + 1
            needs_operand = False
            continue
        atom = re.match(r'(?:r#)?[A-Za-z_]\w*|[0-9][A-Za-z0-9_]*(?:\.(?!\.)[0-9][A-Za-z0-9_]*)?', head[offset:])
        if atom:
            token = atom.group()
            if token in pending_blocks:
                return False
            if token == 'as' and not needs_operand:
                needs_operand = True
            elif needs_operand:
                needs_operand = False
            else:
                return False
            offset += atom.end()
            continue
        operator = re.match(r'\.\.=|\.\.|::|&&|\|\||==|!=|<=|>=|<<|>>|[.+*/%&|^<>=!?-]', head[offset:])
        if operator is None:
            return False
        token = operator.group()
        if needs_operand:
            if token not in {'-', '*', '&', '&&', '!'}:
                return False
        elif token != '?':
            if token in {'=', '!'}:
                return False
            needs_operand = True
        offset += operator.end()
    return not needs_operand


def _separate_unary_tail(clean: str, start: int, limit: int) -> bool:
    """Accept an ordinary unary expression ending at a statement boundary.

    A further ungrouped block may still be the real loop body. Retain the
    ambiguity guard in that case rather than choosing the preceding block.
    """
    if not re.match(r'-(?!=|>)|!(?!=)|\*(?!=)|&(?!=)', clean[start:]):
        return False
    offset = start
    while offset < limit:
        char = clean[offset]
        if char in '([':
            offset = _close(clean, offset) + 1
        elif char == '{':
            return False
        elif char in ';}':
            break
        else:
            offset += 1
    return _complete_loop_head(clean[start:offset], 'while')


def _loop_body(clean: str, start: int, limit: int, kind: str):
    offset = start
    while offset < limit:
        char = clean[offset]
        if char in '([':
            offset = _close(clean, offset) + 1
        elif char == '{':
            end = _close(clean, offset)
            if end >= limit:
                raise SourceError('PS3 loop extends beyond its function')
            following = _skip(clean, end + 1)
            if kind != 'loop' and (clean[following:following + 1] in {',', '{'}
                                    or _CLAUSES.match(clean, following)):
                offset = end + 1
                continue
            if kind != 'loop' and (clean[following:following + 1] in {'.', '?', '[', '('}
                                    or re.match(r'else\b', clean[following:])):
                # These continuations prove that this block is part of the
                # loop's condition/iterator expression, not its body.
                offset = end + 1
                continue
            if kind != 'loop' and clean[following:following + 1] in set('+-*/%&|^<>=!'):
                if not (_complete_loop_head(clean[start:offset], kind)
                        and _separate_unary_tail(clean, following, limit)):
                    raise SourceError('PS3 cannot safely locate a loop body after a braced operator expression')
            return offset, end
        elif char in ';}':
            raise SourceError('PS3 cannot identify a loop implementation boundary')
        else:
            offset += 1
    raise SourceError('PS3 cannot locate a complete loop body')


def _site_index(source: str, functions: List[str]) -> List[Dict[str, Any]]:
    clean = mask_source(source)
    # Rust macro token trees are not executable source locations. Avoid
    # pretending that textual statements inside one have Rust statement scope.
    macro_ranges = []
    for match in re.finditer(r'\b(?:macro_rules\s*!\s*\w+|[A-Za-z_]\w*\s*!)\s*([({\[])', clean):
        begin = match.end() - 1
        macro_ranges.append((match.start(), _close(clean, begin) + 1))
    # The outer verus! block is the actual source container, not an opaque
    # user-defined macro invocation.
    macro_ranges = [(begin, end) for begin, end in macro_ranges
                    if not re.match(r'verus\s*!', clean[begin:])]

    sites = []

    def add(identifier, function, kind, position, context):
        sites.append({'id': identifier, 'function': function, 'kind': kind,
                      'line': source.count('\n', 0, position) + 1,
                      'context': context.strip(), '_offset': position})

    for name in functions:
        matches = [match for match in re.finditer(r'\bfn\s+' + re.escape(name) + r'\s*(?:<[^;{}]*>)?\s*\(', clean)
                   if not any(a <= match.start() < b for a, b in macro_ranges)]
        if len(matches) != 1:
            raise SourceError('PS3 requires one explicit source definition: ' + name)
        body, end = _function_body(clean, matches[0].start(), name)
        add(name + '.entry', name, 'proof', body + 1, 'function body entry')
        loops = []
        for match in re.finditer(r'\b(for|while|loop)\b', clean[body + 1:end]):
            start = body + 1 + match.start()
            if any(a <= start < b for a, b in macro_ranges):
                continue
            # for<'a> trait bounds are type syntax, not a loop.
            if match.group(1) == 'for' and clean[_skip(clean, body + 1 + match.end()):].startswith('<'):
                continue
            loop_start, loop_end = _loop_body(clean, body + 1 + match.end(), end, match.group(1))
            loops.append((start, loop_start, loop_end))
        for number, (start, loop_start, loop_end) in enumerate(loops, 1):
            label = name + '.loop' + str(number)
            context = source[start:loop_start]
            add(label, name, 'invariant', loop_start, context)
            add(label + '.entry', name, 'proof', loop_start + 1, context + ' { ... }')

        # Register statement starts only where syntax establishes a boundary.
        # A model cannot move an insertion into a parameter, expression, string
        # or macro token tree by supplying an arbitrary byte offset.
        statement_number = 0
        for match in re.finditer(r'\b(?:let|if|while|for|loop|return|break|continue)\b', clean[body + 1:end]):
            position = body + 1 + match.start()
            if any(a <= position < b for a, b in macro_ranges):
                continue
            previous = clean[body + 1:position].rstrip()
            if previous and previous[-1] not in '{;}':
                continue
            # A block in a closure or control condition is not necessarily a
            # statement scope. Those cases remain available through loop entry
            # or the enclosing function entry rather than a guessed location.
            statement_number += 1
            line_end = source.find('\n', position)
            line_end = end if line_end < 0 else min(line_end, end)
            add(name + '.stmt' + str(statement_number), name, 'proof', position,
                source[position:line_end])
    return sites


def discover_sites(source: str, functions: List[str]) -> List[Dict[str, Any]]:
    base = strip_annotations(source)
    return [{key: value for key, value in site.items() if key != '_offset'}
            for site in _site_index(base, functions)]


def _validate_fragment(text: str, kind: str) -> None:
    if _MARKER in text:
        raise SourceError('PS3 annotation text contains a reserved local marker')
    _reject_trusted(text)
    clean = mask_source(text).strip()
    expected = []
    for char in clean:
        if char in _PAIRS:
            expected.append(_PAIRS[char])
        elif char in ')]}':
            if not expected or expected.pop() != char:
                raise SourceError('PS3 annotation has unbalanced delimiters')
    if expected:
        raise SourceError('PS3 annotation has unbalanced delimiters')
    if re.search(r'\b(?:return|break|continue|fn|mod|use|impl|struct|enum|trait|'
                 r'const|static|extern|exec|unsafe|cfg|cfg_attr)\b', clean):
        raise SourceError('PS3 annotation contains executable control flow or source items')
    for assignment in re.finditer(r'(?<![<>=!])(?:[+*/%&|^-])?=(?!=|>)', clean):
        # A ghost-local binding inside a proof block introduces no assignment
        # to implementation state. Other assignments are not annotation data.
        prefix = clean[:assignment.start()]
        declaration = re.search(r'(?:^|[;{}])\s*let\s+(?:ghost\s+)?(?:mut\s+)?'
                                r'(?:r#)?[A-Za-z_]\w*\s*(?::[^=;{}]+)?\s*$', prefix)
        if kind != 'proof' or declaration is None or assignment.group() != '=':
            raise SourceError('PS3 annotation contains an assignment')
    if re.search(r'\b[A-Za-z_]\w*\s*!(?![=])', clean):
        raise SourceError('PS3 annotation contains a macro invocation')
    if not clean:
        raise SourceError('PS3 annotation contains only comments or whitespace')
    if kind == 'invariant':
        if not re.match(r'(?:invariant(?:_except_break)?|decreases)\b', clean):
            raise SourceError('PS3 loop annotation requires invariant or decreases clauses')
        if re.search(r'\b(?:requires|ensures|recommends|opens_invariants|no_unwind|returns)\b', clean):
            raise SourceError('PS3 loop annotation cannot change the function contract')
        # A top-level block here could become the actual loop implementation,
        # moving the original body outside the loop. Braced spec expressions
        # remain available inside parentheses, where they cannot occupy the
        # implementation body's syntactic position.
        nesting = []
        for char in clean:
            if char == '{' and not nesting:
                raise SourceError('PS3 loop annotation requires parenthesized braced expressions')
            if char == ';' and not nesting:
                raise SourceError('PS3 loop annotation cannot contain a top-level statement')
            if char in _PAIRS:
                nesting.append(_PAIRS[char])
            elif char in ')]}':
                nesting.pop()
        return
    position = 0
    while position < len(clean):
        position = _skip(clean, position)
        if position >= len(clean):
            break
        token = re.match(r'(assert|proof)\b', clean[position:])
        if token is None:
            raise SourceError('PS3 proof annotation must consist of assert or proof statements')
        position = _skip(clean, position + token.end())
        opening = '(' if token.group(1) == 'assert' else '{'
        if clean[position:position + 1] != opening:
            raise SourceError('PS3 proof annotation has an incomplete proof statement')
        position = _skip(clean, _close(clean, position) + 1)
        if token.group(1) == 'assert' and re.match(r'by\b', clean[position:]):
            position = _skip(clean, position + 2)
            prover = False
            if clean[position:position + 1] == '(':
                prover = True
                position = _skip(clean, _close(clean, position) + 1)
            if prover and clean[position:position + 1] == ';':
                position += 1
                continue
            if clean[position:position + 1] != '{':
                raise SourceError('PS3 assert-by annotation requires a proof block')
            position = _skip(clean, _close(clean, position) + 1)
            if clean[position:position + 1] == ';':
                position += 1
        elif token.group(1) == 'assert':
            if clean[position:position + 1] != ';':
                raise SourceError('PS3 assert annotation requires a terminating semicolon')
            position += 1
        elif clean[position:position + 1] == ';':
            position += 1


def validate_annotations(decision: Mapping[str, Any], sites: List[Dict[str, Any]]) -> None:
    if not isinstance(decision, dict) or set(decision) != {'reason', 'annotations'}:
        raise ValueError('PS3 must return exactly reason and annotations')
    if not isinstance(decision['reason'], str) or not decision['reason'].strip():
        raise ValueError('PS3 reason must be nonempty text')
    if not isinstance(decision['annotations'], list):
        raise ValueError('PS3 annotations must be an array')
    allowed = {site['id']: site['kind'] for site in sites}
    seen = set()
    for annotation in decision['annotations']:
        if not isinstance(annotation, dict) or set(annotation) != {'site', 'kind', 'text'}:
            raise ValueError('PS3 annotations require exactly site, kind and text')
        site, kind, text = annotation['site'], annotation['kind'], annotation['text']
        if not isinstance(site, str) or site not in allowed or site in seen:
            raise ValueError('PS3 annotation site is unknown or duplicated: ' + str(site))
        if kind != allowed[site] or not isinstance(text, str):
            raise ValueError('PS3 annotation kind and text must match the local site')
        seen.add(site)
        if text:
            _validate_fragment(text, kind)


def apply_annotations(source: str, decision: Mapping[str, Any], functions: List[str]) -> str:
    base = strip_annotations(source)
    indexed = _site_index(base, functions)
    validate_annotations(decision, indexed)
    current = {item['site']: item for item in current_annotations(source)}
    for item in decision['annotations']:
        if item['text']:
            current[item['site']] = dict(item)
        else:
            current.pop(item['site'], None)
    combined = {'reason': decision['reason'], 'annotations': list(current.values())}
    validate_annotations(combined, indexed)
    changes = []
    for site in indexed:
        annotation = current.get(site['id'])
        if annotation is None:
            continue
        content = ('\n/* carina-ps3-begin:' + site['id'] + ':' + annotation['kind'] + ' */\n'
                   + annotation['text'] + '\n/* carina-ps3-end */\n')
        changes.append((site['_offset'], content))
    annotated = base
    for offset, content in sorted(changes, reverse=True):
        annotated = annotated[:offset] + content + annotated[offset:]
    if strip_annotations(annotated) != base:
        raise SourceError('PS3 annotation insertion changed the frozen implementation or specification')
    return annotated
