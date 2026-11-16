"""Compatibility facade for the artifact-owned Kimi stages.

Stage implementation, prompts and schemas live under ``Carina_A/arifact/agent``.
This module intentionally contains no stage prompt or heuristic inference logic.
"""
from __future__ import annotations
from typing import Any, Mapping
from pathlib import Path

class AgentSuite:
    def __init__(self, client: Any): self.client = client
    def infer_intent(self, function_context: Mapping[str, Any], requirements: str, **_: Any) -> dict:
        from Carina_A.arifact.agent.Agent1_IntenGen.agent import IntentAgent
        return IntentAgent(self.client).run(function_context, requirements)
    def generate_contract(self, function_context: Mapping[str, Any], intent: Mapping[str, Any], **_: Any) -> dict:
        from Carina_A.arifact.agent.Agent2_SpecGen.agent import SpecAgent
        # Agent2 receives the Agent1 hand-off only.  The implementation context
        # remains a local argument for compatibility with older callers.
        return SpecAgent(self.client).run(intent)
    def classify_failure(self, function_context: Mapping[str, Any], intent: Mapping[str, Any], contract: Mapping[str, Any], diagnostics: Mapping[str, Any], **_: Any) -> dict:
        from Carina_A.arifact.agent.Agent3_TestGen.agent import DecisionAgent
        return DecisionAgent(self.client).classify(function_context, intent, contract, diagnostics)
    def repair_contract(self, function_context: Mapping[str, Any], intent: Mapping[str, Any], contract: Mapping[str, Any], classification: Mapping[str, Any], diagnostics: Mapping[str, Any], **_: Any) -> dict:
        from Carina_A.arifact.agent.Agent2_SpecGen.agent import SpecAgent
        return SpecAgent(self.client).repair(function_context, intent, contract, classification, diagnostics)
