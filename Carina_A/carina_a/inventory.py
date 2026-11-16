"""Read-only C inventory and implementation-free interface extraction."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List

TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|/\*.*?\*/|//[^\n]*', re.S)
TYPE_OR_MACRO = re.compile(r"\b(?:[A-Za-z_]\w*_T|(?:MAX|MIN)_[A-Za-z_]\w*)\b")


def read_source(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8", "gb18030", "latin-1"):
        try:
            return raw.decode(enc).replace("\r\n", "\n")
        except UnicodeDecodeError:
            continue
    raise ValueError("cannot decode source")


def mask(text: str, comments_only: bool = False) -> str:
    def replace(m):
        if comments_only and not m.group().startswith(("/*", "//")):
            return m.group()
        return re.sub(r"[^\n]", " ", m.group())
    return TOKEN.sub(replace, text)


@dataclass
class Function:
    id: str
    name: str
    path: str
    relative_path: str
    start_line: int
    end_line: int
    start_offset: int
    end_offset: int
    signature: str
    source: str
    body: str
    placeholder: bool

    def to_dict(self):
        return asdict(self)


def _brace_end(clean: str, pos: int) -> int:
    depth = 0
    for i in range(pos, len(clean)):
        if clean[i] == "{":
            depth += 1
        elif clean[i] == "}":
            depth -= 1
            if depth == 0:
                return i + 1
    raise ValueError("unbalanced C function braces")


def extract_functions(path: Path, text: str, root: Path) -> List[Function]:
    clean = mask(text)
    starts = [0]
    for m in re.finditer("\n", text):
        starts.append(m.end())
    tags = []
    if shutil.which("ctags"):
        run = subprocess.run(["ctags", "--output-format=json", "--fields=+ne", "--languages=C", "--c-kinds=f", "-f", "-", str(path)], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        if run.returncode == 0:
            tags = [json.loads(l) for l in run.stdout.splitlines() if l.startswith("{")]
    if not tags:
        # General typedef names and pointer returns are accepted by the fallback.
        pat = re.compile(r"(?m)^[ \t]*(?!if\b|for\b|while\b|switch\b)(?:[\w*]+[ \t\n]+)+([A-Za-z_]\w*)\s*\([^;{}]*\)\s*\{")
        for m in pat.finditer(clean):
            tags.append({"name": m.group(1), "line": clean.count("\n", 0, m.start()) + 1})
    functions = []
    for t in sorted(tags, key=lambda item: item["line"]):
        start = starts[t["line"] - 1]
        namepos = re.search(r"\b" + re.escape(t["name"]) + r"\s*\(", clean[start:])
        if not namepos:
            continue
        brace = clean.find("{", start + namepos.start())
        if brace < 0:
            continue
        end = _brace_end(clean, brace)
        signature = text[start:brace].strip()
        body = text[brace + 1:end - 1]
        rel = str(path.relative_to(root)) if root.is_dir() else path.name
        identifier = rel.replace("/", "__").replace(".c", "") + "__" + t["name"]
        functions.append(Function(identifier, t["name"], str(path), rel, t["line"], clean.count("\n", 0, end) + 1, start, end, signature, text[start:end], body, mask(body).strip() in ("", "return;")))
    return functions


def declaration_view(text: str, functions: List[Function], private_macros: bool = True) -> str:
    """Replace all function bodies by declarations; remove global initializers.

    Function implementations, comments, local statements and local variable names
    are never sent through this view to Agent 2.
    """
    stripped = mask(text, comments_only=True)
    for fn in reversed(functions):
        stripped = stripped[:fn.start_offset] + fn.signature + ";\n" + stripped[fn.end_offset:]
    # File-scope assignments are implementation state rather than an interface.
    # Balanced initializers can contain commas/braces; process declaration segments.
    output = []
    lines = stripped.splitlines(keepends=True)
    accum = ""
    for line in lines:
        if line.lstrip().startswith("#") and not accum.strip():
            output.append(line)
            continue
        accum += line
        if ";" in line:
            for part in accum.split(";")[:-1]:
                if "=" in part and not part.lstrip().startswith("typedef"):
                    part = part.split("=", 1)[0].rstrip()
                    if not re.search(r"\bextern\b", part):
                        part = "extern " + part.lstrip()
                output.append(part + ";\n")
            accum = accum.rsplit(";", 1)[-1]
    if accum.strip():
        output.append(accum)
    result = "".join(output)
    # Source-local macros are implementation choices. Only retain definitions
    # needed to interpret declarations (for example an array extent/type).
    declaration_text = "\n".join(l for l in result.splitlines() if not l.lstrip().startswith("#"))
    if private_macros:
        result = "\n".join(l for l in result.splitlines() if not re.match(r"\s*#\s*define\b", l) or (re.match(r"\s*#\s*define\s+(\w+)", l) and re.search(r"\b" + re.escape(re.match(r"\s*#\s*define\s+(\w+)", l).group(1)) + r"\b", declaration_text)))
    return "\n".join(l.rstrip() for l in result.splitlines() if l.strip())


def snapshot(sut: Path, dest: Path) -> Dict[str, Any]:
    root = sut if sut.is_dir() else sut.parent
    paths = sorted(sut.rglob("*")) if sut.is_dir() else [sut] + sorted(sut.parent.glob("*.h"))
    manifest = {}
    for p in paths:
        if not p.is_file() or p.suffix not in (".c", ".h"):
            continue
        rel = p.relative_to(root)
        if p.is_symlink():
            raise ValueError(f"source symlink requires explicit handling: {p}")
        manifest[str(rel)] = hashlib.sha256(p.read_bytes()).hexdigest()
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(read_source(p), encoding="utf-8")
    return {"sut_root": str(root), "snapshot": str(dest), "sha256": manifest}


def verify_unchanged(manifest: Dict[str, Any]) -> bool:
    root = Path(manifest["sut_root"])
    return all((root / rel).is_file() and hashlib.sha256((root / rel).read_bytes()).hexdigest() == digest for rel, digest in manifest["sha256"].items())


def _configured_include_roots(extra: Any = None) -> List[Path]:
    values: List[str] = []
    if extra:
        values.extend(str(x) for x in extra)
    env_value = os.environ.get("CARINA_INCLUDE_ROOTS", "")
    if env_value:
        values.extend(x for x in env_value.split(os.pathsep) if x)
    result: List[Path] = []
    seen = set()
    for value in values:
        path = Path(value).expanduser().resolve()
        if path.is_dir() and path not in seen:
            seen.add(path)
            result.append(path)
    return result


def _symbol_dependencies(text: str, header_paths: List[Path]) -> Dict[str, Any]:
    """Resolve undeclared generated-C type/macro names without guessing silently."""
    needed = sorted(set(TYPE_OR_MACRO.findall(mask(text))))
    definitions: Dict[str, List[Dict[str, str]]] = {name: [] for name in needed}
    for header in header_paths:
        try:
            header_text = read_source(header)
        except (OSError, ValueError):
            continue
        typedef_names = set(re.findall(r"\btypedef\b[^;{}]*\b([A-Za-z_]\w*)\s*;", header_text, re.S))
        macro_names = set(re.findall(r"(?m)^\s*#\s*define\s+([A-Za-z_]\w*)\b", header_text))
        for name in needed:
            if name in typedef_names:
                definitions[name].append({"file": str(header), "kind": "typedef"})
            if name in macro_names:
                definitions[name].append({"file": str(header), "kind": "macro"})
    resolved = {}
    unresolved = []
    ambiguous = {}
    for name, matches in definitions.items():
        unique = {(m["file"], m["kind"]): m for m in matches}
        matches = list(unique.values())
        if len({m["file"] for m in matches}) == 1 and matches:
            resolved[name] = matches
        elif not matches:
            unresolved.append(name)
        else:
            ambiguous[name] = matches
    files = sorted({m["file"] for values in resolved.values() for m in values})
    return {"needed_symbols": needed, "resolved": resolved, "unresolved": unresolved, "ambiguous": ambiguous, "files": files}


def inventory(sut: Path, snapshot_dir: Path, include_roots: Any = None) -> Dict[str, Any]:
    manifest = snapshot(sut, snapshot_dir)
    root = sut if sut.is_dir() else sut.parent
    source_paths = sorted(sut.rglob("*.c")) if sut.is_dir() else [sut]
    functions = []
    modules = []
    configured_roots = _configured_include_roots(include_roots)
    header_paths = sorted(set(root.rglob("*.h")) | {header for extra in configured_roots for header in extra.rglob("*.h")})
    header_lookup = {}
    for p in header_paths:
        header_lookup.setdefault(p.name, []).append(p)

    def header_view(path):
        text = read_source(path)
        try:
            path.relative_to(root)
            header_root = root
        except ValueError:
            header_root = path.parent
        funcs = extract_functions(path, text, header_root)
        # Inline functions are also implementations: send their declarations.
        return declaration_view(text, funcs, private_macros=False)

    header_views = {p: header_view(p) for p in header_paths}

    def headers_for(path, source):
        pending = [(path.parent, x) for x in re.findall(r'^\s*#\s*include\s*["<]([^">]+)[">]', source, re.M)]
        selected = set()
        while pending:
            base, name = pending.pop()
            direct = base / name
            options = header_lookup.get(Path(name).name, [])
            candidate = direct if direct in header_views else (options[0] if options else None)
            if candidate is None or candidate in selected:
                continue
            selected.add(candidate)
            pending.extend((candidate.parent, n) for n in re.findall(r'^\s*#\s*include\s*["<]([^">]+)[">]', read_source(candidate), re.M))
        return "\n".join(f"// interface header: {p.relative_to(root)}\n{header_views[p]}" for p in sorted(selected))
    for path in source_paths:
        if path.is_symlink():
            raise ValueError(f"source symlink requires explicit handling: {path}")
        text = read_source(path)
        fs = extract_functions(path, text, root)
        declarations = declaration_view(text, fs)
        headers = headers_for(path, text)
        include_files = [
            line.split(": ", 1)[1]
            for line in headers.splitlines()
            if line.startswith("// interface header: ") and ": " in line
        ]
        dependency_resolution = _symbol_dependencies(text, header_paths)
        resolved_header_text = "\n".join(
            f"// resolved dependency: {header}\n{header_views[Path(header)]}"
            for header in dependency_resolution["files"]
            if Path(header) in header_views
        )
        if resolved_header_text:
            headers = (headers + "\n" + resolved_header_text).strip()
        rel = str(path.relative_to(root))
        module = {"path": str(path), "relative_path": rel, "snapshot_path": str(snapshot_dir / rel), "source_text": text, "function_count": len(fs)}
        modules.append(module)
        for fn in fs:
            ctx = fn.to_dict()
            ctx["function_id"] = ctx["id"]
            source_lines = text.splitlines()
            ctx.update({
                "snapshot_path": str(snapshot_dir / rel),
                "interface_declarations": declarations,
                "include_declarations": headers,
                "include_files": include_files,
                "resolved_dependency_headers": dependency_resolution["files"],
                "dependency_resolution": dependency_resolution,
                "source_lines": [
                    {"line": number, "text": source_lines[number - 1]}
                    for number in range(fn.start_line, min(fn.end_line, len(source_lines)) + 1)
                ],
                "typedef_declarations": "\n".join(
                    line for line in (declarations + "\n" + headers).splitlines()
                    if re.search(r"\btypedef\b", line)
                ),
                "macro_definitions": "\n".join(
                    line for line in (declarations + "\n" + headers).splitlines()
                    if re.match(r"\s*#\s*define\b", line)
                ),
            })
            functions.append(ctx)

    # Build a conservative static call graph after all translation units are
    # known. It is context only: it never becomes an intent claim by itself.
    names = {str(fn["name"]): fn for fn in functions}
    control_words = {"if", "for", "while", "switch", "sizeof", "return"}
    for fn in functions:
        body = mask(str(fn.get("body", "")))
        callees = sorted(
            name for name in names
            if name != fn["name"] and name not in control_words
            and re.search(r"\b" + re.escape(name) + r"\s*\(", body)
        )
        callers = sorted(
            other["name"] for other in functions
            if other is not fn
            and re.search(r"\b" + re.escape(str(fn["name"])) + r"\s*\(", mask(str(other.get("body", ""))))
        )
        dependency_files = sorted({
            str(names[name]["relative_path"])
            for name in callees
            if str(names[name]["relative_path"]) != str(fn["relative_path"])
        })
        fn.update({"callees": callees, "callers": callers, "dependency_files": dependency_files})
    return {"functions": functions, "modules": modules, "manifest": manifest, "include_dirs": sorted({str(snapshot_dir)} | {str(p.parent) for p in snapshot_dir.rglob("*.h")}), "include_roots": [str(path) for path in configured_roots]}
