"""Choose at most one accepted and one rejected submission per problem.

This is local dataset sampling. Problem IDs and judge labels never become
agent inputs, and neither implementation content nor verification outcomes
are used to decide which submission represents a class.
"""
from __future__ import annotations

import csv
import hashlib
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

from .dataset import iter_samples


POLICY = 'one-correct-one-incorrect-v1'
_NEGATIVE_PRIORITY = {
    'wrong answer': 0,
    'runtime error': 1,
    'time limit exceeded': 2,
    'memory limit exceeded': 3,
    'output limit exceeded': 4,
    'wa: presentation error': 5,
    'presentation error': 5,
    'compile error': 6,
}


def _error_entry(row: int, reason: str, sample_id: Optional[str] = None) -> dict:
    return {'row': row, 'problem_id': 'invalid-row:' + str(row),
            'sample_id': sample_id or 'row_' + str(row), 'correctness': None,
            'error': reason}


def _metadata_entries(path: Path) -> Iterator[Dict[str, Any]]:
    with path.open(encoding='utf-8', newline='') as stream:
        rows = csv.DictReader(stream, strict=True)
        if not {'row_id', 'p_id', 'status'}.issubset(rows.fieldnames or []):
            raise ValueError('metadata.csv 缺少 row_id、p_id 或 status，无法按题目取样')
        for row, entry in enumerate(rows):
            sample_id = entry.get('s_id') or 'row_' + str(row)
            if entry.get('row_id') != str(row):
                yield _error_entry(row, '元数据 row_id 与数据行号不一致', sample_id)
                continue
            problem = (entry.get('p_id') or '').strip()
            if not problem:
                yield _error_entry(row, '元数据缺少题目 p_id', sample_id)
                continue
            status = (entry.get('status') or '').strip()
            normal = status.casefold()
            correctness = (True if normal == 'accepted' else
                           False if normal in _NEGATIVE_PRIORITY else None)
            yield {'row': row, 'problem_id': problem, 'sample_id': sample_id,
                   'correctness': correctness, 'judge_status': status}


def _record_entries(path: Path) -> Iterator[Dict[str, Any]]:
    for item in iter_samples(path):
        sample = item.sample
        if item.error is not None or sample is None:
            yield _error_entry(item.row, item.error or '数据行没有可用的样本')
            continue
        problem = 'description:' + hashlib.sha256(sample.description.encode('utf-8')).hexdigest()
        yield {'row': item.row, 'problem_id': problem, 'sample_id': sample.sample_id,
               'correctness': sample.baseline.get('correctness')}


def _rank(entry: Dict[str, Any]) -> tuple:
    priority = 0
    if entry['correctness'] is False:
        priority = _NEGATIVE_PRIORITY.get(str(entry.get('judge_status', '')).casefold(), 0)
    return priority, entry['row']


def build_problem_selection(path: Path, start_row: int = 0,
                            completed: Optional[list] = None) -> Dict[str, Any]:
    """Return a small, deterministic row plan without copying source records.

    CodeNet uses authoritative ``p_id`` and judge status from metadata.csv.
    Other JSONL inputs group identical requirement text by SHA-256. Existing
    journal rows, if supplied, remain immutable historical entries and consume
    their problem's remaining quota; old repeated classes are not erased.
    """
    if type(start_row) is not int or start_row < 0:
        raise ValueError('--start-row 必须为非负整数')
    path = Path(path).expanduser().resolve()
    if not path.is_file() or path.suffix.lower() not in {'.jsonl', '.ndjson'}:
        raise ValueError('按题目取样需要 JSONL 数据集文件：' + str(path))
    if completed is not None and not isinstance(completed, list):
        raise ValueError('已完成记录必须是列表')
    completed_rows = set()
    for entry in completed or []:
        row = entry.get('row') if isinstance(entry, dict) else None
        if type(row) is not int or row < 0 or row in completed_rows:
            raise ValueError('已完成记录需要唯一的非负 row')
        completed_rows.add(row)

    metadata = path.parent / 'metadata.csv'
    use_metadata = path.name == 'records.jsonl' and metadata.is_file()
    entries = _metadata_entries(metadata) if use_metadata else _record_entries(path)
    groups, history, errors = {}, [], []
    source_rows, unknown_rows = 0, 0
    for entry in entries:
        source_rows += 1
        row = entry['row']
        if row < start_row and row not in completed_rows:
            continue
        problem = entry['problem_id']
        group = groups.setdefault(problem, {'history': [], 'candidates': {}})
        if row in completed_rows:
            historical = {**entry, 'legacy': True}
            history.append(historical)
            group['history'].append(historical)
            continue
        if 'error' in entry:
            errors.append(entry)
            continue
        label = entry['correctness']
        if type(label) is not bool:
            unknown_rows += 1
            continue
        current = group['candidates'].get(label)
        if current is None or _rank(entry) < _rank(current):
            group['candidates'][label] = entry
    if {entry['row'] for entry in history} != completed_rows:
        raise ValueError('数据集中找不到部分已完成记录，无法保持原批次的取样历史')

    chosen = history + errors
    legacy_exceptions = 0
    for group in groups.values():
        previous = group['history']
        labels = [entry['correctness'] for entry in previous]
        previous_classes = {label for label in labels if type(label) is bool}
        if len(previous) > 2 or any(labels.count(label) > 1 for label in previous_classes):
            legacy_exceptions += 1
        available = max(0, 2 - len(previous))
        for label in (True, False):
            if available and label not in previous_classes and label in group['candidates']:
                chosen.append(group['candidates'][label])
                available -= 1
    chosen.sort(key=lambda entry: entry['row'])
    by_problem = Counter(entry['problem_id'] for entry in chosen)
    valid_problems = {problem for problem in groups if not problem.startswith('invalid-row:')}
    counts = Counter(entry['correctness'] for entry in chosen if type(entry['correctness']) is bool)
    return {
        'policy': POLICY,
        'grouping': 'metadata.p_id' if use_metadata else 'description.sha256',
        'entries': chosen,
        'statistics': {
            'source_rows': source_rows, 'problem_count': len(valid_problems),
            'selected_count': len(chosen), 'correct_count': counts[True],
            'incorrect_count': counts[False],
            'singleton_problems': sum(count == 1 for problem, count in by_problem.items()
                                      if not problem.startswith('invalid-row:')),
            'paired_problems': sum(count == 2 for problem, count in by_problem.items()
                                   if not problem.startswith('invalid-row:')),
            'unknown_rows_excluded': unknown_rows, 'input_error_count': len(errors),
            'legacy_count': len(history), 'legacy_exception_problems': legacy_exceptions,
        },
    }
