#!/usr/bin/env python3
"""Integration test for curl-backed df-download.sh against a local HTTP server.

Simulates a CDN that returns 403 to Wget/* user agents and serves 206/200 to
curl, plus transient 503 responses.
"""
import hashlib
import http.server
import os
import subprocess
import tempfile
import threading

ROOT = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(ROOT, "df-download.sh")
PAYLOAD = b"digital foundry test video bytes " * 1000
EXPECTED_SHA = hashlib.sha256(PAYLOAD).hexdigest()


class ServerState:
    mode = "normal"
    count_503 = 0


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        ua = self.headers.get("User-Agent", "")
        if ua.startswith("Wget/"):
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if ServerState.mode == "503_once" and ServerState.count_503 < 1:
            ServerState.count_503 += 1
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if ServerState.mode == "403_always":
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        rng = self.headers.get("Range")
        start = 0
        if rng and rng.startswith("bytes="):
            start = int(rng.split("=")[1].split("-")[0])
        chunk = PAYLOAD[start:]
        self.send_response(206 if start else 200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Range", f"bytes {start}-{len(PAYLOAD)-1}/{len(PAYLOAD)}")
        self.send_header("Content-Length", str(len(chunk)))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        self.wfile.write(chunk)


def run_case(name, mode, args, queue_content=None):
    ServerState.mode = mode
    ServerState.count_503 = 0
    with tempfile.TemporaryDirectory() as tmp:
        dl = os.path.join(tmp, "downloads")
        os.makedirs(dl)
        queue = os.path.join(tmp, "queue")
        registry = os.path.join(tmp, "registry")
        if queue_content:
            with open(queue, "w") as f:
                f.write(queue_content)
        url = f"http://127.0.0.1:{PORT}/video.mp4?secure=abc%3Ddef%2C1234567890"
        env = dict(os.environ, DF_DOWNLOAD_DIR=dl, DF_QUEUE_FILE=queue,
                   DF_HASH_FILE=registry, DF_TIMEOUT="5", DF_RETRY_DELAY="0",
                   DF_RETRIES="2")
        cmd = [SCRIPT] + args + ([url] if args != ["--processor"] else [])
        p = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60)
        files = [(f, open(os.path.join(dl, f), "rb").read()) for f in os.listdir(dl)]
        print(f"[{name}] rc={p.returncode} files={[n for n, _ in files]}")
        if p.returncode != 0:
            print("  stdout:", p.stdout[-800:])
            print("  stderr:", p.stderr[-800:])
        return p, files


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
PORT = server.server_address[1]
threading.Thread(target=server.serve_forever, daemon=True).start()

try:
    # 1. Foreground mode with a Wget-blocked CDN
    p, files = run_case("foreground", "normal", ["-f"])
    assert p.returncode == 0, "foreground failed"
    assert len(files) == 1 and files[0][0] == "video.mp4"
    assert hashlib.sha256(files[0][1]).hexdigest() == EXPECTED_SHA
    assert files[0][1] == PAYLOAD

    # 2. Queue processor mode
    url = f"http://127.0.0.1:{PORT}/queued.mp4?secure=xyz"
    p, files = run_case("processor", "normal", ["--processor"], queue_content=url + "\n")
    assert p.returncode == 0, "processor failed"
    assert [n for n, _ in files] == ["queued.mp4"]
    assert files[0][1] == PAYLOAD

    # 3. Transient 503 is retried (once) then succeeds
    p, files = run_case("retry-503", "503_once", ["-f"])
    assert p.returncode == 0, "503 retry failed"
    assert "retrying" in p.stderr.lower(), "no retry logged"
    assert files[0][1] == PAYLOAD

    # 4. Permanent 403 does NOT retry (script logs failure but exits 0 overall)
    p, files = run_case("permanent-403", "403_always", ["-f"])
    assert "retrying" not in p.stderr.lower(), "403 should not be retried"
    assert "curl failed" in p.stderr.lower(), "403 error should be reported"
    assert files == [], "partial file should be removed"

    print("ALL TESTS PASSED")
finally:
    server.shutdown()
