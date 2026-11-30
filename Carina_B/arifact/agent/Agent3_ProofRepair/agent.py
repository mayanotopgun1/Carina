"""Repair Verus verification material according to the reported situation."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from Carina_B.carina_b.inventory import SourceError, mask_source, strip_comments
from Carina_B.carina_b.llm import LLMError
from Carina_B.carina_b.repair_context import output_repair_context
from Carina_B.carina_b.verifier import validate_function_attributes

ROOT = Path(__file__).resolve().parent
PROMPT_PS1 = ROOT / 'prompt/prompt_PS1.prompt'
SCHEMA_PS1 = ROOT / 'prompt/schema_PS1.json'
PROMPT_PS2 = ROOT / 'prompt/prompt_PS2.prompt'
SCHEMA_PS2 = ROOT / 'prompt/schema_PS2.json'
PROMPT_PS3 = ROOT / 'prompt/prompt_PS3.prompt'
SCHEMA_PS3 = ROOT / 'prompt/schema_PS3.json'
PROMPT_EX1 = ROOT / 'prompt/prompt_EX1.prompt'
PROMPT_SYNTAX = ROOT / 'prompt/prompt_syntax.prompt'
SCHEMA_EX1 = ROOT / 'prompt/schema_EX1.json'
PROMPT_DIAGNOSE = ROOT / 'prompt/prompt_diagnose.prompt'
SCHEMA_DIAGNOSE = ROOT / 'prompt/schema_diagnose.json'
DIAGNOSIS_KINDS = {'syntax', 'proof_config', 'proof_completion', 'other'}


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding='utf-8').strip()
    except OSError as exc:
        raise LLMError(f'Agent3 resource unavailable: {path}: {exc}') from exc


def _validate_functions(value: Mapping[str, Any], functions: list) -> None:
    if not isinstance(value, dict) or set(value) != {'reason', 'functions'}:
        raise ValueError('response must contain exactly reason and functions')
    if not isinstance(value['reason'], str) or not value['reason'].strip():
        raise ValueError('reason must be nonempty text')
    _validate_function_entries(value['functions'], functions)


def _validate_function_entries(entries: Any, functions: list) -> None:
    if not isinstance(entries, list):
        raise ValueError('functions must be an array')
    seen = set()
    for function in entries:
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
            raise ValueError('functions entries must contain exactly name and attributes')
        attributes = validate_function_attributes(function['attributes'])
        if not attributes:
            raise ValueError('repair function requires at least one added attribute')


def _validate_specification_patch(value: Mapping[str, Any], functions: list, situation: str) -> None:
    _validate_functions(value, functions)
    _validate_specification_fields(value['functions'], situation)


def _validate_specification_fields(entries: list, situation: str) -> None:
    for function in entries:
        fields = set(function) - {'name'}
        if not fields or fields - {'spec', 'contract', 'attributes'}:
            if situation == 'PS2':
                raise ValueError('functions entries require name and at least one of spec, contract or attributes')
            raise ValueError(situation + ' repair entries require spec, contract or attributes changes')
        for field in ('spec', 'contract'):
            if field in function and not isinstance(function[field], str):
                raise ValueError(field + ' must be text')
        if 'attributes' in function:
            validate_function_attributes(function['attributes'])


def validate_syntax_repair(value: Mapping[str, Any], functions: list) -> None:
    """PS2 supplies only corrected fields of existing generated specifications."""
    _validate_specification_patch(value, functions, 'PS2')


def validate_cheat_repair(value: Mapping[str, Any], functions: list,
                          sites: Optional[list] = None) -> None:
    """EX1 changes specifications and local proofs, leaving implementation fixed."""
    if not isinstance(value, dict) or set(value) != {'functions', 'annotations'}:
        raise ValueError('EX1 must return exactly functions and annotations')
    _validate_function_entries(value['functions'], functions)
    _validate_specification_fields(value['functions'], 'EX1')
    for function in value['functions']:
        for field in ('spec', 'contract'):
            if field in function:
                _validate_fragment_boundary(function[field], field)
    if sites is not None and not isinstance(sites, list):
        raise ValueError('EX1 proof sites must be an array')
    validate_proof_completion({'reason': 'Validate a local proof patch.',
                              'annotations': value['annotations']}, sites or [])


def validate_proof_completion(value: Mapping[str, Any], sites: list) -> None:
    """PS3 supplies only proof fragments at locally registered insertion sites."""
    from Carina_B.carina_b.proof_annotations import validate_annotations

    try:
        validate_annotations(value, sites)
    except ValueError as exc:
        message = re.sub(r'^PS3\b', 'proof annotation', str(exc))
        raise type(exc)(message) from None


def validate_diagnosis(value: Mapping[str, Any]) -> None:
    """The diagnosis answers only which supported repair kind to use."""
    if not isinstance(value, dict) or set(value) != {'kind'}:
        raise ValueError('diagnosis must return exactly kind')
    if not isinstance(value['kind'], str) or value['kind'] not in DIAGNOSIS_KINDS:
        raise ValueError('diagnosis kind must be syntax, proof_config, proof_completion or other')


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


def _clean_site(site: Mapping[str, Any]) -> Dict[str, Any]:
    projected = {key: site[key] for key in ('id', 'function', 'kind', 'line', 'context')}
    cleaned = strip_comments(projected['context']).strip()
    if cleaned:
        projected['context'] = cleaned
    return projected


def _payload(source: str, log: str, functions: list) -> Dict[str, Any]:
    if not isinstance(source, str) or not source.strip():
        raise LLMError('Agent3 requires the submitted Verus source')
    if not isinstance(log, str) or not log.strip():
        raise LLMError('Agent3 requires the actual Verus verification log')
    if (not isinstance(functions, list) or not functions
            or any(not isinstance(name, str) or not name.strip() for name in functions)
            or len(set(functions)) != len(functions)):
        raise LLMError('Agent3 requires distinct submitted function names')
    context = output_repair_context(source, log)
    context['source'] = strip_comments(context['source'])
    return {**context, 'verification_log': log, 'functions': list(functions)}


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


def _decision_payload(decision: Mapping[str, Any], kind: str,
                      functions: list, sites: Optional[list] = None) -> Dict[str, Any]:
    """Copy only a previous model response's public mathematical/proof fields."""
    if not isinstance(decision, Mapping):
        raise LLMError('previous decision must be an object')
    field = 'annotations' if kind == 'proof_completion' else 'functions'
    entries = decision.get(field)
    if not isinstance(entries, list) or any(not isinstance(item, Mapping) for item in entries):
        raise LLMError('previous decision requires a ' + field + ' array')
    allowed = ({'site', 'kind', 'text'} if kind == 'proof_completion' else
               {'name', 'attributes'} if kind == 'proof_config' else
               {'name', 'spec', 'contract', 'attributes'})
    projected = {'reason': decision.get('reason'), field: [
        {key: list(value) if key == 'attributes' and isinstance(value, list) else value
         for key, value in item.items() if key in allowed} for item in entries]}
    try:
        if kind == 'proof_completion':
            if sites is None:
                # Diagnosis reads past material; it does not apply it to the
                # current source or need insertion offsets to classify it.
                sites = [{'id': item.get('site'), 'kind': item.get('kind')} for item in entries]
            validate_proof_completion(projected, sites)
        elif kind == 'proof_config':
            validate_repair(projected, functions)
        else:
            validate_syntax_repair(projected, functions)
    except (ValueError, TypeError, KeyError):
        raise LLMError('previous decision has invalid model fields') from None
    return projected


def _previous_attempt_payload(previous: Mapping[str, Any], strategy: str,
                              functions: list, sites: Optional[list] = None) -> Dict[str, Any]:
    """Validate the local strategy while omitting it from the model's input."""
    if (not isinstance(previous, Mapping) or previous.get('strategy') != strategy
            or previous.get('outcome') != 'no_change'):
        raise LLMError('Agent3 ' + strategy + ' previous_attempt requires its prior no_change decision')
    kind = {'PS1': 'proof_config', 'PS2': 'syntax', 'PS3': 'proof_completion'}[strategy]
    projected = _decision_payload(previous.get('decision'), kind, functions, sites)
    return {'outcome': 'no_change', 'decision': projected}


def _history_payload(history: list, functions: list) -> list:
    if not isinstance(history, list):
        raise LLMError('diagnosis history must be an array')
    projected = []
    for item in history:
        if (not isinstance(item, Mapping) or not isinstance(item.get('diagnosis'), Mapping)
                or not isinstance(item.get('outcome'), Mapping)):
            raise LLMError('diagnosis history entries require diagnosis and outcome objects')
        diagnosis = {'kind': item['diagnosis'].get('kind')}
        try:
            validate_diagnosis(diagnosis)
        except ValueError:
            raise LLMError('diagnosis history contains an invalid kind') from None
        outcome = {key: item['outcome'].get(key) for key in ('status', 'reason')}
        if any(not isinstance(value, str) or not value.strip() for value in outcome.values()):
            raise LLMError('diagnosis history outcome requires nonempty status and reason')
        record = {'diagnosis': diagnosis, 'outcome': outcome}
        if item.get('decision') is not None:
            if diagnosis['kind'] == 'other':
                raise LLMError('other diagnosis history cannot include a repair decision')
            record['decision'] = _decision_payload(item['decision'], diagnosis['kind'], functions)
        projected.append(record)
    return projected


class ProofRepairAgent:
    name = 'Agent3_ProofRepair'

    def __init__(self, client: Any):
        self.client = client

    def diagnose(self, source: str, log: str, functions: list, function_id: str,
                 history: Optional[list] = None) -> Dict[str, Any]:
        payload = _payload(source, log, functions)
        if history is not None:
            payload['history'] = _history_payload(history, functions)
        result = self.client.complete_json(
            'agent3-diagnose', function_id, _read(PROMPT_DIAGNOSE), payload,
            validate_diagnosis, json.loads(_read(SCHEMA_DIAGNOSE)),
        )
        validate_diagnosis(result)
        return result

    def situation1(self, source: str, log: str, functions: list, function_id: str,
                   previous_attempt: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        payload = _payload(source, log, functions)
        if previous_attempt is not None:
            payload['previous_attempt'] = _previous_attempt_payload(previous_attempt, 'PS1', functions)
        validator = lambda value: validate_repair(value, functions)
        result = self.client.complete_json(
            'agent3-repair-PS1', function_id, _read(PROMPT_PS1), payload,
            validator, json.loads(_read(SCHEMA_PS1)),
        )
        validator(result)
        return result

    def situation2(self, source: str, log: str, functions: list, function_id: str,
                   specification: Mapping[str, Any],
                   previous_attempt: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        payload = _payload(source, log, functions)
        payload['specification'] = _specification_payload(specification, functions, 'PS2')
        if previous_attempt is not None:
            payload['previous_attempt'] = _previous_attempt_payload(previous_attempt, 'PS2', functions)
        validator = lambda value: validate_syntax_repair(value, functions)
        result = self.client.complete_json(
            'agent3-repair-PS2', function_id, _read(PROMPT_PS2), payload,
            validator, json.loads(_read(SCHEMA_PS2)),
        )
        validator(result)
        return result

    def proof_completion(self, source: str, log: str, functions: list, function_id: str,
                         sites: list, annotations: list,
                         previous_attempt: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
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
            public_sites.append(_clean_site(site))
        if not isinstance(annotations, list):
            raise LLMError('Agent3 PS3 annotations must be an array')
        validate_proof_completion({'reason': 'Current local proof annotations.',
                                   'annotations': annotations}, public_sites)
        payload['sites'] = public_sites
        payload['annotations'] = [dict(item) for item in annotations]
        if previous_attempt is not None:
            payload['previous_attempt'] = _previous_attempt_payload(previous_attempt, 'PS3', functions, public_sites)
        validator = lambda value: validate_proof_completion(value, public_sites)
        result = self.client.complete_json(
            'agent3-repair-PS3', function_id, _read(PROMPT_PS3), payload,
            validator, json.loads(_read(SCHEMA_PS3)),
        )
        validator(result)
        return result

    def situation3(self, source: str, log: str, functions: list, function_id: str,
                   specification: Mapping[str, Any], implementation: str,
                   sites: Optional[list] = None,
                   annotations: Optional[list] = None) -> Dict[str, Any]:
        payload = _payload(source, log, functions)
        if not isinstance(implementation, str) or not implementation.strip():
            raise LLMError('Agent3 EX1 requires the complete Rust implementation')
        payload['specification'] = _specification_payload(specification, functions, 'EX1')
        payload['implementation'] = strip_comments(implementation)
        public_sites = []
        seen = set()
        if sites is not None and not isinstance(sites, list):
            raise LLMError('Agent3 EX1 proof sites must be an array')
        for site in sites or []:
            if (not isinstance(site, Mapping)
                    or not isinstance(site.get('id'), str) or not site['id'].strip()
                    or site['id'] in seen or site.get('function') not in functions
                    or site.get('kind') not in {'invariant', 'proof'}
                    or type(site.get('line')) is not int or site['line'] < 1
                    or not isinstance(site.get('context'), str) or not site['context'].strip()):
                raise LLMError('Agent3 EX1 proof sites must identify distinct source locations')
            seen.add(site['id'])
            public_sites.append(_clean_site(site))
        existing = [] if annotations is None else annotations
        if not isinstance(existing, list):
            raise LLMError('Agent3 EX1 annotations must be an array')
        allowed = {site['id']: site['kind'] for site in public_sites}
        registered = set()
        for item in existing:
            if (not isinstance(item, Mapping) or set(item) != {'site', 'kind', 'text'}
                    or item.get('site') not in allowed or item['site'] in registered
                    or item.get('kind') != allowed[item['site']]
                    or not isinstance(item.get('text'), str)):
                raise LLMError('Agent3 EX1 existing annotations must match registered proof sites')
            registered.add(item['site'])
        payload['sites'] = public_sites
        payload['annotations'] = [dict(item) for item in existing]
        validator = lambda value: validate_cheat_repair(value, functions, public_sites)
        result = self.client.complete_json(
            'agent3-repair-EX1', function_id, _read(PROMPT_EX1), payload,
            validator, json.loads(_read(SCHEMA_EX1)),
        )
        validator(result)
        return result

    def syntax_fix(self, source: str, log: str, functions: list, function_id: str,
                   specification: Mapping[str, Any], implementation: str,
                   sites: Optional[list] = None,
                   annotations: Optional[list] = None) -> Dict[str, Any]:
        payload = _payload(source, log, functions)
        if not isinstance(implementation, str) or not implementation.strip():
            raise LLMError('Agent3 syntax_fix requires the complete Rust implementation')
        payload['specification'] = _specification_payload(specification, functions, 'EX1')
        payload['implementation'] = strip_comments(implementation)
        public_sites = []
        seen = set()
        if sites is not None and not isinstance(sites, list):
            raise LLMError('Agent3 syntax_fix proof sites must be an array')
        for site in sites or []:
            if (not isinstance(site, Mapping)
                    or not isinstance(site.get('id'), str) or not site['id'].strip()
                    or site['id'] in seen or site.get('function') not in functions
                    or site.get('kind') not in {'invariant', 'proof'}
                    or type(site.get('line')) is not int or site['line'] < 1
                    or not isinstance(site.get('context'), str) or not site['context'].strip()):
                raise LLMError('Agent3 syntax_fix proof sites must identify distinct source locations')
            seen.add(site['id'])
            public_sites.append(_clean_site(site))
        existing = [] if annotations is None else annotations
        if not isinstance(existing, list):
            raise LLMError('Agent3 syntax_fix annotations must be an array')
        allowed = {site['id']: site['kind'] for site in public_sites}
        registered = set()
        for item in existing:
            if (not isinstance(item, Mapping) or set(item) != {'site', 'kind', 'text'}
                    or item.get('site') not in allowed or item['site'] in registered
                    or item.get('kind') != allowed[item['site']]
                    or not isinstance(item.get('text'), str)):
                raise LLMError('Agent3 syntax_fix existing annotations must match registered proof sites')
            registered.add(item['site'])
        payload['sites'] = public_sites
        payload['annotations'] = [dict(item) for item in existing]
        validator = lambda value: validate_cheat_repair(value, functions, public_sites)
        result = self.client.complete_json(
            'agent3-syntax-fix', function_id, _read(PROMPT_SYNTAX), payload,
            validator, json.loads(_read(SCHEMA_EX1)),
        )
        validator(result)
        return result
