"""Opt-in EX1 experiments on contracts, retaining ordinary proof evidence.

The implementation is supplied separately and never appears in the patch
interface. Every applied patch is composed locally, merged with any manual
edits, and submitted to the same Verus verifier as the ordinary workflow.
"""
from __future__ import annotations

import copy
import hashlib
import logging
import re
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from .inventory import mask_source
from .proof_annotations import apply_annotations, current_annotations, strip_annotations
from .repair import RESOURCES, merge_proof_attributes, merge_syntax_repair, repair_situation
from .source_merge import RepairConflict, merge_verification_source
from .storage import checkpoint, read_json, write_json
from .strategies import (CHEAT_REPAIR, PROOF_CONFIG, PROOF_COMPLETION,
                         SPEC_CORRECTION, strategy_code, strategy_name)
from .verifier import SourceError, classify_verification, compose_verus

logger = logging.getLogger(__name__)

_CHEAT_MARKS = {
    'verification_mode': 'cheat',
    'cheat_mode': True,
    'requirements_fidelity': False,
    'proof_scope': 'cheat_contracts',
    'program_proved': False,
    'whole_program_requirement_proved': False,
}


def _evidence_path(out: Path, value: Any, fallback: Path) -> Path:
    if value is None:
        return fallback
    path = Path(value)
    return path if path.is_absolute() else out / path


def _normal_specification(out: Path, specification: Mapping[str, Any],
                          normal_result: Mapping[str, Any], source_path: Path) -> Dict[str, Any]:
    """Replay only normal decisions that reached an actual verification.

    A manually edited unit deliberately has no new canonical spec.json. Replaying
    the small, already saved PS1/PS2 patches supplies that canonical merge base
    without inferring specifications from the edited Rust file.
    """
    current = copy.deepcopy(specification)
    directory = out / 'agent3'
    try:
        relative = source_path.resolve().relative_to(directory)
    except ValueError:
        return current
    first = relative.parts[0] if relative.parts else ''
    match = re.fullmatch(r'round([1-9][0-9]*)', first)
    limit = int(match.group(1)) if match else None
    rounds = sorted(
        (path for path in directory.glob('round*')
         if path.is_dir() and re.fullmatch(r'round[1-9][0-9]*', path.name)),
        key=lambda path: int(path.name[5:]),
    )
    # Some callers retain only the normal latest mirrors, rather than rounds.
    if not rounds and not normal_result.get('input_modified'):
        saved = directory / 'spec.json'
        if saved.is_file():
            return read_json(saved)
    for path in rounds:
        number = int(path.name[5:])
        if limit is not None and number > limit:
            continue
        record = path / 'verification.json'
        if not record.is_file():
            continue
        verification = read_json(record)
        repair = verification.get('repair', {})
        situation = strategy_code(repair.get('strategy', repair.get('situation')))
        if situation not in {PROOF_CONFIG, SPEC_CORRECTION, PROOF_COMPLETION}:
            available = [kind for kind in ('PS1', 'PS2', 'PS3', 'S1', 'S2', 'S4')
                         if (path / ('repair_' + kind + '.json')).is_file()]
            if len(available) != 1:
                raise SourceError('cannot identify the applied normal repair in ' + str(path))
            situation = strategy_code(available[0])
        # PS3 records only body-local proof material; the canonical entry
        # contract and mathematical definitions remain exactly as before.
        if situation == PROOF_COMPLETION:
            continue
        decision_path = _evidence_path(out, repair.get('decision'),
                                       path / ('repair_' + situation + '.json'))
        if not decision_path.is_file():
            historical = 'S1' if situation == PROOF_CONFIG else 'S2'
            decision_path = path / ('repair_' + historical + '.json')
        decision = read_json(decision_path)
        current = (merge_proof_attributes if situation == PROOF_CONFIG else merge_syntax_repair)(current, decision)
    if limit is not None and not (directory / ('round' + str(limit)) / 'verification.json').is_file():
        raise SourceError('the referenced normal repair has no completed verification')
    return current


def run_cheat_repairs(out: Path, code: Optional[str], specification: Mapping[str, Any],
                      normal_result: Mapping[str, Any], verifier: Any, client: Any,
                      function_id: str, implementation: str,
                      max_iterations: int = 2) -> Dict[str, Any]:
    """Attempt EX1 only for an unfinished normal proof or generated-spec error.

    The caller explicitly opts into this function after ordinary proof repair.
    EX1's latest mirrors and per-round evidence live under agent3/EX1 exclusively;
    an unsuccessful/no-op suggestion never overwrites the last actual result.
    """
    from Carina_B.arifact.agent.Agent3_ProofRepair.agent import (
        ProofRepairAgent, validate_cheat_repair)

    if type(max_iterations) is not int or max_iterations < 0:
        raise ValueError('cheat repair iterations must be a nonnegative integer')
    out = Path(out).resolve()
    directory = out / 'agent3' / CHEAT_REPAIR
    result = classify_verification(normal_result)
    applied = False
    cheat = {'strategy': CHEAT_REPAIR, 'label': strategy_name(CHEAT_REPAIR),
             'iterations': 0, 'max_iterations': max_iterations, 'applied': False}

    def publish(save=True):
        saved = {**result, **_CHEAT_MARKS, 'cheat': copy.deepcopy(cheat)}
        if save:
            write_json(directory / 'repair_status.json', {'cheat': copy.deepcopy(cheat)})
            if applied:
                write_json(directory / 'verification.json', saved)
        return saved

    if max_iterations == 0:
        cheat['stop_reason'] = 'disabled'
        return publish(save=False)
    if (repair_situation(normal_result) is None
            or normal_result.get('execution_status') == 'error'
            or normal_result.get('repair', {}).get('stop_reason') == 'error'):
        cheat['stop_reason'] = 'not_applicable'
        return publish(save=False)
    if code is None:
        cheat.update(stop_reason='conflict',
                     conflict='原生成源码基线不可用，保留当前编辑文件与正常验证结果')
        return publish()

    normal_directory = out / ('agent3' if normal_result.get('repair', {}).get('applied') else 'agent2')
    source_path = _evidence_path(out, normal_result.get('unit'), normal_directory / 'verification.rs')
    log_path = _evidence_path(out, normal_result.get('log'), normal_directory / 'verification.log')
    source = source_path.read_bytes().decode('utf-8')
    log = log_path.read_bytes().decode('utf-8')
    try:
        current_specification = _normal_specification(out, specification, normal_result, source_path)
        # Validate the canonical base before asking the model to patch it.
        compose_verus(code, current_specification)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        cheat.update(stop_reason='conflict', conflict='正常修复规约基线不可用：' + str(exc))
        return publish()
    functions = [group['name'] for group in current_specification['functions']]
    identity = getattr(client, 'cache_identity',
                       {'model': str(getattr(client, 'model', 'configured-client'))})
    agent = ProofRepairAgent(client)

    for iteration in range(1, max_iterations + 1):
        round_directory = directory / ('round' + str(iteration))
        round_directory.mkdir(parents=True, exist_ok=True)
        logger.warning('\033[1;31m[Agent3 %s %s 第 %s/%s 轮]\033[0m',
                       CHEAT_REPAIR, strategy_name(CHEAT_REPAIR), iteration, max_iterations)
        cheat.update(iterations=iteration, applied=applied)
        try:
            decision_path = round_directory / ('repair_' + CHEAT_REPAIR + '.json')
            decision = checkpoint(
                out, decision_path,
                {'source': source, 'verification_log': log, 'functions': functions,
                 'specification': current_specification, 'implementation': implementation,
                 'llm': identity, 'iteration': iteration},
                lambda: agent.situation3(
                    source, log, functions, function_id + '__cheat_' + str(iteration),
                    current_specification, implementation),
                [RESOURCES / ('prompt_' + CHEAT_REPAIR + '.prompt'),
                 RESOURCES / ('schema_' + CHEAT_REPAIR + '.json')],
            )
            # Cached model responses must pass the same implementation boundary.
            validate_cheat_repair(decision, functions)
            cheat['decision'] = decision_path.relative_to(out).as_posix()
            write_json(directory / ('repair_' + CHEAT_REPAIR + '.json'), decision)
            repaired = merge_syntax_repair(current_specification, decision)
            if repaired == current_specification:
                cheat['stop_reason'] = 'no_change'
                logger.info('Agent3 EX1 未产生规约改动，保留最新验证结果：%s', decision['reason'])
                return publish()
            try:
                # Proof insertions are a separate layer. Merge only the changed
                # entry specifications, then reattach the same owned proofs at
                # stable sites so edits to a neighboring line cannot drop them.
                annotations = current_annotations(source)
                merged = merge_verification_source(
                    compose_verus(code, current_specification), strip_annotations(source),
                    compose_verus(code, repaired))
                repaired_source = (apply_annotations(merged, {
                    'reason': 'Retain normal proof annotations while adjusting contracts.',
                    'annotations': annotations,
                }, functions) if annotations else merged)
            except (RepairConflict, SourceError) as exc:
                cheat.update(stop_reason='conflict', conflict=str(exc))
                logger.info('Agent3 EX1 建议与当前编辑冲突，保留最新验证结果：%s', exc)
                return publish()
            if repaired_source == source:
                cheat['stop_reason'] = 'no_change'
                return publish()

            path = round_directory / 'verification.rs'
            source_bytes = repaired_source.encode('utf-8')
            path.write_bytes(source_bytes)
            if not normal_result.get('input_modified'):
                write_json(round_directory / 'spec.json', repaired)
            if annotations:
                write_json(round_directory / 'annotations.json', {'annotations': annotations})
            logger.info('Agent3 EX1 第 %s 轮开始实际 Verus 复验：%s', iteration, decision['reason'])
            verified = classify_verification(verifier.verify(path, round_directory))
            for key in ('contracted_functions', 'scope', 'target_function', 'source_lines', 'input_modified'):
                if key in normal_result:
                    verified[key] = copy.deepcopy(normal_result[key])
            if not normal_result.get('input_modified'):
                verified['contracted_functions'] = [group['name'] for group in repaired['functions']
                                                    if mask_source(group['contract']).strip()]
                verified['scope'] = ('generated_function_contracts' if verified['contracted_functions']
                                     else 'source_and_spec')
            verified['input_sha256'] = hashlib.sha256(source_bytes).hexdigest()
            log_bytes = (round_directory / 'verification.log').read_bytes()
            applied = True
            cheat.update(applied=True, stop_reason=(
                verified['status'] if repair_situation(verified) is None
                else 'iteration_limit' if iteration == max_iterations else 'continue'))
            result = {**verified, **_CHEAT_MARKS}
            write_json(round_directory / 'verification.json', {**result, 'cheat': copy.deepcopy(cheat)})
            (directory / 'verification.rs').write_bytes(source_bytes)
            (directory / 'verification.log').write_bytes(log_bytes)
            if not normal_result.get('input_modified'):
                write_json(directory / 'spec.json', repaired)
            if annotations:
                write_json(directory / 'annotations.json', {'annotations': annotations})
            saved = publish()
            current_specification = repaired
            source, log = repaired_source, log_bytes.decode('utf-8')
            logger.info('Agent3 EX1 第 %s 轮实际复验结果：%s', iteration, verified['status'])
            if cheat['stop_reason'] != 'continue':
                return saved
        except Exception as exc:
            cheat.update(applied=applied, stop_reason='error', error=f'{type(exc).__name__}: {exc}')
            write_json(round_directory / 'error.json', {'status': 'failed', 'error': cheat['error']})
            publish()
            raise
    return publish()
