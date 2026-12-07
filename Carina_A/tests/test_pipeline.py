import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Carina_A.carina_a import pipeline


class _TimeoutClient:
    def __init__(self, *args, **kwargs):
        pass

    def complete_json(self, *args, **kwargs):
        raise TimeoutError("Kimi timeout in pipeline test")


class PipelineFailClosedTests(unittest.TestCase):
    def test_kimi_failure_stops_before_fallback_or_frama(self):
        carina_a = Path(__file__).resolve().parents[1]
        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as directory, patch.object(pipeline, "load_api_key", lambda: "configured"), patch.object(pipeline, "KimiClient", _TimeoutClient):
            result = pipeline.run_pipeline(
                carina_a / "example" / "example1" / "1.c",
                root / "dataset" / "analysis" / "requirements_readable.md",
                Path(directory),
                function_ids=["add"],
            )
        self.assertEqual(result.metadata["run_status"], "blocked")
        self.assertFalse(result.metadata["llm_complete"])
        self.assertEqual(result.intents, [])
        self.assertEqual(result.contracts, [])
        self.assertEqual(result.findings, [])
        self.assertEqual(result.verification["frama_c"]["status"], "not-run")
        self.assertEqual(result.stages["agent1"][0]["status"], "failed")

    def test_offline_argument_is_rejected(self):
        carina_a = Path(__file__).resolve().parents[1]
        root = Path(__file__).resolve().parents[2]
        with self.assertRaises(ValueError):
            pipeline.run_pipeline(carina_a / "example" / "example1" / "1.c", root / "dataset" / "analysis" / "requirements_readable.md", Path(tempfile.mkdtemp()), offline=True)


if __name__ == "__main__":
    unittest.main()
