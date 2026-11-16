"""Run one Carina_A agent with an auditable JSON hand-off.

The normal ``analyze`` command remains the authoritative end-to-end flow.  This
small runner exists for inspecting Agent1, Agent2, and Agent3 separately while
keeping the same inventory, Kimi client, prompts, and implementation-only mode.
"""
from __future__ import annotations

import argparse
import itertools
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

ROOT = Path(__file__).resolve().parents[1]
RUNS_ROOT = ROOT / "Carina_A" / "runs"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from API.LLM import load_api_key
from Carina_A.carina_a.inventory import inventory
from Carina_A.carina_a.llm import KimiClient
from Carina_A.carina_a.testing import SpecTester
from Carina_A.arifact.agent.Agent1_IntenGen.agent import IntentAgent
from Carina_A.arifact.agent.Agent2_SpecGen.agent import SpecAgent
from Carina_A.arifact.agent.Agent3_TestGen.agent import PROMPT as AGENT3_PROMPT
from Carina_A.arifact.agent.Agent0_DepGen.agent import DependencyAgent, build_catalog


def _args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="carina-a-agent")
    sub = parser.add_subparsers(dest="stage", required=True)
    for name in ("dependency1", "dependency2", "agent1_round1", "agent1_round2", "agent1", "agent2", "agent3"):
        stage = sub.add_parser(name, help=f"run {name} only")
        # The normal interface is just ``--input``.  The remaining options
        # stay accepted as hidden compatibility switches for old scripts.
        stage.add_argument("--input", type=Path, default=None, help="C source file (or source directory)")
        stage.add_argument("--sut", type=Path, default=None, help=argparse.SUPPRESS)
        stage.add_argument("--function", default=None, help=argparse.SUPPRESS)
        stage.add_argument("--out", type=Path, default=None, help=argparse.SUPPRESS)
        stage.add_argument("--run", type=Path, default=None, help=argparse.SUPPRESS)
        stage.add_argument("--include-root", dest="include_roots", action="append", default=[], help=argparse.SUPPRESS)
        if name in ("agent2", "agent3"):
            stage.add_argument("--intent", type=Path, default=None, help=argparse.SUPPRESS)
        if name == "agent3":
            stage.add_argument("--contract", type=Path, default=None, help=argparse.SUPPRESS)
            stage.add_argument("--rounds", type=int, default=int(os.environ.get("CARINA_AGENT3_ROUNDS", "1")), help=argparse.SUPPRESS)
    return parser.parse_args()


def _input_path(args: argparse.Namespace) -> Optional[Path]:
    value = args.input or args.sut
    return value.expanduser().resolve() if value is not None else None


def _read_text_for_discovery(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


_SYMBOL_RE = re.compile(r"\b(?:[A-Za-z_]\w*_T|(?:MAX|MIN)_[A-Za-z_]\w*)\b")
_TYPEDEF_RE = re.compile(r"\btypedef\b[^;{}]*\b([A-Za-z_]\w*)\s*;", re.S)
_MACRO_RE = re.compile(r"^\s*#\s*define\s+([A-Za-z_]\w*)\b", re.M)


def _auto_include_roots(sut: Path) -> List[Path]:
    """Find a unique repository header root when the caller omits one.

    Generated C often uses typedefs/macros without an include line.  For a
    one-file example, looking up the symbols in nearby repository headers is
    enough to recover the same include root the old command required.  A root
    is selected only when it covers the greatest number of missing symbols;
    ambiguous ties are left to the explicit compatibility option.
    """
    source_paths = [sut] if sut.is_file() else sorted(sut.rglob("*.c"))
    needed = set()
    include_names = set()
    for path in source_paths:
        text = _read_text_for_discovery(path)
        needed.update(_SYMBOL_RE.findall(text))
        include_names.update(re.findall(r'^\s*#\s*include\s*["<]([^">]+)[">]', text, re.M))
    if not needed and not include_names:
        return []

    try:
        sut.relative_to(ROOT)
        search_root = ROOT
    except ValueError:
        search_root = sut.parent
    candidates: Dict[Path, Set[str]] = {}
    for header in search_root.rglob("*.h"):
        if any(part in {".git", ".debug", "runs", "__pycache__"} for part in header.parts):
            continue
        text = _read_text_for_discovery(header)
        defined = set(_TYPEDEF_RE.findall(text)) | set(_MACRO_RE.findall(text))
        matched = needed & defined
        if header.name in include_names:
            matched.add("__include__")
        if matched:
            candidates.setdefault(header.parent, set()).update(matched)
    if not candidates:
        return []
    max_score = max(len(values - {"__include__"}) for values in candidates.values())
    best = [path for path, values in candidates.items() if len(values - {"__include__"}) == max_score]
    if max_score == 0:
        # An explicitly included header is still a useful unique root.
        best = [path for path, values in candidates.items() if "__include__" in values]
    if len(best) != 1:
        return []
    return best


def _allocate_run() -> Path:
    """Atomically allocate the next ``runN`` directory."""
    RUNS_ROOT.mkdir(parents=True, exist_ok=True)
    for number in itertools.count(1):
        candidate = RUNS_ROOT / f"run{number}"
        try:
            candidate.mkdir()
        except FileExistsError:
            continue
        return candidate


def _state_path(run: Path) -> Path:
    return run / ".debug" / "cli_state.json"


def _agent_dir(run: Path, number: int) -> Path:
    """Return the public result directory for one agent stage."""
    path = run / f"agent{number}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _state_input(run: Path) -> str:
    try:
        value = json.loads(_state_path(run).read_text(encoding="utf-8")).get("input", "")
        return str(Path(value).expanduser().resolve()) if value else ""
    except (OSError, ValueError, TypeError):
        return ""


def _find_run(input_path: Path, required: Optional[str] = None) -> Optional[Path]:
    target = str(input_path.expanduser().resolve())
    matches = []
    if not RUNS_ROOT.is_dir():
        return None
    for run in RUNS_ROOT.iterdir():
        if not run.is_dir() or _state_input(run) != target:
            continue
        if required and not (run / required).is_file():
            continue
        matches.append(run)
    if not matches:
        return None
    return max(matches, key=lambda path: path.stat().st_mtime_ns)


def _resolve_out(args: argparse.Namespace) -> Path:
    input_path = _input_path(args)
    if args.stage != "agent2" and input_path is None:
        raise SystemExit("请提供 --input C 源文件路径。")
    if input_path is not None and not input_path.exists():
        raise SystemExit(f"输入不存在: {input_path}")
    if args.out is not None:
        return args.out.expanduser().resolve()
    if args.run is not None:
        return args.run.expanduser().resolve()
    if args.stage == "dependency1":
        return _allocate_run()
    required = {
        "dependency2": "agent0/dependency_round1.json",
        "agent1_round2": "agent1/agent1_round1.json",
        "agent1": "agent0/dependency_unit.c",
        "agent1_round1": "agent0/dependency_unit.c",
        "agent2": "agent0/dependency_unit.c",
        "agent3": "agent2/agent2_contract.json",
    }.get(args.stage)
    if input_path is not None:
        found = _find_run(input_path, required)
        if found is not None:
            return found
    if args.stage == "agent2" and args.intent is not None:
        intent_parent = args.intent.expanduser().resolve().parent
        return intent_parent.parent if intent_parent.name == "agent1" else intent_parent
    if args.stage in {"agent1", "agent1_round1"}:
        return _allocate_run()
    detail = f" for input {input_path}" if input_path else ""
    raise SystemExit(f"没有找到可继续 {args.stage} 的运行目录{detail}；请先运行前一阶段。")


def _record_cli_state(run: Path, input_path: Path, fn: Mapping[str, Any], stage: str) -> None:
    _write(_state_path(run), {
        "input": str(input_path),
        "function_id": str(fn.get("function_id", "")),
        "function_name": str(fn.get("name", "")),
        "stage": stage,
    })


def _function(args: argparse.Namespace) -> Tuple[Dict[str, Any], Path, Dict[str, Any]]:
    debug = args.out / ".debug"
    snapshot = debug / "sut_snapshot"
    sut = _input_path(args)
    if sut is None:
        raise SystemExit("请提供 --input C 源文件路径。")
    if not sut.exists():
        raise SystemExit(f"输入不存在: {sut}")
    include_roots = list(args.include_roots or []) or _auto_include_roots(sut)
    inv = inventory(sut, snapshot, include_roots=include_roots)
    selector = args.function
    matches = [f for f in inv["functions"] if selector and (str(f["function_id"]) == selector or str(f["name"]) == selector)]
    if selector is None and len(inv["functions"]) == 1:
        matches = list(inv["functions"])
    if len(matches) != 1:
        available = ", ".join(str(f["function_id"]) for f in inv["functions"][:20])
        raise SystemExit(f"输入必须只包含一个目标函数；可用函数: {available}。多函数文件请使用旧兼容参数 --function。")
    return matches[0], snapshot, inv


def _client(out: Path) -> KimiClient:
    load_api_key()
    return KimiClient(
        out_dir=out / ".debug",
        timeout=float(os.environ.get("CARINA_KIMI_TIMEOUT", "120")),
        retries=int(os.environ.get("CARINA_KIMI_RETRIES", "1")),
    )


def _read(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def _load_agent1_round1(path: Path, function_id: str) -> Dict[str, Any]:
    """Load the checkpoint and ensure it belongs to the selected function."""
    if not path.is_file():
        raise SystemExit(f"Agent1 Round2 requires {path}; run Round1 first")
    value = _read(path)
    stored_id = value.get("function_id")
    if stored_id is not None and str(stored_id) != str(function_id):
        raise SystemExit(
            f"Agent1 Round1 checkpoint belongs to {stored_id}, not {function_id}: {path}"
        )
    return value


def _run_agent1_checkpoint(agent: IntentAgent, fn: Dict[str, Any], agent1_dir: Path) -> Tuple[Dict[str, Any], Path]:
    """Run Agent1 with a durable Round1 checkpoint and resumable Round2."""
    round1_path = agent1_dir / "agent1_round1.json"
    if round1_path.is_file():
        round1 = _load_agent1_round1(round1_path, str(fn["function_id"]))
    else:
        round1 = agent.round1(fn)
        _write(round1_path, round1)
    intent_text = str(round1.get("intent", "")).strip()
    if not intent_text:
        raise SystemExit(f"Agent1 Round1 returned no intent; checkpoint: {round1_path}")
    if not (agent1_dir / "intent_round1.md").is_file():
        (agent1_dir / "intent_round1.md").write_text(intent_text + "\n", encoding="utf-8")
    result = agent.round2(fn, round1)
    path = agent1_dir / "agent1_intent.json"
    _write(path, result)
    (agent1_dir / "intent.md").write_text(str(result["intent"]).strip() + "\n", encoding="utf-8")
    return result, path


def _read_dependency_unit(path: Path) -> str:
    """Read a dependency unit and normalize old JSON-string artifacts."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"dependency unit unavailable: {path}: {exc}") from exc
    # Older CLI runs wrote the C source through _write(), leaving a quoted
    # JSON string with literal ``\\n`` escapes. Normalize those runs once.
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError:
        decoded = raw
    if isinstance(decoded, str):
        raw = decoded
    if not raw.strip():
        raise SystemExit(f"dependency unit is empty: {path}")
    return raw


def _compose_agent2_unit(source: str, function_name: str, acsl: str) -> str:
    """Insert Agent2's ACSL before the selected function declaration."""
    name = str(function_name or "").strip()
    if not name:
        raise SystemExit("Agent2 intent JSON has no function_name")
    match = re.search(rf"(?m)^[^\n]*\b{re.escape(name)}\s*\(", source)
    if not match:
        raise SystemExit(f"function declaration not found in dependency unit: {name}")
    annotation = str(acsl).strip()
    if not annotation:
        raise SystemExit("Agent2 returned an empty ACSL string")
    if "/*@" not in annotation:
        annotation = "/*@\n" + annotation + "\n*/"
    return source[:match.start()] + annotation + "\n" + source[match.start():]


def _dependency_inputs(inv: Dict[str, Any], snapshot: Path) -> Tuple[Dict[str, Any], Dict[str, str]]:
    catalog = build_catalog(inv, snapshot)
    contents = {
        str(item["path"]): str(item.get("content", ""))
        for item in catalog.get("files", [])
        if item.get("path")
    }
    return catalog, contents


def main() -> int:
    args = _args()
    args.out = _resolve_out(args)
    args.out.mkdir(parents=True, exist_ok=True)
    if args.stage == "agent2":
        intent_path = args.intent or (_agent_dir(args.out, 1) / "agent1_intent.json")
        if not intent_path.is_file():
            raise SystemExit(f"Agent2 requires Agent1 JSON: {intent_path}")
        client = _client(args.out)
        intent_json = _read(intent_path)
        result = SpecAgent(client).run(intent_json)
        agent2_dir = _agent_dir(args.out, 2)
        path = agent2_dir / "agent2_contract.json"
        _write(path, result)
        unit_path = _agent_dir(args.out, 0) / "dependency_unit.c"
        source = _read_dependency_unit(unit_path)
        composed = _compose_agent2_unit(source, str(intent_json.get("function_name", "")), result["acsl"])
        verification_path = agent2_dir / "agent2_verification.c"
        verification_path.write_text(composed, encoding="utf-8")
        print(json.dumps({"stage": args.stage, "function_id": intent_json.get("function_id", ""), "contract": str(path), "verification_unit": str(verification_path), "status": "ok"}, ensure_ascii=False, indent=2))
        return 0
    fn, snapshot, inv = _function(args)
    input_path = _input_path(args)
    if input_path is not None:
        _record_cli_state(args.out, input_path, fn, args.stage)
    client = _client(args.out)
    fid = str(fn["function_id"])

    if args.stage == "dependency1":
        catalog, _ = _dependency_inputs(inv, snapshot)
        result = DependencyAgent(client).round1(fn, catalog)
        path = _agent_dir(args.out, 0) / "dependency_round1.json"
    elif args.stage == "dependency2":
        catalog, contents = _dependency_inputs(inv, snapshot)
        agent0_dir = _agent_dir(args.out, 0)
        round1_path = agent0_dir / "dependency_round1.json"
        if not round1_path.is_file():
            raise SystemExit(f"Round2 requires {round1_path}; run dependency1 first")
        selection = _read(round1_path)
        result = DependencyAgent(client).round2(fn, selection, contents)
        path = agent0_dir / "dependency_round2.json"
        unit_path = agent0_dir / "dependency_unit.c"
        unit_path.parent.mkdir(parents=True, exist_ok=True)
        unit_path.write_text(str(result["source_with_dependencies"]), encoding="utf-8")
    elif args.stage == "agent1_round1":
        agent1_dir = _agent_dir(args.out, 1)
        dependency_unit = _agent_dir(args.out, 0) / "dependency_unit.c"
        if dependency_unit.is_file():
            fn["source_with_dependencies"] = _read_dependency_unit(dependency_unit)
        result = IntentAgent(client).round1(fn)
        path = agent1_dir / "agent1_round1.json"
        _write(path, result)
        (agent1_dir / "intent_round1.md").write_text(str(result["intent"]).strip() + "\n", encoding="utf-8")
        print(json.dumps({"stage": args.stage, "function_id": fid, "output": str(path), "status": "ok"}, ensure_ascii=False, indent=2))
        return 0
    elif args.stage == "agent1_round2":
        agent1_dir = _agent_dir(args.out, 1)
        round1_path = agent1_dir / "agent1_round1.json"
        round1 = _load_agent1_round1(round1_path, fid)
        dependency_unit = _agent_dir(args.out, 0) / "dependency_unit.c"
        if dependency_unit.is_file():
            fn["source_with_dependencies"] = _read_dependency_unit(dependency_unit)
        result = IntentAgent(client).round2(fn, round1)
        path = agent1_dir / "agent1_intent.json"
        _write(path, result)
        (agent1_dir / "intent.md").write_text(str(result["intent"]).strip() + "\n", encoding="utf-8")
        print(json.dumps({"stage": args.stage, "function_id": fid, "output": str(path), "status": "ok"}, ensure_ascii=False, indent=2))
        return 0
    elif args.stage == "agent1":
        agent1_dir = _agent_dir(args.out, 1)
        dependency_unit = _agent_dir(args.out, 0) / "dependency_unit.c"
        if dependency_unit.is_file():
            fn["source_with_dependencies"] = _read_dependency_unit(dependency_unit)
        result, path = _run_agent1_checkpoint(IntentAgent(client), fn, agent1_dir)
        print(json.dumps({"stage": args.stage, "function_id": fid, "output": str(agent1_dir / "intent.md"), "debug_output": str(path), "status": "ok"}, ensure_ascii=False, indent=2))
        return 0
    else:
        intent_path = args.intent or (_agent_dir(args.out, 1) / "agent1_intent.json")
        contract_path = args.contract or (_agent_dir(args.out, 2) / "agent2_contract.json")
        result = SpecTester(
            client,
            out_dir=args.out / ".debug",
            sut_root=snapshot,
            max_rounds=max(1, args.rounds),
            prompt_path=AGENT3_PROMPT,
        ).run(fn, _read(intent_path), _read(contract_path), None)
        path = _agent_dir(args.out, 3) / "agent3_result.json"

    _write(path, result)
    print(json.dumps({"stage": args.stage, "function_id": fid, "output": str(path), "status": result.get("status", "ok")}, ensure_ascii=False, indent=2))
    return 0 if result.get("status", "ok") not in {"failed", "generation_error"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
