"""Verify that direct annotated function bodies preserve all executable Rust code.

Instead of forcing the LLM to fill rigid local annotation slots and policing
Verus proof syntax with regexes, this module enforces only the real soundness
invariants:
  1. No unchecked trust escapes (`assume`, `admit`, `external_body`, `unsafe`, ...).
  2. Every `_carina_output_trace` instrumentation block is preserved verbatim.
  3. After erasing pure Verus ghost proof constructs (loop proof clauses,
     `proof { ... }`, `assert ...`, `reveal...`, `broadcast use`, `let ghost`,
     `calc!`), the remaining executable token stream matches the original
     function body token-for-token.
"""
from __future__ import annotations

import re
from typing import Dict, List, Mapping, Sequence, Tuple

from .inventory import SourceError, mask_source, strip_comments
from .proof_annotations import _close, _function_body, _skip
from .verifier import _reject_trusted

_LOOP_CLAUSE_KW = re.compile(
    r'(?:invariant(?:_except_break|_ensures)?|decreases|ensures)\b'
)
_TRACE_MUTATION = re.compile(
    r'\b_carina_output_trace\s*(?:=(?!=)|[+\-*/%&|^]=)'
    r'|&\s*mut\s+_carina_output_trace\b'
)
_ASSERT_NEXT = re.compile(r'(?:\(|forall\b|by\b)')
_REVEAL_KW = re.compile(r'reveal(?:_strlit|_with_fuel)?\b')
_IDENT = re.compile(r'(?:r#)?[A-Za-z_]\w*')
_NUMBER = re.compile(
    r'[0-9][0-9_]*(?:\.(?!\.)[0-9][0-9_]*)?(?:[eE][+-]?[0-9_]+)?'
    r'(?:[iu](?:8|16|32|64|128|size)|f(?:32|64))?'
)
_RUST_TOKEN = re.compile(
    r'b?r(#*)"[\s\S]*?"\1'          # raw string / byte raw string
    r'|b?"(?:\\.|[^"\\])*"'         # normal / byte string
    r"|b?'(?:\\.|[^'\\])'"          # char / byte literal
    r'|(?<![A-Za-z0-9_])[0-9][0-9_]*(?:\.(?!\.)[0-9][0-9_]*)?(?:[eE][+-]?[0-9_]+)?'
    r'(?:[iu](?:8|16|32|64|128|size)|f(?:32|64))?'
    r'|(?:r#)?[A-Za-z_]\w*'         # identifier / keyword
    r'|\.\.=|\.\.|::|->|=>|==>|<==|<==>|&&|\|\||==|!=|<=|>=|<<=|>>=|<<|>>|[+\-*/%&|^]='
    r'|[^\s]'                       # single punctuation
)
_CLAUSE_CONTINUATION_OP = re.compile(
    r'==>|<==|<==>|&&|\|\||==|!=|<=|>=|[+\-*/%&|^<>]'
)
_HEAD_OP = re.compile(
    r'\.\.=|\.\.|::|->|=>|&&|\|\||==|!=|<=|>=|<<|>>|[.+*/%&|^<>=!,-]'
)


def _opaque_macro_ranges(clean: str) -> List[Tuple[int, int]]:
    ranges: List[Tuple[int, int]] = []
    for match in re.finditer(
        r'\b(?:macro_rules\s*!\s*\w+|[A-Za-z_]\w*\s*!)\s*([({\[])', clean
    ):
        if not re.match(r'verus\s*!', clean[match.start():]):
            ranges.append((match.start(), _close(clean, match.end() - 1) + 1))
    return ranges


def _inside(pos: int, ranges: Sequence[Tuple[int, int]]) -> bool:
    return any(start <= pos < end for start, end in ranges)


def find_function_body_span(source: str, name: str) -> Tuple[int, int]:
    """Return inclusive `(open_brace, close_brace)` offsets of `fn name`'s body."""
    clean = mask_source(source)
    opaque = _opaque_macro_ranges(clean)
    matches = [
        match
        for match in re.finditer(
            r'\bfn\s+' + re.escape(name) + r'\s*(?:<[^;{}]*>)?\s*\(', clean
        )
        if not _inside(match.start(), opaque)
    ]
    if len(matches) != 1:
        raise SourceError(f'无法唯一定位目标函数定义：{name}')
    return _function_body(clean, matches[0].start(), name)


def extract_function_bodies(source: str, functions: Sequence[str]) -> Dict[str, str]:
    """Extract each target function's `{ ... }` body text from Verus source."""
    bodies: Dict[str, str] = {}
    for name in functions:
        start, end = find_function_body_span(source, name)
        bodies[name] = source[start:end + 1]
    return bodies


def _has_clause_body_ahead(clean: str, pos: int, limit: int) -> bool:
    """Return True if a `{` appears before any top-level `;` or `}` from `pos`."""
    cur = pos
    while cur < limit:
        ch = clean[cur]
        if ch in '([':
            cur = _close(clean, cur) + 1
            continue
        if ch == '{':
            return True
        if ch in ';}':
            return False
        cur += 1
    return False


def _scan_loop_clauses_end(clean: str, clause_start: int, limit: int) -> int:
    """Scan from the first Verus loop clause keyword to the loop body `{`."""
    pos = clause_start
    while pos < limit:
        ch = clean[pos]
        if ch in '([':
            pos = _close(clean, pos) + 1
            continue
        if ch == '{':
            end = _close(clean, pos)
            if end >= limit:
                raise SourceError('循环体括号超出函数体边界')
            following = _skip(clean, end + 1)
            tail = clean[following:limit]
            if (
                tail.startswith(',')
                or (_LOOP_CLAUSE_KW.match(tail) and _has_clause_body_ahead(clean, following, limit))
                or re.match(r'else\b', tail)
                or tail[:1] in {'.', '?', '[', '('}
                or _CLAUSE_CONTINUATION_OP.match(tail)
            ):
                pos = end + 1
                continue
            return pos
        if ch in ';}':
            raise SourceError('循环子句后未找到循环体 `{`')
        pos += 1
    raise SourceError('循环子句后未找到循环体 `{`')


def _scan_loop_head(clean: str, kind: str, after_kw: int, limit: int) -> Tuple[int, int, int]:
    """Locate `(clause_start_or_-1, loop_body_open, loop_body_close)` for a loop."""
    pos = _skip(clean, after_kw)
    if kind == 'loop':
        if _LOOP_CLAUSE_KW.match(clean, pos):
            body_open = _scan_loop_clauses_end(clean, pos, limit)
            return pos, body_open, _close(clean, body_open)
        if clean[pos:pos + 1] != '{':
            raise SourceError('无法定位 `loop` 循环体 `{`')
        return -1, pos, _close(clean, pos)

    if kind == 'for':
        # Advance past pattern and `in` keyword.
        while pos < limit:
            pos = _skip(clean, pos)
            if pos >= limit:
                break
            ch = clean[pos]
            if ch in '([{':
                pos = _close(clean, pos) + 1
                continue
            ident = _IDENT.match(clean, pos)
            if ident:
                pos = ident.end()
                if ident.group() == 'in':
                    break
                continue
            pos += 1

    prev_allows_clause = False
    while pos < limit:
        pos = _skip(clean, pos)
        if pos >= limit:
            break
        ch = clean[pos]
        if ch in '([':
            pos = _close(clean, pos) + 1
            prev_allows_clause = True
            continue
        if ch == '{':
            end = _close(clean, pos)
            if end >= limit:
                raise SourceError('循环体括号超出函数体边界')
            following = _skip(clean, end + 1)
            tail = clean[following:limit]
            if not prev_allows_clause and (
                tail[:1] in {'.', '?', '[', '('}
                or re.match(r'else\b', tail)
                or _CLAUSE_CONTINUATION_OP.match(tail)
                or _LOOP_CLAUSE_KW.match(tail)
                or tail.startswith('{')
            ):
                pos = end + 1
                prev_allows_clause = True
                continue
            if not prev_allows_clause:
                # Braced expression as the entire condition/iterator followed directly by loop body `{`
                if tail.startswith('{'):
                    pos = end + 1
                    prev_allows_clause = True
                    continue
            return -1, pos, end
        if prev_allows_clause and _LOOP_CLAUSE_KW.match(clean, pos):
            body_open = _scan_loop_clauses_end(clean, pos, limit)
            return pos, body_open, _close(clean, body_open)
        num = _NUMBER.match(clean, pos)
        if num:
            pos = num.end()
            prev_allows_clause = True
            continue
        ident = _IDENT.match(clean, pos)
        if ident:
            word = ident.group()
            pos = ident.end()
            prev_allows_clause = word not in {
                'as', 'in', 'if', 'else', 'match', 'let', 'mut', 'ref',
                'move', 'return', 'break', 'continue', 'unsafe', 'async', 'const',
            }
            continue
        op = _HEAD_OP.match(clean, pos)
        if op:
            pos = op.end()
            prev_allows_clause = False
            continue
        if ch == '?':
            pos += 1
            prev_allows_clause = True
            continue
        if ch in ';}':
            raise SourceError('无法定位循环体 `{`')
        pos += 1
    raise SourceError('无法定位循环体 `{`')


def _scan_assert_end(clean: str, start: int, limit: int) -> int:
    """Scan any Verus ghost `assert` statement (including `forall` and `by`)."""
    pos = _skip(clean, start + len('assert'))
    seen_by = False
    while pos < limit:
        ch = clean[pos]
        if ch in '([':
            pos = _close(clean, pos) + 1
            continue
        if ch == ';':
            return pos + 1
        if ch == '{':
            end = _close(clean, pos) + 1
            if seen_by:
                after = _skip(clean, end)
                return after + 1 if clean[after:after + 1] == ';' else end
            pos = end
            continue
        ident = _IDENT.match(clean, pos)
        if ident:
            if ident.group() == 'by':
                seen_by = True
            pos = ident.end()
            continue
        pos += 1
    raise SourceError('未闭合的 `assert` 证明语句')


def _scan_semi_statement_end(clean: str, start: int, limit: int) -> int:
    """Scan a semicolon-terminated statement (`let ghost ...;`, `broadcast use ...;`)."""
    pos = start
    while pos < limit:
        ch = clean[pos]
        if ch in '([{':
            pos = _close(clean, pos) + 1
            continue
        if ch == ';':
            return pos + 1
        pos += 1
    raise SourceError('幽灵证明语句缺少结尾分号 `;`')


def _collect_proof_block_ghost_spans(
    clean: str,
    proof_start: int,
    brace_open: int,
    brace_close: int,
    stmt_end: int,
    spans: List[Tuple[int, int]],
) -> None:
    """Erase pure proof code inside `proof { ... }`, preserving `_carina_output_trace` updates."""
    block_text = clean[brace_open + 1:brace_close]
    if not _TRACE_MUTATION.search(block_text):
        spans.append((proof_start, stmt_end))
        return
    # Split top-level statements inside `proof { ... }` and preserve only
    # statements that mutate `_carina_output_trace`.
    pos = _skip(clean, brace_open + 1)
    while pos < brace_close:
        if clean[pos].isspace():
            pos += 1
            continue
        if clean[pos] == ';':
            spans.append((pos, pos + 1))
            pos += 1
            continue
        seg_start = pos
        while pos < brace_close:
            ch = clean[pos]
            if ch in '([{':
                pos = _close(clean, pos) + 1
                continue
            if ch == ';':
                pos += 1
                break
            pos += 1
        seg_end = pos
        if not _TRACE_MUTATION.search(clean[seg_start:seg_end]):
            spans.append((seg_start, seg_end))


def _declares_output_trace(stmt_clean: str) -> bool:
    """Return True if a `let ghost ...` statement declares `_carina_output_trace`."""
    # Inspect the binding pattern before top-level `:` or `=`.
    pos = 0
    while pos < len(stmt_clean):
        ch = stmt_clean[pos]
        if ch in '([{':
            pos = _close(stmt_clean, pos) + 1
            continue
        if ch == '=' or (ch == ':' and stmt_clean[pos:pos + 2] != '::' and stmt_clean[pos - 1:pos + 1] != '::'):
            break
        pos += 1
    return bool(re.search(r'\b_carina_output_trace\b', stmt_clean[:pos]))


def _collect_ghost_spans(
    body: str, clean: str, block_open: int, block_close: int, spans: List[Tuple[int, int]]
) -> None:
    """Recursively collect byte ranges of Verus ghost proof constructs inside `{ ... }`."""
    pos = _skip(clean, block_open + 1)
    at_stmt_start = True
    while pos < block_close:
        ch = clean[pos]
        if ch.isspace():
            pos += 1
            continue
        if ch == ';':
            pos += 1
            at_stmt_start = True
            continue
        if ch in '([':
            pos = _close(clean, pos) + 1
            at_stmt_start = False
            continue
        if ch == '{':
            sub_end = _close(clean, pos)
            _collect_ghost_spans(body, clean, pos, sub_end, spans)
            pos = sub_end + 1
            at_stmt_start = True
            continue

        ident = _IDENT.match(clean, pos)
        if ident:
            word = ident.group()
            after_word = _skip(clean, ident.end())

            # 1. Loop headers (can appear as statements or expressions).
            if word in {'for', 'while', 'loop'}:
                if word == 'for' and clean[after_word:after_word + 1] == '<':
                    pos = ident.end()
                    at_stmt_start = False
                    continue
                clause_start, loop_open, loop_close = _scan_loop_head(
                    clean, word, ident.end(), block_close
                )
                if clause_start >= 0:
                    spans.append((clause_start, loop_open))
                _collect_ghost_spans(body, clean, loop_open, loop_close, spans)
                pos = loop_close + 1
                at_stmt_start = True
                continue

            # 2. Statement-level ghost constructs.
            if at_stmt_start:
                # 2a. `proof { ... }` (preserve only `_carina_output_trace` mutations!)
                if word == 'proof' and clean[after_word:after_word + 1] == '{':
                    brace_close = _close(clean, after_word)
                    end = brace_close + 1
                    after_end = _skip(clean, end)
                    stmt_end = after_end + 1 if clean[after_end:after_end + 1] == ';' else end
                    _collect_proof_block_ghost_spans(clean, pos, after_word, brace_close, stmt_end, spans)
                    pos = stmt_end
                    at_stmt_start = True
                    continue

                # 2b. Verus ghost `assert ...;` / `assert forall ... by { ... }`
                if word == 'assert' and _ASSERT_NEXT.match(clean, after_word):
                    stmt_end = _scan_assert_end(clean, pos, block_close)
                    spans.append((pos, stmt_end))
                    pos = stmt_end
                    at_stmt_start = True
                    continue

                # 2c. `reveal(...)`, `reveal_strlit(...)`, `reveal_with_fuel(...)`
                if _REVEAL_KW.fullmatch(word):
                    check = after_word
                    if clean[check:check + 1] == '!':
                        check = _skip(clean, check + 1)
                    if clean[check:check + 1] == '(':
                        call_end = _close(clean, check) + 1
                        semi = _skip(clean, call_end)
                        if clean[semi:semi + 1] == ';':
                            spans.append((pos, semi + 1))
                            pos = semi + 1
                            at_stmt_start = True
                            continue

                # 2d. `broadcast use ...;`
                if word == 'broadcast' and re.match(r'use\b', clean[after_word:]):
                    stmt_end = _scan_semi_statement_end(clean, pos, block_close)
                    spans.append((pos, stmt_end))
                    pos = stmt_end
                    at_stmt_start = True
                    continue

                # 2e. `let ghost ...;` / `let tracked ...;` (preserve `_carina_output_trace` declaration)
                if word == 'let' and re.match(r'(?:mut\s+)?(?:ghost|tracked)(?:\s+mut)?\b', clean[after_word:]):
                    stmt_end = _scan_semi_statement_end(clean, pos, block_close)
                    if not _declares_output_trace(clean[pos:stmt_end]):
                        spans.append((pos, stmt_end))
                    pos = stmt_end
                    at_stmt_start = True
                    continue

                # 2f. Verus pure-proof macros: `calc! { ... }`, `assert_seqs_equal!(...);`, etc.
                if word in {'calc', 'assert_seqs_equal', 'assert_sets_equal',
                            'assert_maps_equal', 'assert_by_contradiction'} and clean[after_word:after_word + 1] == '!':
                    opener = _skip(clean, after_word + 1)
                    if clean[opener:opener + 1] in '({[':
                        end = _close(clean, opener) + 1
                        after_end = _skip(clean, end)
                        stmt_end = after_end + 1 if clean[after_end:after_end + 1] == ';' else end
                        spans.append((pos, stmt_end))
                        pos = stmt_end
                        at_stmt_start = True
                        continue

            pos = ident.end()
            # Keep `at_stmt_start` true after `else` or `=>`? Wait: after `=>` a
            # match arm body starts; handled when scanning `=>` below.
            at_stmt_start = False
            continue

        if clean[pos:pos + 2] == '=>':
            pos += 2
            at_stmt_start = True
            continue
        # Label like `'outer:` before a loop leaves statement start valid.
        if ch == ':' and clean[pos:pos + 2] != '::':
            pos += 1
            continue

        pos += 1
        at_stmt_start = False


def erase_ghost_proofs(body: str) -> str:
    """Remove all pure Verus ghost proof constructs from a `{ ... }` function body."""
    trimmed = body.strip()
    if not trimmed.startswith('{') or not trimmed.endswith('}'):
        raise SourceError('body 必须是完整的 `{ ... }` 函数体块，不能包含函数签名或合约')
    clean = mask_source(trimmed)
    if _close(clean, 0) != len(trimmed) - 1:
        raise SourceError('body 括号未配平或包含函数体外的额外代码')
    spans: List[Tuple[int, int]] = []
    _collect_ghost_spans(trimmed, clean, 0, len(trimmed) - 1, spans)
    if not spans:
        return trimmed
    chars = list(trimmed)
    for start, end in spans:
        for idx in range(start, end):
            if chars[idx] not in '\r\n':
                chars[idx] = ' '
    return ''.join(chars)


def exec_tokens(source_fragment: str) -> List[str]:
    """Tokenize executable Rust code, ignoring all comments/whitespace while preserving literals."""
    no_comments = strip_comments(source_fragment)
    # `strip_comments` intentionally preserves internal tool marker comments;
    # ignore them when comparing executable token streams.
    no_comments = re.sub(r'/\*\s*carina-ps3-[^*]*\*/', ' ', no_comments)
    no_comments = re.sub(r'//\s*_carina_output:[^\n]*', ' ', no_comments)
    return [m.group(0) for m in _RUST_TOKEN.finditer(no_comments)]


def verify_function_body(original_body: str, candidate_body: str, fn_name: str) -> None:
    """Enforce soundness redlines and exact executable token preservation."""
    if not isinstance(candidate_body, str) or not candidate_body.strip():
        raise SourceError(f'函数 {fn_name} 的 body 不能为空')
    trimmed = candidate_body.strip()
    if not trimmed.startswith('{') or not trimmed.endswith('}'):
        raise SourceError(
            f'函数 {fn_name} 的 body 必须是完整的 `{{ ... }}` 函数体块（不要包含函数签名或 requires/ensures）'
        )
    # Redline 1: Reject unchecked trust escapes (assume, admit, external_body, etc.).
    _reject_trusted(trimmed)
    # Redline 2: Reject newly introduced `unsafe` blocks/keywords.
    orig_unsafe = len(re.findall(r'\bunsafe\b', mask_source(original_body)))
    cand_unsafe = len(re.findall(r'\bunsafe\b', mask_source(trimmed)))
    if cand_unsafe > orig_unsafe:
        raise SourceError(f'函数 {fn_name} 的 body 不允许新增 `unsafe` 代码')

    # Redline 3: Ghost-erasure token equivalence (also preserves `_carina_output_trace`).
    orig_tokens = exec_tokens(erase_ghost_proofs(original_body))
    cand_tokens = exec_tokens(erase_ghost_proofs(trimmed))
    if orig_tokens != cand_tokens:
        diff_idx = 0
        limit = min(len(orig_tokens), len(cand_tokens))
        while diff_idx < limit and orig_tokens[diff_idx] == cand_tokens[diff_idx]:
            diff_idx += 1
        expected_ctx = ' '.join(orig_tokens[max(0, diff_idx - 2):diff_idx + 4]) or '<EOF>'
        actual_ctx = ' '.join(cand_tokens[max(0, diff_idx - 2):diff_idx + 4]) or '<EOF>'
        raise SourceError(
            f'函数 {fn_name} 的 body 改动了原程序可执行代码或输出追踪桩（禁止修改任何非证明代码）：'
            f'位置 #{diff_idx} 附近期望 `{expected_ctx}`，实际 `{actual_ctx}`'
        )


def replace_and_verify_bodies(
    base_source: str,
    body_patches: Mapping[str, str],
    functions: Sequence[str],
) -> str:
    """Verify and splice annotated function bodies into `base_source`."""
    if not body_patches:
        return base_source
    allowed = set(functions)
    replacements: List[Tuple[int, int, str]] = []
    for fn_name, candidate_body in body_patches.items():
        if fn_name not in allowed:
            raise SourceError(f'body 补丁包含非目标函数：{fn_name}')
        start, end = find_function_body_span(base_source, fn_name)
        original_body = base_source[start:end + 1]
        verify_function_body(original_body, candidate_body, fn_name)
        replacements.append((start, end + 1, candidate_body.strip()))
    rewritten = base_source
    for start, end, replacement in sorted(replacements, reverse=True):
        rewritten = rewritten[:start] + replacement + rewritten[end:]
    # Sanity check: all target function spans remain cleanly parseable.
    for fn_name in body_patches:
        find_function_body_span(rewritten, fn_name)
    return rewritten
