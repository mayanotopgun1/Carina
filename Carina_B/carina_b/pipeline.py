"""Requirement-driven analysis of whole Rust submissions using an LLM and Verus."""
from __future__ import annotations

import hashlib
import logging
import shutil
import time
from functools import wraps
from pathlib import Path
from typing import Any, Dict, Optional

from .config import config_scope, get_config
from .dataset import Sample, digest
from .inventory import SourceError, extract_function_source, inspect_source, mask_source
from .llm import create_client
from .output_support import materialize_output_support
from .storage import allocate_run, checkpoint, initialize_run, read_json, write_json, validate_checkpoint
from .strategies import (CHEAT_REPAIR, PROOF_CONFIG, SPEC_CORRECTION,
                         PROOF_COMPLETION, OTHER, strategy_code)
from .verifier import classify_verification

AGENTS = Path(__file__).resolve().parents[1] / 'arifact/agent'
logger = logging.getLogger(__name__)
progress = logging.getLogger('carina_b.progress')


def resources(name: str):
    return sorted((AGENTS / name / 'prompt').glob('*'))


def _binding_coverage(specification, abstract):
    """One shared abstract target may bind to one of several source functions."""
    if not isinstance(abstract, dict) or 'contract' not in abstract:
        return None  # Historical runs did not persist abstract targets.
    if any('goals' in group for group in specification.get('functions', [])):
        from .spec_bindings import specification_goals
        targets = specification_goals(abstract)
        bound = {item['id']: [] for item in targets}
        unresolved, outside, excluded = [], [], []
        groups = specification.get('functions', [])
        for target in targets:
            identifier = target['id']
            states = []
            for group in groups:
                record = next((item for item in group.get('goals', [])
                               if item['target'] == identifier), None)
                state = record.get('status') if record else 'unbound'
                states.append(state)
                if state == 'bound':
                    bound[identifier].append(group['name'])
                elif state == 'outside_scope':
                    excluded.append({'target': identifier, 'function': group['name'],
                                     'reason': record.get('reason', ''), 'template': record['template']})
            if not bound[identifier]:
                (outside if states and all(state == 'outside_scope' for state in states)
                 else unresolved).append(identifier)
        in_scope = [identifier for identifier in bound if identifier not in outside]
        complete = bool(in_scope) and not unresolved
        return {'complete': complete, 'all_goals_covered': complete and not outside,
                'scope': 'selected_function_goals', 'bound': bound,
                'unbound': unresolved, 'outside_scope': outside, 'excluded': excluded,
                'reason': '' if in_scope else '当前函数范围内没有已确定的初始验证目标'}
    targets = (['contract'] if mask_source(abstract['contract']).strip() else [])
    targets += ['annotation:' + str(index) for index, _item in
                enumerate(abstract.get('annotations', []))]
    bound = {target: [] for target in targets}
    for group in specification.get('functions', []):
        if not isinstance(group.get('binding'), dict):
            continue
        missing = {item.get('target') for item in group.get('unbound', [])}
        for target in targets:
            if target not in missing:
                bound[target].append(group['name'])
    return {'complete': bool(targets) and all(bound.values()),
            'bound': bound, 'unbound': [target for target in targets if not bound[target]],
            'reason': '' if targets else '初始规约没有声明验证目标'}


def _with_run_config(operation):
    """Keep one configuration across all rounds and stages of an invocation."""
    @wraps(operation)
    def configured(*args, **kwargs):
        with config_scope(get_config()):
            return operation(*args, **kwargs)
    return configured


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


def _agent2_spec_path(out: Path) -> Path:
    """Read the named second round, with support for historical runs."""
    path = out / 'agent2/spec_round2.json'
    return path if path.is_file() else out / 'agent2/spec.json'


def _default_translation_spec_path(out: Path) -> Path:
    """Prefer the latest EX1 repaired specification when present."""
    repaired = out / 'agent3' / CHEAT_REPAIR / 'spec.json'
    return repaired if repaired.is_file() else _agent2_spec_path(out)


def _has_translatable_contract(path: Path) -> bool:
    if not path.is_file():
        return False
    spec = read_json(path)
    functions = spec.get('functions') if isinstance(spec, dict) else None
    return (isinstance(functions, list) and any(
        isinstance(item, dict) and isinstance(item.get('contract'), str)
        and mask_source(item['contract']).strip()
        for item in functions))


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
        'specification': 'agent3/spec.json' if verification_directory == 'agent3' and (out / 'agent3/spec.json').is_file() else _agent2_spec_path(out).relative_to(out).as_posix(),
        'verification_source': verification_directory + '/verification.rs',
        'verification_log': verification_directory + '/verification.log',
    }
    if (out / '.debug/output_trace.json').is_file():
        artifact_paths['output_trace_audit'] = '.debug/output_trace.json'
    if (out / '.debug/verification_scope.json').is_file():
        artifact_paths['verification_scope'] = '.debug/verification_scope.json'
    if (out / '.debug/spec_prune.json').is_file():
        artifact_paths['spec_cleanup'] = '.debug/spec_prune.json'
    if (out / verification_directory / '_carina_output.rs').is_file():
        artifact_paths['output_support_library'] = verification_directory + '/_carina_output.rs'
    if decision is not None:
        artifact_paths['repair_decision'] = decision.relative_to(out).as_posix()
    diagnosis = out / repair['diagnosis'] if isinstance(repair.get('diagnosis'), str) else None
    if diagnosis is None or not diagnosis.is_file():
        # A model classification can finish before the first repair fails.
        # Expose that material without inventing a verification result.
        diagnoses = [path for path in (out / 'agent3').glob('round*/diagnosis.json')
                     if path.parent.name[5:].isdigit()]
        diagnosis = max(diagnoses, key=lambda path: int(path.parent.name[5:])) if diagnoses else None
    if diagnosis is not None:
        artifact_paths['repair_diagnosis'] = diagnosis.relative_to(out).as_posix()
    if verification_directory == 'agent3':
        artifact_paths['initial_verification_log'] = 'agent2/verification.log'
        artifact_paths['proof_annotations'] = 'agent3/annotations.json'
        if (out / 'agent3/spec.json').is_file():
            artifact_paths['initial_specification'] = _agent2_spec_path(out).relative_to(out).as_posix()
    sync_path = out / '.debug/spec_sync/state.json'
    sync_info = read_json(sync_path) if sync_path.is_file() else None
    if verification.get('input_modified'):
        if sync_info and sync_info.get('status') == 'synchronized':
            artifact_paths['generated_specification'] = sync_info['generated_specification']
            verification.setdefault('spec_sync', sync_info)
        else:
            artifact_paths['generated_specification'] = artifact_paths.pop('specification')
    cheat_verification = _cheat_verification(out)
    if cheat_verification is not None:
        cheat_directory = 'agent3/' + (CHEAT_REPAIR if (out / 'agent3' / CHEAT_REPAIR / 'verification.json').is_file() else 'S3')
        artifact_paths.update(cheat_verification_source=cheat_directory + '/verification.rs',
                              cheat_verification_log=cheat_directory + '/verification.log')
        cheat_decision = cheat_verification.get('cheat', {}).get('decision')
        if isinstance(cheat_decision, str):
            artifact_paths['cheat_decision'] = cheat_decision
    if (out / 'agent4/req.json').is_file():
        artifact_paths.update(translated_requirement='agent4/requirement.md',
                              translated_req_json='agent4/req.json')
    if (out / 'agent5/drift.json').is_file():
        artifact_paths.update(drift_report='agent5/drift.md',
                              drift_json='agent5/drift.json')
    if (out / 'agent6/execution.json').is_file():
        artifact_paths.update(test_report='agent6/report.md',
                              test_execution='agent6/execution.json')
    if (out / 'agent6/tests.json').is_file():
        artifact_paths['generated_tests'] = 'agent6/tests.json'
    if (out / 'agent7/summary.json').is_file():
        artifact_paths.update(
            refinement_report='agent7/report.md',
            refinement_summary='agent7/summary.json',
            refinement_tests='agent7/tests.json',
            refinement_execution='agent7/execution.json',
            refinement_verification_source='agent7/verification.rs',
        )
    artifact_paths['verdict_report'] = 'verdict.md'
    # Dataset labels remain in local outputs for inspection and comparison,
    # never in requirement or specification generation requests.
    baseline = read_json(out / '.debug/baseline.json')
    from .token_usage import summarize_token_usage
    token_usage = summarize_token_usage(out)
    summary = {
        'tool': 'Carina_B', 'sample_id': sample.sample_id, 'row': sample.row,
        'final_verdict': {},
        'token_usage': token_usage,
        'dataset_baseline': baseline,
        'verification': verification,
        'artifacts': {},
        'all_paths_correct': None,
    }
    if sample.function:
        summary['target_function'] = sample.function
    if 'cheat' in verification:
        summary['cheat'] = dict(verification['cheat'])
    if cheat_verification is not None:
        summary['cheat_verification'] = cheat_verification
    if (out / 'agent5/drift.json').is_file():
        drift = read_json(out / 'agent5/drift.json')
        summary['drift'] = {
            'verdict': drift.get('verdict'),
            'summary': drift.get('summary', ''),
            'differences': len(drift.get('differences', [])),
            'sources': drift.get('sources', {}),
        }
    if (out / 'agent6/execution.json').is_file():
        test_exec = read_json(out / 'agent6/execution.json')
        summary['test_verification'] = {
            'outcome': test_exec.get('outcome'),
            'reason': test_exec.get('reason', ''),
            'summary': test_exec.get('summary', {}),
        }
    if (out / 'agent7/summary.json').is_file():
        summary['refinement'] = read_json(out / 'agent7/summary.json')
    from .verdict import compute_final_verdict, render_verdict_markdown
    summary['final_verdict'] = compute_final_verdict(summary)
    (out / 'verdict.md').write_text(
        render_verdict_markdown(
            summary['final_verdict'], sample.sample_id,
            token_usage=token_usage, baseline=baseline,
        ),
        encoding='utf-8',
    )
    summary['artifacts'] = {name: path for name, path in artifact_paths.items() if (out / path).is_file()}
    return summary


@_with_run_config
def run_stage(stage: str, sample: Sample, out: Path, client: Optional[Any] = None,
              repair_iterations: Optional[int] = None, cheat: Optional[bool] = None,
              cheat_iterations: Optional[int] = None,
              exclude_main: Optional[bool] = None,
              translation_spec: Optional[Path] = None,
              reuse_completed: bool = False) -> Dict[str, Any]:
    """Persist every completed round before starting dependent work."""
    settings = get_config()
    repair_iterations = settings.repair_iterations if repair_iterations is None else repair_iterations
    cheat = settings.cheat if cheat is None else cheat
    cheat_iterations = settings.cheat_iterations if cheat_iterations is None else cheat_iterations
    if type(repair_iterations) is not int or repair_iterations < 0:
        raise ValueError('修复 iter 必须是非负整数')
    if type(cheat_iterations) is not int or cheat_iterations < 0:
        raise ValueError('作弊修复 iter 必须是非负整数')
    if type(cheat) is not bool:
        raise ValueError('作弊修复开关必须是 true 或 false')
    if type(reuse_completed) is not bool:
        raise ValueError('reuse_completed 必须为 bool')
    if translation_spec is not None and stage not in {'agent4', 'agent5'}:
        raise ValueError('translation_spec 仅用于 agent4 规约回译或 agent5 偏移分析')
    from Carina_B.arifact.agent.Agent1_ReqGen.agent import (
        ReqAgent, PROMPT1 as REQ_PROMPT1, SCHEMA1 as REQ_SCHEMA1)
    from Carina_B.arifact.agent.Agent2_SpecGen.agent import (
        SpecAgent, PROMPT1 as SPEC_PROMPT1, PROMPT2 as SPEC_PROMPT2,
        SCHEMA1 as SPEC_SCHEMA1, SCHEMA2 as SPEC_SCHEMA2)
    from .verifier import RustVerifier, UnsupportedSource, compose_verus, configured_verus_timeout

    verus_timeout = configured_verus_timeout(settings.verus_timeout)
    if stage == 'agent1_round2' and not settings.req_round2_enabled:
        raise ValueError('Agent1 Round2 已冻结；需要运行时请在 run.config 的 [agent1] 中设置 round2_enabled = true')

    out = Path(out).resolve()
    initialize_run(out, sample)
    scope_path = out / '.debug/verification_scope.json'
    stored_scope = read_json(scope_path) if scope_path.is_file() else {}
    inherited_scope = stored_scope.get('mode') == 'non_main_functions'
    explicit_exclude_main = exclude_main
    if exclude_main is None:
        exclude_main = inherited_scope
    if type(exclude_main) is not bool:
        raise ValueError('exclude_main 必须为 bool')
    if stored_scope and exclude_main != inherited_scope:
        raise ValueError('指定 run 的验证范围已经固定，请新建运行来切换范围')
    main_core = None
    scoped_code = sample.code
    if explicit_exclude_main is None and not stored_scope and not sample.function:
        try:
            has_main = inspect_source(sample.code).get('has_main', False)
        except SourceError:
            has_main = False
        if has_main:
            from .function_scope import separate_main
            from .main_lifting import extract_main_core
            try:
                candidate_core = extract_main_core(sample.code)
                candidate_code = candidate_core.source if candidate_core.active else sample.code
                separate_main(candidate_code)
                exclude_main = True
                main_core = candidate_core
                scoped_code = candidate_code
            except SourceError:
                exclude_main = False
    if exclude_main:
        if sample.function:
            raise ValueError('全部非 main 函数与单个 --function 是两种验证范围，请选择一种')
        from .function_scope import separate_main
        from .main_lifting import extract_main_core
        if main_core is None:
            main_core = extract_main_core(sample.code)
        if main_core.active:
            scoped_code = main_core.source
            write_json(out / '.debug/main_core.json', main_core.manifest)
            (out / '.debug/main_core_source.rs').write_text(main_core.source, encoding='utf-8')
        function_scope = separate_main(scoped_code)
        manifest = dict(function_scope.manifest)
        if main_core.active:
            manifest['main_core'] = main_core.manifest
        write_json(scope_path, manifest)
    scope_options = {'exclude_main': True} if exclude_main else {}
    write_json(out / '.debug/execution_settings.json', {
        'agent1': {'round2_enabled': settings.req_round2_enabled},
        'repair': {'iterations': repair_iterations, 'cheat_enabled': cheat,
                   'cheat_iterations': cheat_iterations},
        'refine': {'enabled': settings.refine_enabled,
                   'iterations': settings.refine_iterations},
        'verus': {'timeout': verus_timeout},
    })
    state_path = out / '.debug/stages.json'
    ledger = read_json(state_path) if state_path.is_file() else {}
    previous_stage = ledger.get(stage, {})
    generation = previous_stage.get('generation')
    completed = previous_stage.get('status') == 'complete'
    if previous_stage.get('status') not in {'running', 'failed'}:
        equivalent_stages = {
            'agent1_round1': ('agent1', 'agent1_round2'),
            'agent1_round2': ('agent1',),
            'agent1': ('agent1_round2',),
        }
        completed = completed or any(ledger.get(name, {}).get('status') == 'complete'
                                     for name in equivalent_stages.get(stage, ()))
    if (stage in {'agent1_round1', 'agent1_round2', 'agent1', 'agent2', 'agent4', 'agent5', 'agent6', 'agent7'}
            and completed and not settings.reuse_cache and not reuse_completed):
        generation = str(time.time_ns())
        logger.info('重新运行已完成阶段 %s：不复用本阶段结果', stage)
    ledger[stage] = {'status': 'running', 'started_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
    if generation is not None:
        ledger[stage]['generation'] = generation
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

    def stage_checkpoint(path, inputs, operation, used_resources=(), assemble=None):
        # A fresh completed-stage run gets one generation identity across all
        # its rounds. Retrying a failed round keeps that identity, so it can
        # resume current work without loading an older completed run's round.
        if generation is not None:
            inputs = {'stage_generation': generation, 'inputs': inputs}
        return checkpoint(out, path, inputs, operation, used_resources, assemble=assemble)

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
        if not path.is_file():
            return None
        value = read_json(path)
        return digest(generation_fields(value) if 'requirement' in value else value)

    def generation_fields(result):
        # Agent2 reads the atomic requirement and original source directly;
        # optional Round2 structure/mappings are display material only.
        return {key: result[key] for key in ('sample_id', 'requirement') if key in result}

    def assemble_requirement(result):
        return {**result, 'original_requirement': sample.description,
                'correctness': sample.baseline.get('correctness')}

    def read_requirement():
        path = agent1 / 'req.json'
        if not path.is_file():
            raise ValueError('先运行 agent1，生成 agent1/req.json')
        stored = read_json(path)
        used_resources = (resources('Agent1_ReqGen') if 'functions' in stored
                          else [REQ_PROMPT1, REQ_SCHEMA1])
        req = validate_checkpoint(out, path, used_resources)
        if req.get('sample_id') != sample.sample_id:
            raise ValueError('需求结果与本条提交不对应')
        return req

    def round1():
        prior = old_digest(agent1 / 'req_round1.json')
        path = agent1 / 'req_round1.json'
        inputs = {'sample_id': sample.sample_id, 'description': sample.description, 'llm': llm_identity}

        def generate():
            # Earlier releases included both rounds' resources in the first
            # checkpoint. Migrate a matching legacy checkpoint without a call.
            state = out / '.debug/checkpoints/agent1__req_round1.json.json'
            if generation is None and path.is_file() and state.is_file():
                legacy_resources = resources('Agent1_ReqGen')
                resource_hashes = {str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                                   for p in legacy_resources}
                if read_json(state).get('signature') == digest({'inputs': inputs, 'resources': resource_hashes}):
                    logger.info('迁移已保存的 Agent1 Round1 结果（本次未调用模型）')
                    return validate_checkpoint(out, path, legacy_resources)
            return ReqAgent(client).round1(agent_sample)

        result = stage_checkpoint(path, inputs, generate, [REQ_PROMPT1, REQ_SCHEMA1],
                                  assemble=assemble_requirement)
        if prior is not None and prior != digest(generation_fields(result)):
            invalidate([agent2, agent3, out / 'agent4', out / 'agent5', out / 'agent6', out / 'agent7'])
            for stale in ('req.json', 'requirement.md'):
                (agent1 / stale).unlink(missing_ok=True)
        (agent1 / 'requirement_round1.md').write_text(result['requirement'] + '\n', encoding='utf-8')
        return result

    def round2(first):
        prior = old_digest(agent1 / 'req.json')
        result = stage_checkpoint(agent1 / 'req.json',
                            {'sample': agent_sample, 'round1': generation_fields(first), 'llm': llm_identity},
                            lambda: ReqAgent(client).round2(agent_sample, first), resources('Agent1_ReqGen'),
                            assemble=assemble_requirement)
        if prior is not None and prior != digest(generation_fields(result)):
            invalidate([agent2, agent3, out / 'agent4', out / 'agent5', out / 'agent6', out / 'agent7'])
        (agent1 / 'requirement.md').write_text(result['requirement'] + '\n', encoding='utf-8')
        return result

    def finish_round1(first):
        prior = old_digest(agent1 / 'req.json')
        logger.info('Agent1 Round2 已冻结；仅用第一轮需求在本地拼装 req.json')
        result = stage_checkpoint(agent1 / 'req.json',
                            {'mode': 'round1-only', 'round1': generation_fields(first)},
                            lambda: generation_fields(first), [REQ_PROMPT1, REQ_SCHEMA1],
                            assemble=assemble_requirement)
        if prior is not None and prior != digest(generation_fields(result)):
            invalidate([agent2, agent3, out / 'agent4', out / 'agent5', out / 'agent6', out / 'agent7'])
        (agent1 / 'requirement.md').write_text(result['requirement'] + '\n', encoding='utf-8')
        return result

    def generate_specs(req):
        from .output_lifting import prepare_output_trace
        original = verification_code()
        proof_source = function_scope.proof_source if exclude_main else original
        trace = prepare_output_trace(proof_source)
        binding_source = trace.source if trace.active else scoped_code
        if exclude_main and trace.active and function_scope.main_source:
            binding_source += '\n' + function_scope.main_source
        if trace.active:
            write_json(out / '.debug/output_trace.json', trace.manifest)
            (out / '.debug/output_trace_source.rs').write_text(trace.source, encoding='utf-8')
        agent = SpecAgent(client)
        results = []
        functions = [{'name': item['name'], 'signature': item['signature']}
                     for item in inspect_source(binding_source)['functions']]
        if exclude_main:
            names = {item['name'] for item in function_scope.functions}
            functions = [item for item in functions if item['name'] in names]
        if sample.function:
            functions = [item for item in functions if item['name'] == sample.function]
            if len(functions) != 1:
                raise ValueError('源码中没有唯一对应的目标函数: ' + sample.function)
        first = stage_checkpoint(agent2 / 'spec_round1.json',
                           {'protocol': 'abstract-targets-with-symbols-v2', 'sample_id': sample.sample_id,
                            'requirement': req['requirement'], 'target_functions': functions,
                            'llm': llm_identity},
                           lambda: agent.round1(req, functions=functions), [SPEC_PROMPT1, SPEC_SCHEMA1])
        for function in functions:
            path = out / '.debug/spec_functions' / (function['name'] + '.json')
            result = stage_checkpoint(path,
                                {'protocol': 'direct-body-binding-v4', 'sample_id': req['sample_id'],
                                 'requirement': req['requirement'], 'round1': first,
                                 'function': function, 'source': binding_source,
                                 'output_trace': trace.functions.get(function['name']), 'llm': llm_identity},
                                lambda current=function: agent.round2(
                                    req, current, first, binding_source,
                                    output_trace=trace.functions.get(current['name'])),
                                [SPEC_PROMPT2, SPEC_SCHEMA2,
                                 Path(__file__).with_name('spec_bindings.py'),
                                 Path(__file__).with_name('body_guard.py'),
                                 Path(__file__).with_name('contract_goals.py'),
                                 Path(__file__).with_name('binding_scope.py')])
            results.append(result)
        specification = {'functions': results}
        coverage = _binding_coverage(specification, first)
        if coverage is not None:
            specification['binding_coverage'] = coverage
            if any('goals' in group for group in results):
                logger.info('Round2 对应：%s 项条件已绑定，%s 项范围外，%s 项待对应',
                            sum(bool(names) for names in coverage['bound'].values()),
                            len(coverage.get('outside_scope', [])), len(coverage['unbound']))
        return specification

    def verification_code():
        if not sample.function:
            return scoped_code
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
            try:
                first = validate_checkpoint(out, first_path, [REQ_PROMPT1, REQ_SCHEMA1])
            except ValueError:
                first = validate_checkpoint(out, first_path, resources('Agent1_ReqGen'))
            result = round2(first)
        elif stage == 'agent1':
            first = round1()
            result = round2(first) if settings.req_round2_enabled else finish_round1(first)
            ledger[stage]['round2'] = 'complete' if settings.req_round2_enabled else 'frozen'
        elif stage == 'agent2':
            from .spec_sync_state import reset_spec_sync
            from .spec_history import backup_specification
            from .spec_history_state import current_specification_files, remember_specification_files
            previous_files = current_specification_files(out)
            reset_spec_sync(out)
            invalidate([agent3, out / 'agent4', out / 'agent5', out / 'agent6', out / 'agent7'])
            ledger.pop('agent3', None)
            ledger.pop('agent3_' + CHEAT_REPAIR, None)
            ledger.pop('agent3_S3', None)  # Historical ledger entry.
            req = read_requirement()
            prior = old_digest(_agent2_spec_path(out))
            # Recheck both round checkpoints before assembling the public
            # result, including when a previous aggregate already exists.
            from .output_lifting import OutputTraceUnsupported
            from .verifier import preflight_verus_support
            unsupported_trace = None
            try:
                preflight_crate = (
                    'lib' if sample.function or exclude_main
                    or not inspect_source(sample.code).get('has_main', False)
                    or bool(re.search(r'\b(?:print|println)\s*!', mask_source(verification_code())))
                    else None
                )
                preflight_verus_support(verification_code(), exclude_main=exclude_main,
                                        crate_type=preflight_crate)
                result = generate_specs(req)
            except (OutputTraceUnsupported, UnsupportedSource) as exc:
                unsupported_trace = str(exc)
                result = {'functions': [], 'status': 'unsupported', 'reason': str(exc)}
                logger.warning('预检发现 Verus 暂不支持当前输入，提前终止以节省开销：%s', exc)
                original = verification_code()
                (agent2 / 'verification.rs').write_text(original, encoding='utf-8')
                write_json(out / '.debug/output_trace.json', {
                    'status': 'unsupported', 'reason': str(exc),
                    'verification_sha256': hashlib.sha256(original.encode('utf-8')).hexdigest()})
                write_json(agent2 / 'spec_round2.json', result)
                (agent2 / 'verification.log').write_text(str(exc) + '\n', encoding='utf-8')
            write_json(agent2 / 'spec_round2.json', result)
            (agent2 / 'spec.json').unlink(missing_ok=True)
            if prior is not None and prior != digest(result):
                for stale in ('verification.json', 'verification.log'):
                    (agent2 / stale).unlink(missing_ok=True)
            try:
                if unsupported_trace is not None:
                    raise UnsupportedSource(unsupported_trace)
                unit = compose_verus(verification_code(), result, **scope_options)
                from .spec_bindings import apply_initial_annotations
                unit = apply_initial_annotations(unit, result)
                materialize_output_support(agent2 / 'verification.rs', unit)
                (agent2 / 'verification.rs').write_text(unit, encoding='utf-8')
            except UnsupportedSource as exc:
                fallback = verification_code() if unsupported_trace is not None else sample.code
                (agent2 / 'verification.rs').write_text(fallback, encoding='utf-8')
                (agent2 / 'verification.log').write_text(str(exc) + '\n', encoding='utf-8')
            if previous_files[0] is not None and previous_files[0] != (agent2 / 'verification.rs').read_bytes():
                backup_specification(agent2, *previous_files)
            remember_specification_files(out)
        elif stage == 'agent4':
            invalidate([out / 'agent5', out / 'agent6', out / 'agent7'])
            from Carina_B.arifact.agent.Agent4_ReqTrans.agent import ReqTransAgent
            from .req_translation import translation_input
            spec_path = (Path(translation_spec).expanduser().resolve() if translation_spec is not None
                         else _default_translation_spec_path(out))
            payload = translation_input(spec_path, sample.code, out)
            try:
                source_spec = spec_path.relative_to(out).as_posix()
            except ValueError:
                source_spec = str(spec_path)
            logger.info('回译规约：%s', spec_path)
            agent4 = out / 'agent4'
            result = stage_checkpoint(agent4 / 'req.json',
                                {'sample_id': sample.sample_id, 'source_spec': source_spec,
                                 'specification': payload, 'llm': llm_identity},
                                lambda: ReqTransAgent(client).run(payload, sample.sample_id),
                                resources('Agent4_ReqTrans'),
                                assemble=lambda value: {**value, 'source_spec': source_spec})
            (agent4 / 'requirement.md').write_text(result['requirement'] + '\n', encoding='utf-8')
        elif stage == 'agent5':
            invalidate([out / 'agent6', out / 'agent7'])
            from Carina_B.arifact.agent.Agent5_DriftCheck.agent import DriftCheckAgent
            from .drift_check import drift_input, render_drift_markdown
            materials, sources = drift_input(out, sample.code, final_spec=translation_spec)
            logger.info('分析需求偏移：%s -> %s', sources['initial_spec'], sources['final_spec'])
            agent5 = out / 'agent5'
            result = stage_checkpoint(agent5 / 'drift.json',
                                {'sample_id': sample.sample_id, 'sources': sources,
                                 'materials': materials, 'llm': llm_identity},
                                lambda: DriftCheckAgent(client).run(materials, sample.sample_id),
                                resources('Agent5_DriftCheck'),
                                assemble=lambda value: {**value, 'sources': sources})
            (agent5 / 'drift.md').write_text(render_drift_markdown(result), encoding='utf-8')
        elif stage == 'agent6':
            invalidate([out / 'agent7'])
            from Carina_B.arifact.agent.Agent6_TestGen.agent import TestGenAgent
            from .test_execution import execute_test_suite, render_test_report, test_gen_input
            materials, should_skip = test_gen_input(out, sample.code)
            agent6 = out / 'agent6'
            agent6.mkdir(parents=True, exist_ok=True)
            if should_skip:
                logger.info('Agent5 判定无实质语义偏移，跳过定向测试生成')
                result = {
                    'sample_id': sample.sample_id,
                    'outcome': 'skipped',
                    'mode': materials['mode'],
                    'reason': 'Agent5 判定当前验证范围内无实质语义偏移，无需构造反例测试',
                    'summary': {'total': 0, 'passed': 0, 'counterexamples': 0, 'compile_errors': 0},
                    'results': [],
                }
            else:
                logger.info('生成定向测试用例（模式：%s）', materials['mode'])
                suite = stage_checkpoint(agent6 / 'tests.json',
                                         {'sample_id': sample.sample_id, 'materials': materials,
                                          'llm': llm_identity},
                                         lambda: TestGenAgent(client).run(materials, sample.sample_id),
                                         resources('Agent6_TestGen'))
                logger.info('开始本地编译并执行 %d 条定向测试', len(suite['cases']))
                execution = execute_test_suite(sample.code, suite)
                result = {'sample_id': sample.sample_id, **execution}
            write_json(agent6 / 'execution.json', result)
            (agent6 / 'report.md').write_text(render_test_report(result), encoding='utf-8')
        elif stage == 'agent7':
            invalidate([out / 'agent7'])
            from .refinement import run_refinement
            pre_summary = _summary(sample, out)
            trace_record_path = out / '.debug/output_trace.json'
            trace_record = read_json(trace_record_path) if trace_record_path.is_file() else {}
            lifted_output = bool(trace_record and trace_record.get('status') != 'unsupported')
            verifier = RustVerifier(
                timeout=verus_timeout,
                crate_type='lib' if sample.function or lifted_output
                or not inspect_source(sample.code)['has_main'] else None,
            )
            try:
                base_code = verification_code()
            except SourceError:
                base_code = None
            result = run_refinement(
                out, sample.sample_id, sample.code, base_code, pre_summary, verifier, client,
                enabled=settings.refine_enabled,
                max_iterations=settings.refine_iterations,
                exclude_main=exclude_main,
                stage_generation=generation,
            )
        elif stage == 'verify':
            invalidate([agent3, out / 'agent7'])
            ledger.pop('agent3', None)
            ledger.pop('agent3_' + CHEAT_REPAIR, None)
            ledger.pop('agent3_S3', None)
            write_json(state_path, ledger)
            spec_path = _agent2_spec_path(out)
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
            previous_input_path = out / '.debug/verification_input.rs'
            previous_input = previous_input_path.read_bytes() if previous_input_path.is_file() else None
            if exclude_main:
                from .function_scope import validate_non_main_verification
                validate_non_main_verification(submitted)
            materialize_output_support(out / '.debug/verification_input.rs', submitted)
            code = None
            generated = None
            try:
                code = verification_code()
                generated = compose_verus(code, spec, **scope_options)
                from .spec_bindings import apply_initial_annotations
                try:
                    generated = apply_initial_annotations(generated, spec)
                except (SourceError, ValueError):
                    # Current metadata can describe a user's handwritten proof
                    # site that never existed in the original implementation.
                    # Keep the original generation snapshot for provenance;
                    # the actual edited input is still verified unchanged.
                    saved_generated = out / '.debug/spec_sync/generated_verification.rs'
                    generated = (saved_generated.read_bytes().decode('utf-8')
                                 if saved_generated.is_file() else None)
            except SourceError:
                # A generation baseline can be unavailable while the edited
                # verification file remains a valid input to Verus.
                code = None
            generated_bytes = generated.encode('utf-8') if generated is not None else None
            baseline_path = out / '.debug/spec_sync/generated_verification.rs'
            baseline = baseline_path.read_bytes() if baseline_path.is_file() else generated_bytes
            input_modified = baseline is None or submitted_bytes != baseline
            from .spec_history_state import backup_changed_verification, remember_specification_files
            history = backup_changed_verification(out, submitted_bytes, spec_path,
                                                  previous_source=previous_input if previous_input is not None else baseline)
            if history is not None:
                logger.info('上一版验证代码和规约已备份到：%s', history)
            previous_input_path.write_bytes(submitted_bytes)
            sync_info = None
            if input_modified or submitted_bytes != generated_bytes:
                from .spec_sync_state import synchronize_specification
                if generated_bytes is not None and not baseline_path.is_file():
                    baseline_path.parent.mkdir(parents=True, exist_ok=True)
                    baseline_path.write_bytes(generated_bytes)
                spec, sync_info = synchronize_specification(out, source, submitted, spec_path, spec)
                if sync_info.get('changed'):
                    invalidate([out / 'agent4'])
            if generated_bytes is not None and not baseline_path.is_file():
                baseline_path.parent.mkdir(parents=True, exist_ok=True)
                baseline_path.write_bytes(generated_bytes)
            # Keep every mathematical definition available for later Proof.
            # Recognize a historical automatic cleanup without performing one.
            cleanup_record = out / '.debug/spec_prune.json'
            if input_modified and baseline is not None and cleanup_record.is_file():
                audit = read_json(cleanup_record)
                if audit.get('after_sha256') == hashlib.sha256(submitted_bytes).hexdigest():
                    from .spec_prune import prune_specifications
                    input_modified = submitted != prune_specifications(baseline.decode('utf-8'))[0]
            if any('binding' in group for group in spec.get('functions', [])):
                from .ex1_proofs import proof_context
                try:
                    _sites, actual_annotations = proof_context(
                        submitted, [group['name'] for group in spec['functions']])
                    proof_updated = False
                    for group in spec['functions']:
                        if 'binding' in group:
                            current_annotations = [item for item in actual_annotations
                                                   if item['site'].startswith(group['name'] + '.')]
                            if group.get('annotations') != current_annotations:
                                group['annotations'] = current_annotations
                                proof_updated = True
                    if proof_updated:
                        write_json(spec_path, spec)
                        invalidate([out / 'agent4'])
                except SourceError as exc:
                    logger.warning('Proof 注解同步未完成，继续验证当前源码：%s', exc)
            remember_specification_files(out, spec_path)
            trace_record_path = out / '.debug/output_trace.json'
            trace_record = read_json(trace_record_path) if trace_record_path.is_file() else {}
            lifted_output = bool(trace_record and trace_record.get('status') != 'unsupported')
            verifier = RustVerifier(timeout=verus_timeout,
                                    crate_type='lib' if sample.function or lifted_output
                                    or not inspect_source(sample.code)['has_main'] else None)
            logger.info('开始 Verus 初验：直接验证现有 %s', source)
            if input_modified:
                logger.info('检测到验证文件已有修改，本次结果对应当前编辑版本')
            if (trace_record.get('status') == 'unsupported' and
                    trace_record.get('verification_sha256') == hashlib.sha256(submitted_bytes).hexdigest()):
                (agent2 / 'verification.log').write_text(trace_record['reason'] + '\n', encoding='utf-8')
                result = classify_verification({
                    'status': 'unsupported', 'reason': trace_record['reason'],
                    'unit': str(source), 'log': str(agent2 / 'verification.log'),
                    'command': [], 'returncode': None, 'program_proved': False,
                    'proof_scope': 'output_trace_translation',
                    'counts': {'verified': 0, 'proved': 0, 'errors': 0, 'total': 0}})
                input_modified = False
            else:
                result = verifier.verify(source, agent2)
            result.update(input_sha256=hashlib.sha256(submitted_bytes).hexdigest(),
                          input_modified=input_modified)
            if sync_info is not None:
                result['spec_sync'] = sync_info
            coverage = spec.get('binding_coverage')
            if isinstance(coverage, dict):
                result['binding_coverage'] = coverage
                if coverage.get('outside_scope'):
                    logger.info('当前函数范围外的验证条件：%s 条（已保留排除记录）',
                                len(coverage['outside_scope']))
                if not coverage.get('complete') and result['status'] == 'proved':
                    result.update(status='partial', program_proved=False,
                                  reason='部分初始验证目标尚未完成符号或位置对应：'
                                  + ', '.join(coverage.get('unbound', [])))
            if not input_modified:
                result['contracted_functions'] = [item['name'] for item in spec['functions']
                                                  if mask_source(item['contract']).strip()]
                result['scope'] = 'generated_function_contracts' if result['contracted_functions'] else 'source_and_spec'
            else:
                result.update(proof_scope='edited_verification_unit', scope='edited_verification_unit',
                              program_proved=False)
            result['whole_program_requirement_proved'] = False
            if exclude_main:
                result.update(excluded_functions=['main'] if function_scope.main_source else [],
                              verified_functions=[item['name'] for item in function_scope.functions],
                              proof_scope='non_main_functions' if not input_modified else 'edited_verification_unit')
            if lifted_output:
                result['output_trace'] = {
                    'encoding': 'UTF-8', 'audit': '.debug/output_trace.json',
                    'scope': 'stdout bytes of the selected functions; stdin and I/O failures are outside this proof',
                    'matches_generated_source': not input_modified,
                }
            if sample.function:
                result.update(target_function=sample.function, program_proved=False)
                if not input_modified:
                    selected = next(item for item in inspect_source(sample.code)['functions'] if item['name'] == sample.function)
                    result.update(proof_scope='selected_source_function',
                                  source_lines={'start': selected['start_line'], 'end': selected['end_line']})
            result = classify_verification(result)
            write_json(agent2 / 'verification.json', result)
            from .repair import run_repairs
            from .repair_diagnostics import diagnostic_gate
            gate = diagnostic_gate(result)
            if isinstance(coverage, dict) and not coverage.get('complete'):
                gate.update(eligible=False, category='unbound', reason='初始验证目标尚未完成对应')
            if gate['eligible'] and repair_iterations > 0:
                ledger['agent3'] = {'status': 'running', 'max_iterations': repair_iterations}
                write_json(state_path, ledger)
                try:
                    if client is None:
                        client = create_client(out_dir=out / '.debug')
                    result = classify_verification(run_repairs(
                        out, code, spec, result, verifier, client, sample.sample_id,
                        max_iterations=repair_iterations, **scope_options))
                    repair_status = 'failed' if result['execution_status'] == 'error' else 'complete'
                    ledger['agent3'].update(status=repair_status,
                                            iterations=result['repair'].get('iterations', 0))
                    if result['repair'].get('situation'):
                        ledger['agent3']['situation'] = result['repair']['situation']
                    if repair_status == 'failed':
                        ledger['agent3']['error'] = result['reason']
                    if result['repair']['applied']:
                        write_json(agent3 / 'verification.json', result)
                    else:
                        write_json(agent2 / 'verification.json', result)
                except Exception as exc:
                    ledger['agent3'].update(status='failed', error=f'{type(exc).__name__}: {exc}')
                    raise
            elif gate['eligible']:
                result['repair'] = {'iterations': 0, 'max_iterations': 0,
                                    'applied': False, 'stop_reason': 'disabled'}
                logger.info('修复 iter=0：保留 Verus 初验结果')
                write_json(agent2 / 'verification.json', result)
            elif result['status'] in {'unproved', 'spec_error'}:
                result['repair'] = {'iterations': 0, 'max_iterations': repair_iterations,
                                    'applied': False, 'stop_reason': gate['category']}
                logger.info('未进入自动修复：%s', gate['reason'])
                write_json(agent2 / 'verification.json', result)
            if cheat:
                normal_path = (agent3 if result.get('repair', {}).get('applied') else agent2) / 'verification.json'
                config = {'enabled': True, 'entered': False, 'iterations': 0,
                          'max_iterations': cheat_iterations}
                result['cheat'] = config
                applicable = diagnostic_gate(result)['eligible'] and not (
                    isinstance(coverage, dict) and not coverage.get('complete'))
                if cheat_iterations == 0:
                    config['stop_reason'] = 'disabled'
                elif result.get('repair', {}).get('situation') == OTHER:
                    config['stop_reason'] = 'other'
                    logger.info('PS4 已结束本轮修复，不进入 EX1')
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
                            implementation=sample.code, max_iterations=cheat_iterations,
                            **scope_options)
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


@_with_run_config
def run_pipeline(sample: Sample, out: Optional[Path] = None, client: Optional[Any] = None,
                 repair_iterations: Optional[int] = None, cheat: Optional[bool] = None,
                 cheat_iterations: Optional[int] = None,
                 exclude_main: Optional[bool] = None,
                 include_post_verify: bool = True) -> Dict[str, Any]:
    settings = get_config()
    repair_iterations = settings.repair_iterations if repair_iterations is None else repair_iterations
    cheat = settings.cheat if cheat is None else cheat
    cheat_iterations = settings.cheat_iterations if cheat_iterations is None else cheat_iterations
    if type(repair_iterations) is not int or repair_iterations < 0:
        raise ValueError('修复 iter 必须是非负整数')
    if type(cheat_iterations) is not int or cheat_iterations < 0:
        raise ValueError('作弊修复 iter 必须是非负整数')
    if type(cheat) is not bool:
        raise ValueError('作弊修复开关必须是 true 或 false')
    from .verifier import configured_verus_timeout, discover_verus
    configured_verus_timeout(settings.verus_timeout)
    discover_verus()
    out = Path(out or allocate_run()).resolve()
    initialize_run(out, sample)
    core_stages = ('agent1', 'agent2', 'verify')
    post_stages = ('agent4', 'agent5', 'agent6', 'agent7') if include_post_verify else ()
    required_stages = core_stages + post_stages
    state_path = out / '.debug/stages.json'
    saved_stages = read_json(state_path) if state_path.is_file() else {}
    continuing = (any(name in saved_stages for name in required_stages)
                  and not all(saved_stages.get(name, {}).get('status') == 'complete'
                              for name in required_stages))
    continuation = {'reuse_completed': True} if continuing else {}
    if continuing:
        logger.info('继续未完成流程：保留已完成阶段的结果')
    from .llm import LLMError
    stage_titles = {
        'agent1': '[阶段 1/7] Agent1 需求拆解',
        'agent2': '[阶段 2/7] Agent2 规约生成',
        'verify': '[阶段 3/7] Verus 验证与 EX1',
        'agent4': '[阶段 4/7] Agent4 规约回译',
        'agent5': '[阶段 5/7] Agent5 偏移审查',
        'agent6': '[阶段 6/7] Agent6 定向测试',
        'agent7': '[阶段 7/7] Agent7 二次闭环',
    }
    def _stage_result_text(stage_name: str, out_dir: Path, stage_result: Any) -> str:
        if stage_name == 'agent1':
            return '正常'
        if stage_name == 'agent2':
            if isinstance(stage_result, dict) and stage_result.get('status') == 'unsupported':
                return 'unsupported（' + str(stage_result.get('reason', '')) + '）'
            cov = stage_result.get('binding_coverage') if isinstance(stage_result, dict) else None
            if isinstance(cov, dict) and isinstance(cov.get('bound'), dict):
                bound_n = sum(bool(v) for v in cov['bound'].values())
                unbound_n = len(cov.get('unbound', []))
                return f'正常（已绑定 {bound_n} 项，待对应 {unbound_n} 项）' if unbound_n else f'正常（已绑定 {bound_n} 项）'
            return '正常'
        if stage_name == 'verify':
            if isinstance(stage_result, dict):
                init_st = stage_result.get('status', 'unknown')
                cheat_path = out_dir / 'agent3/EX1/verification.json'
                if cheat_path.is_file():
                    cheat_st = read_json(cheat_path).get('status', 'unknown')
                    return f'初验 {init_st} → EX1 最终 {cheat_st}'
                return f'初验 {init_st}'
            return '完成'
        if stage_name == 'agent4':
            return '正常'
        if stage_name == 'agent5':
            if isinstance(stage_result, dict):
                verdict = stage_result.get('verdict', 'unknown')
                diffs = len(stage_result.get('differences', []))
                return f'{verdict}（差异 {diffs} 项）'
            return '正常'
        if stage_name == 'agent6':
            if isinstance(stage_result, dict):
                outcome = stage_result.get('outcome', 'unknown')
                summary = stage_result.get('summary') or {}
                total = summary.get('total', 0)
                ce = summary.get('counterexamples', 0)
                if outcome == 'skipped':
                    return 'skipped'
                if outcome == 'counterexample_found':
                    return f'counterexample_found（反例 {ce}/{total}）'
                if total:
                    return f'{outcome}（通过 {summary.get("passed", 0)}/{total}）'
                return str(outcome)
            return '正常'
        if stage_name == 'agent7':
            if isinstance(stage_result, dict):
                return str(stage_result.get('status', 'unknown'))
            return '正常'
        return '完成'

    for stage in core_stages:
        progress.info('%s ...', stage_titles[stage])
        try:
            stage_res = run_stage(stage, sample, out, client, repair_iterations=repair_iterations,
                                  cheat=cheat, cheat_iterations=cheat_iterations, exclude_main=exclude_main,
                                  **continuation)
            progress.info('  -> %s', _stage_result_text(stage, out, stage_res))
        except LLMError as exc:
            if stage == 'verify' and post_stages and (out / 'agent2/verification.json').is_file():
                logger.warning('EX1 修复阶段出现模型格式或请求异常，按 Best-Effort 保留已有规约继续后续阶段：%s', exc)
                progress.info('  -> EX1 异常（按 Best-Effort 继续后续阶段）')
            else:
                progress.info('  -> 失败: %s', exc)
                raise
    if post_stages:
        mid_summary = _summary(sample, out)
        verify_failed = _execution_failed({
            **mid_summary['verification'],
            'cheat_verification': mid_summary.get('cheat_verification'),
        })
        latest_spec = _default_translation_spec_path(out)
        if verify_failed:
            logger.info('验证阶段出现工具执行异常，跳过 agent4/agent5/agent6')
            progress.info('[阶段 4-7] 跳过（验证阶段执行异常）')
        elif not _has_translatable_contract(latest_spec):
            logger.info('当前无可回译的函数合约，跳过 agent4/agent5/agent6')
            progress.info('[阶段 4-7] 跳过（无可回译的函数合约）')
        else:
            # Best-Effort: even if Verus/EX1 did not reach proved, still
            # back-translate the latest spec, analyze drift, and run Agent6 tests.
            for stage in post_stages:
                progress.info('%s ...', stage_titles[stage])
                stage_res = run_stage(stage, sample, out, client, exclude_main=exclude_main,
                                      **continuation)
                progress.info('  -> %s', _stage_result_text(stage, out, stage_res))
    result = _summary(sample, out)
    result.update(run_status='failed' if _execution_failed({**result['verification'],
                  'cheat_verification': result.get('cheat_verification')}) else 'complete', run=str(out))
    write_json(out / 'result.json', result)
    return result
