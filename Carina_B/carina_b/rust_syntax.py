"""Parse ordinary Rust through pinned syn, with exact original-source ranges."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any, Dict

from .inventory import SourceError


HELPER_ROOT = Path(__file__).resolve().parent / 'rust_ast'
TARGET_ROOT = Path(__file__).resolve().parents[1] / '.tools/rust_ast_target'
_BUILD_LOCK = threading.Lock()


def _helper() -> Path:
    """Build the pinned parser offline only when its checked-in source changes."""
    resources = [HELPER_ROOT / 'Cargo.toml', HELPER_ROOT / 'Cargo.lock',
                 HELPER_ROOT / 'src/main.rs']
    signature = hashlib.sha256(b''.join(path.read_bytes() for path in resources)).hexdigest()
    binary = TARGET_ROOT / 'release/carina-rust-ast'
    marker = TARGET_ROOT / 'source.sha256'
    with _BUILD_LOCK:
        if binary.is_file() and marker.is_file() and marker.read_text() == signature:
            return binary
        cargo = shutil.which('cargo')
        if cargo is None:
            raise SourceError('Rust AST parser requires cargo to build its pinned local helper')
        TARGET_ROOT.mkdir(parents=True, exist_ok=True)
        command = [cargo, 'build', '--offline', '--locked', '--release',
                   '--manifest-path', str(HELPER_ROOT / 'Cargo.toml'),
                   '--target-dir', str(TARGET_ROOT)]
        try:
            result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    universal_newlines=True, timeout=180)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SourceError('Rust AST parser build failed: ' + str(exc)) from None
        if result.returncode != 0 or not binary.is_file():
            raise SourceError('Rust AST parser offline build failed: ' + result.stderr[-3000:])
        marker.write_text(signature)
    return binary


def _character_ranges(value: Any, offsets: Dict[int, int]) -> Any:
    if isinstance(value, list):
        return [_character_ranges(item, offsets) for item in value]
    if not isinstance(value, dict):
        return value
    result = {key: _character_ranges(item, offsets) for key, item in value.items()}
    for key in ('start', 'end', 'body_start', 'body_end'):
        if key in result:
            offset = result[key]
            if type(offset) is not int or offset not in offsets:
                raise SourceError('Rust AST parser returned a range outside UTF-8 boundaries')
            result['byte_' + key] = offset
            result[key] = offsets[offset]
    return result


def parse_rust(source: str) -> Dict[str, Any]:
    """Return a syn inventory; all public offsets index Python Unicode strings.

    byte_start/byte_end (and byte_body_start/byte_body_end) retain the underlying
    UTF-8 ranges for review. Parsing never expands or executes source macros.
    """
    if not isinstance(source, str):
        raise SourceError('Rust AST parser input must be text')
    try:
        process = subprocess.run([str(_helper())], input=source, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SourceError('Rust AST parser failed: ' + str(exc)) from None
    try:
        result = json.loads(process.stdout)
    except (json.JSONDecodeError, TypeError):
        raise SourceError('Rust AST parser returned no valid inventory: ' + process.stderr[-1000:]) from None
    if process.returncode != 0 or 'error' in result:
        raise SourceError('Rust AST parse error: ' + str(result.get('error') or process.stderr))
    if result.get('offset_unit') != 'utf8_bytes':
        raise SourceError('Rust AST parser returned an unsupported offset format')
    offsets, byte = {0: 0}, 0
    for index, character in enumerate(source, 1):
        byte += len(character.encode('utf-8'))
        offsets[byte] = index
    result = _character_ranges(result, offsets)
    result['offset_unit'] = 'unicode_codepoints'
    return result
