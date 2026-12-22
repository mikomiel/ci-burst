"""The parallel test runner must not report success for a run that proved nothing."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RUNNER = Path(__file__).resolve().parents[1] / "scripts" / "run_tests.py"

PASSING = """import unittest

class Synthetic(unittest.TestCase):
    def test_one(self):
        pass

    @unittest.skip("synthetic")
    def test_two(self):
        pass
"""
FAILING = """import unittest

class Synthetic(unittest.TestCase):
    def test_one(self):
        self.fail("synthetic failure detail")
"""
# Exit 0 without a unittest summary: the exit code alone would call this a pass.
DYING = """import os
import unittest

class Synthetic(unittest.TestCase):
    def test_one(self):
        os._exit(0)
"""


def run(**modules: str) -> subprocess.CompletedProcess:
    with tempfile.TemporaryDirectory() as directory:
        for name, source in modules.items():
            Path(directory, f"{name}.py").write_text(source)
        return subprocess.run(
            [sys.executable, str(RUNNER), directory], capture_output=True, text=True, timeout=60
        )


class RunnerTests(unittest.TestCase):
    def test_passing_modules_are_summed(self) -> None:
        done = run(test_a=PASSING, test_b=PASSING)

        self.assertEqual(0, done.returncode, done.stdout)
        self.assertIn("Ran 4 tests from 2 modules", done.stdout)
        self.assertIn("2 skipped", done.stdout)

    def test_a_failing_module_fails_the_run_and_shows_its_output(self) -> None:
        done = run(test_a=FAILING, test_b=PASSING)

        self.assertEqual(1, done.returncode)
        self.assertIn("synthetic failure detail", done.stdout)
        self.assertIn("Ran 3 tests from 2 modules", done.stdout, "the other module still ran")
        self.assertIn("FAILED: test_a.py", done.stdout)

    def test_a_module_that_ends_without_a_summary_fails_the_run(self) -> None:
        done = run(test_a=DYING, test_b=PASSING)

        self.assertEqual(1, done.returncode, done.stdout)
        self.assertIn("FAILED: test_a.py", done.stdout)

    def test_the_code_under_test_comes_from_the_checkout_of_the_runner(self) -> None:
        # Another checkout in the working directory must not answer for this one.
        with tempfile.TemporaryDirectory() as elsewhere:
            Path(elsewhere, "ci_burst").mkdir()
            Path(elsewhere, "ci_burst", "__init__.py").write_text("raise ImportError('other checkout')\n")
            Path(elsewhere, "suite").mkdir()
            Path(elsewhere, "suite", "test_a.py").write_text("import ci_burst\n" + PASSING)
            done = subprocess.run(
                [sys.executable, str(RUNNER), "suite"], cwd=elsewhere, capture_output=True, text=True, timeout=60
            )

        self.assertEqual(0, done.returncode, done.stdout)

    def test_a_run_without_any_test_fails(self) -> None:
        for modules in ({}, {"test_a": "import unittest\n"}):
            with self.subTest(modules=modules):
                done = run(**modules)

                self.assertEqual(1, done.returncode, done.stdout)
                self.assertIn("Ran 0 tests", done.stdout)


if __name__ == "__main__":
    unittest.main()
