"""Apply local specification reachability cleanup and keep its prior artifacts."""
from __future__ import annotations

import copy
import hashlib
import logging
from pathlib import Path
from typing import Any, Mapping

from .inventory import SourceError, spec_namespace
from .spec_history import backup_specification
from .spec_prune import prune_specifications
from .spec_sync import extract_specification
from .spec_sync_state import _round1_specification, synchronize_specification
from .storage import read_json, write_json

logger = logging.getLogger(__name__)


def _filter_mapping(value, removed, retained):
    """A concept table describes definitions; it does not keep them alive."""
    if not isinstance(value, list):
        return value
    result = []
    for entry in value:
        if not isinstance(entry, dict) or not isinstance(entry.get('spec_symbols'), list):
            result.append(copy.deepcopy(entry))
            continue
        symbols = []
        for symbol in entry['spec_symbols']:
            owner = symbol.rsplit('.', 1)[0] if isinstance(symbol, str) else None
            if owner not in removed or owner in retained:
                symbols.append(symbol)
        if symbols:
            result.append({**copy.deepcopy(entry), 'spec_symbols': symbols})
    return result


def prune_repaired_specification(source: str, specification: Mapping[str, Any]):
    """Return cleaned source and matching JSON, without any filesystem writes."""
    cleaned, info = prune_specifications(source)
    original = copy.deepcopy(dict(specification))
    if info['status'] != 'pruned':
        return source, original, info
    try:
        updated = extract_specification(cleaned, specification)
    except (SourceError, ValueError, TypeError) as exc:
        return source, original, {'status': 'unavailable', 'removed': [],
                                  'reason': '清理后无法同步规约：' + str(exc)}
    for group in updated['functions']:
        namespace = spec_namespace(group['name']) + '::'
        removed = {name[len(namespace):] for name in info['removed'] if name.startswith(namespace)}
        removed.update(name for name in info['removed'] if name.startswith(namespace))
        if 'concept_mapping' in group:
            group['concept_mapping'] = _filter_mapping(group['concept_mapping'], removed, set())
    return cleaned, updated, info


def prune_agent2_specifications(out: Path, spec_path: Path, specification: Mapping[str, Any]):
    """Back up the current triple before replacing source and both round JSONs.

    Uncertain source boundaries keep the original file for the verifier to
    diagnose. No model request is made and contracts/implementation are intact.
    """
    out, spec_path = Path(out), Path(spec_path)
    source_path = out / 'agent2/verification.rs'
    before = source_path.read_bytes()
    source = before.decode('utf-8')
    cleaned, updated, info = prune_repaired_specification(source, specification)
    if info['status'] != 'pruned':
        return source, updated, info
    first_path = out / 'agent2/spec_round1.json'
    first_bytes = first_path.read_bytes() if first_path.is_file() else None
    second_bytes = spec_path.read_bytes()
    try:
        first = read_json(first_path) if first_bytes is not None else {}
        updated_first = _round1_specification(first, updated)
        removed = set(info['removed']) | {name.rsplit('::', 1)[-1] for name in info['removed']}
        retained = set(info.get('retained', []))
        retained |= {name.rsplit('::', 1)[-1] for name in retained}
        if 'concept_mapping' in updated_first:
            updated_first['concept_mapping'] = _filter_mapping(
                updated_first['concept_mapping'], removed, retained)
    except (SourceError, ValueError, TypeError) as exc:
        return source, copy.deepcopy(dict(specification)), {
            'status': 'unavailable', 'removed': [], 'reason': str(exc)}

    backup = backup_specification(source_path.parent, before, first_bytes, second_bytes)
    # The normal synchronizer retains exact generator artifacts for provenance.
    state_path = out / '.debug/spec_sync/state.json'
    previous_state = state_path.read_bytes() if state_path.is_file() else None
    temporary = source_path.with_name('.verification.prune.tmp')
    try:
        _synced, sync = synchronize_specification(out, source_path, cleaned, spec_path, specification)
        if sync['status'] != 'synchronized':
            return source, copy.deepcopy(dict(specification)), {
                'status': 'unavailable', 'removed': [], 'reason': sync.get('reason')}
        write_json(spec_path, updated)
        write_json(first_path, updated_first)
        temporary.write_bytes(cleaned.encode('utf-8'))
        temporary.replace(source_path)
        info = {**info, 'backup': backup.relative_to(out).as_posix(), 'spec_sync': sync,
                'before_sha256': hashlib.sha256(before).hexdigest(),
                'after_sha256': hashlib.sha256(cleaned.encode('utf-8')).hexdigest()}
        write_json(out / '.debug/spec_prune.json', info)
    except BaseException:
        source_path.write_bytes(before)
        spec_path.write_bytes(second_bytes)
        if first_bytes is None:
            first_path.unlink(missing_ok=True)
        else:
            first_path.write_bytes(first_bytes)
        if previous_state is None:
            state_path.unlink(missing_ok=True)
        else:
            state_path.write_bytes(previous_state)
        raise
    finally:
        temporary.unlink(missing_ok=True)
    logger.info('本地清理未引用规约：%s 个定义；清理前备份：%s', len(info['removed']), backup)
    return cleaned, updated, info
