"""Agent7: Diagnose Situation ③, hunt deep separating witnesses, and tighten specs."""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from Carina_B.arifact.agent.Agent3_ProofRepair.agent import (
    _clean_site, _specification_payload, validate_cheat_repair,
)
from Carina_B.arifact.agent.Agent6_TestGen.agent import MODES, validate_test_suite
from Carina_B.carina_b.inventory import strip_comments
from Carina_B.carina_b.llm import LLMError
from Carina_B.carina_b.repair_context import output_repair_context

ROOT = Path(__file__).resolve().parent
PROMPT_PLAN = ROOT / "prompt/prompt_plan.prompt"
SCHEMA_PLAN = ROOT / "prompt/schema_plan.json"
PROMPT_TIGHTEN = ROOT / "prompt/prompt_tighten.prompt"
SCHEMA_TIGHTEN = ROOT / "prompt/schema_tighten.json"

DIAGNOSES = {"over_weakened", "missed_witness", "math_equivalent", "mixed"}


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise LLMError(f"Agent7 resource unavailable: {path}: {exc}") from exc


def validate_plan_response(value: Mapping[str, Any], expected_mode: str = "") -> None:
    """Validate Agent7's diagnosis + optional separating test cases + tighten guidance."""
    if not isinstance(value, dict) or set(value) != {
        "diagnosis", "summary", "cases", "tighten_guidance"
    }:
        raise ValueError("Agent7 plan must contain exactly diagnosis, summary, cases, tighten_guidance")
    if value["diagnosis"] not in DIAGNOSES:
        raise ValueError("diagnosis must be over_weakened, missed_witness, math_equivalent, or mixed")
    for field in ("summary", "tighten_guidance"):
        if not isinstance(value[field], str) or not value[field].strip():
            raise ValueError(f"{field} must be nonempty text")
    cases = value["cases"]
    if not isinstance(cases, list) or len(cases) > 6:
        raise ValueError("cases must be an array of 0 to 6 test cases")
    if cases:
        mode = expected_mode or "stdin_stdout"
        validate_test_suite({"mode": mode, "cases": cases}, expected_mode=expected_mode)


class RefineAgent:
    name = "Agent7_Refine"

    def __init__(self, client: Any):
        self.client = client

    def plan_and_hunt(self, materials: Mapping[str, Any], sample_id: str) -> Dict[str, Any]:
        if not isinstance(sample_id, str) or not sample_id.strip():
            raise LLMError("Agent7 requires sample_id")
        mode = materials.get("mode")
        if mode not in MODES:
            raise LLMError("Agent7 plan requires a valid execution mode")
        payload = copy.deepcopy(dict(materials))
        validator = lambda value: validate_plan_response(value, expected_mode=mode)
        raw = self.client.complete_json(
            "agent7-plan-hunt", sample_id, _read(PROMPT_PLAN), payload,
            validator, json.loads(_read(SCHEMA_PLAN)),
        )
        validator(raw)
        return copy.deepcopy(raw)

    def tighten_spec(
        self,
        source: str,
        log: str,
        functions: List[str],
        function_id: str,
        specification: Mapping[str, Any],
        alignment_target: Mapping[str, Any],
        sites: Optional[list] = None,
        annotations: Optional[list] = None,
    ) -> Dict[str, Any]:
        if not isinstance(source, str) or not source.strip():
            raise LLMError("Agent7 tighten requires Verus source")
        if not isinstance(log, str) or not log.strip():
            log = "当前锚点规约已通过 Verus 验证，请按 alignment_target 将规约收紧对齐至原始需求并保持验证通过。"
        context = output_repair_context(source, log)
        context["source"] = strip_comments(context["source"])
        public_sites = []
        seen = set()
        for site in sites or []:
            if (not isinstance(site, Mapping)
                    or not isinstance(site.get("id"), str) or not site["id"].strip()
                    or site["id"] in seen or site.get("function") not in functions
                    or site.get("kind") not in {"invariant", "proof"}
                    or type(site.get("line")) is not int or site["line"] < 1
                    or not isinstance(site.get("context"), str) or not site["context"].strip()):
                raise LLMError("Agent7 tighten sites must identify distinct source locations")
            seen.add(site["id"])
            public_sites.append(_clean_site(site))
        existing = [dict(item) for item in (annotations or [])]
        payload = {
            **context,
            "verification_log": log,
            "functions": list(functions),
            "specification": _specification_payload(specification, functions, "Agent7"),
            "alignment_target": copy.deepcopy(dict(alignment_target)),
            "sites": public_sites,
            "annotations": existing,
        }
        validator = lambda value: validate_cheat_repair(value, functions, public_sites)
        raw = self.client.complete_json(
            "agent7-tighten", function_id, _read(PROMPT_TIGHTEN), payload,
            validator, json.loads(_read(SCHEMA_TIGHTEN)),
        )
        validator(raw)
        return copy.deepcopy(raw)
