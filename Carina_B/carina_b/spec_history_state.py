"""Keep the last known file set so editor changes can be archived on verify."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from .spec_history import backup_specification
from .storage import read_json, write_json


def current_specification_files(out: Path, spec_path: Optional[Path] = None):
    directory = out / 'agent2'
    if spec_path is None:
        spec_path = directory / 'spec_round2.json'
        if not spec_path.is_file():
            spec_path = directory / 'spec.json'
    paths = (directory / 'verification.rs', directory / 'spec_round1.json', spec_path)
    return tuple(path.read_bytes() if path.is_file() else None for path in paths)


def remember_specification_files(out: Path, spec_path: Optional[Path] = None) -> None:
    values = current_specification_files(out, spec_path)
    state = {name: value.decode('utf-8') if value is not None else None
             for name, value in zip(('verification', 'spec_round1', 'spec_round2'), values)}
    path = out / '.debug/spec_history.json'
    if not path.is_file() or read_json(path) != state:
        write_json(path, state)


def backup_changed_verification(out: Path, source: bytes, spec_path: Path,
                                previous_source: Optional[bytes] = None):
    state_path = out / '.debug/spec_history.json'
    if state_path.is_file():
        saved = read_json(state_path)
        previous = tuple(saved.get(name).encode('utf-8') if saved.get(name) is not None else None
                         for name in ('verification', 'spec_round1', 'spec_round2'))
    else:
        _source, first, second = current_specification_files(out, spec_path)
        previous = (previous_source, first, second)
    if previous[0] is not None and previous[0] != source:
        return backup_specification(out / 'agent2', *previous)
    return None
