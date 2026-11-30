"""Run Carina_B end-to-end (Agent1->Agent7) over a case list and compute MCC."""
from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from Carina_B.carina_b.config import config_scope, load_config
from Carina_B.carina_b.dataset import DEFAULT_DATASET, load_sample
from Carina_B.carina_b.pipeline import run_pipeline
from Carina_B.carina_b.storage import (
    allocate_run, read_json, rename_run_with_verdict, write_json,
)


def compute_mcc(tp: int, tn: int, fp: int, fn: int) -> Dict[str, Any]:
    """Compute MCC, Precision, Recall, F1, Accuracy over decided cases.

    Convention (Dual Evidence Standard):
      - Positive class (1): Implementation violates requirement (`correctness == False`)
      - Negative class (0): Implementation satisfies requirement (`correctness == True`)
      - Predicted Positive (`inconsistent`): Concrete counterexample confirmed
      - Predicted Negative (`consistent`): Verus proof + semantic alignment confirmed
      - `unknown`: Abstained (counted separately in `unknown` and `coverage`)
    """
    denom = math.sqrt((tp + fp) * (tp + fn) * (tn + fp) * (tn + fn))
    mcc = ((tp * tn) - (fp * fn)) / denom if denom > 0 else 0.0
    total = tp + tn + fp + fn
    acc = (tp + tn) / total if total > 0 else 0.0
    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    return {
        'tp': tp, 'tn': tn, 'fp': fp, 'fn': fn, 'total_evaluated': total,
        'mcc': round(mcc, 4),
        'accuracy': round(acc, 4),
        'precision': round(precision, 4),
        'recall': round(recall, 4),
        'f1': round(f1, 4),
    }


def _summarize(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    tp = tn = fp = fn = errors = unknown = 0
    categories: Counter = Counter()
    for rec in records:
        if rec.get('status') == 'error':
            errors += 1
            categories['execution_error'] += 1
            continue
        verdict = rec.get('final_verdict')
        category = rec.get('verdict_category') or 'unclassified'
        categories[category] += 1
        if verdict not in ('consistent', 'inconsistent'):
            unknown += 1
            continue
        actual_bug = not bool(rec['ground_truth_correct'])
        pred_bug = verdict == 'inconsistent'
        if actual_bug and pred_bug:
            tp += 1
        elif not actual_bug and not pred_bug:
            tn += 1
        elif not actual_bug and pred_bug:
            fp += 1
        else:
            fn += 1
    metrics = compute_mcc(tp, tn, fp, fn)
    metrics['unknown'] = unknown
    metrics['abstained'] = unknown
    metrics['execution_errors'] = errors
    denom_all = metrics['total_evaluated'] + unknown + errors
    metrics['coverage'] = round(metrics['total_evaluated'] / denom_all, 4) if denom_all > 0 else 0.0
    metrics['category_counts'] = dict(sorted(categories.items()))
    return metrics


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Run Carina_B end-to-end on eval100 and compute MCC.')
    parser.add_argument('--list', type=Path, default=ROOT / 'Carina_B/case_lists/eval100.json')
    parser.add_argument('--out', type=Path, default=ROOT / 'Carina_B/runs/eval100_mcc')
    parser.add_argument('--limit', type=int, default=None, help='只跑前 N 条（用于先小规模试跑）')
    parser.add_argument('--iter', type=int, default=None, help='覆盖 EX1 最大修复轮数')
    args = parser.parse_args(argv)

    manifest = read_json(args.list)
    cases = manifest['cases'][:args.limit] if args.limit else manifest['cases']
    out_dir = args.out.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    results_path = out_dir / 'results.jsonl'
    summary_path = out_dir / 'summary.json'

    done_sids = set()
    records: List[Dict[str, Any]] = []
    if results_path.is_file():
        for line in results_path.read_text(encoding='utf-8').splitlines():
            if line.strip():
                rec = json.loads(line)
                records.append(rec)
                done_sids.add(rec['sample_id'])

    settings = load_config()
    cheat_iters = settings.cheat_iterations if args.iter is None else args.iter
    with config_scope(settings):
        for idx, item in enumerate(cases, 1):
            sid = item['sample_id']
            if sid in done_sids:
                continue
            print(f'[{idx}/{len(cases)}] {sid} (row {item["row"]}, gt={item["judge_status"]})', flush=True)
            run_dir = allocate_run()
            try:
                fn_name = item.get('function')
                sample = load_sample(DEFAULT_DATASET, row=item['row'])
                if fn_name:
                    sample = replace(sample, function=fn_name)
                result = run_pipeline(
                    sample, run_dir,
                    repair_iterations=0,
                    cheat=cheat_iters > 0,
                    cheat_iterations=cheat_iters,
                    include_post_verify=True,
                )
                run_dir = rename_run_with_verdict(run_dir, result.get('final_verdict'))
                fv = result.get('final_verdict') or {}
                verdict = fv.get('verdict', 'unknown')
                category = fv.get('category', 'unclassified')
                test_outcome = (result.get('test_verification') or {}).get('outcome')
                drift_verdict = (result.get('drift') or {}).get('verdict')
                ref_status = (result.get('refinement') or {}).get('status')
                rec = {
                    'index': idx,
                    'sample_id': sid,
                    'row': item['row'],
                    'problem_id': item.get('problem_id', ''),
                    'ground_truth_correct': bool(item['correctness']),
                    'run': str(run_dir),
                    'status': 'ok',
                    'initial_status': result.get('verification', {}).get('status'),
                    'cheat_status': (result.get('cheat_verification') or {}).get('status'),
                    'drift_verdict': drift_verdict,
                    'test_outcome': test_outcome,
                    'refinement_status': ref_status,
                    'final_verdict': verdict,
                    'verdict_category': category,
                    'predicted_bug': verdict == 'inconsistent',
                }
            except KeyboardInterrupt:
                print('已中断，进度已保存，重新运行同一命令即可续跑。', file=sys.stderr)
                break
            except Exception as exc:
                print(f'  !! 执行失败: {type(exc).__name__}: {exc}', file=sys.stderr, flush=True)
                rec = {
                    'index': idx,
                    'sample_id': sid,
                    'row': item['row'],
                    'problem_id': item.get('problem_id', ''),
                    'ground_truth_correct': bool(item['correctness']),
                    'run': str(run_dir),
                    'status': 'error',
                    'error': f'{type(exc).__name__}: {exc}',
                    'final_verdict': 'unknown',
                    'verdict_category': 'execution_error',
                    'predicted_bug': False,
                }
            records.append(rec)
            with results_path.open('a', encoding='utf-8') as f:
                f.write(json.dumps(rec, ensure_ascii=False) + '\n')
            metrics = _summarize(records)
            write_json(summary_path, metrics)
            print(
                f'  -> verdict={rec.get("final_verdict")} ({rec.get("verdict_category")}) | '
                f'MCC={metrics["mcc"]} cov={metrics["coverage"]} '
                f'(TP={metrics["tp"]} TN={metrics["tn"]} FP={metrics["fp"]} '
                f'FN={metrics["fn"]} UNK={metrics["unknown"]})',
                flush=True,
            )

    final_metrics = _summarize(records)
    write_json(summary_path, final_metrics)
    print('\n=== 汇总指标 ===')
    print(json.dumps(final_metrics, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
