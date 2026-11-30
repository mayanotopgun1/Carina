"""Portable, checked companion module for deterministic stdout trace lifting."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .inventory import mask_source


SUPPORT = Path(__file__).with_name('output_trace_support.rs')
OUTPUT_MODULE_FILENAME = '_carina_output.rs'
OUTPUT_MODULE_DECLARATION = '#[path = "_carina_output.rs"]\nmod _carina_output;\n'
_REFERENCE = re.compile(r'#\[path = "_carina_output\.rs"\]\nmod _carina_output;\n?')


class OutputSupportError(OSError):
    """A fixed verification dependency is unavailable or differs from its model."""


def split_output_support_reference(source: str) -> Tuple[str, bool]:
    """Remove only the generated, active declaration, preserving all other text."""
    clean = mask_source(source)
    matches = [match for match in _REFERENCE.finditer(source)
               if clean[match.start():match.end()].find('mod _carina_output;') >= 0]
    if len(matches) > 1:
        raise OutputSupportError('duplicate fixed stdout support module declarations')
    if not matches:
        return source, False
    match = matches[0]
    return source[:match.start()] + source[match.end():], True


def materialize_output_support(path: Path, source: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Copy the fixed library beside a unit; never overwrite an existing variant.

    Historical units with an inline module need no companion and are left alone.
    The generated two-line declaration is the opt-in, rather than a same-named
    ordinary Rust module or a mention inside comments or strings.
    """
    path = Path(path)
    source = path.read_text(encoding='utf-8') if source is None else source
    _body, referenced = split_output_support_reference(source)
    if not referenced:
        return None
    expected = SUPPORT.read_bytes()
    destination = path.parent / OUTPUT_MODULE_FILENAME
    if destination.is_symlink():
        raise OutputSupportError('fixed stdout support must be a regular file: ' + str(destination))
    try:
        with destination.open('xb') as stream:
            stream.write(expected)
    except FileExistsError:
        if not destination.is_file() or destination.read_bytes() != expected:
            raise OutputSupportError('fixed stdout support differs from the project model; '
                                     'existing file preserved: ' + str(destination)) from None
    return {'module': '_carina_output', 'path': str(destination.resolve()),
            'sha256': hashlib.sha256(expected).hexdigest()}
