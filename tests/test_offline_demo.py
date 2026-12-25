"""The offline demo runs from a checkout without boto3, a credential or a network."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

DEMO = Path(__file__).resolve().parents[1] / "examples" / "offline_demo.py"
# -S hides site-packages, so boto3 cannot be imported. The hook refuses each connection.
RUN = """
import runpy, sys
def hook(event, args):
    if event in ("socket.connect", "socket.getaddrinfo"):
        raise RuntimeError(event)
sys.addaudithook(hook)
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


class OfflineDemoTests(unittest.TestCase):
    def test_shows_the_decisions_and_writes_the_page(self):
        with tempfile.TemporaryDirectory() as directory:
            done = subprocess.run(
                [sys.executable, "-S", "-c", RUN, str(DEMO), directory],
                cwd=directory, env={}, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            page = Path(directory, "report.html").read_text(encoding="utf-8")
        parts = ("invented data", "decision: would_launch", "launch_count: 2", "decision: launched", "decision: wait", "slot_busy")
        position = 0
        for part in parts:
            position = done.stdout.find(part, position)
            self.assertNotEqual(position, -1, part)
        self.assertIn("2 of 2 workers in use", page)


if __name__ == "__main__":
    unittest.main()
