"""Start a packaged PhoneDrop, send it a file and check the zip. Usage: smoke_test.py PATH_TO_APP"""
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
    app = subprocess.Popen([sys.argv[1], "--no-browser", "--port", "18950", "--folder", folder],
                           stdout=subprocess.PIPE, text=True)
    watchdog = threading.Timer(60, app.kill)
    watchdog.start()
    try:
        port, pc_key = next(m.groups() for m in (re.search(r"localhost:(\d+)/pc#(\S+)", l) for l in app.stdout) if m)
        c = http.client.HTTPConnection("127.0.0.1", int(port), timeout=20)

        def call(method, path, key="", body=None):
            c.request(method, path, body, {"X-Key": key})
            r = c.getresponse()
            data = r.read()
            assert r.status == 200, (path, r.status, data[:200])
            return data

        assert b"Send files to your computer" in call("GET", "/")
        assert b"Open folder" in call("GET", "/pc")
        assert b"Copy picture" in call("GET", "/markup")
        assert len(call("GET", "/keepawake.mp4")) > 1000
        key = json.loads(call("GET", "/pc/qr?host=10.0.0.2", pc_key))["url"].split("k=")[1]
        data = os.urandom(3_000_000)
        batch = json.loads(call("POST", "/api/start", key, json.dumps({"files": [{"name": "a.jpg", "size": len(data)}]})))["id"]
        call("PUT", f"/api/chunk?b={batch}&i=0&o=0", key, data)
        for _ in range(100):
            status = json.loads(call("GET", f"/api/batch?b={batch}", key))
            if status["state"] == "done":
                break
            time.sleep(0.1)
        with zipfile.ZipFile(Path(folder) / status["zipName"]) as z:
            assert z.read("a.jpg") == data
        print("Packaged app works:", status["zipName"])
    finally:
        watchdog.cancel()
        app.kill()
        app.wait()
