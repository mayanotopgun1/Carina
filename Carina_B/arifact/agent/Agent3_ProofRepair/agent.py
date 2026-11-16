"""Repair Verus verification material according to the reported situation."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Mapping

from Carina_B.carina_b.inventory import SourceError, mask_source
from Carina_B.carina_b.llm import LLMError
from Carina_B.carina_b.verifier import validate_function_attributes

ROOT = Path(__file__).resolve().parent
PROMPT_PS1 = ROOT / 'prompt/prompt_PS1.prompt'
SCHEMA_PS1 = ROOT / 'prompt/schema_PS1.json'
PROMPT_PS2 = ROOT / 'prompt/prompt_PS2.prompt'
SCHEMA_PS2 = ROOT / 'prompt/schema_PS2.json'
PROMPT_PS3 = ROOT / 'prompt/prompt_PS3.prompt'
SCHEMA_PS3 = ROOT / 'prompt/schema_PS3.json'
PROMPT_EX1 = ROOT / 'prompt/prompt_EX1.prompt'
SCHEMA_EX1 = ROOT / 'prompt/schema_EX1.json'


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding='utf-8').strip()
    except OSError as exc:
        raise LLMError(f'Agent3 resource unavailable: {path}: {exc}') from exc


def _validate_functions(value: Mapping[str, Any], functions: list) -> None:
    if not isinstance(value, dict) or set(value) != {'reason', 'functions'}:
        raise ValueError('Agent3 must return exactly reason and functions')
    if not isinstance(value['reason'], str) or not value['reason'].strip():
        raise ValueError('reason must be nonempty text')
    if not isinstance(value['functions'], list):
        raise ValueError('functions must be an array')
    seen = set()
    for function in value['functions']:
        if not isinstance(function, dict):
            raise ValueError('repair entries must be objects')
        name = function.get('name')
        if not isinstance(name, str) or name not in functions:
            raise ValueError('repair function is not among the submitted targets: ' + str(name))
        if name in seen:
            raise ValueError('duplicate repair function: ' + name)
        seen.add(name)


def validate_repair(value: Mapping[str, Any], functions: list) -> None:
    """PS1 changes function proof settings, rather than replacement source."""
    _validate_functions(value, functions)
    for function in value['functions']:
        if set(function) != {'name', 'attributes'}:
            raise ValueError('PS1 repair entries must contain exactly name and attributes')
        attributes = validate_function_attributes(function['attributes'])
        if not attributes:
            raise ValueError('repair function requires at least one added attribute')


def _validate_specification_patch(value: Mapping[str, Any], functions: list, situation: str) -> None:
    _validate_functions(value, functions)
    for function in value['functions']:
        fields = set(function) - {'name'}
        if not fields or fields - {'spec', 'contract', 'attributes'}:
            raise ValueError(situation + ' repair entries require spec, contract or attributes changes')
        for field in ('spec', 'contract'):
            if field in function and not isinstance(function[field], str):
                raise ValueError(field + ' must be text')
        if 'attributes' in function:
            validate_function_attributes(function['attributes'])


def validate_syntax_repair(value: Mapping[str, Any], functions: list) -> None:
    """PS2 supplies only corrected fields of existing generated specifications."""
    _validate_specification_patch(value, functions, 'PS2')


def validate_cheat_repair(value: Mapping[str, Any], functions: list) -> None:
    """EX1 may change specification semantics, while leaving implementation fixed."""
    _validate_specification_patch(value, functions, 'EX1')
    for function in value['functions']:
        for field in ('spec', 'contract'):
            if field in function:
                _validate_fragment_boundary(function[field], field)


def validate_proof_completion(value: Mapping[str, Any], sites: list) -> None:
    """PS3 supplies only proof fragments at locally registered insertion sites."""
    from Carina_B.carina_b.proof_annotations import validate_annotations

    validate_annotations(value, sites)


def _validate_fragment_boundary(text: str, field: str) -> None:
    """Keep a generated fragment inside its local specification insertion site."""
    clean = mask_source(text)
    expected = []
    pairs = {'(': ')', '[': ']', '{': '}'}
    for char in clean:
        if char in pairs:
            expected.append(pairs[char])
        elif char in ')]}':
            if not expected or expected.pop() != char:
                raise SourceError('EX1 ' + field + ' has unbalanced delimiters')
    if expected:
        raise SourceError('EX1 ' + field + ' has unbalanced delimiters')
    if field == 'contract' and re.search(
            r'\b(?:fn|mod|use|impl|struct|enum|trait|const|static|extern|proof|exec)\b', clean):
        raise SourceError('EX1 contract must contain contract clauses rather than source items')


def _payload(source: str, log: str, functions: list) -> Dict[str, Any]:
    if not isinstance(source, str) or not source.strip():
        raise LLMError('Agent3 requires the submitted Verus source')
    if not isinstance(log, str) or not log.strip():
        raise LLMError('Agent3 requires the actual Verus verification log')
    if (not isinstance(functions, list) or not functions
            or any(not isinstance(name, str) or not name.strip() for name in functions)
            or len(set(functions)) != len(functions)):
        raise LLMError('Agent3 requires distinct submitted function names')
    return {'source': source, 'verification_log': log, 'functions': list(functions)}


def _specification_payload(specification: Mapping[str, Any], functions: list, situation: str) -> Dict[str, Any]:
    if not isinstance(specification, Mapping) or not isinstance(specification.get('functions'), list):
        raise LLMError('Agent3 ' + situation + ' requires the generated function specifications')
    names = []
    current = []
    for group in specification['functions']:
        if not isinstance(group, Mapping) or group.get('name') not in functions:
            raise LLMError('Agent3 ' + situation + ' specification must match the submitted functions')
        if not isinstance(group.get('spec'), str) or not isinstance(group.get('contract'), str):
            raise LLMError('Agent3 ' + situation + ' requires spec and contract text')
        names.append(group['name'])
        attributes = validate_function_attributes(group.get('attributes', []))
        current.append({'name': group['name'], 'spec': group['spec'],
                        'contract': group['contract'], 'attributes': list(attributes)})
    if len(names) != len(set(names)) or set(names) != set(functions):
        raise LLMError('Agent3 ' + situation + ' specification must match each submitted function once')
    return {'functions': current}


class ProofRepairAgent:
    name = 'Agent3_ProofRepair'

    def __init__(self, client: Any):
        self.client = client

    def situation1(self, source: str, log: str, functions: list, function_id: str) -> Dict[str, Any]:
        payload = _payload(source, log, functions)
        validator = lambda value: validate_repair(value, functions)
        result = self.client.complete_json(
            'agent3-repair-PS1', function_id, _read(PROMPT_PS1), payload,
            validator, json.loads(_read(SCHEMA_PS1)),
        )
        validator(result)
        return result

    def situation2(self, source: str, log: str, functions: list, function_id: str,
                   specification: Mapping[str, Any]) -> Dict[str, Any]:
        payload = _payload(source, log, functions)
        payload['specification'] = _specification_payload(specification, functions, 'PS2')
        validator = lambda value: validate_syntax_repair(value, functions)
        result = self.client.complete_json(
            'agent3-repair-PS2', function_id, _read(PROMPT_PS2), payload,
            validator, json.loads(_read(SCHEMA_PS2)),
        )
        validator(result)
        return result

    def proof_completion(self, source: str, log: str, functions: list, function_id: str,
                         sites: list, annotations: list) -> Dict[str, Any]:
        payload = _payload(source, log, functions)
        if not isinstance(sites, list) or not sites:
            raise LLMError('Agent3 PS3 requires locally registered proof sites')
        public_sites = []
        seen = set()
        for site in sites:
            if (not isinstance(site, Mapping)
                    or not isinstance(site.get('id'), str) or not site['id'].strip()
                    or site['id'] in seen or site.get('function') not in functions
                    or site.get('kind') not in {'invariant', 'proof'}
                    or type(site.get('line')) is not int or site['line'] < 1
                    or not isinstance(site.get('context'), str) or not site['context'].strip()):
                raise LLMError('Agent3 PS3 proof sites must identify distinct source locations')
            seen.add(site['id'])
            public_sites.append({key: site[key] for key in ('id', 'function', 'kind', 'line', 'context')})
        if not isinstance(annotations, list):
            raise LLMError('Agent3 PS3 annotations must be an array')
        validate_proof_completion({'reason': 'Current local proof annotations.',
                                   'annotations': annotations}, public_sites)
        payload['sites'] = public_sites
        payload['annotations'] = [dict(item) for item in annotations]
        validator = lambda value: validate_proof_completion(value, public_sites)
        result = self.client.complete_json(
            'agent3-repair-PS3', function_id, _read(PROMPT_PS3), payload,
            validator, json.loads(_read(SCHEMA_PS3)),
        )
        validator(result)
        return result

    def situation3(self, source: str, log: str, functions: list, function_id: str,
                   specification: Mapping[str, Any], implementation: str) -> Dict[str, Any]:
        payload = _payload(source, log, functions)
        if not isinstance(implementation, str) or not implementation.strip():
            raise LLMError('Agent3 EX1 requires the complete Rust implementation')
        payload['specification'] = _specification_payload(specification, functions, 'EX1')
        payload['implementation'] = implementation
        validator = lambda value: validate_cheat_repair(value, functions)
        result = self.client.complete_json(
            'agent3-repair-EX1', function_id, _read(PROMPT_EX1), payload,
            validator, json.loads(_read(SCHEMA_EX1)),
        )
        validator(result)
        return result
