"""Generate each function's Verus specification from its grouped requirement."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Mapping

from Carina_B.carina_b.llm import LLMError
from Carina_B.carina_b.inventory import spec_namespace
from Carina_B.carina_b.verifier import validate_function_attributes

ROOT = Path(__file__).resolve().parent
PROMPT = ROOT / "prompt/Agent2_SpecGen.prompt"
SCHEMA = ROOT / "prompt/schema.json"


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise LLMError(f"Agent2 resource unavailable: {path}: {exc}") from exc


def validate_spec(value: Mapping[str, Any]) -> None:
    """Check the hand-off format; preserve generated specification content."""
    if not isinstance(value, dict) or set(value) != {"spec", "contract", "attributes"}:
        raise ValueError("Agent2 must return exactly spec, contract and attributes")
    if not isinstance(value["spec"], str) or not isinstance(value["contract"], str):
        raise ValueError("spec and contract must be text")
    validate_function_attributes(value['attributes'])


class SpecAgent:
    name = "Agent2_SpecGen"

    def __init__(self, client: Any):
        self.client = client

    def run_function(self, requirement: Mapping[str, Any], function: Mapping[str, Any]) -> Dict[str, Any]:
        text = requirement.get("requirement")
        if not isinstance(text, str) or not text.strip():
            raise LLMError("Agent2 requires the Req Agent's requirement text")
        name = function.get("name")
        if not isinstance(name, str) or not name.strip():
            raise LLMError("Agent2 requires the current function's name")
        payload = {"requirement": text, "function": dict(function),
                   "spec_namespace": spec_namespace(name)}
        schema = json.loads(_read(SCHEMA))
        result = self.client.complete_json(
            "agent2-spec", str(requirement.get("sample_id", "sample")) + "__" + name,
            _read(PROMPT), payload,
            validate_spec, schema,
        )
        validate_spec(result)
        return {"name": name, "spec": result["spec"], "contract": result["contract"],
                "attributes": result["attributes"]}

    def run(self, requirement: Mapping[str, Any]) -> Dict[str, Any]:
        functions = requirement.get("functions")
        if not isinstance(functions, list):
            raise LLMError("Agent2 requires function groups from Req Round2")
        return {"functions": [self.run_function(requirement, function) for function in functions]}
