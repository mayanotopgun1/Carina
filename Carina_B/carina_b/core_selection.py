"""Choose an explicitly scoped, independently extractable Rust core.

This is source selection, not a judgment about implementation correctness.
Names and interfaces can identify a candidate; the existing extractor decides
whether its surrounding Rust context can be preserved by the current tool.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Optional

from .inventory import SourceError, extract_function_source, inspect_source, mask_source


_PREFERRED_NAMES = ('solve', 'solution', 'compute', 'calculate')
_INPUT_OPERATIONS = re.compile(
    r'\bstdin\s*\(|\b(?:std|core)\s*::\s*io\s*::\s*stdin\b|'
    r'\b(?:read_line|read_to_string|read_to_end|read_exact|read_until)\s*\(|'
    r'\.\s*(?:read|fill_buf|read_until|read_line|read_to_string|read_to_end|read_exact)\s*\('
)


def _name(function: Dict[str, Any]) -> str:
    name = function['name']
    return name[2:] if name.startswith('r#') else name


def _top_level_functions(code: str) -> list:
    """Exclude methods and nested declarations before comparing candidates."""
    functions = inspect_source(code)['functions']
    offsets = {item['start_offset']: item for item in functions}
    clean = mask_source(code)
    selected, depth = [], 0
    for offset, char in enumerate(clean):
        if offset in offsets and depth == 0:
            selected.append(offsets[offset])
        if char == '{':
            depth += 1
        elif char == '}':
            depth -= 1
    return selected


def _has_parameters(function: Dict[str, Any]) -> bool:
    # Generic and dependent interfaces are still candidates by name; they are
    # rejected by extract_function_source rather than replaced with a helper.
    signature = function['signature']
    declaration = re.match(r'fn\s+(?:r#)?[A-Za-z_]\w*\s*\(', signature)
    if declaration is None:
        return '<' in signature.split('(', 1)[0]
    start = declaration.end()
    return start < len(signature) and not signature[start:].lstrip().startswith(')')


def _extract_candidate(code: str, candidate: Dict[str, Any], reason: str) -> dict:
    name = candidate['name']
    try:
        extracted = extract_function_source(code, name)
    except SourceError as exc:
        return {'function': None, 'reason': f'候选核心函数 {name} 无法独立提取：{exc}'}
    if _INPUT_OPERATIONS.search(mask_source(extracted)):
        return {'function': None,
                'reason': f'候选核心函数 {name} 仍包含输入读取，当前核心函数验证不覆盖输入解析'}
    return {'function': name, 'reason': reason}


def select_core_function(code: str, function: Optional[str] = None) -> dict:
    """Return a function name or a concrete reason why no core was selected.

    Explicit names win. Automatic selection prefers a conventional computation
    entry point, then a unique parameterized non-main function. Failure to
    extract a preferred entry never silently substitutes one of its helpers.
    """
    try:
        functions = _top_level_functions(code)
    except SourceError as exc:
        return {'function': None, 'reason': '无法分析 Rust 函数结构：' + str(exc)}
    if function is not None:
        if not isinstance(function, str) or not function.strip():
            return {'function': None, 'reason': '--function 需要非空函数名'}
        wanted = function[2:] if function.startswith('r#') else function
        matches = [item for item in functions if _name(item) == wanted]
        if len(matches) != 1:
            return {'function': None,
                    'reason': f'指定核心函数必须是唯一的顶层函数：{function}（找到 {len(matches)} 个）'}
        return _extract_candidate(code, matches[0], '按 --function 显式选择核心函数')

    for preferred in _PREFERRED_NAMES:
        matches = [item for item in functions if _name(item) == preferred]
        if not matches:
            continue
        if len(matches) != 1:
            return {'function': None, 'reason': f'优先核心函数名 {preferred} 存在多个定义，无法唯一选择'}
        if not _has_parameters(matches[0]):
            return {'function': None,
                    'reason': f'优先核心函数 {preferred} 没有显式输入参数，未自动改选其他辅助函数'}
        return _extract_candidate(code, matches[0], f'按常用计算入口名 {preferred} 选择核心函数')

    candidates = [item for item in functions if _name(item) != 'main' and _has_parameters(item)]
    if len(candidates) > 1:
        names = '、'.join(item['name'] for item in candidates)
        return {'function': None,
                'reason': f'存在多个带参数的候选函数，无法唯一确定核心：{names}；可用 --function 指定'}
    if len(candidates) == 1:
        return _extract_candidate(code, candidates[0], '选择唯一带参数的非 main 顶层函数')
    if len(functions) == 1 and _name(functions[0]) == 'main':
        return _extract_candidate(code, functions[0], '源码只有一个可独立提取且不读取输入的 main')
    return {'function': None, 'reason': '未找到可唯一确定的带参数核心函数或独立 main'}
