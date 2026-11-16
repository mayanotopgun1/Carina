"""Runtime for Agent1's two-round intent protocol.

Round1 produces the short, human-facing intent.  Round2 keeps that text and
adds the mapping from the concepts used in it to the concrete source
variables.  The two requests are deliberately separate: the second request
cannot silently rewrite the first result.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Mapping

from Carina_A.carina_a.llm import LLMError

ROOT = Path(__file__).resolve().parent
PROMPT = ROOT / "prompt/Agent1_IntenGen.prompt"
SYSTEM1 = ROOT / "prompt/system.txt"
PROMPT2 = ROOT / "prompt/Agent1_IntenGen_Round2.prompt"
SYSTEM2 = ROOT / "prompt/round2.system.txt"
SCHEMA = ROOT / "prompt/schema_round1.json"
SCHEMA2 = ROOT / "prompt/schema_round2.json"


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise LLMError(f"Agent1 resource unavailable: {path}: {exc}") from exc


def _ctx(raw: Mapping[str, Any]) -> Dict[str, Any]:
    name = str(raw.get("function_name") or raw.get("name") or "function")
    fid = str(raw.get("function_id") or raw.get("id") or name)
    source = str(raw.get("source_with_dependencies") or raw.get("source") or raw.get("source_text") or raw.get("body") or "")
    return {"function_id": fid, "function_name": name, "signature": str(raw.get("signature") or ""), "source": source}


def _validator(fid: str):
    def validate(value: Dict[str, Any]) -> None:
        if not isinstance(value.get("intent"), str) or not value["intent"].strip():
            raise ValueError("intent must be a nonempty natural-language paragraph")
        if value.get("function_id") is not None and str(value["function_id"]) != fid:
            raise ValueError("function_id mismatch")
    return validate


def _round2_validator(fid: str, round1_intent: str, source: str):
    """Validate the additive Round2 response.

    The equality check is intentionally exact (apart from no whitespace
    normalization): Round2 is allowed to add a mapping, not to editorialize
    the intent produced in Round1.
    """

    def validate(value: Dict[str, Any]) -> None:
        if value.get("intent") != round1_intent:
            raise ValueError("Round2 must preserve Round1 intent exactly")
        mapping = value.get("variable_mapping")
        if not isinstance(mapping, list):
            raise ValueError("variable_mapping must be an array")
        identifiers = set(re.findall(r"\b[A-Za-z_]\w*\b", source))
        for item in mapping:
            if not isinstance(item, Mapping):
                raise ValueError("variable_mapping entries must be objects")
            if not isinstance(item.get("concept"), str) or not item["concept"].strip():
                raise ValueError("variable_mapping concept must be nonempty")
            if not isinstance(item.get("variable"), str) or not item["variable"].strip():
                raise ValueError("variable_mapping variable must be nonempty")
            variable = item["variable"].strip()
            if variable not in {"return", "result", "\\result"} and variable not in identifiers:
                raise ValueError(f"variable_mapping references source variable not present: {variable}")

    return validate


class IntentAgent:
    name = "Agent1_IntenGen"

    def __init__(self, client: Any):
        self.client = client

    def round1(self, function: Mapping[str, Any], requirements: str = "") -> dict:
        ctx = _ctx(function)
        # ``requirements`` remains as an ignored compatibility argument. The
        # new Agent1 protocol contains only implementation text and one intent.
        schema = json.loads(_read(SCHEMA))
        payload = {
            "task": "Describe this function's high-level intent in two or three natural-language sentences.",
            "analysis_mode": "implementation_only",
            "function": ctx,
            "response_schema": schema,
        }
        raw = self.client.complete_json("agent1-intent-round1", ctx["function_id"], _read(SYSTEM1), payload, _validator(ctx["function_id"]), schema)
        # The tiny envelope below associates the paragraph with its function.
        # ``purpose`` is accepted only for old test doubles/cache entries.
        intent = raw.get("intent") or raw.get("purpose")
        if not isinstance(intent, str) or not intent.strip():
            raise LLMError("Agent1 返回中缺少 intent 自然语言段落")
        return {"function_id": ctx["function_id"], "function_name": ctx["function_name"], "intent": intent.strip()}

    def round2(self, function: Mapping[str, Any], round1: Mapping[str, Any]) -> dict:
        """Add source-variable mappings while preserving the Round1 text."""
        ctx = _ctx(function)
        intent = round1.get("intent")
        if not isinstance(intent, str) or not intent.strip():
            raise LLMError("Agent1 Round2 requires the Round1 intent")
        schema = json.loads(_read(SCHEMA2))
        payload = {
            "task": "Add the concrete source variable for each concept in Round1's intent.",
            "analysis_mode": "implementation_only",
            "function": ctx,
            "round1": {"intent": intent},
            "response_schema": schema,
        }
        raw = self.client.complete_json(
            "agent1-intent-round2",
            ctx["function_id"],
            _read(SYSTEM2),
            payload,
            _round2_validator(ctx["function_id"], intent, ctx["source"]),
            schema,
        )
        return {
            "function_id": ctx["function_id"],
            "function_name": ctx["function_name"],
            "intent": intent,
            "variable_mapping": raw.get("variable_mapping", []),
        }

    def run_rounds(self, function: Mapping[str, Any], requirements: str = "") -> dict:
        """Run both rounds and return the additive Round2 envelope."""
        first = self.round1(function, requirements)
        return self.round2(function, first)

    def run(self, function: Mapping[str, Any], requirements: str = "") -> dict:
        """Run both rounds; explicit ``round1``/``round2`` remain available."""
        return self.run_rounds(function, requirements)


def run(function: Mapping[str, Any], requirements: str, client: Any) -> dict:
    return IntentAgent(client).run(function, requirements)

