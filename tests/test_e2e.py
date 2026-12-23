"""A complete shift in a real sandbox, driven through the CLI. Enable with NIGHTSHIFT_E2E=1.
By default the sandbox is Docker on this computer. With NIGHTSHIFT_E2E_CONTEXT=<kube context>
it is a pod in that cluster (CI uses a kind cluster)."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
IMAGE = os.environ.get("NIGHTSHIFT_E2E_IMAGE", "python:3.12")
CONTEXT = os.environ.get("NIGHTSHIFT_E2E_CONTEXT")


@unittest.skipUnless(os.environ.get("NIGHTSHIFT_E2E"), "set NIGHTSHIFT_E2E=1 to run (needs Docker)")
class DemoShift(unittest.TestCase):
    def cli(self, *args, cwd=None):
        env = dict(os.environ, NIGHTSHIFT_HOME=self.home, PYTHONPATH=str(REPO), NO_COLOR="1")
        proc = subprocess.run([sys.executable, "-m", "nightshift"] + list(args), env=env, cwd=cwd,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out = proc.stdout.decode()
        self.assertEqual(proc.returncode, 0, out)
        return out

    def test_demo_shift_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.home = tmp
            on = "local"
            if CONTEXT:
                on = "e2e"
                self.cli("cluster", "add", on, "--context", CONTEXT, "--namespace", "nightshift-e2e", "--create-namespace",
                         "--cpu", "1", "--memory", "1g", "--storage", "1g")
            out = self.cli("demo", "--on", on, "--image", IMAGE)
            repo = [l.split(":", 1)[1].strip() for l in out.splitlines() if "Demo repository" in l][0]
            deadline = time.time() + 600
            while True:
                st = json.loads(self.cli("status", "--json"))
                if st["status"] in ("succeeded", "failed", "stalled", "out_of_budget", "lost"):
                    break
                self.assertLess(time.time(), deadline, "shift did not finish in time")
                time.sleep(3)
            self.assertEqual(st["status"], "succeeded", self.cli("logs"))
            self.assertEqual(st["iteration"], 3)
            report = Path(self.cli("report").strip())
            self.assertIn("Goal achieved", report.read_text())
            self.assertIn("Fetched 3 commit(s)", self.cli("pull", cwd=repo))
            subprocess.run(["git", "merge", "-q", st["branch"]], cwd=repo, check=True)
            subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"], cwd=repo, check=True)
            self.cli("rm", st["id"])
            self.assertEqual(json.loads(self.cli("ls", "--json")), [])


if __name__ == "__main__":
    unittest.main()
