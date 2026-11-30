"""Small, offset-preserving Rust source inventory for local annotation insertion.

This scanner records explicit source functions. It does not expand macros or
infer requirements, and it fails when source delimiters are incomplete.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List


class SourceError(ValueError):
    """Rust source cannot be safely composed with generated annotations."""


def spec_namespace(name: str) -> str:
    """Return the mathematical-spec module for a validated Rust function name."""
    return '_carina_spec_' + (name[2:] if name.startswith('r#') else name)


def mask_source(source: str) -> str:
    """Mask comments and literals, preserving offsets and physical newlines."""
    chars = list(source)
    i, size = 0, len(source)

    def blank(start: int, end: int) -> None:
        for index in range(start, end):
            if chars[index] != '\n':
                chars[index] = ' '

    while i < size:
        if source.startswith('//', i):
            end = source.find('\n', i)
            end = size if end < 0 else end
            blank(i, end)
            i = end
        elif source.startswith('/*', i):
            start, depth = i, 1
            i += 2
            while i < size and depth:
                if source.startswith('/*', i):
                    depth += 1
                    i += 2
                elif source.startswith('*/', i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            if depth:
                raise SourceError('unterminated Rust block comment')
            blank(start, i)
        else:
            raw = re.match(r'(?:br|cr|r)(#{0,255})"', source[i:])
            if raw and (i == 0 or not (source[i - 1].isalnum() or source[i - 1] == '_')):
                end_marker = '"' + raw.group(1)
                end = source.find(end_marker, i + raw.end())
                if end < 0:
                    raise SourceError('unterminated Rust raw string')
                end += len(end_marker)
                blank(i, end)
                i = end
                continue
            if source[i] == '"':
                start = i
                i += 1
                while i < size:
                    if source[i] == '\\':
                        i += 2
                    elif source[i] == '"':
                        i += 1
                        break
                    else:
                        i += 1
                else:
                    raise SourceError('unterminated Rust string')
                blank(start, min(i, size))
            elif source[i] == "'":
                # Character literals have a closing quote; lifetimes do not.
                char = re.match(r"'(?:\\(?:u\{[0-9a-fA-F_]+\}|x[0-9a-fA-F]{2}|.)|[^'\\\n])'", source[i:])
                if char:
                    end = i + char.end()
                    blank(i, end)
                    i = end
                else:
                    i += 1
            else:
                i += 1
    return ''.join(chars)


def strip_comments(source: str) -> str:
    """Remove Rust user comments while preserving string literals, line numbers,
    and internal Carina markers."""
    if '//' not in source and '/*' not in source:
        return source
    out: List[str] = []
    i, size = 0, len(source)
    while i < size:
        if source.startswith('//', i):
            end = source.find('\n', i)
            end = size if end < 0 else end
            comment = source[i:end]
            if comment.startswith('// _carina_output:'):
                out.append(comment)
            i = end
        elif source.startswith('/*', i):
            start, depth = i, 1
            i += 2
            while i < size and depth:
                if source.startswith('/*', i):
                    depth += 1
                    i += 2
                elif source.startswith('*/', i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            comment = source[start:i]
            if comment.startswith('/* carina-ps3-'):
                out.append(comment)
            else:
                newlines = comment.count('\n')
                out.append('\n' * newlines if newlines else ' ')
        else:
            raw = re.match(r'(?:br|cr|r)(#{0,255})"', source[i:])
            if raw and (i == 0 or not (source[i - 1].isalnum() or source[i - 1] == '_')):
                end_marker = '"' + raw.group(1)
                end = source.find(end_marker, i + raw.end())
                if end < 0:
                    out.append(source[i:])
                    break
                end += len(end_marker)
                out.append(source[i:end])
                i = end
                continue
            if source[i] == '"':
                start = i
                i += 1
                while i < size:
                    if source[i] == '\\':
                        i += 2
                    elif source[i] == '"':
                        i += 1
                        break
                    else:
                        i += 1
                out.append(source[start:min(i, size)])
            elif source[i] == "'":
                char = re.match(r"'(?:\\(?:u\{[0-9a-fA-F_]+\}|x[0-9a-fA-F]{2}|.)|[^'\\\n])'", source[i:])
                if char:
                    end = i + char.end()
                    out.append(source[i:end])
                    i = end
                else:
                    out.append("'")
                    i += 1
            else:
                out.append(source[i])
                i += 1
    return ''.join(out)


def _closing(text: str, start: int, opening: str, closing: str) -> int:
    depth = 0
    for pos in range(start, len(text)):
        if text[pos] == opening:
            depth += 1
        elif text[pos] == closing:
            depth -= 1
            if depth == 0:
                return pos
    raise SourceError('unbalanced Rust ' + opening + closing + ' delimiters')


def function_declaration_start(code: str, start_offset: int) -> int:
    """Locate a function item's prefix, including attributes and modifiers.

    A preceding function on the same line is a separate item. Parentheses in
    attributes, visibility and ABI declarations never become item boundaries.
    """
    clean = mask_source(code)
    if not re.match(r'fn\s+(?:r#)?[A-Za-z_]\w*\b', clean[start_offset:]):
        raise SourceError('function offset does not point to a declaration')
    boundary = 0
    stack = []
    pairs = {'(': ')', '[': ']', '{': '}'}
    for pos, char in enumerate(clean[:start_offset]):
        if char in pairs:
            stack.append((pairs[char], boundary))
            if char == '{':
                boundary = pos + 1
        elif char in ')]}':
            if not stack or stack[-1][0] != char:
                raise SourceError('unbalanced Rust delimiters before function declaration')
            _closing_char, outer_boundary = stack.pop()
            boundary = pos + 1 if char == '}' else outer_boundary
        elif char == ';' and (not stack or stack[-1][0] == '}'):
            boundary = pos + 1
    if re.search(r'#\s*!\s*\[', clean[boundary:start_offset]):
        raise SourceError('cannot place a function attribute before crate or module inner attributes')
    return boundary


def inspect_source(code: str) -> Dict[str, Any]:
    if not isinstance(code, str):
        raise SourceError('Rust source must be a string')
    clean = mask_source(code)
    # Macro definitions can contain function templates, which are not concrete
    # source functions and must never become annotation targets.
    ignored = []
    for macro in re.finditer(r'\bmacro_rules\s*!\s*(?:r#)?[A-Za-z_]\w*\s*([({\[])', clean):
        start = macro.end() - 1
        end = _closing(clean, start, clean[start], {'{': '}', '(': ')', '[': ']'}[clean[start]])
        ignored.append((macro.start(), end + 1))
    functions: List[Dict[str, Any]] = []
    for match in re.finditer(r'\bfn\s+((?:r#)?[A-Za-z_]\w*)\b', clean):
        if any(start <= match.start() < end for start, end in ignored):
            continue
        cursor = match.end()
        paren = clean.find('(', cursor)
        if paren < 0:
            raise SourceError('function has no parameter list: ' + match.group(1))
        # Do not mistake an Fn-bound's parameter list for the declaration's.
        angle = 0
        while cursor < len(clean):
            char = clean[cursor]
            if char == '<':
                angle += 1
            elif char == '>' and angle and clean[cursor - 1:cursor + 1] != '->':
                angle -= 1
            elif char == '(' and angle == 0:
                paren = cursor
                break
            elif char in ';{' and angle == 0:
                raise SourceError('cannot locate function parameters: ' + match.group(1))
            cursor += 1
        end_params = _closing(clean, paren, '(', ')')
        cursor = end_params + 1
        nested = []
        body_start = None
        while cursor < len(clean):
            char = clean[cursor]
            if char in '([':
                nested.append(char)
            elif char in ')]':
                if not nested or {'(': ')', '[': ']'}[nested.pop()] != char:
                    raise SourceError('unbalanced function signature: ' + match.group(1))
            elif not nested and char == ';':
                break  # Trait/extern function declaration, no body to verify.
            elif not nested and char == '{':
                body_start = cursor
                break
            cursor += 1
        if body_start is None:
            continue
        end_offset = _closing(clean, body_start, '{', '}') + 1
        tail = clean[end_params + 1:body_start]
        arrow = re.search(r'->', tail)
        return_type = ''
        return_start = return_end = None
        if arrow:
            return_start = end_params + 1 + arrow.end()
            while clean[return_start].isspace():
                return_start += 1
            where = re.search(r'\bwhere\b', clean[return_start:body_start])
            return_end = return_start + where.start() if where else body_start
            while return_end > return_start and clean[return_end - 1].isspace():
                return_end -= 1
            return_type = code[return_start:return_end]
        functions.append({
            'name': match.group(1),
            'signature': code[match.start():body_start].strip(),
            'body_start': body_start,
            'start_offset': match.start(),
            'end_offset': end_offset,
            'return_type': return_type,
            'return_start': return_start,
            'return_end': return_end,
            'start_line': code.count('\n', 0, match.start()) + 1,
            'end_line': code.count('\n', 0, end_offset) + 1,
        })
    return {'functions': functions, 'source_bytes': len(code.encode('utf-8')), 'has_main': any(fn['name'] == 'main' for fn in functions)}


def _type_items(text: str, separator: str = ',') -> List[str]:
    """Split type/parameter lists without splitting nested Rust types."""
    items, stack, start = [], [], 0
    pairs = {'(': ')', '[': ']', '<': '>'}
    for index, char in enumerate(text):
        if char in pairs:
            stack.append(pairs[char])
        elif char in ')]>':
            if not stack or stack.pop() != char:
                raise SourceError('unbalanced Rust interface type')
        elif char == separator and not stack:
            items.append(text[start:index].strip())
            start = index + 1
    if stack:
        raise SourceError('unbalanced Rust interface type')
    items.append(text[start:].strip())
    return items


def _independent_type(text: str) -> bool:
    """Recognize types whose names survive extraction without shared items."""
    text = text.strip()
    primitive = r'(?:bool|char|str|u(?:8|16|32|64|128|size)|i(?:8|16|32|64|128|size)|f(?:32|64))'
    if re.fullmatch(primitive + r'|String', text):
        return True
    reference = re.match(r"&\s*(?:'[A-Za-z_]\w*\s+)?(?:mut\s+)?", text)
    if reference:
        return _independent_type(text[reference.end():])
    if text.startswith('[') and _closing(text, 0, '[', ']') == len(text) - 1:
        parts = _type_items(text[1:-1], ';')
        return (_independent_type(parts[0]) and
                (len(parts) == 1 or len(parts) == 2 and
                 re.fullmatch(r'[0-9][0-9_]*(?:usize)?', parts[1]) is not None))
    if text.startswith('(') and _closing(text, 0, '(', ')') == len(text) - 1:
        parts = _type_items(text[1:-1])
        if not parts[-1]:
            parts.pop()
        return all(_independent_type(part) for part in parts)
    generic = re.fullmatch(r'(Option|Result|Vec|Box)\s*<(.*)>', text, re.S)
    if generic:
        parts = _type_items(generic.group(2))
        if not parts[-1]:
            parts.pop()
        return (len(parts) == (2 if generic.group(1) == 'Result' else 1)
                and all(_independent_type(part) for part in parts))
    return False


def _independent_interface(signature: str, name: str) -> bool:
    declaration = re.match(r'fn\s+' + re.escape(name) + r'\s*\(', signature)
    if declaration is None:
        return False
    end = _closing(signature, declaration.end() - 1, '(', ')')
    tail = signature[end + 1:].strip()
    if tail and (not tail.startswith('->') or not _independent_type(tail[2:])):
        return False
    parameters = _type_items(signature[declaration.end():end])
    if not parameters[-1]:
        parameters.pop()
    for parameter in parameters:
        binding = re.fullmatch(r'(?:mut\s+)?(?:r#)?[A-Za-z_]\w*\s*:\s*(.+)', parameter, re.S)
        if binding is None or not _independent_type(binding.group(1)):
            return False
    return True


def extract_function_source(code: str, name: str) -> str:
    """Copy one independent top-level function verbatim.

    This first function-scoped path does not reconstruct shared Rust context.
    Imports, type/global declarations, crate attributes and macros therefore
    receive an explicit diagnostic instead of silently changing name resolution.
    """
    inventory = inspect_source(code)
    matches = [fn for fn in inventory['functions'] if fn['name'] == name]
    if len(matches) != 1:
        raise SourceError('函数级提取要求函数名唯一且存在：' + str(name))
    target = matches[0]
    clean = mask_source(code)
    body = clean[target['body_start']:target['end_offset']]
    prints = bool(re.search(r'\b(?:print|println)\s*!', body))
    stack = []
    boundary = 0
    item_start = None
    top = list(clean)
    pairs = {'(': ')', '[': ']', '{': '}'}
    for pos, char in enumerate(clean):
        if pos == target['start_offset']:
            if stack:
                raise SourceError('当前函数级提取只支持顶层函数，不支持嵌套函数、impl 或 module 中的函数：' + name)
            item_start = boundary
        if stack:
            top[pos] = ' '
        if char in pairs:
            stack.append(pairs[char])
        elif char in ')]}':
            if not stack or stack.pop() != char:
                raise SourceError('unbalanced Rust delimiters during function extraction')
            if not stack and char == '}':
                boundary = pos + 1
        elif char == ';' and not stack:
            boundary = pos + 1
    if stack or item_start is None:
        raise SourceError('cannot locate a complete top-level Rust function: ' + name)
    context = ''.join(top)
    shared_context = re.search(r'#\s*!\s*\[|\b(?:use|type|struct|enum|trait|impl|mod)\b|'
                 r'\b(?:const|static)\s+(?:mut\s+)?(?:r#)?[A-Za-z_]\w*\s*:|'
                 r'\bextern\s+crate\b|\bmacro_rules\s*!|\b[A-Za-z_]\w*\s*!\s*[({\[]', context)
    if shared_context:
        standard_imports_only = False
        if prints:
            from .rust_syntax import parse_rust
            parsed = parse_rust(code)
            standard_imports_only = all(
                item['kind'] == 'function' or
                item['kind'] == 'use' and re.match(r'\s*use\s+(?:::)?std\s*::', item['source'])
                and not re.search(r'\bas\b|#', item['source'])
                for item in parsed['items'])
            standard_imports_only = (standard_imports_only and
                                     not re.search(r'\bmacro_rules\s*!|#\s*!\s*\[', clean))
        if not standard_imports_only:
            raise SourceError('当前函数级提取支持独立函数；此源码含共享导入、类型、全局声明、crate 属性或宏上下文，尚未支持保留这些依赖')
    if re.search(r'#\s*!?\s*\[\s*(?:cfg|cfg_attr)\b', clean):
        raise SourceError('当前函数级提取尚不支持条件编译属性，无法独立保留其配置语义')
    signature = clean[target['start_offset']:target['body_start']].strip()
    if not _independent_interface(signature, name):
        raise SourceError('当前函数级提取仅支持由内置类型和标准前导类型组成的独立函数接口：' + name)
    macros = re.findall(r'\b([A-Za-z_]\w*)\s*!\s*[({\[]', body)
    if re.search(r'\b(?:fn|cfg)\b', body) or any(name not in {'print', 'println'} for name in macros):
        raise SourceError('当前函数级提取尚不支持函数内部的嵌套函数或宏上下文：' + name)
    for fn in inventory['functions']:
        if fn is not target and re.search(r'(?<![\w#])' + re.escape(fn['name']) + r'\b', body):
            raise SourceError('当前函数依赖另一源码函数，尚未支持提取依赖闭包：' + fn['name'])
    return code[item_start:target['end_offset']]
