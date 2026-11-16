"""Two-round, LLM-backed requirement preparation for whole Rust submissions.

Round1 generates requirements from the dataset description. Round2 generates
function analyses and mappings. The original description, requirement and sample identity
are assembled locally; evaluation labels never enter either request.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Mapping

from Carina_B.carina_b.inventory import inspect_source
from Carina_B.carina_b.llm import LLMError

ROOT = Path(__file__).resolve().parent
PROMPT1 = ROOT / "prompt/ReqGen_Round1.prompt"
PROMPT2 = ROOT / "prompt/ReqGen_Round2.prompt"
SCHEMA1 = ROOT / "prompt/schema_round1.json"
SCHEMA2 = ROOT / "prompt/schema_round2.json"


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise LLMError(f"Req Agent resource unavailable: {path}: {exc}") from exc


def _sample_id(sample: Mapping[str, Any]) -> str:
    value = sample.get("sample_id")
    if not isinstance(value, str) or not value.strip():
        raise LLMError("Req Agent 输入缺少 sample_id")
    return value


def _description(sample: Mapping[str, Any]) -> str:
    value = sample.get("description")
    if not isinstance(value, str) or not value.strip():
        raise LLMError("Req Agent 输入缺少题目 description")
    return value


def _validate_round1(value: Mapping[str, Any]) -> None:
    requirement = value.get("requirement")
    if not isinstance(requirement, str) or not requirement.strip():
        raise ValueError("requirement must contain the supplied problem's requirements")


def _round2_validator(code: str):
    available = {fn["name"] for fn in inspect_source(code)["functions"]}

    def validate(value: Dict[str, Any]) -> None:
        functions = value.get("functions")
        if not isinstance(functions, list):
            raise ValueError("functions must be an array")
        names = set()
        for item in functions:
            if not isinstance(item, Mapping) or any(
                not isinstance(item.get(field), str) or not item[field].strip()
                for field in ("name", "signature", "description")
            ):
                raise ValueError("functions entries need nonempty name, signature and description")
            name = item["name"].strip()
            if name in names:
                raise ValueError(f"functions contains duplicate function: {name}")
            names.add(name)
            if name not in available:
                raise ValueError(f"interface function does not occur in the source: {name}")
            if not re.search(r"\bfn\s+" + re.escape(name) + r"\b", item["signature"]):
                raise ValueError(f"interface signature does not declare {name}")
            mapping = item.get("variable_mapping")
            if not isinstance(mapping, list):
                raise ValueError(f"variable_mapping must be an array for function: {name}")
            for entry in mapping:
                if not isinstance(entry, Mapping) or any(
                    not isinstance(entry.get(field), str) or not entry[field].strip()
                    for field in ("concept", "binding")
                ):
                    raise ValueError("variable_mapping entries need nonempty concept and binding")
    return validate


class ReqAgent:
    name = "Agent1_ReqGen"

    def __init__(self, client: Any):
        self.client = client

    def round1(self, sample: Mapping[str, Any]) -> Dict[str, Any]:
        sid = _sample_id(sample)
        schema = json.loads(_read(SCHEMA1))
        # Select fields explicitly: neither source nor evaluation metadata is
        # available to the stage that establishes requirement semantics.
        payload = {"description": _description(sample)}
        raw = self.client.complete_json(
            "agent1-req-round1", sid, _read(PROMPT1), payload,
            _validate_round1, schema,
        )
        return {
            "sample_id": sid,
            "original_requirement": _description(sample),
            "requirement": raw["requirement"].strip(),
        }

    def round2(self, sample: Mapping[str, Any], round1: Mapping[str, Any]) -> Dict[str, Any]:
        sid = _sample_id(sample)
        if round1.get("sample_id") != sid:
            raise LLMError("Req Round1 结果与当前 sample_id 不对应")
        requirement = round1.get("requirement")
        if not isinstance(requirement, str) or not requirement.strip():
            raise LLMError("Req Round2 输入缺少第一轮 requirement")
        code = sample.get("code")
        if not isinstance(code, str):
            raise LLMError("Req Round2 输入的 code 必须是 Rust 源码字符串")
        schema = json.loads(_read(SCHEMA2))
        payload = {
            "description": _description(sample),
            "code": code,
            "round1": {"requirement": requirement},
        }
        raw = self.client.complete_json(
            "agent1-req-round2", sid, _read(PROMPT2), payload,
            _round2_validator(code), schema,
        )
        return {
            "sample_id": sid,
            "original_requirement": _description(sample),
            "requirement": requirement,
            "functions": raw["functions"],
        }

    def run(self, sample: Mapping[str, Any]) -> Dict[str, Any]:
        return self.round2(sample, self.round1(sample))


def run(sample: Mapping[str, Any], client: Any) -> Dict[str, Any]:
    return ReqAgent(client).run(sample)
