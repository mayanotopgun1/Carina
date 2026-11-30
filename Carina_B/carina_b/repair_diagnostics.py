"""Mechanical eligibility gate before the model diagnoses a repair.

Only verification and execution statuses are inspected here. Diagnosing the
failing material and choosing a repair strategy belong to the model.
"""
from __future__ import annotations

from typing import Any, Dict, Mapping


_EXECUTION_ERRORS = {
    'unavailable', 'environment_error', 'configuration_error', 'source_error',
    'tool_error', 'timeout', 'output_limit', 'process_error', 'missing_tool',
}
_TERMINAL = {'proved', 'partial', 'no_goals', 'unsupported'}


def diagnostic_gate(result: Mapping[str, Any]) -> Dict[str, Any]:
    """Allow completed ``unproved``/``spec_error`` results into LLM diagnosis.

    ``detail_status`` supports terminal-report wrappers whose outer ``status``
    is ``complete``. An execution failure takes precedence over that detail.
    The result and its original verification verdict are never modified.
    """
    outer = result.get('status')
    detail = result.get('detail_status')
    status = detail if outer in (None, 'complete') and detail else outer
    execution = result.get('execution_status')
    if (execution not in (None, 'complete')
            or outer in _EXECUTION_ERRORS or detail in _EXECUTION_ERRORS):
        return {'eligible': False, 'category': 'execution_error',
                'reason': '验证执行未完成，不进入修复诊断。'}
    if status in {'unproved', 'spec_error'}:
        return {'eligible': True, 'category': status,
                'reason': '已有验证反馈，交由 LLM 诊断失败原因和适用修复策略。'}
    if status in _TERMINAL:
        return {'eligible': False, 'category': status,
                'reason': '当前验证状态不进入修复诊断。'}
    return {'eligible': False, 'category': 'unknown',
            'reason': '缺少可识别的验证状态，不进入修复诊断。'}
