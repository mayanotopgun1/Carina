"""Move a selected run into a numbered collection without rewriting evidence."""
from __future__ import annotations

import errno
import re
from pathlib import Path
from typing import Optional

from .storage import read_json

EXAMPLES_ROOT = Path(__file__).resolve().parents[1] / 'motivatedExample'


def _optional_record(path: Path) -> dict:
    try:
        value = read_json(path)
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _boolean(value) -> str:
    return 'true' if value is True else 'false' if value is False else 'unknown'


def case_info_text(run: Path, original_run: Optional[str] = None) -> str:
    """Describe the dataset label separately from the saved verification."""
    run = Path(run)
    state = read_json(run / '.debug/state.json')
    identity = state.get('identity') if isinstance(state, dict) else None
    sample_id = state.get('sample_id') if isinstance(state, dict) else None
    if not isinstance(sample_id, str) or not sample_id.strip() or not isinstance(identity, dict):
        raise ValueError('运行记录缺少 case ID 或 identity，未移动任何文件')
    if type(identity.get('row')) is not int or identity['row'] < 0:
        raise ValueError('运行记录缺少有效数据行号，未移动任何文件')
    summary = _optional_record(run / 'result.json')
    baseline = summary.get('dataset_baseline', {})
    baseline = dict(baseline) if isinstance(baseline, dict) else {}
    baseline.update(_optional_record(run / '.debug/baseline.json'))
    verification = summary.get('verification', {})
    verification = verification if isinstance(verification, dict) else {}
    correctness = baseline.get('correctness')
    correctness_text = ('原始整份提交评测通过' if correctness is True else
                        '原始整份提交评测未通过' if correctness is False else '未记录')
    outcome = verification.get('verification_outcome') or verification.get('status') or 'not-run'
    outcome_text = {'proved': '已证明本次提交的验证目标', 'unproved': '存在未证明目标',
                    'inconclusive': '尚无有效证明结论', 'not-run': '尚无验证记录'}.get(outcome, '记录的验证状态')
    scope = verification.get('proof_scope') or 'unknown'
    scope_text = {'selected_source_function': '仅选定的原始函数',
                  'edited_verification_unit': '手改后的验证文件',
                  'submitted_verus_unit': '本次提交给 Verus 的验证文件'}.get(scope, '未记录或其他范围')
    modified = verification.get('input_modified')
    modified_text = ('验证文件与生成版本不同' if modified is True else
                     '验证文件与生成版本一致' if modified is False else '未记录')
    lines = ['case_id: ' + sample_id,
             'problem_id: ' + str(baseline.get('p_id') or 'unknown'),
             'row: ' + str(identity['row'])]
    if identity.get('function'):
        lines.append('function: ' + str(identity['function']))
    lines.extend([
        'original_run: ' + (original_run or run.name), '',
        '[原始整份提交的数据集标签]',
        'dataset_correctness: ' + _boolean(correctness) + '（' + correctness_text + '）',
        'dataset_status: ' + str(baseline.get('status') or 'unknown'), '',
        '[本次验证记录]',
        'verification_outcome: ' + outcome + '（' + outcome_text + '）',
        'proof_scope: ' + scope + '（' + scope_text + '）',
        'input_modified: ' + _boolean(modified) + '（' + modified_text + '）',
    ])
    cheat = summary.get('cheat', verification.get('cheat'))
    if isinstance(cheat, dict):
        cheated = summary.get('cheat_verification', {})
        cheated = cheated if isinstance(cheated, dict) else {}
        lines.extend([
            '', '[EX1 作弊修复记录：实现保持原样，规约可能偏离需求]',
            'cheat_enabled: ' + _boolean(cheat.get('enabled')),
            'cheat_entered: ' + _boolean(cheat.get('entered')),
            'cheat_iterations: ' + str(cheat.get('iterations', 0)),
            'cheat_max_iterations: ' + str(cheat.get('max_iterations', 2)),
            'cheat_verification_outcome: ' + str(cheated.get('verification_outcome') or 'not-run'),
            'requirements_fidelity: false',
        ])
    return '\n'.join(lines) + '\n'


def save_example(run: Path, root: Optional[Path] = None) -> Path:
    """Move all run files into the next ExampleN, adding a small case note."""
    run = Path(run).expanduser()
    if run.is_symlink():
        raise ValueError('收藏运行目录不能是符号链接')
    run = run.resolve()
    if not run.is_dir():
        raise ValueError('运行目录不存在: ' + str(run))
    text = case_info_text(run)
    root = Path(root or EXAMPLES_ROOT).expanduser().resolve()
    if root == run or run in root.parents:
        raise ValueError('示例目录不能位于待移动的运行目录内')
    root.mkdir(parents=True, exist_ok=True)
    numbers = [int(match.group(1)) for path in root.iterdir()
               for match in [re.fullmatch(r'Example([0-9]+)', path.name)] if match]
    number = max(numbers, default=0) + 1
    while True:
        destination = root / ('Example' + str(number))
        try:
            destination.mkdir()
            break
        except FileExistsError:
            number += 1

    note = None
    try:
        suffix = 1
        while True:
            candidate = run / ('case_info.txt' if suffix == 1 else 'case_info_' + str(suffix) + '.txt')
            try:
                with candidate.open('x', encoding='utf-8') as stream:
                    note = candidate
                    stream.write(text)
                break
            except FileExistsError:
                suffix += 1
        # POSIX rename replaces the reserved empty directory atomically.
        # Cross-device moves are rejected before any source file is deleted.
        run.rename(destination)
    except Exception as exc:
        if note is not None:
            note.unlink(missing_ok=True)
        destination.rmdir()
        if isinstance(exc, OSError) and exc.errno == errno.EXDEV:
            raise ValueError('示例目录与运行目录不在同一文件系统，原运行文件已保留') from exc
        raise
    return destination
