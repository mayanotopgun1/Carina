"""Requirement-driven analysis of whole Rust submissions using an LLM and Verus."""
from __future__ import annotations

import os
import hashlib
import logging
import shutil
import time
from pathlib import Path
from typing import Any, Dict, Optional

from .dataset import Sample, digest
from .inventory import SourceError, extract_function_source, inspect_source, mask_source
from .llm import create_client
from .storage import allocate_run, checkpoint, initialize_run, read_json, write_json, validate_checkpoint
from .strategies import (CHEAT_REPAIR, PROOF_CONFIG, SPEC_CORRECTION,
                         PROOF_COMPLETION, strategy_code)
from .verifier import classify_verification

AGENTS = Path(__file__).resolve().parents[1] / 'arifact/agent'
logger = logging.getLogger(__name__)


def resources(name: str):
    return sorted((AGENTS / name / 'prompt').glob('*'))


def _cheat_verification(out: Path) -> Optional[Dict[str, Any]]:
    for name in (CHEAT_REPAIR, 'S3'):
        path = out / 'agent3' / name / 'verification.json'
        if path.is_file():
            recorded = read_json(path)
            # A no-op or a merge conflict is a repair decision, not a new proof.
            if recorded.get('cheat', {}).get('applied'):
                return classify_verification(recorded)
    return None


def _execution_failed(verification: Dict[str, Any]) -> bool:
    cheat = verification.get('cheat_verification')
    return (verification.get('execution_status') == 'error'
            or isinstance(cheat, dict) and cheat.get('execution_status') == 'error')


def _summary(sample: Sample, out: Path) -> Dict[str, Any]:
    verification_directory = 'agent3' if (out / 'agent3/verification.json').is_file() else 'agent2'
    verification_path = out / verification_directory / 'verification.json'
    verification = classify_verification(read_json(verification_path)) if verification_path.is_file() else {'status': 'not-run'}
    repair = dict(verification.get('repair', {}))
    decision = out / repair['decision'] if isinstance(repair.get('decision'), str) else None
    if decision is None or not decision.is_file():
        # Historical single-repair runs may have no explicit decision index.
        decisions = sorted((out / 'agent3').glob('repair_*.json'))
        decision = decisions[-1] if decisions else None
    if decision is not None and verification_path.is_file():
        repair['decision'] = decision.relative_to(out).as_posix()
        repair.setdefault('applied', verification_directory == 'agent3')
        situation = decision.stem[len('repair_'):]
        if strategy_code(situation) in {PROOF_CONFIG, SPEC_CORRECTION, PROOF_COMPLETION} and 'situation' not in repair:
            repair['situation'] = strategy_code(situation)
        verification['repair'] = repair
    artifact_paths = {
        'requirement': 'agent1/requirement.md', 'req_json': 'agent1/req.json',
        'specification': 'agent3/spec.json' if verification_directory == 'agent3' and (out / 'agent3/spec.json').is_file() else 'agent2/spec.json',
        'verification_source': verification_directory + '/verification.rs',
        'verification_log': verification_directory + '/verification.log',
    }
    if decision is not None:
        artifact_paths['repair_decision'] = decision.relative_to(out).as_posix()
    if verification_directory == 'agent3':
        artifact_paths['initial_verification_log'] = 'agent2/verification.log'
        artifact_paths['proof_annotations'] = 'agent3/annotations.json'
        if (out / 'agent3/spec.json').is_file():
            artifact_paths['initial_specification'] = 'agent2/spec.json'
    if verification.get('input_modified'):
        artifact_paths['generated_specification'] = artifact_paths.pop('specification')
    cheat_verification = _cheat_verification(out)
    if cheat_verification is not None:
        cheat_directory = 'agent3/' + (CHEAT_REPAIR if (out / 'agent3' / CHEAT_REPAIR / 'verification.json').is_file() else 'S3')
        artifact_paths.update(cheat_verification_source=cheat_directory + '/verification.rs',
                              cheat_verification_log=cheat_directory + '/verification.log')
        cheat_decision = cheat_verification.get('cheat', {}).get('decision')
        if isinstance(cheat_decision, str):
            artifact_paths['cheat_decision'] = cheat_decision
    # Dataset labels remain in local outputs for inspection and comparison,
    # never in requirement or specification generation requests.
    summary = {
        'tool': 'Carina_B', 'sample_id': sample.sample_id, 'row': sample.row,
        'verification': verification,
        'dataset_baseline': read_json(out / '.debug/baseline.json'),
        'artifacts': {name: path for name, path in artifact_paths.items() if (out / path).is_file()},
        'all_paths_correct': None,
    }
    if sample.function:
        summary['target_function'] = sample.function
    if 'cheat' in verification:
        summary['cheat'] = dict(verification['cheat'])
    if cheat_verification is not None:
        summary['cheat_verification'] = cheat_verification
    return summary


def run_stage(stage: str, sample: Sample, out: Path, client: Optional[Any] = None,
              repair_iterations: int = 3, cheat: bool = False,
              cheat_iterations: int = 2) -> Dict[str, Any]:
    """Persist every completed round before starting dependent work."""
    if type(repair_iterations) is not int or repair_iterations < 0:
        raise ValueError('修复 iter 必须是非负整数')
    if type(cheat_iterations) is not int or cheat_iterations < 0:
        raise ValueError('作弊修复 iter 必须是非负整数')
    from Carina_B.arifact.agent.Agent1_ReqGen.agent import ReqAgent
    from Carina_B.arifact.agent.Agent2_SpecGen.agent import SpecAgent
    from .verifier import RustVerifier, UnsupportedSource, compose_verus

    out = Path(out).resolve()
    initialize_run(out, sample)
    state_path = out / '.debug/stages.json'
    ledger = read_json(state_path) if state_path.is_file() else {}
    ledger[stage] = {'status': 'running', 'started_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
    write_json(state_path, ledger)
    if client is None and stage != 'verify':
        client = create_client(out_dir=out / '.debug')
    agent_sample = sample.agent_input()
    llm_identity = getattr(client, 'cache_identity',
                           {'model': str(getattr(client, 'model', 'configured-client'))})
    agent1 = out / 'agent1'
    agent2 = out / 'agent2'
    agent3 = out / 'agent3'
    for directory in (agent1, agent2):
        directory.mkdir(exist_ok=True)

    def invalidate(directories):
        """Remove superseded public outputs; preserve their evidence in debug."""
        for directory in directories:
            if not directory.exists() or not any(directory.iterdir()):
                continue
            backup = out / '.debug/superseded' / (str(time.time_ns()) + '_' + directory.name)
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(directory), str(backup))
            directory.mkdir()

    def old_digest(path):
        return digest(generation_fields(read_json(path))) if path.is_file() else None

    def generation_fields(result):
        return {key: value for key, value in result.items()
                if key not in {'original_requirement', 'correctness'}}

    def assemble_requirement(result):
        return {**result, 'original_requirement': sample.description,
                'correctness': sample.baseline.get('correctness')}

    def read_requirement():
        path = agent1 / 'req.json'
        if not path.is_file():
            raise ValueError('先运行 agent1，生成 agent1/req.json')
        req = validate_checkpoint(out, path, resources('Agent1_ReqGen'))
        if req.get('sample_id') != sample.sample_id:
            raise ValueError('需求结果与本条提交不对应')
        return req

    def round1():
        prior = old_digest(agent1 / 'req_round1.json')
        result = checkpoint(out, agent1 / 'req_round1.json',
                            {'sample_id': sample.sample_id, 'description': sample.description, 'llm': llm_identity},
                            lambda: ReqAgent(client).round1(agent_sample), resources('Agent1_ReqGen'),
                            assemble=assemble_requirement)
        if prior is not None and prior != digest(generation_fields(result)):
            invalidate([agent2, agent3])
            for stale in ('req.json', 'requirement.md'):
                (agent1 / stale).unlink(missing_ok=True)
        (agent1 / 'requirement_round1.md').write_text(result['requirement'] + '\n', encoding='utf-8')
        return result

    def round2(first):
        prior = old_digest(agent1 / 'req.json')
        result = checkpoint(out, agent1 / 'req.json',
                            {'sample': agent_sample, 'round1': generation_fields(first), 'llm': llm_identity},
                            lambda: ReqAgent(client).round2(agent_sample, first), resources('Agent1_ReqGen'),
                            assemble=assemble_requirement)
        if prior is not None and prior != digest(generation_fields(result)):
            invalidate([agent2, agent3])
        (agent1 / 'requirement.md').write_text(result['requirement'] + '\n', encoding='utf-8')
        return result

    def generate_specs(req):
        agent = SpecAgent(client)
        results = []
        functions = req['functions']
        if sample.function:
            functions = [item for item in functions if item['name'] == sample.function]
            if len(functions) != 1:
                raise ValueError('需求分析结果没有唯一对应的目标函数: ' + sample.function)
        for function in functions:
            path = out / '.debug/spec_functions' / (function['name'] + '.json')
            result = checkpoint(out, path,
                                {'sample_id': req['sample_id'], 'requirement': req['requirement'],
                                 'function': function, 'llm': llm_identity},
                                lambda current=function: agent.run_function(req, current),
                                resources('Agent2_SpecGen'))
            results.append(result)
        return {'functions': results}

    def verification_code():
        if not sample.function:
            return sample.code
        source = extract_function_source(sample.code, sample.function)
        (out / '.debug/target_function.rs').write_text(source, encoding='utf-8')
        return source

    try:
        if stage == 'agent1_round1':
            result = round1()
        elif stage == 'agent1_round2':
            first_path = agent1 / 'req_round1.json'
            if not first_path.is_file():
                raise ValueError('先运行 agent1_round1，生成第一轮需求')
            result = round2(validate_checkpoint(out, first_path, resources('Agent1_ReqGen')))
        elif stage == 'agent1':
            result = round2(round1())
        elif stage == 'agent2':
            invalidate([agent3])
            ledger.pop('agent3', None)
            ledger.pop('agent3_' + CHEAT_REPAIR, None)
            ledger.pop('agent3_S3', None)  # Historical ledger entry.
            req = read_requirement()
            prior = old_digest(agent2 / 'spec.json')
            result = checkpoint(out, agent2 / 'spec.json',
                                {'requirement': generation_fields(req), 'llm': llm_identity},
                                lambda: generate_specs(req), resources('Agent2_SpecGen'))
            if prior is not None and prior != digest(result):
                for stale in ('verification.json', 'verification.log'):
                    (agent2 / stale).unlink(missing_ok=True)
            try:
                (agent2 / 'verification.rs').write_text(compose_verus(verification_code(), result), encoding='utf-8')
            except UnsupportedSource as exc:
                (agent2 / 'verification.rs').write_text(sample.code, encoding='utf-8')
                (agent2 / 'verification.log').write_text(str(exc) + '\n', encoding='utf-8')
        elif stage == 'verify':
            invalidate([agent3])
            ledger.pop('agent3', None)
            ledger.pop('agent3_' + CHEAT_REPAIR, None)
            ledger.pop('agent3_S3', None)
            write_json(state_path, ledger)
            spec_path = agent2 / 'spec.json'
            if not spec_path.is_file():
                raise ValueError('先运行 agent2，生成 Verus 规约')
            # Verification consumes the saved Rust file.  Generation resources
            # and checkpoints describe its origin, rather than replacing edits.
            spec = read_json(spec_path)
            source = agent2 / 'verification.rs'
            if not source.is_file():
                raise ValueError('验证文件不存在，请先运行 agent2 生成 agent2/verification.rs')
            submitted_bytes = source.read_bytes()
            submitted = submitted_bytes.decode('utf-8')
            (out / '.debug/verification_input.rs').write_bytes(submitted_bytes)
            code = None
            generated = None
            try:
                code = verification_code()
                generated = compose_verus(code, spec)
            except SourceError:
                # A generation baseline can be unavailable while the edited
                # verification file remains a valid input to Verus.
                code = None
            input_modified = generated is None or submitted_bytes != generated.encode('utf-8')
            verifier = RustVerifier(timeout=float(os.environ.get('CARINA_VERUS_TIMEOUT', '120')),
                                    crate_type='lib' if sample.function else None)
            logger.info('开始 Verus 初验：直接验证现有 %s', source)
            if input_modified:
                logger.info('检测到验证文件已有修改，本次结果对应当前编辑版本')
            result = verifier.verify(source, agent2)
            result.update(input_sha256=hashlib.sha256(submitted_bytes).hexdigest(),
                          input_modified=input_modified)
            if not input_modified:
                result['contracted_functions'] = [item['name'] for item in spec['functions']
                                                  if mask_source(item['contract']).strip()]
                result['scope'] = 'generated_function_contracts' if result['contracted_functions'] else 'source_and_spec'
            else:
                result.update(proof_scope='edited_verification_unit', scope='edited_verification_unit',
                              program_proved=False)
            result['whole_program_requirement_proved'] = False
            if sample.function:
                result.update(target_function=sample.function, program_proved=False)
                if not input_modified:
                    selected = next(item for item in inspect_source(sample.code)['functions'] if item['name'] == sample.function)
                    result.update(proof_scope='selected_source_function',
                                  source_lines={'start': selected['start_line'], 'end': selected['end_line']})
            result = classify_verification(result)
            write_json(agent2 / 'verification.json', result)
            from .repair import run_repairs, repair_situation
            situation = repair_situation(result, submitted)
            if situation is not None and repair_iterations > 0:
                ledger['agent3'] = {'status': 'running', 'situation': situation,
                                    'max_iterations': repair_iterations}
                write_json(state_path, ledger)
                try:
                    if client is None:
                        client = create_client(out_dir=out / '.debug')
                    result = classify_verification(run_repairs(
                        out, code, spec, result, verifier, client, sample.sample_id,
                        max_iterations=repair_iterations))
                    repair_status = 'failed' if result['execution_status'] == 'error' else 'complete'
                    ledger['agent3'].update(status=repair_status,
                                            situation=result['repair'].get('situation', situation),
                                            iterations=result['repair'].get('iterations', 0))
                    if repair_status == 'failed':
                        ledger['agent3']['error'] = result['reason']
                    if result['repair']['applied']:
                        write_json(agent3 / 'verification.json', result)
                    else:
                        write_json(agent2 / 'verification.json', result)
                except Exception as exc:
                    ledger['agent3'].update(status='failed', error=f'{type(exc).__name__}: {exc}')
                    raise
            elif situation is not None:
                result['repair'] = {'iterations': 0, 'max_iterations': 0,
                                    'applied': False, 'stop_reason': 'disabled'}
                logger.info('修复 iter=0：保留 Verus 初验结果')
                write_json(agent2 / 'verification.json', result)
            if cheat:
                normal_path = (agent3 if result.get('repair', {}).get('applied') else agent2) / 'verification.json'
                config = {'enabled': True, 'entered': False, 'iterations': 0,
                          'max_iterations': cheat_iterations}
                result['cheat'] = config
                applicable = repair_situation(result) is not None and result['execution_status'] == 'complete'
                if cheat_iterations == 0:
                    config['stop_reason'] = 'disabled'
                elif not applicable:
                    config['stop_reason'] = 'normal_proved' if result['status'] == 'proved' else 'not_applicable'
                else:
                    from .cheat_repair import run_cheat_repairs
                    config.update(entered=True, stop_reason='running')
                    ledger['agent3_' + CHEAT_REPAIR] = {'status': 'running', 'max_iterations': cheat_iterations}
                    write_json(state_path, ledger)
                    write_json(normal_path, result)
                    try:
                        if client is None:
                            client = create_client(out_dir=out / '.debug')
                        cheating = run_cheat_repairs(
                            out, code, spec, result, verifier, client, sample.sample_id,
                            implementation=sample.code, max_iterations=cheat_iterations)
                        details = cheating['cheat']
                        config.update(iterations=details.get('iterations', 0),
                                      stop_reason=details['stop_reason'])
                        failed = cheating.get('execution_status') == 'error'
                        ledger['agent3_' + CHEAT_REPAIR].update(status='failed' if failed else 'complete',
                                                    iterations=config['iterations'])
                        if failed:
                            ledger['agent3_' + CHEAT_REPAIR]['error'] = cheating['reason']
                    except Exception as exc:
                        saved_path = agent3 / CHEAT_REPAIR / 'repair_status.json'
                        details = read_json(saved_path).get('cheat', {}) if saved_path.is_file() else {}
                        config.update(iterations=details.get('iterations', 0), stop_reason='error')
                        ledger['agent3_' + CHEAT_REPAIR].update(status='failed', iterations=config['iterations'],
                                                    error=f'{type(exc).__name__}: {exc}')
                        raise
                    finally:
                        # Experimental repair never replaces normal evidence.
                        write_json(normal_path, result)
                    if details.get('applied'):
                        result = {**result, 'cheat_verification': classify_verification(cheating)}
                write_json(normal_path, {key: value for key, value in result.items()
                                         if key != 'cheat_verification'})
        else:
            raise ValueError(f'未知阶段: {stage}')
        stage_status = 'failed' if stage == 'verify' and _execution_failed(result) else 'complete'
        ledger[stage].update(status=stage_status)
        if stage_status == 'failed':
            ledger[stage]['error'] = (result.get('cheat_verification') or result)['reason']
        write_json(state_path, ledger)
        summary = _summary(sample, out)
        summary.update(run_status=stage_status if stage == 'verify' else 'partial', last_stage=stage)
        write_json(out / 'result.json', summary)
        return result
    except Exception as exc:
        ledger[stage].update(status='failed', error=f'{type(exc).__name__}: {exc}')
        write_json(state_path, ledger)
        summary = _summary(sample, out)
        summary.update(run_status='failed', last_stage=stage, error=ledger[stage]['error'])
        write_json(out / 'result.json', summary)
        raise


def run_pipeline(sample: Sample, out: Optional[Path] = None, client: Optional[Any] = None,
                 repair_iterations: int = 3, cheat: bool = False,
                 cheat_iterations: int = 2) -> Dict[str, Any]:
    if type(repair_iterations) is not int or repair_iterations < 0:
        raise ValueError('修复 iter 必须是非负整数')
    if type(cheat_iterations) is not int or cheat_iterations < 0:
        raise ValueError('作弊修复 iter 必须是非负整数')
    out = Path(out or allocate_run()).resolve()
    initialize_run(out, sample)
    for stage in ('agent1', 'agent2', 'verify'):
        run_stage(stage, sample, out, client, repair_iterations=repair_iterations,
                  cheat=cheat, cheat_iterations=cheat_iterations)
    result = _summary(sample, out)
    result.update(run_status='failed' if _execution_failed({**result['verification'],
                  'cheat_verification': result.get('cheat_verification')}) else 'complete', run=str(out))
    write_json(out / 'result.json', result)
    return result
