#!/usr/bin/env python3
"""Adversarial healthcheck smoke tests: redirects, redaction, total deadline."""

import http.server
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[2]
CHECK = ROOT / "installer" / "healthcheck.py"
SECRET = "health-secret-token"
QUERY_SECRET = "signed-query-secret"
seen_authorization = []


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/redirect"):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.other_port}/steal")
            self.end_headers()
            return
        if self.path.startswith("/steal"):
            seen_authorization.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()
            return
        if self.path.startswith("/slow"):
            # Delay the status line/headers: urlopen cannot return a status yet.
            time.sleep(5)
            self.send_response(200)
            self.end_headers()
            return
        if self.headers.get("Authorization") == f"Token {SECRET}":
            self.send_response(200)
        else:
            self.send_response(401)
        self.end_headers()

    def log_message(self, *_args):
        pass


def server():
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def run(url, timeout="2", token=SECRET):
    env = dict(os.environ, OCS_HEALTH_URL=url, OCS_HEALTH_TIMEOUT=timeout,
               OCS_HEALTH_INTERVAL="1")
    if token is not None:
        env["OCS_HEALTH_TOKEN"] = token
    else:
        env.pop("OCS_HEALTH_TOKEN", None)
        env.pop("OCS_HEALTH_TOKEN_FILE", None)
    started = time.monotonic()
    result = subprocess.run([sys.executable, str(CHECK)], env=env,
                            capture_output=True, text=True, timeout=10)
    return result, time.monotonic() - started


def main():
    first, second = server(), server()
    first.other_port = second.server_port
    second.other_port = first.server_port
    try:
        base = f"http://127.0.0.1:{first.server_port}"
        result, _ = run(base + "/redirect")
        assert result.returncode == 1, result
        assert seen_authorization == [], seen_authorization
        print("PASS redirect is not followed and Authorization is not leaked")

        result, _ = run(base + "/ok?" + QUERY_SECRET)
        output = result.stdout + result.stderr
        assert result.returncode == 0, output
        assert QUERY_SECRET not in output, output
        print("PASS query secret is redacted from healthcheck output")

        result, elapsed = run(base + "/slow", timeout="1")
        assert result.returncode == 1, result
        assert elapsed < 3, elapsed
        print(f"PASS slow-drip response respects total deadline ({elapsed:.2f}s)")

        result, _ = run(base + "/ok", token=None)
        assert result.returncode == 2, result
        print("PASS missing credential is refused by default")
    finally:
        first.shutdown()
        second.shutdown()


if __name__ == "__main__":
    main()
