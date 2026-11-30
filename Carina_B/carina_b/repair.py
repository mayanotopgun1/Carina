"""Repair from the latest Verus feedback, retaining every iteration's evidence."""
from __future__ import annotations

import copy
import hashlib
import logging
import re
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from .inventory import mask_source
from .output_support import materialize_output_support
from .repair_diagnostics import diagnostic_gate
from .repair_context import CONTEXT_RESOURCES
from .source_merge import RepairConflict, merge_verification_source
from .storage import checkpoint, write_json
from .strategies import (PROOF_CONFIG, SPEC_CORRECTION, PROOF_COMPLETION, OTHER,
                         strategy_name)
from .verifier import (SourceError, classify_verification, compose_verus,
                       validate_function_attributes)

logger = logging.getLogger(__name__)
RESOURCES = Path(__file__).resolve().parents[1] / 'arifact/agent/Agent3_ProofRepair/prompt'


REPAIR_KINDS = {'syntax': SPEC_CORRECTION, 'proof_config': PROOF_CONFIG,
                'proof_completion': PROOF_COMPLETION, 'other': OTHER}


def merge_proof_attributes(specification: Mapping[str, Any], decision: Mapping[str, Any]) -> Dict[str, Any]:
    """Change only proof settings; retain the generated mathematics and contract."""
    from Carina_B.arifact.agent.Agent3_ProofRepair.agent import validate_repair

    repaired = copy.deepcopy(specification)
    groups = repaired['functions']
    validate_repair(decision, [item['name'] for item in groups])
    for proposed in decision['functions']:
        group = next(item for item in groups if item['name'] == proposed['name'])
        existing = validate_function_attributes(group.get('attributes', []))
        attributes = list(existing)
        positions = {re.search(r'verifier\s*::\s*(\w+)', attr).group(1): index
                     for index, attr in enumerate(attributes)}
        proposed_keys = set()
        for attribute in proposed['attributes']:
            key = re.search(r'verifier\s*::\s*(\w+)', attribute).group(1)
            if key in proposed_keys:
                raise SourceError('repair contains repeated proof setting: ' + key)
            proposed_keys.add(key)
            if key in positions:
                index = positions[key]
                if re.sub(r'\s+', '', attributes[index]) != re.sub(r'\s+', '', attribute):
                    attributes[index] = attribute
            else:
                positions[key] = len(attributes)
                attributes.append(attribute)
        if attributes != existing:
            group['attributes'] = attributes
    return repaired


def merge_syntax_repair(specification: Mapping[str, Any], decision: Mapping[str, Any]) -> Dict[str, Any]:
    """Apply only corrected specification fields; executable source is separate."""
    from Carina_B.arifact.agent.Agent3_ProofRepair.agent import validate_syntax_repair

    repaired = copy.deepcopy(specification)
    groups = repaired['functions']
    validate_syntax_repair(decision, [item['name'] for item in groups])
    for proposed in decision['functions']:
        group = next(item for item in groups if item['name'] == proposed['name'])
        for field in ('spec', 'contract', 'attributes'):
            if field in proposed:
                group[field] = copy.deepcopy(proposed[field])
    return repaired


def repair_once(out: Path, code: Optional[str], specification: Mapping[str, Any],
                initial: Mapping[str, Any], verifier: Any, client: Any, function_id: str) -> Dict[str, Any]:
    """Compatibility entry point for an explicitly single-iteration repair."""
    return run_repairs(out, code, specification, initial, verifier, client, function_id,
                       max_iterations=1)


def run_repairs(out: Path, code: Optional[str], specification: Mapping[str, Any],
                initial: Mapping[str, Any], verifier: Any, client: Any, function_id: str,
                max_iterations: int = 3, exclude_main: bool = False) -> Dict[str, Any]:
    """Ask the model to classify the latest feedback, then request that repair.

    Round directories retain the exact source, model decision and verifier log.
    Top-level verification files are shortcuts to the last actual verification;
    a later empty or conflicting suggestion never creates a fictitious result.
    """
    from Carina_B.arifact.agent.Agent3_ProofRepair.agent import (
        ProofRepairAgent, validate_repair, validate_syntax_repair,
        validate_proof_completion, validate_diagnosis)
    from .proof_annotations import (apply_annotations, current_annotations,
                                    discover_sites, strip_annotations)

    if type(max_iterations) is not int or max_iterations < 0:
        raise ValueError('repair iterations must be a nonnegative integer')
    if max_iterations == 0 or not diagnostic_gate(initial)['eligible']:
        return dict(initial)

    out = Path(out).resolve()
    directory = out / 'agent3'
    source = (out / '.debug/verification_input.rs').read_bytes().decode('utf-8')
    log = (out / 'agent2/verification.log').read_text(encoding='utf-8')
    functions = [item['name'] for item in specification['functions']]
    identity = getattr(client, 'cache_identity',
                       {'model': str(getattr(client, 'model', 'configured-client'))})
    agent = ProofRepairAgent(client)
    current_specification = copy.deepcopy(specification)
    result = dict(initial)
    applied = False
    last_decision = None
    history = []

    def publish(repair):
        saved = {**result, 'repair': copy.deepcopy(repair)}
        if applied:
            write_json(directory / 'verification.json', saved)
        return saved

    for iteration in range(1, max_iterations + 1):
        round_directory = directory / ('round' + str(iteration))
        round_directory.mkdir(parents=True, exist_ok=True)
        repair = {'iterations': iteration, 'max_iterations': max_iterations,
                  'applied': applied, 'last_applied': False}
        if last_decision is not None:
            repair['decision'] = last_decision
        try:
            local_id = function_id + '__repair_' + str(iteration)
            logger.info('Agent3 第 %s/%s 轮：根据当前代码和 Verus 日志进行修复分类',
                        iteration, max_iterations)
            diagnosis_path = round_directory / 'diagnosis.json'
            diagnosis_inputs = {'source': source, 'verification_log': log,
                                'functions': functions, 'llm': identity,
                                'history': history, 'iteration': iteration}
            diagnosis = checkpoint(
                out, diagnosis_path, diagnosis_inputs,
                lambda: agent.diagnose(source, log, functions, local_id, history=history),
                [RESOURCES / 'prompt_diagnose.prompt', RESOURCES / 'schema_diagnose.json',
                 *CONTEXT_RESOURCES])
            validate_diagnosis(diagnosis)
            repair['diagnosis'] = diagnosis_path.relative_to(out).as_posix()
            situation = REPAIR_KINDS[diagnosis['kind']]
            title = strategy_name(situation)
            repair.update(situation=situation, label=title)
            logger.warning('\033[1;31m[Agent3 修复第 %s/%s 轮 | %s %s]\033[0m',
                           iteration, max_iterations, situation, title)
            logger.info('分类结果：%s → %s %s', diagnosis['kind'], situation, title)
            if situation == OTHER:
                repair['stop_reason'] = 'other'
                logger.info('PS4 其他：问题不属于前三类，本轮停止修复，保留最新 Verus 结果')
                return publish(repair)
            previous_attempt = None
            if (history and history[-1]['diagnosis'] == diagnosis
                    and history[-1]['outcome']['status'] == 'no_change'):
                previous_attempt = {'strategy': situation, 'outcome': 'no_change',
                                    'decision': history[-1]['decision']}
            inputs = {'source': source, 'verification_log': log, 'functions': functions,
                      'llm': identity, 'iteration': iteration, 'diagnosis': diagnosis}
            if previous_attempt is not None:
                inputs['previous_attempt'] = previous_attempt
            sites = None
            if situation == SPEC_CORRECTION:
                inputs['specification'] = current_specification
                operation = lambda: agent.situation2(source, log, functions, local_id,
                                                      current_specification, previous_attempt=previous_attempt)
                validator = validate_syntax_repair
                merge = merge_syntax_repair
            elif situation == PROOF_COMPLETION:
                sites = discover_sites(source, functions)
                annotations = current_annotations(source)
                inputs.update(sites=sites, annotations=annotations)
                operation = lambda: agent.proof_completion(
                    source, log, functions, local_id, sites, annotations,
                    previous_attempt=previous_attempt)
                validator = lambda decision, _functions: validate_proof_completion(decision, sites)
            else:
                operation = lambda: agent.situation1(source, log, functions, local_id,
                                                     previous_attempt=previous_attempt)
                validator = validate_repair
                merge = merge_proof_attributes
            decision_path = round_directory / ('repair_' + situation + '.json')
            decision = checkpoint(
                out, decision_path, inputs, operation,
                [RESOURCES / ('prompt_' + situation + '.prompt'),
                 RESOURCES / ('schema_' + situation + '.json'), *CONTEXT_RESOURCES],
            )
            validator(decision, functions)
            last_decision = decision_path.relative_to(out).as_posix()
            repair['decision'] = last_decision
            write_json(directory / ('repair_' + situation + '.json'), decision)
            repaired = (current_specification if situation == PROOF_COMPLETION
                        else merge(current_specification, decision))
            if situation == PROOF_COMPLETION:
                repaired_source = apply_annotations(source, decision, functions)
            elif repaired == current_specification:
                repaired_source = source
            elif code is None:
                repair.update(stop_reason='conflict',
                              conflict='原生成源码基线不可用，保留当前编辑文件与最新验证结果')
                logger.info('Agent3 修复未应用：%s', repair['conflict'])
                return publish(repair)
            else:
                try:
                    owned = current_annotations(source)
                    repaired_base = merge_verification_source(
                        compose_verus(code, current_specification, exclude_main=exclude_main), strip_annotations(source),
                        compose_verus(code, repaired, exclude_main=exclude_main))
                    repaired_source = (apply_annotations(repaired_base,
                        {'reason': 'Retain the existing local proof annotations.', 'annotations': owned}, functions)
                        if owned else repaired_base)
                except RepairConflict as exc:
                    repair.update(stop_reason='conflict', conflict=str(exc))
                    logger.info('Agent3 修复与当前编辑冲突，保留最新验证结果：%s', exc)
                    return publish(repair)
            if repaired_source == source:
                repair['stop_reason'] = 'no_change' if iteration == max_iterations else 'continue'
                logger.info('Agent3 第 %s 轮 %s 未生成可应用补丁：%s', iteration, title, decision['reason'])
                history.append({'diagnosis': copy.deepcopy(diagnosis),
                                'decision': copy.deepcopy(decision),
                                'outcome': {'status': 'no_change',
                                            'reason': '建议未产生代码改动，未再次运行验证器。'}})
                saved = publish(repair)
                if repair['stop_reason'] == 'continue':
                    logger.info('下一轮提供本次建议及未改动的实际结果，重新请求修复分类')
                    continue
                return saved
            logger.info('Agent3 第 %s 轮已给出修复，开始 Verus 复验：%s',
                        iteration, decision['reason'])
            path = round_directory / 'verification.rs'
            materialize_output_support(path, repaired_source)
            path.write_bytes(repaired_source.encode('utf-8'))
            if not initial.get('input_modified'):
                write_json(round_directory / 'spec.json', repaired)
            proof_annotations = current_annotations(repaired_source)
            if proof_annotations:
                write_json(round_directory / 'annotations.json', {'annotations': proof_annotations})
            verified = classify_verification(verifier.verify(path, round_directory))
            for key in ('proof_scope', 'program_proved', 'whole_program_requirement_proved',
                        'contracted_functions', 'scope', 'target_function', 'source_lines', 'input_modified',
                        'output_trace', 'excluded_functions', 'verified_functions'):
                if key in initial:
                    verified[key] = copy.deepcopy(initial[key])
            if not initial.get('input_modified'):
                verified['contracted_functions'] = [item['name'] for item in repaired['functions']
                                                    if mask_source(item['contract']).strip()]
                verified['scope'] = ('generated_function_contracts' if verified['contracted_functions']
                                     else 'source_and_spec')
            verified['input_sha256'] = hashlib.sha256(repaired_source.encode('utf-8')).hexdigest()
            log_bytes = (round_directory / 'verification.log').read_bytes()
            # Publish only after a real verifier invocation has returned.
            applied = True
            repair.update(applied=True, last_applied=True)
            if not diagnostic_gate(verified)['eligible']:
                repair['stop_reason'] = verified['status']
            elif iteration == max_iterations:
                repair['stop_reason'] = 'iteration_limit'
            else:
                repair['stop_reason'] = 'continue'
            result = {**verified, 'repair': copy.deepcopy(repair)}
            write_json(round_directory / 'verification.json', result)
            materialize_output_support(directory / 'verification.rs', repaired_source)
            (directory / 'verification.rs').write_bytes(path.read_bytes())
            (directory / 'verification.log').write_bytes(log_bytes)
            if not initial.get('input_modified'):
                write_json(directory / 'spec.json', repaired)
            if proof_annotations:
                write_json(directory / 'annotations.json', {'annotations': proof_annotations})
            else:
                (directory / 'annotations.json').unlink(missing_ok=True)
            write_json(directory / 'verification.json', result)
            current_specification = repaired
            source = repaired_source
            log = log_bytes.decode('utf-8')
            history.append({'diagnosis': copy.deepcopy(diagnosis),
                            'decision': copy.deepcopy(decision),
                            'outcome': {'status': verified['status'], 'reason': verified['reason']}})
            logger.info('Agent3 第 %s 轮复验结果：%s', iteration, verified['status'])
            if repair['stop_reason'] != 'continue':
                return result
        except Exception as exc:
            repair.update(applied=applied, stop_reason='error',
                          error=f'{type(exc).__name__}: {exc}')
            write_json(round_directory / 'error.json',
                       {'status': 'failed', 'error': repair['error']})
            publish(repair)
            raise
    return result
