"""Collision-free run directories and source-bound stage checkpoints."""
from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional

from .dataset import Sample, digest

RUNS_ROOT = Path(__file__).resolve().parents[1] / 'runs'
logger = logging.getLogger(__name__)


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding='utf-8'))


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f'.{os.getpid()}.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temporary.replace(path)


def allocate_run(root: Optional[Path] = None) -> Path:
    root = Path(root or RUNS_ROOT)
    root.mkdir(parents=True, exist_ok=True)
    numbers = [int(p.name[3:]) for p in root.iterdir()
               if p.is_dir() and p.name.startswith('run') and p.name[3:].isdigit()]
    reserved = root / '.run_numbers'
    if reserved.is_dir():
        numbers.extend(int(p.name[3:]) for p in reserved.iterdir()
                       if p.name.startswith('run') and p.name[3:].isdigit())
    number = max(numbers, default=0) + 1
    while True:
        path = root / f'run{number}'
        try:
            path.mkdir()
            return path
        except FileExistsError:
            number += 1


def preserve_run_number(run: Path) -> None:
    """Keep a moved run's number until the ordinary runs cleanup resets it."""
    run = Path(run).resolve()
    root = Path(RUNS_ROOT).resolve()
    if run.parent == root and run.name.startswith('run') and run.name[3:].isdigit():
        (root / '.run_numbers' / run.name).mkdir(parents=True, exist_ok=True)


def initialize_run(path: Path, sample: Sample) -> None:
    state_path = path / '.debug/state.json'
    if state_path.exists():
        if read_json(state_path)['identity'] != sample.identity:
            raise ValueError('这个 run 属于不同的数据记录或源码版本，请新建运行')
    path.mkdir(parents=True, exist_ok=True)
    write_json(state_path, {'identity': sample.identity, 'sample_id': sample.sample_id})
    write_json(path / '.debug/input.json', sample.agent_input())
    write_json(path / '.debug/baseline.json', sample.baseline)
    (path / '.debug/program.rs').write_text(sample.code, encoding='utf-8')


def find_run(sample: Sample, root: Optional[Path] = None) -> Optional[Path]:
    root = Path(root or RUNS_ROOT)
    if not root.exists():
        return None
    choices = []
    for path in root.iterdir():
        if not path.is_dir() or not path.name.startswith('run') or not path.name[3:].isdigit():
            continue
        state = path / '.debug/state.json'
        if state.is_file():
            try:
                stored = read_json(state)
                if isinstance(stored, dict) and stored.get('identity') == sample.identity:
                    choices.append(path)
            except (OSError, ValueError, TypeError):
                continue
    return max(choices, key=lambda p: int(p.name[3:])) if choices else None


def checkpoint(run: Path, artifact: Path, inputs: Any, operation: Callable[[], Any],
               resources: Iterable[Path] = (),
               assemble: Optional[Callable[[Any], Any]] = None) -> Any:
    resources_digest = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in resources}
    signature = digest({'inputs': inputs, 'resources': resources_digest})
    key = artifact.relative_to(run).as_posix().replace('/', '__')
    state = run / '.debug/checkpoints' / (key + '.json')
    if artifact.is_file() and state.is_file():
        stored = read_json(state)
        if stored.get('signature') == signature:
            value = read_json(artifact)
            if digest(value) == stored.get('artifact_digest'):
                logger.info('复用已保存结果：%s（本次未调用模型）', artifact.relative_to(run))
                if assemble is not None:
                    assembled = assemble(value)
                    if assembled != value:
                        write_json(artifact, assembled)
                        stored['artifact_digest'] = digest(assembled)
                        write_json(state, stored)
                    return assembled
                return value
    logger.info('开始生成：%s', artifact.relative_to(run))
    value = operation()
    if assemble is not None:
        value = assemble(value)
    write_json(artifact, value)
    write_json(state, {'signature': signature, 'artifact_digest': digest(value),
                       'resources_digest': resources_digest})
    return value


def validate_checkpoint(run: Path, artifact: Path, resources: Iterable[Path] = ()) -> Any:
    key = artifact.relative_to(run).as_posix().replace('/', '__')
    state = run / '.debug/checkpoints' / (key + '.json')
    if not artifact.is_file() or not state.is_file():
        raise ValueError(f'没有完成对应阶段: {artifact}')
    stored, value = read_json(state), read_json(artifact)
    expected = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in resources}
    if digest(value) != stored.get('artifact_digest') or expected != stored.get('resources_digest'):
        raise ValueError(f'阶段文件或提示词已改变，请先重新运行对应阶段: {artifact}')
    return value
