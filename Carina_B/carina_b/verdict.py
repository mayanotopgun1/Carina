"""Complete, mutually exclusive decision taxonomy for a single Carina_B run.

Every completed or partial analysis is classified into one of the canonical
situations under the Dual Evidence Standard:
  - `consistent`: machine-checked Verus proof (`proved` with complete goal
    binding) AND semantic alignment (`consistent` drift check).
  - `inconsistent`: concrete failing test case on the unmodified Rust program.
  - `unknown`: neither formal alignment proof nor concrete counterexample.
"""
from __future__ import annotations

from typing import Any, Dict, Mapping

VERDICT_LABELS = {
    'consistent': '满足需求（consistent）',
    'inconsistent': '违反需求（inconsistent）',
    'unknown': '未知/待定（unknown）',
}

CASE_LABELS = {
    'case_1_proved_consistent': '① 形式化验证通过，且规约与原需求一致',
    'case_2_proved_counterexample': '② 形式化验证通过，规约偏移引导首轮测试捕获反例',
    'case_3a_refined_counterexample': '③a 形式化验证通过、首轮无反例，Agent7 差集深挖捕获反例',
    'case_3b_refined_consistent': '③b 形式化验证通过、首轮无反例，Agent7 收紧规约重验通过且复核一致',
    'case_3c_refined_unknown': '③c 形式化验证通过、存在偏移但未捕获反例，二次闭环未收敛',
    'case_4_unproved_counterexample': '④ 形式化验证未通过，Best-Effort 定向测试捕获反例',
    'case_5a_unproved_no_counterexample': '⑤a 形式化验证未通过，Best-Effort 定向测试未发现反例',
    'case_5b_unproved_untested': '⑤b 形式化验证未通过或暂不支持，未产生有效证明与反例',
}


def is_case3_candidate(summary: Mapping[str, Any]) -> bool:
    """Return True iff the run landed in Situation ③ and needs Agent7 refinement."""
    verif = summary.get('cheat_verification') or summary.get('verification') or {}
    coverage = verif.get('binding_coverage')
    coverage_ok = (
        not isinstance(coverage, Mapping)
        or (bool(coverage.get('complete', True)) and not coverage.get('unbound'))
    )
    proved = verif.get('status') == 'proved' and coverage_ok
    drift_verdict = (summary.get('drift') or {}).get('verdict')
    test_outcome = (summary.get('test_verification') or {}).get('outcome')
    return bool(proved and drift_verdict != 'consistent' and drift_verdict is not None
                and test_outcome == 'no_counterexample')


def compute_final_verdict(summary: Mapping[str, Any]) -> Dict[str, Any]:
    """Classify an analysis summary into consistent / inconsistent / unknown."""
    base_verif = summary.get('cheat_verification') or summary.get('verification') or {}
    verif_status = base_verif.get('status')
    coverage = base_verif.get('binding_coverage')
    coverage_complete = (
        not isinstance(coverage, Mapping)
        or (bool(coverage.get('complete', True)) and not coverage.get('unbound'))
    )
    all_goals_covered = (
        bool(coverage.get('all_goals_covered', True))
        if isinstance(coverage, Mapping) else True
    )
    base_proved = verif_status == 'proved' and coverage_complete

    drift = summary.get('drift') or {}
    drift_verdict = drift.get('verdict')

    test_verif = summary.get('test_verification') or {}
    test_outcome = test_verif.get('outcome')

    refinement = summary.get('refinement') or {}
    ref_status = refinement.get('status')

    evidence = {
        'initial_verification_status': (summary.get('verification') or {}).get('status'),
        'cheat_verification_status': (summary.get('cheat_verification') or {}).get('status'),
        'effective_proved': base_proved,
        'binding_complete': coverage_complete,
        'all_goals_covered': all_goals_covered,
        'drift_verdict': drift_verdict,
        'test_outcome': test_outcome,
        'refinement_status': ref_status,
    }

    if base_proved:
        if test_outcome == 'counterexample_found':
            category = 'case_2_proved_counterexample'
            verdict = 'inconsistent'
            reason = '演化验证通过，Agent5 识别出规约偏移，Agent6 首轮测试在原程序上捕获真实反例。'
        elif drift_verdict == 'consistent':
            category = 'case_1_proved_consistent'
            verdict = 'consistent'
            reason = 'Verus 证明通过，且 Agent5 审查确认规约与原始需求语义一致。'
        elif ref_status == 'counterexample_found':
            category = 'case_3a_refined_counterexample'
            verdict = 'inconsistent'
            reason = '演化验证通过且首轮测试无反例，Agent7 二轮差集深挖在原程序上捕获真实反例。'
        elif ref_status == 'proved_consistent':
            category = 'case_3b_refined_consistent'
            verdict = 'consistent'
            evidence['effective_proved'] = True
            reason = '演化验证通过且首轮测试无反例，Agent7 锚点收紧规约后重过 Verus 验证并通过 Agent5 一致性复核。'
        else:
            category = 'case_3c_refined_unknown'
            verdict = 'unknown'
            reason = '演化验证通过但规约存在偏移，实证测试未发现反例且二次收紧闭环未能证通对齐，保守判定为未知。'
    else:
        if test_outcome == 'counterexample_found' or ref_status == 'counterexample_found':
            category = 'case_4_unproved_counterexample'
            verdict = 'inconsistent'
            reason = '形式化验证未收敛，但 Best-Effort 偏移分析引导测试在原程序上捕获真实反例。'
        elif test_outcome == 'no_counterexample':
            category = 'case_5a_unproved_no_counterexample'
            verdict = 'unknown'
            reason = '形式化验证未通过，Best-Effort 定向测试亦未发现反例，缺乏证实或证伪硬证据，判定为未知。'
        else:
            category = 'case_5b_unproved_untested'
            verdict = 'unknown'
            reason = f'形式化验证未通过（status={verif_status}），且未产生有效反例实测证据，判定为未知。'

    return {
        'verdict': verdict,
        'verdict_label': VERDICT_LABELS[verdict],
        'category': category,
        'category_label': CASE_LABELS[category],
        'reason': reason,
        'evidence': evidence,
    }


def render_verdict_markdown(
    final_verdict: Mapping[str, Any],
    sample_id: str,
    token_usage: Mapping[str, Any] = None,
    baseline: Mapping[str, Any] = None,
) -> str:
    """Render a concise, user-friendly Chinese audit summary with token usage."""
    ev = final_verdict.get('evidence') or {}
    lines = [
        f'# 最终裁决报告（{sample_id}）',
        '',
        f"- **最终结论**：**{final_verdict.get('verdict_label', final_verdict.get('verdict', ''))}**",
        f"- **归属路径**：{final_verdict.get('category_label', final_verdict.get('category', ''))}（`{final_verdict.get('category', '')}`）",
        f"- **裁决依据**：{final_verdict.get('reason', '')}",
    ]
    if isinstance(baseline, Mapping) and baseline.get('status'):
        lines.append(f"- **数据集标签（仅对照）**：`{baseline.get('status')}`（correctness=`{baseline.get('correctness')}`）")
    lines.extend([
        '',
        '## 阶段证据链',
        '',
        f"- **初验状态**：`{ev.get('initial_verification_status')}`",
        f"- **EX1 演化状态**：`{ev.get('cheat_verification_status')}`",
        f"- **目标绑定完整**：`{ev.get('binding_complete')}`（全目标覆盖：`{ev.get('all_goals_covered')}`）",
        f"- **Agent5 偏移审查**：`{ev.get('drift_verdict')}`",
        f"- **Agent6 首轮测试**：`{ev.get('test_outcome')}`",
        f"- **Agent7 二次闭环**：`{ev.get('refinement_status')}`",
    ])
    if isinstance(token_usage, Mapping) and token_usage.get('calls', 0) > 0:
        cost_part = f"，费用约 **{token_usage['cost']}**" if token_usage.get('cost') else ''
        lines.extend([
            '',
            '## Token 消耗统计',
            '',
            (f"- **总计**：共调用 **{token_usage.get('calls', 0)}** 次，"
             f"总计 **{token_usage.get('total_tokens', 0):,}** tokens"
             f"（输入 {token_usage.get('prompt_tokens', 0):,} / "
             f"输出 {token_usage.get('completion_tokens', 0):,}，"
             f"其中思考 {token_usage.get('reasoning_tokens', 0):,}）{cost_part}"),
            '',
            '| 阶段 | 调用次数 | 输入 Tokens | 输出 Tokens | 其中思考 Tokens | 合计 Tokens | 费用 |',
            '| :--- | :---: | :---: | :---: | :---: | :---: | :---: |',
        ])
        for name, item in (token_usage.get('by_agent') or {}).items():
            lines.append(
                f"| `{name}` | {item.get('calls', 0)} | {item.get('prompt_tokens', 0):,} | "
                f"{item.get('completion_tokens', 0):,} | {item.get('reasoning_tokens', 0):,} | "
                f"{item.get('total_tokens', 0):,} | {item.get('cost', '-')} |"
            )
    lines.append('')
    return '\n'.join(lines)
