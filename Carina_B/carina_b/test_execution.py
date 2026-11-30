"""Prepare Agent6 inputs, compile/run Rust test cases, and render empirical reports."""
from __future__ import annotations

import math
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .inventory import inspect_source
from .storage import read_json

_OUTCOME_LABELS = {
    'counterexample_found': '已实锤反例（counterexample_found）',
    'no_counterexample': '暂未发现反例（no_counterexample）',
    'skipped': '已跳过（skipped：Agent5 判定无实质偏移）',
    'execution_error': '编译或执行异常（execution_error）',
}


def discover_rustc() -> Optional[str]:
    """Locate rustc from PATH, ~/.cargo/bin, or Carina_B/.tools."""
    found = shutil.which('rustc')
    if found:
        return found
    cargo_rustc = Path.home() / '.cargo/bin/rustc'
    if cargo_rustc.is_file() and os.access(cargo_rustc, os.X_OK):
        return str(cargo_rustc)
    tools_root = Path(__file__).resolve().parents[1] / '.tools/rustup/toolchains'
    if tools_root.is_dir():
        for candidate in sorted(tools_root.glob('*/bin/rustc')):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    return None


def test_gen_input(out: Path, code: str) -> Tuple[Dict[str, Any], bool]:
    """Build Agent6 input materials from Agent1 requirements and Agent5 drift report."""
    out = Path(out).resolve()
    req_path = None
    for relative in ('agent1/req.json', 'agent1/req_round1.json'):
        candidate = out / relative
        if candidate.is_file():
            req_path = candidate
            break
    if req_path is None:
        raise ValueError('缺少初始需求文件，请先运行 agent1')
    req_data = read_json(req_path)
    original = req_data.get('original_requirement') if isinstance(req_data, dict) else None
    requirement = req_data.get('requirement') if isinstance(req_data, dict) else None
    if not isinstance(original, str) or not original.strip():
        raise ValueError('初始需求文件缺少 original_requirement：' + str(req_path))
    if not isinstance(requirement, str) or not requirement.strip():
        raise ValueError('初始需求文件缺少 requirement：' + str(req_path))

    drift_path = out / 'agent5/drift.json'
    if not drift_path.is_file():
        raise ValueError('缺少需求偏移报告，请先运行 agent5：' + str(drift_path))
    drift = read_json(drift_path)
    if not isinstance(drift, dict) or 'verdict' not in drift or 'differences' not in drift:
        raise ValueError('agent5/drift.json 格式不完整：' + str(drift_path))

    inspected = inspect_source(code)
    mode = 'stdin_stdout' if inspected.get('has_main') else 'function_harness'
    materials: Dict[str, Any] = {
        'mode': mode,
        'original_requirement': original.strip(),
        'requirement': requirement.strip(),
        'drift': {
            'verdict': drift['verdict'],
            'summary': drift.get('summary', ''),
            'differences': drift['differences'],
        },
    }
    if mode == 'function_harness':
        materials['functions'] = [
            {'name': fn['name'], 'signature': fn['signature']}
            for fn in inspected.get('functions', [])
        ]
    should_skip = drift['verdict'] == 'consistent' and not drift['differences']
    return materials, should_skip


def evaluate_oracle(actual_stdout: str, oracle: Mapping[str, Any]) -> Tuple[bool, str]:
    """Evaluate actual stdout against the test case's deterministic oracle."""
    kind = oracle['kind']
    expected = oracle['expected']
    if kind == 'exact':
        actual_norm = actual_stdout.strip('\r\n')
        expected_norm = expected.strip('\r\n')
        if actual_norm == expected_norm:
            return True, '输出与预期完全一致'
        return False, f'精确匹配失败：预期 {expected_norm!r}，实际 {actual_norm!r}'
    if kind == 'tokens':
        actual_tokens = actual_stdout.split()
        expected_tokens = expected.split()
        if actual_tokens == expected_tokens:
            return True, '输出 token 序列与预期一致'
        return False, f'token 匹配失败：预期 {expected_tokens!r}，实际 {actual_tokens!r}'
    if kind == 'float_tol':
        abs_tol = float(oracle.get('abs_tol', 1e-6))
        rel_tol = float(oracle.get('rel_tol', 1e-6))
        expected_val = float(expected.strip())
        tokens = actual_stdout.split()
        if not tokens:
            return False, f'数值匹配失败：程序无输出，预期 {expected_val}'
        try:
            actual_val = float(tokens[0])
        except ValueError:
            return False, f'数值匹配失败：实际输出 {tokens[0]!r} 不是合法实数，预期 {expected_val}'
        if not math.isfinite(actual_val):
            return False, f'数值匹配失败：实际输出 {actual_val} 非有限实数'
        abs_err = abs(actual_val - expected_val)
        rel_err = abs_err / abs(expected_val) if expected_val != 0.0 else abs_err
        if abs_err <= abs_tol or abs_err <= rel_tol * abs(expected_val):
            return True, f'误差满足要求（abs_err={abs_err:.3e}, rel_err={rel_err:.3e}）'
        return False, (
            f'实数误差超限：预期 {expected_val}，实际 {actual_val} '
            f'（abs_err={abs_err:.3e} > {abs_tol:.1e} 且 rel_err={rel_err:.3e} > {rel_tol:.1e}）'
        )
    raise ValueError(f'未知的 oracle 类型：{kind}')


def _compile_rust(rustc: str, source: str, build_dir: Path, name: str,
                  timeout: float) -> Tuple[Optional[Path], str]:
    src_path = build_dir / f'{name}.rs'
    bin_path = build_dir / name
    src_path.write_text(source, encoding='utf-8')
    try:
        proc = subprocess.run(
            [rustc, '--edition=2018', '-O', str(src_path), '-o', str(bin_path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return None, f'rustc 编译超时（>{timeout}s）'
    except OSError as exc:
        return None, f'无法调用 rustc：{exc}'
    if proc.returncode != 0 or not bin_path.is_file():
        return None, (proc.stderr or proc.stdout or 'rustc 编译失败').strip()[-2000:]
    return bin_path, ''


def _run_binary(binary: Path, stdin_text: str, timeout: float) -> Dict[str, Any]:
    try:
        proc = subprocess.run(
            [str(binary)],
            input=stdin_text,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=timeout,
        )
        return {
            'timed_out': False,
            'returncode': proc.returncode,
            'stdout': proc.stdout,
            'stderr': proc.stderr,
        }
    except subprocess.TimeoutExpired as exc:
        return {
            'timed_out': True,
            'returncode': None,
            'stdout': exc.stdout if isinstance(exc.stdout, str) else '',
            'stderr': exc.stderr if isinstance(exc.stderr, str) else '',
        }


def execute_test_suite(code: str, suite: Mapping[str, Any],
                       compile_timeout: float = 30.0,
                       run_timeout: float = 5.0) -> Dict[str, Any]:
    """Compile the original Rust submission and run every generated test case."""
    rustc = discover_rustc()
    mode = suite['mode']
    cases = suite['cases']
    if rustc is None:
        return {
            'outcome': 'execution_error',
            'mode': mode,
            'reason': '未找到 rustc 编译器，无法执行定向测试',
            'summary': {'total': len(cases), 'passed': 0, 'counterexamples': 0, 'errors': len(cases)},
            'results': [],
        }

    results: List[Dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix='carina_agent6_') as tmp:
        build_dir = Path(tmp)
        shared_binary: Optional[Path] = None
        if mode == 'stdin_stdout':
            shared_binary, compile_err = _compile_rust(rustc, code, build_dir, 'sut', compile_timeout)
            if shared_binary is None:
                return {
                    'outcome': 'execution_error',
                    'mode': mode,
                    'reason': '原程序编译失败：' + compile_err,
                    'summary': {'total': len(cases), 'passed': 0, 'counterexamples': 0, 'errors': len(cases)},
                    'results': [],
                }

        for case in cases:
            binary = shared_binary
            if mode == 'function_harness':
                combined = code.rstrip() + '\n\n' + case['harness_code'].strip() + '\n'
                binary, compile_err = _compile_rust(rustc, combined, build_dir, case['id'], compile_timeout)
                if binary is None:
                    results.append({
                        'id': case['id'], 'diff_id': case['diff_id'], 'purpose': case['purpose'],
                        'stdin': case['stdin'], 'oracle': case['oracle'],
                        'status': 'compile_error', 'passed': False,
                        'returncode': None, 'stdout': '', 'stderr': compile_err,
                        'detail': '测试驱动编译失败：' + compile_err,
                    })
                    continue

            run = _run_binary(binary, case['stdin'], run_timeout)
            if run['timed_out']:
                results.append({
                    'id': case['id'], 'diff_id': case['diff_id'], 'purpose': case['purpose'],
                    'stdin': case['stdin'], 'oracle': case['oracle'],
                    'status': 'timeout', 'passed': False,
                    'returncode': None, 'stdout': run['stdout'], 'stderr': run['stderr'],
                    'detail': f'程序运行超时（>{run_timeout}s）',
                })
                continue
            if run['returncode'] != 0:
                results.append({
                    'id': case['id'], 'diff_id': case['diff_id'], 'purpose': case['purpose'],
                    'stdin': case['stdin'], 'oracle': case['oracle'],
                    'status': 'runtime_error', 'passed': False,
                    'returncode': run['returncode'], 'stdout': run['stdout'], 'stderr': run['stderr'],
                    'detail': f'合法输入触发运行时异常（exit={run["returncode"]}）：{run["stderr"].strip()[:300]}',
                })
                continue

            passed, detail = evaluate_oracle(run['stdout'], case['oracle'])
            results.append({
                'id': case['id'], 'diff_id': case['diff_id'], 'purpose': case['purpose'],
                'stdin': case['stdin'], 'oracle': case['oracle'],
                'status': 'passed' if passed else 'counterexample',
                'passed': passed,
                'returncode': run['returncode'],
                'stdout': run['stdout'],
                'stderr': run['stderr'],
                'detail': detail,
            })

    passed_count = sum(1 for item in results if item['status'] == 'passed')
    counterexamples = [item for item in results if item['status'] in {'counterexample', 'runtime_error', 'timeout'}]
    compile_errors = [item for item in results if item['status'] == 'compile_error']

    if counterexamples:
        outcome = 'counterexample_found'
        reason = f'共发现 {len(counterexamples)}/{len(results)} 条反例，实锤存在需求—实现不一致'
    elif compile_errors and passed_count == 0:
        outcome = 'execution_error'
        reason = '全部测试驱动均编译失败'
    else:
        outcome = 'no_counterexample'
        reason = f'已执行的 {passed_count} 条定向测试均满足原需求预期，暂未发现反例'

    return {
        'outcome': outcome,
        'mode': mode,
        'reason': reason,
        'summary': {
            'total': len(results),
            'passed': passed_count,
            'counterexamples': len(counterexamples),
            'compile_errors': len(compile_errors),
        },
        'results': results,
    }


def render_test_report(execution: Mapping[str, Any]) -> str:
    """Format Agent6 empirical test execution results as a Chinese Markdown report."""
    outcome = str(execution.get('outcome', 'execution_error'))
    summary = execution.get('summary', {})
    lines = [
        '# Agent6 定向测试验证报告',
        '',
        f"- **实证结论**：{_OUTCOME_LABELS.get(outcome, outcome)}",
        f"- **结论说明**：{execution.get('reason', '')}",
        f"- **执行模式**：`{execution.get('mode', '')}`",
    ]
    if summary:
        lines.append(
            f"- **测试统计**：共 {summary.get('total', 0)} 条，"
            f"通过 {summary.get('passed', 0)} 条，"
            f"反例 {summary.get('counterexamples', 0)} 条"
        )
    results = execution.get('results', [])
    if not results:
        return '\n'.join(lines) + '\n'
    lines.extend(['', '## 测试用例明细', ''])
    for item in results:
        status_tag = '❌ 反例' if item['status'] in {'counterexample', 'runtime_error', 'timeout'} else (
            '✅ 通过' if item['status'] == 'passed' else '⚠️ 编译失败'
        )
        lines.extend([
            f"### {item['id']}（对应 `{item['diff_id']}`）｜{status_tag}",
            '',
            f"- **测试目的**：{item['purpose']}",
            f"- **输入（stdin）**：`{item['stdin'].strip()}`" if item.get('stdin', '').strip() else '- **输入（stdin）**：（无）',
            f"- **预期（{item['oracle']['kind']}）**：`{item['oracle']['expected']}`",
            f"- **实际输出（stdout）**：`{item['stdout'].strip()}`",
            f"- **判定详情**：{item['detail']}",
            '',
        ])
    return '\n'.join(lines).rstrip() + '\n'
