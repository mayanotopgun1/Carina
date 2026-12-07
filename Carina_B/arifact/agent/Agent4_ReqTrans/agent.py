"""Translate contracts with their saved concept mappings into requirements."""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any, Dict, Mapping

from Carina_B.carina_b.llm import LLMError

ROOT = Path(__file__).resolve().parent
PROMPT = ROOT / "prompt/Agent4_ReqTrans.prompt"
SCHEMA = ROOT / "prompt/schema.json"


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise LLMError(f"Agent4 resource unavailable: {path}: {exc}") from exc


def validate_requirement(value: Mapping[str, Any]) -> None:
    """Keep the same line-numbered requirement format used by ReqGen."""
    if not isinstance(value, dict) or set(value) != {"requirement"}:
        raise ValueError("response must contain exactly requirement")
    requirement = value["requirement"]
    if not isinstance(requirement, str) or not requirement.strip():
        raise ValueError("requirement must be nonempty text")
    for number, line in enumerate(requirement.strip().splitlines(), start=1):
        if not re.fullmatch(str(number) + r"\.\s+\S.*", line.strip()):
            raise ValueError("requirement must use consecutive numbered lines beginning with 1.")


def _payload(specification: Mapping[str, Any]) -> Dict[str, Any]:
    if not isinstance(specification, Mapping):
        raise LLMError("Agent4 输入的规约必须是一个对象")
    functions = specification.get("functions")
    if not isinstance(functions, list) or not functions:
        raise LLMError("Agent4 输入缺少可回译的 functions")
    selected = []
    for function in functions:
        if not isinstance(function, Mapping) or any(
            not isinstance(function.get(field), str)
            for field in ("name", "signature", "spec", "contract")
        ):
            raise LLMError("Agent4 每个函数需要 name、signature、spec、contract 文本")
        if not function["name"].strip() or not function["signature"].strip():
            raise LLMError("Agent4 函数名称和签名不能为空")
        if (not function["spec"].strip() and not function["contract"].strip()
                and not function.get('annotations')):
            raise LLMError("Agent4 函数需要数学规约或合约内容：" + function["name"])
        item = {field: function[field]
                for field in ("name", "signature", "spec", "contract")}
        if "concept_mapping" in function:
            mapping = function["concept_mapping"]
            if not isinstance(mapping, list) or any(
                not isinstance(entry, Mapping)
                or not isinstance(entry.get("concept"), str)
                or not entry["concept"].strip()
                or not isinstance(entry.get("spec_symbols"), list)
                or not entry["spec_symbols"]
                or any(not isinstance(symbol, str) or not symbol.strip()
                       for symbol in entry["spec_symbols"])
                for entry in mapping
            ):
                raise LLMError("Agent4 concept_mapping 需要概念 concept 和数学符号列表 spec_symbols")
            item["concept_mapping"] = copy.deepcopy(mapping)
        if 'binding' in function:
            binding = function['binding']
            if (not isinstance(binding, Mapping) or 'bindings' not in binding
                    or set(binding) - {'bindings', 'locations', 'excluded'}
                    or not isinstance(binding['bindings'], list)
                    or ('locations' in binding and not isinstance(binding['locations'], list))):
                raise LLMError('Agent4 binding 需要 bindings 对应表')
            for entry in binding['bindings']:
                if (not isinstance(entry, Mapping) or set(entry) != {'symbol', 'expression'}
                        or not isinstance(entry['symbol'], str) or not entry['symbol'].strip()
                        or entry['expression'] is not None and (
                            not isinstance(entry['expression'], str) or not entry['expression'].strip())):
                    raise LLMError('Agent4 符号对应需要 symbol 和 expression')
            for entry in binding.get('locations', []):
                if (not isinstance(entry, Mapping) or set(entry) != {'annotation', 'site'}
                        or type(entry['annotation']) is not int or entry['annotation'] < 0
                        or entry['site'] is not None and (
                            not isinstance(entry['site'], str) or not entry['site'].strip())):
                    raise LLMError('Agent4 位置对应需要 annotation 和 site')
            exclusions = binding.get('excluded', [])
            if not isinstance(exclusions, list) or any(
                    not isinstance(entry, Mapping) or set(entry) != {'target', 'reason'}
                    or not isinstance(entry['target'], str) or not entry['target'].strip()
                    or not isinstance(entry['reason'], str) or not entry['reason'].strip()
                    for entry in exclusions):
                raise LLMError('Agent4 范围排除记录需要 target 和 reason')
            item['binding'] = copy.deepcopy(dict(binding))
        if 'annotations' in function:
            annotations = function['annotations']
            if not isinstance(annotations, list):
                raise LLMError('Agent4 annotations 需要是证明注解数组')
            selected_annotations = []
            for annotation in annotations:
                if (not isinstance(annotation, Mapping)
                        or not isinstance(annotation.get('site'), str)
                        or not annotation['site'].strip()
                        or annotation.get('kind') not in {'proof', 'invariant'}
                        or not isinstance(annotation.get('text'), str)
                        or not annotation['text'].strip()):
                    raise LLMError('Agent4 证明注解需要 site、kind 和 text')
                selected_annotations.append({field: annotation[field]
                                             for field in ('site', 'kind', 'text')})
            item['annotations'] = copy.deepcopy(selected_annotations)
        selected.append(item)
    payload = {"functions": selected}
    if "output_model" in specification:
        model = specification["output_model"]
        if not isinstance(model, str):
            raise LLMError("Agent4 output_model 必须是文本")
        if model.strip():
            payload["output_model"] = model
    return payload


class ReqTransAgent:
    name = "Agent4_ReqTrans"

    def __init__(self, client: Any):
        self.client = client

    def run(self, specification: Mapping[str, Any], sample_id: str) -> Dict[str, Any]:
        if not isinstance(sample_id, str) or not sample_id.strip():
            raise LLMError("Agent4 输入缺少 sample_id")
        raw = self.client.complete_json(
            "agent4-req-trans", sample_id, _read(PROMPT), _payload(specification),
            validate_requirement, json.loads(_read(SCHEMA)),
        )
        validate_requirement(raw)
        return {"sample_id": sample_id, "requirement": raw["requirement"].strip()}


def run(specification: Mapping[str, Any], sample_id: str, client: Any) -> Dict[str, Any]:
    return ReqTransAgent(client).run(specification, sample_id)
