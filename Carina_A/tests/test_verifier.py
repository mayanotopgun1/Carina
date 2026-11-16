"""Focused tests for Frama-C result semantics (no sanitizer execution)."""
from pathlib import Path
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

try:
    from Carina_A.carina_a.verifier import FramaCVerifier, discover_command, parse_wp_output
except ModuleNotFoundError:
    from carina_a.verifier import FramaCVerifier, discover_command, parse_wp_output


class VerifierTests(unittest.TestCase):
    def test_unknown_goal_is_not_proof(self):
        result = parse_wp_output("[wp] [Unknown] typed_f_ensures\n[wp] Proved goals: 3 / 4\n")
        self.assertEqual(result["status"], "unproved")
        self.assertFalse(result["proven"])
        self.assertFalse(result["disproved"])
        self.assertEqual(result["counts"]["unknown"], 1)

    def test_proved_requires_nonempty_complete_summary(self):
        result = parse_wp_output("[wp] Proved goals: 2 / 2\n")
        self.assertEqual(result["status"], "proved")
        self.assertTrue(result["proven"])
        no_goals = parse_wp_output("[wp] Warning: No goal generated\n")
        self.assertEqual(no_goals["status"], "unproved")

    def test_source_and_specification_failures_are_distinct(self):
        syntax = parse_wp_output("[kernel] syntax error: before or at token: broken\n", 1)
        spec = parse_wp_output("[kernel:annot-error] unbound logic variable x\n", 1)
        self.assertEqual(syntax["status"], "source-error")
        self.assertEqual(spec["status"], "spec-error")
        self.assertNotEqual(syntax["classification"], spec["classification"])
        annotation_syntax = parse_wp_output("[kernel:annot-error] syntax error in annotation\n", 1)
        self.assertEqual(annotation_syntax["status"], "spec-error")

    def test_modern_goal_format_uses_outcome_instead_of_prover(self):
        result = parse_wp_output(
            "[wp] [Qed] Goal typed_f_assigns : Valid (2ms)\n"
            "[wp] [Alt-Ergo 2.5.3] Goal typed_f_ensures : Unknown (10ms)\n"
            "[wp] Proved goals: 1 / 2\n"
        )
        self.assertEqual(result["status"], "unproved")
        self.assertEqual(result["counts"]["proved"], 1)
        self.assertEqual(result["counts"]["unknown"], 1)
        self.assertEqual(result["goals"][0]["name"], "typed_f_assigns")
        self.assertEqual(result["goals"][0]["prover"], "Qed")
        self.assertFalse(result["disproved"])

    def test_later_prover_can_discharge_same_unknown_goal(self):
        result = parse_wp_output(
            "[wp] [Unknown] typed_f_ensures (Qed)\n"
            "[wp] [Alt-Ergo] Goal typed_f_ensures : Valid (3ms)\n"
            "[wp] Proved goals: 1 / 1\n"
        )
        self.assertTrue(result["proven"])
        self.assertEqual(len(result["goals"]), 1)
        self.assertEqual(len(result["goal_events"]), 2)

    def test_wrapper_receives_only_translation_unit(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            marker, wrapper, unit = root / "args", root / "wrapper.py", root / "unit.c"
            marker_literal = repr(str(marker))
            wrapper.write_text(
                "import pathlib,sys\n"
                f"pathlib.Path({marker_literal}).write_text('\\n'.join(sys.argv[1:]))\n"
                "print('[wp] Proved goals: 1 / 1')\n",
                encoding="utf-8",
            )
            unit.write_text("int f(void) { return 0; }\n", encoding="utf-8")
            result = FramaCVerifier(command=f"python {wrapper}", timeout=10).verify(
                unit, "f", [root / "include"], root / "logs"
            )
            self.assertEqual(result["status"], "proved")
            self.assertEqual(marker.read_text(encoding="utf-8").splitlines(), [str(unit.resolve())])
            self.assertNotIn("-wp-rte", result["command"])
            self.assertFalse(result["function_selector_applied"])
            self.assertEqual(result["proof_scope"], "translation_unit")

    def test_shell_function_forwarding_arguments_preserves_policy_and_selects_function(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            marker, wrapper, unit = root / "args", root / "frama-c", root / "unit.c"
            wrapper.write_text(
                f"#!{sys.executable}\n"
                "import pathlib,sys\n"
                f"pathlib.Path({str(marker)!r}).write_text('\\n'.join(sys.argv[1:]))\n"
                "print('[wp] Proved goals: 1 / 1')\n", encoding="utf-8"
            )
            wrapper.chmod(0o755)
            startup = root / "startup"
            startup.write_text(
                f'function framac() {{\n  {wrapper} -wp -wp-rte -wp-prover qed "$@"\n}}\n',
                encoding="utf-8",
            )
            unit.write_text("int selected(void) { return 0; }\n", encoding="utf-8")
            with patch.dict(os.environ, {"CARINA_FRAMAC_STARTUP": str(startup), "CARINA_FRAMAC_CMD": ""}):
                verifier = FramaCVerifier(timeout=10)
                self.assertTrue(verifier.command.forwards_arguments)
                result = verifier.verify(unit, "selected", [root / "headers"], root / "logs")
            args = marker.read_text(encoding="utf-8").splitlines()
            self.assertEqual(args[:6], ["-wp", "-wp-rte", "-wp-prover", "qed", "-wp-fct", "selected"])
            self.assertEqual(args[-1], str(unit.resolve()))
            self.assertTrue(any(arg.startswith("-cpp-extra-args=") for arg in args))
            self.assertTrue(result["function_selector_applied"])
            self.assertEqual(result["selected_function"], "selected")
            self.assertEqual(result["proof_scope"], "function")

    def test_additional_units_are_forwarded_for_dependency_context(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            marker, wrapper = root / "args", root / "frama-c"
            unit, dependency = root / "unit.c", root / "dependency.c"
            wrapper.write_text(
                f"#!{sys.executable}\n"
                "import pathlib,sys\n"
                f"pathlib.Path({str(marker)!r}).write_text('\\n'.join(sys.argv[1:]))\n"
                "print('[wp] Proved goals: 1 / 1')\n", encoding="utf-8"
            )
            wrapper.chmod(0o755)
            startup = root / "startup"
            startup.write_text(f'function framac() {{\n  {wrapper} "$@"\n}}\n', encoding="utf-8")
            unit.write_text("int f(void) { return 0; }\n", encoding="utf-8")
            dependency.write_text("int helper(void) { return 1; }\n", encoding="utf-8")
            with patch.dict(os.environ, {"CARINA_FRAMAC_STARTUP": str(startup), "CARINA_FRAMAC_CMD": ""}):
                result = FramaCVerifier(timeout=10).verify(unit, "f", additional_units=[dependency], out_dir=root / "logs")
            self.assertEqual(result["status"], "proved")
            args = marker.read_text(encoding="utf-8").splitlines()
            self.assertEqual(args[-2:], [str(unit.resolve()), str(dependency.resolve())])

    def test_real_wrapper_does_not_include_other_function_failure(self):
        command = discover_command()
        if not command or not command.forwards_arguments:
            self.skipTest("no argument-forwarding Frama-C wrapper is installed")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            unit = root / "two_functions.c"
            unit.write_text(
                "/*@ assigns \\nothing; ensures \\result == 1; */\n"
                "int selected(void) { return 1; }\n"
                "/*@ assigns \\nothing; ensures \\result == 1; */\n"
                "int other(void) { return 0; }\n", encoding="utf-8"
            )
            verifier = FramaCVerifier(timeout=20)
            selected = verifier.verify(unit, "selected", [root / "include"], root / "logs")
            other = verifier.verify(unit, "other", [root / "include"], root / "logs")
            self.assertTrue(selected["proven"], selected)
            self.assertFalse(other["proven"], other)
            self.assertFalse(other["disproved"])
            self.assertGreater(other["counts"]["unknown"], 0)
            self.assertIn("-wp-prover qed", selected["command"])
            self.assertIn("-cpp-extra-args=", selected["command"])
            self.assertEqual(selected["selected_function"], "selected")
            self.assertNotEqual(selected["log"], other["log"])
