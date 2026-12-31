"""End-to-end tests against a real server on this computer. Run: python test_phonedrop.py"""
import http.client
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import phonedrop

phonedrop.SPARE = 0


class Phone:
    def __init__(self, app, key=None):
        self.app, self.key = app, key or app.phone_key
        self.local = threading.local()

    def call(self, method, path, body=None, headers=None):
        # One kept-open connection per thread, like a browser. Opening hundreds of short ones
        # makes Windows run into ports that are still closing (WinError 10048).
        c = getattr(self.local, "c", None)
        if c is None:
            c = self.local.c = http.client.HTTPConnection("127.0.0.1", self.app.port, timeout=20)
        c.request(method, path, body, {"X-Key": self.key, "User-Agent": "iPhone", **(headers or {})})
        r = c.getresponse()
        data = r.read()
        return r.status, json.loads(data) if "json" in r.getheader("Content-Type", "") else data

    def start(self, files):
        listing = [{"name": n, "size": len(d), "modified": 1700000000000} for n, d in files]
        status, body = self.call("POST", "/api/start", json.dumps({"files": listing}))
        assert status == 200, body
        return body["id"]

    def chunk(self, b, i, offset, data):
        return self.call("PUT", f"/api/chunk?b={b}&i={i}&o={offset}", data)

    def send(self, files, step=100_000):
        b = self.start(files)
        for i, (_, data) in enumerate(files):
            for o in range(0, len(data), step):
                status, body = self.chunk(b, i, o, data[o:o + step])
                assert status == 200, body
        return self.wait(b)

    def wait(self, b):
        for _ in range(400):
            s = self.call("GET", f"/api/batch?b={b}")[1]
            if s["state"] == "done":
                return s
            time.sleep(0.02)
        raise AssertionError("zip never finished")


class Transfers(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="phonedrop-test-"))
        self.server, self.app = phonedrop.make_server(self.root, 18899)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.phone, self.pc = Phone(self.app), Phone(self.app, self.app.pc_key)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.root, ignore_errors=True)

    def unzip(self, status):
        with zipfile.ZipFile(self.root / status["zipName"]) as z:
            return {i.filename: (z.read(i), i) for i in z.infolist()}

    def test_round_trip_leaves_only_the_zip(self):
        photo, text = os.urandom(700_000), b"hello world " * 50_000
        s = self.phone.send([("IMG_1.HEIC", photo), ("notes.txt", text), ("empty.txt", b""), ("Señal 🎵.mp3", photo[:9])])
        got = self.unzip(s)
        self.assertEqual({k: v[0] for k, v in got.items()},
                         {"IMG_1.HEIC": photo, "notes.txt": text, "empty.txt": b"", "Señal 🎵.mp3": photo[:9]})
        self.assertEqual([p.name for p in self.root.iterdir()], [s["zipName"]])
        self.assertEqual(got["IMG_1.HEIC"][1].compress_type, zipfile.ZIP_STORED)
        self.assertLess(got["notes.txt"][1].compress_size, len(text) / 50)
        self.assertEqual(got["IMG_1.HEIC"][1].date_time[0], 2023)

    def test_names_are_safe_and_unique(self):
        names = ["../../evil.txt", "..\\evil.txt", "a.jpg", "A.JPG", "a.jpg", "CON.txt", "x?.png", "..", "end. "]
        s = self.phone.send([(n, bytes([i]) * 5) for i, n in enumerate(names)])
        self.assertEqual(list(self.unzip(s)), ["evil.txt", "evil (2).txt", "a.jpg", "A (2).JPG", "a (3).jpg",
                                               "_CON.txt", "x_.png", "file", "end"])
        self.assertEqual(len(list(self.root.iterdir())), 1)
        self.assertFalse((self.root.parent / "evil.txt").exists())

    def test_resume_after_connection_drops_mid_chunk(self):
        data = os.urandom(300_000)
        b = self.phone.start([("v.mp4", data)])
        self.assertEqual(self.phone.chunk(b, 0, 0, data[:100_000])[1]["received"], 100_000)
        with socket.create_connection(("127.0.0.1", self.app.port)) as s:  # half a chunk, then gone
            s.sendall((f"PUT /api/chunk?b={b}&i=0&o=100000 HTTP/1.1\r\nHost: x\r\nX-Key: {self.app.phone_key}\r\n"
                       "Content-Length: 100000\r\n\r\n").encode() + data[100_000:150_000])
        time.sleep(0.1)
        # The phone never saw the reply to its first chunk, so it sends it again.
        self.assertEqual(self.phone.chunk(b, 0, 0, data[:100_000]), (409, {"received": 100_000, "error": "Out of step"}))
        self.phone.chunk(b, 0, 100_000, data[100_000:])
        self.assertEqual(self.unzip(self.phone.wait(b))["v.mp4"][0], data)

    def test_repeat_of_last_chunk_is_harmless(self):
        b = self.phone.start([("a", b"12345")])
        self.phone.chunk(b, 0, 0, b"12345")
        self.phone.wait(b)
        self.assertEqual(self.phone.chunk(b, 0, 0, b"12345")[1]["received"], 5)

    def test_computer_can_finish_early(self):
        b = self.phone.start([("whole", b"abc"), ("half", b"abcdef"), ("never", b"x")])
        self.phone.chunk(b, 0, 0, b"abc")
        self.phone.chunk(b, 1, 0, b"abc")
        self.assertEqual(self.phone.call("POST", f"/pc/finish?b={b}")[0], 403)
        self.assertEqual(self.pc.call("POST", f"/pc/finish?b={b}")[0], 200)
        s = self.phone.wait(b)
        self.assertEqual((s["done"], s["skipped"], list(self.unzip(s))), (1, 2, ["whole"]))
        self.assertEqual(self.phone.chunk(b, 1, 3, b"def")[0], 410)
        self.assertEqual(len(list(self.root.iterdir())), 1)

    def test_unreadable_file_is_skipped(self):
        b = self.phone.start([("bad", b"abc"), ("good", b"ok")])
        self.phone.call("POST", f"/api/skip?b={b}&i=0")
        self.phone.chunk(b, 1, 0, b"ok")
        self.assertEqual(list(self.unzip(self.phone.wait(b))), ["good"])

    def test_originals_survive_a_bad_zip(self):
        with mock.patch.object(phonedrop.zipfile.ZipFile, "infolist", return_value=[]):
            s = self.phone.send([("a.txt", b"precious")])
        self.assertEqual(s["zipName"], "")
        self.assertIn("left unzipped", s["message"])
        self.assertEqual([p.name for p in self.root.rglob("*") if p.is_file()], ["a.txt"])

    def test_originals_survive_a_full_disk(self):
        b = self.phone.start([("a.txt", b"precious")])
        with mock.patch.object(phonedrop, "SPARE", 2**60):
            self.phone.chunk(b, 0, 0, b"precious")
            s = self.phone.wait(b)
        self.assertIn("free space", s["message"])
        self.assertEqual((self.root / s["name"] / "a.txt").read_bytes(), b"precious")

    def test_locked_file_does_not_strand_the_transfer(self):
        real, calls = os.replace, []
        def locked(src, dst):
            calls.append(src)
            if len(calls) <= 10:  # longer than one round of retries
                raise PermissionError(13, "in use")
            real(src, dst)
        b = self.phone.start([("a.txt", b"precious")])
        with mock.patch.object(phonedrop.os, "replace", locked), mock.patch.object(phonedrop.time, "sleep"):
            self.assertEqual(self.phone.chunk(b, 0, 0, b"precious")[0], 507)
            self.assertEqual(self.phone.chunk(b, 0, 0, b"precious")[0], 200)
        self.assertEqual(self.unzip(self.phone.wait(b))["a.txt"][0], b"precious")

    def test_refusals(self):
        self.assertEqual(Phone(self.app, "wrong").call("POST", "/api/start", "{}")[0], 403)
        self.assertEqual(self.phone.call("GET", "/pc/state")[0], 403)
        self.assertEqual(self.phone.call("GET", "/phonedrop.py")[0], 404)
        for bad in ("[]", "{", '{"files":[]}', '{"files":[{"name":"a","size":-1}]}', '{"files":[1]}'):
            self.assertEqual(self.phone.call("POST", "/api/start", bad)[0], 400, bad)
        huge = json.dumps({"files": [{"name": "a", "size": 10**18}]})
        self.assertEqual(self.phone.call("POST", "/api/start", huge)[0], 507)
        b = self.phone.start([("a", b"abc")])
        self.assertEqual(self.phone.chunk(b, 0, 0, b"abcd")[0], 400)
        self.assertEqual(self.phone.chunk(b, 7, 0, b"a")[0], 400)
        self.assertEqual(self.pc.call("GET", "/pc/qr?host=a/b")[0], 400)

    def test_repeated_start_is_one_transfer(self):
        body = json.dumps({"token": "t1", "files": [{"name": "a", "size": 3}]})
        first, again = (self.phone.call("POST", "/api/start", body)[1]["id"] for _ in range(2))
        other = self.phone.call("POST", "/api/start", body.replace("t1", "t2"))[1]["id"]
        self.assertEqual(first, again)
        self.assertNotEqual(first, other)

    def test_code_survives_long_waits_and_restarts(self):
        path = self.root / "key.json"
        key, now = phonedrop.Settings(path).phone_key(), time.time()
        with mock.patch.object(phonedrop.time, "time", return_value=now + 23 * 3600):
            self.assertEqual(phonedrop.Settings(path).phone_key(), key)
            self.assertEqual(self.phone.call("POST", "/api/start", '{"files":[{"name":"a","size":3}]}')[0], 200)
        with mock.patch.object(phonedrop.time, "time", return_value=now + 25 * 3600):
            self.assertNotEqual(phonedrop.Settings(path).phone_key(), key)
        path.write_text("damaged")
        self.assertRegex(phonedrop.Settings(path).phone_key(), r"^[\w-]{12}$")

    def test_clicking_a_location_opens_it(self):
        s = self.phone.send([("a.txt", b"abc")])
        with mock.patch.object(phonedrop, "show_in_file_manager") as show:
            self.assertEqual(self.phone.call("POST", "/pc/open")[0], 403)
            self.assertEqual(self.pc.call("POST", "/pc/open")[0], 200)
            self.assertEqual(self.pc.call("POST", f"/pc/open?b={s['id']}")[0], 200)
            self.assertEqual([c.args[0] for c in show.call_args_list],
                             [self.root.resolve(), self.root.resolve() / s["zipName"]])
            (self.root / s["zipName"]).unlink()
            self.assertEqual(self.pc.call("POST", f"/pc/open?b={s['id']}")[0], 410)

    def test_changing_the_folder(self):
        def post(url, **body):
            return self.pc.call("POST", url, json.dumps(body))
        self.app.settings = phonedrop.Settings(self.root / "settings.json")
        running = self.phone.start([("early.txt", b"abc")])
        status, listing = post("/pc/new-folder", path=str(self.root), name="Ho\u0142iday pics")
        self.assertEqual((status, listing["folders"]), (200, []))
        new = Path(listing["path"])
        self.assertEqual(post("/pc/folder", path=str(new)), (200, {"folder": str(new), "remembered": True}))
        self.assertIn("Ho\u0142iday pics", [f["name"] for f in post("/pc/folders", path=str(self.root))[1]["folders"]])

        late = self.phone.send([("late.txt", b"abc")])
        self.assertTrue((new / late["zipName"]).exists())
        self.phone.chunk(running, 0, 0, b"abc")  # a transfer under way stays where it started
        self.assertTrue((self.root / self.phone.wait(running)["zipName"]).exists())
        with mock.patch.object(phonedrop, "show_in_file_manager") as show:
            self.pc.call("POST", f"/pc/open?b={running}")
        self.assertEqual(show.call_args.args[0].parent, self.root.resolve())

        remembered = phonedrop.Settings(self.root / "settings.json")
        self.assertEqual(remembered.folder(), new)
        shutil.rmtree(new)
        self.assertEqual(remembered.folder(), phonedrop.default_folder())

        for path, body in [("/pc/folder", {"path": "relative"}), ("/pc/folder", {"path": ""}), ("/pc/folder", {"path": "a\0b"}),
                           ("/pc/new-folder", {"path": str(self.root), "name": "../up"}),
                           ("/pc/new-folder", {"path": str(self.root), "name": ".."})]:
            self.assertEqual(post(path, **body)[0], 400, body)
        self.assertEqual(post("/pc/folders", path=str(self.root / "missing"))[0], 404)
        self.assertEqual(post("/pc/folder", path=str(self.root / "missing"))[0], 403)
        for path in ("/pc/folders", "/pc/new-folder", "/pc/folder"):
            self.assertEqual(self.phone.call("POST", path, "{}")[0], 403)

    def test_pictures_can_be_marked_up(self):
        photo = os.urandom(50_000)
        s = self.phone.send([("notes.txt", b"abc"), ("part.JPG", photo)])
        b = s["id"]
        self.assertEqual(s["pictures"], 1)
        self.assertEqual(self.pc.call("GET", f"/pc/pictures?b={b}")[1], [{"i": 1, "name": "part.JPG"}])
        self.assertEqual(self.pc.call("GET", f"/pc/picture?b={b}&i=1"), (200, photo))
        self.assertEqual(self.pc.call("GET", f"/pc/picture?b={b}&i=0")[0], 404)
        self.assertEqual(self.phone.call("GET", f"/pc/picture?b={b}&i=1")[0], 403)

        png = b"\x89PNG\r\n\x1a\n" + b"x" * 100
        paths = [Path(self.pc.call("POST", "/pc/marked?name=..%2Fpart.JPG", png)[1]["path"]) for _ in range(2)]
        self.assertEqual([p.name for p in paths], ["part marked.png", "part marked (2).png"])
        self.assertEqual({p.parent for p in paths}, {(self.root / "Marked up").resolve()})
        self.assertEqual(paths[0].read_bytes(), png)
        self.assertEqual(self.pc.call("POST", "/pc/marked?name=a", b"<html>")[0], 400)
        with mock.patch.object(phonedrop, "show_in_file_manager") as show:
            self.assertEqual(self.pc.call("POST", "/pc/open?m=1")[0], 200)
            self.assertEqual(self.pc.call("POST", "/pc/open?m=9")[0], 404)
        show.assert_called_once_with(paths[1])
        (self.root / s["zipName"]).unlink()
        self.assertEqual(self.pc.call("GET", f"/pc/picture?b={b}&i=1")[0], 410)

    def test_video_ranges(self):
        status, data = self.phone.call("GET", "/keepawake.mp4", headers={"Range": "bytes=0-1"})
        self.assertEqual((status, len(data)), (206, 2))

    def test_two_phones_at_once(self):
        data = [os.urandom(2_000_000) for _ in range(4)]
        out = [None] * 4
        def run(i):
            out[i] = self.phone.send([("same.bin", data[i])])
        threads = [threading.Thread(target=run, args=(i,)) for i in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len({s["zipName"] for s in out}), 4)
        for s, d in zip(out, data):
            self.assertEqual(self.unzip(s)["same.bin"][0], d)


class QrCode(unittest.TestCase):
    def test_decodes(self):
        try:
            import cv2
            import numpy as np
        except ImportError:
            self.skipTest("OpenCV is not installed")
        import secrets
        failed = []
        texts = ["hi"] + [f"http://{h}:8899/?k={secrets.token_urlsafe(9)}"
                          for h in ("10.0.0.2", "192.168.100.200", "a-rather-long-computer-name.local", "x" * 60) for _ in range(20)]
        for text in texts:
            m = np.array(phonedrop.qr_matrix(text))
            m = np.where(np.pad(m, 4), 0, 255).astype("uint8")
            # OpenCV's reader is unreliable at any one size, so try several.
            if not any(cv2.QRCodeDetector().detectAndDecode(m.repeat(s, 0).repeat(s, 1))[0] == text
                       for s in (3, 5, 8, 11)):
                failed.append(text)
        # At any size it misses about 1 in 700, and just as many made by OpenCV itself.
        self.assertLessEqual(len(failed), 2, failed)


if __name__ == "__main__":
    unittest.main()
