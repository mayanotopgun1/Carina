"""Retain a Rust file while explicitly excluding its entry point from proof."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Dict, List

from .inventory import SourceError, inspect_source, mask_source
from .rust_syntax import parse_rust


@dataclass(frozen=True)
class NonMainScope:
    proof_source: str
    main_source: str
    functions: List[Dict[str, str]]
    manifest: Dict[str, Any]
    crate_attributes: str = ''


def _crate_lint_attributes(clean: str):
    """Locate unconditional root lint settings without changing item offsets."""
    ranges = []
    previous_end = 0
    pairs = {'(': ')', '[': ']', '{': '}'}
    for attribute in re.finditer(r'#\s*!\s*\[', clean):
        if clean[previous_end:attribute.start()].strip():
            raise SourceError('non-main function scope only relocates leading crate lint attributes')
        stack = []
        end = None
        for position in range(attribute.end() - 1, len(clean)):
            character = clean[position]
            if character in pairs:
                stack.append(pairs[character])
            elif character in ')]}':
                if not stack or stack.pop() != character:
                    raise SourceError('unbalanced crate attribute in non-main function scope')
                if not stack:
                    end = position + 1
                    break
        if end is None:
            raise SourceError('unbalanced crate attribute in non-main function scope')
        text = clean[attribute.start():end]
        lint = re.fullmatch(r'#\s*!\s*\[\s*(allow|warn|deny|forbid)\s*\(.*\)\s*\]', text, re.S)
        if lint is None:
            raise SourceError('non-main function scope supports unconditional crate lint attributes '
                              '(allow/warn/deny/forbid); other crate attributes remain unsupported')
        ranges.append({'name': lint.group(1), 'start': attribute.start(), 'end': end})
        previous_end = end
    return ranges


def validate_non_main_verification(source: str) -> None:
    """Ensure an edited verification unit still excludes its entry point.

    Verus syntax is not ordinary Rust, so this check uses the offset-preserving
    inventory and balanced macro spans instead of reparsing the submitted unit
    with syn. The original unit remains untouched.
    """
    mains = [item for item in inspect_source(source)['functions']
             if (item['name'][2:] if item['name'].startswith('r#') else item['name']) == 'main']
    if not mains:
        return
    clean = mask_source(source)
    pairs = {'(': ')', '[': ']', '{': '}'}
    for macro in re.finditer(r'\bverus\s*!\s*([({\[])', clean):
        opening = macro.end() - 1
        stack = []
        closing = None
        for position in range(opening, len(clean)):
            character = clean[position]
            if character in pairs:
                stack.append(pairs[character])
            elif character in ')]}':
                if not stack or stack.pop() != character:
                    raise SourceError('unbalanced Verus macro while checking the non-main proof scope')
                if not stack:
                    closing = position + 1
                    break
        if closing is None:
            raise SourceError('unbalanced Verus macro while checking the non-main proof scope')
        if any(opening < main['start_offset'] < closing for main in mains):
            raise SourceError('main is inside verus! but this run excludes main from proof; '
                              'rerun agent2 to generate the non-main verification file')


def separate_main(source: str) -> NonMainScope:
    """Move the entry point and root lint settings outside the proof boundary.

    All remaining source bytes, including imports, types and other functions,
    retain their positions. The removed item becomes whitespace in the source
    used for annotation generation; its exact text is restored outside verus!.
    """
    clean = mask_source(source)
    if re.search(r'#\s*!?\s*\[\s*(?:cfg|cfg_attr|test|bench)\b', clean):
        raise SourceError('non-main function scope does not support conditional compilation')
    attributes = _crate_lint_attributes(clean)
    parsed = parse_rust(source)
    if any(item['kind'] in {'module', 'impl', 'trait'} for item in parsed['items']):
        raise SourceError('non-main function scope currently supports top-level functions; '
                          'module, impl and trait function scopes require explicit handling')
    functions = parsed['functions']
    mains = [item for item in functions
             if (item['name'][2:] if item['name'].startswith('r#') else item['name']) == 'main']
    if len(mains) > 1:
        raise SourceError('non-main function scope requires at most one top-level main')
    selected = [item for item in functions if item not in mains]
    if not selected:
        raise SourceError('source has no non-main functions to verify')
    names = [item['name'] for item in selected]
    if len(names) != len(set(names)):
        raise SourceError('non-main function scope requires distinct function names')
    proof_source, main_source = source, ''
    crate_attributes = ''.join(source[item['start']:item['end']] + '\n' for item in attributes)
    for item in reversed(attributes):
        start, end = item['start'], item['end']
        blank = ''.join(character if character in '\r\n' else ' ' for character in source[start:end])
        proof_source = proof_source[:start] + blank + proof_source[end:]
    excluded = []
    if mains:
        main = mains[0]
        start, end = main['start'], main['end']
        main_source = source[start:end]
        blank = ''.join(character if character in '\r\n' else ' ' for character in main_source)
        proof_source = proof_source[:start] + blank + proof_source[end:]
        excluded.append({'name': main['name'], 'start': start, 'end': end,
                         'start_line': source.count('\n', 0, start) + 1,
                         'end_line': source.count('\n', 0, end) + 1,
                         'reason': 'program entry point retained outside the proof boundary'})
    return NonMainScope(proof_source, main_source,
                        [{'name': item['name'], 'signature': item['signature']} for item in selected],
                        {'mode': 'non_main_functions', 'parser': 'syn',
                         'original_sha256': hashlib.sha256(source.encode('utf-8')).hexdigest(),
                         'verified_functions': names, 'excluded_functions': excluded,
                         'whole_program_requirement_proved': False,
                         'crate_attributes': attributes},
                        crate_attributes=crate_attributes)
