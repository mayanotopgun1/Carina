"""Stream dataset cases through independent, resumable analysis runs."""
from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, Optional

from . import storage
from .config import get_config
from .core_selection import select_core_function
from .dataset import DEFAULT_DATASET, digest, iter_samples
from .function_scope import separate_main
from .inventory import SourceError
from .problem_selection import build_problem_selection
from .pipeline import run_pipeline
from .storage import read_json, write_json
from .verifier import classify_verification

logger = logging.getLogger(__name__)
CATEGORIES = ('proved', 'unproved', 'unsupported', 'inconclusive', 'failed')
NON_MAIN_SCOPE = 'non_main_functions'
SINGLE_FUNCTION_SCOPE = 'selected_source_function'
LEGACY_SCOPE = 'legacy_core_selection'
OUTCOME_POLICY = 'final_verification_v1'


def _allocate_batch() -> Path:
    root = Path(storage.RUNS_ROOT)
    root.mkdir(parents=True, exist_ok=True)
    numbers = [int(path.name[5:]) for path in root.iterdir()
               if path.is_dir() and path.name.startswith('batch') and path.name[5:].isdigit()]
    number = max(numbers, default=0) + 1
    while True:
        directory = root / ('batch' + str(number))
        try:
            directory.mkdir()
            return directory.resolve()
        except FileExistsError:
            number += 1


class _RunAllocator:
    """Scan existing run numbers once, then reserve each next number atomically."""
    def __init__(self):
        self.next_number = None

    def allocate(self) -> Path:
        if self.next_number is None:
            result = storage.allocate_run()
            self.next_number = int(result.name[3:]) + 1
            return result.resolve()
        root = Path(storage.RUNS_ROOT)
        while True:
            number = self.next_number
            self.next_number += 1
            if (root / '.run_numbers' / ('run' + str(number))).exists():
                continue
            result = root / ('run' + str(number))
            try:
                result.mkdir()
                return result.resolve()
            except FileExistsError:
                continue


def _dataset_identity(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        raise ValueError('批处理需要 JSONL 数据集文件：' + str(path))
    if path.suffix.lower() not in {'.jsonl', '.ndjson'}:
        raise ValueError('批处理输入应为 JSONL 数据集；单条 case 请使用 analyze')
    stat = path.stat()
    return {'path': str(path), 'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns}


def _metadata_identity(path: Path):
    metadata = path.parent / 'metadata.csv'
    if path.name != 'records.jsonl' or not metadata.is_file():
        return None
    stat = metadata.stat()
    return {'path': str(metadata), 'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns}


def _journal_entries(directory: Path) -> list:
    """Read completed rows, removing only an unfinished trailing write."""
    entries, valid_end, previous_row = [], 0, -1
    path = directory / 'results.jsonl'
    if not path.exists():
        return entries
    with path.open('rb+') as stream:
        while True:
            line = stream.readline()
            if not line:
                break
            if not line.endswith(b'\n'):
                stream.truncate(valid_end)
                break
            try:
                entry = json.loads(line)
                category = entry['status']
                if (type(entry['row']) is not int or entry['row'] <= previous_row
                        or category not in CATEGORIES):
                    raise ValueError('row/category mismatch')
            except (ValueError, KeyError, TypeError):
                raise ValueError('批次 results.jsonl 的完整记录损坏，停止恢复：' + str(path)) from None
            entries.append({key: entry.get(key) for key in (
                'row', 'sample_id', 'problem_id', 'correctness', 'status', 'pipeline_executed',
                'outcome_policy')})
            previous_row = entry['row']
            valid_end = stream.tell()
    return entries


def _recover_results(directory: Path, selection: dict):
    """Selected rows can be noncontiguous; completed rows must match the plan."""
    counts = {name: 0 for name in CATEGORIES}
    skipped = 0
    legacy_original_entries = 0
    completed = _journal_entries(directory)
    expected = selection['entries']
    if len(completed) > len(expected):
        raise ValueError('批次记录超过题目取样清单范围')
    for entry, chosen in zip(completed, expected):
        if entry['row'] != chosen['row']:
            raise ValueError('批次记录与题目取样清单不一致')
        counts[entry['status']] += 1
        skipped += entry.get('pipeline_executed') is False
        legacy_original_entries += entry.get('outcome_policy') != OUTCOME_POLICY
    return counts, len(completed), skipped, legacy_original_entries


def _next_selected_row(selection: dict, processed: int, start_row: int) -> int:
    entries = selection['entries']
    if processed < len(entries):
        return entries[processed]['row']
    return entries[-1]['row'] + 1 if entries else start_row


def _save_selection(directory: Path, selection: dict) -> str:
    write_json(directory / 'selection.json', selection)
    return digest(selection)


def _append_result(directory: Path, entry: Dict[str, Any]) -> None:
    with (directory / 'results.jsonl').open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + '\n')
        stream.flush()
        os.fsync(stream.fileno())


def _category(verification: Dict[str, Any], execution_failed: bool) -> str:
    if execution_failed:
        return 'failed'
    status = verification.get('status')
    return status if status in {'proved', 'unproved', 'unsupported'} else 'inconclusive'


def run_batch(path: Optional[Path] = None, *, start_row: int = 0,
              limit: Optional[int] = None, resume: Optional[Path] = None,
              function: Optional[str] = None, repair_iterations: Optional[int] = None,
              cheat: Optional[bool] = None, cheat_iterations: Optional[int] = None) -> Dict[str, Any]:
    """Process at most one correct and one incorrect submission per problem.

    New batches verify all non-main functions with the full file retained.
    Cases without a supported non-main scope are journaled without a run.
    Interrupted cases reuse their own run and completed model checkpoints on
    resume. Completed failed cases stay in the journal and are not retried.
    """
    settings = get_config()
    repair_iterations = settings.repair_iterations if repair_iterations is None else repair_iterations
    cheat = settings.cheat if cheat is None else cheat
    cheat_iterations = settings.cheat_iterations if cheat_iterations is None else cheat_iterations
    if type(start_row) is not int or start_row < 0:
        raise ValueError('--start-row 必须为非负整数')
    if limit is not None and (type(limit) is not int or limit <= 0):
        raise ValueError('--limit 必须为正整数')
    if type(repair_iterations) is not int or repair_iterations < 0:
        raise ValueError('修复 iter 必须为非负整数')
    if type(cheat_iterations) is not int or cheat_iterations < 0 or type(cheat) is not bool:
        raise ValueError('cheat 设置需要布尔开关和非负轮数')
    if function is not None and (not isinstance(function, str) or not function.strip()):
        raise ValueError('--function 必须为非空函数名')

    if resume is not None:
        directory = Path(resume).expanduser().resolve()
        state = read_json(directory / 'progress.json')
        if state.get('version') not in {1, 2}:
            raise ValueError('无法识别此批次的进度格式')
        path = Path(path or state['dataset']['path']).expanduser().resolve()
        if _dataset_identity(path) != state['dataset']:
            raise ValueError('批次的数据集路径、大小或修改时间已变化，请新建批次')
        if start_row not in (0, state['start_row']):
            raise ValueError('--resume 请沿用原批次的 --start-row')
        if limit is not None and limit != state['limit']:
            raise ValueError('--resume 请沿用原批次的 --limit')
        if function is not None and function != state['function']:
            raise ValueError('--resume 请沿用原批次的 --function')
        start_row, limit, function = state['start_row'], state['limit'], state['function']
        scope = state.get('verification_scope', LEGACY_SCOPE)
        if scope not in {NON_MAIN_SCOPE, SINGLE_FUNCTION_SCOPE, LEGACY_SCOPE}:
            raise ValueError('无法识别此批次的验证范围')
        if scope == NON_MAIN_SCOPE and function is not None:
            raise ValueError('批次的非 main 验证范围与单函数设置不一致')
        if scope == SINGLE_FUNCTION_SCOPE and not function:
            raise ValueError('单函数批次缺少已保存的函数名')
        state['verification_scope'] = scope
        if state['version'] == 1:
            completed = _journal_entries(directory)
            if any(entry['row'] != start_row + offset for offset, entry in enumerate(completed)):
                raise ValueError('旧批次记录的行号不连续，无法安全升级取样进度')
            future_row = completed[-1]['row'] + 1 if completed else start_row
            selection = build_problem_selection(path, start_row=future_row, completed=completed)
            selection['metadata'] = _metadata_identity(path)
            state.update(version=2, selection_digest=_save_selection(directory, selection))
            logger.info('旧批次已切换为按题目取样；保留 %s 条历史记录', len(completed))
        else:
            selection = read_json(directory / 'selection.json')
            if digest(selection) != state.get('selection_digest'):
                raise ValueError('批次题目取样清单已改变，请新建批次')
            if selection.get('metadata') != _metadata_identity(path):
                raise ValueError('数据集元数据已改变，请新建批次重新取样')
        counts, processed, skipped, legacy_original_entries = _recover_results(directory, selection)
        next_row = _next_selected_row(selection, processed, start_row)
        current = state.get('current')
        if current is not None and current.get('row') != next_row:
            state['excluded_pending'] = {**current, 'reason': '此提交不在按题目取样的后续清单中；原 run 保留'}
            current = None
        state.update(counts=counts, next_row=next_row, processed=processed, skipped=skipped,
                     current=current, status='running', outcome_policy=OUTCOME_POLICY,
                     legacy_original_entries=legacy_original_entries)
        state.pop('error', None)
    else:
        path = Path(path or DEFAULT_DATASET).expanduser().resolve()
        identity = _dataset_identity(path)
        selection = build_problem_selection(path, start_row=start_row)
        selection['metadata'] = _metadata_identity(path)
        directory = _allocate_batch()
        scope = SINGLE_FUNCTION_SCOPE if function is not None else NON_MAIN_SCOPE
        state = {'version': 2, 'dataset': identity, 'start_row': start_row,
                 'limit': limit, 'function': function,
                 'verification_scope': scope,
                 'selection_digest': _save_selection(directory, selection),
                 'next_row': _next_selected_row(selection, 0, start_row),
                 'processed': 0, 'skipped': 0, 'counts': {name: 0 for name in CATEGORIES},
                 'outcome_policy': OUTCOME_POLICY, 'legacy_original_entries': 0,
                 'current': None, 'status': 'running', 'invocations': []}

    state['selection'] = {'policy': selection['policy'], 'file': 'selection.json',
                          'statistics': selection['statistics']}

    effective = asdict(settings)
    effective.update(repair_iterations=repair_iterations, cheat=cheat,
                     cheat_iterations=cheat_iterations)
    state.setdefault('invocations', []).append({'from_row': state['next_row'], 'settings': effective})
    progress = directory / 'progress.json'
    write_json(progress, state)
    print('批次目录: ' + str(directory), flush=True)
    print('数据集: ' + str(path) + '；从 row ' + str(state['next_row']) + ' 顺序处理', flush=True)
    print('按题目取样：本批次清单共 ' + str(len(selection['entries'])) + ' 条提交', flush=True)
    if scope == NON_MAIN_SCOPE:
        print('验证范围：全部非 main 函数；保留完整文件，main 不参与证明', flush=True)
    elif scope == LEGACY_SCOPE:
        print('此批次沿用旧单函数筛选范围；使用新方式请新建批次，不使用 --resume', flush=True)
    else:
        print('验证范围：指定函数 ' + str(function), flush=True)
    print('修复设置：正常 ' + str(repair_iterations) + ' 轮；EX1 ' +
          ('开启，最多 ' + str(cheat_iterations) + ' 轮' if cheat else '关闭'), flush=True)
    allocator = _RunAllocator()

    def summary():
        value = {'stage': 'batch', 'status': state['status'], 'batch': str(directory),
                 'dataset': str(path), 'processed': state['processed'],
                 'verification_scope': scope,
                 'skipped': state['skipped'],
                 'next_row': state['next_row'], 'counts': dict(state['counts']),
                 'outcome_policy': state['outcome_policy'],
                 'legacy_original_entries': state['legacy_original_entries'],
                 'results': str(directory / 'results.jsonl'),
                 'progress': str(progress), 'summary': str(directory / 'summary.json')}
        value['selection'] = state['selection']
        if 'error' in state:
            value['error'] = state['error']
        write_json(directory / 'summary.json', value)
        return value

    try:
        chosen_entries = selection['entries']
        remaining_rows = {entry['row'] for entry in chosen_entries[state['processed']:]}
        entries = (entry for entry in iter_samples(path, start_row=state['next_row'])
                   if entry.row in remaining_rows)
        while state['processed'] < len(chosen_entries) and (limit is None or state['processed'] < limit):
            try:
                item = next(entries)
            except StopIteration:
                raise ValueError('数据集在题目取样清单完成前结束') from None
            if item.row != state['next_row']:
                raise ValueError('流式数据行号与批次游标不一致')
            sample = item.sample
            chosen = chosen_entries[state['processed']]
            entry = {'row': item.row, 'sample_id': sample.sample_id if sample else 'row_' + str(item.row),
                     'problem_id': chosen.get('problem_id'),
                     'outcome_policy': OUTCOME_POLICY, 'final_result_source': 'original',
                     'verification_scope': scope, 'target_functions': [],
                     'run': None, 'function': None, 'execution_status': 'error',
                     'verification_outcome': 'inconclusive', 'status': 'failed'}
            out = None
            try:
                if item.error is not None or sample is None:
                    raise ValueError(item.error or '数据行没有可用的样本')
                if chosen.get('sample_id') and chosen['sample_id'] != sample.sample_id:
                    raise ValueError('取样清单的提交 ID 与实际数据行不一致')
                if chosen.get('correctness') is not None and chosen['correctness'] != sample.baseline.get('correctness'):
                    raise ValueError('取样清单的正确性标签与实际数据行不一致')
                if scope == NON_MAIN_SCOPE:
                    sample.function = None
                    try:
                        parsed_scope = separate_main(sample.code)
                    except SourceError as exc:
                        eligible, reason = False, str(exc)
                    else:
                        eligible, reason = True, ''
                        entry['target_functions'] = [item['name'] for item in parsed_scope.functions]
                else:
                    selected = select_core_function(sample.code, function=function)
                    sample.function = selected['function']
                    eligible, reason = sample.function is not None, selected['reason']
                    if eligible:
                        entry['target_functions'] = [sample.function]
                entry.update(function=sample.function,
                             correctness=sample.baseline.get('correctness'))
                if not eligible:
                    entry['pipeline_executed'] = False
                    verification = classify_verification({
                        'status': 'unsupported', 'reason': reason,
                        'proof_scope': 'core_selection', 'program_proved': False,
                        'whole_program_requirement_proved': False,
                        'counts': {'verified': 0, 'proved': 0, 'errors': 0, 'total': 0},
                        'command': [], 'returncode': None})
                    result = {'run_status': 'complete'}
                else:
                    pending = state.get('current')
                    if pending is not None:
                        out = Path(pending['run']).resolve()
                        if (out.parent != Path(storage.RUNS_ROOT).resolve() or
                                not out.name.startswith('run') or not out.name[3:].isdigit()):
                            raise ValueError('待恢复 case 的 run 路径不属于当前 runs 目录')
                    else:
                        out = allocator.allocate()
                    entry['run'] = str(out)
                    state['current'] = {'row': item.row, 'sample_id': sample.sample_id, 'run': str(out)}
                    write_json(progress, state)
                    print('[row ' + str(item.row) + '] ' + sample.sample_id + ' → ' + str(out), flush=True)
                    entry['pipeline_executed'] = True
                    scope_options = {'exclude_main': True} if scope == NON_MAIN_SCOPE else {}
                    result = run_pipeline(sample, out, repair_iterations=repair_iterations,
                                          cheat=cheat, cheat_iterations=cheat_iterations,
                                          include_post_verify=False, **scope_options)
                    verification = classify_verification(result.get('verification', {}))
                original = verification
                entry.update(original_verification_outcome=original['verification_outcome'],
                             original_detail_status=original['status'])
                cheat_result = result.get('cheat_verification')
                cheat_info = cheat_result.get('cheat') if isinstance(cheat_result, dict) else None
                if isinstance(cheat_info, dict) and cheat_info.get('applied') is True:
                    # _summary only exposes this result after an actual Verus recheck;
                    # a model suggestion or a no-op is not a proof.
                    verification = classify_verification(cheat_result)
                    entry.update(final_result_source='EX1', requirements_fidelity=False,
                                 cheat_verification_outcome=verification['verification_outcome'],
                                 cheat_detail_status=verification['status'])
                failed = (result.get('run_status') == 'failed'
                          or original['execution_status'] == 'error'
                          or verification['execution_status'] == 'error')
                entry.update(status=_category(verification, failed),
                             execution_status='error' if failed else verification['execution_status'],
                             verification_outcome='inconclusive' if failed else verification['verification_outcome'],
                             detail_status=verification['status'], reason=result.get('error') or verification['reason'],
                             proof_scope=verification.get('proof_scope', scope))
            except Exception as exc:
                entry.update(status='failed', execution_status='error',
                             reason=type(exc).__name__ + ': ' + str(exc),
                             detail_status='execution_error')
                if out is not None:
                    write_json(out / '.debug/batch_error.json', {'error': entry['reason']})
                    if not (out / 'result.json').is_file():
                        write_json(out / 'result.json', {
                            'tool': 'Carina_B', 'sample_id': entry['sample_id'], 'row': item.row,
                            'run_status': 'failed', 'error': entry['reason'],
                            'verification': {'status': 'not-run', 'execution_status': 'error',
                                             'verification_outcome': 'inconclusive'},
                        })
                logger.error('row %s 执行失败，保留记录并继续下一条：%s', item.row, entry['reason'])
            _append_result(directory, entry)
            state['counts'][entry['status']] += 1
            is_skip = entry.get('pipeline_executed') is False
            state['skipped'] += is_skip
            state['processed'] += 1
            state.update(next_row=_next_selected_row(selection, state['processed'], start_row), current=None)
            write_json(progress, state)
            summary()
            if is_skip:
                print('\033[33m【跳过：' + str(state['skipped']) + '】\033[0m', flush=True)
        state.update(status='complete', current=None)
    except KeyboardInterrupt:
        state['status'] = 'interrupted'
        logger.warning('批处理已中断，当前 case 和已完成阶段已保存；使用 --resume 继续')
    except Exception as exc:
        state.update(status='failed', error=type(exc).__name__ + ': ' + str(exc))
        write_json(progress, state)
        summary()
        raise
    finally:
        write_json(progress, state)
    return summary()
