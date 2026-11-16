"""Small CLI for individual stages and whole-program analysis."""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from .dataset import DEFAULT_DATASET
from .pipeline import run_pipeline, run_stage
from .selection import select_sample
from .storage import allocate_run, find_run, preserve_run_number
from .verifier import classify_verification

STAGES = ('agent1_round1', 'agent1_round2', 'agent1', 'agent2', 'verify', 'analyze')


def _repair_iterations(value: str) -> int:
    try:
        count = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError('iter 必须是非负整数') from exc
    if count < 0:
        raise argparse.ArgumentTypeError('iter 必须是非负整数')
    return count


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format='%(message)s')
    parser = argparse.ArgumentParser(prog='carina-b', description='Carina_B: given requirements → Verus specification → Verus verification')
    sub = parser.add_subparsers(dest='stage', required=True)
    for name in (*STAGES, 'save-example'):
        command = sub.add_parser(name)
        command.add_argument('--input', type=Path, default=DEFAULT_DATASET,
                             help='单条 JSON 或 CodeNet JSONL 文件')
        selection = command.add_mutually_exclusive_group()
        selection.add_argument('--row', type=int, help='手动指定记录序号，从 0 开始；默认沿用上次的 case')
        if name in {'agent1', 'agent1_round1', 'analyze'}:
            selection.add_argument('--new-run', '--newrun', '-newrun', nargs='?', const=True,
                                   metavar='LIST', help='换 case；不带列表名随机切换，带 list1 等名称按名单顺序切换')
        command.add_argument('--run', type=Path, help='继续指定 run；默认从 agent1 新建运行，后续阶段接着最新运行')
        command.add_argument('--function', help='只验证指定的独立顶层函数，默认沿用当前选择')
        if name in {'verify', 'analyze'}:
            command.add_argument('--iter', dest='repair_iterations', type=_repair_iterations,
                                 default=3, help='PS1/PS2/PS3 正常修复最大轮数，默认 3；0 跳过正常修复')
            command.add_argument('--cheat', action='store_true',
                                 help='正常修复未通过后启用 EX1 作弊修复；实现保持原样，允许调整规约')
            command.add_argument('--cheat-iter', dest='cheat_iterations', type=_repair_iterations,
                                 default=2, help='EX1 最大修复轮数，默认 2；需配合 --cheat')
    args = parser.parse_args(argv)
    out = None
    try:
        new_run = getattr(args, 'new_run', None)
        change = new_run is not None
        case_list = new_run if isinstance(new_run, str) else None
        if args.run is not None and change:
            parser.error('--new-run 用于切换 case，--run 用于继续指定运行，请分别使用')
        sample = select_sample(args.input, row=args.row, change=change, run=args.run,
                               function=args.function, case_list=case_list)
        out = args.run
        if out is None:
            if args.stage in {'agent1', 'agent1_round1', 'analyze'}:
                out = allocate_run()
            else:
                out = find_run(sample)
                if out is None:
                    raise ValueError('没有对应记录的运行，请先执行 agent1')
        print(f'当前 case: {sample.sample_id}（row {sample.row}）', flush=True)
        if case_list is not None:
            from .case_lists import load_case_list
            entries = load_case_list(case_list, args.input)['cases']
            position = next(index for index, entry in enumerate(entries, 1) if entry['row'] == sample.row)
            print(f'名单 {case_list}：第 {position}/{len(entries)} 个 case', flush=True)
        if sample.function:
            print(f'验证范围：函数 {sample.function}（完整原程序保留在 .debug/program.rs）', flush=True)
        print(f'运行目录: {out}', flush=True)
        if args.stage == 'save-example':
            from .examples import save_example
            preserve_run_number(out)
            destination = save_example(out)
            print(f'已收藏到: {destination}', flush=True)
            print(json.dumps({'stage': 'save-example', 'status': 'complete',
                              'sample_id': sample.sample_id, 'example': str(destination)},
                             ensure_ascii=False, indent=2))
            return 0
        if args.stage == 'analyze':
            result = run_pipeline(sample, out, repair_iterations=args.repair_iterations,
                                  cheat=args.cheat, cheat_iterations=args.cheat_iterations)
        elif args.stage == 'verify':
            result = run_stage(args.stage, sample, out, repair_iterations=args.repair_iterations,
                               cheat=args.cheat, cheat_iterations=args.cheat_iterations)
        else:
            result = run_stage(args.stage, sample, out)
        # The summary is small; detailed source and proof material remain in their
        # stage directory rather than being dumped into the terminal.
        report = {'stage': args.stage, 'run': str(out), 'sample_id': sample.sample_id,
                  'status': result.get('status', result.get('run_status', 'complete')),
                  'result': str(out / 'result.json')}
        if sample.function:
            report['function'] = sample.function
        verification = result if args.stage == 'verify' else result.get('verification') if args.stage == 'analyze' else None
        exitcode = 0
        if verification is not None:
            verification = classify_verification(verification)
            execution = verification['execution_status']
            outcome = verification['verification_outcome']
            report.update(status='failed' if execution == 'error' else 'complete',
                          execution_status=execution, verification_outcome=outcome,
                          detail_status=verification['status'], reason=verification['reason'])
            outcome_text = {'proved': '已证明提交的验证目标', 'unproved': '存在未证明的目标',
                            'inconclusive': '未形成验证结论'}[outcome]
            print('执行：' + ('未完成' if execution == 'error' else '完成') + '；验证：' + outcome_text, flush=True)
            exitcode = 1 if execution == 'error' else 0
            cheating = result.get('cheat_verification')
            if cheating is not None:
                cheating = classify_verification(cheating)
                report.update(cheat_verification_outcome=cheating['verification_outcome'],
                              cheat_execution_status=cheating['execution_status'],
                              cheat_detail_status=cheating['status'],
                              cheat_reason=cheating['reason'], requirements_fidelity=False)
                cheat_text = {'proved': '修改后的规约已证明', 'unproved': '仍有未证明目标',
                              'inconclusive': '未形成验证结论'}[cheating['verification_outcome']]
                print('EX1 作弊修复：' + cheat_text + '；此结果不代表原需求已证明', flush=True)
                if cheating['execution_status'] == 'error':
                    report['status'] = 'failed'
                    exitcode = 1
        elif args.stage == 'analyze' and result.get('run_status') != 'complete':
            exitcode = 1
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return exitcode
    except (Exception, KeyboardInterrupt) as exc:
        print(f'Carina_B 未完成: {type(exc).__name__}: {exc}', file=sys.stderr)
        if out:
            print(f'已完成的阶段和错误记录保存在: {out}', file=sys.stderr)
        return 1
