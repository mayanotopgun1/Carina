"""Read complete CodeNet records and keep benchmark labels outside agent input."""
from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATASET = ROOT / 'dataset/CodeNet_Rust/records.jsonl'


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


def load_sample(path: Path = DEFAULT_DATASET, row: int = 0) -> Sample:
    path = Path(path).expanduser().resolve()
    if row < 0:
        raise ValueError('--row 从 0 开始，不能为负数')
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
    if not isinstance(record, dict):
        raise ValueError('每条数据必须是 JSON 对象')
    description, code = record.get('description'), record.get('code')
    if not isinstance(description, str) or not description.strip():
        raise ValueError('数据记录缺少非空 description')
    if not isinstance(code, str):
        raise ValueError('数据记录缺少 code 字符串')
    baseline = {'correctness': record.get('correctness')}
    if baseline['correctness'] is not None and type(baseline['correctness']) is not bool:
        raise ValueError('correctness 必须是 bool 或 null')
    sample_id = str(record.get('sample_id') or f'row_{row}')
    metadata = path.parent / 'metadata.csv'
    # The metadata.csv convention belongs specifically to records.jsonl,
    # rather than arbitrary single-record fixtures placed beside it.
    if path.name == 'records.jsonl' and metadata.is_file():
        with metadata.open(encoding='utf-8', newline='') as stream:
            for number, entry in enumerate(csv.DictReader(stream)):
                if number == row:
                    if entry.get('row_id') != str(row):
                        raise ValueError('元数据 row_id 与数据行号不一致')
                    for field, text in (('code_sha256', code), ('description_sha256', description)):
                        if entry.get(field) and hashlib.sha256(text.encode('utf-8')).hexdigest() != entry[field]:
                            raise ValueError(f'元数据 {field} 与所选记录不一致')
                    sample_id = entry.get('s_id') or sample_id
                    baseline.update({key: entry.get(key) for key in ('s_id', 'p_id', 'status')})
                    break
            else:
                raise ValueError('数据记录没有对应的元数据行')
    return Sample(sample_id, description, code, str(path), row, baseline)
