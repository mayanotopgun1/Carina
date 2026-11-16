"""Small, implementation-independent candidate scanner.

This module is intentionally not part of the formal pipeline.  It can be used
for diagnostics, but it never knows project filenames, protocol constants, or
expected values and it never emits OMG.  Formal findings must come from
Frama-C evidence plus Agent3 or an executed oracle.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, List


@dataclass
class Finding:
    id: str
    kind: str
    severity: str
    confidence: str
    file: str
    line: int
    function: str
    message: str
    evidence: List[str]
    classification: str = "UNRESOLVED"
    provenance: str = "deterministic-candidate"

    def to_dict(self):
        return asdict(self)


def _line(text: str, position: int) -> int:
    return text.count("\n", 0, position) + 1


def _function_at(functions: List[tuple], line: int) -> str:
    for name, start, end in functions:
        if start <= line <= end:
            return name
    return "module"


def static_findings(sources: Dict[Path, str], requirements: str = "") -> List[Finding]:
    """Return generic, low-confidence candidates only.

    The requirement text is deliberately unused: mapping source to intent is an
    Agent1 responsibility.  This scanner therefore cannot manufacture a
    requirement mismatch from a hard-coded constant.
    """
    results: List[Finding] = []
    for path, text in sources.items():
        funcs: List[tuple] = []
        for match in re.finditer(r"(?ms)^\s*[A-Za-z_][\w\s*]*\b([A-Za-z_]\w*)\s*\([^;{}]*\)\s*\{", text):
            start = _line(text, match.start())
            end = _line(text, text.find("}", match.end()))
            funcs.append((match.group(1), start, end))
        code = re.sub(r"/\*.*?\*/|//[^\n]*|\"(?:\\.|[^\"])*\"|\'(?:\\.|[^\'])*\'", "", text, flags=re.S)
        for match in re.finditer(r"/\s*([A-Za-z_]\w*)", code):
            divisor = match.group(1)
            before = code[max(0, match.start() - 300):match.start()]
            if re.search(rf"\b{re.escape(divisor)}\s*(?:!=|>)\s*0", before):
                continue
            line = _line(text, match.start())
            results.append(Finding(
                id=f"CAND-DIV-{len(results)+1:04d}", kind="possible_division_by_zero",
                severity="medium", confidence="low", file=str(path), line=line,
                function=_function_at(funcs, line),
                message=f"除数 {divisor} 附近未发现简单的非零保护；需要 Frama-C/Agent3 核实。",
                evidence=[match.group(0)],
            ))
    return results


__all__ = ["Finding", "static_findings"]
