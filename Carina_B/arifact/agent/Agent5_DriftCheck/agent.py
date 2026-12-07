"""Analyze semantic drift between baseline requirements/specs and final verified specs."""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any, Dict, Mapping

from Carina_B.carina_b.drift_check import round1_spec_view
from Carina_B.carina_b.llm import LLMError

ROOT = Path(__file__).resolve().parent
PROMPT = ROOT / "prompt/Agent5_DriftCheck.prompt"
SCHEMA = ROOT / "prompt/schema.json"

VERDICTS = {"consistent", "inconsistent", "uncertain"}
CATEGORIES = {
    "precondition_strengthened",
    "postcondition_weakened",
    "condition_omitted",
    "algorithm_mismatch",
    "other_drift",
}
SEVERITIES = {"high", "medium", "low"}
LIKELY_CAUSES = {
    "implementation_bug",
    "spec_limitation",
    "scope_exclusion",
    "unclear",
}


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise LLMError(f"Agent5 resource unavailable: {path}: {exc}") from exc


def validate_drift_analysis(value: Mapping[str, Any]) -> None:
    """Validate structured drift report produced by Agent5."""
    if not isinstance(value, dict) or set(value) != {"verdict", "summary", "differences"}:
        raise ValueError("response must contain exactly verdict, summary and differences")
    verdict = value["verdict"]
    if verdict not in VERDICTS:
        raise ValueError("verdict must be one of consistent, inconsistent, uncertain")
    summary = value["summary"]
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("summary must be nonempty text")
    differences = value["differences"]
    if not isinstance(differences, list):
        raise ValueError("differences must be an array")
    seen_ids = set()
    for index, item in enumerate(differences, start=1):
        required = {
            "id", "category", "severity", "baseline_behavior", "final_behavior",
            "spec_evolution", "likely_cause", "test_hint",
        }
        if not isinstance(item, dict) or set(item) != required:
            raise ValueError(f"differences[{index - 1}] must contain exact required fields")
        diff_id = item["id"]
        if not isinstance(diff_id, str) or not re.fullmatch(r"D[1-9]\d*", diff_id.strip()):
            raise ValueError(f"differences[{index - 1}].id must be D1, D2, ...")
        if diff_id.strip() in seen_ids:
            raise ValueError(f"duplicate difference id: {diff_id}")
        seen_ids.add(diff_id.strip())
        if item["category"] not in CATEGORIES:
            raise ValueError(f"unsupported category: {item['category']}")
        if item["severity"] not in SEVERITIES:
            raise ValueError(f"unsupported severity: {item['severity']}")
        if item["likely_cause"] not in LIKELY_CAUSES:
            raise ValueError(f"unsupported likely_cause: {item['likely_cause']}")
        for field in ("baseline_behavior", "final_behavior", "spec_evolution"):
            if not isinstance(item[field], str) or not item[field].strip():
                raise ValueError(f"differences[{index - 1}].{field} must be nonempty text")
        hint = item["test_hint"]
        if not isinstance(hint, dict) or set(hint) != {"target_condition", "suggested_inputs"}:
            raise ValueError(f"differences[{index - 1}].test_hint requires target_condition and suggested_inputs")
        if not isinstance(hint["target_condition"], str) or not hint["target_condition"].strip():
            raise ValueError(f"differences[{index - 1}].test_hint.target_condition must be nonempty text")
        inputs = hint["suggested_inputs"]
        if not isinstance(inputs, list) or any(
            not isinstance(entry, str) or not entry.strip() for entry in inputs
        ):
            raise ValueError(f"differences[{index - 1}].test_hint.suggested_inputs must be an array of nonempty strings")
    if verdict == "inconsistent" and not differences:
        raise ValueError("verdict inconsistent requires at least one entry in differences")


def _select_functions(functions: Any, label: str) -> list:
    if not isinstance(functions, list) or not functions:
        raise LLMError(f"Agent5 {label} 缺少非空的 functions")
    selected = []
    for function in functions:
        if not isinstance(function, Mapping) or any(
            not isinstance(function.get(field), str)
            for field in ("name", "signature", "spec", "contract")
        ):
            raise LLMError(f"Agent5 {label} 每个函数需要 name、signature、spec、contract 文本")
        if not function["name"].strip() or not function["signature"].strip():
            raise LLMError(f"Agent5 {label} 函数名称和签名不能为空")
        item = {field: function[field] for field in ("name", "signature", "spec", "contract")}
        if "concept_mapping" in function:
            item["concept_mapping"] = copy.deepcopy(function["concept_mapping"])
        if "binding" in function:
            item["binding"] = copy.deepcopy(function["binding"])
        for field in ("goals", "annotations"):
            if isinstance(function.get(field), list):
                item[field] = copy.deepcopy(function[field])
        selected.append(item)
    return selected


def _payload(materials: Mapping[str, Any]) -> Dict[str, Any]:
    if not isinstance(materials, Mapping):
        raise LLMError("Agent5 输入必须是一个对象")
    baseline = materials.get("baseline")
    final = materials.get("final")
    if not isinstance(baseline, Mapping) or not isinstance(final, Mapping):
        raise LLMError("Agent5 输入需要 baseline 和 final 两组资料")
    req = baseline.get("requirement")
    if not isinstance(req, str) or not req.strip():
        raise LLMError("Agent5 baseline 缺少初始原子需求 requirement")
    translated = final.get("translated_requirement")
    if not isinstance(translated, str) or not translated.strip():
        raise LLMError("Agent5 final 缺少回译需求 translated_requirement")
    out_baseline: Dict[str, Any] = {
        "requirement": req.strip(),
        "functions": _select_functions(baseline.get("functions"), "baseline"),
    }
    original = baseline.get("original_requirement")
    if isinstance(original, str) and original.strip():
        out_baseline["original_requirement"] = original.strip()
    round1 = round1_spec_view(baseline.get("round1_spec"))
    if round1:
        out_baseline["round1_spec"] = copy.deepcopy(round1)
    if isinstance(baseline.get("output_model"), str) and baseline["output_model"].strip():
        out_baseline["output_model"] = baseline["output_model"]
    out_final: Dict[str, Any] = {
        "translated_requirement": translated.strip(),
        "functions": _select_functions(final.get("functions"), "final"),
    }
    if isinstance(final.get("output_model"), str) and final["output_model"].strip():
        out_final["output_model"] = final["output_model"]
    return {"baseline": out_baseline, "final": out_final}


class DriftCheckAgent:
    name = "Agent5_DriftCheck"

    def __init__(self, client: Any):
        self.client = client

    def run(self, materials: Mapping[str, Any], sample_id: str) -> Dict[str, Any]:
        if not isinstance(sample_id, str) or not sample_id.strip():
            raise LLMError("Agent5 输入缺少 sample_id")
        raw = self.client.complete_json(
            "agent5-drift-check", sample_id, _read(PROMPT), _payload(materials),
            validate_drift_analysis, json.loads(_read(SCHEMA)),
        )
        validate_drift_analysis(raw)
        return {
            "sample_id": sample_id,
            "verdict": raw["verdict"],
            "summary": raw["summary"].strip(),
            "differences": copy.deepcopy(raw["differences"]),
        }


def run(materials: Mapping[str, Any], sample_id: str, client: Any) -> Dict[str, Any]:
    return DriftCheckAgent(client).run(materials, sample_id)
