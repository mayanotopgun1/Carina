"""Frama-C integration used by Carina_A.

This module deliberately keeps the proof boundary small.  A successful process
exit is not a proof result: WP output is parsed into individual goals and an
aggregate result is marked proved only when every reported goal is proved.  In
particular, ``Unknown``, ``Maybe``, ``Timeout`` and missing goal summaries stay
unproved.  Parser/specification errors are reported separately from source and
tool/environment failures.

The project has a user supplied ``framac`` shell function.  We inspect startup
files without sourcing them (sourcing a shell profile can mutate the process or
run unrelated commands), recover its executable and options, and invoke that
wrapper with its original policy and function/include selectors only when the
shell function explicitly forwards ``"$@"``.  Other configured wrappers retain
their documented arguments.
No sanitizer or substitute verifier is used here.
"""
from __future__ import annotations

import glob
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence


_GOAL_RE = re.compile(
    r"^\s*\[(?:wp|wp:[^\]]+)\]\s*\[(?P<status>[^\]]+)\]\s+(?P<name>.+?)\s*$",
    re.IGNORECASE,
)
_SUMMARY_RE = re.compile(
    r"Proved\s+goals:\s*(?P<proved>\d+)\s*/\s*(?P<total>\d+)", re.IGNORECASE
)
_NAMED_RESULT_RE = re.compile(
    r"^(?:Goal\s+)?(?P<name>\S+)\s*:\s*(?P<status>[A-Za-z][A-Za-z _-]*?)(?:\s*\(|\s*$)",
    re.IGNORECASE,
)
_ERROR_RE = re.compile(
    r"(?:\b(?:error|failure|aborted|fatal)\b|syntax\s+error|unbound\s+logic|"
    r"invalid\s+user\s+input|annot-error)",
    re.IGNORECASE,
)

# WP has changed the spelling of a few statuses across Frama-C releases.  Keep
# the complete set conservative: a line not known to be a proof result never
# turns into a proof.
_PROVED = {"proved", "valid", "success", "verified"}
_NOT_PROVED = {
    "unknown",
    "maybe",
    "unproved",
    "failed",
    "failure",
    "timeout",
    "invalid",
    "invalidated",
    "inconsistent",
    "admitted",
}
_NON_GOAL = {
    "cache",
    "cached",
    "skipped",
    "scheduled",
    " qed",
    "qed",
    "call",
    "trying",
}


@dataclass(frozen=True)
class CommandSpec:
    """A command and its provenance.

    ``prefix`` contains the executable plus options supplied by a wrapper.  A
    wrapper receives the unit path as the final argument.  ``template`` is used
    for an explicitly configured command containing ``{file}``, ``{function}``,
    or ``{report}``; such commands are intentionally treated as complete
    wrappers and receive no automatically added WP flags.
    """

    prefix: tuple[str, ...] = ()
    source: str = ""
    wrapper: bool = False
    template: Optional[str] = None
    forwards_arguments: bool = False

    @property
    def available(self) -> bool:
        return bool(self.prefix or self.template)

    @property
    def display(self) -> str:
        if self.template:
            return self.template
        return shlex.join(self.prefix)


def _startup_paths() -> Iterable[Path]:
    """Yield likely shell startup files in deterministic order."""

    env_file = os.environ.get("CARINA_FRAMAC_STARTUP")
    if env_file:
        yield Path(env_file).expanduser()
    for name in (".bashrc", ".bash_profile", ".profile", ".zshrc"):
        yield Path.home() / name


def _extract_framac_function(path: Path) -> Optional[CommandSpec]:
    """Extract a simple ``framac`` function without executing shell code."""

    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    match = re.search(
        r"(?m)^\s*(?:function\s+)?framac\s*\(\s*\)\s*\{(?P<body>.*?)^\s*\}",
        text,
        re.DOTALL,
    )
    if not match:
        return None
    body = match.group("body")
    # Join shell continuation lines before tokenising.  The function in the
    # project is intentionally simple; reject substitutions/redirections so we
    # do not silently change their meaning while recovering it.
    body = re.sub(r"\\\s*\n", " ", body)
    if any(token in body for token in ("$(`", "$(", "`", ">", "|", ";")):
        return None
    command_line = None
    for line in body.splitlines():
        if re.search(r"(?:^|\s)(?:\S*/)?frama-c(?:\s|$)", line):
            command_line = line.strip()
            break
    if not command_line:
        return None
    try:
        tokens = shlex.split(command_line, comments=False, posix=True)
    except ValueError:
        return None
    if not tokens:
        return None
    # ``"$@"`` is a shell function positional-argument expansion.  It is the
    # only token we carry over; all wrapper options remain exactly as declared.
    try:
        at = tokens.index("$@")
    except ValueError:
        at = len(tokens)
    prefix = tuple(tokens[:at])
    if not prefix:
        return None
    executable = Path(prefix[0]).expanduser()
    if not executable.is_absolute() and shutil.which(prefix[0]) is None:
        return None
    # Only a trailing $@ can safely receive selectors.  More elaborate shell
    # wrappers require an explicit command/template instead of reconstruction.
    if at < len(tokens) and at != len(tokens) - 1:
        return None
    return CommandSpec(prefix=prefix, source=f"{path}:framac", wrapper=True,
                       forwards_arguments=at < len(tokens))


def _opam_candidates() -> Iterable[Path]:
    switch = os.environ.get("OPAM_SWITCH_PREFIX")
    if switch:
        yield Path(switch) / "bin" / "frama-c"
    home = Path.home()
    for candidate in sorted(glob.glob(str(home / ".opam" / "*" / "bin" / "frama-c"))):
        yield Path(candidate)


def discover_command(explicit: Optional[str] = None) -> Optional[CommandSpec]:
    """Discover the configured wrapper, then a raw Frama-C executable.

    The returned source is included in reports so a run is auditable.  Explicit
    commands (or ``CARINA_FRAMAC_CMD``) are complete wrappers: no options are
    appended to them.  A shell function forwarding $@ may receive selectors;
    its prover and WP policy are preserved.  A bare raw ``frama-c`` discovered
    on PATH/opam receives the default WP options.
    """

    configured = explicit if explicit is not None else os.environ.get("CARINA_FRAMAC_CMD")
    if configured:
        configured = configured.strip()
        if not configured:
            configured = None
        elif any(x in configured for x in ("{file}", "{function}", "{report}", "|", ">", "&&")):
            return CommandSpec(source="CARINA_FRAMAC_CMD", wrapper=True, template=configured)
        else:
            try:
                tokens = tuple(shlex.split(configured))
            except ValueError as exc:
                raise ValueError(f"invalid CARINA_FRAMAC_CMD: {exc}") from exc
            if tokens:
                return CommandSpec(prefix=tokens, source="CARINA_FRAMAC_CMD", wrapper=True)

    # The shell function is preferred over a PATH executable because it is the
    # user's stated verification command and carries their intended WP policy.
    for startup in _startup_paths():
        command = _extract_framac_function(startup)
        if command:
            return command

    for name in ("framac", "frama-c"):
        executable = shutil.which(name)
        if executable:
            return CommandSpec(prefix=(executable,), source=f"PATH:{name}", wrapper=name == "framac")
    for executable in _opam_candidates():
        if executable.is_file() and os.access(executable, os.X_OK):
            return CommandSpec(prefix=(str(executable),), source=f"opam:{executable.parent.parent}", wrapper=False)
    return None


def _normalise_goal_status(status: str) -> str:
    return status.strip().lower().replace(" ", "_")


def parse_wp_output(output: str, returncode: int = 0) -> dict[str, Any]:
    """Parse Frama-C output into conservative, inspectable proof data."""

    goal_by_name: dict[str, dict[str, str]] = {}
    goal_events: list[dict[str, str]] = []
    counts = {"proved": 0, "unknown": 0, "failed": 0, "timeout": 0, "other": 0}
    for line in output.splitlines():
        match = _GOAL_RE.match(line)
        if not match:
            continue
        tag = match.group("status").strip()
        text = match.group("name").strip()
        named = _NAMED_RESULT_RE.match(text)
        # Newer Frama-C releases put the prover in brackets and the outcome
        # after the goal name: [wp] [Qed] Goal typed_f_ensures : Valid.
        if named:
            raw = named.group("status").strip()
            name = named.group("name")
            prover = tag
        else:
            raw = tag
            name = re.sub(r"^Goal\s+", "", text)
            name = re.sub(r"\s+\([^)]*\)(?:\s+\([^)]*\))*\s*$", "", name)
            prover = ""
        status = _normalise_goal_status(raw)
        if status in _NON_GOAL:
            continue
        if status in _PROVED:
            category = "proved"
        elif status in _NOT_PROVED:
            category = "timeout" if status == "timeout" else ("unknown" if status in {"unknown", "maybe", "admitted"} else "failed")
        else:
            category = "other"
        event = {"name": name, "status": status, "category": category,
                 "raw": line.strip(), "prover": prover}
        goal_events.append(event)
        # A later prover can discharge an earlier Unknown for the same goal.
        # Preserve every event while counting each goal's final outcome once.
        goal_by_name[name] = event

    goals = list(goal_by_name.values())
    for goal in goals:
        counts[goal["category"]] += 1

    summaries = list(_SUMMARY_RE.finditer(output))
    summary = summaries[-1] if summaries else None
    if summary:
        summary_proved = int(summary.group("proved"))
        summary_total = int(summary.group("total"))
    else:
        summary_proved = None
        summary_total = None

    diagnostics = [line.strip() for line in output.splitlines() if _ERROR_RE.search(line)]
    lower = output.lower()
    is_syntax = bool(re.search(r"\b(?:syntax|lexical|parse|parsing)\s+error\b|before or at token", lower))
    annotation_error = "annot-error" in lower
    is_spec = bool(
        re.search(
            r"annot-error|unbound\s+logic|logic\s+(?:function|variable)|"
            r"invalid\s+user\s+input|(?:invalid|error|failure).*specification|"
            r"specification.*(?:invalid|error|failure)",
            lower,
        )
    ) and (not is_syntax or annotation_error)
    fatal_abort = bool(re.search(r"frama-c\s+aborted|fatal\s+error", lower))
    timed_out = bool(re.search(r"\btimeout\b|\btime\s*out\b", lower))

    if annotation_error:
        status = "spec-error"
        classification = "spec_error"
    elif is_syntax:
        status = "source-error"
        classification = "source_error"
    elif is_spec:
        status = "spec-error"
        classification = "spec_error"
    elif returncode != 0 or fatal_abort:
        status = "tool-error"
        classification = "tool_error"
    elif summary_total is not None and summary_total > 0 and summary_proved == summary_total and not any(counts[k] for k in ("unknown", "failed", "timeout", "other")):
        status = "proved"
        classification = "proved"
    elif timed_out and (counts["timeout"] or summary_total is None):
        status = "timeout"
        classification = "not_proved"
    else:
        # This includes a zero exit with no summary/no goals.  It is deliberately
        # not considered a proof, even when Frama-C did not report an error.
        status = "unproved"
        classification = "not_proved"

    total = summary_total if summary_total is not None else len(goals)
    proved = summary_proved if summary_proved is not None else counts["proved"]
    return {
        "status": status,
        "classification": classification,
        "proven": status == "proved",
        "disproved": False,
        "goals": goals,
        "goal_events": goal_events,
        "counts": {**counts, "total": total, "proved": proved},
        "summary": {"proved": summary_proved, "total": summary_total} if summary is not None else None,
        "diagnostics": diagnostics,
        "timed_out": timed_out,
        "returncode": returncode,
    }


class FramaCVerifier:
    """Run one generated C translation unit through Frama-C WP."""

    def __init__(self, command: Optional[str] = None, timeout: float = 180.0) -> None:
        self.explicit_command = command
        self.timeout = timeout
        self.command = discover_command(command)

    def _selected_argv(self, function: str, include_dirs: Sequence[Path], unit: Path, additional_units: Sequence[Path] = ()) -> list[str]:
        assert self.command is not None
        args = list(self.command.prefix)
        if not self.command.wrapper:
            args.extend(["-wp", "-wp-rte"])
        # An empty selector means the complete translation unit.  Passing an
        # empty ``-wp-fct`` is rejected by Frama-C and would turn a valid whole
        # unit request into an avoidable tool error.
        if function:
            args.extend(["-wp-fct", function])
        if include_dirs:
            # The verifier changes cwd to the translation unit's directory;
            # make inventory paths absolute so a relative ``--out`` directory
            # cannot silently turn an include into a missing header.
            flags = " ".join(shlex.quote("-I" + str(Path(item).resolve())) for item in include_dirs)
            # Frama-C's option parser treats a value beginning with ``-`` as
            # another option when it is supplied as the next argv element.
            # Keep the complete preprocessor string attached to the option
            # with ``=``; this is equivalent to shell ``-cpp-extra-args=...``
            # and works for the user's wrapper as well as a direct executable.
            args.append("-cpp-extra-args=" + flags)
        args.append(str(unit))
        args.extend(str(Path(item).resolve()) for item in additional_units if Path(item).resolve() != unit)
        return args

    # Kept as a compatibility alias for integrations that used the old
    # private helper while the selector-aware implementation was introduced.
    def _raw_argv(self, function: str, include_dirs: Sequence[Path], unit: Path, additional_units: Sequence[Path] = ()) -> list[str]:
        return self._selected_argv(function, include_dirs, unit, additional_units)

    def verify(
        self,
        unit: Path,
        function: str = "",
        include_dirs: Sequence[Path] = (),
        out_dir: Optional[Path] = None,
        additional_units: Sequence[Path] = (),
    ) -> dict[str, Any]:
        """Run Frama-C and return a serialisable result dictionary."""

        unit = Path(unit).resolve()
        out_dir = Path(out_dir or unit.parent).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        unit_id = hashlib.sha256(str(unit).encode("utf-8")).hexdigest()[:10]
        stamp = f"{unit.stem}.{function or 'all'}.{unit_id}.frama-c.log"
        log_path = out_dir / re.sub(r"[^A-Za-z0-9_.-]+", "_", stamp)
        base: dict[str, Any] = {
            "engine": "Frama-C",
            "unit": str(unit),
            "function": function or None,
            "requested_function": function or None,
            "selected_function": None,
            "function_selector_applied": False,
            "proof_scope": "translation_unit",
            "log": str(log_path),
            "command_source": self.command.source if self.command else None,
            "command": None,
        }
        if self.command is None:
            base.update({"status": "unavailable", "classification": "environment_error", "proven": False, "disproved": False, "reason": "Frama-C wrapper or executable was not found"})
            log_path.write_text("Frama-C unavailable: no configured wrapper or executable found.\n", encoding="utf-8")
            return base
        if not unit.is_file():
            base.update({"status": "tool-error", "classification": "environment_error", "proven": False, "disproved": False, "reason": f"translation unit does not exist: {unit}"})
            log_path.write_text(base["reason"] + "\n", encoding="utf-8")
            return base

        shell = self.command.template is not None
        if shell:
            assert self.command.template is not None
            # Replace only our documented placeholders.  ``str.format`` would
            # unexpectedly interpret braces belonging to a shell/awk fragment
            # in an otherwise valid user supplied wrapper.
            rendered = self.command.template.replace("{file}", shlex.quote(str(unit)))
            rendered = rendered.replace("{function}", shlex.quote(function))
            rendered = rendered.replace("{report}", shlex.quote(str(log_path)))
            command_for_run: Any = rendered
            command_display = rendered
            selector_applied = bool(function and "{function}" in self.command.template)
        elif self.command.wrapper:
            if self.command.forwards_arguments:
                command_for_run = self._selected_argv(function, include_dirs, unit, additional_units)
                selector_applied = bool(function)
            else:
                command_for_run = list(self.command.prefix) + [str(unit)]
                selector_applied = False
            command_display = shlex.join(command_for_run)
        else:
            command_for_run = self._selected_argv(function, include_dirs, unit, additional_units)
            command_display = shlex.join(command_for_run)
            selector_applied = bool(function)
        base["command"] = command_display
        base["function_selector_applied"] = selector_applied
        base["selected_function"] = function if selector_applied else None
        base["proof_scope"] = "function" if selector_applied else "translation_unit"
        started = time.monotonic()
        try:
            completed = subprocess.run(
                command_for_run,
                shell=shell,
                cwd=str(unit.parent),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout,
                check=False,
            )
            output = completed.stdout or ""
            parsed = parse_wp_output(output, completed.returncode)
        except subprocess.TimeoutExpired as exc:
            raw_output = exc.stdout or ""
            output = raw_output.decode("utf-8", "replace") if isinstance(raw_output, bytes) else str(raw_output)
            parsed = parse_wp_output(output, returncode=124)
            parsed.update({"status": "timeout", "classification": "not_proved", "proven": False, "disproved": False, "timed_out": True, "reason": f"Frama-C exceeded {self.timeout:g}s"})
        except (OSError, ValueError) as exc:
            output = ""
            parsed = {"status": "tool-error", "classification": "environment_error", "proven": False, "disproved": False, "goals": [], "counts": {"proved": 0, "unknown": 0, "failed": 0, "timeout": 0, "other": 0, "total": 0}, "diagnostics": [str(exc)], "timed_out": False, "returncode": None}
        elapsed = time.monotonic() - started
        log_path.write_text(output, encoding="utf-8", errors="replace")
        base.update(parsed)
        base["elapsed_seconds"] = round(elapsed, 3)
        return base


# Small aliases keep integration code readable and preserve the API used by
# early Carina_A prototypes.
FramaC = FramaCVerifier
find_framac = discover_command


__all__ = ["CommandSpec", "FramaC", "FramaCVerifier", "discover_command", "find_framac", "parse_wp_output"]
