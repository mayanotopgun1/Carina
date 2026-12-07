"""Prepare baseline/final materials and markdown reports for Agent5 drift analysis."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

from .req_translation import translation_input
from .storage import read_json

_VERDICT_LABELS = {
    'consistent': '基本一致（consistent）',
    'inconsistent': '存在不一致（inconsistent）',
    'uncertain': '暂不确定（uncertain）',
}

_CATEGORY_LABELS = {
    'precondition_strengthened': '前置条件收紧',
    'postcondition_weakened': '后置条件弱化',
    'condition_omitted': '条件/分支遗漏',
    'algorithm_mismatch': '核心算法/计算逻辑不一致',
    'other_drift': '其他语义偏移',
}

_CAUSE_LABELS = {
    'implementation_bug': '疑似实现错误',
    'spec_limitation': '规约表达局限',
    'scope_exclusion': '验证范围外排除',
    'unclear': '暂难判定',
}


def _relative(path: Path, out: Path) -> str:
    try:
        return path.relative_to(out).as_posix()
    except ValueError:
        return str(path)


def _baseline_req_path(out: Path) -> Path:
    for relative in ('agent1/req.json', 'agent1/req_round1.json'):
        candidate = out / relative
        if candidate.is_file():
            return candidate
    raise ValueError('缺少初始需求文件，请先运行 agent1')


def _initial_spec_path(out: Path) -> Path:
    for relative in (
        '.debug/spec_sync/generated_spec_round2.json',
        '.debug/spec_sync/generated_spec.json',
        'agent2/spec_round2.json',
        'agent2/spec.json',
    ):
        candidate = out / relative
        if candidate.is_file():
            return candidate
    raise ValueError('缺少初始规约文件，请先运行 agent2')


def _initial_round1_path(out: Path) -> Optional[Path]:
    for relative in ('.debug/spec_sync/generated_spec_round1.json', 'agent2/spec_round1.json'):
        path = out / relative
        if path.is_file():
            return path
    return None


def round1_spec_view(value: Any) -> Dict[str, Any]:
    """Project the original abstract specification onto its audit fields."""
    if not isinstance(value, Mapping) or not all(isinstance(value.get(key), str)
                                                for key in ('spec', 'contract')):
        return {}
    view = {key: value[key] for key in ('spec', 'contract')}
    for field, keys in (('concept_mapping', ('concept', 'spec_symbols')),
                        ('annotations', ('kind', 'text', 'description'))):
        entries = value.get(field)
        if isinstance(entries, list):
            view[field] = [{key: entry[key] for key in keys if key in entry}
                           for entry in entries if isinstance(entry, Mapping)]
    return view


def baseline_evidence(out: Path, req_data: Mapping[str, Any]) -> Dict[str, Any]:
    """Keep the original prompt and pre-binding contract beside the Round2 baseline."""
    evidence: Dict[str, Any] = {}
    original = req_data.get('original_requirement')
    if isinstance(original, str) and original.strip():
        evidence['original_requirement'] = original.strip()
    round1_path = _initial_round1_path(out)
    if round1_path is not None:
        view = round1_spec_view(read_json(round1_path))
        if view:
            evidence['round1_spec'] = view
    return evidence


def _resolve_final_spec_path(out: Path, translated: Mapping[str, Any],
                             explicit: Optional[Path]) -> Path:
    if explicit is not None:
        return Path(explicit).expanduser().resolve()
    recorded = translated.get('source_spec')
    if isinstance(recorded, str) and recorded.strip():
        candidate = Path(recorded)
        if not candidate.is_absolute():
            candidate = out / candidate
        candidate = candidate.resolve()
        if candidate.is_file():
            return candidate
    ex1 = out / 'agent3/EX1/spec.json'
    if ex1.is_file():
        return ex1.resolve()
    return _initial_spec_path(out).resolve()


def drift_input(out: Path, code: str,
                final_spec: Optional[Path] = None) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """Build baseline/final materials without leaking implementation bodies or labels."""
    out = Path(out).resolve()
    req_path = _baseline_req_path(out)
    req_data = read_json(req_path)
    requirement = req_data.get('requirement') if isinstance(req_data, dict) else None
    if not isinstance(requirement, str) or not requirement.strip():
        raise ValueError('初始需求文件缺少 requirement：' + str(req_path))

    translated_path = out / 'agent4/req.json'
    if not translated_path.is_file():
        raise ValueError('缺少回译需求文件，请先运行 agent4：' + str(translated_path))
    translated_data = read_json(translated_path)
    translated_req = translated_data.get('requirement') if isinstance(translated_data, dict) else None
    if not isinstance(translated_req, str) or not translated_req.strip():
        raise ValueError('回译需求文件缺少 requirement：' + str(translated_path))

    initial_path = _initial_spec_path(out).resolve()
    final_path = _resolve_final_spec_path(out, translated_data, final_spec)
    if not final_path.is_file():
        raise ValueError('最终规约文件不存在：' + str(final_path))

    initial_view = translation_input(initial_path, code, out, include_goal_evidence=True)
    final_view = translation_input(final_path, code, out, include_goal_evidence=True)
    evidence = baseline_evidence(out, req_data)

    materials = {
        'baseline': {
            'requirement': requirement.strip(),
            **initial_view,
            **evidence,
        },
        'final': {
            'translated_requirement': translated_req.strip(),
            **final_view,
        },
    }
    sources = {
        'baseline_requirement': _relative(req_path, out),
        'initial_spec': _relative(initial_path, out),
        'final_spec': _relative(final_path, out),
        'translated_requirement': _relative(translated_path, out),
    }
    round1_path = _initial_round1_path(out) if 'round1_spec' in evidence else None
    if round1_path is not None:
        sources['round1_spec'] = _relative(round1_path, out)
    return materials, sources


def render_drift_markdown(report: Mapping[str, Any]) -> str:
    """Format Agent5 structured output as a concise Chinese Markdown report."""
    verdict = str(report.get('verdict', 'uncertain'))
    lines = [
        '# Agent5 需求偏移分析报告',
        '',
        f"- **初步判断**：{_VERDICT_LABELS.get(verdict, verdict)}",
        f"- **结论摘要**：{report.get('summary', '')}",
    ]
    sources = report.get('sources')
    if isinstance(sources, Mapping):
        baseline = [sources.get('baseline_requirement', ''), sources.get('initial_spec', '')]
        if sources.get('round1_spec'):
            baseline.insert(1, sources['round1_spec'])
        lines.extend([
            '- **资料一（基线）**：' + ' + '.join(f'`{path}`' for path in baseline),
            f"- **资料二（最终）**：`{sources.get('translated_requirement', '')}` + `{sources.get('final_spec', '')}`",
        ])
    differences = report.get('differences', [])
    lines.extend(['', f'## 差异明细（共 {len(differences)} 项）', ''])
    if not differences:
        lines.append('未发现实质语义偏移。')
        return '\n'.join(lines) + '\n'
    for item in differences:
        category = item.get('category', '')
        cause = item.get('likely_cause', '')
        lines.extend([
            f"### {item.get('id', '')}｜{_CATEGORY_LABELS.get(category, category)}（`{category}` / 严重度：`{item.get('severity', '')}`）",
            '',
            f"- **初始行为**：{item.get('baseline_behavior', '')}",
            f"- **最终行为**：{item.get('final_behavior', '')}",
            f"- **规约演化**：{item.get('spec_evolution', '')}",
            f"- **初步归因**：{_CAUSE_LABELS.get(cause, cause)}（`{cause}`）",
        ])
        hint = item.get('test_hint', {})
        if isinstance(hint, Mapping):
            lines.append(f"- **定向测试条件**：{hint.get('target_condition', '')}")
            suggested = hint.get('suggested_inputs', [])
            if suggested:
                lines.append('- **建议测试输入**：' + '；'.join(f'`{entry}`' for entry in suggested))
        lines.append('')
    return '\n'.join(lines).rstrip() + '\n'
