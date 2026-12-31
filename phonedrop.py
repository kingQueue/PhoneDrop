"""PhoneDrop: scan a QR code, send files from a phone to this computer over Wi-Fi, get a zip.

Only the Python standard library is used (3.8+), so there is nothing to install.
"""
import argparse
import json
import os
import re
import secrets
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
import zipfile
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
MAX_CHUNK = 8 * 1024 * 1024
MAX_JSON = 8 * 1024 * 1024
MAX_FILES = 20000
MAX_PICTURE = 150 * 1024 * 1024
PICTURES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif", ".heic", ".heif"}
CODE_HOURS = 24  # a restart within this time keeps the same QR code
SPARE = 200 * 1024 * 1024  # disk space that is always left free
COPY = 1024 * 1024


# ---------------------------------------------------------------- QR code

def _rs_remainder(data, count):
    """Reed-Solomon error correction bytes over GF(256), polynomial 0x11D."""
    def mul(a, b):
        r = 0
        while b:
            if b & 1:
                r ^= a
            a = (a << 1) ^ (0x11D if a & 0x80 else 0)
            b >>= 1
        return r

    gen, root = [1], 1
    for _ in range(count):
        nxt = gen + [0]
        for i, g in enumerate(gen):
            nxt[i + 1] ^= mul(g, root)
        gen, root = nxt, mul(root, 2)
    rem = [0] * count
    for byte in data:
        factor = byte ^ rem.pop(0)
        rem.append(0)
        for i in range(count):
            rem[i] ^= mul(gen[i + 1], factor)
    return rem


MASKS = (lambda x, y: (x + y) % 2, lambda x, y: y % 2, lambda x, y: x % 3, lambda x, y: (x + y) % 3,
         lambda x, y: (x // 3 + y // 2) % 2, lambda x, y: x * y % 2 + x * y % 3,
         lambda x, y: (x * y % 2 + x * y % 3) % 2, lambda x, y: ((x + y) % 2 + x * y % 3) % 2)


def _penalty(grid):
    """How hard a code is to scan, by the four rules of the QR standard."""
    n, score = len(grid), 0
    rows = ["".join("1" if c else "0" for c in row) for row in grid]
    for line in rows + ["".join(col) for col in zip(*rows)]:
        score += sum(len(run[0]) - 2 for run in re.finditer(r"0{5,}|1{5,}", line))
        score += 40 * len(re.findall(r"(?=10111010000|00001011101)", line))
    score += 3 * sum(grid[y][x] == grid[y][x + 1] == grid[y + 1][x] == grid[y + 1][x + 1]
                     for y in range(n - 1) for x in range(n - 1))
    return score + 10 * int(abs(sum(map(sum, grid)) * 20 / n ** 2 - 10))


def qr_matrix(text):
    """The clearest of the eight allowed drawings of a QR code, as rows of booleans."""
    return min((_draw(text, mask) for mask in range(8)), key=_penalty)


def _draw(text, mask):
    """QR code, versions 1-5, error correction level L, byte mode."""
    raw = text.encode()
    for version, (cap, ecc) in enumerate([(19, 7), (34, 10), (55, 15), (80, 20), (108, 26)], 1):
        if len(raw) + 2 <= cap:
            break
    else:
        raise ValueError("Address is too long for the QR code")

    bits = "0100" + format(len(raw), "08b") + "".join(format(b, "08b") for b in raw) + "0000"
    data = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    pad = (0xEC, 0x11)
    data += [pad[i % 2] for i in range(cap - len(data))]
    stream = "".join(format(b, "08b") for b in data + _rs_remainder(data, ecc))

    n = 17 + 4 * version
    grid = [[None] * n for _ in range(n)]

    def square(cx, cy, radius, light):
        for y in range(cy - radius, cy + radius + 1):
            for x in range(cx - radius, cx + radius + 1):
                if 0 <= x < n and 0 <= y < n:
                    grid[y][x] = max(abs(x - cx), abs(y - cy)) not in light

    for cx, cy in ((3, 3), (n - 4, 3), (3, n - 4)):
        square(cx, cy, 4, (2, 4))
    if version > 1:
        square(n - 7, n - 7, 2, (1,))
    for i in range(8, n - 8):
        grid[6][i] = grid[i][6] = i % 2 == 0

    fmt = (1 << 3) | mask
    rem = fmt
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    fmt = ((fmt << 10) | rem) ^ 0x5412
    first = [(8, y) for y in (0, 1, 2, 3, 4, 5, 7, 8)] + [(x, 8) for x in (7, 5, 4, 3, 2, 1, 0)]
    second = [(n - 1 - i, 8) for i in range(8)] + [(8, n - 7 + i) for i in range(7)]
    for i in range(15):
        for x, y in (first[i], second[i]):
            grid[y][x] = bool(fmt >> i & 1)
    grid[n - 8][8] = True

    pos, upward = 0, True
    right = n - 1
    while right > 0:
        if right == 6:
            right = 5
        for step in range(n):
            y = n - 1 - step if upward else step
            for x in (right, right - 1):
                if grid[y][x] is None:
                    bit = pos < len(stream) and stream[pos] == "1"
                    pos += 1
                    grid[y][x] = bit ^ (MASKS[mask](x, y) == 0)
        upward = not upward
        right -= 2
    return grid


def qr_svg(text):
    grid = qr_matrix(text)
    size = len(grid) + 8
    path = "".join(f"M{x + 4} {y + 4}h1v1h-1z"
                   for y, row in enumerate(grid) for x, on in enumerate(row) if on)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" role="img" '
            f'aria-label="QR code" shape-rendering="crispEdges"><path fill="#fff" '
            f'd="M0 0h{size}v{size}H0z"/><path fill="#000" d="{path}"/></svg>')


# ---------------------------------------------------------------- this computer

def is_chromebook():
    return Path("/dev/.cros_milestone").exists() or Path("/mnt/chromeos").exists()


def default_folder():
    shared = Path("/mnt/chromeos/MyFiles/Downloads")  # visible when shared with Linux
    base = shared if os.access(shared, os.W_OK) else Path.home() / "Downloads"
    return base / "PhoneDrop"


def lan_addresses():
    found = []
    try:  # picks the outgoing network card; a UDP connect sends nothing
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            found.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        found += [a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
    except OSError:
        pass
    return [a for a in dict.fromkeys(found) if not a.startswith(("127.", "169.254.", "0."))]


def keep_computer_awake():
    """Stop idle sleep while PhoneDrop runs. Must be called from the main thread on Windows."""
    try:
        if sys.platform == "win32":
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
        elif sys.platform == "darwin":
            subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
    except Exception:
        pass  # a convenience only


def show_in_file_manager(path):
    """Open a folder, or open the folder a file is in with the file selected."""
    if sys.platform == "win32":
        if path.is_dir():
            os.startfile(path)
        else:  # Explorer needs exactly this quoting; file names cannot contain quotes
            subprocess.Popen(f'explorer /select,"{path}"')
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)] if path.is_dir() else ["open", "-R", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path if path.is_dir() else path.parent)])


# ---------------------------------------------------------------- transfers

def safe_name(name, taken):
    """A file name that is valid on Windows, macOS and Linux and not used yet."""
    name = re.split(r"[\\/]", str(name))[-1]
    name = "".join("_" if c in '<>:"|?*' or not c.isprintable() else c for c in name)
    name = name.strip().rstrip(". ") or "file"
    stem, ext = os.path.splitext(name)
    stem, ext = stem[:120], ext[:20]
    if re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)", stem.split(".")[0].strip()):
        stem = "_" + stem
    candidate, n = stem + ext, 2
    while candidate.lower() in taken:
        candidate, n = f"{stem} ({n}){ext}", n + 1
    taken.add(candidate.lower())
    return candidate


def patiently(action, *args):
    """Antivirus programs lock new files for a moment on Windows, so try more than once."""
    for attempt in range(8):
        try:
            return action(*args)
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(0.05 * 2 ** attempt / 2)


def shrinks(path):
    """Compress samples: photos, videos and music barely shrink, so store those as they are."""
    size = path.stat().st_size
    before = after = 0
    with open(path, "rb") as f:
        for part in range(4):
            f.seek(size * part // 4)
            sample = f.read(256 * 1024)
            before += len(sample)
            after += len(zlib.compress(sample, 6))
    return before > 0 and after < before * 0.97


class Refused(Exception):
    def __init__(self, status, message, **extra):
        super().__init__(message)
        self.status = status
        self.body = dict(extra, error=message)


class Batch:
    """One press of Send on a phone: a folder of files that becomes one zip."""

    def __init__(self, root, device, files):
        self.id = secrets.token_urlsafe(9)
        self.device = device
        self.lock = threading.RLock()
        self.state = "receiving"  # receiving, zipping, done
        self.message = ""
        self.zip_name = ""
        self.zip_size = 0
        self.zipped = 0
        self.last_seen = time.time()

        stamp = time.strftime("%Y-%m-%d %H-%M-%S")
        self.name, n = f"{device} {stamp}", 2
        while (root / self.name).exists() or (root / (self.name + ".zip")).exists():
            self.name, n = f"{device} {stamp} ({n})", n + 1
        self.root = root
        self.dir = root / self.name
        self.dir.mkdir(parents=True)

        taken = set()
        self.files = []
        for i, f in enumerate(files):
            item = {"path": self.dir / safe_name(f["name"], taken),
                    "part": self.dir / f".{i}.phonedrop-part",
                    "size": f["size"], "modified": f["modified"], "received": 0, "state": "waiting"}
            self.files.append(item)
            if item["size"] == 0:
                item["part"].touch()
                self._complete(item)
        self._zip_if_all_settled()

    @property
    def size(self):
        return sum(f["size"] for f in self.files if f["state"] != "skipped")

    def write(self, index, offset, data):
        with self.lock:
            self.last_seen = time.time()
            item = self._item(index)
            if item["state"] == "done" or offset != item["received"]:
                raise Refused(409, "Out of step", received=item["received"])
            if self.state != "receiving" or item["state"] == "skipped":
                raise Refused(410, "This transfer was finished on the computer.")
            if offset + len(data) > item["size"]:
                raise Refused(400, "More data than expected")
            try:
                with open(item["part"], "ab") as f:
                    f.truncate(offset)  # drop leftovers of a write that failed half way
                    f.write(data)
                if offset + len(data) == item["size"]:
                    self._complete(item)
            except OSError as e:
                raise Refused(507, f"The computer could not save the file: {e.strerror}")
            item["received"] += len(data)
            if item["state"] == "done":
                self._zip_if_all_settled()
            else:
                item["state"] = "receiving"
            return item["received"]

    def skip(self, index):
        with self.lock:
            item = self._item(index)
            if self.state == "receiving" and item["state"] != "done":
                self._drop(item)
                self._zip_if_all_settled()

    def finish_early(self):
        """Give up on files that have not fully arrived and zip the ones that have."""
        with self.lock:
            if self.state == "receiving":
                for item in self.files:
                    if item["state"] != "done":
                        self._drop(item)
                self._zip_if_all_settled()

    def _item(self, index):
        if not 0 <= index < len(self.files):
            raise Refused(400, "Unknown file")
        return self.files[index]

    def _drop(self, item):
        item["state"] = "skipped"
        try:
            patiently(item["part"].unlink)
        except OSError:
            pass

    def _complete(self, item):
        patiently(os.replace, item["part"], item["path"])
        item["state"] = "done"
        if item["modified"] > 0:
            try:
                os.utime(item["path"], (item["modified"], item["modified"]))
            except (OSError, OverflowError, ValueError):
                pass

    def _zip_if_all_settled(self):
        if self.state == "receiving" and all(f["state"] in ("done", "skipped") for f in self.files):
            self.state = "zipping"
            threading.Thread(target=self._zip, daemon=True).start()

    def _zip(self):
        kept = [f for f in self.files if f["state"] == "done"]
        target = self.root / (self.name + ".zip")
        temp = self.root / (self.name + ".zip.phonedrop-part")
        try:
            if not kept:
                self.dir.rmdir()
                self.message = "No files arrived."
                return
            if shutil.disk_usage(self.root).free < self.size + SPARE:
                self.message = "Not enough free space to make the zip, so the files were left unzipped."
                return
            with zipfile.ZipFile(temp, "w", zipfile.ZIP_DEFLATED) as z:
                for f in kept:
                    info = zipfile.ZipInfo.from_file(f["path"], f["path"].name, strict_timestamps=False)
                    info.compress_type = zipfile.ZIP_DEFLATED if shrinks(f["path"]) else zipfile.ZIP_STORED
                    with open(f["path"], "rb") as src, z.open(info, "w", force_zip64=f["size"] > 2**30) as dst:
                        while True:
                            block = src.read(COPY)
                            if not block:
                                break
                            dst.write(block)
                            self.zipped += len(block) / 2
            # Read the whole zip back before deleting anything.
            with zipfile.ZipFile(temp) as z:
                if len(z.infolist()) != len(kept):
                    raise zipfile.BadZipFile("files are missing from the zip")
                for info in z.infolist():
                    with z.open(info) as src:  # raises BadZipFile when a checksum is wrong
                        while True:
                            block = src.read(COPY)
                            if not block:
                                break
                            self.zipped += len(block) / 2
            patiently(os.replace, temp, target)
            self.zip_size = target.stat().st_size
            self.zip_name = target.name
        except Exception as e:
            self.message = f"The zip could not be made, so the files were left unzipped. ({e})"
            try:
                temp.unlink()
            except OSError:
                pass
        else:
            try:
                for f in kept:
                    patiently(f["path"].unlink)
                patiently(self.dir.rmdir)
            except OSError:
                self.message = "The zip is ready, but some unzipped originals could not be removed."
        finally:
            self.state = "done"

    def pictures(self):
        if self.state != "done":
            return []
        return [{"i": i, "name": f["path"].name} for i, f in enumerate(self.files)
                if f["state"] == "done" and f["path"].suffix.lower() in PICTURES and f["size"] <= MAX_PICTURE]

    def picture(self, index):
        """The bytes of a received picture, read from the zip or from the unzipped files."""
        if index not in [p["i"] for p in self.pictures()]:
            raise Refused(404, "That picture is not available.")
        path = self.files[index]["path"]
        try:
            if not self.zip_name:
                return path.read_bytes()
            with zipfile.ZipFile(self.root / self.zip_name) as z:
                return z.read(path.name)
        except (OSError, KeyError, zipfile.BadZipFile):
            raise Refused(410, "The zip with this picture was moved, renamed or deleted.")

    def status(self):
        with self.lock:
            size = self.size
            count = lambda s: sum(f["state"] == s for f in self.files)
            return {"id": self.id, "name": self.name, "device": self.device, "state": self.state,
                    "files": len(self.files), "done": count("done"), "skipped": count("skipped"),
                    "size": size,
                    "received": sum(f["received"] for f in self.files if f["state"] != "skipped"),
                    "zipped": min(1, self.zipped / size) if size else 1,
                    "zipName": self.zip_name, "zipSize": self.zip_size, "message": self.message, "pictures": len(self.pictures()),
                    "quiet": self.state == "receiving" and time.time() - self.last_seen > 15}


class Settings:
    """What is remembered between runs: the QR code's key and the chosen folder."""

    def __init__(self, path):
        self.path = path
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            self.data = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            self.data = {}

    def save(self, **changes):
        self.data.update(changes)
        try:
            self.path.touch(mode=0o600)
            self.path.write_text(json.dumps(self.data), encoding="utf-8")
            return True
        except OSError:
            return False  # still used until PhoneDrop closes

    def phone_key(self):
        """Never expires while PhoneDrop runs, and is reused after a restart."""
        key, made = self.data.get("key"), self.data.get("made")
        if (isinstance(key, str) and re.fullmatch(r"[\w-]{12}", key) and isinstance(made, (int, float))
                and 0 <= time.time() - made < CODE_HOURS * 3600):
            return key
        key = secrets.token_urlsafe(9)
        self.save(key=key, made=time.time())
        return key

    def folder(self):
        """The chosen folder, or the usual one when that is gone, such as an unplugged drive."""
        saved = self.data.get("folder")
        try:
            if isinstance(saved, str) and Path(saved).is_dir():
                return Path(saved)
        except (OSError, ValueError):
            pass
        return default_folder()


def full_path(text):
    text = str(text or "").strip().strip('"')
    try:
        path = Path(text).expanduser()
        if text and path.is_absolute():
            return Path(os.path.normpath(path))
    except (RuntimeError, ValueError):
        pass
    raise Refused(400, "Type the full location, for example " +
                  ("C:\\Users\\you\\Pictures" if os.name == "nt" else "/home/you/Pictures"))


def places():
    """Shortcuts offered in the folder picker."""
    home = Path.home()
    found = [(n, home / n) for n in ("Downloads", "Desktop", "Documents", "Pictures", "Videos", "Movies", "Music")]
    found.insert(0, ("Home", home))
    if sys.platform == "win32":
        import ctypes
        drives = ctypes.windll.kernel32.GetLogicalDrives()
        found += [(f"{chr(65 + i)}: drive", Path(f"{chr(65 + i)}:\\")) for i in range(26) if drives >> i & 1]
    else:
        found += [("Drives", Path("/Volumes")), ("Chromebook files", Path("/mnt/chromeos/MyFiles"))]
    # Drives are not probed: an empty card reader or a sleeping disk can take seconds to answer.
    return [{"name": n, "path": str(p)} for n, p in found if n.endswith(" drive") or p.is_dir()]


def list_folders(path):
    def visible(entry):
        if entry.name.startswith((".", "$")):
            return False
        try:
            return entry.is_dir() and not getattr(entry.stat(), "st_file_attributes", 0) & 2  # 2: hidden
        except OSError:
            return False
    try:
        with os.scandir(path) as entries:
            names = sorted((e.name for e in entries if visible(e)), key=str.lower)
    except FileNotFoundError:
        raise Refused(404, "That folder does not exist.")
    except NotADirectoryError:
        raise Refused(400, "That is a file, not a folder.")
    except (OSError, ValueError):
        raise Refused(403, "That folder cannot be opened.")
    return {"path": str(path), "parent": "" if path.parent == path else str(path.parent),
            "folders": [{"name": n, "path": str(path / n)} for n in names], "places": places()}


class App:
    def __init__(self, folder, phone_key=None, settings=None):
        self.settings = settings
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.phone_key = phone_key or secrets.token_urlsafe(9)
        self.pc_key = secrets.token_urlsafe(18)
        self.batches = {}
        self.marked = []  # pictures saved from the markup page
        self.started = {}  # the phone's own id for a transfer, so a repeated request is harmless
        self.lock = threading.Lock()
        self.port = 0

    def start(self, body, agent):
        files = body.get("files")
        if not isinstance(files, list) or not 0 < len(files) <= MAX_FILES:
            raise Refused(400, "Choose at least one file.")
        clean = []
        try:
            for f in files:
                size = int(f["size"])
                if size < 0:
                    raise ValueError
                clean.append({"name": f["name"], "size": size,
                              "modified": float(f.get("modified") or 0) / 1000})
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            raise Refused(400, "The file list was not understood.")
        token = str(body.get("token") or "")[:64]
        with self.lock:
            if token in self.started:
                return self.started[token]
            pending = sum(b.size - b.status()["received"]
                          for b in self.batches.values() if b.state == "receiving")
            try:
                self.folder.mkdir(parents=True, exist_ok=True)
                free = shutil.disk_usage(self.folder).free - SPARE - pending
            except OSError:
                raise Refused(507, "The folder chosen on the computer is not available. Choose another one there.")
            if sum(f["size"] for f in clean) > free:
                raise Refused(507, "The computer does not have enough free space for these files.")
            device = next((d for d in ("iPhone", "iPad", "Android") if d in agent), "Phone")
            batch = Batch(self.folder, device, clean)
            self.batches[batch.id] = batch
            if token:
                self.started[token] = batch
        return batch

    def choose_folder(self, path):
        """Use another folder for transfers that start from now on."""
        try:
            with tempfile.TemporaryFile(dir=path):
                pass
        except OSError:
            raise Refused(403, "PhoneDrop cannot save files in that folder. Choose another one.")
        with self.lock:
            self.folder = path
        return self.settings.save(folder=str(path)) if self.settings else False

    def save_marked(self, name, data):
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise Refused(400, "That is not a PNG picture.")
        folder = self.folder / "Marked up"
        with self.lock:
            try:
                folder.mkdir(parents=True, exist_ok=True)
                taken = {p.name.lower() for p in folder.iterdir()}
                path = folder / safe_name(f"{Path(safe_name(name, set())).stem} marked.png", taken)
                path.write_bytes(data)
            except OSError as e:
                raise Refused(507, f"The picture could not be saved: {e.strerror}")
            self.marked.append(path.resolve())
            return {"path": str(self.marked[-1]), "m": len(self.marked) - 1}

    def batch(self, batch_id):
        try:
            return self.batches[batch_id]
        except KeyError:
            raise Refused(410, "This transfer is no longer open.")


# ---------------------------------------------------------------- web server

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30  # frees the thread when a phone vanishes
    app = None

    def log_message(self, *args):
        pass

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def _handle(self, method):
        url = urlsplit(self.path)
        self.query = {k: v[0] for k, v in parse_qs(url.query).items()}
        self.unread = True
        try:
            self._route(method, url.path)
        except Refused as e:
            self._json(e.body, e.status)
        except (ConnectionError, socket.timeout):
            self.close_connection = True

    def _route(self, method, path):
        app = self.app
        if method == "GET" and path == "/":
            return self._file("phone.html", "text/html; charset=utf-8")
        if method == "GET" and path == "/pc":
            return self._file("pc.html", "text/html; charset=utf-8")
        if method == "GET" and path == "/markup":
            return self._file("markup.html", "text/html; charset=utf-8")
        if method == "GET" and path == "/keepawake.mp4":
            return self._file("keepawake.mp4", "video/mp4")

        key = self.headers.get("X-Key", "")
        if path.startswith("/api/"):
            if not secrets.compare_digest(key.encode(), app.phone_key.encode()):
                raise Refused(403, "The computer is showing a new code. Scan it again to continue.")
            if (method, path) == ("POST", "/api/start"):
                batch = app.start(self._read_json(), self.headers.get("User-Agent", ""))
                return self._json(batch.status())
            batch = app.batch(self.query.get("b", ""))
            if (method, path) == ("GET", "/api/batch"):
                return self._json(batch.status())
            if (method, path) == ("PUT", "/api/chunk"):
                index, offset = self._number("i"), self._number("o")
                return self._json({"received": batch.write(index, offset, self._body(MAX_CHUNK))})
            if (method, path) == ("POST", "/api/skip"):
                batch.skip(self._number("i"))
                return self._json({})

        if path.startswith("/pc/"):
            if not secrets.compare_digest(key.encode(), app.pc_key.encode()):
                raise Refused(403, "Open this page from the PhoneDrop window.")
            if (method, path) == ("GET", "/pc/state"):
                return self._json({"folder": str(app.folder), "addresses": lan_addresses(),
                                   "chromebook": is_chromebook(), "port": app.port,
                                   "batches": [b.status() for b in reversed(list(app.batches.values()))]})
            if (method, path) == ("GET", "/pc/qr"):
                host = self.query.get("host", "")
                if not re.fullmatch(r"[A-Za-z0-9.-]{1,60}", host):
                    raise Refused(400, "That address does not look right.")
                link = f"http://{host}:{app.port}/?k={app.phone_key}"
                return self._json({"url": link, "svg": qr_svg(link)})
            if (method, path) == ("POST", "/pc/open"):
                path = app.folder.resolve()
                if "b" in self.query:
                    batch = app.batch(self.query["b"])
                    path = batch.root.resolve() / (batch.zip_name or batch.name)
                if "m" in self.query:
                    index = self._number("m")
                    if not 0 <= index < len(app.marked):
                        raise Refused(404, "That picture is not available.")
                    path = app.marked[index]
                if not path.exists():
                    raise Refused(410, "It is no longer there. It may have been moved, renamed or deleted.")
                try:
                    show_in_file_manager(path)
                except OSError as e:
                    raise Refused(500, f"The file manager could not be opened: {e}")
                return self._json({})
            if (method, path) == ("GET", "/pc/pictures"):
                return self._json(app.batch(self.query.get("b", "")).pictures())
            if (method, path) == ("GET", "/pc/picture"):
                data = app.batch(self.query.get("b", "")).picture(self._number("i"))
                return self._send(200, "application/octet-stream", data)
            if (method, path) == ("POST", "/pc/marked"):
                return self._json(app.save_marked(self.query.get("name", "picture"), self._body(MAX_PICTURE)))
            if (method, path) == ("POST", "/pc/folders"):
                asked = self._read_json().get("path")
                return self._json(list_folders(full_path(asked) if asked else app.folder.resolve()))
            if (method, path) == ("POST", "/pc/new-folder"):
                body = self._read_json()
                name = str(body.get("name") or "").strip()
                if not name or safe_name(name, set()) != name:
                    raise Refused(400, "That name cannot be used for a folder.")
                new = full_path(body.get("path")) / name
                try:
                    new.mkdir()
                except FileExistsError:
                    raise Refused(409, "There is already something with that name here.")
                except OSError:
                    raise Refused(403, "A folder cannot be made here.")
                return self._json(list_folders(new))
            if (method, path) == ("POST", "/pc/folder"):
                chosen = full_path(self._read_json().get("path"))
                remembered = app.choose_folder(chosen)
                return self._json({"folder": str(chosen), "remembered": remembered})
            if (method, path) == ("POST", "/pc/finish"):
                app.batch(self.query.get("b", "")).finish_early()
                return self._json({})
        raise Refused(404, "Not found")

    def _number(self, name):
        try:
            return int(self.query[name])
        except (KeyError, ValueError):
            raise Refused(400, "Bad request")

    def _body(self, limit):
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise Refused(411, "Length required")
        if not 0 <= length <= limit:
            raise Refused(413, "Too large")
        data = self.rfile.read(length)
        if len(data) != length:
            raise ConnectionError("phone disconnected")
        self.unread = False
        return data

    def _read_json(self):
        try:
            body = json.loads(self._body(MAX_JSON))
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise Refused(400, "Bad request")
        return body

    def _json(self, body, status=200):
        self._send(status, "application/json", json.dumps(body).encode())

    def _file(self, name, kind):
        data = (HERE / name).read_bytes()
        # Safari only plays video from servers that answer byte ranges.
        m = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        if m and int(m[1]) < len(data):
            start = int(m[1])
            end = min(int(m[2] or len(data) - 1), len(data) - 1)
            return self._send(206, kind, data[start:end + 1],
                              {"Content-Range": f"bytes {start}-{end}/{len(data)}"})
        self._send(200, kind, data)

    def _send(self, status, kind, data, extra=None):
        # An unread request body would be mistaken for the next request.
        if self.unread and self.headers.get("Content-Length", "0") != "0":
            self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Accept-Ranges", "bytes")
        if self.close_connection:
            self.send_header("Connection", "close")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows, address reuse would let two copies share one port.
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)  # skips a slow reverse DNS lookup
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], (ConnectionError, socket.timeout)):
            super().handle_error(request, client_address)


def make_server(folder, port, tries=10, phone_key=None, settings=None):
    app = App(folder, phone_key, settings)
    handler = type("BoundHandler", (Handler,), {"app": app})
    for candidate in range(port, port + tries):
        try:
            server = Server(("0.0.0.0", candidate), handler)
            break
        except OSError:
            if candidate == port + tries - 1:
                raise
    app.port = server.server_port
    return server, app


def prepare_packaged_app():
    """Adjustments for the downloadable versions built with PyInstaller."""
    if sys.platform.startswith("linux"):  # let xdg-open use the system's own libraries
        original = os.environ.pop("LD_LIBRARY_PATH_ORIG", None)
        os.environ.pop("LD_LIBRARY_PATH", None)
        if original:
            os.environ["LD_LIBRARY_PATH"] = original


def main():
    p = argparse.ArgumentParser(description="Send files from a phone to this computer with a QR code.")
    p.add_argument("--folder", help="where to save this time (default: the folder chosen on the page)")
    p.add_argument("--port", type=int, default=8899)
    p.add_argument("--no-browser", action="store_true", help="do not open the page automatically")
    args = p.parse_args()

    if getattr(sys, "frozen", False):
        prepare_packaged_app()
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    settings = Settings(Path.home() / ".phonedrop.json")
    try:
        server, app = make_server(args.folder or settings.folder(), args.port, phone_key=settings.phone_key(), settings=settings)
    except OSError as e:
        print(f"\n  PhoneDrop could not start: {e}")
        if sys.stdin and sys.stdin.isatty():
            input("  Press Enter to close.")  # keeps a double-clicked window readable
        sys.exit(1)
    keep_computer_awake()
    page = f"http://localhost:{app.port}/pc#{app.pc_key}"
    print(f"\n  PhoneDrop is running. The QR code is on this page:\n\n  {page}\n\n"
          f"  Files are saved in {app.folder}\n  Close this window or press Ctrl+C to stop.\n", flush=True)
    if not args.no_browser:
        webbrowser.open(page)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        busy = [b.name for b in app.batches.values() if b.state != "done"]
        if busy:
            print("  Stopped before these were finished; what arrived is in their folders:", ", ".join(busy))


if __name__ == "__main__":
    main()
