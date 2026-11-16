"""Runtime implementation of the minimal Agent2 ACSL generator."""
from __future__ import annotations
import json, re
from pathlib import Path
from typing import Any, Dict, Mapping, Optional
from Carina_A.carina_a.llm import LLMError
ROOT=Path(__file__).resolve().parent
PROMPT=ROOT/"prompt/Agent2_SpecGen.prompt"; SCHEMA=ROOT/"prompt/schema.json"
def _read(path:Path)->str:
    try:return path.read_text(encoding="utf-8").strip()
    except OSError as exc:raise LLMError(f"Agent2 resource unavailable: {path}: {exc}") from exc

def _validate_spec(value: Mapping[str, Any], variable_mapping: Any = ()) -> None:
    """Validate the deliberately small public Agent2 result.

    Agent2 is now a single-turn transformer: it receives Agent1's intent JSON
    and returns one ACSL string.  Function metadata and verification status
    belong to the caller, so they are intentionally absent from this wire
    format.
    """
    if not isinstance(value, dict):
        raise ValueError("result must be a JSON object")
    acsl = value.get("acsl")
    if not isinstance(acsl, str) or not acsl.strip():
        raise ValueError("acsl must be a non-empty string")
    if any(marker in acsl for marker in ("...", "TODO", "\\everything")):
        raise ValueError("acsl contains a placeholder or \\everything")
    for clause in ("requires", "ensures", "assigns"):
        if not re.search(rf"\b{clause}\b[^;]*;", acsl, flags=re.S):
            raise ValueError(f"acsl must contain {clause};")
    # Agent2 has no source text, so the mapping is its only hint about which
    # concept denotes the returned value.  When such a concept exists, a
    # function contract must use ACSL's result symbol rather than a C local.
    result_variables = set()
    for item in variable_mapping if isinstance(variable_mapping, list) else []:
        if not isinstance(item, Mapping):
            continue
        concept = str(item.get("concept", "")).lower()
        variable = str(item.get("variable", "")).strip()
        if variable and any(marker in concept for marker in ("结果", "返回", "result", "return", "output")):
            result_variables.add(variable)
    if result_variables:
        ensures = re.findall(r"\bensures\b\s+([^;]+);", acsl, flags=re.S)
        if any(r"\result" not in clause for clause in ensures):
            raise ValueError("ensures for a returned value must use \\result")
        assigns = re.findall(r"\bassigns\b\s+([^;]+);", acsl, flags=re.S)
        if any(r"\nothing" not in clause and any(re.search(rf"\b{re.escape(var)}\b", clause) for var in result_variables) for clause in assigns):
            raise ValueError("assigns must not name the local variable used as the returned value")

class SpecAgent:
    name="Agent2_SpecGen"
    def __init__(self,client:Any):self.client=client
    def run(self, function_or_intent:Mapping[str,Any], intent:Optional[Mapping[str,Any]]=None)->dict:
        """Generate ACSL from Agent1's JSON only.

        The old ``run(function, intent)`` call shape is accepted temporarily
        so existing callers do not crash during the pipeline migration.  The
        function context is used solely for the trace identifier and is never
        sent to Kimi.  New callers should use ``run(agent1_intent)``.
        """
        if not isinstance(function_or_intent, Mapping):
            raise LLMError("Agent2 输入必须是 Agent1 的 intent JSON 对象")
        if intent is None:
            intent_json = function_or_intent
            fid = str(intent_json.get("function_id", "agent2"))
        else:
            function = function_or_intent
            intent_json = intent
            fid = str(function.get("function_id", function.get("name", "agent2")))
        if not isinstance(intent_json, Mapping):
            raise LLMError("Agent2 输入必须是 Agent1 的 intent JSON 对象")
        text = intent_json.get("intent")
        if not isinstance(text, str) or not text.strip():
            raise LLMError("Agent2 输入缺少 intent 字段")
        mapping = intent_json.get("variable_mapping", [])
        if not isinstance(mapping, list):
            raise LLMError("Agent2 输入的 variable_mapping 必须是数组")

        schema=json.loads(_read(SCHEMA))
        # Deliberately pass only the two Agent1 fields.  In particular, do not
        # pass the source, function metadata, dependency unit, or old contract
        # bookkeeping: Agent2's sole input is the Agent1 hand-off.
        payload={"intent": text.strip(), "variable_mapping": mapping}
        result = self.client.complete_json(
            "agent2-spec", fid, _read(PROMPT), payload,
            lambda value: _validate_spec(value, mapping), schema
        )
        return {"acsl": str(result["acsl"]).strip()}
    def repair(self,function:Mapping[str,Any],intent:Mapping[str,Any],contract:Mapping[str,Any],classification:Mapping[str,Any],diagnostics:Mapping[str,Any])->dict:
        # There is no second, source-aware Agent2 contract protocol anymore.
        # If the pipeline requests a bounded retry after a contract diagnosis,
        # regenerate the same minimal ACSL object from Agent1's hand-off only.
        # The implementation, diagnostics, and previous contract stay local.
        return self.run(intent)

def run(function_or_intent:Mapping[str,Any], intent:Optional[Mapping[str,Any]]=None, client:Any=None)->dict:
    """Convenience wrapper for the minimal Agent2 protocol.

    ``run(agent1_intent, client=...)`` is the preferred form.  The former
    ``run(function, intent, client=...)`` shape remains accepted by
    :class:`SpecAgent` for callers that have not migrated yet; the function
    source is ignored in either case.
    """
    if client is None:
        raise LLMError("Agent2 requires a Kimi client")
    return SpecAgent(client).run(function_or_intent, intent)
