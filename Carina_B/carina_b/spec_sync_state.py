"""Persist specifications extracted from a manually edited verification unit."""
from __future__ import annotations

import copy
import hashlib
import logging
import shutil
import time
from pathlib import Path
from typing import Any, Dict, Mapping

from .inventory import SourceError, spec_namespace
from .spec_sync import extract_specification
from .storage import read_json, write_json

logger = logging.getLogger(__name__)


def reset_spec_sync(out: Path) -> None:
    directory = out / '.debug/spec_sync'
    if directory.exists():
        backup = out / '.debug/superseded' / (str(time.time_ns()) + '_spec_sync')
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(directory), str(backup))
    cleanup = out / '.debug/spec_prune.json'
    if cleanup.is_file():
        backup = out / '.debug/superseded' / (str(time.time_ns()) + '_spec_prune.json')
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(cleanup), str(backup))


def _round1_specification(first: Mapping[str, Any], updated: Mapping[str, Any]) -> Dict[str, Any]:
    result = copy.deepcopy(dict(first))
    groups = updated['functions']
    if not groups:
        raise SourceError('规约同步没有可更新的函数规约')
    definitions = list(dict.fromkeys(group['spec'] for group in groups))
    # Round1 normally has one shared mathematical specification. If manual
    # edits specialize modules, retain every definition under its real scope.
    result['spec'] = definitions[0] if len(definitions) == 1 else '\n\n'.join(
        'mod ' + spec_namespace(group['name']) + ' {\n' + group['spec'] + '\n}'
        for group in groups)
    return result


def synchronize_specification(out: Path, source_path: Path, source_text: str,
                              spec_path: Path, previous: Mapping[str, Any]):
    directory = out / '.debug/spec_sync'
    state_path = directory / 'state.json'
    info = {'source': source_path.relative_to(out).as_posix(),
            'source_sha256': hashlib.sha256(source_text.encode('utf-8')).hexdigest()}
    first_path = out / 'agent2/spec_round1.json'
    try:
        updated = extract_specification(source_text, previous)
        first = read_json(first_path) if first_path.is_file() else {'concept_mapping': copy.deepcopy(
            previous.get('functions', [{}])[0].get('concept_mapping', []))}
        if not isinstance(first, dict):
            raise SourceError('第一轮数学规约需要是 JSON 对象')
        updated_first = _round1_specification(first, updated)
    except (SourceError, ValueError, TypeError, IndexError) as exc:
        info.update(status='unavailable', reason=str(exc), changed=False)
        write_json(state_path, info)
        logger.warning('规约 JSON 同步未完成，保留已有规约并继续 Verus：%s', exc)
        return copy.deepcopy(dict(previous)), info

    directory.mkdir(parents=True, exist_ok=True)
    backup2 = directory / 'generated_spec_round2.json'
    backup1 = directory / 'generated_spec_round1.json'
    if not backup2.is_file():
        backup2.write_bytes(spec_path.read_bytes())
    if first_path.is_file() and not backup1.is_file():
        backup1.write_bytes(first_path.read_bytes())
    changed = updated != previous or updated_first != first
    if updated != previous:
        write_json(spec_path, updated)
    if updated_first != first or not first_path.is_file():
        write_json(first_path, updated_first)
    info.update(status='synchronized', changed=changed,
                specification=spec_path.relative_to(out).as_posix(),
                abstract_specification=first_path.relative_to(out).as_posix(),
                generated_specification=backup2.relative_to(out).as_posix())
    if backup1.is_file():
        info['generated_abstract_specification'] = backup1.relative_to(out).as_posix()
    write_json(state_path, info)
    logger.info('已从当前 verification.rs 同步 %s 和 spec_round1.json（本地解析）', spec_path.name)
    return updated, info
