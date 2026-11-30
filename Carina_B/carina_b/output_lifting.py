"""Deterministic, source-audited lifting of integer stdout into a ghost trace.

The bridge covers ordinary, successfully executed Rust stdout formatting with
literal format strings and default integer Display.  It does not model an OS
write failure, buffering, concurrency or the behaviour of unsupported macros.
"""
from __future__ import annotations

import hashlib
import re
import shutil
import tempfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Tuple

from .inventory import SourceError, inspect_source, mask_source, strip_comments
from .process import run_process
from .rust_syntax import parse_rust
from .output_support import OUTPUT_MODULE_DECLARATION, SUPPORT


TRACE = '_carina_output_trace'
INTEGER_TYPES = ('i8', 'i16', 'i32', 'i64', 'i128', 'isize',
                 'u8', 'u16', 'u32', 'u64', 'u128', 'usize')


class OutputTraceUnsupported(SourceError):
    """The ordinary Rust input cannot be faithfully lifted by this bridge."""


@dataclass(frozen=True)
class OutputTracePlan:
    active: bool
    source: str
    verification_source: str
    functions: Dict[str, Any]
    manifest: Dict[str, Any]


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _apply(source: str, edits: List[Tuple[int, int, str]]) -> str:
    cursor = len(source)
    for start, end, replacement in sorted(edits, reverse=True):
        if not 0 <= start <= end <= cursor:
            raise OutputTraceUnsupported('输出转换的源码范围发生重叠')
        source = source[:start] + replacement + source[end:]
        cursor = start
    return source


def _bytes(text: str) -> str:
    return 'seq![' + ', '.join(str(byte) + 'u8' for byte in text.encode('utf-8')) + ']'


def _format_parts(text: str) -> list:
    parts, literal, cursor = [], [], 0

    def flush():
        if literal:
            parts.append(('literal', ''.join(literal)))
            literal.clear()

    while cursor < len(text):
        character = text[cursor]
        if character == '{':
            if text[cursor:cursor + 2] == '{{':
                literal.append('{')
                cursor += 2
                continue
            flush()
            end = text.find('}', cursor + 1)
            if end < 0:
                raise OutputTraceUnsupported('输出格式字符串中的花括号不完整')
            field = text[cursor + 1:end]
            debug = field.endswith(':?')
            name = field[:-2] if debug else field
            if name and not name.isdecimal() and not name.isidentifier():
                raise OutputTraceUnsupported('输出迹暂支持 {}、{0}、{name} 及整数 {:?}，此处使用了其他格式：{' + field + '}')
            parts.append(('field_debug' if debug else 'field', name))
            cursor = end + 1
        elif character == '}':
            if text[cursor:cursor + 2] != '}}':
                raise OutputTraceUnsupported('输出格式字符串含未配对的右花括号')
            literal.append('}')
            cursor += 2
        else:
            literal.append(character)
            cursor += 1
    flush()
    return parts


def _string_literals(expr: str) -> list:
    """Extract unique Rust &str literals (`"..."` / `r#"..."#`) from an expression."""
    src = strip_comments(expr)
    found = []
    seen = set()
    i, size = 0, len(src)
    while i < size:
        raw = re.match(r'(?:br|cr|r)(#{0,255})"', src[i:])
        if raw and (i == 0 or not (src[i - 1].isalnum() or src[i - 1] == '_')):
            is_str = src[i] == 'r'
            end_marker = '"' + raw.group(1)
            end = src.find(end_marker, i + raw.end())
            if end < 0:
                break
            end += len(end_marker)
            lit = src[i:end]
            if is_str and lit not in seen:
                seen.add(lit)
                found.append(lit)
            i = end
            continue
        if src[i] == '"':
            is_byte = i > 0 and src[i - 1] == 'b'
            start = i
            i += 1
            while i < size:
                if src[i] == '\\':
                    i += 2
                elif src[i] == '"':
                    i += 1
                    break
                else:
                    i += 1
            lit = src[start:min(i, size)]
            if not is_byte and lit not in seen:
                seen.add(lit)
                found.append(lit)
        elif src[i] == "'":
            ch = re.match(r"'(?:\\(?:u\{[0-9a-fA-F_]+\}|x[0-9a-fA-F]{2}|.)|[^'\\\n])'", src[i:])
            i += ch.end() if ch else 1
        else:
            i += 1
    return found


def _print_material(site: dict, number: int) -> dict:
    if site.get('error'):
        raise OutputTraceUnsupported(str(site['error']))
    if site.get('context') != 'statement' or site.get('in_print_argument'):
        raise OutputTraceUnsupported('输出迹暂支持独立的 print!/println! 语句')
    if site.get('path') not in {'print', 'println', 'std::print', 'std::println'}:
        raise OutputTraceUnsupported('输出宏路径不是标准 stdout 宏')
    arguments, positional, named = [], [], {}
    for argument in site['args']:
        index = len(arguments)
        arguments.append({'source': argument['source'],
                          'temporary': f'_carina_output_arg_{number}_{index}',
                          'name': argument.get('name'), 'captured': False,
                          'debug_only': False})
        if argument.get('name') is None:
            positional.append(index)
        else:
            named[argument['name']] = index
    parts, implicit = [], 0
    for kind, value in _format_parts(site['format']):
        if kind == 'literal':
            parts.append(('literal', value))
            continue
        if value == '':
            if implicit >= len(positional):
                raise OutputTraceUnsupported('输出格式的隐式参数没有对应的实际参数')
            index = positional[implicit]
            implicit += 1
        elif value.isdecimal():
            position = int(value)
            if position >= len(positional):
                raise OutputTraceUnsupported('输出格式的位置参数超出实际参数范围')
            index = positional[position]
        else:
            if value not in named:
                named[value] = len(arguments)
                arguments.append({'source': value,
                                  'temporary': f'_carina_output_arg_{number}_{len(arguments)}',
                                  'name': value, 'captured': True,
                                  'debug_only': False})
            index = named[value]
        if kind == 'field_debug':
            arguments[index]['debug_only'] = True
        parts.append(('argument', index))
    if site['macro'] == 'println':
        if parts and parts[-1][0] == 'literal':
            parts[-1] = ('literal', parts[-1][1] + '\n')
        else:
            parts.append(('literal', '\n'))
    bindings = ['let ' + item['temporary'] + ' = (' + item['source'] + ');'
                for item in arguments]
    reveals = []
    seen_lits = set()
    for item in arguments:
        for lit in _string_literals(item['source']):
            if lit not in seen_lits:
                seen_lits.add(lit)
                reveals.append('    reveal_strlit(' + lit + ');')
    append = ' + '.join(_bytes(value) if kind == 'literal' else
                        '_carina_output::render(' + arguments[value]['temporary'] + ')'
                        for kind, value in parts) or 'Seq::<u8>::empty()'
    proof_lines = reveals + ['    ' + TRACE + ' = ' + TRACE + ' + ' + append + ';']
    replacement = (
        f'let _carina_output_stmt_{number}: () = {{\n'
        + '\n'.join(bindings)
        + '\nproof {\n' + '\n'.join(proof_lines) + '\n}\n};'
    )
    probe = '{\n' + '\n'.join(bindings + [
        ('_carina_require_strict_integer(&' if item.get('debug_only') else '_carina_require_integer(&')
        + item['temporary'] + ');' for item in arguments]) + '\n}'
    return {'arguments': arguments, 'parts': parts,
            'replacement': replacement, 'probe': probe}


def _native_check(source: str, phase: str) -> dict:
    compiler = shutil.which('rustc')
    if compiler is None:
        raise OutputTraceUnsupported('输出迹转换需要 rustc 检查原始 Rust 及整数参数类型')
    with tempfile.TemporaryDirectory(prefix='carina_output_check_') as temporary:
        root = Path(temporary)
        path = root / 'input.rs'
        path.write_text(source, encoding='utf-8')
        command = [compiler, '--emit=metadata', '--crate-type', 'lib', '--edition', '2021',
                   '--crate-name', 'carina_trace_input', str(path), '-o', str(root / 'input.rmeta')]
        result = run_process(command, cwd=root, timeout=30, memory_mb=4096, output_limit=65536)
        if result['status'] != 'ok':
            detail = result['stderr'].strip() or result['status']
            raise OutputTraceUnsupported(phase + '检查失败：' + detail[-6000:])
        return {'phase': phase, 'compiler': compiler, 'returncode': result['returncode'],
                'diagnostics': result['stderr'][-6000:]}


def _integer_probe_helper() -> str:
    return (
        '\ntrait _CarinaOutputInteger {}\n'
        + '\n'.join('impl _CarinaOutputInteger for ::core::primitive::' + kind + ' {}' for kind in INTEGER_TYPES)
        + '\nimpl _CarinaOutputInteger for &str {}'
        + '\nfn _carina_require_integer<T: _CarinaOutputInteger>(_: &T) {}\n'
        + '\ntrait _CarinaOutputStrictInteger {}\n'
        + '\n'.join('impl _CarinaOutputStrictInteger for ::core::primitive::' + kind + ' {}' for kind in INTEGER_TYPES)
        + '\nfn _carina_require_strict_integer<T: _CarinaOutputStrictInteger>(_: &T) {}\n'
    )


def _check_context(source: str, parsed: dict, output_functions: list) -> None:
    clean = mask_source(source)
    if re.search(r'\b_carina_(?:output\w*|require_(?:strict_)?integer)\b', clean):
        raise OutputTraceUnsupported('原源码使用了输出迹转换保留的 _carina_output 标识符')
    if re.search(r'#\s*!?\s*\[\s*(?:cfg|cfg_attr)\b', clean):
        raise OutputTraceUnsupported('输出迹暂不支持条件编译上下文')
    for item in parsed['items']:
        if item['kind'] not in {'function', 'use', 'type'}:
            raise OutputTraceUnsupported('输出迹暂不支持可能含有隐藏输出的顶层定义：' + item['kind'])
        if item['kind'] == 'use':
            text = item['source']
            if re.search(r'\b(?:print|println)\b', text) or not re.match(r'\s*(?:pub\s+)?use\s+(?:::)?(?:std|core)::', text):
                raise OutputTraceUnsupported('输出迹暂不支持可能改写输出宏绑定的 use 声明：' + text)
    output_names = {item['name'] for item in output_functions}
    for function in parsed['functions']:
        if function['unsupported']:
            raise OutputTraceUnsupported(function['unsupported'][0]['reason'])
        for macro in function['macros']:
            if macro['macro'] not in {'print', 'println'}:
                raise OutputTraceUnsupported('输出迹暂不展开其他宏：' + macro['path'])
        for call in function['calls']:
            if call['callee'].split('::')[-1] in output_names:
                raise OutputTraceUnsupported('输出迹暂不支持跨函数调用打印函数：' + call['callee'])
        for call in function['method_calls']:
            if call['method'] in {'write', 'write_all', 'write_fmt', 'flush', 'print', 'println'}:
                raise OutputTraceUnsupported('输出迹暂不支持其他输出接口：' + call['method'])
    for function in output_functions:
        if re.sub(r'\s+', '', function['return_type']) != '()':
            raise OutputTraceUnsupported('输出迹首版仅支持返回 () 的打印函数：' + function['name'])
        signature = function['signature']
        if not signature.startswith('fn ') or re.search(r'\bfn\s+\w+\s*<', signature):
            raise OutputTraceUnsupported('输出迹首版支持普通非泛型函数：' + function['name'])
        outside = clean[:function['start']] + clean[function['end']:]
        inside = clean[function['body_start'] + 1:function['body_end'] - 1]
        if re.search(r'\b' + re.escape(function['name']) + r'\b', outside + inside):
            raise OutputTraceUnsupported('输出迹暂不支持引用或间接调用打印函数：' + function['name'])


@lru_cache(maxsize=128)
def prepare_output_trace(source: str) -> OutputTracePlan:
    """Create a reproducible verification-only trace model of supported prints."""
    original_hash = _sha256(source)
    if not re.search(r'\b(?:print|println)\s*!', mask_source(source)):
        return OutputTracePlan(False, source, source, {},
                               {'active': False, 'original_sha256': original_hash,
                                'lifted_sha256': original_hash})
    parsed = parse_rust(source)
    output_functions = [function for function in parsed['functions'] if function['prints']]
    if not output_functions:
        raise OutputTraceUnsupported('发现输出宏，但它不在可提升的顶层函数中')
    _check_context(source, parsed, output_functions)
    original_check = _native_check(source, '原始 Rust')
    materials, sites, probe_edits = {}, [], []
    number = 0
    for function in output_functions:
        for site in function['prints']:
            material = _print_material(site, number)
            number += 1
            materials[(site['start'], site['end'])] = material
            probe_edits.append((site['start'], site['end'], material['probe']))
            sites.append({'function': function['name'], 'start': site['start'], 'end': site['end'],
                          'original': source[site['start']:site['end']], 'format': site['format'],
                          'macro': site['macro'], 'arguments': material['arguments'],
                          'parts': material['parts'], 'replacement': material['replacement']})
    probe = _apply(source, probe_edits) + _integer_probe_helper()
    integer_check = _native_check(probe, '打印参数整数类型')
    inventory = {function['name']: function for function in inspect_source(source)['functions']}
    edits, functions = [], {}
    for function in output_functions:
        start, end = function['body_start'] + 1, function['body_end'] - 1
        local_edits = []
        for site in function['prints']:
            local_edits.append((site['start'] - start, site['end'] - start,
                                materials[(site['start'], site['end'])]['replacement']))
        for returned in function['returns']:
            value = returned['expression']
            if value is not None and not re.fullmatch(r'\(\s*\)', value):
                raise OutputTraceUnsupported('输出迹暂支持 return; 或 return ();：' + function['name'])
            local_edits.append((returned['start'] - start, returned['end'] - start,
                                'return Ghost(' + TRACE + ')'))
        body = _apply(source[start:end], local_edits)
        body = ('{\nlet ghost mut ' + TRACE + ': Seq<u8> = Seq::empty();\n' +
                'let _carina_output_unit: () = {\n' + body + '\n};\n' +
                'Ghost(' + TRACE + ')\n}')
        edits.append((function['body_start'], function['body_end'], body))
        declaration = inventory[function['name']]
        if declaration['return_start'] is not None:
            edits.append((declaration['return_start'], declaration['return_end'], 'Ghost<Seq<u8>>'))
        else:
            edits.append((function['body_start'], function['body_start'], ' -> Ghost<Seq<u8>> '))
        functions[function['name']] = {
            'expression': 'result@', 'type': 'Seq<u8>', 'encoding': 'UTF-8',
            'meaning': '函数按顺序写入标准输出的完整 UTF-8 字节，包含 println 换行',
        }
    lifted = _apply(source, edits)
    support = SUPPORT.read_text(encoding='utf-8')
    manifest = {
        'active': True, 'version': 'integer-stdout-trace-v1',
        'original_sha256': original_hash, 'lifted_sha256': _sha256(lifted),
        'support_sha256': _sha256(support), 'support_file': '_carina_output.rs',
        'support_mode': 'checked_external_module',
        'parser': 'syn', 'offset_unit': 'unicode_codepoints',
        'functions': functions, 'print_sites': sites,
        'checks': [original_check, integer_check],
        'boundary': ('确定性 AST 转换和原 Rust/整数类型编译检查；覆盖成功执行的固定格式整数 stdout 字节。'
                     '不覆盖操作系统写入失败、缓冲和并发；此桥接不是对 Rust 标准库和操作系统的形式化证明。'),
    }
    return OutputTracePlan(True, lifted, OUTPUT_MODULE_DECLARATION + lifted, functions, manifest)
