"""Present the fixed output model once, without changing verification input.

Legacy inline modules are recognized byte for byte. Their line breaks remain in
the model's source view so verifier diagnostics and registered proof sites still
refer to the original lines. Only the repeated integer conversion implementations
are summarized; the mathematical definitions themselves remain available.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, Optional, Tuple

from .inventory import SourceError, mask_source


SUPPORT = Path(__file__).with_name('output_trace_support.rs')
CONTEXT_RESOURCES = (Path(__file__), SUPPORT)
_INTEGER_IMPLEMENTATION = re.compile(
    r'impl Integer for (i8|i16|i32|i64|i128|isize|u8|u16|u32|u64|u128|usize) \{\n'
    r'    open spec fn to_int\(self\) -> int \{ self as int \}\n\}\n'
)
_EXTERNAL_MODULE = re.compile(
    r'#\s*\[\s*path\s*=\s*"_carina_output\.rs"\s*\]\s*'
    r'mod\s+_carina_output\s*;'
)
_MODULE = re.compile(r'\bmod\s+_carina_output\b')
_LOG_LOCATION = re.compile(r'^\s*(?:-->|:::)\s+[^\n]+:(\d+):\d+\s*$', re.M)


def _support_parts(text: str) -> Optional[Tuple[str, str, str]]:
    """Return exact legacy text and model content for the owned support layout."""
    legacy = re.fullmatch(
        r'(?P<prefix>.*?)mod _carina_output \{\nuse vstd::prelude::\*;\n'
        r'(?P<body>.*)\n\}\s*', text, re.S)
    external = re.fullmatch(
        r'(?P<prefix>.*?)use vstd::prelude::\*;\s*\nverus!\s*\{\n'
        r'(?P<body>.*)\n\}\s*', text, re.S)
    match = legacy or external
    if match is None or mask_source(match['prefix']).strip():
        return None
    body = match['body']
    old = (text if legacy else match['prefix'] +
           'mod _carina_output {\nuse vstd::prelude::*;\n\n' + body + '\n}\n')
    kinds = [item.group(1) for item in _INTEGER_IMPLEMENTATION.finditer(body)]
    if not kinds or len(kinds) != len(set(kinds)):
        return None
    compact = _INTEGER_IMPLEMENTATION.sub('', body)
    conversions = ('// _carina_output_trace updates in task.source model program stdout and are fixed.\n'
                   '// Integer implementations: ' + ', '.join(kinds) + '.\n'
                   '// For each listed integer type, to_int(self) equals self as int.\n')
    # Keep trait and every mathematical definition verbatim. Blank-line runs
    # left by removing the repetitive implementations carry no information.
    compact = re.sub(r'\n{3,}', '\n\n', compact).strip()
    model = ('mod _carina_output {\nuse vstd::prelude::*;\n' + conversions +
             compact + '\n}\n')
    return old, model, text


def output_repair_context(source: str, log: str) -> Dict[str, str]:
    """Project only known fixed library text; preserve all unknown source."""
    try:
        clean = mask_source(source)
    except SourceError:
        return {'source': source}
    declarations = list(_MODULE.finditer(clean))
    if len(declarations) != 1:
        return {'source': source}
    support = SUPPORT.read_text(encoding='utf-8')
    parts = _support_parts(support)
    if parts is None:
        return {'source': source}
    legacy, model, full = parts
    for reference in _EXTERNAL_MODULE.finditer(source):
        if clean[reference.start():reference.start() + 1] != '#':
            continue
        return {'source': source, 'output_model': (
            '// _carina_output.rs\n' + full if '_carina_output.rs' in log else model)}
    if source.count(legacy) != 1:
        return {'source': source}
    start = source.index(legacy)
    end = start + len(legacy)
    if not start <= declarations[0].start() < end:
        return {'source': source}
    first_line = source.count('\n', 0, start) + 1
    last_line = first_line + legacy.count('\n')
    if any(first_line <= int(location.group(1)) < last_line
           for location in _LOG_LOCATION.finditer(log)):
        return {'source': source}
    replacement = ('// _carina_output: definitions in output_model.' +
                   '\n' * legacy.count('\n'))
    return {'source': source[:start] + replacement + source[end:], 'output_model': model}
