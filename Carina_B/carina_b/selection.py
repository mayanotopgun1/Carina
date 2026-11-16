"""Keep the selected dataset case separate from numbered analysis runs."""
from __future__ import annotations

import random
from pathlib import Path
from typing import Optional

from . import storage
from .case_lists import load_case_list
from .dataset import DEFAULT_DATASET, Sample, digest, load_sample
from .inventory import extract_function_source


def select_sample(path: Path = DEFAULT_DATASET, row: Optional[int] = None,
                  change: bool = False, run: Optional[Path] = None,
                  function: Optional[str] = None,
                  case_list: Optional[str] = None) -> Sample:
    """Remember choices; advance a named list or switch randomly on request.

    A named list selects its next entry. Ordinary resume, explicit row/run and
    unnamed random switches preserve every list's independent progress.
    """
    path = Path(path).expanduser().resolve()
    if (change or case_list is not None) and (row is not None or run is not None):
        raise ValueError('--new-run 用于切换 case，请与 --row、--run 分开使用')
    state_path = Path(storage.RUNS_ROOT) / '.current_case.json'
    selections = storage.read_json(state_path) if state_path.is_file() else {}
    if not isinstance(selections, dict):
        raise ValueError('当前 case 记录格式错误')
    saved = selections.get(str(path))
    case_lists = saved.get('case_lists', {}) if isinstance(saved, dict) else {}
    if not isinstance(case_lists, dict):
        raise ValueError('当前 case 的名单进度记录格式错误')
    next_progress = None

    if case_list is not None:
        manifest = load_case_list(case_list, path)
        fingerprint = digest(manifest)
        progress = case_lists.get(case_list)
        next_index = 0
        if case_list in case_lists:
            if not isinstance(progress, dict):
                raise ValueError(f'名单 {case_list} 的进度记录格式错误')
            if progress.get('fingerprint') != fingerprint:
                raise ValueError(f'名单 {case_list} 已改变，请换用新的名单名称')
            next_index = progress.get('next_index')
            if type(next_index) is not int or not 0 <= next_index <= len(manifest['cases']):
                raise ValueError(f'名单 {case_list} 的 next_index 进度记录无效')
        if next_index == len(manifest['cases']):
            raise ValueError(f'名单 {case_list} 的 {len(manifest["cases"])} 条 case 已用完，请换用其他名单')
        entry = manifest['cases'][next_index]
        if function is not None and function != entry['function']:
            raise ValueError(f'名单 {case_list} 指定的函数与 --function 不一致')
        sample = load_sample(path, entry['row'])
        if sample.sample_id != entry['sample_id']:
            raise ValueError(f'名单 {case_list} 的 sample_id 与数据集 row {entry["row"]} 不一致')
        sample.function = entry['function']
        next_progress = {'next_index': next_index + 1, 'fingerprint': fingerprint}
    elif run is not None:
        run_state = Path(run).expanduser().resolve() / '.debug/state.json'
        if not run_state.is_file():
            raise ValueError(f'指定运行不存在 case 记录: {run}')
        identity = storage.read_json(run_state).get('identity', {})
        if identity.get('dataset') != str(path):
            raise ValueError('指定运行与 --input 数据集不一致')
        if row is not None and identity.get('row') != row:
            raise ValueError('指定运行与 --row 数据记录不一致')
        sample = load_sample(path, identity.get('row', -1))
        sample.function = identity.get('function')
        if function is not None and function != sample.function:
            raise ValueError('指定运行的函数验证范围与 --function 不一致')
        if sample.identity != identity:
            raise ValueError('指定运行的数据记录或源码已改变')
    else:
        if row is None and saved is not None:
            if not isinstance(saved, dict) or type(saved.get('row')) is not int:
                raise ValueError('当前 case 记录缺少有效行号')
            sample = load_sample(path, saved['row'])
            if (sample.sample_id != saved.get('sample_id') or
                    sample.identity['fingerprint'] != saved.get('fingerprint')):
                raise ValueError('当前 case 对应的数据已改变，请用 --row 明确重新选择')
        else:
            sample = load_sample(path, 0 if row is None else row)
        if change:
            if path.suffix == '.json':
                raise ValueError('单条 JSON 输入只有一个 case，无法随机切换')
            # Stream rows instead of retaining this multi-gigabyte dataset in memory.
            with path.open('rb') as stream:
                count = sum(1 for _ in stream)
            if count < 2:
                raise ValueError('数据集中只有一个 case，无法随机切换')
            candidate = random.randrange(count - 1)
            selected = candidate + (candidate >= sample.row)
            sample = load_sample(path, selected)
        sample.function = function
        if function is None and row is None and not change and isinstance(saved, dict):
            sample.function = saved.get('function')

    if sample.function is not None:
        extract_function_source(sample.code, sample.function)

    if next_progress is not None:
        case_lists = {**case_lists, case_list: next_progress}
    selections[str(path)] = {
        'row': sample.row,
        'sample_id': sample.sample_id,
        'fingerprint': sample.identity['fingerprint'],
    }
    if sample.function is not None:
        selections[str(path)]['function'] = sample.function
    if case_lists or isinstance(saved, dict) and 'case_lists' in saved:
        selections[str(path)]['case_lists'] = case_lists
    storage.write_json(state_path, selections)
    return sample
