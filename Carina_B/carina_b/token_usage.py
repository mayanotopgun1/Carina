"""Aggregate actual LLM token usage and cost per run and per agent from traces."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict

_COST_RE = re.compile(r'^([¥$€£]?)\s*([0-9]+(?:\.[0-9]+)?)$')


def _stage_bucket(stage: str) -> str:
    if stage.startswith('agent1'):
        return 'agent1'
    if stage.startswith('agent2'):
        return 'agent2'
    if stage == 'agent3-syntax-fix':
        return 'agent3_syntax'
    if stage.startswith('agent3-repair-EX1'):
        return 'agent3_ex1'
    if stage.startswith('agent3'):
        return 'agent3'
    if stage.startswith('agent4'):
        return 'agent4'
    if stage.startswith('agent5'):
        return 'agent5'
    if stage.startswith('agent6'):
        return 'agent6'
    if stage.startswith('agent7'):
        return 'agent7'
    return stage or 'other'


def _empty_bucket() -> Dict[str, Any]:
    return {
        'calls': 0,
        'prompt_tokens': 0,
        'completion_tokens': 0,
        'reasoning_tokens': 0,
        'total_tokens': 0,
        '_cost': 0.0,
        '_currency': '',
    }


def _finalize_bucket(bucket: Dict[str, Any]) -> Dict[str, Any]:
    out = {
        'calls': bucket['calls'],
        'prompt_tokens': bucket['prompt_tokens'],
        'completion_tokens': bucket['completion_tokens'],
        'reasoning_tokens': bucket['reasoning_tokens'],
        'total_tokens': bucket['total_tokens'],
    }
    if bucket['_cost'] > 0:
        prefix = bucket['_currency'] or '¥'
        out['cost'] = f'{prefix}{bucket["_cost"]:.4f}'
    return out


def summarize_token_usage(out: Path) -> Dict[str, Any]:
    """Read `.debug/llm_traces/*.jsonl` and aggregate real API token consumption."""
    trace_dir = Path(out) / '.debug/llm_traces'
    total = _empty_bucket()
    by_agent: Dict[str, Dict[str, Any]] = {}
    if trace_dir.is_dir():
        for path in sorted(trace_dir.glob('*.jsonl')):
            try:
                lines = path.read_text(encoding='utf-8').splitlines()
            except OSError:
                continue
            for line in lines:
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if entry.get('status') == 'cache-hit':
                    continue
                usage = entry.get('usage')
                if not isinstance(usage, dict):
                    continue
                prompt = int(usage.get('prompt_tokens') or usage.get('input_tokens') or 0)
                completion = int(usage.get('completion_tokens') or usage.get('output_tokens') or 0)
                total_tok = int(usage.get('total_tokens') or (prompt + completion))
                details = usage.get('completion_tokens_details')
                reasoning = int(details.get('reasoning_tokens') or 0) if isinstance(details, dict) else 0
                cost_val = 0.0
                currency = ''
                raw_cost = usage.get('cost')
                if isinstance(raw_cost, str):
                    m = _COST_RE.match(raw_cost.strip())
                    if m:
                        currency, cost_val = m.group(1), float(m.group(2))
                elif isinstance(raw_cost, (int, float)):
                    cost_val = float(raw_cost)

                bucket_name = _stage_bucket(str(entry.get('stage', '')))
                bucket = by_agent.setdefault(bucket_name, _empty_bucket())
                for target in (total, bucket):
                    target['calls'] += 1
                    target['prompt_tokens'] += prompt
                    target['completion_tokens'] += completion
                    target['reasoning_tokens'] += reasoning
                    target['total_tokens'] += total_tok
                    if cost_val > 0:
                        target['_cost'] += cost_val
                        if currency and not target['_currency']:
                            target['_currency'] = currency

    summary = _finalize_bucket(total)
    summary['by_agent'] = {
        name: _finalize_bucket(by_agent[name])
        for name in sorted(by_agent)
    }
    return summary
