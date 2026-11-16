"""Tests for the small public run surface."""
from pathlib import Path
import json
import tempfile
import unittest

from Carina_A.carina_a.pipeline import PipelineResult, write_report


class ReportTests(unittest.TestCase):
    def test_public_report_keeps_full_run_in_debug(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            debug_unit = out / ".debug" / "sut_snapshot" / "module.c"
            debug_log = out / ".debug" / "frama_logs" / "module.log"
            debug_unit.parent.mkdir(parents=True)
            debug_log.parent.mkdir(parents=True)
            header = out / "types.h"
            header.write_text("typedef unsigned int uint32_T;\n", encoding="utf-8")
            debug_unit.write_text(f'#include "{header}"\n/*@ assigns \\nothing; */\nint f(void) {{ return 0; }}\n', encoding="utf-8")
            debug_log.write_text("[wp] Proved goals: 1 / 1\n", encoding="utf-8")
            result = PipelineResult(
                metadata={"run_status": "complete", "sut": "input.c", "requirements": "req.md"},
                sources=[],
                intents=[{
                    "function_id": "module__f", "function_name": "f",
                    "purpose": "Returns the computed value.",
                    "implementation_observations": {"summary": "The implementation returns a local value."},
                    "interface": {"resolved_dependency_headers": [str(header)]},
                }],
                contracts=[{
                    "function_id": "module__f", "contract_status": "candidate_unverified",
                    "basis": "implementation_observations", "acsl": "ensures \\result == 0;",
                }],
                obligations=[], tests=[], findings=[], coverage={}, stages={},
                verification={"frama_c": {"results": {"module.c": {"functions": {
                    "module__f": {"status": "proved", "counts": {"proved": 1, "total": 1, "unknown": 0},
                                  "unit": str(debug_unit), "log": str(debug_log)}
                }}}}},
            )
            result_path, intent_path = write_report(result, out)
            summary = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertEqual(result_path.name, "result.json")
            self.assertTrue(intent_path.is_file())
            self.assertTrue((out / "verification.c").is_file())
            self.assertTrue((out / "verification.log").is_file())
            self.assertTrue((out / "dependencies" / "types.h").is_file())
            self.assertIn('#include "dependencies/types.h"', (out / "verification.c").read_text(encoding="utf-8"))
            self.assertTrue((out / ".debug" / "full_result.json").is_file())
            self.assertNotIn("contracts", summary)
            self.assertEqual(summary["functions"][0]["contract_status"], "candidate_unverified")
            self.assertEqual(summary["functions"][0]["verification"]["proved"], 1)


if __name__ == "__main__":
    unittest.main()
