"""Compose generated Verus annotations and record conservative proof results.

Ordinary Rust bodies are copied; supported stdout operations are translated
deterministically into a Ghost byte trace in the verification copy. No function
is silently trusted or excluded to make verification succeed.
"""
from __future__ import annotations

import json
import math
import os
import re
import shlex
import shutil
import string
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence, Union

from .config import get_config
from .process import run_process
from .inventory import (SourceError, function_declaration_start, inspect_source,
                        mask_source, spec_namespace)


ROOT = Path(__file__).resolve().parents[1]
_SUMMARY = re.compile(r'verification results\s*::\s*(\d+)\s+verified\s*,\s*(\d+)\s+errors?', re.I)
_UNSUPPORTED = re.compile(r'unsupported|not (?:yet )?supported|cannot call .*external|external function|does not support', re.I)
_ERROR_HEADER = re.compile(r'^error(?:\[E\d+\])?:\s*(.*)$', re.M)
_PROOF_ERROR = re.compile(
    r'^(?:postcondition not satisfied|precondition not satisfied|assertion failed|'
    r'(?:loop )?invariant (?:not satisfied|might not hold)|'
    r'(?:decreases|termination) (?:not satisfied|check|condition|proof)|verification failed)', re.I)
_EXECUTION_ERRORS = {'unavailable', 'environment_error', 'configuration_error',
                     'source_error', 'tool_error', 'timeout', 'output_limit'}
_REASONS = {
    'proved': 'Verus 已证明本次提交的验证目标；整程序需求是否成立仍取决于合约覆盖范围',
    'unproved': 'Verus 已进入证明，但存在未证明的目标；这不等同于已找到源码错误',
    'unsupported': 'Verus 不支持当前输入中的功能，尚未取得有效的证明结论',
    'spec_error': 'Verus 检查输入时发现语法、类型或名称等错误，尚未取得有效的证明结论',
    'partial': '本次只验证了指定范围，尚未取得完整验证结论',
    'no_goals': 'Verus 未报告任何验证目标，尚未取得有效的证明结论',
    'unavailable': '验证器未能启动，验证执行未完成',
    'environment_error': '验证器运行环境异常，验证执行未完成',
    'configuration_error': '验证命令配置有误，验证执行未完成',
    'source_error': '验证输入文件不可用，验证执行未完成',
    'tool_error': '验证器异常退出或返回内容无法识别，验证执行未完成',
    'timeout': '验证器达到时间上限，尚未取得本次完整验证结论',
    'output_limit': '验证器输出达到上限并被终止，尚未取得本次完整验证结论',
}


def classify_verification(result: Mapping[str, Any]) -> Dict[str, Any]:
    """Separate a completed diagnostic from a proof verdict or execution failure."""
    classified = dict(result)
    status = classified.get('status', 'tool_error')
    outcome = status if status in {'proved', 'unproved'} else 'inconclusive'
    classified['execution_status'] = 'error' if status in _EXECUTION_ERRORS or status not in _REASONS else 'complete'
    classified['verification_outcome'] = outcome
    classified['proven'] = True if outcome == 'proved' else False if outcome == 'unproved' else None
    explanation = _REASONS.get(status, _REASONS['tool_error'])
    if status == 'unsupported' and classified.get('proof_scope') == 'core_selection':
        explanation = '本地预筛选跳过，未进入验证'
    detail = classified.get('reason')
    classified['reason'] = (detail if isinstance(detail, str) and detail.startswith(explanation)
                            else explanation + ('：' + str(detail) if detail else ''))
    return classified


def _fixed_output_diagnostic(output: str, support: Mapping[str, Any]) -> bool:
    """Attribute primary errors in the fixed library to the tool, not a spec.

    Notes may mention a trait declaration in the library when a user expression
    has the wrong type; only an error's primary source location counts here.
    """
    expected = str(support['path'])
    headers = list(_ERROR_HEADER.finditer(output))
    for index, header in enumerate(headers):
        end = headers[index + 1].start() if index + 1 < len(headers) else len(output)
        block = output[header.end():end]
        primary = re.search(r'^\s*-->\s+(.+?):\d+:\d+\s*$', block, re.M)
        if primary is not None and primary.group(1) in {expected, Path(expected).name}:
            return True
        if re.search(r"could(?:n't| not) read.*" + re.escape(expected), header.group(1)):
            return True
    return False


class UnsupportedSource(SourceError):
    """Source configuration cannot preserve ordinary Rust execution semantics."""


def _reject_conditional_compilation(text: str) -> None:
    clean = mask_source(text)
    if re.search(r'#\s*!?\s*\[\s*(?:cfg|cfg_attr|test|bench)\b', clean) or re.search(r'\bcfg\s*!', clean):
        raise UnsupportedSource(
            'conditional compilation (cfg/cfg_attr/cfg!/test/bench) is not supported '
            'for transferring ordinary Rust source into Verus: compiler configuration '
            'can exclude functions or change their behavior'
        )


def _reject_trusted(text: str) -> None:
    clean = mask_source(text)
    if re.search(r'\b(?:assume|admit|assume_specification)\s*[!(\[]', clean):
        raise SourceError('generated verification material contains an unchecked assumption')
    if re.search(r'\b(?:external_body|external_fn_specification|exec_spec_unverified|trusted|axiom)\b', clean):
        raise SourceError('generated verification material would trust an unchecked function body')
    if re.search(r'#\s*!?\s*\[\s*(?:verifier|verus)\s*::\s*external\b', clean):
        raise SourceError('verification material excludes a Rust source item')
    if re.search(r'\b(?:unimplemented|todo)\s*!', clean):
        raise SourceError('verification material contains an executable placeholder')


def validate_function_attributes(value: Any) -> list:
    """Accept function proof settings that keep all verification obligations."""
    if not isinstance(value, list):
        raise SourceError('attributes must be an array of function proof attribute strings')
    checked = []
    for attribute in value:
        if not isinstance(attribute, str):
            raise SourceError('attributes entries must be strings')
        match = re.fullmatch(
            r'\s*#\[\s*verifier\s*::\s*(?:nonlinear|spinoff_prover|'
            r'loop_isolation\s*\(\s*(?:true|false)\s*\)|'
            r'rlimit\s*\(\s*([0-9]+(?:\.[0-9]+)?)\s*\))\s*\]\s*', attribute)
        if match is None:
            raise SourceError('unsupported function proof attribute: ' + attribute)
        if match.group(1) is not None:
            limit = float(match.group(1))
            if not math.isfinite(limit) or limit <= 0:
                raise SourceError('verifier::rlimit must be a finite positive number')
        checked.append(attribute)
    return checked


def validate_spec_definitions(spec: str) -> None:
    """Allow mathematical and proof definitions in the generated module."""
    _reject_trusted(spec)
    clean = mask_source(spec)
    for definition in re.finditer(r'\bfn\b', clean):
        if not re.search(r'\b(?:spec|proof)\s*$', clean[:definition.start()]):
            raise SourceError('spec must not define replacement executable functions')


def compose_verus(code: str, contract: Mapping[str, Any], *, exclude_main: bool = False) -> str:
    """Insert each function's contract and module-scoped mathematical definitions.

    ``functions`` groups ``name``, ``spec``, ``contract`` and optional proof
    ``attributes`` for each target.
    Non-output bodies are copied verbatim. Output lifting has a separate AST
    audit and preserves the original source snapshot.
    With exclude_main, the original main item is retained outside verus! and
    is explicitly outside this function-level proof.
    """
    _reject_conditional_compilation(code)
    main_source = ''
    crate_attributes = ''
    if exclude_main:
        from .function_scope import separate_main
        scope = separate_main(code)
        code, main_source = scope.proof_source, scope.main_source
        crate_attributes = scope.crate_attributes
    from .output_lifting import prepare_output_trace, OutputTraceUnsupported
    from .output_support import OUTPUT_MODULE_DECLARATION, split_output_support_reference
    try:
        code = prepare_output_trace(code).verification_source
    except OutputTraceUnsupported as exc:
        raise UnsupportedSource(str(exc)) from exc
    code, output_support = split_output_support_reference(code)
    inventory = inspect_source(code)
    if not inventory['functions']:
        raise SourceError('source has no explicit function definitions')
    if re.search(r'\bverus\s*!', mask_source(code)):
        raise SourceError('the submitted source is already a Verus unit')
    _reject_trusted(code)
    groups = contract.get('functions')
    if not isinstance(groups, list):
        raise SourceError('a Verus unit requires a functions array')
    functions = inventory['functions']
    changes = []
    specs = []
    seen = set()
    for group in groups:
        if not isinstance(group, Mapping):
            raise SourceError('function specification entries must be objects')
        name, spec, text = group.get('name'), group.get('spec'), group.get('contract')
        if exclude_main and name in {'main', 'r#main'}:
            raise SourceError('main is outside the selected proof scope and cannot receive a contract')
        if not isinstance(name, str) or not isinstance(spec, str) or not isinstance(text, str):
            raise SourceError('function specification requires name, spec and contract text')
        matches = [fn for fn in functions if fn['name'] == name]
        if len(matches) != 1:
            raise SourceError('specification function must match exactly one explicit definition: ' + name)
        if name in seen:
            raise SourceError('duplicate specification for function: ' + name)
        seen.add(name)
        attributes = validate_function_attributes(group.get('attributes', []))
        fn = matches[0]
        if attributes:
            start = function_declaration_start(code, fn['start_offset'])
            changes.append((start, start, '\n' + '\n'.join(attributes) + '\n'))
        validate_spec_definitions(spec)
        specs.append('mod ' + spec_namespace(name) + ' {\nuse super::*;\n' + spec + '\n}')
        _reject_trusted(text)
        if not text.strip():
            continue
        changes.append((fn['body_start'], fn['body_start'], '\n' + text + '\n'))
        if fn['return_type']:
            if re.search(r'\bresult\b', fn['signature'].split('->', 1)[0]):
                raise SourceError('return binder result conflicts with a parameter: ' + name)
            changes.append((fn['return_start'], fn['return_end'], '(result: ' + fn['return_type'] + ')'))
    composed = code
    for start, end, replacement in sorted(changes, reverse=True):
        composed = composed[:start] + replacement + composed[end:]
    # Check explicit source bodies independently after the offset edits.
    for fn in functions:
        original_body = code[fn['body_start']:fn['end_offset']]
        if original_body not in composed:
            raise SourceError('annotation composition changed an implementation body: ' + fn['name'])
    spec_text = '\n\n'.join(specs)
    header = OUTPUT_MODULE_DECLARATION if output_support else ''
    loop_attr = '#![verifier::loop_isolation(false)]\n'
    unit = crate_attributes + loop_attr + header + 'use vstd::prelude::*;\n\nverus! {\n' + composed + '\n\n' + spec_text + '\n}\n'
    return unit + ('\n' + main_source + '\n' if main_source else '')


def preflight_verus_support(code: str, *, exclude_main: bool = False,
                            crate_type: Optional[str] = None) -> None:
    """Fast, zero-LLM Verus `--no-verify` check to catch unsupported Rust stdlib/syntax early.

    Raises UnsupportedSource only when Verus explicitly reports an unsupported
    language or library feature (e.g. `[T]::sort`), saving all downstream LLM tokens.
    """
    verus_cmd = discover_verus()
    if verus_cmd is None:
        return
    unit = compose_verus(code, {'functions': []}, exclude_main=exclude_main)
    import tempfile
    from .output_support import materialize_output_support
    with tempfile.TemporaryDirectory(prefix='carina_verus_preflight_') as tmp:
        unit_path = Path(tmp) / 'preflight.rs'
        materialize_output_support(unit_path, unit)
        unit_path.write_text(unit, encoding='utf-8')
        command = list(verus_cmd)
        if any('{file}' in token for token in command):
            command = [token.format(file=str(unit_path)) for token in command]
        else:
            command.append(str(unit_path))
        command.append('--no-verify')
        if crate_type:
            command.extend(['--crate-type', crate_type])
        proc = run_process(command, cwd=Path(tmp), timeout=20.0, memory_mb=4096, output_limit=65536)
        if proc.get('timed_out') or proc.get('returncode', 0) == 0:
            return
        output = (proc.get('stderr', '') + '\n' + proc.get('stdout', '')).strip()
        if not _UNSUPPORTED.search(output):
            return
        headers = [m.group(0).strip() for m in _ERROR_HEADER.finditer(output)
                   if _UNSUPPORTED.search(m.group(0))]
        detail = headers[0] if headers else 'Verus 不支持该源码中的 Rust 特性或标准库调用'
        raise UnsupportedSource(detail)


def _command_tokens(command: Union[str, Sequence[str]]) -> Sequence[str]:
    tokens = shlex.split(command) if isinstance(command, str) else [str(x) for x in command]
    if not tokens:
        raise ValueError('Verus command is empty')
    for token in tokens:
        if token.startswith(('--no-verify', '--no-check', '--lifetime-check')):
            raise ValueError('Verus command must not skip proof checking: ' + token)
        for _literal, field, spec, conversion in string.Formatter().parse(token):
            if field is not None and (field != 'file' or spec or conversion):
                raise ValueError('Verus command templates support only {file}')
    return tokens


def discover_verus(command: Optional[Union[str, Sequence[str]]] = None) -> Optional[Sequence[str]]:
    if command:
        return _command_tokens(command)
    configured = os.environ.get('CARINA_VERUS_CMD') or get_config().verus_command
    if configured:
        return _command_tokens(configured)
    executable = shutil.which('verus')
    if executable:
        return [executable]
    tools = ROOT / '.tools'
    local = tools / 'verus'
    if local.is_file() and os.access(local, os.X_OK):
        return [str(local.resolve())]
    for path in sorted(tools.glob('verus*/**/verus')):
        if path.is_file() and os.access(path, os.X_OK):
            return [str(path.resolve())]
    return None


def configured_verus_timeout(default: Optional[float] = None) -> float:
    """Resolve seconds from environment, then run.config, without executing."""
    if default is None:
        default = get_config().verus_timeout
    try:
        timeout = float(os.environ.get('CARINA_VERUS_TIMEOUT', default))
    except (TypeError, ValueError):
        raise ValueError('CARINA_VERUS_TIMEOUT 必须是大于 0 的有限秒数') from None
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('CARINA_VERUS_TIMEOUT 必须是大于 0 的有限秒数')
    return timeout


def parse_verus_output(output: str, returncode: Optional[int]) -> Dict[str, Any]:
    summaries = list(_SUMMARY.finditer(output))
    verified, errors = (int(summaries[-1].group(1)), int(summaries[-1].group(2))) if summaries else (0, 0)
    counts = {'verified': verified, 'proved': verified, 'errors': errors, 'total': verified + errors}
    headers = list(_ERROR_HEADER.finditer(output))
    unsupported_headers = [header for header in headers
                           if not header.group(0).startswith('error[E')
                           and _UNSUPPORTED.search(header.group(1))]
    compiler_errors = [header for header in headers if header.group(0).startswith('error[E')]
    input_errors = [header for header in headers
                    if header.group(0).startswith('error[E')
                    or (not _PROOF_ERROR.search(header.group(1))
                        and not header.group(1).lower().startswith('aborting due to'))]
    reason = None
    if re.search(r'GLIBC(?:XX)?_[\d.]+.*not found|error while loading shared libraries|Resource temporarily unavailable|Could not find.*(?:z3|rustc)|rustup.*(?:not installed|error)', output, re.I):
        status = 'environment_error'
        reason = next((line.strip() for line in output.splitlines() if line.strip()), None)
    elif returncode not in (0, 1) or re.search(r'panicked at|internal compiler error|segmentation fault|stack overflow|fatal runtime error|thread .*panicked|\bSIG(?:SEGV|ABRT|KILL)\b', output, re.I):
        status = 'tool_error'
        reason = '验证进程异常退出（returncode=' + str(returncode) + '）'
    elif len({(int(match.group(1)), int(match.group(2))) for match in summaries}) > 1:
        status = 'tool_error'
        reason = '同一输出中出现相互冲突的验证摘要'
    elif unsupported_headers:
        status = 'unsupported'
        reason = unsupported_headers[0].group(0)
    elif compiler_errors:
        status = 'spec_error'
        reason = compiler_errors[0].group(0)
    elif summaries and errors:
        # The verifier's failed-goal summary establishes that proof was
        # attempted. Its diagnostic wording is not a proof-error whitelist.
        status = 'unproved'
        reason = next((header.group(0) for header in headers
                       if not header.group(1).lower().startswith('aborting due to')), None)
    elif input_errors:
        status = 'spec_error'
        reason = input_errors[0].group(0)
    elif summaries and returncode == 0:
        status = 'proved' if verified else 'no_goals'
    else:
        status = 'tool_error'
        reason = '验证器未返回有效的验证摘要' if not summaries else '退出码与成功摘要不一致'
    result = {'status': status, 'counts': counts,
              'proof_scope': 'submitted_verus_unit', 'program_proved': False}
    if reason:
        result['reason'] = reason
    return classify_verification(result)


class RustVerifier:
    def __init__(self, command: Optional[Union[str, Sequence[str]]] = None, timeout: Optional[float] = None,
                 crate_type: Optional[str] = None):
        self.timeout = configured_verus_timeout() if timeout is None else float(timeout)
        self.crate_type = crate_type
        self.command_error = None
        try:
            if crate_type not in (None, 'lib'):
                raise ValueError('supported verification crate type: lib')
            self.command = discover_verus(command)
        except ValueError as exc:
            self.command = None
            self.command_error = str(exc)

    def verify(self, path: Path, out_dir: Path) -> Dict[str, Any]:
        path, out_dir = Path(path).resolve(), Path(out_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        log = out_dir / 'verification.log'
        base = {'unit': str(path), 'log': str(log), 'proof_scope': 'submitted_verus_unit',
                'program_proved': False, 'proven': False,
                'counts': {'verified': 0, 'proved': 0, 'errors': 0, 'total': 0}}
        if not self.command:
            reason = self.command_error or 'Verus is unavailable; configure CARINA_VERUS_CMD or install verus on PATH'
            log.write_text(reason + '\n', encoding='utf-8')
            result = {**base, 'status': 'configuration_error' if self.command_error else 'unavailable',
                      'reason': reason, 'command': [], 'returncode': None}
        elif not path.is_file():
            reason = 'verification source does not exist: ' + str(path)
            log.write_text(reason + '\n', encoding='utf-8')
            result = {**base, 'status': 'source_error', 'reason': reason, 'command': [], 'returncode': None}
        else:
            try:
                source = path.read_text(encoding='utf-8')
                _reject_conditional_compilation(source)
                _reject_trusted(source)
                from .output_support import OutputSupportError, materialize_output_support
                support = materialize_output_support(path, source)
                if support is not None:
                    base['output_support'] = support
                    try:
                        library = Path(support['path']).read_text(encoding='utf-8')
                        _reject_conditional_compilation(library)
                        _reject_trusted(library)
                    except SourceError as exc:
                        raise OutputSupportError('fixed stdout support is invalid: ' + str(exc)) from exc
                command = [token.replace('{file}', str(path)) for token in self.command]
                if not any('{file}' in token for token in self.command):
                    command.append(str(path))
                if self.crate_type == 'lib':
                    command.extend(['--crate-type', 'lib'])
                run = run_process(command, cwd=out_dir, timeout=self.timeout, memory_mb=4096, output_limit=4 * 1024 * 1024)
                output = run['stdout'] + run['stderr']
                log.write_text(output, encoding='utf-8')
                result = {**base, **parse_verus_output(output, run['returncode']),
                          'command': command, 'returncode': run['returncode'],
                          'duration_seconds': run.get('duration_seconds', 0)}
                if support is not None and _fixed_output_diagnostic(output, support):
                    result.update(status='tool_error', reason='固定输出支持库发生错误；完整诊断保留在验证日志中')
                if run['status'] in {'timeout', 'output_limit', 'unavailable'}:
                    result.update(status=run['status'])
                    result.pop('reason', None)
                restricted = any(token.startswith(('--verify-only', '--verify-function', '--verify-module', '--verify-root')) for token in command)
                if restricted:
                    result.update(proof_scope='selected_functions', program_proved=False)
                    if result['status'] == 'proved':
                        result['status'] = 'partial'
                        result.pop('reason', None)
            except UnsupportedSource as exc:
                log.write_text(str(exc) + '\n', encoding='utf-8')
                result = {**base, 'status': 'unsupported', 'reason': str(exc), 'command': [], 'returncode': None}
            except SourceError as exc:
                log.write_text(str(exc) + '\n', encoding='utf-8')
                result = {**base, 'status': 'spec_error', 'reason': str(exc), 'command': [], 'returncode': None}
            except OSError as exc:
                log.write_text(str(exc) + '\n', encoding='utf-8')
                result = {**base, 'status': 'tool_error', 'reason': str(exc), 'command': [], 'returncode': None}
            except ValueError as exc:
                log.write_text(str(exc) + '\n', encoding='utf-8')
                result = {**base, 'status': 'configuration_error', 'reason': str(exc), 'command': [], 'returncode': None}
        result = classify_verification(result)
        (out_dir / 'verification.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
        return result
