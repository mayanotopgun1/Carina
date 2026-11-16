"""Carina_A's fail-closed implementation-intent -> Agent2 -> Frama-C -> Agent3 pipeline.

Formal analysis is LLM-backed. Missing keys, timeouts, schema errors, and
failed stages stop the run; no offline substitute is promoted to a result.
"""
from __future__ import annotations

import json
import os
import shutil
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from .inventory import inventory, verify_unchanged
from .llm import KimiClient
from .testing import SpecTester, _obligations
from .verifier import FramaCVerifier

try:
    from API.LLM import load_api_key
except Exception:  # pragma: no cover
    load_api_key = None

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SUT = ROOT / "dataset/AerospaceToySystem"
DEFAULT_REQ = ROOT / "dataset/analysis/requirements_readable.md"
TOOL_VERSION = "1.3.0"


@dataclass
class PipelineResult:
    metadata: Dict[str, Any]
    sources: List[Dict[str, Any]]
    intents: List[Dict[str, Any]]
    contracts: List[Dict[str, Any]]
    obligations: List[Dict[str, Any]]
    tests: List[Dict[str, Any]]
    findings: List[Dict[str, Any]]
    verification: Dict[str, Any]
    coverage: Dict[str, Any]
    stages: Dict[str, Any]


def _load_stage(name: str):
    import importlib
    return importlib.import_module(f"Carina_A.arifact.agent.{name}.agent")


def _load_dependency_stage():
    import importlib
    return importlib.import_module("Carina_A.arifact.agent.Agent0_DepGen.agent")


def _source_rows(inv: Mapping[str, Any]) -> List[Dict[str, Any]]:
    return [{"path": m["path"], "relative_path": m["relative_path"], "functions": m["function_count"]} for m in inv["modules"]]


def _record_dependency_artifacts(fn: Dict[str, Any], dep_result: Mapping[str, Any], snapshot: Path, debug_dir: Path) -> None:
    round1 = dict(dep_result.get("round1", {}))
    round2 = dict(dep_result.get("round2", {}))
    selected = [str(x).replace("\\", "/") for x in round1.get("files", [])]
    fn["selected_dependency_files"] = selected
    fn["source_with_dependencies"] = str(round2.get("source_with_dependencies", ""))
    dep_dir = debug_dir / "dependency_units"
    dep_dir.mkdir(parents=True, exist_ok=True)
    unit_path = dep_dir / (str(fn["function_id"]).replace("/", "__") + ".c")
    unit_path.write_text(fn["source_with_dependencies"], encoding="utf-8")
    fn["dependency_unit_path"] = str(unit_path)
    ledger_dir = debug_dir / "dependency_rounds"
    ledger_dir.mkdir(parents=True, exist_ok=True)
    stem = str(fn["function_id"]).replace("/", "__")
    (ledger_dir / (stem + ".round1.json")).write_text(json.dumps(round1, ensure_ascii=False, indent=2), encoding="utf-8")
    (ledger_dir / (stem + ".round2.json")).write_text(json.dumps({"function_id": fn["function_id"], "files": selected, "source_file": str(unit_path)}, ensure_ascii=False, indent=2), encoding="utf-8")


def _base_metadata(sut: Path, requirements: Path, inv: Mapping[str, Any], *, status: str, llm: bool, error_count: int = 0) -> Dict[str, Any]:
    return {
        "tool": "Carina_A", "version": TOOL_VERSION,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "run_status": status, "sut": str(sut), "requirements": None,
        "requirements_mode": "disabled", "requirements_used": False,
        "source_count": len(inv["modules"]), "function_count": len(inv["functions"]),
        "llm_required": True, "llm_enabled": bool(llm), "llm_complete": False,
        "llm_errors": error_count, "offline": False,
        "policy": "Kimi is mandatory; stage failure is fail-closed; no offline analysis path",
        "sut_unchanged": verify_unchanged(inv["manifest"]),
        "frama_timeout_seconds": float(os.environ.get("CARINA_FRAMA_TIMEOUT", "120")),
        "kimi_timeout_seconds": float(os.environ.get("CARINA_KIMI_TIMEOUT", "120")),
        "dependency_include_roots": list(inv.get("include_roots", [])),
    }


def _blocked_result(sut: Path, requirements: Path, inv: Mapping[str, Any], stages: Dict[str, Any], error: Dict[str, Any], *, llm: bool, intents: Optional[List[Dict[str, Any]]] = None, contracts: Optional[List[Dict[str, Any]]] = None) -> PipelineResult:
    stages.setdefault("errors", []).append(error)
    meta = _base_metadata(sut, requirements, inv, status="blocked", llm=llm, error_count=1)
    meta["blocked_stage"] = error.get("stage")
    return PipelineResult(meta, _source_rows(inv), intents or [], contracts or [], [], [], [],
                          {"frama_c": {"status": "not-run", "reason": "LLM stage did not complete"}},
                          {"status": "not-run", "planned_obligations": 0, "percentage": None}, stages)


def _drop_attached_contract(src: str, pos: int) -> str:
    prefix = src[:pos]
    while prefix.rstrip().endswith("*/"):
        close = prefix.rfind("*/")
        begin = prefix.rfind("/*@", 0, close)
        if begin < 0 or prefix[close + 2:].strip():
            break
        prefix = prefix[:begin]
    return prefix


def _module_unit(module: Mapping[str, Any], funcs: List[Mapping[str, Any]], contracts: List[Mapping[str, Any]], snapshot: Path, out: Path) -> Path:
    rel, src = str(module["relative_path"]), str(module["source_text"])
    # A single-function verification unit can use the exact Round2 source
    # unit. Multi-function modules retain the module source and selected
    # headers so calls between functions remain available.
    if len(funcs) == 1 and str(funcs[0].get("source_with_dependencies", "")).strip():
        src = str(funcs[0]["source_with_dependencies"])
    resolved_headers = sorted({
        str(header) for fn in funcs for header in fn.get("resolved_dependency_headers", [])
    })
    if resolved_headers and src == str(module["source_text"]):
        include_block = "\n".join(f'#include "{header}"' for header in resolved_headers) + "\n"
        src = include_block + src
    inserts = []
    for fn, contract in zip(funcs, contracts):
        pos = src.find(str(fn["source"]))
        if pos < 0:
            pos = src.find(str(fn["signature"]))
        if pos < 0:
            raise ValueError(f"function source not found: {fn['function_id']}")
        acsl = str(contract.get("acsl", "")).strip()
        if not acsl or contract.get("contract_status") in {"blocked", "unavailable"}:
            raise ValueError(f"missing valid Agent2 contract: {fn['function_id']}")
        if "/*@" not in acsl:
            acsl = "/*@\n" + acsl + "\n*/"
        inserts.append((pos, acsl + "\n"))
    for pos, annotation in sorted(inserts, reverse=True):
        src = _drop_attached_contract(src, pos) + annotation + src[pos:]
    target = snapshot / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(src, encoding="utf-8")
    unit = out / "verification_units" / rel
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(src, encoding="utf-8")
    return target


def _mirror_headers(inv: Mapping[str, Any], snapshot: Path) -> None:
    selected = {
        str(path).replace("\\", "/")
        for fn in inv.get("functions", [])
        for path in (fn.get("selected_dependency_files", []) or [])
        if str(path).lower().endswith(".h")
    }
    headers = [snapshot / rel for rel in sorted(selected) if (snapshot / rel).is_file()]
    for module in inv["modules"]:
        directory = (snapshot / module["relative_path"]).parent
        directory.mkdir(parents=True, exist_ok=True)
        for header in headers:
            destination = directory / header.name
            if not destination.exists():
                destination.write_text(header.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")


def _module_diagnostic(rel: str, function_id: str, result: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    status = str(result.get("status", "unavailable"))
    if status in {"proved", "unavailable"}:
        return None
    return {
        "id": "FRAMA-" + rel.replace("/", "__") + "-" + function_id.replace("/", "__"), "kind": "verification_status",
        "scope": "function", "module": rel, "function_id": function_id, "classification": "UNRESOLVED",
        "severity": "medium" if status in {"unproved", "timeout"} else "high",
        "confidence": "low" if status in {"unproved", "timeout"} else "high",
        "message": f"Frama-C returned {status} for {function_id}; this requires Agent3 diagnosis and is not an implementation verdict.",
        "evidence": result.get("diagnostics", [])[:20], "frama": dict(result),
    }


def _aggregate_coverage(results: List[Mapping[str, Any]]) -> Dict[str, Any]:
    planned = sum(int(r.get("coverage", {}).get("planned_obligations", 0)) for r in results)
    feasible = sum(int(r.get("coverage", {}).get("feasible_obligations", 0)) for r in results)
    executed = sum(int(r.get("coverage", {}).get("executed_oracles", 0)) for r in results)
    passed = sum(int(r.get("coverage", {}).get("passed_oracles", 0)) for r in results)
    failed = sum(int(r.get("coverage", {}).get("failed_oracles", 0)) for r in results)
    covered = sum(int(r.get("coverage", {}).get("covered_or_violated", 0)) for r in results)
    return {"planned_obligations": planned, "feasible_obligations": feasible,
            "unknown_obligations": max(0, planned - covered), "executed_oracles": executed,
            "passed_oracles": passed, "failed_oracles": failed, "covered_or_violated": covered,
            "percentage": round(100.0 * covered / planned, 1) if planned else None,
            "definition": "the denominator is every planned obligation; skipped, unknown, and unexecuted obligations remain uncovered"}


def run_pipeline(sut: Path, requirements: Optional[Path], out_dir: Path, use_llm: bool = True, frama_c_cmd: Optional[str] = None, offline: bool = False, function_ids: Optional[List[str]] = None, include_roots: Optional[List[str]] = None) -> PipelineResult:
    """Run the Kimi-backed implementation-only analysis pipeline.

    ``requirements`` remains an ignored compatibility argument.  The current
    workflow does not read or transmit an external requirements document.
    ``offline`` remains only to reject old callers because there is no local
    substitute for the required Kimi stages.
    """
    if offline or not use_llm:
        raise ValueError("Carina_A formal analysis requires Kimi; offline analysis has been removed")
    out_dir.mkdir(parents=True, exist_ok=True)
    # Keep the detailed execution workspace out of the user's main result
    # view.  The public artifacts are assembled by write_report below.
    debug_dir = out_dir / ".debug"
    debug_dir.mkdir(parents=True, exist_ok=True)
    # The current production mode is implementation-only.  Keep the legacy
    # requirements argument for command compatibility, but never read or send
    # that file to any agent.
    inv = inventory(sut, debug_dir / "sut_snapshot", include_roots=include_roots)
    if function_ids:
        wanted = set(function_ids)
        selected = [f for f in inv["functions"] if f["function_id"] in wanted or f["name"] in wanted]
        missing = sorted(wanted - {f["function_id"] for f in selected} - {f["name"] for f in selected})
        if missing:
            raise ValueError("unknown function selector(s): " + ", ".join(missing))
        inv["functions"] = selected
    stages: Dict[str, Any] = {"dependency_round1": [], "dependency_round2": [], "agent1": [], "agent2": [], "frama_c": [], "agent3": [], "errors": []}
    try:
        if load_api_key is None:
            raise RuntimeError("API/LLM.py is unavailable")
        load_api_key()
        client = KimiClient(out_dir=debug_dir, timeout=float(os.environ.get("CARINA_KIMI_TIMEOUT", "120")), retries=int(os.environ.get("CARINA_KIMI_RETRIES", "1")))
    except Exception as exc:
        return _blocked_result(sut, requirements, inv, stages, {"stage": "kimi-init", "status": "blocked", "error": f"{type(exc).__name__}: {exc}"}, llm=False)

    dependency_agent = _load_dependency_stage().DependencyAgent(client)
    dependency_catalog = _load_dependency_stage().build_catalog(inv, debug_dir / "sut_snapshot")
    dependency_contents = {
        str(item.get("path")): str(item.get("content", ""))
        for item in dependency_catalog.get("files", [])
        if item.get("path") and item.get("content") is not None
    }
    agent1 = _load_stage("Agent1_IntenGen").IntentAgent(client)
    agent2 = _load_stage("Agent2_SpecGen").SpecAgent(client)
    agent3 = _load_stage("Agent3_TestGen")
    intents: List[Dict[str, Any]] = []
    contracts: List[Dict[str, Any]] = []
    for index, fn in enumerate(inv["functions"]):
        fid = str(fn["function_id"])
        try:
            selection = dependency_agent.round1(fn, dependency_catalog)
            stages["dependency_round1"].append({"function_id": fid, "status": "ok", "files": selection.get("files", [])})
            unit = dependency_agent.round2(fn, selection, dependency_contents)
            # Materialize selected files under the immutable run snapshot so
            # Frama-C sees exactly the same declarations Round2 saw.
            for rel in unit.get("files", []):
                target = debug_dir / "sut_snapshot" / str(rel)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(dependency_contents[str(rel)], encoding="utf-8")
            _record_dependency_artifacts(fn, {"round1": selection, "round2": unit}, debug_dir / "sut_snapshot", debug_dir)
            stages["dependency_round2"].append({"function_id": fid, "status": "ok", "files": unit.get("files", [])})
        except Exception as exc:
            error = {"stage": "dependency", "function_id": fid, "status": "failed", "error": f"{type(exc).__name__}: {exc}"}
            stages["dependency_round1"].append(error)
            stages["dependency_round2"].append({"function_id": fid, "status": "not-run", "reason": "Round1 or Round2 failed"})
            # Preserve the old fail-closed stage marker: downstream agents did
            # not run because the required dependency stage failed.
            stages["agent1"].append({"function_id": fid, "status": "failed", "reason": "dependency stage failed"})
            stages["agent2"].append({"function_id": fid, "status": "not-run", "reason": "dependency stage failed"})
            stages["errors"].append(error)
            for skipped in inv["functions"][index + 1:]:
                stages["dependency_round1"].append({"function_id": skipped["function_id"], "status": "not-run", "reason": "previous Kimi stage failed"})
                stages["dependency_round2"].append({"function_id": skipped["function_id"], "status": "not-run", "reason": "previous Kimi stage failed"})
                stages["agent1"].append({"function_id": skipped["function_id"], "status": "not-run", "reason": "previous Kimi stage failed"})
                stages["agent2"].append({"function_id": skipped["function_id"], "status": "not-run", "reason": "previous Kimi stage failed"})
            return _blocked_result(sut, requirements, inv, stages, error, llm=True, intents=intents, contracts=contracts)
        try:
            # Keep the two Kimi requests visible in the stage ledger. Round2
            # receives Round1's exact JSON and is only allowed to add the
            # variable mapping.
            round1_intent = agent1.round1(fn)
            round1_dir = debug_dir / "agent1_rounds"
            round1_dir.mkdir(parents=True, exist_ok=True)
            round1_dir.joinpath(str(fid).replace("/", "__") + ".round1.json").write_text(json.dumps(round1_intent, ensure_ascii=False, indent=2), encoding="utf-8")
            intent = agent1.round2(fn, round1_intent)
            round1_dir.joinpath(str(fid).replace("/", "__") + ".round2.json").write_text(json.dumps(intent, ensure_ascii=False, indent=2), encoding="utf-8")
            intents.append(intent)
            stages["agent1"].append({"function_id": fid, "status": "ok", "source": "kimi", "round1": "ok", "round2": "ok", "variable_mapping_count": len(intent.get("variable_mapping", []) or [])})
        except Exception as exc:
            error = {"stage": "agent1", "function_id": fid, "status": "failed", "error": f"{type(exc).__name__}: {exc}"}
            stages["agent1"].append(error)
            for skipped in inv["functions"][index + 1:]:
                stages["dependency_round1"].append({"function_id": skipped["function_id"], "status": "not-run", "reason": "previous Kimi stage failed"})
                stages["dependency_round2"].append({"function_id": skipped["function_id"], "status": "not-run", "reason": "previous Kimi stage failed"})
                stages["agent1"].append({"function_id": skipped["function_id"], "status": "not-run", "reason": "previous Kimi stage failed"})
                stages["agent2"].append({"function_id": skipped["function_id"], "status": "not-run", "reason": "previous Kimi stage failed"})
            return _blocked_result(sut, requirements, inv, stages, error, llm=True, intents=intents, contracts=contracts)
        try:
            # Agent2's wire response is deliberately just {"acsl": "..."}.
            # Add the local bookkeeping needed by the rest of the pipeline
            # after Kimi returns; none of this metadata is sent back to Agent2.
            generated = agent2.run(intent)
            contract = {
                "function_id": fid,
                "function_name": str(fn.get("name", fid)),
                "acsl": str(generated["acsl"]).strip(),
                "contract_status": "candidate_unverified",
                "basis": "agent1_intent",
            }
            contracts.append(contract)
            stages["agent2"].append({"function_id": fid, "status": "ok", "source": "kimi", "contract_status": contract["contract_status"], "basis": contract["basis"]})
        except Exception as exc:
            error = {"stage": "agent2", "function_id": fid, "status": "failed", "error": f"{type(exc).__name__}: {exc}"}
            stages["agent2"].append(error)
            for skipped in inv["functions"][index + 1:]:
                stages["dependency_round1"].append({"function_id": skipped["function_id"], "status": "not-run", "reason": "previous Kimi stage failed"})
                stages["dependency_round2"].append({"function_id": skipped["function_id"], "status": "not-run", "reason": "previous Kimi stage failed"})
                stages["agent1"].append({"function_id": skipped["function_id"], "status": "not-run", "reason": "previous Kimi stage failed"})
                stages["agent2"].append({"function_id": skipped["function_id"], "status": "not-run", "reason": "previous Kimi stage failed"})
            return _blocked_result(sut, requirements, inv, stages, error, llm=True, intents=intents, contracts=contracts)

    blocked_contracts = [
        str(contract.get("function_id")) for contract in contracts
        if contract.get("contract_status") == "blocked"
    ]
    if blocked_contracts:
        error = {
            "stage": "agent2",
            "status": "blocked",
            "function_ids": blocked_contracts,
            "error": "Agent2 had insufficient semantic material for a contract; Frama-C and Agent3 were not started",
        }
        return _blocked_result(sut, requirements, inv, stages, error, llm=True, intents=intents, contracts=contracts)

    obligations: List[Dict[str, Any]] = []
    for contract in contracts:
        obligations.extend(_obligations(contract))
    snapshot = debug_dir / "sut_snapshot"
    _mirror_headers(inv, snapshot)
    verifier = FramaCVerifier(frama_c_cmd, timeout=float(os.environ.get("CARINA_FRAMA_TIMEOUT", "120")))
    by_module: Dict[str, List[Mapping[str, Any]]] = {}
    contracts_by_module: Dict[str, List[Mapping[str, Any]]] = {}
    for fn, contract in zip(inv["functions"], contracts):
        by_module.setdefault(fn["relative_path"], []).append(fn)
        contracts_by_module.setdefault(fn["relative_path"], []).append(contract)
    module_lookup = {m["relative_path"]: m for m in inv["modules"]}
    verification_by_module: Dict[str, Dict[str, Any]] = {}
    verification_by_function: Dict[str, Dict[str, Any]] = {}
    findings: List[Dict[str, Any]] = []
    for rel, module_funcs in by_module.items():
        function_results = {}
        try:
            unit = _module_unit(module_lookup[rel], list(module_funcs), contracts_by_module[rel], snapshot, debug_dir)
            function_results = {}
            for fn in module_funcs:
                dependency_units = [
                    snapshot / str(dep)
                    for dep in fn.get("dependency_files", [])
                    if (snapshot / str(dep)).is_file() and str(snapshot / str(dep)) != str(unit)
                ]
                function_result = verifier.verify(
                    unit,
                    str(fn["name"]),
                    [Path(p) for p in inv["include_dirs"]],
                    debug_dir / "frama_logs",
                    additional_units=dependency_units,
                )
                function_results[str(fn["function_id"])] = function_result
                verification_by_function[str(fn["function_id"])] = function_result
                stages["frama_c"].append({"function_id": fn["function_id"], "module": rel, "status": function_result.get("status"), "command_source": function_result.get("command_source"), "log": function_result.get("log"), "proof_scope": function_result.get("proof_scope"), "dependency_units": [str(p) for p in dependency_units]})
                if function_result.get("status") in {"unavailable", "tool-error", "source-error"}:
                    stages["errors"].append({"stage": "frama_c", "function_id": fn["function_id"], "status": "failed", "reason": function_result.get("reason") or function_result.get("diagnostics", [])})
                diagnostic = _module_diagnostic(rel, str(fn["function_id"]), function_result)
                if diagnostic:
                    findings.append(diagnostic)
            result = {"status": "executed", "proof_scope": "functions", "functions": function_results, "command_source": verifier.command.source if verifier.command else None}
        except Exception as exc:
            result = {"status": "tool-error", "classification": "environment_error", "proven": False, "diagnostics": [str(exc)], "goals": []}
        verification_by_module[rel] = result
        if not function_results:
            stages["frama_c"].append({"module": rel, "status": result.get("status"), "command_source": result.get("command_source"), "log": result.get("log")})
    for fn, contract in zip(inv["functions"], contracts):
        contract["verification"] = verification_by_function.get(str(fn["function_id"]), {"status": "unavailable"})

    if findings:
        decision_agent = agent3.DecisionAgent(client)
        for finding in list(findings):
            rel = str(finding["module"])
            fn = next((candidate for candidate in by_module[rel] if candidate["function_id"] == finding.get("function_id")), by_module[rel][0])
            index = inv["functions"].index(fn)
            try:
                decision = decision_agent.classify(fn, intents[index], contracts[index], {"frama": finding["frama"], "finding": finding})
                finding["agent3"] = decision
                finding["classification"] = {"IMPLEMENTATION_ERROR": "OMG", "CONTRACT_ERROR": "MAYA", "UNRESOLVED": "MAYA"}.get(decision.get("classification"), "MAYA")
                stages["agent3"].append({"scope": "module", "module": rel, "status": "classified", "classification": decision.get("classification")})
            except Exception as exc:
                stages["agent3"].append({"scope": "module", "module": rel, "status": "failed", "error": f"{type(exc).__name__}: {exc}"})
                stages["errors"].append({"stage": "agent3", "scope": "module", "module": rel, "status": "failed", "error": f"{type(exc).__name__}: {exc}"})
                finding["classification"] = "MAYA"

    # A contract diagnosis is the only condition that permits refinement.  A
    # bounded retry asks Agent2 for another minimal ACSL response from the
    # unchanged Agent1 hand-off, then runs Frama-C again.  Unknown goals and
    # implementation candidates therefore remain untouched.
    repair_candidates = [
        finding for finding in findings
        if isinstance(finding.get("agent3"), Mapping)
        and finding["agent3"].get("classification") == "CONTRACT_ERROR"
    ]
    for finding in repair_candidates:
        rel = str(finding["module"])
        fid = str(finding.get("function_id"))
        fn = next((candidate for candidate in by_module.get(rel, []) if str(candidate.get("function_id")) == fid), None)
        if fn is None:
            stages["errors"].append({"stage": "agent2-repair", "function_id": fid, "status": "failed", "error": "function was not found in the selected module"})
            continue
        index = next((i for i, candidate in enumerate(inv["functions"]) if str(candidate.get("function_id")) == fid), -1)
        if index < 0:
            stages["errors"].append({"stage": "agent2-repair", "function_id": fid, "status": "failed", "error": "function was not found in the selected inventory"})
            continue
        old_contract = contracts[index]
        try:
            # A repair request still uses the minimal Agent2 protocol: it may
            # regenerate ACSL from Agent1's intent, but it never receives the
            # implementation or the dependency unit.  Keep the local wrapper
            # so the subsequent verification step can use the same shape.
            generated = agent2.repair(fn, intents[index], old_contract, finding["agent3"], {"frama": finding.get("frama", {}), "finding": finding})
            repaired = {
                "function_id": fid,
                "function_name": str(fn.get("name", fid)),
                "acsl": str(generated["acsl"]).strip(),
                "contract_status": "candidate_unverified",
                "basis": "agent1_intent",
            }
            local_index = next(i for i, candidate in enumerate(by_module[rel]) if str(candidate.get("function_id")) == fid)
            contracts[index] = repaired
            contracts_by_module[rel][local_index] = repaired
            unit = _module_unit(module_lookup[rel], list(by_module[rel]), contracts_by_module[rel], snapshot, debug_dir)
            dependency_units = [
                snapshot / str(dep)
                for dep in fn.get("dependency_files", [])
                if (snapshot / str(dep)).is_file() and str(snapshot / str(dep)) != str(unit)
            ]
            rerun = verifier.verify(
                unit,
                str(fn["name"]),
                [Path(p) for p in inv["include_dirs"]],
                debug_dir / "frama_logs",
                additional_units=dependency_units,
            )
            verification_by_function[fid] = rerun
            verification_by_module.setdefault(rel, {}).setdefault("functions", {})[fid] = rerun
            contracts[index]["verification"] = rerun
            finding["repair"] = {"status": "ok", "changes": repaired.get("repair_changes", []), "preserved_obligation_ids": repaired.get("preserved_obligation_ids", [])}
            stages["agent3"].append({"function_id": fid, "status": "contract-repaired", "frama_status": rerun.get("status")})
            if rerun.get("status") == "proved":
                finding["status"] = "resolved"
                finding["classification"] = "MAYA"
                finding["message"] = "Agent2 repaired the contract and the selected function then proved; no implementation finding remains."
                finding["frama_after_repair"] = rerun
            else:
                second = decision_agent.classify(fn, intents[index], repaired, {"frama": rerun, "finding": finding})
                finding["agent3_after_repair"] = second
                finding["classification"] = {"IMPLEMENTATION_ERROR": "OMG", "CONTRACT_ERROR": "MAYA", "UNRESOLVED": "MAYA"}.get(second.get("classification"), "MAYA")
                finding["frama_after_repair"] = rerun
        except Exception as exc:
            stages["agent3"].append({"function_id": fid, "status": "repair-failed", "error": f"{type(exc).__name__}: {exc}"})
            stages["errors"].append({"stage": "agent2-repair", "function_id": fid, "status": "failed", "error": f"{type(exc).__name__}: {exc}"})
            finding["repair"] = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}

    # The contract inventory may have changed after a successful repair; keep
    # the report and Agent3 input synchronized with the repaired contracts.
    obligations = []
    for contract in contracts:
        obligations.extend(_obligations(contract))

    tester_prompt = agent3.PROMPT
    test_results: List[Dict[str, Any]] = []
    tests: List[Dict[str, Any]] = []
    for fn, intent, contract in zip(inv["functions"], intents, contracts):
        try:
            result = SpecTester(client, out_dir=debug_dir, sut_root=snapshot, max_rounds=int(os.environ.get("CARINA_AGENT3_ROUNDS", "2")), prompt_path=tester_prompt).run(fn, intent, contract, verification_by_function.get(str(fn["function_id"])))
            test_results.append(result)
            tests.extend(result.get("tests", []))
            findings.extend(result.get("findings", []))
            stages["agent3"].append({"function_id": fn["function_id"], "status": result.get("status"), "coverage": result.get("coverage", {})})
            if result.get("status") in {"generation_error", "partial"}:
                stages["errors"].append({"stage": "agent3", "function_id": fn["function_id"], "status": result.get("status"), "errors": result.get("errors", [])})
        except Exception as exc:
            error = {"stage": "agent3", "function_id": fn["function_id"], "status": "failed", "error": f"{type(exc).__name__}: {exc}"}
            stages["agent3"].append(error)
            stages["errors"].append(error)

    unique: Dict[str, Dict[str, Any]] = {}
    for finding in findings:
        unique.setdefault(str(finding.get("id")), finding)
    findings = list(unique.values())
    coverage = _aggregate_coverage(test_results)
    llm_complete = not stages["errors"] and all(x.get("status") == "ok" for x in stages["agent1"] + stages["agent2"])
    meta = _base_metadata(sut, requirements, inv, status="complete" if llm_complete else "failed", llm=True, error_count=len(stages["errors"]))
    meta["llm_complete"] = llm_complete
    meta["frama_command_source"] = verifier.command.source if verifier.command else None
    verification = {"frama_c": {"status": "executed" if verifier.command else "unavailable", "command_source": verifier.command.source if verifier.command else None, "results": verification_by_module}}
    source_rows = _source_rows(inv)
    for row in source_rows:
        row["dependency_files"] = sorted({
            str(path).replace("\\", "/")
            for fn in inv["functions"]
            if str(fn.get("relative_path")) == str(row.get("relative_path"))
            for path in (fn.get("selected_dependency_files", []) or [])
        })
    return PipelineResult(meta, source_rows, intents, contracts, obligations, tests, findings, verification, coverage, stages)


def _intent_text(intent: Mapping[str, Any]) -> str:
    """Expose only the concise implementation intent; evidence stays in .debug."""
    purpose = str(intent.get("intent") or intent.get("purpose") or "").strip()
    return purpose or "No intention was produced."


def _verification_functions(result: PipelineResult) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    modules = result.verification.get("frama_c", {}).get("results", {})
    for module, module_result in modules.items():
        for function_id, verification in (module_result.get("functions", {}) or {}).items():
            rows.append({"module": str(module), "function_id": str(function_id), **dict(verification)})
    return rows


def _copy_public_artifacts(result: PipelineResult, out_dir: Path, verification_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Expose one small set of artifacts while leaving raw files in .debug."""
    units: Dict[str, str] = {}
    logs: Dict[str, str] = {}
    dependencies: Dict[str, str] = {}
    snapshot = out_dir / ".debug" / "sut_snapshot"
    selected_files = sorted({
        str(path).replace("\\", "/")
        for source in result.sources
        for path in (source.get("dependency_files", []) or [])
    })
    # Compatibility for hand-built PipelineResult objects from older callers;
    # production runs use the explicit Round1 paths above.
    legacy_headers = {
        str(header) for intent in result.intents
        for header in ((intent.get("interface", {}) or {}).get("resolved_dependency_headers", []) or [])
    }
    for header in sorted(legacy_headers):
        source = Path(header)
        if source.is_file():
            target = out_dir / "dependencies" / source.name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            dependencies[header] = str(target.relative_to(out_dir))
    for rel in selected_files:
        source = snapshot / rel
        if source.is_file():
            target = out_dir / "dependencies" / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            dependencies[rel] = str(target.relative_to(out_dir))
    if len(verification_rows) == 1:
        unit_target = out_dir / "verification.c"
        log_target = out_dir / "verification.log"
    else:
        unit_target = None
        log_target = None
    for row in verification_rows:
        fid = row["function_id"]
        source = Path(str(row.get("unit", "")))
        if source.is_file():
            module_path = Path(str(row["module"]))
            relative_module = Path(module_path.name if module_path.is_absolute() else module_path)
            target = unit_target or (out_dir / "verification" / relative_module)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            text = target.read_text(encoding="utf-8", errors="replace")
            for source_header, relative_dependency in dependencies.items():
                include_path = os.path.relpath(out_dir / relative_dependency, target.parent).replace(os.sep, "/")
                text = text.replace(f'#include "{source_header}"', f'#include "{include_path}"')
            target.write_text(text, encoding="utf-8")
            units[fid] = str(target.relative_to(out_dir))
        log = Path(str(row.get("log", "")))
        if log.is_file():
            target = log_target or (out_dir / "logs" / (log.name or f"{fid}.log"))
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(log, target)
            logs[fid] = str(target.relative_to(out_dir))
    return {"dependencies": sorted(set(dependencies.values())), "verification_units": units, "logs": logs}


def write_report(result: PipelineResult, out_dir: Path):
    """Write concise user artifacts and retain the complete result under .debug."""
    out_dir.mkdir(parents=True, exist_ok=True)
    debug_dir = out_dir / ".debug"
    debug_dir.mkdir(parents=True, exist_ok=True)
    full_path = debug_dir / "full_result.json"
    full_path.write_text(json.dumps(asdict(result), ensure_ascii=False, indent=2), encoding="utf-8")

    intents = {str(item.get("function_id")): item for item in result.intents}
    contracts = {str(item.get("function_id")): item for item in result.contracts}
    verification_rows = _verification_functions(result)
    public_paths = _copy_public_artifacts(result, out_dir, verification_rows)
    intent_path = out_dir / "intent.md"
    lines = ["# Carina_A intention", ""]
    for fid, intent in intents.items():
        lines.extend([f"## {intent.get('function_name', fid)}", "", _intent_text(intent), ""])
    if not intents:
        lines.append("No Agent1 intention was produced because the required stage did not complete.")
    intent_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")

    functions: List[Dict[str, Any]] = []
    for fid, intent in intents.items():
        contract = contracts.get(fid, {})
        verification = next((row for row in verification_rows if row["function_id"] == fid), {})
        functions.append({
            "function": intent.get("function_name", fid),
            "function_id": fid,
            "intent": _intent_text(intent),
            "contract_status": contract.get("contract_status", "candidate_unverified"),
            "contract_basis": contract.get("basis", "agent1_intent"),
            "dependencies": list(public_paths["dependencies"]),
            "verification": {
                "status": verification.get("status", "not-run"),
                "proved": verification.get("counts", {}).get("proved", 0),
                "total": verification.get("counts", {}).get("total", 0),
                "unknown": verification.get("counts", {}).get("unknown", 0),
                "log": public_paths["logs"].get(fid),
                "unit": public_paths["verification_units"].get(fid),
            },
        })
    summary = {
        "tool": "Carina_A",
        "run_status": result.metadata.get("run_status"),
        "source": result.metadata.get("sut"),
        "requirements_mode": result.metadata.get("requirements_mode", "disabled"),
        "requirements_used": result.metadata.get("requirements_used", False),
        "frama_command_source": result.metadata.get("frama_command_source"),
        "functions": functions,
        "coverage": result.coverage,
        "findings": len(result.findings),
        "artifacts": {"intent": str(intent_path.relative_to(out_dir)), **public_paths, "full_debug": str(full_path.relative_to(out_dir))},
    }
    result_path = out_dir / "result.json"
    result_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return result_path, intent_path
