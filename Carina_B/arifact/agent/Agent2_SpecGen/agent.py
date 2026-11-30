"""Generate complete abstract specifications, then bind their symbols locally.

The first request sees only requirements and owns mathematical definitions and
verification goals. The second request supplies symbol bindings and insertion
locations; the application substitutes those into the unchanged first result.
"""
from __future__ import annotations

import copy
import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from Carina_B.carina_b.llm import LLMError
from Carina_B.carina_b.inventory import SourceError, inspect_source, spec_namespace, strip_comments
from Carina_B.carina_b.proof_annotations import discover_sites
from Carina_B.carina_b.spec_bindings import (
    bind_specification, specification_goals, validate_abstract_spec, validate_binding_response,
)
from Carina_B.carina_b.binding_scope import validate_contract_binding_scope
from Carina_B.carina_b.verifier import validate_function_attributes

ROOT = Path(__file__).resolve().parent
PROMPT = ROOT / "prompt/Agent2_SpecGen.prompt"
SCHEMA = ROOT / "prompt/schema.json"
PROMPT1 = PROMPT
PROMPT2 = ROOT / "prompt/SpecGen_Round2.prompt"
SCHEMA1 = ROOT / "prompt/schema_round1.json"
SCHEMA2 = SCHEMA
logger = logging.getLogger(__name__)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise LLMError(f"Agent2 resource unavailable: {path}: {exc}") from exc


def validate_spec(value: Mapping[str, Any]) -> None:
    """Accept saved legacy groups and locally assembled binding results."""
    fields = {"spec", "contract", "attributes"}
    optional = {"concept_mapping", "binding", "annotations", "unbound", "goals", "excluded"}
    if (not isinstance(value, dict) or not fields.issubset(value)
            or set(value) - fields - optional):
        raise ValueError("specification requires spec, contract and attributes with supported binding metadata")
    if not isinstance(value["spec"], str) or not isinstance(value["contract"], str):
        raise ValueError("spec and contract must be text")
    if "concept_mapping" in value:
        _validate_concept_mapping(value["concept_mapping"])
    validate_function_attributes(value['attributes'])
    if "binding" in value and not isinstance(value['binding'], dict):
        raise ValueError("binding must be a correspondence object")
    for field in ('annotations', 'unbound', 'goals', 'excluded'):
        if field in value and not isinstance(value[field], list):
            raise ValueError(field + " must be an array")


def _validate_concept_mapping(value: Any) -> None:
    if not isinstance(value, list):
        raise ValueError("concept_mapping must be an array")
    for entry in value:
        if not isinstance(entry, dict) or set(entry) != {"concept", "spec_symbols"}:
            raise ValueError("concept_mapping entries must contain exactly concept and spec_symbols")
        if not isinstance(entry["concept"], str) or not entry["concept"].strip():
            raise ValueError("concept must be nonempty text")
        symbols = entry["spec_symbols"]
        if not isinstance(symbols, list) or not symbols:
            raise ValueError("spec_symbols must be a nonempty array")
        for symbol in symbols:
            if not isinstance(symbol, str) or not re.fullmatch(
                    r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?", symbol):
                raise ValueError("spec_symbols entries must name abstract symbols or mathematical_function.parameter")


def _strip_reserved_spec_symbol_round1(value: Any) -> None:
    if not isinstance(value, dict) or not isinstance(value.get("concept_mapping"), list):
        return
    cleaned = []
    for item in value["concept_mapping"]:
        if isinstance(item, dict) and isinstance(item.get("spec_symbols"), list):
            syms = [s for s in item["spec_symbols"] if s != "spec"]
            if not syms:
                continue
            item = {**item, "spec_symbols": syms}
        cleaned.append(item)
    value["concept_mapping"] = cleaned


def _strip_reserved_spec_symbol_round2(value: Any) -> None:
    if not isinstance(value, dict) or not isinstance(value.get("bindings"), list):
        return
    value["bindings"] = [
        item for item in value["bindings"]
        if not (isinstance(item, dict) and item.get("symbol") == "spec")
    ]


def _validate_round1(value: Mapping[str, Any]) -> None:
    _strip_reserved_spec_symbol_round1(value)
    validate_abstract_spec(value)


def _validate_round2(value: Mapping[str, Any], first: Mapping[str, Any], sites: list) -> None:
    _strip_reserved_spec_symbol_round2(value)
    validate_binding_response(value, first, sites)


def _requirement(requirement: Mapping[str, Any]) -> str:
    text = requirement.get("requirement")
    if not isinstance(text, str) or not text.strip():
        raise LLMError("Agent2 requires the Req Agent's requirement text")
    return text


def _function_name(function: Mapping[str, Any]) -> str:
    name = function.get("name")
    if not isinstance(name, str) or not name.strip():
        raise LLMError("Agent2 requires the current function's name")
    return name


def _target(function: Mapping[str, Any], code: str) -> Dict[str, str]:
    name = _function_name(function)
    if not isinstance(code, str) or not code.strip():
        raise LLMError("Agent2 Round2 requires the actual Rust source")
    matches = [item for item in inspect_source(code)["functions"] if item["name"] == name]
    if len(matches) != 1:
        raise LLMError("Agent2 target must match exactly one source function: " + name)
    fn = matches[0]
    signature = fn["signature"]
    ret = (fn.get("return_type") or "").strip()
    if ret and ret not in ("()", "!") and not ret.startswith("(result:"):
        start = fn["return_start"] - fn["start_offset"]
        end = fn["return_end"] - fn["start_offset"]
        signature = signature[:start] + "(result: " + fn["return_type"] + ")" + signature[end:]
    return {"name": name, "signature": strip_comments(signature)}


class SpecAgent:
    name = "Agent2_SpecGen"

    def __init__(self, client: Any):
        self.client = client

    def round1(self, requirement: Mapping[str, Any],
               functions: Optional[list] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"requirement": _requirement(requirement)}
        if functions:
            payload["target_functions"] = [
                {"name": item["name"], "signature": strip_comments(item["signature"])}
                for item in functions
            ]
        result = self.client.complete_json(
            "agent2-spec-round1", str(requirement.get("sample_id", "sample")),
            _read(PROMPT1), payload, _validate_round1, json.loads(_read(SCHEMA1)),
        )
        _validate_round1(result)
        return copy.deepcopy(result)

    def round2(self, requirement: Mapping[str, Any], function: Mapping[str, Any],
               round1: Mapping[str, Any], code: str,
               output_trace: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        _validate_round1(round1)
        frozen = copy.deepcopy(dict(round1))
        target = _target(function, code)
        try:
            sites = discover_sites(code, [target['name']])
        except SourceError as exc:
            # Keep the complete goals when a source boundary cannot be located.
            # The binding response can explicitly leave those positions unset.
            logger.warning('无法登记 %s 的证明插入位置：%s', target['name'], exc)
            sites = []
        display_code = strip_comments(code)
        public_sites = []
        for site in sites:
            item = copy.deepcopy(site)
            if isinstance(item.get("context"), str):
                cleaned = strip_comments(item["context"]).strip()
                if cleaned:
                    item["context"] = cleaned
            public_sites.append(item)
        payload = {
            "requirement": _requirement(requirement),
            "source": '\n'.join(str(number) + ' | ' + line
                                  for number, line in enumerate(display_code.splitlines(), 1)),
            "target": copy.deepcopy(target),
            **copy.deepcopy(frozen),
            "spec_namespace": spec_namespace(target["name"]),
            "sites": public_sites,
            "goals": specification_goals(frozen),
        }
        if output_trace is not None:
            payload["output_trace"] = copy.deepcopy(dict(output_trace))
        def validator(value):
            _validate_round2(value, frozen, sites)
            validate_contract_binding_scope(value, frozen, code, target['name'])
        result = self.client.complete_json(
            "agent2-spec-round2", str(requirement.get("sample_id", "sample")) + "__" + target["name"],
            _read(PROMPT2), payload, validator, json.loads(_read(SCHEMA2)),
        )
        validator(result)
        specification = bind_specification(frozen, result, target['name'], sites)
        validate_spec({key: value for key, value in specification.items() if key != 'name'})
        return specification

    def run_function(self, requirement: Mapping[str, Any], function: Mapping[str, Any],
                     code: str) -> Dict[str, Any]:
        _target(function, code)
        return self.round2(requirement, function, self.round1(requirement), code)

    def run(self, requirement: Mapping[str, Any], code: str) -> Dict[str, Any]:
        if not isinstance(code, str) or not code.strip():
            raise LLMError("Agent2 requires the actual Rust source")
        functions = inspect_source(code)["functions"]
        for function in functions:
            _target(function, code)
        first = self.round1(requirement)
        return {"functions": [self.round2(requirement, function, first, code) for function in functions]}
