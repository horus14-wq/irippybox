"""The comparison counts every attempt and verifies repeated queries."""

import importlib.util
import os
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("benchmark", ROOT / "scripts/benchmark.py")
benchmark = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(benchmark)


class BenchmarkTests(unittest.TestCase):
    def test_direct_python_and_mcp_measure_the_same_verified_cells(self):
        binary = Path(os.getenv("IRIPPYBOX_BIN", ROOT / "target/debug/irippybox")).resolve()
        samples = [benchmark.trial("python", Path(sys.executable)),
                   benchmark.trial("irippybox", binary)]
        for sample in samples:
            self.assertTrue(sample["accepted"], sample)
            self.assertEqual(sample["calls"], 5)
            self.assertTrue(sample["duplicate_build_avoided"])
            self.assertGreater(sample["sent_bytes"], 0)
            self.assertGreater(sample["received_bytes"], sample["returned_text_bytes"])
            self.assertLess(sample["returned_text_bytes"], 1024)
            self.assertEqual(sample["cells"][-1]["output"].strip(), benchmark.EXPECTED)
            self.assertEqual(sample["cells"][-2]["output"], sample["cells"][-1]["output"])

    def test_zero_accepted_and_failed_attempts_are_counted(self):
        failed = benchmark.trial("python", Path("/missing/benchmark-interpreter"))
        self.assertFalse(failed["accepted"])
        self.assertIsNone(benchmark.summarize([failed])["cost_per_accepted"])
        passed = benchmark.trial("python", Path(sys.executable))
        report = benchmark.summarize([failed, passed])
        self.assertEqual(report["attempts"], 2)
        self.assertEqual(report["accepted"], 1)
        self.assertEqual(report["cost_per_accepted"]["total_ms"],
                         failed["total_ms"] + passed["total_ms"])

    def test_rejects_a_comparison_against_the_same_binary(self):
        executable = Path(sys.executable)
        with self.assertRaisesRegex(ValueError, "identical binaries"):
            benchmark.compare(1, executable, executable)


if __name__ == "__main__":
    unittest.main()
