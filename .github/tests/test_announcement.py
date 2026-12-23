"""Exercise the release verifier's real curl retries without contacting GitHub or ntfy."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Thread
from time import monotonic
import unittest


VERIFIER = Path(__file__).resolve().parents[1] / "scripts" / "verify-release.sh"
RELEASE = {
    "tag_name": "v1.2.3", "draft": False, "prerelease": False, "immutable": True,
    "assets": [{"name": "Relf.exe", "state": "uploaded", "size": 1, "digest": "sha256:" + "a" * 64}],
}


class RetryTest(unittest.TestCase):
    def test_recovery(self):
        self.check_retries(recover=True)

    def test_persistent(self):
        self.check_retries(recover=False)

    def check_retries(self, *, recover):
        bash = shutil.which("bash")
        self.assertIsNotNone(bash, "The announcement tests require Bash")
        requests = []

        class Publisher(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((monotonic(), self.path, self.headers.get("Authorization")))
                ready = recover and len(requests) == 4
                self.send_response(200 if ready else 403)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(RELEASE if ready else {"message": "Forbidden"}).encode())

        with HTTPServer(("127.0.0.1", 0), Publisher) as server, tempfile.TemporaryDirectory() as folder:
            env = dict(os.environ, GH_TOKEN="dummy", GITHUB_REPOSITORY="example/relf",
                       GITHUB_API_URL=f"http://127.0.0.1:{server.server_port}", NO_PROXY="127.0.0.1",
                       RUNNER_TEMP=Path(folder).as_posix())
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                result = subprocess.run([bash, VERIFIER.as_posix(), RELEASE["tag_name"]], env=env,
                                        capture_output=True, text=True, timeout=270)
            finally:
                server.shutdown()
                thread.join()

        self.assertEqual(len(requests), 4, result.stderr)
        for _, path, token in requests:
            self.assertEqual(path, "/repos/example/relf/releases/latest")
            self.assertEqual(token, "Bearer dummy")
        intervals = [round(b[0] - a[0], 2) for a, b in zip(requests, requests[1:])]
        print("Retry intervals in seconds:", intervals)
        for seconds in intervals:
            self.assertAlmostEqual(seconds, 60, delta=5)
        self.assertEqual(result.returncode, 0 if recover else 22, result.stderr)
