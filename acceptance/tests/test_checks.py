"""Fixture runs of mailsort's acceptance check scripts: each must pass on a correct fixture
and fail on a faulty one. Run from the repo root:
    python3 acceptance/tests/test_checks.py
acceptlib comes from tools' accept/lib, at $ACCEPT_LIB or ~/Workspace/tools/accept/lib."""

import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LIB = os.environ.get("ACCEPT_LIB", str(Path.home() / "Workspace/tools/accept/lib"))


class FakePrometheus:
    """Answers every query with the result list set in .result."""

    def __init__(self):
        self.result = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps({"status": "success",
                                   "data": {"resultType": "vector", "result": fake.result}})
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"


def run(cmd, env=None):
    e = dict(os.environ, PYTHONPATH=LIB, **(env or {}))
    p = subprocess.run(cmd, cwd=ROOT, env=e, capture_output=True, text=True, timeout=30)
    return p.returncode, p.stdout.strip()


def health(value):
    return [{"metric": {"container": "mailsort", "health": value, "host": "edwin"},
             "value": [0, "1"]}]


class HealthAnswers(unittest.TestCase):
    def setUp(self):
        self.prom = FakePrometheus()
        self.env = {"ACCEPT_PROMETHEUS": self.prom.url}

    def tearDown(self):
        self.prom.server.shutdown()

    def check(self):
        return run(["python3", "acceptance/checks/mailsort-health.py"], self.env)

    def test_healthy_passes(self):
        self.prom.result = health("healthy")
        self.assertEqual(self.check()[0], 0)

    def test_unhealthy_fails(self):
        self.prom.result = health("unhealthy")
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("unhealthy", out)

    def test_no_series_fails(self):
        self.prom.result = []
        self.assertEqual(self.check()[0], 1)


class LastRunRecent(unittest.TestCase):
    """A fake ssh on PATH prints what the in-container reader would: status and age."""

    def check(self, reply, code=0):
        with tempfile.TemporaryDirectory() as d:
            ssh = Path(d) / "ssh"
            ssh.write_text(f"#!/bin/bash\ncat >/dev/null\necho '{reply}'\nexit {code}\n")
            ssh.chmod(0o755)
            return run(["bash", "acceptance/checks/mailsort-last-run.sh"],
                       {"PATH": f"{d}:{os.environ['PATH']}"})

    def test_recent_completed_run_passes(self):
        self.assertEqual(self.check("completed 480")[0], 0)

    def test_failed_run_fails(self):
        code, out = self.check("failed 480")
        self.assertEqual(code, 1)
        self.assertIn("failed", out)

    def test_old_run_fails(self):
        code, out = self.check("completed 7200")
        self.assertEqual(code, 1)
        self.assertIn("7200", out)

    def test_no_run_fails(self):
        self.assertEqual(self.check("none -1")[0], 1)

    def test_health_not_answering_fails(self):
        self.assertEqual(self.check("", code=1)[0], 1)


if __name__ == "__main__":
    unittest.main()
