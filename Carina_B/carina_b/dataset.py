"""Read CodeNet records or custom cases, keeping labels outside agent input."""
from __future__ import annotations

import csv
import hashlib
import json
import re
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATASET = ROOT / 'dataset/CodeNet_Rust/records.jsonl'
CUSTOM_CASES_ROOT = ROOT / 'Carina_B/myCase'


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode('utf-8')).hexdigest()


@dataclass
class Sample:
    sample_id: str
    description: str
    code: str
    dataset: str
    row: int
    baseline: Dict[str, Any]
    function: Optional[str] = None

    def agent_input(self) -> Dict[str, str]:
        return {'sample_id': self.sample_id, 'description': self.description, 'code': self.code}

    @property
    def identity(self) -> Dict[str, Any]:
        identity = {'dataset': self.dataset, 'row': self.row,
                    'fingerprint': digest(self.agent_input())}
        if self.function is not None:
            identity['function'] = self.function
        return identity


@dataclass
class DatasetEntry:
    """One physical JSONL row, including an isolated input failure if present."""
    row: int
    sample: Optional[Sample]
    error: Optional[str]


def _sample_from_record(record: Any, path: Path, row: int) -> Sample:
    if not isinstance(record, dict):
        raise ValueError('每条数据必须是 JSON 对象')
    description, code = record.get('description'), record.get('code')
    if not isinstance(description, str) or not description.strip():
        raise ValueError('数据记录缺少非空 description')
    if not isinstance(code, str):
        raise ValueError('数据记录缺少 code 字符串')
    correctness = record.get('correctness')
    if correctness is not None and type(correctness) is not bool:
        raise ValueError('correctness 必须是 bool 或 null')
    return Sample(str(record.get('sample_id') or f'row_{row}'), description, code,
                  str(path), row, {'correctness': correctness})


def _join_metadata(sample: Sample, entry: Dict[str, str]) -> None:
    if entry.get('row_id') != str(sample.row):
        raise ValueError('元数据 row_id 与数据行号不一致')
    for field, text in (('code_sha256', sample.code),
                        ('description_sha256', sample.description)):
        if entry.get(field) and hashlib.sha256(text.encode('utf-8')).hexdigest() != entry[field]:
            raise ValueError(f'元数据 {field} 与所选记录不一致')
    sample.sample_id = entry.get('s_id') or sample.sample_id
    sample.baseline.update({key: entry.get(key) for key in ('s_id', 'p_id', 'status')})


def iter_samples(path: Path = DEFAULT_DATASET, start_row: int = 0) -> Iterator[DatasetEntry]:
    """Read JSONL and matching CodeNet metadata once, keeping memory bounded.

    Each physical input line consumes its corresponding metadata row, even if
    the JSON, UTF-8 or record fields are invalid. Input failures are yielded so
    a batch can record them and continue without joining labels to wrong code.
    The prefix before ``start_row`` is traversed once and is not materialized.
    """
    if type(start_row) is not int or start_row < 0:
        raise ValueError('--start-row 必须是从 0 开始的非负整数')
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise ValueError(f'数据集文件不存在: {path}')
    if path.suffix.lower() not in {'.jsonl', '.ndjson'}:
        raise ValueError('批处理输入必须是 JSONL 文件')
    metadata = path.parent / 'metadata.csv'
    use_metadata = path.name == 'records.jsonl' and metadata.is_file()

    def entries() -> Iterator[DatasetEntry]:
        with ExitStack() as stack:
            stream = stack.enter_context(path.open('rb'))
            metadata_rows = None
            if use_metadata:
                metadata_stream = stack.enter_context(metadata.open(encoding='utf-8', newline=''))
                metadata_rows = iter(csv.DictReader(metadata_stream, strict=True))
            for row, line in enumerate(stream):
                entry, metadata_error = None, None
                if metadata_rows is not None:
                    try:
                        entry = next(metadata_rows)
                    except StopIteration:
                        metadata_error = '数据记录没有对应的元数据行'
                    except (csv.Error, UnicodeError) as exc:
                        metadata_error = '元数据解析失败：' + str(exc)
                if row < start_row:
                    continue
                try:
                    sample = _sample_from_record(json.loads(line.decode('utf-8')), path, row)
                    if metadata_error:
                        raise ValueError(metadata_error)
                    if metadata_rows is not None:
                        _join_metadata(sample, entry)
                except (ValueError, UnicodeError) as exc:
                    yield DatasetEntry(row, None, f'{type(exc).__name__}: {exc}')
                else:
                    yield DatasetEntry(row, sample, None)

    return entries()


def resolve_custom_case(name: str) -> Path:
    """Resolve a case directory by exact name, then by unique case-folded name."""
    if not isinstance(name, str) or not re.fullmatch(r'\w[\w.-]*', name):
        raise ValueError('--case 请填写 myCase 下的目录名称，例如 myCase1')
    root = Path(CUSTOM_CASES_ROOT).expanduser().resolve()
    exact = root / name
    if exact.is_dir():
        selected = exact.resolve()
    else:
        matches = ([path for path in root.iterdir()
                    if path.is_dir() and path.name.casefold() == name.casefold()]
                   if root.is_dir() else [])
        if not matches:
            raise ValueError(f'自定义 case 不存在: {root / name}')
        if len(matches) != 1:
            raise ValueError('--case 名称的大小写匹配到多个目录，请使用准确名称：' +
                             '、'.join(sorted(path.name for path in matches)))
        selected = matches[0].resolve()
    if selected.parent != root:
        raise ValueError('--case 必须指向 myCase 下的直接子目录')
    return selected


def load_custom_sample(path: Path, row: int = 0) -> Sample:
    """Read the requirement, one Rust source and an optional local label."""
    path = Path(path).expanduser().resolve()
    if row != 0:
        raise ValueError('自定义 case 目录只支持 --row 0')
    if not path.is_dir():
        raise ValueError(f'自定义 case 目录不存在: {path}')
    requirement = next(
        (candidate for candidate in (path / 'req.txt', path / 'requirement.md', path / 'requirement.txt')
         if candidate.is_file()),
        None,
    )
    if requirement is None:
        raise ValueError(f'自定义 case 缺少 req.txt 或 requirement.md: {path}')
    with requirement.open(encoding='utf-8', newline='') as stream:
        description = stream.read()
    if not description.strip():
        raise ValueError(f'自定义 case 的 {requirement.name} 不能为空: {path}')
    sources = sorted(source for source in path.glob('*.rs') if source.is_file())
    if len(sources) != 1:
        raise ValueError(f'自定义 case 目录需要且只能有一个 .rs 源码文件，当前有 {len(sources)} 个: {path}')
    with sources[0].open(encoding='utf-8', newline='') as stream:
        code = stream.read()
    if not code.strip():
        raise ValueError(f'自定义 case 的 Rust 源码不能为空: {sources[0]}')
    correctness = None
    label_file = path / 'correctness.txt'
    if label_file.exists():
        if not label_file.is_file():
            raise ValueError(f'correctness.txt 应为文本文件: {label_file}')
        labels = {'correct': True, 'incorrect': False, 'true': True,
                  'false': False, 'unknown': None}
        label = label_file.read_text(encoding='utf-8').strip().lower()
        if label not in labels:
            raise ValueError('correctness.txt 请填写 correct、incorrect、true、false 或 unknown：' + str(label_file))
        correctness = labels[label]
    return Sample(path.name, description, code, str(path), 0,
                  {'correctness': correctness})


def load_sample(path: Path = DEFAULT_DATASET, row: int = 0) -> Sample:
    path = Path(path).expanduser().resolve()
    if row < 0:
        raise ValueError('--row 从 0 开始，不能为负数')
    if path.is_dir():
        return load_custom_sample(path, row)
    if not path.is_file():
        raise ValueError(f'数据集文件不存在: {path}')
    if path.suffix == '.json':
        if row != 0:
            raise ValueError('单条 JSON 输入只支持 --row 0')
        record = json.loads(path.read_text(encoding='utf-8'))
    else:
        with path.open(encoding='utf-8') as stream:
            for number, line in enumerate(stream):
                if number == row:
                    record = json.loads(line)
                    break
            else:
                raise ValueError(f'数据集没有第 {row + 1} 行: {path}')
    sample = _sample_from_record(record, path, row)
    metadata = path.parent / 'metadata.csv'
    # The metadata.csv convention belongs specifically to records.jsonl,
    # rather than arbitrary single-record fixtures placed beside it.
    if path.name == 'records.jsonl' and metadata.is_file():
        with metadata.open(encoding='utf-8', newline='') as stream:
            for number, entry in enumerate(csv.DictReader(stream)):
                if number == row:
                    _join_metadata(sample, entry)
                    break
            else:
                raise ValueError('数据记录没有对应的元数据行')
    return sample
