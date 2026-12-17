#!/usr/bin/env python3
"""Local, session-only browser interface for image intake."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote
import webbrowser

from ascii_pdf import image_dimensions

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
MAX_UPLOAD = 50 * 1024 * 1024
MAX_PIXELS = 50_000_000
SESSION_NAME = re.compile(r"session-[0-9a-f]{32}\Z")
IMAGE_ID = re.compile(r"[0-9a-f]{32}\Z")


def open_lock(path, create=False):
    flags = os.O_RDWR | os.O_NOFOLLOW
    if create:
        flags |= os.O_CREAT
    fd = os.open(path, flags, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError(f"Not a regular lock file: {path}")
    return os.fdopen(fd, "r+")


class SessionDirectory:
    def __init__(self, base=None):
        self.root = Path(base or tempfile.gettempdir()) / f"ascii-art-{os.getuid()}"
        try:
            self.root.mkdir(mode=0o700)
        except FileExistsError:
            pass
        info = self.root.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise ValueError(f"Session root must be a private directory owned by you: {self.root}")
        self.lock = None
        with open_lock(self.root / ".root-lock", create=True) as root_lock:
            fcntl.flock(root_lock, fcntl.LOCK_EX)
            self._cleanup_stale()
            name = "session-" + secrets.token_hex(16)
            self.path = self.root / name
            self.path.mkdir(mode=0o700)
            try:
                self.lock = open_lock(self.path / ".lock", create=True)
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                (self.path / ".session").write_text(name, encoding="ascii")
            except BaseException:
                if self.lock:
                    self.lock.close()
                shutil.rmtree(self.path)
                raise

    def _cleanup_stale(self):
        for path in self.root.iterdir():
            if not SESSION_NAME.fullmatch(path.name) or not stat.S_ISDIR(path.lstat().st_mode):
                continue
            marker = path / ".session"
            try:
                if not stat.S_ISREG(marker.lstat().st_mode) or marker.read_text("ascii") != path.name:
                    continue
                with open_lock(path / ".lock") as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    shutil.rmtree(path)
            except (FileNotFoundError, UnicodeError):
                continue

    def close(self):
        if self.lock is None:
            return
        try:
            with open_lock(self.root / ".root-lock") as root_lock:
                fcntl.flock(root_lock, fcntl.LOCK_EX)
                shutil.rmtree(self.path)
        finally:
            self.lock.close()
            self.lock = None


def media_type(path):
    with path.open("rb") as source:
        header = source.read(12)
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image/webp"
    if header.startswith(b"P6"):
        return "image/x-portable-pixmap"
    raise ValueError("Unsupported image. Choose a PNG, JPEG, still WebP, or P6 PPM.")


def page_orientation(dimensions):
    return "landscape" if dimensions[0] > dimensions[1] else "portrait"


class ImageSession:
    def __init__(self, directory, converter):
        self.directory = Path(directory)
        self.converter = Path(converter)
        self.images = {}
        self.lock = threading.Lock()

    def add(self, source, name):
        image_id = secrets.token_hex(16)
        path = self.directory / (image_id + ".image")
        validation = self.directory / (image_id + ".txt")
        try:
            with path.open("xb") as target:
                shutil.copyfileobj(source, target, 1024 * 1024)
            kind = media_type(path)
            stored = image_dimensions(self.converter, path)
            if stored[0] * stored[1] > MAX_PIXELS:
                raise ValueError(f"Image exceeds the {MAX_PIXELS:,}-pixel intake limit.")
            oriented = image_dimensions(self.converter, path, auto_orient=True)
            env = os.environ.copy()
            env["TMPDIR"] = str(self.directory)
            try:
                result = subprocess.run(
                    [str(self.converter), str(path), str(validation), "0",
                     "--block-size", str(max(stored)), "--auto-orient"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=120, env=env,
                )
            except subprocess.TimeoutExpired as exc:
                raise ValueError("Image validation timed out after 120 seconds.") from exc
            if result.returncode:
                raise ValueError("Image could not be decoded: " +
                                 (result.stderr.strip() or "converter failed"))
            validation.unlink(missing_ok=True)
            variant = {
                "id": secrets.token_hex(16),
                "auto_orient": True,
                "orientation_mode": "auto",
                "page_orientation": page_orientation(oriented),
                "status": "not generated",
            }
            image = {
                "id": image_id, "name": name, "media_type": kind,
                "stored_dimensions": stored, "oriented_dimensions": oriented,
                "effective_dimensions": oriented, "variant": variant,
            }
            with self.lock:
                self.images[image_id] = image
            return image
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        finally:
            validation.unlink(missing_ok=True)

    def update(self, image_id, auto_orient, orientation_mode):
        if type(auto_orient) is not bool or orientation_mode not in ("auto", "portrait", "landscape"):
            raise ValueError("Invalid orientation settings.")
        with self.lock:
            image = self.images.get(image_id)
            if image is None:
                raise KeyError("Image not found.")
            variant = image["variant"]
            variant["auto_orient"] = auto_orient
            variant["orientation_mode"] = orientation_mode
            dimensions = image["oriented_dimensions" if auto_orient else "stored_dimensions"]
            image["effective_dimensions"] = dimensions
            variant["page_orientation"] = (
                page_orientation(dimensions) if orientation_mode == "auto" else orientation_mode
            )
            return json.loads(json.dumps(image))

    def get(self, image_id):
        with self.lock:
            image = self.images.get(image_id)
            return json.loads(json.dumps(image)) if image is not None else None

    def list_images(self):
        with self.lock:
            return json.loads(json.dumps(list(self.images.values())))


class AppServer(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, session):
        super().__init__(("127.0.0.1", 0), Handler)
        self.session = session
        self.token = secrets.token_urlsafe(32)
        self.origin = f"http://127.0.0.1:{self.server_port}"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def log_message(self, format, *args):
        pass

    def respond(self, status, body, content_type="application/json; charset=utf-8"):
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self'; style-src 'self'; "
                         "img-src 'self' blob:; connect-src 'self'; "
                         "base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(body)

    def json_response(self, status, data):
        self.respond(status, json.dumps(data).encode("utf-8"))

    def allowed_host(self):
        return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

    def authorized(self):
        origin = self.headers.get("Origin")
        token = self.headers.get("X-Session-Token", "")
        return (self.allowed_host() and (origin is None or origin == self.server.origin)
                and secrets.compare_digest(token.encode("utf-8"), self.server.token.encode("ascii")))

    def do_GET(self):
        if not self.allowed_host():
            self.json_response(403, {"error": "Invalid host."})
            return
        static = {"/": ("index.html", "text/html; charset=utf-8"),
                  "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                  "/style.css": ("style.css", "text/css; charset=utf-8")}
        if self.path in static:
            filename, kind = static[self.path]
            try:
                self.respond(200, (WEB / filename).read_bytes(), kind)
            except OSError as exc:
                self.json_response(500, {"error": f"Unable to read application files: {exc}"})
            return
        if self.path == "/api/images":
            if not self.authorized():
                self.json_response(403, {"error": "Unauthorized request."})
                return
            self.json_response(200, self.server.session.list_images())
            return
        match = re.fullmatch(r"/api/images/([0-9a-f]{32})/source", self.path)
        if match:
            if not self.authorized():
                self.json_response(403, {"error": "Unauthorized request."})
                return
            image = self.server.session.get(match.group(1))
            if image is None:
                self.json_response(404, {"error": "Image not found."})
                return
            try:
                data = (self.server.session.directory / (image["id"] + ".image")).read_bytes()
                self.respond(200, data, image["media_type"])
            except OSError as exc:
                self.json_response(500, {"error": f"Unable to read image: {exc}"})
            return
        self.json_response(404, {"error": "Not found."})

    def do_POST(self):
        if not self.authorized() or self.headers.get("Origin") != self.server.origin:
            self.close_connection = True
            self.json_response(403, {"error": "Unauthorized request."})
            return
        try:
            if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1:
                raise ValueError
            length = int(self.headers.get("Content-Length", ""))
            if length < 0:
                raise ValueError
        except ValueError:
            self.close_connection = True
            self.json_response(400, {"error": "A valid content length is required."})
            return
        limit = MAX_UPLOAD if self.path == "/api/images" else 4096
        if length > limit:
            self.close_connection = True
            self.json_response(413, {"error": f"File exceeds the {MAX_UPLOAD // (1024 * 1024)} MiB limit."})
            return
        try:
            if self.path == "/api/images":
                name = unquote(self.headers.get("X-File-Name", ""), errors="strict")
                if not name or len(name) > 255 or any(ord(char) < 32 or ord(char) == 127 for char in name):
                    raise ValueError("Invalid filename.")
                with tempfile.TemporaryFile(dir=self.server.session.directory) as upload:
                    remaining = length
                    while remaining:
                        chunk = self.rfile.read(min(remaining, 1024 * 1024))
                        if not chunk:
                            raise ValueError("Upload ended unexpectedly.")
                        upload.write(chunk)
                        remaining -= len(chunk)
                    upload.seek(0)
                    image = self.server.session.add(upload, name)
                self.json_response(201, image)
                return
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Request ended unexpectedly.")
            match = re.fullmatch(r"/api/images/([0-9a-f]{32})/orientation", self.path)
            if match:
                data = json.loads(body)
                if not isinstance(data, dict) or set(data) != {"auto_orient", "orientation_mode"}:
                    raise ValueError("Invalid orientation settings.")
                self.json_response(200, self.server.session.update(match.group(1), **data))
                return
            if self.path == "/api/shutdown":
                self.json_response(200, {"message": "Closing session."})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            self.json_response(404, {"error": "Not found."})
        except KeyError as exc:
            self.close_connection = True
            self.json_response(404, {"error": str(exc)})
        except (ValueError, UnicodeError) as exc:
            self.close_connection = True
            self.json_response(400, {"error": str(exc)})
        except (OSError, subprocess.SubprocessError) as exc:
            self.close_connection = True
            self.json_response(500, {"error": f"Local operation failed: {exc}"})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-browser", action="store_true", help="print the URL without opening a browser")
    args = parser.parse_args()
    converter = ROOT / "ppm-ascii"
    if not converter.is_file() or not os.access(converter, os.X_OK):
        print("Build the ppm-ascii converter first; see the build command in README.", file=sys.stderr)
        return 1
    directory = None
    server = None
    status = 0
    try:
        directory = SessionDirectory()
        server = AppServer(ImageSession(directory.path, converter))
        url = f"{server.origin}/#{server.token}"
        print(f"Open {url}\nUse Close session in the app, or press Ctrl-C to stop.", flush=True)
        if not args.no_browser and not webbrowser.open(url):
            print("Unable to open a browser automatically; open the URL above.", file=sys.stderr)
        def terminate(_signal, _frame):
            threading.Thread(target=server.shutdown, daemon=True).start()
        signal.signal(signal.SIGTERM, terminate)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError) as exc:
        print(f"Local app error: {exc}", file=sys.stderr)
        status = 1
    finally:
        if server is not None:
            server.server_close()
        if directory is not None:
            try:
                directory.close()
            except OSError as exc:
                print(f"Unable to clean session files: {exc}", file=sys.stderr)
                status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
