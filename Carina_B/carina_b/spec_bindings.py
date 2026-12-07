"""Render and track the Round2 changes to a requirement-derived skeleton."""
from __future__ import annotations

import copy
import re
from typing import Any, Dict, Mapping, Set

from .body_guard import replace_and_verify_bodies
from .contract_goals import assemble_contract, contract_goals
from .inventory import SourceError, mask_source, spec_namespace
from .proof_annotations import apply_annotations, strip_annotations, validate_annotations
from .verifier import _reject_trusted, validate_function_attributes, validate_spec_definitions


_SYMBOL = r'[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)?'
_SLOT = re.compile(r'\{\{\s*(' + _SYMBOL + r')\s*\}\}')
_PAIRS = {'(': ')', '[': ']', '{': '}'}
_LOOP_CLAUSE = re.compile(r'(?:invariant_except_break|invariant|decreases)\b')
_CONTRACT_ITEMS = re.compile(r'\b(?:fn|mod|use|impl|struct|enum|trait|const|static|extern|proof|exec)\b')


def _slots(text: str) -> list:
    """Return actual template slots, leaving comments and string literals alone."""
    clean = mask_source(text)
    expected = []
    for char in clean:
        if char in _PAIRS:
            expected.append(_PAIRS[char])
        elif char in ')]}':
            if not expected or expected.pop() != char:
                raise ValueError('抽象规约包含不完整的分隔符')
    if expected:
        raise ValueError('抽象规约包含不完整的分隔符')
    # Double closing/opening braces also occur in ordinary nested Verus
    # expressions. Only the explicit identifier-shaped pattern is a slot.
    return list(_SLOT.finditer(clean))


def _all_slots(value: Mapping[str, Any]) -> Set[str]:
    texts = [value['contract']]
    texts.extend(item['text'] for item in value.get('annotations', []))
    return {match.group(1) for text in texts for match in _slots(text)}


def validate_abstract_spec(value: Mapping[str, Any]) -> None:
    """Validate the complete, source-independent Round1 hand-off."""
    required = {'spec', 'contract', 'concept_mapping'}
    optional = {'annotations', 'attributes'}
    if (not isinstance(value, Mapping) or not required <= set(value)
            or set(value) - required - optional):
        raise ValueError('Round1 需要 spec、contract、concept_mapping，可另含 annotations、attributes')
    if not isinstance(value['spec'], str) or not isinstance(value['contract'], str):
        raise ValueError('Round1 spec 和 contract 必须是文本')
    if re.search(r'(?<![\w#])fn\s+(?:r#)?[A-Za-z_]\w*\s*(?:<|\()', mask_source(value['contract'])):
        raise ValueError('contract 仅填写 requires/ensures 等合约条款，不要包含 fn 函数签名')
    if _slots(value['spec']):
        raise ValueError('数学定义使用自身形参，占位符仅用于合约和证明注解')
    _reject_trusted(value['spec'])
    _reject_trusted(value['contract'])
    mapping = value['concept_mapping']
    if not isinstance(mapping, list):
        raise ValueError('concept_mapping 必须是数组')
    declared = set()
    for item in mapping:
        if not isinstance(item, Mapping) or set(item) != {'concept', 'spec_symbols'}:
            raise ValueError('concept_mapping 每项包含 concept 和 spec_symbols')
        if not isinstance(item['concept'], str) or not item['concept'].strip():
            raise ValueError('concept 必须说明抽象符号的含义')
        symbols = item['spec_symbols']
        if not isinstance(symbols, list) or not symbols:
            raise ValueError('spec_symbols 必须是非空符号数组')
        for symbol in symbols:
            if not isinstance(symbol, str) or not re.fullmatch(_SYMBOL, symbol):
                raise ValueError('spec_symbols 使用抽象标识符或数学函数名.形参名')
            if symbol == 'spec':
                raise ValueError('spec 是数学定义模块的保留占位符')
            declared.add(symbol)
    annotations = value.get('annotations', [])
    if not isinstance(annotations, list):
        raise ValueError('annotations 必须是数组')
    abstract_annotations, abstract_sites = [], []
    for index, item in enumerate(annotations):
        if (not isinstance(item, Mapping)
                or set(item) != {'kind', 'text', 'description'}
                or item['kind'] not in {'proof', 'invariant'}
                or not isinstance(item['text'], str) or not item['text'].strip()
                or not isinstance(item['description'], str) or not item['description'].strip()):
            raise ValueError('抽象注解包含 kind、text、description，kind 为 proof 或 invariant')
        identifier = 'abstract.annotation' + str(index)
        abstract_sites.append({'id': identifier, 'kind': item['kind']})
        text = _render(item['text'], {}, '_carina_abstract_spec', abstract=True)
        abstract_annotations.append({'site': identifier, 'kind': item['kind'], 'text': text})
    validate_annotations({'reason': 'Validate the frozen abstract proof templates.',
                          'annotations': abstract_annotations}, abstract_sites)
    validate_function_attributes(value.get('attributes', []))
    missing = _all_slots(value) - declared - {'spec'}
    if missing:
        raise ValueError('未说明含义的抽象符号：' + ', '.join(sorted(missing)))


def required_symbols(first: Mapping[str, Any]) -> Set[str]:
    """Symbols Round2 must bind; the module slot is supplied locally."""
    validate_abstract_spec(first)
    return _all_slots(first) - {'spec'}


def specification_goals(first: Mapping[str, Any]) -> list:
    """List the original targets used to track binding and rewrites."""
    validate_abstract_spec(first)
    goals = [dict(item) for item in contract_goals(first['contract'])]
    goals.extend({'id': 'annotation:' + str(index), 'kind': item['kind'],
                  'text': item['text'], 'description': item['description']}
                 for index, item in enumerate(first.get('annotations', [])))
    return goals


def _rewrite_texts(response: Mapping[str, Any]) -> Dict[str, str]:
    return {item['target']: item['text'] for item in response.get('rewrites', [])}


def revised_contract_goals(first: Mapping[str, Any], response: Mapping[str, Any]) -> list:
    """Use original goal IDs with the proposed text when checking bindings."""
    rewrites = _rewrite_texts(response)
    goals = [{**goal, 'text': rewrites.get(goal['id'], goal['text'])}
             for goal in contract_goals(first['contract'])]
    if 'decreases' in response:
        goals.append({'id': 'contract.decreases', 'kind': 'decreases', 'text': response['decreases']})
    return goals


def _validate_contract_rewrite(text: str, kind: str) -> None:
    _reject_trusted(text)
    clean = mask_source(text).strip()
    if not clean or _CONTRACT_ITEMS.search(clean):
        raise ValueError('合约改写需要非空条件，不能插入源码项')
    _slots(text)
    if kind == 'contract':
        if not re.match(r'(?:requires|ensures|recommends|decreases|returns|opens_invariants|no_unwind)\b', clean):
            raise ValueError('完整合约改写需要从合约条款开始')
        return
    parsed = contract_goals('requires\n' + text)
    if (len(parsed) != 1 or parsed[0]['kind'] != 'requires'
            or mask_source(parsed[0]['text']).strip() != clean.rstrip(',').rstrip()):
        raise ValueError('合约改写和 decreases 需要单条表达式，不带条款关键字')


def _validate_round2_edits(value: Mapping[str, Any], goals: list, sites: list) -> Set[str]:
    """Validate editable fragments and return the abstract symbols they use."""
    if 'spec' in value:
        spec = value['spec']
        if not isinstance(spec, str):
            raise ValueError('spec 必须是文本')
        if _slots(spec):
            raise ValueError('数学定义使用自身形参，不含占位符')
        validate_spec_definitions(spec)
    if 'contract' in value:
        contract_text = value['contract']
        if not isinstance(contract_text, str):
            raise ValueError('contract 必须是文本')
        _reject_trusted(contract_text)
        _slots(contract_text)
    if 'body' in value:
        body_text = value['body']
        if not isinstance(body_text, str) or not body_text.strip().startswith('{') or not body_text.strip().endswith('}'):
            raise ValueError('body 必须是完整的 { ... } 函数体')
        _reject_trusted(body_text)
    if 'attributes' in value:
        validate_function_attributes(value['attributes'])
    rewrites = value.get('rewrites', [])
    additions = value.get('annotations', [])
    if not isinstance(rewrites, list) or not isinstance(additions, list):
        raise ValueError('rewrites 和 annotations 必须是数组')
    targets = {goal['id']: goal['kind'] for goal in goals}
    seen = set()
    templates, proof_sites = [], []
    for item in rewrites:
        if (not isinstance(item, Mapping) or set(item) != {'target', 'text'}
                or not isinstance(item['target'], str) or item['target'] not in targets
                or item['target'] in seen or not isinstance(item['text'], str)
                or not item['text'].strip()):
            raise ValueError('rewrites 每项需要唯一的原验证目标 target 和非空 text')
        target, text = item['target'], item['text']
        seen.add(target)
        kind = targets[target]
        if kind in {'proof', 'invariant'}:
            templates.append({'site': target, 'kind': kind, 'text': text})
            proof_sites.append({'id': target, 'kind': kind})
        else:
            _validate_contract_rewrite(text, kind)
    for item in additions:
        if (not isinstance(item, Mapping) or set(item) != {'site', 'kind', 'text'}
                or not isinstance(item['text'], str) or not item['text'].strip()):
            raise ValueError('附加 annotations 每项需要 site、kind 和非空 text')
    for annotations, positions in ((templates, proof_sites), (additions, sites)):
        abstract = [{**item, 'text': _render(item['text'], {}, '_carina_abstract_spec', abstract=True)}
                    for item in annotations]
        validate_annotations({'reason': 'Validate Round2 proof fragments.', 'annotations': abstract}, positions)
    rewritten = _rewrite_texts(value)
    texts = [rewritten.get(goal['id'], goal['text']) for goal in goals]
    if 'contract' in value:
        texts.append(value['contract'])
    texts.extend(item['text'] for item in additions)
    if 'decreases' in value:
        measure = value['decreases']
        if not isinstance(measure, str):
            raise ValueError('decreases 必须是文本')
        _validate_contract_rewrite(measure, 'decreases')
        if any(goal['kind'] == 'contract' and re.search(r'\bdecreases\b',
               mask_source(rewritten.get(goal['id'], goal['text']))) for goal in goals):
            raise ValueError('已有 decreases 条款，请直接改写对应的完整合约')
        texts.append(measure)
    return {slot.group(1) for text in texts for slot in _slots(text)} - {'spec'}


def _validate_expression(expression: str) -> None:
    if not isinstance(expression, str) or not expression.strip():
        raise ValueError('绑定表达式必须是非空文本；无法对应时填写 null')
    _reject_trusted(expression)
    clean = mask_source(expression)
    if '{{' in clean or '}}' in clean:
        raise ValueError('绑定表达式应是实际代码对象，不含抽象占位符')
    if ';' in clean or re.search(
            r'\b(?:let|fn|mod|use|impl|struct|enum|trait|const|static|extern|exec|unsafe|'
            r'if|else|match|for|while|loop|return|break|continue|proof|assert|'
            r'requires|ensures|recommends|invariant|decreases|cfg|cfg_attr)\b', clean):
        raise SourceError('变量对应只接受表达式，不接受语句、控制流或规约条款')
    if re.search(r'\b[A-Za-z_]\w*\s*!\s*[({\[]', clean):
        raise SourceError('变量对应不能插入宏展开')
    if re.search(r'(?<![<>=!])(?:[+*/%&|^-])?=(?!=|>)', clean):
        raise SourceError('变量对应不能修改执行变量')
    expected = []
    for char in clean:
        if char in _PAIRS:
            expected.append(_PAIRS[char])
        elif char in ')]}':
            if not expected or expected.pop() != char:
                raise SourceError('绑定表达式的分隔符不完整')
    if expected:
        raise SourceError('绑定表达式的分隔符不完整')


def validate_binding_response(value: Mapping[str, Any], first: Mapping[str, Any],
                              sites: list = None) -> None:
    """Check edits, symbol mappings and optional legacy proof positions."""
    sites = [] if sites is None else sites
    required = {'bindings'}
    optional = {'locations', 'excluded', 'rewrites', 'spec', 'contract', 'attributes', 'annotations', 'decreases', 'body'}
    if (not isinstance(value, Mapping) or not required <= set(value)
            or set(value) - required - optional):
        raise ValueError('Round2 仅返回 bindings 及允许的规约和证明字段')
    if not isinstance(value['bindings'], list):
        raise ValueError('bindings 必须是数组')
    if 'locations' in value and not isinstance(value['locations'], list):
        raise ValueError('locations 必须是数组')
    if not isinstance(sites, list):
        raise ValueError('sites 必须是本地定位点数组')
    known_sites = {}
    for site in sites:
        if (not isinstance(site, Mapping) or not isinstance(site.get('id'), str)
                or site.get('kind') not in {'proof', 'invariant'} or site['id'] in known_sites):
            raise ValueError('本地定位点需要唯一 id 和注解 kind')
        known_sites[site['id']] = site['kind']
    goals = specification_goals(first)
    symbols = _validate_round2_edits(value, goals, sites)
    declared = {symbol for item in first['concept_mapping'] for symbol in item['spec_symbols']}
    if symbols - declared:
        raise ValueError('规约改写使用了未定义的占位符：' + ', '.join(sorted(symbols - declared)))
    allowed_symbols = symbols | (_all_slots(first) - {'spec'})
    seen = set()
    for item in value['bindings']:
        if not isinstance(item, Mapping) or set(item) != {'symbol', 'expression'}:
            raise ValueError('bindings 每项包含 symbol 和 expression')
        symbol = item['symbol']
        if not isinstance(symbol, str) or symbol not in allowed_symbols or symbol in seen:
            raise ValueError('未知或重复的绑定符号：' + str(symbol))
        seen.add(symbol)
        if item['expression'] is not None:
            _validate_expression(item['expression'])
    if symbols - seen:
        raise ValueError('尚未返回符号对应：' + ', '.join(sorted(symbols - seen)))
    bindings = {item['symbol']: item['expression'] for item in value['bindings']}
    extra_texts = [item['text'] for item in value.get('annotations', [])]
    if 'contract' in value:
        extra_texts.append(value['contract'])
    if 'decreases' in value:
        extra_texts.append(value['decreases'])
    for text in extra_texts:
        if missing := _missing(text, bindings):
            raise ValueError('新增的规约、证明或 decreases 仍有未绑定的符号：' + ', '.join(missing))
    annotations = first.get('annotations', [])
    if annotations or 'locations' in value:
        seen_locations = set()
        for item in value.get('locations', []):
            if not isinstance(item, Mapping) or set(item) != {'annotation', 'site'}:
                raise ValueError('locations 每项包含 annotation 和 site')
            index, site = item['annotation'], item['site']
            if type(index) is not int or not 0 <= index < len(annotations) or index in seen_locations:
                raise ValueError('未知或重复的抽象注解序号：' + str(index))
            seen_locations.add(index)
            if site is not None and (not isinstance(site, str) or site not in known_sites
                                     or known_sites[site] != annotations[index]['kind']):
                raise ValueError('注解位置需要对应同类的本地定位点：' + str(site))
        if seen_locations != set(range(len(annotations))):
            raise ValueError('每个抽象注解都需要位置对应；无法定位时 site 填 null')
    excluded = value.get('excluded', [])
    if not isinstance(excluded, list):
        raise ValueError('excluded 必须是数组')
    known_goals = {item['id'] for item in goals}
    seen_excluded = set()
    for item in excluded:
        if (not isinstance(item, Mapping) or set(item) != {'target', 'reason'}
                or not isinstance(item['target'], str)
                or item['target'] not in known_goals or item['target'] in seen_excluded
                or not isinstance(item['reason'], str) or not item['reason'].strip()):
            raise ValueError('excluded 每项需要唯一的验证目标 target 和具体的范围排除原因 reason')
        seen_excluded.add(item['target'])
    if seen_excluded & _rewrite_texts(value).keys():
        raise ValueError('同一个验证目标不能同时改写和排除')


def _render(text: str, bindings: Mapping[str, Any], namespace: str,
            abstract: bool = False) -> str:
    changes = []
    for match in _slots(text):
        symbol = match.group(1)
        end = match.end()
        if symbol == 'spec':
            replacement = namespace
        elif abstract:
            replacement = '(abstract_' + symbol.replace('.', '_') + ')'
        else:
            expression = bindings[symbol].strip()
            inner = expression
            while inner.startswith('(') and inner.endswith(')'):
                inner = inner[1:-1].strip()
            if text[end:end + 1] == '@' and inner.endswith('@'):
                end += 1
            replacement = (expression if re.fullmatch(r'(?:r#)?[A-Za-z_]\w*', expression)
                           else '(' + expression + ')')
        changes.append((match.start(), end, replacement))
    for start, end, replacement in reversed(changes):
        text = text[:start] + replacement + text[end:]
    return text


def _missing(text: str, bindings: Mapping[str, Any]) -> list:
    return sorted({match.group(1) for match in _slots(text)
                   if match.group(1) != 'spec' and bindings[match.group(1)] is None})


def _merge_loop_annotations(texts: list) -> str:
    """Combine loop clauses structurally, leaving all condition text intact.

    The model selects locations, so several frozen templates may land at the
    same loop. Repeating an ``invariant`` keyword is not a second condition in
    Verus. Group only top-level clauses, retaining condition order within each
    clause and ignoring apparent keywords in grouped expressions or comments.
    """
    clauses = {}
    for text in texts:
        clean = mask_source(text)
        starts = []
        expected = []
        position = 0
        while position < len(clean):
            char = clean[position]
            if not expected:
                match = _LOOP_CLAUSE.match(clean, position)
                prefix = clean[:position].rstrip()
                if match and (not prefix or prefix.endswith(',')):
                    starts.append((position, match.end(), match.group()))
                    position = match.end()
                    continue
            if char in _PAIRS:
                expected.append(_PAIRS[char])
            elif char in ')]}':
                if not expected or expected.pop() != char:
                    raise SourceError('循环注解的分隔符不完整')
            position += 1
        if expected or not starts:
            raise SourceError('循环注解需要 invariant 或 decreases 条款')
        for index, (_start, body_start, keyword) in enumerate(starts):
            body_end = starts[index + 1][0] if index + 1 < len(starts) else len(text)
            body = text[body_start:body_end].strip()
            body_clean = mask_source(body).rstrip()
            if not body_clean:
                raise SourceError('循环注解条款需要保留具体条件')
            # Insert a missing final separator before trailing comments, rather
            # than letting a line comment swallow the separator or next goal.
            last = len(body_clean) - 1
            if body_clean[last] != ',':
                body = body[:last + 1] + ',' + body[last + 1:]
            clauses.setdefault(keyword, []).append(body)
    return '\n'.join(keyword + '\n' + '\n'.join(bodies) for keyword, bodies in clauses.items())


def bind_specification(first: Mapping[str, Any], response: Mapping[str, Any],
                       name: str, sites: list = None) -> Dict[str, Any]:
    """Apply Round2 edits while retaining the original goal text and coverage."""
    sites = [] if sites is None else sites
    validate_binding_response(response, first, sites)
    if not isinstance(name, str) or not re.fullmatch(r'(?:r#)?[A-Za-z_]\w*', name):
        raise ValueError('目标函数名称必须是 Rust 标识符')
    bindings = {item['symbol']: item['expression'] for item in response['bindings']}
    namespace = spec_namespace(name)
    exclusions = {item['target']: item['reason'] for item in response.get('excluded', [])}
    rewrites = _rewrite_texts(response)
    unbound, excluded, goals, bound_contract = [], [], [], []
    contract_parts = contract_goals(first['contract'])
    for item in contract_parts:
        identifier, kind, template = item['id'], item['kind'], item['text']
        record = {'target': identifier, 'kind': kind, 'template': template}
        text = rewrites.get(identifier, template)
        if text != template:
            record['rewritten_template'] = text
        if identifier in exclusions:
            omission = {**record, 'reason': exclusions[identifier]}
            excluded.append(omission)
            goals.append({**omission, 'status': 'outside_scope'})
            continue
        missing = _missing(text, bindings)
        if missing and 'contract' not in response:
            pending = {**record, 'symbols': missing}
            unbound.append(pending)
            goals.append({**pending, 'status': 'unbound'})
        else:
            goals.append({**record, 'status': 'bound'})
            if not missing:
                bound_contract.append({**item, 'text': _render(text, bindings, namespace)})
    if 'contract' in response:
        contract = _render(response['contract'], bindings, namespace)
    elif len(bound_contract) == len(contract_parts) and not any(item['id'] in rewrites for item in contract_parts):
        contract = _render(first['contract'], bindings, namespace)
    else:
        contract = assemble_contract(bound_contract)
    if 'decreases' in response:
        measure = _render(response['decreases'], bindings, namespace)
        contract = (contract.rstrip() + '\n' if contract.strip() else '') + 'decreases ' + measure
    selected = {item['annotation']: item['site'] for item in response.get('locations', [])}
    concrete = []
    for index, item in enumerate(first.get('annotations', [])):
        identifier = 'annotation:' + str(index)
        record = {'target': identifier, 'kind': item['kind'], 'template': item['text'],
                  'annotation': index, 'description': item['description']}
        text = rewrites.get(identifier, item['text'])
        if text != item['text']:
            record['rewritten_template'] = text
        if identifier in exclusions:
            omission = {**record, 'reason': exclusions[identifier]}
            excluded.append(omission)
            goals.append({**omission, 'status': 'outside_scope'})
            continue
        missing = _missing(text, bindings)
        site = selected[index]
        if missing or site is None:
            pending = {**record, 'site': site, 'symbols': missing}
            unbound.append(pending)
            goals.append({**pending, 'status': 'unbound'})
        else:
            goals.append({**record, 'site': site, 'status': 'bound'})
            concrete.append({'site': site, 'kind': item['kind'],
                             'text': _render(text, bindings, namespace)})
    concrete.extend({**item, 'text': _render(item['text'], bindings, namespace)}
                    for item in response.get('annotations', []))
    # Keep multiple proof fragments at the same registered location in order.
    combined = {}
    for item in concrete:
        if item['site'] in combined:
            combined[item['site']]['texts'].append(item['text'])
        else:
            combined[item['site']] = {**item, 'texts': [item['text']]}
    concrete = []
    for item in combined.values():
        texts = item.pop('texts')
        item['text'] = (_merge_loop_annotations(texts) if item['kind'] == 'invariant' and len(texts) > 1
                        else '\n'.join(texts))
        concrete.append(item)
    if concrete:
        validate_annotations({'reason': 'Validate locally substituted proof templates.',
                              'annotations': concrete}, sites)
    result = {'name': name, 'spec': response.get('spec', first['spec']), 'contract': contract,
              'attributes': copy.deepcopy(response.get('attributes', first.get('attributes', []))),
              'concept_mapping': copy.deepcopy(first['concept_mapping']),
              'binding': copy.deepcopy(dict(response)), 'annotations': concrete,
              'goals': goals, 'excluded': excluded, 'unbound': unbound}
    if isinstance(response.get('body'), str) and response['body'].strip():
        result['body'] = response['body']
    return result


def apply_initial_annotations(unit: str, specification: Mapping[str, Any]) -> str:
    """Apply Round2 guarded function bodies and any legacy proof annotations."""
    groups = specification.get('functions')
    if not isinstance(groups, list):
        raise ValueError('初始证明注解需要 functions 数组')
    annotations, functions = [], []
    bodies = {}
    for group in groups:
        if not isinstance(group, Mapping) or not isinstance(group.get('name'), str):
            raise ValueError('初始证明注解需要对应函数名')
        name = group['name']
        functions.append(name)
        if isinstance(group.get('body'), str) and group['body'].strip():
            bodies[name] = group['body']
        annotations.extend(copy.deepcopy(group.get('annotations', [])))
    rendered = unit
    if bodies:
        rendered = replace_and_verify_bodies(rendered, bodies, list(bodies))
    if annotations:
        before = rendered
        rendered = apply_annotations(rendered, {'reason': 'Insert requirement-derived initial proof goals.',
                                                'annotations': annotations}, functions)
        if strip_annotations(rendered) != strip_annotations(before):
            raise SourceError('初始证明插入改变了实现或函数合约')
    return rendered
