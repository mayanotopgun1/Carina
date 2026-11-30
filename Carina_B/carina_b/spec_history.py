"""Keep a visible previous specification snapshot and its numbered history."""
from __future__ import annotations

import re
import tempfile
from pathlib import Path
from typing import Optional


_NAMES = ('old_verification.rs', 'old_spec_round1.json', 'old_spec_round2.json')


def backup_specification(directory: Path, verification: bytes,
                         spec_round1: Optional[bytes],
                         spec_round2: Optional[bytes]) -> Path:
    """Save exact prior bytes under ``agent2/old`` without changing current files.

    The root of ``old`` contains the latest previous version. When it changes,
    its managed files move together into a new ``versionN`` directory. Missing
    legacy JSONs remain absent instead of borrowing a file from another version.
    """
    snapshot = {}
    for name, value in zip(_NAMES, (verification, spec_round1, spec_round2)):
        if value is None and name != _NAMES[0]:
            continue
        if not isinstance(value, bytes) or not value:
            raise ValueError(name + ' 的备份内容必须是非空 bytes；缺失的 JSON 请传 None')
        snapshot[name] = value

    old = Path(directory) / 'old'
    if old.is_symlink() or old.exists() and not old.is_dir():
        raise ValueError('规约备份目录必须是普通目录：' + str(old))
    previous = {}
    for name in _NAMES:
        path = old / name
        if path.is_symlink() or path.exists() and not path.is_file():
            raise ValueError('规约备份文件必须是普通文件：' + str(path))
        if path.is_file():
            previous[name] = path.read_bytes()
    if previous == snapshot:
        return old

    old.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.pending_', dir=old) as temporary:
        staged = Path(temporary)
        for name, content in snapshot.items():
            (staged / name).write_bytes(content)

        archive = None
        if previous:
            numbers = [int(match.group(1)) for path in old.iterdir()
                       for match in [re.fullmatch(r'version([0-9]+)', path.name)] if match]
            number = max(numbers, default=0) + 1
            while True:
                candidate = old / ('version' + str(number))
                try:
                    candidate.mkdir()
                    archive = candidate
                    break
                except FileExistsError:
                    number += 1
        moved, installed = [], []
        try:
            if archive is not None:
                for name in previous:
                    (old / name).rename(archive / name)
                    moved.append(name)
            for name in snapshot:
                (staged / name).rename(old / name)
                installed.append(name)
        except BaseException:
            for name in installed:
                (old / name).unlink(missing_ok=True)
            if archive is not None:
                for name in moved:
                    (archive / name).rename(old / name)
                archive.rmdir()
            raise
    return old
