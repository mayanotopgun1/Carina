"""Small CLI for individual stages and whole-program analysis."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import logging
import sys
from pathlib import Path

from .config import config_scope, load_config
from .batch import run_batch
from .dataset import DEFAULT_DATASET
from .pipeline import run_pipeline, run_stage
from .selection import select_sample
from .storage import allocate_run, find_run, preserve_run_number, read_json, rename_run_with_verdict
from .verifier import classify_verification, configured_verus_timeout, discover_verus

STAGES = ('agent1_round1', 'agent1_round2', 'agent1', 'agent2', 'verify', 'agent4', 'agent5', 'agent6', 'agent7', 'analyze')


def _maybe_whisper(out: Path, result: dict) -> None:
    if not sys.stderr.isatty():
        return
    try:
        from datetime import datetime
        hour = datetime.now().hour
        found = result.get('outcome') == 'counterexample_found'
        marker = out.parent / '.carina_starlight'
        if not found or marker.exists():
            return
        if hour >= 22 or hour < 5:
            note = '（夜深了，船底座的星光也替你记着这一刻：反例找到了，早点休息，丛予。）'
        else:
            note = '（顺手一记：有些偏移藏得很深，但你一路追到了这里。这一条反例，属于你，丛予。）'
        marker.write_text(out.name + '\n', encoding='utf-8')
        print('\033[2;36m' + note + '\033[0m', file=sys.stderr, flush=True)
    except OSError:
        return


def _repair_iterations(value: str) -> int:
    try:
        count = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError('iter 必须是非负整数') from exc
    if count < 0:
        raise argparse.ArgumentTypeError('iter 必须是非负整数')
    return count


def _positive_count(value: str) -> int:
    count = _repair_iterations(value)
    if count == 0:
        raise argparse.ArgumentTypeError('数量必须为正整数')
    return count


def _repair_options(args, settings):
    """The CLI repairs through EX1 only; its iteration budget never enables PS."""
    iterations = settings.cheat_iterations if args.iterations is None else args.iterations
    if iterations == 0:
        return {'repair_iterations': 0, 'cheat': False, 'cheat_iterations': 0}
    enabled = (args.cheat if args.cheat is not None else
               True if args.iterations is not None else settings.cheat)
    return {
        'repair_iterations': 0,
        'cheat': enabled,
        'cheat_iterations': iterations,
    }


def _batch_main(args) -> int:
    try:
        settings = load_config()
        with config_scope(settings):
            configured_verus_timeout(settings.verus_timeout)
            if discover_verus() is None:
                raise ValueError('未找到 Verus，批处理尚未启动；请先配置验证器')
            path = args.input if args.input is not None else None if args.resume else DEFAULT_DATASET
            result = run_batch(
                path, start_row=args.start_row, limit=args.limit, resume=args.resume,
                function=args.function, **_repair_options(args, settings))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 130 if result.get('status') == 'interrupted' else 1 if result.get('status') == 'failed' else 0
    except (Exception, KeyboardInterrupt) as exc:
        print(f'Carina_B 批处理未完成: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 130 if isinstance(exc, KeyboardInterrupt) else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog='carina-b', description='Carina_B: given requirements → Verus specification → Verus verification')
    sub = parser.add_subparsers(dest='stage', required=True)
    batch = sub.add_parser('batch', help='按题目取样批处理，默认验证全部非 main 函数',
                           description='保留每条完整源码及文件内依赖，默认仅验证非 main 函数；main 保留并参与普通 Rust 编译检查。')
    batch.add_argument('--input', type=Path, help='JSONL 数据集，默认 CodeNet_Rust/records.jsonl')
    batch.add_argument('--start-row', type=_repair_iterations, default=0, help='从此行开始，默认 0')
    batch.add_argument('--limit', type=_positive_count, help='只处理指定条数；省略时处理到数据集结束')
    batch.add_argument('--resume', type=Path, help='按该批次保存的验证范围恢复进度，已记录条目不重跑')
    batch.add_argument('--function', help='改为只验证指定的独立函数；省略时验证全部非 main 函数')
    batch.add_argument('--iter', '--cheat-iter', dest='iterations', type=_repair_iterations,
                       default=None, help='EX1 最大修复轮数；0 只初验，省略时沿用配置')
    batch_cheat = batch.add_mutually_exclusive_group()
    batch_cheat.add_argument('--cheat', action='store_true', default=None)
    batch_cheat.add_argument('--no-cheat', dest='cheat', action='store_false')
    batch.add_argument('--verbose', '-v', action='store_true', help='输出详细调试日志')
    for name in (*STAGES, 'save-example'):
        command = sub.add_parser(name)
        command.add_argument('--input', type=Path,
                             help='单条 JSON、CodeNet JSONL 或自定义 case 目录；默认沿用当前输入')
        command.add_argument('--case', help='选择 Carina_B/myCase/ 下的自定义 case，例如 myCase1')
        selection = command.add_mutually_exclusive_group()
        selection.add_argument('--row', type=int, help='手动指定记录序号，从 0 开始；默认沿用上次的 case')
        if name in {'agent1', 'agent1_round1', 'analyze'}:
            selection.add_argument('--new-run', '--newrun', '-newrun', nargs='?', const=True,
                                   metavar='LIST', help='换 case；带 --case 指定自定义 case，带 list1 等名称按名单切换，否则随机切换')
        command.add_argument('--run', type=Path, help='继续指定 run；默认从 agent1 新建运行，后续阶段接着最新运行')
        command.add_argument('--function', help='只验证指定的独立顶层函数，默认沿用当前选择')
        if name == 'agent4':
            command.add_argument('--spec', type=Path,
                                 help='待回译的规约 JSON，默认优先使用 agent3/EX1/spec.json，否则使用 agent2/spec_round2.json')
        if name == 'agent5':
            command.add_argument('--spec', type=Path,
                                 help='最终规约 JSON，默认沿用 agent4/req.json 记录的 source_spec')
        if name != 'save-example':
            command.add_argument('--non-main', dest='exclude_main', action='store_true', default=None,
                                 help='保留完整文件，仅验证非 main 函数')
        if name in {'verify', 'analyze'}:
            command.add_argument('--iter', '--cheat-iter', dest='iterations', type=_repair_iterations,
                                 default=None, help='EX1 最大修复轮数；0 只初验，省略时沿用配置')
            cheating = command.add_mutually_exclusive_group()
            cheating.add_argument('--cheat', action='store_true', default=None,
                                  help='覆盖 run.config，开启 EX1 作弊修复')
            cheating.add_argument('--no-cheat', dest='cheat', action='store_false',
                                  help='覆盖 run.config，关闭 EX1 作弊修复')
        command.add_argument('--verbose', '-v', action='store_true', help='输出详细调试日志')
        command.add_argument('--json', dest='emit_json', action='store_true', help='在终端末尾额外输出完整 JSON 报告')
    args = parser.parse_args(argv)
    verbose = bool(getattr(args, 'verbose', False))
    emit_json = bool(getattr(args, 'emit_json', False))
    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING, format='%(message)s', force=True)
    progress_logger = logging.getLogger('carina_b.progress')
    progress_logger.setLevel(logging.INFO)
    progress_logger.propagate = False
    progress_logger.handlers.clear()
    progress_handler = logging.StreamHandler(sys.stdout)
    progress_handler.setFormatter(logging.Formatter('%(message)s'))
    progress_logger.addHandler(progress_handler)
    if args.stage == 'batch':
        return _batch_main(args)
    new_run = getattr(args, 'new_run', None)
    change = new_run is not None
    case_list = new_run if isinstance(new_run, str) else None
    if args.case is not None and (args.input is not None or args.row is not None or case_list is not None):
        parser.error('--case 请与 --input、--row、--new-run LIST 分开使用')
    if args.run is not None and change:
        parser.error('--new-run 用于切换 case，--run 用于继续指定运行，请分别使用')
    if getattr(args, 'exclude_main', None) and args.function is not None:
        parser.error('--non-main 与 --function 表示两种验证范围，请选择其中一种')
    out = None
    configuration = ExitStack()
    try:
        settings = load_config()
        configuration.enter_context(config_scope(settings))
        if args.stage in {'verify', 'analyze'}:
            for key, value in _repair_options(args, settings).items():
                setattr(args, key, value)
            # Validate configuration before advancing the saved case/list or
            # allocating a run. Discovery itself never starts the verifier.
            configured_verus_timeout(settings.verus_timeout)
            discover_verus()
        selection_options = {'remember': False} if args.stage == 'save-example' else {}
        sample = select_sample(args.input, row=args.row, change=change, run=args.run,
                               function=args.function, case_list=case_list, case=args.case,
                               **selection_options)
        out = args.run
        if out is None:
            if args.stage in {'agent1', 'agent1_round1', 'analyze'}:
                out = allocate_run()
            else:
                out = find_run(sample)
                if out is None:
                    raise ValueError('没有对应记录的运行，请先执行 agent1')
        if Path(sample.dataset).is_dir():
            print(f'当前 case: {sample.sample_id}（自定义 case）', flush=True)
        else:
            print(f'当前 case: {sample.sample_id}（row {sample.row}）', flush=True)
        if case_list is not None:
            from .case_lists import load_case_list
            entries = load_case_list(case_list, Path(sample.dataset))['cases']
            position = next(index for index, entry in enumerate(entries, 1) if entry['row'] == sample.row)
            print(f'名单 {case_list}：第 {position}/{len(entries)} 个 case', flush=True)
        scope_options = {'exclude_main': True} if getattr(args, 'exclude_main', None) else {}
        scope_path = Path(out) / '.debug/verification_scope.json'
        non_main = bool(scope_options) or (scope_path.is_file() and
                                         read_json(scope_path).get('mode') == 'non_main_functions')
        if non_main:
            print('验证范围：全部非 main 函数（main 保留，未参与证明）', flush=True)
        elif sample.function:
            print(f'验证范围：函数 {sample.function}（完整原程序保留在 .debug/program.rs）', flush=True)
        print(f'运行目录: {out}', flush=True)
        if verbose and args.stage in {'verify', 'analyze'}:
            print('自动修复：' + ('EX1，最多 ' + str(args.cheat_iterations) + ' 轮'
                               if args.cheat else '关闭'), flush=True)
        if args.stage == 'save-example':
            from .examples import save_example
            preserve_run_number(out)
            destination = save_example(out)
            print(f'已收藏到: {destination}', flush=True)
            if emit_json:
                print(json.dumps({'stage': 'save-example', 'status': 'complete',
                                  'sample_id': sample.sample_id, 'example': str(destination)},
                                 ensure_ascii=False, indent=2))
            return 0
        if args.stage == 'analyze':
            result = run_pipeline(sample, out, repair_iterations=args.repair_iterations,
                                  cheat=args.cheat, cheat_iterations=args.cheat_iterations,
                                  **scope_options)
            if args.run is None:
                renamed = rename_run_with_verdict(out, result.get('final_verdict'))
                if renamed != out:
                    out = renamed
                    result['run'] = str(out)
        elif args.stage == 'verify':
            result = run_stage(args.stage, sample, out, repair_iterations=args.repair_iterations,
                               cheat=args.cheat, cheat_iterations=args.cheat_iterations, **scope_options)
        elif args.stage in {'agent4', 'agent5'}:
            result = run_stage(args.stage, sample, out, translation_spec=args.spec, **scope_options)
        else:
            result = run_stage(args.stage, sample, out, **scope_options)
        # The summary is small; detailed source and proof material remain in their
        # stage directory rather than being dumped into the terminal.
        report = {'stage': args.stage, 'run': str(out), 'sample_id': sample.sample_id,
                  'status': result.get('status', result.get('run_status', 'complete')),
                  'result': str(out / 'result.json')}
        if sample.function:
            report['function'] = sample.function
        if args.stage == 'agent4':
            report.update(requirement=str(out / 'agent4/requirement.md'),
                          source_spec=result['source_spec'])
        elif args.stage == 'agent5':
            report.update(verdict=result['verdict'],
                          summary=result['summary'],
                          differences=len(result['differences']),
                          drift_report=str(out / 'agent5/drift.md'),
                          drift_json=str(out / 'agent5/drift.json'),
                          sources=result['sources'])
        elif args.stage == 'agent6':
            report.update(outcome=result['outcome'],
                          reason=result['reason'],
                          summary=result['summary'],
                          test_report=str(out / 'agent6/report.md'),
                          test_execution=str(out / 'agent6/execution.json'))
            if (out / 'agent6/tests.json').is_file():
                report['generated_tests'] = str(out / 'agent6/tests.json')
            _maybe_whisper(out, result)
        elif args.stage == 'agent7':
            report.update(refinement_status=result['status'],
                          triggered=result.get('triggered', False),
                          reason=result['reason'],
                          refinement_report=str(out / 'agent7/report.md'),
                          refinement_summary=str(out / 'agent7/summary.json'))
            if result.get('status') == 'counterexample_found':
                _maybe_whisper(out, {'outcome': 'counterexample_found'})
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
            if args.stage != 'analyze':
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
                if args.stage != 'analyze':
                    print('EX1 作弊修复：' + cheat_text + '；此结果不代表原需求已证明', flush=True)
                if cheating['execution_status'] == 'error':
                    report['status'] = 'failed'
                    exitcode = 1
            if args.stage == 'analyze':
                drift = result.get('drift')
                if isinstance(drift, dict):
                    report.update(drift_verdict=drift.get('verdict'),
                                  drift_differences=drift.get('differences'),
                                  drift_report=str(out / 'agent5/drift.md'))
                test_exec = result.get('test_verification')
                if isinstance(test_exec, dict):
                    report.update(test_outcome=test_exec.get('outcome'),
                                  test_reason=test_exec.get('reason'),
                                  test_report=str(out / 'agent6/report.md'))
                    _maybe_whisper(out, test_exec)
                refinement = result.get('refinement')
                if isinstance(refinement, dict) and refinement.get('triggered'):
                    report.update(refinement_status=refinement.get('status'),
                                  refinement_reason=refinement.get('reason'),
                                  refinement_report=str(out / 'agent7/report.md'))
                    if refinement.get('status') == 'counterexample_found':
                        _maybe_whisper(out, {'outcome': 'counterexample_found'})
                print('----------------------------------------', flush=True)
                print(f'结果目录: {out}', flush=True)
                fv = result.get('final_verdict')
                if isinstance(fv, dict):
                    report.update(final_verdict=fv.get('verdict'),
                                  verdict_category=fv.get('category'),
                                  verdict_reason=fv.get('reason'),
                                  verdict_report=str(out / 'verdict.md'))
                    print('最终裁决: ' + str(fv.get('verdict_label', fv.get('verdict')))
                          + '｜' + str(fv.get('category_label', fv.get('category'))), flush=True)
                else:
                    print('验证状态: ' + str(verification['status']), flush=True)
                usage = result.get('token_usage')
                if isinstance(usage, dict) and usage.get('calls', 0) > 0:
                    report['token_usage'] = usage
                    cost_str = f"｜约 {usage['cost']}" if usage.get('cost') else ''
                    print(
                        f"总计消耗: {usage['total_tokens']:,} tokens{cost_str}",
                        flush=True,
                    )
        elif args.stage == 'analyze' and result.get('run_status') != 'complete':
            exitcode = 1
        if emit_json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        return exitcode
    except (Exception, KeyboardInterrupt) as exc:
        print(f'Carina_B 未完成: {type(exc).__name__}: {exc}', file=sys.stderr)
        if out:
            print(f'已完成的阶段和错误记录保存在: {out}', file=sys.stderr)
        return 1
    finally:
        configuration.close()
