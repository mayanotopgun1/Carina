"""Remove unreachable mathematical functions from generated Verus modules.

References are deliberately matched by identifier, rather than attempting full
Rust name resolution: ambiguous names keep extra definitions. Only direct
``spec fn`` items (bodies or semicolon declarations) in ``_carina_spec_*``
modules are removable. Everything else
(including all execution and proof code) is a root. Opaque macro expansion and
global proof directives make pruning unavailable instead of guessing.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Tuple

from .inventory import SourceError, mask_source
from .spec_sync import _body, _close, _parameter_end


_IDENT = re.compile(r'(?:r#)?[A-Za-z_]\w*')
_MODULE = re.compile(r'\bmod\s+(_carina_spec_[A-Za-z_]\w*)\s*\{')
_FUNCTION = re.compile(r'fn\s+((?:r#)?[A-Za-z_]\w*)\b')
_SPEC_PREFIX = re.compile(r'\bspec(?:\s*\(\s*checked\s*\))?\s*$')
# These macros have no hidden references to generated mathematical functions.
_KNOWN_MACROS = {
    'verus', 'seq', 'set', 'map', 'multiset', 'vec', 'assert', 'assert_eq',
    'assert_ne', 'debug_assert', 'debug_assert_eq', 'debug_assert_ne', 'panic',
    'unreachable', 'unimplemented', 'todo', 'print', 'println', 'eprint',
    'eprintln', 'format', 'format_args', 'write', 'writeln', 'matches',
    'stringify', 'concat', 'env', 'option_env', 'file', 'line', 'column',
    'module_path', 'cfg',
}


def _tokens(text: str):
    return {match.group()[2:] if match.group().startswith('r#') else match.group()
            for match in _IDENT.finditer(text)}


def _validate_delimiters(clean: str) -> None:
    position = 0
    while position < len(clean):
        if clean[position] in '([{':
            position = _close(clean, position) + 1
        elif clean[position] in ')]}':
            raise SourceError('数学定义清理发现多余的结束分隔符')
        else:
            position += 1


def _candidates(clean: str):
    definitions = []
    modules = list(_MODULE.finditer(clean))
    namespaces = [match.group(1) for match in modules]
    if len(namespaces) != len(set(namespaces)):
        raise SourceError('数学定义清理需要唯一的生成模块名称')
    module_bounds = [(match.end() - 1, _close(clean, match.end() - 1)) for match in modules]
    if any(start < other < end for start, end in module_bounds
           for other, _other_end in module_bounds):
        raise SourceError('数学定义清理保留嵌套的生成模块')
    for module in modules:
        namespace = module.group(1)
        opening = module.end() - 1
        closing = _close(clean, opening)
        position = item_start = opening + 1
        names = set()
        while position < closing:
            inner_attribute = re.match(r'#\s*!\s*\[', clean[position:])
            if inner_attribute:
                # This applies to the module, rather than the next function.
                position = _close(clean, position + inner_attribute.end() - 1) + 1
                item_start = position
                continue
            function = _FUNCTION.match(clean, position)
            if function and (position == 0 or not re.match(r'[\w#]', clean[position - 1])):
                name = function.group(1)
                params = _parameter_end(clean, function.end(), name)
                _body_start, end = _body(clean, params + 1, name, allow_declaration=True)
                if end >= closing:
                    raise SourceError('数学定义清理无法确定函数边界：' + name)
                prefix = clean[item_start:position]
                if _SPEC_PREFIX.search(prefix):
                    identifier = name[2:] if name.startswith('r#') else name
                    if identifier in names:
                        raise SourceError('数学定义清理发现重复定义：' + namespace + '::' + name)
                    names.add(identifier)
                    definitions.append({
                        'name': identifier,
                        'qualified': namespace + '::' + name,
                        'start': item_start,
                        'end': end + 1,
                    })
                position = item_start = end + 1
            elif clean[position] in '([{':
                # Attributes and visibility are part of the following item;
                # nested modules, types and macro bodies remain untouched roots.
                char = clean[position]
                position = _close(clean, position) + 1
                if char == '{':
                    item_start = position
            elif clean[position] == ';':
                position += 1
                item_start = position
            else:
                position += 1
    # Nested generated modules would otherwise produce overlapping candidates.
    definitions.sort(key=lambda item: item['start'])
    for left, right in zip(definitions, definitions[1:]):
        if left['end'] > right['start']:
            raise SourceError('数学定义清理发现重叠的生成定义')
    return definitions


def prune_specifications(source: str) -> Tuple[str, Dict[str, Any]]:
    """Return unchanged source or remove unreachable managed ``spec fn`` items.

    Contracts, execution/proof bodies, assertions, loop invariants, reveals and
    non-function declarations supply the roots. Definitions reachable from those
    roots survive; a disconnected self-recursive or mutually recursive component
    does not. Comments and literals supply no references. Metadata mappings are
    intentionally outside this source-level graph.

    All edits are whole-definition source slices. Unsupported/ambiguous input
    returns ``unavailable`` and the original bytes represented by ``source``.
    """
    info: Dict[str, Any] = {'status': 'unchanged', 'removed': [], 'retained': []}
    if not isinstance(source, str):
        raise TypeError('数学定义清理需要 Rust 源码文本')
    try:
        clean = mask_source(source)
        _validate_delimiters(clean)
        if not _MODULE.search(clean):
            return source, info
        if re.search(r'\bmacro_rules\s*!|\b(?:broadcast|global)\b', clean):
            raise SourceError('含宏定义或全局证明指令，保留全部数学定义')
        if re.search(r'\bpub(?:\s*\([^)]*\))?\s+(?:use\b[^;]*|mod\s+)'
                     r'\b_carina_spec_\w+\b', clean):
            raise SourceError('含生成模块的公开导出，保留全部数学定义')
        for macro in re.finditer(r'\b([A-Za-z_]\w*)\s*!\s*[({\[]', clean):
            if macro.group(1) not in _KNOWN_MACROS:
                raise SourceError('无法展开宏 ' + macro.group(1) + '，保留全部数学定义')
        # A procedural attribute can introduce references not present in the
        # text. Built-in lint/cfg attributes and Verus attributes are explicit.
        for attribute in re.finditer(r'#\s*!?\s*\[', clean):
            opening = attribute.end() - 1
            ending = _close(clean, opening)
            text = clean[opening + 1:ending].lstrip()
            if re.match(r'verifier\s*::\s*(?:when_used_as_spec|export_as_global_forall|'
                        r'broadcast_forall)\b', text):
                raise SourceError('含隐式规约关联或全局证明属性，保留全部数学定义')
            if not re.match(r'(?:verifier\s*::|(?:allow|warn|deny|forbid|expect|'
                            r'inline|cold|must_use|deprecated|doc|trigger|auto|'
                            r'all_triggers|no_auto_trigger)\b)', text):
                raise SourceError('含无法展开的属性，保留全部数学定义')
        definitions = _candidates(clean)
        info['retained'] = [item['qualified'] for item in definitions]
        if not definitions:
            return source, info
        names = {item['name'] for item in definitions}
        root_parts = []
        previous = 0
        graph = {}
        for index, item in enumerate(definitions):
            root_parts.append(clean[previous:item['start']])
            graph[index] = _tokens(clean[item['start']:item['end']]) & names
            previous = item['end']
        root_parts.append(clean[previous:])
        live_names = _tokens(' '.join(root_parts)) & names
        live = set()
        pending = [index for index, item in enumerate(definitions) if item['name'] in live_names]
        while pending:
            index = pending.pop()
            if index in live:
                continue
            live.add(index)
            references = graph[index]
            pending.extend(other for other, item in enumerate(definitions)
                           if other not in live and item['name'] in references)
        removed = [item for index, item in enumerate(definitions) if index not in live]
        if not removed:
            return source, info
        result = source
        for item in reversed(removed):
            result = result[:item['start']] + result[item['end']:]
        info.update(status='pruned', removed=[item['qualified'] for item in removed],
                    retained=[item['qualified'] for index, item in enumerate(definitions) if index in live])
        return result, info
    except (SourceError, ValueError) as exc:
        info.update(status='unavailable', reason=str(exc), removed=[])
        return source, info
