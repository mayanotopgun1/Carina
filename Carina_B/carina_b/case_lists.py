"""Validate local, ordered case manifests without adding labels to agent input."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict

from .dataset import ROOT

LISTS_ROOT = Path(__file__).resolve().parents[1] / 'case_lists'


def load_case_list(name: str, path: Path) -> Dict[str, Any]:
    """Return the original manifest after validating it against the dataset path.

    ``name`` is a safe basename without ``.json``. Relative dataset paths in the
    manifest are resolved from the repository root, not the manifest directory.
    Optional local labels remain in this object; selection only reads row,
    sample_id and function from each case.
    """
    if not isinstance(name, str) or re.fullmatch(r'[A-Za-z0-9_-]+', name) is None:
        raise ValueError('名单名称只能包含英文字母、数字、下划线和连字符')
    manifest_path = Path(LISTS_ROOT) / (name + '.json')
    try:
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError(f'无法读取名单 {name}: {exc}') from exc
    if not isinstance(manifest, dict) or manifest.get('name') != name:
        raise ValueError(f'名单 {name} 必须是 JSON 对象，且 name 必须与名单名称一致')
    dataset = manifest.get('dataset')
    if not isinstance(dataset, str) or not dataset.strip():
        raise ValueError(f'名单 {name} 缺少非空 dataset 路径')
    dataset_path = Path(dataset).expanduser()
    if not dataset_path.is_absolute():
        dataset_path = ROOT / dataset_path
    if dataset_path.resolve() != Path(path).expanduser().resolve():
        raise ValueError(f'名单 {name} 的 dataset 与 --input 数据集不一致')
    cases = manifest.get('cases')
    if not isinstance(cases, list) or not cases:
        raise ValueError(f'名单 {name} 的 cases 必须是非空数组')
    rows = set()
    for index, case in enumerate(cases):
        if not isinstance(case, dict):
            raise ValueError(f'名单 {name} 第 {index + 1} 条 case 必须是对象')
        row = case.get('row')
        if type(row) is not int or row < 0:
            raise ValueError(f'名单 {name} 第 {index + 1} 条 case 的 row 必须是非负整数')
        if row in rows:
            raise ValueError(f'名单 {name} 的 row 不能重复: {row}')
        rows.add(row)
        sid = case.get('sample_id')
        if not isinstance(sid, str) or not sid.strip():
            raise ValueError(f'名单 {name} 第 {index + 1} 条 case 缺少非空 sample_id')
        if 'function' in case:
            fn = case.get('function')
            if not isinstance(fn, str) or not fn.strip():
                raise ValueError(f'名单 {name} 第 {index + 1} 条 case 缺少非空 function')
    return manifest
