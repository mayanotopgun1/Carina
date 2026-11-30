"""Prepare a specification-only view for requirement back-translation."""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Dict

from .inventory import SourceError, inspect_source, spec_namespace
from .storage import read_json


def translation_input(path: Path, code: str, out: Path) -> Dict[str, Any]:
    if not path.is_file():
        raise ValueError('规约文件不存在，请先运行 agent2：' + str(path))
    specification = read_json(path)
    groups = specification.get('functions') if isinstance(specification, dict) else None
    if not isinstance(groups, list) or not groups:
        raise ValueError('规约文件需要非空的 functions 数组：' + str(path))
    # Output lifting changes a function's interface. Use its saved declaration
    # when available; function bodies and proof annotations are never part of
    # the returned payload.
    lifted = out / '.debug/output_trace_source.rs'
    main_core = out / '.debug/main_core_source.rs'
    source_for_decls = (
        lifted.read_text(encoding='utf-8') if lifted.is_file()
        else main_core.read_text(encoding='utf-8') if main_core.is_file()
        else code
    )
    declarations = inspect_source(source_for_decls)['functions']
    functions = []
    for group in groups:
        if not isinstance(group, dict):
            raise ValueError('functions 每项需要是函数规约对象')
        name, definitions, contract = (group.get(key) for key in ('name', 'spec', 'contract'))
        if not isinstance(name, str) or not isinstance(definitions, str) or not isinstance(contract, str):
            raise ValueError('函数规约需要 name、spec 和 contract 字符串')
        if not contract.strip():
            continue
        matches = [fn for fn in declarations if fn['name'] == name]
        if len(matches) != 1:
            raise SourceError('回译规约的函数无法唯一对应源码签名：' + name)
        fn = matches[0]
        signature = group.get('signature') or fn['signature']
        if not group.get('signature') and fn['return_type'] and not fn['return_type'].lstrip().startswith('(result:'):
            start, end = fn['return_start'] - fn['start_offset'], fn['return_end'] - fn['start_offset']
            signature = signature[:start] + '(result: ' + fn['return_type'] + ')' + signature[end:]
        function = {'name': name, 'signature': signature,
                    'spec': 'mod ' + spec_namespace(name) + ' {\n' + definitions + '\n}',
                    'contract': contract}
        if 'concept_mapping' in group:
            function['concept_mapping'] = copy.deepcopy(group['concept_mapping'])
        if 'binding' in group:
            function['binding'] = copy.deepcopy(group['binding'])
        functions.append(function)
    if not functions:
        raise ValueError('规约文件没有可回译的函数合约：' + str(path))
    payload = {'functions': functions}
    if any('_carina_output::' in item['spec'] + item['contract']
           for item in functions):
        from .output_support import OUTPUT_MODULE_DECLARATION
        from .repair_context import output_repair_context
        context = output_repair_context(OUTPUT_MODULE_DECLARATION, '')
        if 'output_model' in context:
            payload['output_model'] = context['output_model']
    return payload
