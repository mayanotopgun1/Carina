"""Orchestrate Situation-③ bidirectional refinement (Agent7).

Triggered ONLY when:
  1. Effective verification status is `proved` (with complete bindings),
  2. Agent5 drift verdict is not `consistent`, and
  3. Agent6 empirical testing returned `no_counterexample`.

Token-lean two-step loop:
  - Step 1 (1 LLM call, blind to implementation body): Diagnose drift and
    generate 0..6 separating witness tests. If local `rustc` finds a real
    counterexample, short-circuit immediately (`counterexample_found`).
  - Step 2 (up to `max_iterations`, default 1): Warm-start from the proved
    verification unit, tighten the drifted contract back toward the baseline
    requirement, and run Verus. ONLY when Verus succeeds (`proved`) do we run
    Agent4 + Agent5 recheck to confirm semantic alignment (`proved_consistent`).
"""
from __future__ import annotations

import copy
import hashlib
import logging
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from Carina_B.arifact.agent.Agent4_ReqTrans.agent import (
    PROMPT as REQ_TRANS_PROMPT, SCHEMA as REQ_TRANS_SCHEMA, ReqTransAgent,
)
from Carina_B.arifact.agent.Agent5_DriftCheck.agent import (
    PROMPT as DRIFT_PROMPT, SCHEMA as DRIFT_SCHEMA, DriftCheckAgent,
)
from Carina_B.arifact.agent.Agent7_Refine.agent import (
    PROMPT_PLAN, PROMPT_TIGHTEN, SCHEMA_PLAN, SCHEMA_TIGHTEN,
    RefineAgent, validate_plan_response,
)
from Carina_B.arifact.agent.Agent3_ProofRepair.agent import validate_cheat_repair

from .body_guard import extract_function_bodies, replace_and_verify_bodies
from .drift_check import _baseline_req_path, _initial_spec_path, baseline_evidence, render_drift_markdown
from .inventory import SourceError, inspect_source, mask_source
from .output_support import materialize_output_support
from .repair import merge_syntax_repair
from .repair_context import CONTEXT_RESOURCES
from .req_translation import translation_input
from .source_merge import RepairConflict, merge_verification_source
from .storage import checkpoint, read_json, write_json
from .test_execution import execute_test_suite, render_test_report
from .verdict import is_case3_candidate
from .verifier import classify_verification, compose_verus

logger = logging.getLogger(__name__)
progress = logging.getLogger('carina_b.progress')


def _compact_spec_view(view: Mapping[str, Any]) -> List[Dict[str, str]]:
    return [
        {
            'name': fn['name'],
            'signature': fn['signature'],
            'spec': fn['spec'],
            'contract': fn['contract'],
        }
        for fn in view.get('functions', [])
    ]


def _compact_tested_cases(exec_data: Mapping[str, Any]) -> List[Dict[str, str]]:
    compact = []
    for item in exec_data.get('results', [])[:12]:
        entry = {
            'id': str(item.get('id', '')),
            'stdin': str(item.get('stdin', ''))[:160],
            'stdout': str(item.get('stdout', ''))[:160],
        }
        if 'harness_code' in item and isinstance(item['harness_code'], str):
            entry['harness_code'] = item['harness_code'][:240]
        compact.append(entry)
    return compact


def _proved_artifacts(out: Path, summary: Mapping[str, Any]) -> Optional[ tuple ]:
    cheat_verif = summary.get('cheat_verification')
    if isinstance(cheat_verif, Mapping) and cheat_verif.get('status') == 'proved':
        unit = Path(cheat_verif.get('unit', out / 'agent3/EX1/verification.rs'))
        if not unit.is_absolute():
            unit = out / unit
        spec_path = out / 'agent3/EX1/spec.json'
        if unit.is_file() and spec_path.is_file():
            return unit, spec_path, cheat_verif
    verif = summary.get('verification') or {}
    if verif.get('status') == 'proved':
        unit = Path(verif.get('unit', out / 'agent2/verification.rs'))
        if not unit.is_absolute():
            unit = out / unit
        spec_path = _initial_spec_path(out)
        if unit.is_file() and spec_path.is_file():
            return unit, spec_path, verif
    return None


def render_refinement_report(summary: Mapping[str, Any]) -> str:
    status = summary.get('status', 'skipped')
    lines = [
        '# Agent7 双向夹逼精化报告',
        '',
        f"- **执行状态**：`{status}`",
        f"- **结论说明**：{summary.get('reason', '')}",
    ]
    plan = summary.get('plan')
    if isinstance(plan, Mapping):
        lines.extend([
            '',
            '## 1. 偏移成因研判',
            '',
            f"- **诊断类型**：`{plan.get('diagnosis', '')}`",
            f"- **研判摘要**：{plan.get('summary', '')}",
            f"- **收紧指导**：{plan.get('tighten_guidance', '')}",
        ])
    hunt = summary.get('second_pass_tests')
    if isinstance(hunt, Mapping):
        s = hunt.get('summary', {})
        lines.extend([
            '',
            '## 2. 二轮差集反例深挖',
            '',
            f"- **实测结论**：`{hunt.get('outcome', '')}`（共 {s.get('total', 0)} 条，反例 {s.get('counterexamples', 0)} 条）",
            f"- **说明**：{hunt.get('reason', '')}",
        ])
    tighten = summary.get('tighten')
    if isinstance(tighten, Mapping):
        lines.extend([
            '',
            '## 3. 锚点规约收紧与复核',
            '',
            f"- **尝试轮数**：{tighten.get('iterations', 0)} / {tighten.get('max_iterations', 0)}",
            f"- **Verus 状态**：`{tighten.get('verification_status', '')}`",
            f"- **Agent5 复核**：`{tighten.get('recheck_verdict', '')}`",
            f"- **说明**：{tighten.get('reason', '')}",
        ])
    lines.append('')
    return '\n'.join(lines)


def run_refinement(
    out: Path,
    sample_id: str,
    raw_program_code: str,
    verification_base_code: Optional[str],
    summary: Mapping[str, Any],
    verifier: Any,
    client: Any,
    *,
    enabled: bool = True,
    max_iterations: int = 1,
    exclude_main: bool = False,
    stage_generation: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute Situation-③ refinement or record a zero-token skip."""
    out = Path(out).resolve()
    agent7_dir = out / 'agent7'
    agent7_dir.mkdir(parents=True, exist_ok=True)

    def finish(payload: Dict[str, Any]) -> Dict[str, Any]:
        write_json(agent7_dir / 'summary.json', payload)
        (agent7_dir / 'report.md').write_text(render_refinement_report(payload), encoding='utf-8')
        return payload

    if not is_case3_candidate(summary):
        return finish({
            'sample_id': sample_id,
            'status': 'skipped',
            'triggered': False,
            'reason': '当前运行不属于情况 ③（验证通过 + 偏移不一致 + 首轮无反例），无需启动二次闭环。',
        })

    if not enabled:
        return finish({
            'sample_id': sample_id,
            'status': 'skipped',
            'triggered': False,
            'reason': 'refine_enabled = false，跳过情况 ③ 二次闭环。',
        })

    proved_bundle = _proved_artifacts(out, summary)
    if proved_bundle is None:
        return finish({
            'sample_id': sample_id,
            'status': 'unresolved',
            'triggered': True,
            'reason': '缺少已通过验证的锚点源码或规约文件，无法启动收紧闭环。',
        })

    proved_unit_path, proved_spec_path, proved_verif = proved_bundle
    req_data = read_json(_baseline_req_path(out))
    drift_data = read_json(out / 'agent5/drift.json')
    exec_data = read_json(out / 'agent6/execution.json')
    initial_spec_path = _initial_spec_path(out)

    baseline_view = translation_input(initial_spec_path, raw_program_code, out, include_goal_evidence=True)
    proved_view = translation_input(proved_spec_path, raw_program_code, out)

    inspected = inspect_source(raw_program_code)
    mode = 'stdin_stdout' if inspected.get('has_main') else 'function_harness'
    plan_materials: Dict[str, Any] = {
        'mode': mode,
        'original_requirement': str(req_data.get('original_requirement', '')).strip(),
        'requirement': str(req_data.get('requirement', '')).strip(),
        'baseline_spec': _compact_spec_view(baseline_view),
        'proved_spec': _compact_spec_view(proved_view),
        'drift': {
            'summary': drift_data.get('summary', ''),
            'differences': drift_data.get('differences', []),
        },
        'tested_cases': _compact_tested_cases(exec_data),
    }
    if mode == 'function_harness':
        plan_materials['functions'] = [
            {'name': fn['name'], 'signature': fn['signature']}
            for fn in inspected.get('functions', [])
        ]

    raw_identity = getattr(client, 'cache_identity', None)
    llm_identity = (
        raw_identity if isinstance(raw_identity, dict)
        else {'model': str(getattr(client, 'model', 'configured-client'))}
    )
    stage_identity = getattr(type(client), 'cache_identity_for_stage', lambda _client, _stage: llm_identity)
    agent = RefineAgent(client)

    def ckpt(path: Path, inputs: Dict[str, Any], op, resources):
        if stage_generation is not None:
            inputs = {'stage_generation': stage_generation, 'inputs': inputs}
        return checkpoint(out, path, inputs, op, resources)

    logger.info('[Agent7 双向夹逼] Step 1：研判偏移成因并深挖差集反例')
    progress.info('  .. Step 1: 研判偏移并构造二轮差集测试')
    plan = ckpt(
        agent7_dir / 'plan.json',
        {'sample_id': sample_id, 'materials': plan_materials, 'llm': stage_identity(client, 'agent7-plan-hunt')},
        lambda: agent.plan_and_hunt(plan_materials, sample_id),
        [PROMPT_PLAN, SCHEMA_PLAN],
    )
    validate_plan_response(plan, expected_mode=mode)

    hunt_result: Optional[Dict[str, Any]] = None
    if plan['cases']:
        suite = {'sample_id': sample_id, 'mode': mode, 'cases': plan['cases']}
        write_json(agent7_dir / 'tests.json', suite)
        logger.info('[Agent7 双向夹逼] 编译并执行 %d 条二轮差集狙击测试', len(plan['cases']))
        executed = execute_test_suite(raw_program_code, suite)
        hunt_result = {'sample_id': sample_id, **executed}
        write_json(agent7_dir / 'execution.json', hunt_result)
        (agent7_dir / 'test_report.md').write_text(render_test_report(hunt_result), encoding='utf-8')
        if hunt_result.get('outcome') == 'counterexample_found':
            logger.info('[Agent7 双向夹逼] 二轮狙击测试捕获真实反例，实锤 inconsistent！')
            return finish({
                'sample_id': sample_id,
                'status': 'counterexample_found',
                'triggered': True,
                'reason': '二轮差集狙击测试在原程序上捕获真实反例：' + str(hunt_result.get('reason', '')),
                'plan': {
                    'diagnosis': plan['diagnosis'],
                    'summary': plan['summary'],
                    'tighten_guidance': plan['tighten_guidance'],
                },
                'second_pass_tests': {
                    'outcome': hunt_result['outcome'],
                    'reason': hunt_result.get('reason', ''),
                    'summary': hunt_result.get('summary', {}),
                },
            })

    if max_iterations <= 0 or verification_base_code is None:
        return finish({
            'sample_id': sample_id,
            'status': 'unresolved',
            'triggered': True,
            'reason': '二轮未发现反例，且未开启规约收紧重验（refine_iterations=0 或缺少验证基线源码）。',
            'plan': {
                'diagnosis': plan['diagnosis'],
                'summary': plan['summary'],
                'tighten_guidance': plan['tighten_guidance'],
            },
            **({'second_pass_tests': {
                'outcome': hunt_result['outcome'],
                'reason': hunt_result.get('reason', ''),
                'summary': hunt_result.get('summary', {}),
            }} if hunt_result else {}),
        })

    current_source = proved_unit_path.read_text(encoding='utf-8')
    current_spec = read_json(proved_spec_path)
    functions = [group['name'] for group in current_spec.get('functions', [])]
    try:
        clean_base = compose_verus(verification_base_code, current_spec, exclude_main=exclude_main)
        base_bodies = extract_function_bodies(clean_base, functions)
    except (SourceError, ValueError, KeyError, TypeError) as exc:
        return finish({
            'sample_id': sample_id,
            'status': 'unresolved',
            'triggered': True,
            'reason': f'无法建立规约收紧基线：{exc}',
            'plan': {
                'diagnosis': plan['diagnosis'],
                'summary': plan['summary'],
                'tighten_guidance': plan['tighten_guidance'],
            },
        })
    try:
        current_bodies = extract_function_bodies(current_source, functions)
    except SourceError:
        current_bodies = dict(base_bodies)
    feedback_log = (
        '当前锚点源码已通过 Verus 验证，但存在以下需求偏移亟待收紧消除：\n'
        + drift_data.get('summary', '')
    )
    alignment_target = {
        'requirement': str(req_data.get('requirement', '')).strip(),
        'baseline_spec': _compact_spec_view(baseline_view),
        'drift_summary': drift_data.get('summary', ''),
        'differences': drift_data.get('differences', []),
        'tighten_guidance': plan['tighten_guidance'],
    }

    last_verif_status: Optional[str] = None
    last_recheck_verdict: Optional[str] = None
    last_reason = '规约收紧未能在限定轮数内同时通过 Verus 与语义复核。'

    for iteration in range(1, max_iterations + 1):
        round_dir = agent7_dir / 'tighten' / f'round{iteration}'
        round_dir.mkdir(parents=True, exist_ok=True)
        logger.info('[Agent7 双向夹逼] Step 2：锚点规约收紧 第 %d/%d 轮', iteration, max_iterations)
        progress.info('  .. Step 2: 规约收紧 第 %d/%d 轮', iteration, max_iterations)

        decision = ckpt(
            round_dir / 'tighten_decision.json',
            {
                'source': current_source,
                'verification_log': feedback_log,
                'functions': functions,
                'specification': current_spec,
                'alignment_target': alignment_target,
                'iteration': iteration,
                'llm': stage_identity(client, 'agent7-tighten'),
            },
            lambda: agent.tighten_spec(
                current_source, feedback_log, functions,
                f'{sample_id}__tighten_{iteration}',
                current_spec, alignment_target,
                base_bodies=base_bodies,
            ),
            [PROMPT_TIGHTEN, SCHEMA_TIGHTEN, *CONTEXT_RESOURCES],
        )
        validate_cheat_repair(decision, functions, base_bodies=base_bodies)

        spec_patches = [
            {k: v for k, v in fn.items() if k in {'name', 'spec', 'contract', 'attributes'}}
            for fn in decision['functions']
            if any(k in fn for k in ('spec', 'contract', 'attributes'))
        ]
        round_body_patches = {
            fn['name']: fn['body'] for fn in decision['functions'] if 'body' in fn
        }
        tightened_spec = (
            merge_syntax_repair(current_spec, {
                'reason': 'Apply Agent7 tightened specification.',
                'functions': spec_patches,
            })
            if spec_patches else copy.deepcopy(current_spec)
        )
        next_bodies = {**current_bodies, **round_body_patches}
        try:
            fresh_base = compose_verus(verification_base_code, tightened_spec, exclude_main=exclude_main)
            tightened_source = replace_and_verify_bodies(fresh_base, next_bodies, functions)
        except (RepairConflict, SourceError, ValueError) as exc:
            last_reason = f'收紧补丁无法安全合成：{exc}'
            logger.info('[Agent7 双向夹逼] %s', last_reason)
            break

        if tightened_source == current_source and tightened_spec == current_spec:
            last_reason = 'Agent7 未对锚点规约作出实质收紧修改。'
            break

        unit_path = round_dir / 'verification.rs'
        source_bytes = tightened_source.encode('utf-8')
        materialize_output_support(unit_path, tightened_source)
        unit_path.write_bytes(source_bytes)
        spec_out_path = round_dir / 'spec.json'
        write_json(spec_out_path, tightened_spec)

        verified = classify_verification(verifier.verify(unit_path, round_dir))
        verified['input_sha256'] = hashlib.sha256(source_bytes).hexdigest()
        verified['contracted_functions'] = [
            group['name'] for group in tightened_spec.get('functions', [])
            if mask_source(group.get('contract', '')).strip()
        ]
        if 'binding_coverage' in proved_verif:
            verified['binding_coverage'] = copy.deepcopy(proved_verif['binding_coverage'])
        write_json(round_dir / 'verification.json', verified)

        last_verif_status = verified.get('status')
        current_source = tightened_source
        current_spec = tightened_spec
        current_bodies = next_bodies

        if last_verif_status != 'proved' or not verified.get('contracted_functions'):
            log_file = round_dir / 'verification.log'
            feedback_log = log_file.read_text(encoding='utf-8') if log_file.is_file() else verified.get('reason', '')
            last_reason = f'收紧后的规约未通过 Verus 验证（status={last_verif_status}）。'
            continue

        logger.info('[Agent7 双向夹逼] 收紧规约已通过 Verus！开始回译与偏移复核')
        trans_payload = translation_input(spec_out_path, raw_program_code, out)
        recheck_req = ckpt(
            round_dir / 'req_recheck.json',
            {'sample_id': sample_id, 'specification': trans_payload, 'llm': llm_identity},
            lambda: ReqTransAgent(client).run(trans_payload, f'{sample_id}__recheck_{iteration}'),
            [REQ_TRANS_PROMPT, REQ_TRANS_SCHEMA],
        )
        drift_materials = {
            'baseline': {
                'requirement': str(req_data.get('requirement', '')).strip(),
                **baseline_view,
                **baseline_evidence(out, req_data),
            },
            'final': {
                'translated_requirement': recheck_req['requirement'].strip(),
                **translation_input(spec_out_path, raw_program_code, out, include_goal_evidence=True),
            },
        }
        recheck_drift = ckpt(
            round_dir / 'drift_recheck.json',
            {'sample_id': sample_id, 'materials': drift_materials, 'llm': llm_identity},
            lambda: DriftCheckAgent(client).run(drift_materials, f'{sample_id}__recheck_{iteration}'),
            [DRIFT_PROMPT, DRIFT_SCHEMA],
        )
        (round_dir / 'drift_recheck.md').write_text(render_drift_markdown(recheck_drift), encoding='utf-8')
        last_recheck_verdict = recheck_drift.get('verdict')

        if last_recheck_verdict == 'consistent':
            materialize_output_support(agent7_dir / 'verification.rs', tightened_source)
            (agent7_dir / 'verification.rs').write_bytes(source_bytes)
            write_json(agent7_dir / 'spec.json', tightened_spec)
            write_json(agent7_dir / 'verification.json', verified)
            write_json(agent7_dir / 'drift_recheck.json', recheck_drift)
            logger.info('[Agent7 双向夹逼] 收紧规约重验通过且 Agent5 复核一致，成功确证 consistent！')
            return finish({
                'sample_id': sample_id,
                'status': 'proved_consistent',
                'triggered': True,
                'reason': f'第 {iteration} 轮收紧后的规约通过 Verus 验证，且经 Agent4 回译与 Agent5 复核确认与原始需求语义一致。',
                'plan': {
                    'diagnosis': plan['diagnosis'],
                    'summary': plan['summary'],
                    'tighten_guidance': plan['tighten_guidance'],
                },
                **({'second_pass_tests': {
                    'outcome': hunt_result['outcome'],
                    'reason': hunt_result.get('reason', ''),
                    'summary': hunt_result.get('summary', {}),
                }} if hunt_result else {}),
                'tighten': {
                    'iterations': iteration,
                    'max_iterations': max_iterations,
                    'verification_status': 'proved',
                    'recheck_verdict': 'consistent',
                    'unit': 'agent7/verification.rs',
                    'spec': 'agent7/spec.json',
                    'reason': recheck_drift.get('summary', ''),
                },
            })

        last_reason = f'收紧规约虽通过 Verus，但 Agent5 复核仍存在偏移（{recheck_drift.get("summary", "")}）。'
        alignment_target = {
            **alignment_target,
            'drift_summary': recheck_drift.get('summary', ''),
            'differences': recheck_drift.get('differences', []),
        }
        feedback_log = '本轮规约已通过 Verus，但语义复核仍发现残留偏移：\n' + recheck_drift.get('summary', '')

    return finish({
        'sample_id': sample_id,
        'status': 'unresolved',
        'triggered': True,
        'reason': last_reason,
        'plan': {
            'diagnosis': plan['diagnosis'],
            'summary': plan['summary'],
            'tighten_guidance': plan['tighten_guidance'],
        },
        **({'second_pass_tests': {
            'outcome': hunt_result['outcome'],
            'reason': hunt_result.get('reason', ''),
            'summary': hunt_result.get('summary', {}),
        }} if hunt_result else {}),
        'tighten': {
            'iterations': max_iterations,
            'max_iterations': max_iterations,
            'verification_status': last_verif_status,
            'recheck_verdict': last_recheck_verdict,
            'reason': last_reason,
        },
    })
