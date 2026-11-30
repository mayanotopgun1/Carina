"""Generate targeted test cases from Agent5 drift analysis."""
from __future__ import annotations

import copy
import json
import math
import re
from pathlib import Path
from typing import Any, Dict, Mapping

from Carina_B.carina_b.llm import LLMError

ROOT = Path(__file__).resolve().parent
PROMPT = ROOT / "prompt/Agent6_TestGen.prompt"
SCHEMA = ROOT / "prompt/schema.json"

MODES = {"stdin_stdout", "function_harness"}
ORACLE_KINDS = {"tokens", "exact", "float_tol"}


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise LLMError(f"Agent6 resource unavailable: {path}: {exc}") from exc


def validate_test_suite(value: Mapping[str, Any], expected_mode: str = "") -> None:
    """Validate structured test cases produced by Agent6."""
    if not isinstance(value, dict) or set(value) != {"mode", "cases"}:
        raise ValueError("response must contain exactly mode and cases")
    mode = value["mode"]
    if mode not in MODES:
        raise ValueError("mode must be stdin_stdout or function_harness")
    if expected_mode and mode != expected_mode:
        raise ValueError(f"mode must match requested execution mode: {expected_mode}")
    cases = value["cases"]
    if not isinstance(cases, list) or not (1 <= len(cases) <= 12):
        raise ValueError("cases must be a nonempty array of 1 to 12 test cases")
    seen_ids = set()
    for index, case in enumerate(cases):
        if not isinstance(case, dict):
            raise ValueError(f"cases[{index}] must be an object")
        required = {"id", "diff_id", "purpose", "stdin", "oracle"}
        allowed = required | ({"harness_code"} if mode == "function_harness" else set())
        if not required.issubset(case) or set(case) - allowed:
            raise ValueError(f"cases[{index}] has missing or unexpected fields for mode {mode}")
        case_id = case["id"]
        if not isinstance(case_id, str) or not re.fullmatch(r"T[1-9]\d*", case_id.strip()):
            raise ValueError(f"cases[{index}].id must be T1, T2, ...")
        if case_id.strip() in seen_ids:
            raise ValueError(f"duplicate test case id: {case_id}")
        seen_ids.add(case_id.strip())
        for field in ("diff_id", "purpose"):
            if not isinstance(case[field], str) or not case[field].strip():
                raise ValueError(f"cases[{index}].{field} must be nonempty text")
        if not isinstance(case["stdin"], str):
            raise ValueError(f"cases[{index}].stdin must be a string")
        if mode == "function_harness":
            harness = case.get("harness_code")
            if not isinstance(harness, str) or not re.search(r"\bfn\s+main\s*\(", harness):
                raise ValueError(f"cases[{index}].harness_code must define fn main()")
        oracle = case["oracle"]
        if not isinstance(oracle, dict) or not {"kind", "expected"}.issubset(oracle):
            raise ValueError(f"cases[{index}].oracle requires kind and expected")
        if set(oracle) - {"kind", "expected", "abs_tol", "rel_tol"}:
            raise ValueError(f"cases[{index}].oracle has unexpected fields")
        kind = oracle["kind"]
        if kind not in ORACLE_KINDS:
            raise ValueError(f"cases[{index}].oracle.kind must be tokens, exact, or float_tol")
        if not isinstance(oracle["expected"], str):
            raise ValueError(f"cases[{index}].oracle.expected must be a string")
        if kind == "float_tol":
            try:
                expected_num = float(oracle["expected"].strip())
            except ValueError:
                raise ValueError(f"cases[{index}].oracle.expected must be a numeric string for float_tol") from None
            if not math.isfinite(expected_num):
                raise ValueError(f"cases[{index}].oracle.expected must be finite for float_tol")
            for tol_field in ("abs_tol", "rel_tol"):
                if tol_field in oracle:
                    tol = oracle[tol_field]
                    if not isinstance(tol, (int, float)) or isinstance(tol, bool) or not math.isfinite(tol) or tol < 0:
                        raise ValueError(f"cases[{index}].oracle.{tol_field} must be a non-negative finite number")


def _payload(materials: Mapping[str, Any]) -> Dict[str, Any]:
    if not isinstance(materials, Mapping):
        raise LLMError("Agent6 输入必须是一个对象")
    mode = materials.get("mode")
    if mode not in MODES:
        raise LLMError("Agent6 输入需要合法的 mode（stdin_stdout 或 function_harness）")
    original = materials.get("original_requirement")
    if not isinstance(original, str) or not original.strip():
        raise LLMError("Agent6 输入缺少原始题目描述 original_requirement")
    requirement = materials.get("requirement")
    if not isinstance(requirement, str) or not requirement.strip():
        raise LLMError("Agent6 输入缺少初始原子需求 requirement")
    drift = materials.get("drift")
    if not isinstance(drift, Mapping) or "verdict" not in drift or "differences" not in drift:
        raise LLMError("Agent6 输入缺少 Agent5 的 drift 分析结果")
    payload: Dict[str, Any] = {
        "mode": mode,
        "original_requirement": original.strip(),
        "requirement": requirement.strip(),
        "drift": {
            "verdict": drift["verdict"],
            "summary": drift.get("summary", ""),
            "differences": copy.deepcopy(drift["differences"]),
        },
    }
    if "functions" in materials and isinstance(materials["functions"], list):
        payload["functions"] = copy.deepcopy(materials["functions"])
    return payload


class TestGenAgent:
    name = "Agent6_TestGen"

    def __init__(self, client: Any):
        self.client = client

    def run(self, materials: Mapping[str, Any], sample_id: str) -> Dict[str, Any]:
        if not isinstance(sample_id, str) or not sample_id.strip():
            raise LLMError("Agent6 输入缺少 sample_id")
        payload = _payload(materials)
        expected_mode = payload["mode"]
        validator = lambda value: validate_test_suite(value, expected_mode=expected_mode)
        raw = self.client.complete_json(
            "agent6-test-gen", sample_id, _read(PROMPT), payload,
            validator, json.loads(_read(SCHEMA)),
        )
        validator(raw)
        return {
            "sample_id": sample_id,
            "mode": raw["mode"],
            "cases": copy.deepcopy(raw["cases"]),
        }


def run(materials: Mapping[str, Any], sample_id: str, client: Any) -> Dict[str, Any]:
    return TestGenAgent(client).run(materials, sample_id)
