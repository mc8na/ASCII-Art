import http.client
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import zlib

import local_app


ROOT = Path(__file__).resolve().parents[1]


def chunk(kind, data):
    return (struct.pack(">I", len(data)) + kind + data +
            struct.pack(">I", zlib.crc32(kind + data)))


def png(width, height, orientation=None):
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    exif = (b"II\x2a\x00\x08\x00\x00\x00\x01\x00"
            b"\x12\x01\x03\x00\x01\x00\x00\x00" +
            struct.pack("<H", orientation or 1) + b"\x00\x00\x00\x00\x00\x00")
    pixels = (b"\x00" + b"\xff\x80\x00" * width) * height
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) +
            (chunk(b"eXIf", exif) if orientation else b"") +
            chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))


class LocalAppTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.build.cleanup)
        cls.converter = Path(cls.build.name) / "ppm-ascii"
        cls.jpeg = Path(cls.build.name) / "make-jpeg"
        cls.webp = Path(cls.build.name) / "make-webp"
        subprocess.run(["gcc", "-std=c11", "-Wall", "-Wextra", "-Wpedantic", "-Werror",
                        "-O2", "-o", str(cls.converter), str(ROOT / "ppm.c"), "-lpng",
                        "-ljpeg", "-lwebpdemux", "-lwebp", "-lexif", "-llcms2"], check=True)
        subprocess.run(["gcc", "-O2", "-o", str(cls.jpeg), str(ROOT / "tests/make_jpeg.c"),
                        "-ljpeg"], check=True)
        subprocess.run(["gcc", "-O2", "-o", str(cls.webp), str(ROOT / "tests/make_webp.c"),
                        "-lwebpmux", "-lwebp"], check=True)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.session = local_app.SessionDirectory(self.temp.name)
        self.addCleanup(self.session.close)
        self.images = local_app.ImageSession(self.session.path, self.converter)

    def add(self, data, name="image.png"):
        return self.images.add(io.BytesIO(data), name)

    def test_formats_are_detected_by_content_and_fully_decoded(self):
        jpeg = Path(self.temp.name) / "input.jpg"
        webp = Path(self.temp.name) / "input.webp"
        animated = Path(self.temp.name) / "animated.webp"
        subprocess.run([str(self.jpeg), str(jpeg), "gray", "7", "5", "baseline"], check=True)
        subprocess.run([str(self.webp), str(webp)], check=True)
        subprocess.run([str(self.webp), str(animated), "animated"], check=True)
        valid = [(png(3, 2), "image/png"), (jpeg.read_bytes(), "image/jpeg"),
                 (webp.read_bytes(), "image/webp"),
                 (b"P6\n2 1\n255\n" + b"\xff\x00\x00" * 2, "image/x-portable-pixmap")]
        for data, kind in valid:
            with self.subTest(kind=kind):
                image = self.add(data, "wrong-extension.bin")
                self.assertEqual(image["media_type"], kind)
        invalid = [b"not an image", b"P3\n1 1\n255\n0 0 0\n", b"P6\n7 5\n255\n",
                   png(3, 2)[:-15], jpeg.read_bytes()[:-10], animated.read_bytes()]
        before = set(self.session.path.iterdir())
        for data in invalid:
            with self.subTest(data=data[:16]):
                with self.assertRaises(ValueError):
                    self.add(data)
        self.assertEqual(set(self.session.path.iterdir()), before)

    def test_orientation_defaults_manual_override_and_independent_variants(self):
        first = self.add(png(3, 2, 6), "rotated.png")
        square = self.add(png(2, 2), "square.png")
        self.assertEqual(first["stored_dimensions"], (3, 2))
        self.assertEqual(first["effective_dimensions"], (2, 3))
        self.assertEqual(first["variant"]["page_orientation"], "portrait")
        self.assertEqual(square["variant"]["page_orientation"], "portrait")
        first_id = first["id"]
        first = self.images.update(first_id, False, "auto")
        self.assertEqual(first["effective_dimensions"], [3, 2])
        self.assertEqual(first["variant"]["page_orientation"], "landscape")
        first = self.images.update(first_id, False, "portrait")
        first = self.images.update(first_id, True, "portrait")
        first = self.images.update(first_id, False, "portrait")
        self.assertEqual(first["variant"]["page_orientation"], "portrait")
        first = self.images.update(first_id, False, "auto")
        self.assertEqual(first["variant"]["page_orientation"], "landscape")
        self.assertTrue(self.images.get(square["id"])["variant"]["auto_orient"])
        self.assertEqual(self.images.get(square["id"])["variant"]["orientation_mode"], "auto")
        with self.assertRaises(ValueError):
            self.images.update(first_id, "false", "auto")

    def test_all_exif_orientations_follow_effective_dimensions(self):
        for orientation in range(1, 9):
            with self.subTest(orientation=orientation):
                image = self.add(png(3, 2, orientation))
                self.assertEqual(image["effective_dimensions"],
                                 (2, 3) if orientation >= 5 else (3, 2))
                self.assertEqual(image["variant"]["page_orientation"],
                                 "portrait" if orientation >= 5 else "landscape")

    def test_http_intake_origin_protection_and_shutdown(self):
        server = local_app.AppServer(self.images)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request(method, path, body=None, headers=None):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            data = response.read()
            status = response.status
            connection.close()
            return status, json.loads(data)

        auth = {"X-Session-Token": server.token, "Origin": server.origin}
        self.assertEqual(request("GET", "/api/images")[0], 403)
        self.assertEqual(request("GET", "/api/images", headers={**auth, "Host": "evil.test"})[0], 403)
        self.assertEqual(request("POST", "/api/images", b"x",
                                 {**auth, "Origin": "https://evil.test"})[0], 403)
        self.assertEqual(request("POST", "/api/images", b"x",
                                 {"X-Session-Token": server.token})[0], 403)
        status, image = request("POST", "/api/images", png(3, 2, 6),
                                {**auth, "X-File-Name": "landscape.png"})
        self.assertEqual(status, 201)
        self.assertEqual(image["variant"]["page_orientation"], "portrait")
        status, listing = request("GET", "/api/images", headers=auth)
        self.assertEqual(status, 200)
        self.assertEqual(listing[0]["id"], image["id"])
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        connection.request("GET", f"/api/images/{image['id']}/source", headers=auth)
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "image/png")
        self.assertEqual(response.read(), png(3, 2, 6))
        connection.close()
        status, changed = request("POST", f"/api/images/{image['id']}/orientation",
                                  json.dumps({"auto_orient": False, "orientation_mode": "auto"}),
                                  auth)
        self.assertEqual(status, 200)
        self.assertEqual(changed["variant"]["page_orientation"], "landscape")
        self.assertEqual(request("POST", "/api/shutdown", b"", auth)[0], 200)
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())

    def test_stale_cleanup_leaves_active_and_unrelated_paths(self):
        active = self.session.path
        unrelated = self.session.root / ("session-" + "0" * 32)
        unrelated.mkdir()
        (unrelated / "important").write_text("leave me")
        link = self.session.root / ("session-" + "1" * 32)
        link.symlink_to(unrelated, target_is_directory=True)
        another = local_app.SessionDirectory(self.temp.name)
        self.assertTrue(active.exists())
        stale = another.path
        (stale / "upload").write_text("temporary")
        another.lock.close()
        another.lock = None
        after_crash = local_app.SessionDirectory(self.temp.name)
        self.addCleanup(after_crash.close)
        self.assertFalse(stale.exists())
        self.assertTrue(active.exists())
        self.assertEqual((unrelated / "important").read_text(), "leave me")
        self.assertTrue(link.is_symlink())
        session_path = after_crash.path
        after_crash.close()
        self.assertFalse(session_path.exists())

    def test_launcher_recovers_after_interruption_and_cleans_on_shutdown(self):
        launch = Path(self.temp.name) / "launch"
        launch.mkdir()
        shutil.copyfile(ROOT / "local_app.py", launch / "local_app.py")
        (launch / "ppm-ascii").symlink_to(self.converter)
        (launch / "web").symlink_to(ROOT / "web", target_is_directory=True)
        launch_tmp = Path(self.temp.name) / "launch-tmp"
        launch_tmp.mkdir()
        environment = os.environ.copy()
        environment["TMPDIR"] = str(launch_tmp)
        environment["PYTHONPATH"] = str(ROOT)

        def start():
            process = subprocess.Popen(
                [sys.executable, "-B", str(launch / "local_app.py"), "--no-browser"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environment,
            )
            self.addCleanup(stop, process)
            line = process.stdout.readline()
            self.assertTrue(line.startswith("Open http://127.0.0.1:"), line)
            origin, token = line.strip().removeprefix("Open ").split("/#")
            return process, origin, token

        def stop(process):
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=10)

        process, origin, token = start()
        connection = http.client.HTTPConnection(origin.removeprefix("http://"), timeout=5)
        connection.request("POST", "/api/images", body=png(3, 2),
                           headers={"Origin": origin, "X-Session-Token": token,
                                    "X-File-Name": "input.png"})
        response = connection.getresponse()
        self.assertEqual(response.status, 201, response.read())
        response.read()
        connection.close()
        session_root = launch_tmp / f"ascii-art-{os.getuid()}"
        old_sessions = [path for path in session_root.iterdir() if path.name.startswith("session-")]
        self.assertEqual(len(old_sessions), 1)
        process.kill()
        process.communicate(timeout=10)
        self.assertTrue(old_sessions[0].exists())
        process, origin, token = start()
        self.assertFalse(old_sessions[0].exists())
        connection = http.client.HTTPConnection(origin.removeprefix("http://"), timeout=5)
        connection.request("POST", "/api/shutdown", body=b"",
                           headers={"Origin": origin, "X-Session-Token": token})
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        response.read()
        connection.close()
        _, error = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0, error)
        self.assertFalse(any(path.name.startswith("session-") for path in session_root.iterdir()))


if __name__ == "__main__":
    unittest.main()
