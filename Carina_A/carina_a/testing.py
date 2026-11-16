"""Specification-guided concrete testing for Carina_A Agent 3.

The test runner intentionally uses a *plain* C compiler.  It does not add ASan,
UBSan, or any other sanitising instrumentation: Frama-C remains the optional
static/RTE verifier and this module is the executable specification harness.

A generated harness emits one JSON record for applicability and one for every
oracle that actually ran.  This distinction is important: an input failing a
precondition is useful evidence about feasibility, but it did not execute the
oracle and cannot increase specification coverage.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple


_PROTOCOL_CHECK = "CARINA_CHECK "
_PROTOCOL_APPLICABILITY = "CARINA_APPLICABILITY "
_PROTOCOL_EVENT = "CARINA_EVENT "


class GenerationError(RuntimeError):
    """The Agent3 generator did not produce a trustworthy test set."""

    def __init__(self, message: str, *, provenance: str = "kimi", cause: Optional[BaseException] = None):
        super().__init__(message)
        self.provenance = provenance
        self.cause = cause


@dataclass
class GeneratedTest:
    id: str
    class_name: str
    input_description: str = ""
    setup: str = ""
    call: str = ""
    precondition: str = "1"
    oracles: List[Dict[str, Any]] = field(default_factory=list)
    assumptions: List[str] = field(default_factory=list)
    target_obligations: List[str] = field(default_factory=list)
    source: str = "kimi"


@dataclass
class RunRecord:
    test_id: str
    obligation_id: str
    applicable: bool
    executed: bool
    passed: Optional[bool]
    message: str = ""


@dataclass
class HarnessRun:
    status: str
    tests: List[Dict[str, Any]]
    records: List[Dict[str, Any]]
    stdout: str
    stderr: str
    returncode: Optional[int]
    command: List[str]
    harness: str
    workdir: str
    error: Optional[str] = None
    compile_command: List[str] = field(default_factory=list)
    run_commands: List[List[str]] = field(default_factory=list)


def _as_dict(value: Any) -> Dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if hasattr(value, "__dataclass_fields__"):
        return asdict(value)
    return {k: getattr(value, k) for k in dir(value) if not k.startswith("_") and not callable(getattr(value, k))}


def _context_dict(context: Any) -> Dict[str, Any]:
    c = _as_dict(context)
    if "function_id" not in c:
        c["function_id"] = c.get("id") or c.get("name") or "function"
    if "name" not in c:
        c["name"] = c.get("function") or c["function_id"]
    return c


def _contract_dict(contract: Any) -> Dict[str, Any]:
    c = _as_dict(contract)
    # Older pipeline Contract uses frame_conditions under frame_conditions only
    # after serialization; preserve both spellings used by Agent2.
    if "frame_conditions" not in c:
        c["frame_conditions"] = c.get("frame", c.get("assigns", [])) or []
    c.setdefault("preconditions", [])
    c.setdefault("postconditions", [])
    c.setdefault("behaviors", [])
    c.setdefault("obligation_map", [])
    c.setdefault("oracle_hints", [])
    if isinstance(c.get("behaviors"), Mapping):
        c["behaviors"] = [c["behaviors"]]
    if isinstance(c.get("oracle_hints"), Mapping):
        c["oracle_hints"] = [c["oracle_hints"]]
    if isinstance(c.get("obligation_map"), Mapping):
        c["obligation_map"] = [c["obligation_map"]]
    return c


def _obligations(contract: Mapping[str, Any], verification: Any = None) -> List[Dict[str, Any]]:
    """Build a stable inventory; no test is allowed to invent an obligation ID."""
    c = contract
    out: List[Dict[str, Any]] = []
    mapped = c.get("obligation_map") or []
    for i, item in enumerate(mapped):
        d = _as_dict(item)
        oid = str(d.get("id") or d.get("obligation_id") or f"obligation:{i + 1}")
        out.append({"id": oid, "kind": d.get("kind", "postcondition"),
                    "predicate": d.get("predicate", d.get("statement", "")),
                    "behavior": d.get("behavior"), "evidence": d.get("evidence", []),
                    "observation_ids": d.get("observation_ids", []),
                    "status": "unknown", "executed": 0, "passed": 0, "failed": 0,
                    "skipped": 0})
    # Agent2's obligation_map is the stable contract inventory.  Its IDs are
    # the identifiers Agent3 must use.  Do not append a second inventory from
    # postconditions/behaviors when the model already supplied that map; doing
    # so creates unreferenced duplicate IDs and makes a valid test response
    # look invalid.
    if mapped:
        return out
    existing = {x["id"] for x in out}

    def add(kind: str, predicate: Any, suffix: str, behavior: str = "") -> None:
        text = str(predicate)
        oid = f"{c.get('function') or c.get('function_id') or 'function'}:{suffix}"
        if oid in existing:
            return
        existing.add(oid)
        out.append({"id": oid, "kind": kind, "predicate": text,
                    "behavior": behavior or None, "evidence": [], "status": "unknown",
                    "executed": 0, "passed": 0, "failed": 0, "skipped": 0})

    def items(value: Any) -> List[Any]:
        if value is None:
            return []
        if isinstance(value, str):
            return [value]
        return list(value)

    # The simplified Agent2 wire format contains only ``acsl``.  Build the
    # local test inventory from its clauses so Agent3 can still target the
    # same predicates after the contract is inserted into the verification
    # unit.  This is bookkeeping performed locally; no inferred fields are
    # sent back to Agent2.
    acsl = str(c.get("acsl", ""))
    if acsl.strip():
        clauses = re.findall(r"\b(requires|ensures|assigns)\b\s+([^;]+);", acsl, flags=re.S)
        for index, (kind, predicate) in enumerate(clauses, 1):
            label = {"requires": "precondition", "ensures": "postcondition", "assigns": "frame"}[kind]
            add(label, predicate.strip(), f"{label}:{index}")
        if out:
            return out

    for i, p in enumerate(items(c.get("postconditions"))):
        add("postcondition", p, f"post:{i + 1}")
    for i, p in enumerate(items(c.get("frame_conditions"))):
        add("frame", p, f"frame:{i + 1}")
    for i, p in enumerate(items(c.get("preconditions"))):
        add("precondition", p, f"pre:{i + 1}")
    for b in c.get("behaviors") or []:
        b = _as_dict(b)
        name = str(b.get("name") or f"behavior-{len(out) + 1}")
        ensures = b.get("ensures", [])
        if isinstance(ensures, str):
            ensures = [ensures]
        # A behavior is a measurable applicability obligation even if it has no
        # executable postcondition hint.
        add("behavior", name, f"behavior:{name}", name)
        for j, p in enumerate(items(ensures)):
            add("postcondition", p, f"behavior:{name}:post:{j + 1}", name)
        for j, p in enumerate(items(b.get("assigns"))):
            add("frame", p, f"behavior:{name}:frame:{j + 1}", name)
    # Frama-C goal names may be useful targets, but are not claimed covered by
    # concrete testing unless an oracle references them.
    if isinstance(verification, Mapping):
        for g in verification.get("obligations", []) or []:
            d = _as_dict(g)
            oid = str(d.get("id") or d.get("name") or "")
            if oid and oid not in existing:
                add(str(d.get("kind", "verification")), d.get("predicate", oid), oid)
    return out


def _safe_id(value: str) -> str:
    # The value is used in both artifact paths and C identifiers.  Hyphens are
    # therefore normalized too; allowing them would produce invalid harness C
    # for an otherwise valid model-generated test ID.
    return re.sub(r"[^A-Za-z0-9_]+", "_", str(value)).strip("_")[:100] or "function"


def _c_string(value: Any) -> str:
    """A C string literal (used as a printf %s argument)."""
    return json.dumps(str(value), ensure_ascii=False).replace("\\u2028", "\\u2028").replace("\\u2029", "\\u2029")


def _c_format_literal(value: Any) -> str:
    """A JSON string literal embedded inside a C printf format string."""
    return _c_string(value).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")


def _normalise_oracle(raw: Any) -> Dict[str, Any]:
    d = _as_dict(raw)
    oid = d.get("obligation_id") or d.get("id") or d.get("target")
    expr = d.get("expression", d.get("c_expression", d.get("oracle", d.get("check", d.get("expected", "")))))
    if isinstance(expr, Mapping):
        expr = expr.get("expression", expr.get("c_expression", expr.get("check", "")))
    # The model occasionally gives an ACSL expression.  It must be explicitly
    # marked non-executable instead of silently becoming a passing oracle.
    applicability = d.get("applicability", d.get("precondition", "1"))
    if isinstance(applicability, (list, tuple)):
        applicability = " && ".join(f"({x})" for x in applicability)
    return {"obligation_id": str(oid or ""), "expression": str(expr or ""),
            "applicability": str(applicability),
            "message": str(d.get("message", "")),
            "executable": bool(d.get("executable", True))}


def _normalise_test(raw: Any, index: int, source: str = "kimi") -> GeneratedTest:
    d = _as_dict(raw)
    tid = str(d.get("id") or d.get("test_id") or f"agent3-test-{index + 1}")
    oracles = d.get("oracles", d.get("checks", []))
    if isinstance(oracles, str):
        try:
            oracles = json.loads(oracles)
        except (TypeError, ValueError):
            oracles = [{"expression": oracles}]
    if isinstance(oracles, Mapping):
        oracles = [oracles]
    # A single oracle is accepted for concise Kimi responses.
    if not oracles and (d.get("obligation_id") or d.get("oracle") or d.get("c_expression")):
        oracles = [d]
    targets = d.get("target_obligations", d.get("obligations", [])) or []
    assumptions = d.get("assumptions", []) or []
    if isinstance(targets, str):
        targets = [targets]
    if isinstance(assumptions, str):
        assumptions = [assumptions]
    precondition = d.get("precondition", d.get("applicability", "1"))
    if isinstance(precondition, (list, tuple)):
        precondition = " && ".join(f"({x})" for x in precondition)
    return GeneratedTest(
        id=tid,
        class_name=str(d.get("class_name", d.get("equivalence_class", d.get("class", "generated")))),
        input_description=str(d.get("input_description", d.get("description", ""))),
        setup=str(d.get("setup", d.get("initial_state", ""))),
        call=str(d.get("call", d.get("invoke", ""))),
        precondition=str(precondition),
        oracles=[_normalise_oracle(x) for x in oracles],
        assumptions=[str(x) for x in assumptions],
        target_obligations=[str(x) for x in targets],
        source=source,
    )


def _signature_params(context: Mapping[str, Any]) -> Tuple[str, List[Tuple[str, str]]]:
    sig = str(context.get("signature", ""))
    name = str(context.get("name", context.get("function_id", "function")))
    if not sig:
        sig = str(context.get("source", ""))[:500]
    m = re.search(r"\b([A-Za-z_]\w*)\s*\(([^()]*)\)", sig, re.S)
    if m:
        name = m.group(1)
        args = m.group(2).strip()
    else:
        args = ""
    if not args or args == "void":
        return name, []
    out = []
    for pos, part in enumerate(args.split(",")):
        part = part.strip()
        # Retain declarations for generated-call validation; array declarators
        # are treated as pointer-like when parsing parameter names.
        nm = re.search(r"([A-Za-z_]\w*)\s*(?:\[[^]]*\])?\s*$", part)
        pname = nm.group(1) if nm else f"arg{pos}"
        out.append((part, pname))
    return name, out


def _validate_response(response: Any, obligation_ids: Iterable[str], function_name: str = "") -> Dict[str, Any]:
    if not isinstance(response, Mapping):
        raise ValueError("Agent3 response must be a JSON object")
    tests = response.get("tests", response.get("test_cases", response.get("generated_tests", [])))
    if not isinstance(tests, list):
        raise ValueError("Agent3 response tests must be a list")
    if not tests:
        raise ValueError("Agent3 response contains no generated tests")
    allowed = set(obligation_ids)
    normalised = []
    for i, item in enumerate(tests):
        t = _normalise_test(item, i)
        call_code = re.sub(r"/\*.*?\*/|//[^\n]*", "", t.call, flags=re.S).strip()
        if not call_code or not re.search(r"\b[A-Za-z_]\w*\s*\(", call_code):
            raise ValueError(f"test {t.id!r} has no executable call")
        if function_name and not re.search(r"\b" + re.escape(function_name) + r"\s*\(", call_code):
            raise ValueError(f"test {t.id!r} call does not invoke target function {function_name!r}")
        generated_code = "\n".join((t.setup, t.call))
        if re.search(r"\b(?:system|popen|fork|exec(?:l|le|lp|v|ve|vp)?|asm)\s*\(", generated_code) or "#include" in generated_code:
            raise ValueError(f"test {t.id!r} contains a process, shell, or preprocessor operation")
        if not t.oracles:
            raise ValueError(f"test {t.id!r} has no executable oracle")
        for o in t.oracles:
            if not o["obligation_id"] or o["obligation_id"] not in allowed:
                raise ValueError(f"oracle references unknown obligation {o['obligation_id']!r}")
            expression = re.sub(r"[\s()]+", "", str(o.get("expression", ""))).lower()
            if not expression or expression in {"1", "0", "true", "false", "!0"}:
                raise ValueError(f"oracle for test {t.id!r} has no non-tautological executable expression")
            if "\\" in str(o.get("expression", "")):
                raise ValueError(f"oracle for test {t.id!r} contains ACSL rather than executable C")
            if not o.get("executable", True):
                raise ValueError(f"oracle for test {t.id!r} is marked non-executable")
        normalised.append(asdict(t))
    return {**dict(response), "tests": normalised}


class SpecTester:
    """Generate, compile, and execute executable specification harnesses."""

    def __init__(self, client: Any = None, out_dir: Optional[Path] = None,
                 sut_root: Optional[Path] = None, compiler: Optional[str] = None,
                 max_rounds: int = 2, timeout: int = 30, prompt_path: Optional[Path] = None) -> None:
        self.client = client
        self.out_dir = Path(out_dir or Path.cwd() / "carina_agent3").resolve()
        self.sut_root = Path(sut_root).resolve() if sut_root else None
        self.compiler = compiler or os.environ.get("CARINA_CC") or shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
        self.max_rounds = max(1, int(max_rounds))
        self.timeout = max(1, int(timeout))
        self.prompt_path = Path(prompt_path) if prompt_path else None

    def _ask(self, context: Mapping[str, Any], intent: Any, contract: Mapping[str, Any], obligations: Sequence[Mapping[str, Any]], feedback: Mapping[str, Any]) -> Tuple[List[GeneratedTest], Dict[str, Any]]:
        if self.client is None:
            raise GenerationError("Kimi client unavailable; Agent3 generation was not attempted", provenance="kimi-unavailable")
        allowed_ids = [str(o["id"]) for o in obligations]
        if not allowed_ids:
            raise GenerationError("Agent3 has no contract obligations to target; test generation was not attempted", provenance="contract-empty")
        payload = {"function": context, "intent": _as_dict(intent), "contract": contract,
                   "obligations": list(obligations), "feedback": dict(feedback),
                   "allowed_obligation_ids": allowed_ids}
        if self.prompt_path:
            try:
                system = self.prompt_path.read_text(encoding="utf-8")
            except OSError as exc:
                raise GenerationError(f"Agent3 prompt unavailable: {exc}", provenance="prompt", cause=exc) from exc
        else:
            default_prompt = Path(__file__).resolve().parents[1] / "arifact" / "agent" / "Agent3_TestGen" / "prompt" / "system.txt"
            try:
                system = default_prompt.read_text(encoding="utf-8")
            except OSError as exc:
                raise GenerationError(f"Agent3 prompt unavailable: {exc}", provenance="prompt", cause=exc) from exc
        fid = str(context.get("function_id") or context.get("name"))
        target_name, _ = _signature_params(context)
        schema_path = Path(__file__).resolve().parents[1] / "arifact" / "agent" / "Agent3_TestGen" / "prompt" / "schema.json"
        try:
            schema = json.loads(schema_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise GenerationError(f"Agent3 schema unavailable: {exc}", provenance="prompt", cause=exc) from exc
        # The permitted obligation identifiers are a run-time property of the
        # contract.  Add the exact enum to the resource schema before sending it
        # to Kimi; the local validator below remains authoritative as well.
        try:
            oracle_schema = schema["properties"]["tests"]["items"]["properties"]["oracles"]["items"]["properties"]["obligation_id"]
            oracle_schema["enum"] = allowed_ids
        except (KeyError, TypeError) as exc:
            raise GenerationError(f"Agent3 schema has no oracle obligation_id field: {exc}", provenance="prompt", cause=exc) from exc
        try:
            if hasattr(self.client, "complete_json"):
                try:
                    answer = self.client.complete_json("Agent3", fid, system, payload,
                                                      validator=lambda x: _validate_response(x, allowed_ids, target_name), schema=schema)
                except TypeError:
                    # Compatibility with small test doubles predating the
                    # schema argument.  The strict local validator still runs.
                    answer = self.client.complete_json("Agent3", fid, system, payload,
                                                      validator=lambda x: _validate_response(x, allowed_ids, target_name))
            elif hasattr(self.client, "complete"):
                answer = self.client.complete("Agent3", system, payload)
            else:
                raise TypeError("client lacks complete_json/complete")
            if isinstance(answer, str):
                answer = json.loads(answer)
            checked = _validate_response(answer, allowed_ids, target_name)
            return [_normalise_test(x, i, "kimi") for i, x in enumerate(checked["tests"])], checked
        except GenerationError:
            raise
        except Exception as exc:
            raise GenerationError(f"Agent3 Kimi generation failed: {type(exc).__name__}: {exc}", provenance="kimi", cause=exc) from exc

    def _source_text(self, context: Mapping[str, Any]) -> str:
        # Prefer a complete copied translation unit. It preserves file-scope
        # globals and makes static callees reachable in the same C unit.
        for path in (context.get("snapshot_path"), context.get("path")):
            if not path:
                continue
            try:
                from .inventory import read_source
                return read_source(Path(path))
            except OSError:
                continue
        return str(context.get("source_text") or context.get("source") or context.get("function_source") or "")

    def _harness(self, context: Mapping[str, Any], tests: Sequence[GeneratedTest], support_code: str = "") -> str:
        c = context
        source = self._source_text(c)
        full_tu = any(Path(str(p)).is_file() for p in (c.get("snapshot_path"), c.get("path")) if p)
        declarations = "" if full_tu else str(c.get("interface_declarations") or c.get("include_declarations") or "")
        includes = c.get("includes") or []
        include_text = "\n".join(str(x) for x in includes) if isinstance(includes, list) else str(includes)
        # Renaming a source main keeps a complete translation unit linkable while
        # ensuring the generated runner owns main. Static functions remain callable
        # because source and harness are deliberately one translation unit.
        chunks = ["/* Carina_A Agent3 plain compiler harness; no sanitizer flags. */",
                  "#include <stdio.h>", "#include <stdint.h>", "#include <stdbool.h>", "#include <stddef.h>", "#include <stdlib.h>",
                  include_text, declarations, "#define main carina_original_main", source, "#undef main", support_code]
        chunks.append("static int carina_failures = 0;")
        chunks.append("static void carina_event(const char *kind, const char *tid, int value) { printf(\"CARINA_EVENT {\\\"kind\\\":\\\"%s\\\",\\\"test_id\\\":\\\"%s\\\",\\\"value\\\":%d}\\n\", kind, tid, value); fflush(stdout); }")
        for test_index, test in enumerate(tests):
            fn_name = f"carina_test_{_safe_id(test.id)}_{test_index}"
            fn = f"static void {fn_name}(void) {{"
            chunks.append(fn)
            chunks.append(f"  carina_event(\"start\", {_c_string(test.id)}, 1);")
            if test.setup.strip():
                chunks.append("  /* model setup */\n  " + test.setup.replace("\n", "\n  "))
            app = test.precondition.strip() or "1"
            chunks.append(f"  int carina_applicable = !!({app});")
            chunks.append(f"  printf(\"{_PROTOCOL_APPLICABILITY}{{\\\"test_id\\\":{_c_format_literal(test.id)},\\\"applicable\\\":%d}}\\n\", carina_applicable);")
            chunks.append("  fflush(stdout);")
            chunks.append("  if (carina_applicable) {")
            # Snapshot every oracle's applicability before the target call,
            # but only after the test-level precondition is known to hold.  An
            # inapplicable test must not evaluate an invalid pointer expression
            # from an oracle applicability clause.
            for oracle_index, oracle in enumerate(test.oracles):
                oid = oracle.get("obligation_id", "")
                oracle_app = str(oracle.get("applicability", "1") or "1")
                oracle_var = f"{_safe_id(oid)}_{oracle_index}"
                chunks.append(f"    int carina_oracle_app_{oracle_var} = !!({oracle_app});")
            if test.call.strip():
                chunks.append("    " + test.call.replace("\n", "\n    "))
            else:
                chunks.append("    /* no call was generated: applicability is recorded but no oracle can run */")
            for oracle_index, oracle in enumerate(test.oracles):
                oid = oracle.get("obligation_id", "")
                expr = oracle.get("expression", "")
                oracle_var = f"{_safe_id(oid)}_{oracle_index}"
                chunks.append(f"    if (!carina_oracle_app_{oracle_var}) printf(\"{_PROTOCOL_CHECK}{{\\\"test_id\\\":{_c_format_literal(test.id)},\\\"obligation_id\\\":{_c_format_literal(oid)},\\\"applicable\\\":0,\\\"executed\\\":0,\\\"passed\\\":0}}\\n\");")
                chunks.append("    fflush(stdout);")
                chunks.append(f"    if (carina_oracle_app_{oracle_var}) {{")
                if not oracle.get("executable", True):
                    chunks.append(f"    printf(\"{_PROTOCOL_CHECK}{{\\\"test_id\\\":{_c_format_literal(test.id)},\\\"obligation_id\\\":{_c_format_literal(oid)},\\\"applicable\\\":1,\\\"executed\\\":0,\\\"passed\\\":0,\\\"message\\\":\\\"non-executable oracle\\\"}}\\n\");")
                    chunks.append("    fflush(stdout);")
                    chunks.append("    }")
                    continue
                # Do not evaluate an oracle outside this branch.  A failure is
                # accumulated so subprocess status is useful to CI, while all
                # records remain available for later feedback rounds.
                chunks.append(f"    int carina_ok_{oracle_var} = !!({expr});")
                message = _c_format_literal(oracle.get("message", ""))
                chunks.append(f"    printf(\"{_PROTOCOL_CHECK}{{\\\"test_id\\\":{_c_format_literal(test.id)},\\\"obligation_id\\\":{_c_format_literal(oid)},\\\"applicable\\\":1,\\\"executed\\\":1,\\\"passed\\\":%d,\\\"message\\\":{message}}}\\n\", carina_ok_{oracle_var});")
                chunks.append("    fflush(stdout);")
                chunks.append(f"    if (!carina_ok_{oracle_var}) carina_failures++;")
                chunks.append("    }")
            # Preserve a record for every oracle skipped by the test-level
            # precondition.  These are deliberately never counted as executed.
            chunks.append("  } else {")
            for oracle in test.oracles:
                oid = oracle.get("obligation_id", "")
                chunks.append(f"    printf(\"{_PROTOCOL_CHECK}{{\\\"test_id\\\":{_c_format_literal(test.id)},\\\"obligation_id\\\":{_c_format_literal(oid)},\\\"applicable\\\":0,\\\"executed\\\":0,\\\"passed\\\":0}}\\n\");")
                chunks.append("    fflush(stdout);")
            chunks.append("  }")
            chunks.append("}")
        chunks.append("int main(int argc, char **argv) {")
        chunks.append("  if (argc != 2) return 2;")
        chunks.append("  int selected = atoi(argv[1]);")
        chunks.append("  switch (selected) {")
        for test_index, t in enumerate(tests):
            chunks.append(f"    case {test_index}: carina_test_{_safe_id(t.id)}_{test_index}(); break;")
        chunks.append("    default: return 2;")
        chunks.append("  }")
        chunks.append("  fflush(stdout);")
        chunks.append("  return carina_failures ? 1 : 0;")
        chunks.append("}")
        return "\n".join(chunks) + "\n"

    def _execute(self, context: Mapping[str, Any], tests: Sequence[GeneratedTest], function_id: str, support_code: str = "", round_no: int = 1) -> HarnessRun:
        # Each feedback round owns a separate directory.  Generated artifacts
        # are evidence and must never be overwritten by a later attempt.
        run_dir = self.out_dir / "agent3" / _safe_id(function_id) / f"round-{round_no:02d}"
        retry = 0
        while run_dir.exists():
            retry += 1
            run_dir = self.out_dir / "agent3" / _safe_id(function_id) / f"round-{round_no:02d}-retry-{retry:02d}"
        run_dir.mkdir(parents=True, exist_ok=True)
        harness_text = self._harness(context, tests, support_code)
        harness = run_dir / "harness.c"
        harness.write_text(harness_text, encoding="utf-8")
        if not self.compiler:
            return HarnessRun("compiler_unavailable", [asdict(t) for t in tests], [], "", "", None, [], str(harness), str(run_dir), "no plain C compiler found")
        exe = run_dir / "harness.exe"
        # Keep argv explicit and inspectable: no shell, no sanitizer flags.
        compiler_argv = shlex.split(self.compiler) if isinstance(self.compiler, str) else list(self.compiler)
        cmd = compiler_argv + ["-std=c99", "-O0", "-g", "-ffunction-sections", "-fdata-sections", str(harness), "-Wl,--gc-sections", "-lm", "-o", str(exe)]
        include_dirs = list(context.get("include_dirs", []) or [])
        source_path = context.get("path")
        if source_path:
            include_dirs.insert(0, str(Path(source_path).resolve().parent))
        if self.sut_root:
            include_dirs.append(str(self.sut_root))
            include_dirs.extend(str(p.parent) for p in self.sut_root.rglob("*.h"))
        # Stable de-duplication keeps the recorded command readable.
        seen_dirs = set()
        for d in include_dirs:
            if str(d) in seen_dirs:
                continue
            seen_dirs.add(str(d))
            cmd.extend(["-I", str(d)])
        try:
            comp = subprocess.run(cmd, cwd=str(run_dir), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, errors="replace", timeout=self.timeout, shell=False)
        except Exception as exc:
            return HarnessRun("compile_error", [asdict(t) for t in tests], [], "", str(exc), None, cmd, str(harness), str(run_dir), str(exc), cmd)
        (run_dir / "compile.log").write_text(comp.stdout, encoding="utf-8", errors="replace")
        if comp.returncode != 0:
            return HarnessRun("compile_error", [asdict(t) for t in tests], [], "", comp.stdout, comp.returncode, cmd, str(harness), str(run_dir), "compiler returned non-zero", cmd)
        records: List[Dict[str, Any]] = []
        stdout_parts: List[str] = []
        stderr_parts: List[str] = []
        errors: List[str] = []
        statuses: List[str] = []
        returncodes: List[int] = []
        run_commands: List[List[str]] = []
        # Run exactly one generated test per process.  A crash, timeout, or
        # global mutation in one case cannot hide or contaminate another case.
        for test_index, test in enumerate(tests):
            run_cmd = [str(exe), str(test_index)]
            run_commands.append(run_cmd)
            try:
                proc = subprocess.run(run_cmd, cwd=str(run_dir), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      text=True, errors="replace", timeout=self.timeout, shell=False)
                test_stdout, test_stderr = proc.stdout, proc.stderr
                stdout_parts.append(test_stdout); stderr_parts.append(test_stderr)
                returncodes.append(proc.returncode)
                for line in str(test_stdout).splitlines():
                    if line.startswith(_PROTOCOL_CHECK) or line.startswith(_PROTOCOL_APPLICABILITY) or line.startswith(_PROTOCOL_EVENT):
                        try:
                            records.append(json.loads(line.split(" ", 1)[1]))
                        except (ValueError, IndexError):
                            records.append({"malformed_record": line, "test_id": test.id})
                oracle_failed = any(r.get("test_id") == test.id and r.get("executed") and not bool(r.get("passed")) for r in records)
                if proc.returncode < 0:
                    statuses.append("runtime_error")
                    errors.append(f"{test.id}: terminated by signal {-proc.returncode} ({signal.Signals(-proc.returncode).name})")
                elif proc.returncode != 0 and oracle_failed:
                    statuses.append("oracle_failure_or_runtime_error")
                elif proc.returncode != 0:
                    statuses.append("runtime_error")
                    errors.append(f"{test.id}: process returned non-zero without an oracle failure")
                else:
                    statuses.append("passed")
            except subprocess.TimeoutExpired as exc:
                test_stdout = exc.stdout or ""; test_stderr = exc.stderr or ""
                if isinstance(test_stdout, bytes):
                    test_stdout = test_stdout.decode("utf-8", errors="replace")
                if isinstance(test_stderr, bytes):
                    test_stderr = test_stderr.decode("utf-8", errors="replace")
                stdout_parts.append(str(test_stdout)); stderr_parts.append(str(test_stderr))
                statuses.append("timeout")
                errors.append(f"{test.id}: timeout after {self.timeout}s")
                # Preserve any flushed protocol records before the timeout.
                for line in str(test_stdout).splitlines():
                    if line.startswith(_PROTOCOL_CHECK) or line.startswith(_PROTOCOL_APPLICABILITY) or line.startswith(_PROTOCOL_EVENT):
                        try:
                            records.append(json.loads(line.split(" ", 1)[1]))
                        except (ValueError, IndexError):
                            records.append({"malformed_record": line, "test_id": test.id})
        stdout = "".join(stdout_parts)
        stderr = "".join(stderr_parts)
        (run_dir / "stdout.log").write_text(stdout, encoding="utf-8", errors="replace")
        (run_dir / "stderr.log").write_text(stderr, encoding="utf-8", errors="replace")
        if not statuses:
            status, error = "no_tests", "no generated tests were executable"
        elif any(s == "timeout" for s in statuses):
            status, error = "timeout", "; ".join(errors)
        elif any(s == "runtime_error" for s in statuses):
            status, error = "runtime_error", "; ".join(errors)
        elif any(s == "oracle_failure_or_runtime_error" for s in statuses):
            status, error = "oracle_failure_or_runtime_error", None
        else:
            status, error = "passed", None
        return HarnessRun(status, [asdict(t) for t in tests], records, stdout, stderr,
                          next((rc for rc in returncodes if rc), 0) if returncodes else None,
                          run_commands[-1] if run_commands else [], str(harness), str(run_dir), error, cmd,
                          run_commands)

    def _coverage(self, obligations: List[Dict[str, Any]], records: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        # Coverage is a pure aggregation over the supplied record set.  Reset
        # counters so feedback rounds cannot double-count earlier executions.
        for o in obligations:
            o.update({"status": "unknown", "executed": 0, "passed": 0,
                      "failed": 0, "skipped": 0})
        by_id = {str(o["id"]): o for o in obligations}
        applicable_tests: Dict[str, bool] = {}
        for r in records:
            if "obligation_id" not in r:
                if "test_id" in r:
                    applicable_tests[str(r["test_id"])] = bool(r.get("applicable"))
                continue
            oid = str(r.get("obligation_id")); o = by_id.get(oid)
            if not o:
                continue
            if not bool(r.get("applicable", False)):
                o["skipped"] += 1
                continue
            if not bool(r.get("executed", True)):
                o["status"] = "unknown"
                continue
            o["executed"] += 1
            if bool(r.get("passed", False)):
                o["passed"] += 1
            else:
                o["failed"] += 1
            o["status"] = "covered" if o["failed"] == 0 else "violated"
        # Feasibility is reported separately from specification coverage.  The
        # denominator for the headline percentage is the complete planned
        # inventory; executed obligations must never redefine the denominator.
        feasible = [o for o in obligations if o["executed"] > 0]
        unknown = [o for o in obligations if o["executed"] == 0]
        for o in feasible:
            o["feasibility"] = "feasible"
        for o in unknown:
            o["feasibility"] = "unknown"
        checked = [o for o in feasible if o["passed"] > 0 or o["failed"] > 0]
        pct = round(100.0 * len(checked) / len(obligations), 1) if obligations else 0.0
        return {"planned_obligations": len(obligations), "total_obligations": len(obligations),
                "feasible_obligations": len(feasible),
                "unknown_obligations": len(unknown), "executed_oracles": sum(o["executed"] for o in obligations),
                "passed_oracles": sum(o["passed"] for o in obligations),
                "failed_oracles": sum(o["failed"] for o in obligations),
                "covered_feasible": len(checked), "covered_or_violated": len(checked),
                "coverage_percentage": pct, "percentage": pct,
                "coverage_over_planned_percentage": pct,
                "definition": "only an executed oracle under applicable preconditions counts; skipped/unknown obligations are not covered",
                "obligations": obligations}

    def run(self, context: Any, intent: Any, contract: Any, verification: Any = None) -> Dict[str, Any]:
        c = _context_dict(context); contract_d = _contract_dict(contract)
        fid = str(c.get("function_id") or c.get("name") or "function")
        obligations = _obligations(contract_d, verification)
        all_tests: List[GeneratedTest] = []
        responses: List[Dict[str, Any]] = []
        feedback: Dict[str, Any] = {"uncovered": [o["id"] for o in obligations], "failures": []}
        support = ""
        execution: Optional[HarnessRun] = None
        all_records: List[Dict[str, Any]] = []
        generation_errors: List[Dict[str, Any]] = []
        overall_status = "pending"
        cov: Dict[str, Any] = self._coverage(obligations, [])
        for round_no in range(self.max_rounds):
            try:
                generated, response = self._ask(c, intent, contract_d, obligations, feedback)
            except GenerationError as exc:
                error = {"stage": "Agent3", "round": round_no + 1,
                         "provenance": exc.provenance, "error": str(exc)}
                generation_errors.append(error)
                responses.append({"round": round_no + 1, "status": "generation_error", **error})
                if all_tests and execution is not None:
                    # Preserve a real earlier execution.  It is partial because
                    # the requested feedback round never produced new tests.
                    overall_status = "partial"
                else:
                    overall_status = "generation_error"
                    execution = HarnessRun("generation_error", [], [], "", "", None, [], "", "", str(exc))
                    cov = self._coverage(obligations, [])
                    cov["coverage_percentage"] = None
                    cov["percentage"] = None
                    cov["measured_percentage"] = None
                break
            responses.append({"round": round_no + 1, **response})
            if response.get("support_code") or response.get("mocks"):
                support = str(response.get("support_code") or response.get("mocks"))
            seen = {t.id for t in all_tests}
            new_tests = [t for t in generated if t.id not in seen]
            all_tests.extend(new_tests)
            if not new_tests:
                generation_errors.append({"stage": "Agent3", "round": round_no + 1,
                                          "provenance": "kimi", "error": "Kimi returned no new test IDs for this feedback round"})
                overall_status = "partial" if all_records else "generation_error"
                break
            # _validate_response guarantees a non-empty call and oracle for
            # every generated test, so an empty set is never silently executed.
            execution = self._execute(c, new_tests, fid, support, round_no + 1)
            all_records.extend(execution.records)
            records = all_records
            cov = self._coverage(obligations, records)
            feedback = {"uncovered": [o["id"] for o in obligations if o["executed"] == 0],
                        "failures": [r for r in records if r.get("executed") and not r.get("passed", False)],
                        "status": execution.status}
            overall_status = execution.status
            if not feedback["uncovered"] or round_no + 1 >= self.max_rounds:
                break
        if execution is None:
            overall_status = "generation_error"
            execution = HarnessRun("generation_error", [], [], "", "", None, [], "", "", "no generated tests")
            cov["coverage_percentage"] = None
            cov["percentage"] = None
            cov["measured_percentage"] = None
        elif overall_status == "partial":
            measured = cov.get("percentage")
            cov["measured_percentage"] = measured
            cov["coverage_percentage"] = None
            cov["percentage"] = None
        # Dynamic findings are based only on observed records/process outcome,
        # never on static assumptions or a skipped precondition.
        findings: List[Dict[str, Any]] = []
        for r in execution.records:
            if r.get("executed") and not bool(r.get("passed")):
                findings.append({"id": f"DYN-{_safe_id(fid)}-{_safe_id(r.get('obligation_id', 'oracle'))}", "kind": "oracle_failure", "severity": "high", "confidence": "low", "classification": "UNRESOLVED", "candidate": True, "requires_llm_classification": True, "function": fid, "obligation_id": r.get("obligation_id"), "message": "可执行规约 oracle 在满足前置条件的测试中失败，待 Agent3 结合实现、意图和验证诊断核实。", "test_id": r.get("test_id")})
        if execution.status in {"runtime_error", "timeout"}:
            findings.append({"id": f"DYN-RTE-{_safe_id(fid)}", "kind": "runtime_error", "severity": "critical", "confidence": "low", "classification": "UNRESOLVED", "candidate": True, "requires_llm_classification": True, "function": fid, "message": execution.error or execution.status, "harness": execution.harness})
        elif execution.status == "compile_error":
            findings.append({"id": f"DYN-HARNESS-{_safe_id(fid)}", "kind": "harness_compile_error", "severity": "medium", "confidence": "low", "classification": "UNRESOLVED", "candidate": True, "requires_llm_classification": True, "function": fid, "message": execution.error or "生成的 C harness 无法编译；这是测试生成/环境证据，不能直接归因于实现。", "harness": execution.harness})
        unique_findings: Dict[str, Dict[str, Any]] = {}
        for finding in findings:
            unique_findings.setdefault(str(finding.get("id")), finding)
        findings = list(unique_findings.values())
        run_dir = self.out_dir / "agent3" / _safe_id(fid); run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "tests.json").write_text(json.dumps([asdict(t) for t in all_tests], ensure_ascii=False, indent=2), encoding="utf-8")
        # The final summary retains records from every independent round; the
        # round directories referenced by ``execution`` remain immutable.
        execution.records = all_records
        (run_dir / "execution.json").write_text(json.dumps(asdict(execution), ensure_ascii=False, indent=2), encoding="utf-8")
        (run_dir / "coverage.json").write_text(json.dumps(cov, ensure_ascii=False, indent=2), encoding="utf-8")
        (run_dir / "reproduce_command.json").write_text(json.dumps({"compile": execution.compile_command, "run": execution.command, "runs": execution.run_commands}, ensure_ascii=False, indent=2), encoding="utf-8")
        assumptions = sorted({a for t in all_tests for a in t.assumptions})
        serial_tests = [asdict(t) for t in all_tests]
        return {"function": fid, "status": overall_status, "errors": generation_errors,
                "tests": serial_tests, "test_cases": serial_tests, "assumptions": assumptions,
                "mock_support_present": bool(support),
                "records": execution.records,
                "execution": asdict(execution), "obligations": obligations, "coverage": cov,
                "findings": findings, "llm_rounds": responses, "artifacts": str(run_dir),
                "generation_provenance": "kimi" if self.client is not None else "kimi-unavailable"}


def run(context: Any, intent: Any, contract: Any, verification: Any = None, **kwargs: Any) -> Dict[str, Any]:
    """Convenience API used by ``pipeline.py`` and external callers."""
    return SpecTester(**kwargs).run(context, intent, contract, verification)


def run_spec_tests(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """Run one context or a batch using the early Agent3 batch signature.

    The accepted batch form is ``(functions, contracts, obligations, sut_root,
    out_dir, client=..., max_rounds=..., compiler=...)``.  New integrations
    should prefer :class:`SpecTester` directly because it also accepts intent
    and Frama-C verification context.
    """
    if not args or isinstance(args[0], (Mapping, str, bytes)):
        return run(*args, **kwargs)
    contexts = list(args[0])
    contracts = list(args[1]) if len(args) > 1 and args[1] is not None else []
    raw_obligations = args[2] if len(args) > 2 and args[2] is not None else []
    obligation_input = list(raw_obligations) if isinstance(raw_obligations, Sequence) and not isinstance(raw_obligations, (str, bytes, Mapping)) else []
    flat_obligations = bool(obligation_input and not isinstance(obligation_input[0], (list, tuple, set)))
    sut_root = kwargs.pop("sut_root", args[3] if len(args) > 3 else None)
    out_dir = kwargs.pop("out_dir", args[4] if len(args) > 4 else None)
    tester = SpecTester(sut_root=sut_root, out_dir=out_dir, **kwargs)
    results: Dict[str, Any] = {}
    for i, raw_context in enumerate(contexts):
        context = _context_dict(raw_context)
        contract = _contract_dict(contracts[i] if i < len(contracts) else {})
        selected_obligations = obligation_input if flat_obligations else (obligation_input[i] if i < len(obligation_input) else [])
        if selected_obligations:
            contract["obligation_map"] = [asdict(x) if hasattr(x, "__dataclass_fields__") else dict(x) for x in selected_obligations]
        key = str(context.get("function_id") or context.get("name") or i)
        results[key] = tester.run(context, {}, contract, {})
    return results


# Names used by the two early prototypes are kept as harmless aliases so an
# integration can migrate to ``SpecTester`` without changing its Agent3 stage.
Agent3Tester = SpecTester
TestGenerator = SpecTester


__all__ = ["GenerationError", "GeneratedTest", "RunRecord", "HarnessRun", "SpecTester", "Agent3Tester", "TestGenerator", "run", "run_spec_tests"]
