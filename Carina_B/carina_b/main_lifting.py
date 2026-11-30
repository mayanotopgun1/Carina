"""Deterministic extraction of core computation from `fn main()` after stdin parsing.

When a Rust submission reads input in `main()` and then performs computation/output
directly in `main()`, Verus cannot verify the stdin/parsing prefix and `fn main()`
has no parameters for a contract. This module deterministically splits `main()` at
the end of its input-reading prefix into:

    fn _carina_core(params...) { <core statements> }
    fn main() { <stdin/parsing prefix> _carina_core(args...); }

Original `.debug/program.rs` is never altered; Agent6 still executes the untouched
submission.
"""
from __future__ import annotations

import hashlib
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Collection, Dict, List, Optional, Set, Tuple

from .inventory import SourceError, inspect_source, mask_source
from .process import run_process
from .rust_syntax import parse_rust

CORE_FUNCTION = '_carina_core'
_PAIRS = {'(': ')', '[': ']', '{': '}'}
_IO_PATTERNS = re.compile(
    r'\b(?:stdin|BufRead|read_line|read_to_string|read_to_end|'
    r'split_whitespace|split_ascii_whitespace|lines|StdinLock|Scanner)\b'
    r'|\.split\s*\(|\.parse\s*(?:::<[^>]+>)?\s*\('
    r'|\binput\s*!'
)


@dataclass(frozen=True)
class MainCorePlan:
    active: bool
    source: str
    core_function: str
    params: List[Dict[str, str]]
    manifest: Dict[str, Any]


def _close(clean: str, start: int) -> int:
    stack = []
    for offset in range(start, len(clean)):
        ch = clean[offset]
        if ch in _PAIRS:
            stack.append(_PAIRS[ch])
        elif ch in ')]}':
            if not stack or stack.pop() != ch:
                raise SourceError('main_lifting: unbalanced delimiter')
            if not stack:
                return offset
    raise SourceError('main_lifting: incomplete delimiter')


def _skip(clean: str, offset: int) -> int:
    while offset < len(clean) and clean[offset].isspace():
        offset += 1
    return offset


def _split_top_level_statements(source: str, clean: str, body_start: int, body_end: int) -> List[Tuple[int, int]]:
    """Split top-level statements inside a `{ ... }` block into `(start, end)` spans."""
    spans: List[Tuple[int, int]] = []
    pos = _skip(clean, body_start + 1)
    while pos < body_end:
        if clean[pos] == ';':
            pos = _skip(clean, pos + 1)
            continue
        stmt_start = pos
        cursor = pos
        stmt_end = body_end
        while cursor < body_end:
            ch = clean[cursor]
            if ch.isspace():
                cursor += 1
                continue
            if ch in '([':
                cursor = _close(clean, cursor) + 1
                continue
            if ch == ';':
                stmt_end = cursor + 1
                break
            if ch == '{':
                sub_end = _close(clean, cursor)
                prefix = clean[stmt_start:cursor].strip()
                is_block = (
                    not prefix
                    or bool(re.match(r'^(?:if|else|while|for|loop|match|unsafe)\b', prefix))
                )
                following = _skip(clean, sub_end + 1)
                if is_block and following < body_end and re.match(r'else\b', clean[following:]):
                    cursor = following
                    continue
                if is_block and following < body_end and clean[following] == ';':
                    stmt_end = following + 1
                    break
                if is_block and (
                    following >= body_end
                    or clean[following] not in '.?[(+-*/%&|^<>=!,'
                ):
                    stmt_end = sub_end + 1
                    break
                cursor = following
                continue
            cursor += 1
        spans.append((stmt_start, stmt_end))
        pos = _skip(clean, stmt_end)
    return spans


def _split_top_level_commas(text: str) -> List[str]:
    parts: List[str] = []
    depth = 0
    start = 0
    for idx, ch in enumerate(text):
        if ch in '([{<':
            depth += 1
        elif ch in ')]}>':
            depth = max(0, depth - 1)
        elif ch == ',' and depth == 0:
            parts.append(text[start:idx].strip())
            start = idx + 1
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_let_bindings(stmt_text: str, helper_returns: Dict[str, str]) -> List[Tuple[str, Optional[str], bool]]:
    """Return `(var_name, type_str_or_None, is_mut)` for bindings introduced by a `let` statement."""
    m = re.match(r'^\s*let\s+(.*?)\s*=\s*(.*);\s*$', stmt_text, re.S)
    if not m:
        return []
    lhs, rhs = m.group(1).strip(), m.group(2).strip()
    # Case 1: `let mut x: Type = ...` or `let x: Type = ...`
    typed_single = re.fullmatch(r'(mut\s+)?([A-Za-z_]\w*)\s*:\s*(.+)', lhs, re.S)
    if typed_single:
        return [(typed_single.group(2), typed_single.group(3).strip(), bool(typed_single.group(1)))]
    # Case 2: `let (a, b): (T1, T2) = ...`
    typed_tuple = re.fullmatch(r'\(([^()]+)\)\s*:\s*\(([^()]+)\)', lhs, re.S)
    if typed_tuple:
        names = _split_top_level_commas(typed_tuple.group(1))
        types = _split_top_level_commas(typed_tuple.group(2))
        if len(names) == len(types):
            out = []
            for raw_name, ty in zip(names, types):
                is_mut = raw_name.startswith('mut ')
                name = raw_name[4:].strip() if is_mut else raw_name.strip()
                if re.fullmatch(r'[A-Za-z_]\w*', name):
                    out.append((name, ty, is_mut))
            return out
    # Case 3: `let (a, b) = helper(...)` where helper has a known tuple return type
    plain_tuple = re.fullmatch(r'\(([^()]+)\)', lhs)
    if plain_tuple:
        call = re.match(r'^([A-Za-z_]\w*)\s*\(', rhs)
        if call and call.group(1) in helper_returns:
            ret_ty = helper_returns[call.group(1)].strip()
            if ret_ty.startswith('(') and ret_ty.endswith(')'):
                names = _split_top_level_commas(plain_tuple.group(1))
                types = _split_top_level_commas(ret_ty[1:-1])
                if len(names) == len(types):
                    out = []
                    for raw_name, ty in zip(names, types):
                        is_mut = raw_name.startswith('mut ')
                        name = raw_name[4:].strip() if is_mut else raw_name.strip()
                        if re.fullmatch(r'[A-Za-z_]\w*', name):
                            out.append((name, ty, is_mut))
                    return out
    # Case 4: `let [mut] x = ...parse::<Type>()...` or `read::<Type>()` or `helper(...)`
    plain_single = re.fullmatch(r'(mut\s+)?([A-Za-z_]\w*)', lhs)
    if plain_single:
        is_mut = bool(plain_single.group(1))
        name = plain_single.group(2)
        turbo = re.search(r'(?:parse|read|next)\s*::<\s*([^<>]+?)\s*>', rhs)
        if turbo:
            return [(name, turbo.group(1).strip(), is_mut)]
        call = re.match(r'^([A-Za-z_]\w*)\s*\(', rhs)
        if call and call.group(1) in helper_returns:
            return [(name, helper_returns[call.group(1)].strip(), is_mut)]
        return [(name, None, is_mut)]
    return []


def _native_compile_check(source: str) -> bool:
    compiler = shutil.which('rustc')
    if compiler is None:
        return True
    with tempfile.TemporaryDirectory(prefix='carina_main_core_') as tmp:
        root = Path(tmp)
        path = root / 'check.rs'
        path.write_text(source, encoding='utf-8')
        result = run_process(
            [compiler, '--emit=metadata', '--edition', '2021', str(path), '-o', str(root / 'check.rmeta')],
            cwd=root, timeout=20, memory_mb=4096, output_limit=32768,
        )
        return result['status'] == 'ok'


def _prints_helper_result(statement: str, helpers: Collection[str], parameters: Set[str]) -> bool:
    """Recognize a default-format print of an existing helper on parsed inputs."""
    if not helpers or not re.match(r'^\s*(?:std::)?println?\s*!', mask_source(statement)):
        return False
    try:
        function = parse_rust('fn main() {\n' + statement + '\n}')['functions'][0]
    except SourceError:
        return False
    prints = function['prints']
    if len(prints) != 1:
        return False
    printed = prints[0]
    if (printed.get('error') or printed['context'] != 'statement'
            or printed.get('format') not in {'{}', '{0}'} or len(printed['args']) != 1):
        return False
    argument = printed['args'][0]
    if argument['kind'] != 'call' or argument['name'] is not None:
        return False
    call = next((call for call in function['calls']
                 if (call['start'], call['end']) == (argument['start'], argument['end'])), None)
    if call is None or call['callee'] not in helpers:
        return False
    for value in call['args']:
        # Constant indexing forwards an element of an already parsed input list.
        binding = re.fullmatch(r'([A-Za-z_]\w*)(?:\s*\[\s*[0-9]+\s*\])?', mask_source(value['source']).strip())
        if binding is None or binding[1] not in parameters:
            return False
    return True


def extract_main_core(source: str) -> MainCorePlan:
    """Deterministically extract core logic after stdin parsing in `fn main()`."""
    inactive = MainCorePlan(False, source, '', [], {'active': False})
    if not isinstance(source, str) or not source.strip():
        return inactive
    if CORE_FUNCTION in source or 'proconio' in source or 'extern crate' in source:
        return inactive
    try:
        clean = mask_source(source)
        info = inspect_source(source)
    except SourceError:
        return inactive

    mains = [fn for fn in info['functions'] if fn['name'] == 'main']
    if len(mains) != 1:
        return inactive
    main_fn = mains[0]

    # Identify helper functions that read stdin and collect their return types.
    io_helpers = set()
    helper_returns: Dict[str, str] = {}
    for fn in info['functions']:
        if fn['name'] == 'main':
            continue
        body_text = clean[fn['start_offset']:fn['end_offset']]
        if _IO_PATTERNS.search(body_text):
            io_helpers.add(fn['name'])
        ret = (fn.get('return_type') or '').strip()
        if ret and ret != '()':
            helper_returns[fn['name']] = ret

    body_open = clean.find('{', main_fn['start_offset'])
    if body_open < 0 or body_open >= main_fn['end_offset']:
        return inactive
    body_close = main_fn['end_offset'] - 1
    if clean[body_close] != '}':
        return inactive

    try:
        spans = _split_top_level_statements(source, clean, body_open, body_close)
    except SourceError:
        return inactive
    if len(spans) < 2:
        return inactive

    io_helper_re = (
        re.compile(r'\b(?:' + '|'.join(re.escape(h) for h in sorted(io_helpers)) + r')\s*\(')
        if io_helpers else None
    )

    io_vars = set()
    bindings_by_stmt: List[List[Tuple[str, Optional[str], bool]]] = []
    last_io = -1

    for idx, (s_start, s_end) in enumerate(spans):
        raw_stmt = source[s_start:s_end]
        clean_stmt = clean[s_start:s_end]
        binds = _parse_let_bindings(raw_stmt, helper_returns)
        bindings_by_stmt.append(binds)
        is_io = bool(_IO_PATTERNS.search(clean_stmt))
        if not is_io and io_helper_re and io_helper_re.search(clean_stmt):
            is_io = True
        if not is_io and io_vars:
            if any(re.search(r'\b' + re.escape(v) + r'\b', clean_stmt) for v in io_vars):
                is_io = True
        # `let mut buf = String::new();` right before `read_line(&mut buf)`
        if not is_io and re.search(r'\bString::new\s*\(', clean_stmt):
            for var_name, _ty, _mut in binds:
                if any(re.search(r'\b' + re.escape(var_name) + r'\b', clean[a:b])
                       and _IO_PATTERNS.search(clean[a:b]) for a, b in spans[idx + 1:]):
                    is_io = True
                    io_vars.add(var_name)
                    break
        if is_io:
            last_io = idx
            # Track buffer/iterator variables that should stay inside main's I/O prefix.
            for var_name, ty, _mut in binds:
                if ty is None or any(tok in ty for tok in ('String', 'Stdin', 'Buf', 'Split', 'Lines', 'Iter')):
                    io_vars.add(var_name)

    if last_io < 0 or last_io >= len(spans) - 1:
        return inactive

    core_start = spans[last_io + 1][0]
    core_end = spans[-1][1]
    core_clean = clean[core_start:core_end]
    core_raw = source[core_start:core_end]

    # Reject if core still touches I/O or any I/O-only buffer/iterator variable.
    if _IO_PATTERNS.search(core_clean):
        return inactive
    if io_helper_re and io_helper_re.search(core_clean):
        return inactive
    if any(re.search(r'\b' + re.escape(v) + r'\b', core_clean) for v in io_vars):
        return inactive

    # Collect typed variables from the I/O prefix that are referenced in the core.
    prefix_vars: Dict[str, Tuple[Optional[str], bool]] = {}
    prefix_order: List[str] = []
    for binds in bindings_by_stmt[:last_io + 1]:
        for var_name, ty, is_mut in binds:
            if var_name not in prefix_vars:
                prefix_order.append(var_name)
            prefix_vars[var_name] = (ty, is_mut)

    params: List[Dict[str, str]] = []
    for var_name in prefix_order:
        if not re.search(r'\b' + re.escape(var_name) + r'\b', core_clean):
            continue
        ty, is_mut = prefix_vars[var_name]
        if not ty:
            return inactive
        params.append({'name': var_name, 'type': ty, 'mut': is_mut})

    if not params:
        return inactive
    core_stmt_count = len(spans) - (last_io + 1)
    if core_stmt_count == 1 and _prints_helper_result(core_raw, helper_returns, {p['name'] for p in params}):
        return inactive

    param_sig = ', '.join(p['name'] + ': ' + p['type'] for p in params)
    mut_rebinds = ''.join(f'    let mut {p["name"]} = {p["name"]};\n' for p in params if p['mut'])
    call_args = ', '.join(p['name'] for p in params)

    core_fn_src = (
        f'fn {CORE_FUNCTION}({param_sig}) {{\n'
        f'{mut_rebinds}'
        f'    {core_raw}\n'
        f'}}\n\n'
    )
    io_prefix_raw = source[body_open + 1:spans[last_io][1]]
    new_main_src = (
        source[main_fn['start_offset']:body_open + 1]
        + io_prefix_raw
        + f'\n    {CORE_FUNCTION}({call_args});\n'
        + '}'
    )
    refactored = (
        source[:main_fn['start_offset']]
        + core_fn_src
        + new_main_src
        + source[main_fn['end_offset']:]
    )

    if not _native_compile_check(refactored):
        return inactive

    manifest = {
        'active': True,
        'core_function': CORE_FUNCTION,
        'params': [{'name': p['name'], 'type': p['type']} for p in params],
        'original_sha256': hashlib.sha256(source.encode('utf-8')).hexdigest(),
        'refactored_sha256': hashlib.sha256(refactored.encode('utf-8')).hexdigest(),
        'core_start_line': source.count('\n', 0, core_start) + 1,
        'core_end_line': source.count('\n', 0, core_end) + 1,
    }
    return MainCorePlan(True, refactored, CORE_FUNCTION, params, manifest)
