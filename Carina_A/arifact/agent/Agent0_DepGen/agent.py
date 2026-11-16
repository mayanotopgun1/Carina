"""Kimi-backed two-round dependency selection.

Round1 chooses existing files. Round2 receives exactly those files and builds a
standalone source unit without changing the selected function. No local or
offline answer is synthesized when Kimi is unavailable.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Mapping, Sequence

from Carina_A.carina_a.llm import LLMError

ROOT = Path(__file__).resolve().parent
PROMPT1 = ROOT / "prompt/Dependency_Round1.prompt"
PROMPT2 = ROOT / "prompt/Dependency_Round2.prompt"
SYSTEM1 = PROMPT1
SYSTEM2 = ROOT / "prompt/round2.system.txt"
SCHEMA1 = ROOT / "prompt/schema_round1.json"
SCHEMA2 = ROOT / "prompt/schema_round2.json"


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise LLMError(f"Dependency Agent resource unavailable: {path}: {exc}") from exc


def _fid(function: Mapping[str, Any]) -> str:
    return str(function.get("function_id") or function.get("id") or function.get("name") or "function")


def _rel(path: str) -> str:
    value = str(path).replace("\\", "/")
    if value.startswith("/") or re.match(r"^[A-Za-z]:/", value) or ".." in Path(value).parts:
        raise ValueError(f"dependency path must be relative: {path}")
    return value


def _normal(text: str) -> str:
    return re.sub(r"\s+", "", str(text))


def _validate_round1(allowed: Sequence[str], fid: str):
    allowed_set = {_rel(x) for x in allowed}

    def validate(value: Dict[str, Any]) -> None:
        files = value.get("files")
        if not isinstance(files, list):
            raise ValueError("files must be an array")
        selected = [_rel(x) for x in files]
        if len(selected) != len(set(selected)):
            raise ValueError("files contains duplicates")
        if not set(selected).issubset(allowed_set):
            raise ValueError("files contains a path outside the system catalog")

    return validate


def _validate_round2(fid: str, original: str, selected: Sequence[str]):
    expected = [_rel(x) for x in selected]

    def validate(value: Dict[str, Any]) -> None:
        files = value.get("files")
        if not isinstance(files, list) or [_rel(x) for x in files] != expected:
            raise ValueError("Round2 files must exactly copy Round1 selection")
        source = value.get("source_with_dependencies")
        if not isinstance(source, str) or not source.strip():
            raise ValueError("source_with_dependencies must be nonempty")
        if _normal(original) not in _normal(source):
            raise ValueError("source_with_dependencies does not contain the original function unchanged")

    return validate


def build_catalog(inventory: Mapping[str, Any], snapshot: Path) -> Dict[str, Any]:
    """Build the concrete directory view sent to Round1.

    Kimi cannot inspect a filesystem path by itself, so the path is accompanied
    by relative file names and their available declarations/content.
    """
    functions = inventory.get("functions", []) or []
    by_path: Dict[str, Dict[str, Any]] = {}
    for function in functions:
        rel = str(function.get("relative_path") or "")
        if not rel:
            continue
        entry = by_path.setdefault(rel, {"path": rel, "kind": "source", "symbols": [], "declarations": ""})
        entry["symbols"].append(str(function.get("name", "")))
        entry["declarations"] += str(function.get("signature", "")) + ";\n"
    for path in sorted(snapshot.rglob("*")):
        if not path.is_file() or path.suffix not in {".h", ".c"}:
            continue
        rel = str(path.relative_to(snapshot)).replace("\\", "/")
        entry = by_path.setdefault(rel, {"path": rel, "kind": "header" if path.suffix == ".h" else "source", "symbols": [], "declarations": ""})
        try:
            content = path.read_text(encoding="utf-8")
        except OSError:
            content = ""
        # Round1 sees enough text to select a file, and Round2 receives this
        # exact content when the file is selected.
        entry["content"] = content
    # Include configured/resolved headers that live outside the SUT snapshot.
    # They are addressed by a relative basename in the agent protocol and are
    # materialized into the snapshot by the pipeline before verification.
    for function in functions:
        for header in function.get("resolved_dependency_headers", []) or []:
            path = Path(str(header))
            if not path.is_file():
                continue
            rel = path.name
            entry = by_path.setdefault(rel, {"path": rel, "kind": "header", "symbols": [], "declarations": ""})
            entry["content"] = path.read_text(encoding="utf-8", errors="replace")
    return {"root": str(snapshot), "files": [by_path[key] for key in sorted(by_path)]}


class DependencyAgent:
    name = "Agent0_DepGen"

    def __init__(self, client: Any):
        self.client = client

    def round1(self, function: Mapping[str, Any], system_catalog: Mapping[str, Any]) -> Dict[str, Any]:
        fid = _fid(function)
        allowed = [str(item.get("path")) for item in system_catalog.get("files", []) if isinstance(item, Mapping) and item.get("path")]
        schema = json.loads(_read(SCHEMA1))
        payload = {"function": dict(function), "system_catalog": dict(system_catalog), "response_schema": schema}
        result = self.client.complete_json("dependency-round1", fid, _read(SYSTEM1), payload, _validate_round1(allowed, fid), schema)
        return {"function_id": fid, "files": [_rel(x) for x in result["files"]]}

    def round2(self, function: Mapping[str, Any], selection: Mapping[str, Any], files: Mapping[str, str]) -> Dict[str, Any]:
        fid = _fid(function)
        selected = [_rel(x) for x in selection.get("files", [])]
        provided = {_rel(k): str(v) for k, v in files.items()}
        missing = [path for path in selected if path not in provided]
        if missing:
            raise LLMError("Round2 dependency contents missing: " + ", ".join(missing))
        original = str(function.get("source") or function.get("source_text") or function.get("function_source") or "")
        if not original:
            raise LLMError("Round2 requires the original function source")
        schema = json.loads(_read(SCHEMA2))
        payload = {"function": dict(function), "round1": {"files": selected}, "dependency_files": [{"path": path, "content": provided[path]} for path in selected], "response_schema": schema}
        result = self.client.complete_json("dependency-round2", fid, _read(SYSTEM2), payload, _validate_round2(fid, original, selected), schema)
        return {"function_id": fid, "files": selected, "source_with_dependencies": str(result["source_with_dependencies"])}

    def run(self, function: Mapping[str, Any], system_catalog: Mapping[str, Any], files: Mapping[str, str]) -> Dict[str, Any]:
        selection = self.round1(function, system_catalog)
        unit = self.round2(function, selection, files)
        return {"round1": selection, "round2": unit}

