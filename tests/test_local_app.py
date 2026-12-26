import copy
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
import time
import unittest
from unittest import mock
import zipfile
import zlib

import local_app
from tests.native_build import converter_flags, pkg_config_flags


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


def png_dimensions(data):
    if data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        raise ValueError("Invalid PNG")
    return struct.unpack(">II", data[16:24])


class LocalAppTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.build.cleanup)
        cls.converter = Path(cls.build.name) / "ppm-ascii"
        cls.jpeg = Path(cls.build.name) / "make-jpeg"
        cls.webp = Path(cls.build.name) / "make-webp"
        native_flags = converter_flags()
        subprocess.run(["gcc", "-std=c11", "-Wall", "-Wextra", "-Wpedantic", "-Werror",
                        "-O2", "-o", str(cls.converter), str(ROOT / "ppm.c"), *native_flags], check=True)
        jpeg_flags = pkg_config_flags("libjpeg") or ["-ljpeg"]
        subprocess.run(["gcc", "-O2", "-o", str(cls.jpeg), str(ROOT / "tests/make_jpeg.c"),
                        *jpeg_flags], check=True)
        webp_flags = pkg_config_flags("libwebpmux", "libwebp") or ["-lwebpmux", "-lwebp"]
        subprocess.run(["gcc", "-O2", "-o", str(cls.webp), str(ROOT / "tests/make_webp.c"),
                        *webp_flags], check=True)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.session = local_app.SessionDirectory(self.temp.name)
        self.addCleanup(self.session.close)
        self.images = local_app.ImageSession(self.session.path, self.converter)

    def add(self, data, name="image.png"):
        return self.images.add(io.BytesIO(data), name)

    def test_image_removal_cleans_only_its_source_and_caches(self):
        image = self.add(png(3, 2), "removed.png")
        other = self.add(png(2, 2), "kept.png")
        source = self.session.path / f"{image['id']}.image"
        thumbnail = list(self.images.source_thumbnail_directory.glob(f"{image['id']}-*.png"))
        decoded = list(self.images.decoded_source_directory.glob(f"{image['id']}-*.ppm"))
        preview = local_app.PreviewQueue(self.images).cache_path("a" * 64)
        preview.write_bytes(b"shared preview")
        self.assertTrue(thumbnail)
        self.assertTrue(decoded)
        self.assertEqual(self.images.remove_image(image["id"]), {"removed": True})
        self.assertIsNone(self.images.get(image["id"]))
        self.assertFalse(source.exists())
        self.assertTrue(all(not path.exists() for path in thumbnail + decoded))
        self.assertTrue((self.session.path / f"{other['id']}.image").exists())
        self.assertEqual(preview.read_bytes(), b"shared preview")
        with self.assertRaises(KeyError):
            self.images.remove_image(image["id"])
        with self.assertRaises(KeyError):
            self.images.remove_image("../outside")

    def test_image_removal_rejects_active_jobs(self):
        image = self.add(png(3, 2))
        queue = local_app.ConversionQueue(self.images)
        for status in ("queued", "running", "cancel_requested"):
            with self.subTest(status=status):
                queue.jobs["job"] = {"image_id": image["id"], "status": status}
                with self.assertRaises(ValueError):
                    queue.remove_image(image["id"])
                self.assertIsNotNone(self.images.get(image["id"]))
        queue.jobs["job"]["status"] = "completed"
        queue.remove_image(image["id"])
        self.assertIn("job", queue.jobs)

    def test_queue_rechecks_images_before_enqueuing(self):
        image = self.add(png(3, 2))
        queue = local_app.ConversionQueue(self.images)
        with mock.patch.object(self.images, "collision_report", return_value={"conflicts": []}), \
             mock.patch.object(self.images, "list_images", return_value=[image]):
            queue.remove_image(image["id"])
            with self.assertRaisesRegex(ValueError, "deleted"):
                queue.start()
        self.assertEqual(queue.snapshot(), [])

    def test_image_delete_http_auth_missing_conflict_and_completed_job(self):
        image = self.add(png(3, 2), "removed.png")
        server = local_app.AppServer(self.images)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        auth = {"X-Session-Token": server.token, "Origin": server.origin}

        def delete(image_id, headers=None):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            connection.request("DELETE", f"/api/images/{image_id}", headers=headers or {})
            response = connection.getresponse()
            data = json.loads(response.read())
            connection.close()
            return response.status, data

        self.assertEqual(delete(image["id"])[0], 403)
        self.assertEqual(delete(image["id"], {**auth, "Origin": "https://evil.test"})[0], 403)
        self.assertEqual(delete("0" * 32, auth)[0], 404)
        pdf = self.session.path / "completed.pdf"
        pdf.write_bytes(b"%PDF-test")
        server.queue.jobs["job"] = {
            "id": "job", "image_id": image["id"], "status": "running", "output": str(pdf),
        }
        server.queue.order.append("job")
        self.assertEqual(delete(image["id"], auth)[0], 409)
        self.assertIsNotNone(self.images.get(image["id"]))
        server.queue.jobs["job"]["status"] = "completed"
        self.assertEqual(delete(image["id"], auth), (200, {"removed": True}))
        self.assertTrue(pdf.exists())
        self.assertEqual(server.queue.snapshot()[0]["status"], "completed")
        self.assertEqual(delete(image["id"], auth)[0], 404)

    def test_frontend_image_deletion_and_variant_controls_contract(self):
        app = (ROOT / "web/app.js").read_text()
        rows = app[app.index("function renderImages()"):app.index("function render(options = {})")]
        deletion = app[app.index("async function deleteImage("):app.index("function renderImages()")]
        render = app[app.index("function render(options = {})"):app.index("async function addFiles")]
        self.assertIn('discard.className = "job-discard image-discard"', rows)
        self.assertIn('discard.setAttribute("aria-label", `Delete ${image.name}`)', rows)
        self.assertIn('discard.title = `Delete ${image.name}`', rows)
        self.assertIn('discard.append(trashIcon())', rows)
        self.assertIn('row.append(button, discard)', rows)
        self.assertIn('deleteImage(image, discard)', rows)
        self.assertIn('confirm(`Delete ${image.name} and its ${count}', deletion)
        self.assertIn('request(`/api/images/${image.id}`, { method: "DELETE" })', deletion)
        self.assertIn('URL.revokeObjectURL(thumbnail)', deletion)
        self.assertIn('asciiPreviewStates.delete(variant.id)', deletion)
        self.assertIn('appliedSettings.delete(variant.id)', deletion)
        self.assertIn('URL.revokeObjectURL(url)', deletion)
        self.assertIn('message(`Unable to delete ${image.name}: ${error.message}`)', deletion)
        self.assertIn('$("remove-variant").disabled = !image || (image.variants?.length || 1) <= 1', render)

    def test_frontend_remove_variant_state_tracks_selection_and_variant_count(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js is unavailable for frontend behavior test")
        app = (ROOT / "web/app.js").read_text()
        render = app[app.index("function render(options = {})"):app.index("async function addFiles")]
        subprocess.run([node, "-e", """
const assert = require('assert');
const controls = new Map();
function element() {
    return { classList: { toggle() {} }, replaceChildren() {}, append() {}, removeAttribute() {} };
}
function $(id) { if (!controls.has(id)) controls.set(id, element()); return controls.get(id); }
const document = { createElement: element };
const first = { id: 'first', name: 'first', effective_dimensions: [1, 1], variants: [
    { id: 'one', settings: {} }
] };
const second = { id: 'second', name: 'second', effective_dimensions: [1, 1], variants: [
    { id: 'two', settings: {} }, { id: 'three', settings: {} }
] };
const images = [first, second];
let selected = first.id;
const selectedVariants = new Map();
const appliedSettings = new Map();
const thumbnails = new Map();
function currentVariant() {
    const image = images.find(item => item.id === selected);
    return image.variants.find(item => item.id === selectedVariants.get(image.id)) || image.variants[0];
}
function renderImages() {}
function updateSettingsState() {}
function canonicalSettings(settings) { return settings; }
function loadThumbnail() { return Promise.resolve(); }
function loadSettings() {}
let variantFileRenders = 0;
function renderVariantFiles() { variantFileRenders++; }
function renderAsciiPreview() {}
""" + render + """
render();
assert.strictEqual($('remove-variant').disabled, true);
selected = second.id;
render();
assert.strictEqual($('remove-variant').disabled, false);
second.variants.pop();
render();
assert.strictEqual($('remove-variant').disabled, true);
selected = null;
render();
assert.strictEqual($('remove-variant').disabled, true);
assert.strictEqual(variantFileRenders, 4);
"""], check=True, capture_output=True, text=True)

    def test_decoded_source_cache_reuse_key_separation_and_cleanup(self):
        image = self.add(png(3, 2, 6), "normalized.png")
        plain_stored, plain_stored_normalized = self.images.normalized_source(image["id"], False, False)
        plain_oriented, plain_oriented_normalized = self.images.normalized_source(image["id"], True, False)
        managed_oriented, managed_oriented_normalized = self.images.normalized_source(image["id"], True, True)
        self.assertTrue(all((plain_stored_normalized, plain_oriented_normalized, managed_oriented_normalized)))
        self.assertNotEqual(plain_stored, plain_oriented)
        self.assertNotEqual(plain_oriented, managed_oriented)

        repeated, repeated_normalized = self.images.normalized_source(image["id"], True, False)
        self.assertTrue(repeated_normalized)
        self.assertEqual(repeated, plain_oriented)

        cache_files = list((self.session.path / "decoded-sources").glob(f"{image['id']}-*.ppm"))
        self.assertEqual(len(cache_files), 3)
        self.assertTrue(all(path.stat().st_mode & 0o777 == 0o600 for path in cache_files))

        self.images.invalidate_decoded_sources(image["id"])
        self.assertEqual(list((self.session.path / "decoded-sources").glob(f"{image['id']}-*.ppm")), [])

    def test_decoded_source_cache_fallback_to_original(self):
        image = self.add(png(3, 2), "fallback.png")
        original = self.session.path / f"{image['id']}.image"
        with mock.patch.object(local_app.subprocess, "run", return_value=mock.Mock(returncode=1, stderr="decode failed", stdout="")):
            path, normalized = self.images.normalized_source(image["id"], True, True)
        self.assertFalse(normalized)
        self.assertEqual(path, original)

    def test_ppm_source_thumbnail_endpoint_auth_cache_and_limits(self):
        server = local_app.AppServer(self.images)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        auth = {"X-Session-Token": server.token, "Origin": server.origin}

        ppm = b"P6\n4 2\n255\n" + b"\xff\x00\x00" * 8
        image = self.add(ppm, "preview.ppm")
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=30)
        connection.request("GET", f"/api/images/{image['id']}/source")
        response = connection.getresponse()
        self.assertEqual(response.status, 403)
        response.read()
        connection.close()

        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=30)
        connection.request("GET", f"/api/images/{image['id']}/source", headers=auth)
        response = connection.getresponse()
        body = response.read()
        connection.close()
        self.assertEqual(response.status, 200)
        self.assertTrue(body.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(png_dimensions(body), (4, 2))
        cache_files = list((self.session.path / "source-thumbnails").iterdir())
        self.assertEqual(len(cache_files), 1)
        self.assertEqual(cache_files[0].stat().st_mode & 0o777, 0o600)

        cached = cache_files[0].read_bytes()
        cache_files[0].chmod(0o400)
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=30)
        connection.request("GET", f"/api/images/{image['id']}/source", headers=auth)
        response = connection.getresponse()
        reused = response.read()
        connection.close()
        self.assertEqual(response.status, 200)
        self.assertEqual(reused, cached)

        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=30)
        connection.request("GET", f"/api/images/{image['id']}/source?auto_orient=1", headers=auth)
        response = connection.getresponse()
        response.read()
        connection.close()
        self.assertEqual(response.status, 404)

    def test_heif_upload_preview_pdf_and_cleanup(self):
        fixture = (ROOT / "tests/fixtures/heif/rotated-alpha.heic").read_bytes()
        image = self.add(fixture, "renamed.dat")
        self.assertEqual(image["media_type"], "image/heif")
        self.assertEqual(image["stored_dimensions"], (64, 64))
        self.assertEqual(image["oriented_dimensions"], (2, 4))
        if not image["variant"]["settings"]["font_path"]:
            self.skipTest("No compatible font available")
        try:
            import fitz  # noqa: F401
            import reportlab  # noqa: F401
        except ImportError:
            self.skipTest("PDF preview dependencies are not installed")
        cli_pdf = Path(self.temp.name) / "direct.pdf"
        command = [sys.executable, str(ROOT / "ascii_pdf.py"),
                   str(ROOT / "tests/fixtures/heif/rotated-alpha.heic"), str(cli_pdf),
                   "--image", "--font", image["variant"]["settings"]["font_path"],
                   "--converter", str(self.converter), "--auto-orient", "--color-managed"]
        result = subprocess.run(command, capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(cli_pdf.read_bytes().startswith(b"%PDF-"))
        preview = local_app.PreviewQueue(self.images)
        variant_id = image["variant"]["id"]
        preview.request(image["id"], variant_id)
        deadline = time.time() + 120
        while time.time() < deadline:
            status = preview.status(image["id"], variant_id)
            if status["status"] in ("ready", "failed"):
                break
            time.sleep(0.05)
        self.assertEqual(status["status"], "ready", status.get("error"))
        self.assertTrue(preview.cache_path(status["key"]).read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
        queue = local_app.ConversionQueue(self.images)
        queue.start("ask")
        deadline = time.time() + 120
        while time.time() < deadline:
            job = queue.snapshot()[0]
            if job["status"] not in ("queued", "running", "cancel_requested"):
                break
            time.sleep(0.05)
        self.assertEqual(job["status"], "completed", job["message"])
        self.assertTrue(Path(job["output"]).read_bytes().startswith(b"%PDF-"))
        self.assertFalse(any(path.name.startswith("ascii-preview-") for path in self.session.path.iterdir()))
        self.assertFalse(any(path.suffix in (".txt", ".profile") for path in self.session.path.iterdir()))
        self.assertFalse(any(path.suffix in (".txt", ".profile") for path in Path(job["output"]).parent.iterdir()))

    def test_heif_orientation_recovery_retains_media_type(self):
        fixture = (ROOT / "tests/fixtures/heif/exif-only.heic").read_bytes()
        good = (b"II\x2a\x00\x08\x00\x00\x00\x01\x00"
                b"\x12\x01\x03\x00\x01\x00\x00\x00\x01\x00\x00\x00\x00\x00\x00\x00")
        bad = good[:18] + b"\x09" + good[19:]
        self.assertEqual(fixture.count(good), 1)
        image = self.add(fixture.replace(good, bad), "broken.heic")
        self.assertEqual(image["media_type"], "image/heif")
        self.assertTrue(image["orientation_metadata_error"])
        self.assertTrue(image["variant"]["settings"]["use_stored_orientation"])

    def test_heif_sequence_requires_primary_still_image(self):
        fixture = (ROOT / "tests/fixtures/heif/sequence.heic").read_bytes()
        image = self.add(fixture, "sequence.heic")
        self.assertEqual(image["media_type"], "image/heif")
        self.assertEqual(image["stored_dimensions"], (64, 64))

        mutated = bytearray(fixture)
        primary = mutated.index(b"pitm")
        self.assertEqual(mutated[primary + 8:primary + 10], b"\x00\x01")
        mutated[primary + 8:primary + 10] = b"\x00\x00"
        with self.assertRaises(ValueError):
            self.add(mutated, "missing-primary.heic")

    def test_heif_source_thumbnail_primary_cache_auth_and_limits(self):
        server = local_app.AppServer(self.images)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        auth = {"X-Session-Token": server.token, "Origin": server.origin}

        def request(method, path, body=b"", headers=None):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=30)
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            result = response.status, response.getheaders(), response.read()
            connection.close()
            return result

        fixtures = ROOT / "tests/fixtures/heif"
        ids = {}
        for name in ("collection.heic", "sequence.heic"):
            status, _headers, body = request(
                "POST", "/api/images", (fixtures / name).read_bytes(),
                {**auth, "X-File-Name": name},
            )
            self.assertEqual(status, 201, body.decode("utf-8", errors="replace"))
            ids[name] = json.loads(body)["id"]

        unauthorized, _headers, _body = request(
            "GET", f"/api/images/{ids['collection.heic']}/source"
        )
        self.assertEqual(unauthorized, 403)

        responses = {}
        for name in ("collection.heic", "sequence.heic"):
            status, headers, body = request(
                "GET", f"/api/images/{ids[name]}/source?auto_orient=1", headers=auth,
            )
            self.assertEqual(status, 200)
            self.assertEqual(dict(headers).get("Content-Type"), "image/png")
            self.assertLessEqual(len(body), local_app.SOURCE_THUMBNAIL_MAX_BYTES)
            self.assertLessEqual(max(png_dimensions(body)), local_app.SOURCE_THUMBNAIL_MAX_EDGE)
            responses[name] = body
        self.assertEqual(png_dimensions(responses["collection.heic"]), (4, 2))
        self.assertEqual(responses["collection.heic"], responses["sequence.heic"])

        collection_cache = next(local_app.Path(self.session.path / "source-thumbnails").glob(
            f"{ids['collection.heic']}-*.png"))
        cache_before = collection_cache.stat()
        status, _headers, repeated = request(
            "GET", f"/api/images/{ids['collection.heic']}/source?auto_orient=1", headers=auth,
        )
        self.assertEqual(status, 200)
        self.assertEqual(repeated, responses["collection.heic"])
        self.assertEqual(collection_cache.stat().st_ino, cache_before.st_ino)

        status, _headers, stored = request(
            "GET", f"/api/images/{ids['collection.heic']}/source?auto_orient=0", headers=auth,
        )
        self.assertEqual(status, 200)
        self.assertLessEqual(max(png_dimensions(stored)), local_app.SOURCE_THUMBNAIL_MAX_EDGE)
        self.assertNotEqual(stored, responses["collection.heic"])

        status, _headers, body = request(
            "POST", "/api/images", (fixtures / "collection.heic").read_bytes(),
            {**auth, "X-File-Name": "malformed.heic"},
        )
        self.assertEqual(status, 201)
        malformed_id = json.loads(body)["id"]
        malformed = bytearray((fixtures / "collection.heic").read_bytes())
        primary = malformed.index(b"pitm")
        malformed[primary + 8:primary + 10] = b"\x00\x00"
        (self.session.path / f"{malformed_id}.image").write_bytes(malformed)
        status, _headers, error = request(
            "GET", f"/api/images/{malformed_id}/source?auto_orient=1", headers=auth,
        )
        self.assertEqual(status, 400)
        self.assertIn(b"Unable to decode HEIF thumbnail", error)
        self.assertFalse(any(path.name.startswith(malformed_id)
                             for path in (self.session.path / "source-thumbnails").iterdir()))

    def test_mpo_avif_tiff_and_gif_media_types_use_signatures(self):
        mpf = (b"MPF\0II\x2a\0" + struct.pack("<I", 8) +
               struct.pack("<H", 1) + struct.pack("<HHII", 0xb002, 7, 16, 30) +
               struct.pack("<I", 0) + b"\0" * 20)
        mpo = b"\xff\xd8\xff\xe2" + struct.pack(">H", len(mpf) + 2) + mpf
        cases = (
            (mpo, "image/mpo"),
            (b"\x00\x00\x00\x18ftypavif\0\0\0\0mif1avif", "image/avif"),
            (b"II\x2a\0" + b"\0" * 12, "image/tiff"),
            (b"MM\0\x2a" + b"\0" * 12, "image/tiff"),
            (b"GIF87a" + b"\0" * 20, "image/gif"),
            (b"GIF89a" + b"\0" * 20, "image/gif"),
        )
        for index, (data, expected) in enumerate(cases):
            with self.subTest(index=index):
                path = self.session.path / f"signature-{index}.data"
                path.write_bytes(data)
                self.assertEqual(local_app.media_type(path), expected)

    def test_frontend_notification_and_destination_regression_contracts(self):
        app = (ROOT / "web/app.js").read_text()
        html = (ROOT / "web/index.html").read_text()
        css = (ROOT / "web/style.css").read_text()
        backend = (ROOT / "local_app.py").read_text()

        self.assertIn("clearPersistentError(\"batch-destination\")", app)
        self.assertIn("clearPersistentError(\"folder-selection\")", app)
        self.assertIn("requestId !== destinationRequestSequence", app)
        self.assertIn("syncBatchDestinationControls(savedBatchDestination)", app)
        self.assertIn("async function chooseLocalFolder()", app)
        self.assertIn('$("batch-destination-info")', app)
        self.assertIn('id="choose-folder"', html)
        self.assertIn('id="batch-destination-info"', html)
        self.assertIn("Choose Folder", html)
        self.assertIn("PPM, PNG, JPEG/MPO, WebP, HEIC/HEIF, AVIF, TIFF, static GIF · max 50 MiB each", html)
        self.assertNotIn("Enter an absolute local folder path", backend)
        self.assertIn("data.canceled", app)
        self.assertIn("persistentErrors", app)
        self.assertIn("notification-dismiss", app)
        self.assertIn("function updateImageActionButtons()", app)
        self.assertIn('$("generate").disabled = variantCount === 0;', app)
        self.assertNotIn("checkCollisions", app)
        self.assertNotIn("check-collisions", app)
        self.assertNotIn("collision-status", html)
        self.assertIn('!jobs.some((job) => ["queued", "running"].includes(job.status))', app)
        self.assertIn("setTimeout(() => entry.remove(), 8000)", app)
        self.assertIn('id="generate" type="button" disabled', html)
        self.assertIn('id="cancel-all" class="secondary" type="button" disabled', html)
        self.assertIn("role=\"region\"", html)
        self.assertIn("aria-live=\"polite\"", html)
        self.assertIn("position: fixed", css)
        self.assertIn("max-height", css)
        self.assertIn('className = "job-discard"', app)
        self.assertIn('createElementNS("http://www.w3.org/2000/svg", "svg")', app)
        self.assertIn('class="trash-body"', app)
        self.assertIn(".job-discard svg", css)
        self.assertIn('method: "DELETE"', app)
        self.assertIn('job.destination?.mode === "folder"', app)
        self.assertIn("overflow-y: auto", css)
        self.assertGreaterEqual(backend.count('{"canceled": True}'), 2)

    def test_frontend_generation_validates_flushes_and_resolves_conflicts(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js is unavailable for frontend behavior test")
        app = (ROOT / "web/app.js").read_text()
        setup = app[app.index("function queueSettingsApply("):app.index("async function variantAction(")]
        generation = app[app.index("async function startGeneration()"):
                         app.index('$("generate").addEventListener("click", startGeneration)')]
        subprocess.run([node, "-e", """
const assert = require('assert');
const definitions = """ + json.dumps(setup + "\n" + generation) + """;
function createHarness(options = {}) {
    const settingsApplyTimers = new Map();
    const settingsApplyPending = new Map();
    const settingsApplyRunning = new Map();
    const settingsApplyErrors = new Map();
    const appliedSettings = new Map([['variant', { invert: false }]]);
    const asciiPreviewStates = new Map();
    const images = [{ id: 'image', name: 'image.png', variants: [
        { id: 'variant', settings: { invert: false } }
    ] }];
    const requests = [];
    const prompts = [];
    const messages = [];
    const events = [];
    const margin = { invalid: false, setAttribute(name, value) { this[name] = value; } };
    const settingsError = { hidden: true, textContent: '' };
    let visibleSettings = options.settings || { invert: true };
    let generationSettingsValid = options.valid !== false;
    let settingsRelease;
    let jobPoll = null;
    const selected = 'image';
    const settingsGate = options.waitForSettings ?
        new Promise(resolve => { settingsRelease = resolve; }) : null;
    const selectedImage = () => images.find(image => image.id === selected);
    function currentImage() { return selectedImage(); }
    function currentVariant() { return currentImage()?.variants[0]; }
    function canonicalSettings(value) { return { ...value }; }
    function previewSettingsKey(value) { return JSON.stringify(value); }
    function updateSettingsState() {}
    function updateSettingsDisplay() {}
    function renderImages() {}
    function clearSettingsErrors() { settingsError.hidden = true; }
    function settingsErrorField(error) { return error.fieldId; }
    function presentSettingsError(error) {
        settingsError.textContent = error.message;
        settingsError.hidden = false;
    }
    function showSettingsError(error) {
        if (error.fieldId) $(error.fieldId).setAttribute('aria-invalid', 'true');
        presentSettingsError(error);
    }
    function loadSettings(value) { visibleSettings = value; }
    function $(id) { return id === 'settings-error' ? settingsError : margin; }
    function readSettings() {
        if (!generationSettingsValid) {
            throw Object.assign(new Error('Enter a valid margin.'), { fieldId: 'margin' });
        }
        return visibleSettings;
    }
    function message(value) { messages.push(value); }
    function prompt(text, initial) {
        prompts.push({ text, initial });
        return options.choice;
    }
    async function request(path, requestOptions = {}) {
        requests.push({ path, options: requestOptions });
        events.push(path);
        if (path.endsWith('/settings')) {
            if (settingsGate) await settingsGate;
            if (options.failSettings) throw new Error('Settings update failed.');
            const settings = JSON.parse(requestOptions.body);
            const updated = {
                ...images[0],
                variants: [{ ...images[0].variants[0], settings }],
            };
            return { json: async () => updated };
        }
        if (path === '/api/collisions') {
            return { json: async () => ({ conflicts: options.conflicts || [] }) };
        }
        if (path === '/api/jobs/start') return { json: async () => ({}) };
        throw new Error('Unexpected request: ' + path);
    }
    async function pollJobs() { events.push('poll'); }
    eval(definitions);
    return {
        startGeneration, requests, prompts, messages, events, margin, settingsError,
        releaseSettings: () => settingsRelease?.(),
        setGenerationSettingsValid: value => { generationSettingsValid = value; },
    };
}

(async () => {
    const invalid = createHarness({ valid: false });
    await invalid.startGeneration();
    assert.strictEqual(invalid.settingsError.hidden, false);
    assert.strictEqual(invalid.margin['aria-invalid'], 'true');
    assert.deepStrictEqual(invalid.requests, []);

    const pending = createHarness({ waitForSettings: true });
    const pendingGeneration = pending.startGeneration();
    await Promise.resolve();
    assert.deepStrictEqual(pending.events, ['/api/images/image/variants/variant/settings']);
    assert.strictEqual(
        JSON.parse(pending.requests[0].options.body).invert,
        true,
    );
    pending.releaseSettings();
    await pendingGeneration;
    assert.deepStrictEqual(pending.events.slice(0, 3), [
        '/api/images/image/variants/variant/settings',
        '/api/collisions',
        '/api/jobs/start',
    ]);

    const failed = createHarness({ failSettings: true });
    await failed.startGeneration();
    assert.strictEqual(failed.settingsError.hidden, false);
    assert.strictEqual(failed.settingsError.textContent, 'Settings update failed.');
    assert(failed.messages.includes('Settings update failed.'));
    assert(!failed.events.includes('/api/collisions'));
    assert(!failed.events.includes('/api/jobs/start'));

    for (const choice of ['replace', 'rename', 'skip']) {
        const conflict = createHarness({ conflicts: [{ kind: 'batch' }], choice });
        await conflict.startGeneration();
        assert.strictEqual(conflict.prompts.length, 1);
        const start = conflict.requests.find(request => request.path === '/api/jobs/start');
        assert(start);
        assert.strictEqual(JSON.parse(start.options.body).collision_policy, choice);
    }

    for (const choice of [null, 'unsupported']) {
        const conflict = createHarness({ conflicts: [{ kind: 'existing' }], choice });
        await conflict.startGeneration();
        assert.strictEqual(conflict.prompts.length, 1);
        assert(!conflict.requests.some(request => request.path === '/api/jobs/start'));
    }

    const noConflicts = createHarness();
    await noConflicts.startGeneration();
    assert.strictEqual(noConflicts.prompts.length, 0);
    assert(noConflicts.requests.some(request => request.path === '/api/jobs/start'));
})().catch(error => { console.error(error); process.exitCode = 1; });
"""], check=True, capture_output=True, text=True)

    def test_preview_cache_keys_distinguish_settings_and_reuse_identical_variants(self):
        image = self.add(png(3, 2), "preview.png")
        variant = image["variant"]
        original_settings = copy.deepcopy(variant["settings"])
        preview = local_app.PreviewQueue(self.images)
        _image, _variant, original_key = preview.key_for(image["id"], variant["id"])
        changed = variant["settings"].copy()
        changed["invert"] = True
        updated = self.images.update_variant_settings(image["id"], variant["id"], changed)
        updated_variant = updated["variant"]
        _image, _variant, changed_key = preview.key_for(image["id"], updated_variant["id"])
        self.assertNotEqual(original_key, changed_key)

        color_settings = changed.copy()
        color_settings["color_aware"] = True
        color_updated = self.images.update_variant_settings(image["id"], variant["id"], color_settings)
        _image, _variant, color_key = preview.key_for(image["id"], color_updated["variant"]["id"])
        self.assertNotEqual(changed_key, color_key)

        restored = self.images.update_variant_settings(image["id"], variant["id"], original_settings)
        _image, _variant, restored_key = preview.key_for(image["id"], restored["variant"]["id"])
        self.assertEqual(original_key, restored_key)

        duplicate = self.images.add_variant(image["id"], "Identical")
        duplicated_variant = duplicate["selected_variant"]
        duplicated = next(item for item in duplicate["variants"] if item["id"] == duplicated_variant)
        _image, _variant, duplicate_key = preview.key_for(image["id"], duplicated_variant)
        self.assertEqual(original_key, duplicate_key)

    def test_preview_http_status_authorization_and_invalid_ids(self):
        image = self.add(png(3, 2), "preview.png")
        server = local_app.AppServer(self.images)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        auth = {"X-Session-Token": server.token, "Origin": server.origin}

        def request(method, path, body=None, headers=None):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            data = response.read()
            status = response.status
            connection.close()
            return status, data

        variant_id = image["variant"]["id"]
        status, _ = request("GET", f"/api/images/{image['id']}/variants/{variant_id}/preview/status")
        self.assertEqual(status, 403)
        status, data = request("GET", f"/api/images/{image['id']}/variants/{variant_id}/preview/status", headers=auth)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["status"], "empty")
        status, _ = request("POST", "/api/images/" + "0" * 32 + f"/variants/{variant_id}/preview", b"{}", auth)
        self.assertEqual(status, 404)
        status, _ = request("POST", f"/api/images/{image['id']}/variants/{'0' * 32}/preview", b"{}", auth)
        self.assertEqual(status, 404)

    def test_preview_requests_share_one_inflight_job(self):
        image = self.add(png(3, 2), "preview.png")
        preview = local_app.PreviewQueue(self.images)
        started = threading.Event()
        release = threading.Event()

        def hold_worker():
            started.set()
            release.wait(5)

        with mock.patch.object(preview, "_run", side_effect=hold_worker) as worker:
            first = preview.request(image["id"], image["variant"]["id"])
            self.assertTrue(started.wait(5))
            second = preview.request(image["id"], image["variant"]["id"])
            self.assertEqual(first["request_id"], second["request_id"])
            self.assertEqual(worker.call_count, 1)
            release.set()
            preview.worker.join(5)

    def test_preview_failure_is_bounded_and_does_not_change_applied_settings(self):
        image = self.add(png(3, 2), "preview.png")
        preview = local_app.PreviewQueue(self.images)
        variant_id = image["variant"]["id"]
        settings = self.images.get(image["id"])["variant"]["settings"]
        with mock.patch.object(local_app.subprocess, "Popen", side_effect=OSError("preview converter unavailable")):
            result = preview.request(image["id"], variant_id)
            deadline = time.time() + 5
            while time.time() < deadline:
                status = preview.status(image["id"], variant_id)
                if status["status"] == "failed":
                    break
                time.sleep(0.02)
            self.assertEqual(status["status"], "failed")
            self.assertEqual(status["error"], "The preview converter is unavailable. Reinstall the app dependencies and try again.")
            self.assertLessEqual(len(status["error"]), 120)
        self.assertEqual(self.images.get(image["id"])["variant"]["settings"], settings)
        before = set(self.session.path.iterdir())
        time.sleep(0.05)
        work_dirs = [path for path in before if path.name.startswith("ascii-preview-")]
        self.assertEqual(work_dirs, [])

    def test_preview_real_png_is_bounded_and_temp_files_are_cleaned(self):
        if not self.images.fonts:
            self.skipTest("No compatible font available")
        image = self.add(png(20, 12), "preview.png")
        preview = local_app.PreviewQueue(self.images)
        variant_id = image["variant"]["id"]
        result = preview.request(image["id"], variant_id)
        deadline = time.time() + 30
        while time.time() < deadline:
            status = preview.status(image["id"], variant_id)
            if status["status"] in ("ready", "failed"):
                break
            time.sleep(0.05)
        self.assertEqual(status["status"], "ready", status["error"])
        path = preview.cache_path(status["key"])
        data = path.read_bytes()
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
        width, height = struct.unpack(">II", data[16:24])
        self.assertLessEqual(max(width, height), 480)
        self.assertTrue(path.is_relative_to(self.session.path))
        leftovers = [path.name for path in self.session.path.iterdir() if path.name.startswith("ascii-preview-")]
        self.assertEqual(leftovers, [])
        self.assertEqual(list(self.session.path.rglob("*.pdf")), [])
        self.assertEqual(list(preview.directory.glob("*.txt")), [])
        self.assertEqual(list(preview.directory.glob("*.profile")), [])

    def test_dense_preview_has_no_blank_horizontal_bands(self):
        if not self.images.fonts:
            self.skipTest("No compatible font available")
        from PIL import Image

        image = self.add(png(400, 400), "dense.png")
        preview = local_app.PreviewQueue(self.images)
        variant_id = image["variant"]["id"]
        for color_aware in (False, True):
            with self.subTest(color_aware=color_aware):
                settings = image["variant"]["settings"].copy()
                settings["color_aware"] = color_aware
                self.images.update_variant_settings(image["id"], variant_id, settings)
                preview.request(image["id"], variant_id)
                deadline = time.time() + 30
                while time.time() < deadline:
                    status = preview.status(image["id"], variant_id)
                    if status["status"] in ("ready", "failed"):
                        break
                    time.sleep(0.05)
                self.assertEqual(status["status"], "ready", status["error"])
                with Image.open(preview.cache_path(status["key"])) as rendered:
                    gray = rendered.convert("L")
                    left, right = gray.width * 2 // 5, gray.width * 3 // 5
                    top, bottom = gray.height * 2 // 5, gray.height * 3 // 5
                    blank_rows = [y for y in range(top, bottom)
                                  if gray.crop((left, y, right, y + 1)).getextrema()[0] == 255]
                self.assertEqual(blank_rows, [])

    def test_frontend_preview_contract_is_explicit_and_variant_cached(self):
        app = (ROOT / "web/app.js").read_text()
        html = (ROOT / "web/index.html").read_text()
        css = (ROOT / "web/style.css").read_text()
        self.assertNotIn("ensureFirstAsciiPreview", app)
        self.assertNotIn("savedSettings", app)
        self.assertNotIn("hasUnsavedChanges", app)
        self.assertNotIn("save-settings", app)
        self.assertNotIn('window.addEventListener("beforeunload"', app)
        self.assertIn("renderAsciiPreview(image, variant)", app)
        self.assertIn('addEventListener("click", generateCurrentPreview)', app)
        self.assertIn("requestAsciiPreview(updatedImage, updatedVariant)", app)
        self.assertIn("/preview/status", app)
        self.assertIn("method: \"POST\"", app)
        self.assertIn("sequence !== asciiPreviewSequence", app)
        self.assertNotIn("Preview out of date", app)
        self.assertIn('generate.disabled = status === "ready" || status === "pending" || status === "running";', app)
        self.assertIn("Applying settings…", app)
        self.assertNotIn("Settings applied when valid", app)
        self.assertIn("aria-invalid", app)
        self.assertIn("presentSettingsError({ message: error.message, fieldId })", app)
        self.assertNotIn('$("settings-error").focus()', app)
        self.assertNotIn("ascii-preview-retry", app)
        self.assertNotIn("ascii-preview-retry", html)
        self.assertIn('<button id="ascii-preview-generate" class="secondary" type="button">Generate</button>', html)
        self.assertIn("ascii-preview-image", html)
        self.assertIn("<h4>Original</h4>", html)
        self.assertIn("<h4>Preview</h4>", html)
        self.assertEqual(html.count('class="preview-heading"'), 2)
        self.assertIn(".preview-heading {", css)
        self.assertIn("min-height: 2.75rem", css)
        self.assertNotIn("ascii-preview-status", html)
        settings_handlers = app[app.index('$("settings-form").addEventListener("submit"'):app.index('$("font-file").addEventListener')]
        self.assertNotIn("requestAsciiPreview", settings_handlers)
        render_path = app[app.index("function render(options = {})"):app.index("async function addFiles")]
        self.assertNotIn("requestAsciiPreview", render_path)
        self.assertNotIn("refreshAsciiPreviewStatus", render_path)
        self.assertIn("await flushPendingSettings()", app)
        self.assertIn("await flushPendingSettings(previousVariantId)", app)
        self.assertIn("PREVIEW_MAX_CELLS", (ROOT / "local_app.py").read_text())
        self.assertIn("ascii-direct-preview-v3", (ROOT / "local_app.py").read_text())
        self.assertIn("grid-template-columns: repeat(2, minmax(0, 1fr))", css)
        self.assertIn(".image-preview-grid { grid-template-columns: 1fr; }", css)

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

    def test_phase5_pdf_command_is_argument_array_and_temporary_outputs(self):
        image = self.add(png(3, 2), "command.png")
        settings = image["variant"]["settings"].copy()
        settings.update(
            detail_mode="font", font_size=12,
            charset="custom", characters=" .@",
            orientation_mode="landscape",
        )
        if not settings["font_path"]:
            self.skipTest("No compatible font available")
        settings["_effective_orientation"] = "landscape"
        work = Path(self.temp.name) / "job"
        work.mkdir()
        command = local_app.settings_to_pdf_command(
            settings,
            Path(self.temp.name) / "input.png",
            work / "result.pdf",
            work / "result.txt",
            work / "result.profile",
            self.converter,
        )
        self.assertIsInstance(command, list)
        self.assertEqual(command[0:2], [sys.executable, str(local_app.ROOT / "ascii_pdf.py")])
        self.assertIn("--image", command)
        self.assertIn("--font-size", command)
        self.assertIn("--characters", command)
        self.assertIn(" .@", command)
        self.assertIn("--text-output", command)
        self.assertIn("--profile-output", command)

    def test_phase5_queue_cancellation_and_sequential_status(self):
        image = self.add(png(3, 2), "queue.png")
        queue = local_app.ConversionQueue(self.images)
        ids = queue.start("rename")
        self.assertEqual(len(ids), 1)
        deadline = time.time() + 120
        while time.time() < deadline:
            job = queue.snapshot()[0]
            if job["status"] not in ("queued", "running"):
                break
            time.sleep(0.01)
        self.assertIn(job["status"], ("completed", "failed"))

        queued = queue.cancel(ids[0])
        self.assertIn(queued["status"], ("completed", "failed", "canceled"))

    def test_queue_bounded_workers_and_out_of_order_completion(self):
        image = self.add(png(3, 2), "workers.png")
        self.images.add_variant(image["id"], "Second")
        self.images.add_variant(image["id"], "Third")
        queue = local_app.ConversionQueue(self.images, worker_count=2)
        active = {"count": 0, "maximum": 0}
        active_lock = threading.Lock()
        completion_order = []
        test_state = {"started_ids": [], "ready": threading.Event()}

        def fake_convert(job):
            test_state["ready"].wait(2)
            with active_lock:
                active["count"] += 1
                active["maximum"] = max(active["maximum"], active["count"])
            if job["id"] == test_state["started_ids"][0]:
                time.sleep(0.15)
            else:
                time.sleep(0.02)
            with active_lock:
                active["count"] -= 1
                completion_order.append(job["id"])
            queue._set_status(job["id"], "completed", "PDF generated successfully.")

        queue._convert = fake_convert
        ids = queue.start("rename")
        test_state["started_ids"] = ids
        test_state["ready"].set()
        with self.assertRaises(ValueError):
            queue.set_worker_count(1)
        deadline = time.time() + 10
        while time.time() < deadline:
            snapshot = queue.snapshot()
            if all(job["status"] not in ("queued", "running", "cancel_requested")
                   for job in snapshot):
                break
            time.sleep(0.01)
        self.assertEqual(len(ids), 3)
        self.assertEqual(active["maximum"], 2)
        self.assertNotEqual(completion_order[0], ids[0])
        self.assertTrue(all(job["status"] == "completed" for job in snapshot))
        queue.set_worker_count(1)
        self.assertEqual(queue.worker_count, 1)

    def test_queue_cancel_running_job_only(self):
        image = self.add(png(3, 2), "cancel-process.png")
        self.images.add_variant(image["id"], "Second")
        queue = local_app.ConversionQueue(self.images, worker_count=2)

        class FakeProcess:
            def __init__(self):
                self.terminated = 0
            def terminate(self):
                self.terminated += 1

        processes = {}
        events = {}

        def fake_convert(job):
            fake = FakeProcess()
            event = threading.Event()
            events[job["id"]] = event
            processes[job["id"]] = fake
            with queue.lock:
                queue.processes[job["id"]] = fake
                canceled = job["status"] == "cancel_requested"
            if canceled:
                fake.terminate()
            event.wait(2)
            with queue.lock:
                canceled = job["status"] == "cancel_requested"
            queue._set_status(job["id"], "canceled" if canceled else "completed",
                               "Canceled during conversion." if canceled else "PDF generated successfully.")

        queue._convert = fake_convert
        ids = queue.start("rename")
        deadline = time.time() + 5
        while time.time() < deadline:
            snapshot = queue.snapshot()
            if all(job["status"] == "running" for job in snapshot):
                break
            time.sleep(0.01)
        canceled = queue.cancel(ids[0])
        self.assertEqual(canceled["status"], "cancel_requested")
        for job_id, event in events.items():
            if job_id == ids[0]:
                event.set()
        deadline = time.time() + 5
        while time.time() < deadline:
            snapshot = queue.snapshot()
            if snapshot[0]["status"] == "canceled":
                break
            time.sleep(0.01)
        self.assertEqual(snapshot[0]["status"], "canceled")
        self.assertEqual(processes[ids[0]].terminated, 1)
        queue.cancel_all()
        for event in events.values():
            event.set()

    def test_phase6_security_conflict_recheck_and_no_shell_execution(self):
        image = self.add(png(3, 2), "security.png")
        variant = image["variant"]
        variant["filename"] = "existing.pdf"
        existing = Path(self.temp.name) / "existing.pdf"
        existing.write_bytes(b"%PDF-existing")
        self.images.set_batch_destination("folder", self.temp.name)
        queue = local_app.ConversionQueue(self.images)
        with self.assertRaises(ValueError):
            queue.start("ask")
        ids = queue.start("replace")
        self.assertEqual(len(ids), 1)
        deadline = time.time() + 120
        while time.time() < deadline:
            job = queue.snapshot()[0]
            if job["status"] not in ("queued", "running", "cancel_requested"):
                break
            time.sleep(0.05)
        self.assertEqual(job["status"], "completed", job["message"])

        command = local_app.settings_to_pdf_command(
            {**image["variant"]["settings"], "_effective_orientation": "portrait"},
            Path(self.temp.name) / "input.png",
            Path(self.temp.name) / "output.pdf",
            Path(self.temp.name) / "output.txt",
            Path(self.temp.name) / "output.profile",
            self.converter,
        )
        self.assertIsInstance(command, list)
        self.assertEqual(command[0], sys.executable)
        self.assertNotIn("sh", command)

    def test_phase5_cancel_all_terminates_queued_and_running_jobs(self):
        image = self.add(png(3, 2), "cancel.png")
        self.images.add_variant(image["id"], "Second")
        queue = local_app.ConversionQueue(self.images)
        queue.start("ask")
        snapshot = queue.cancel_all()
        deadline = time.time() + 30
        while time.time() < deadline:
            snapshot = queue.snapshot()
            if all(job["status"] not in ("queued", "running", "cancel_requested") for job in snapshot):
                break
            time.sleep(0.02)
        self.assertTrue(snapshot)
        self.assertTrue(all(job["status"] in ("canceled", "completed", "failed") for job in snapshot))

    def test_phase5_real_pdf_generation_and_temporary_cleanup(self):
        image = self.add(png(3, 2), "real.png")
        if not image["variant"]["settings"]["font_path"]:
            self.skipTest("No compatible font available")
        try:
            import reportlab  # noqa: F401
        except ImportError:
            self.skipTest("ReportLab is not installed")
        queue = local_app.ConversionQueue(self.images)
        ids = queue.start("ask")
        deadline = time.time() + 120
        job = None
        while time.time() < deadline:
            job = queue.snapshot()[0]
            if job["status"] not in ("queued", "running", "cancel_requested"):
                break
            time.sleep(0.05)
        self.assertIsNotNone(job)
        self.assertEqual(job["status"], "completed", job["message"])
        output = Path(job["output"])
        self.assertTrue(output.is_file())
        self.assertTrue(output.read_bytes().startswith(b"%PDF-"))
        self.assertFalse(any(path.suffix in (".txt", ".profile") for path in output.parent.iterdir()))

    def test_phase4_variant_management_destinations_and_collisions(self):
        first = self.add(png(3, 2, 6), "first.png")
        second = self.add(png(2, 2), "second.png")
        original_id = first["variant"]["id"]
        duplicated = self.images.duplicate_variant(first["id"], original_id, "Copy")
        copy_variant = next(
            variant for variant in duplicated["variants"] if variant["name"] == "Copy"
        )
        self.assertEqual(len(duplicated["variants"]), 2)
        self.assertNotEqual(copy_variant["id"], original_id)
        self.assertEqual(copy_variant["filename"], "first-original-2.pdf")

        renamed = self.images.rename_variant(
            first["id"], copy_variant["id"], "Large", "large.pdf"
        )
        copy_variant = next(
            variant for variant in renamed["variants"] if variant["name"] == "Large"
        )
        self.assertEqual(copy_variant["filename"], "large.pdf")

        destination = self.images.set_batch_destination("folder", self.temp.name)
        self.assertEqual(destination["mode"], "folder")
        overridden = self.images.set_variant_destination(
            first["id"], copy_variant["id"], {"mode": "browser"}
        )
        copy_variant = next(
            variant for variant in overridden["variants"] if variant["name"] == "Large"
        )
        self.assertEqual(copy_variant["destination"]["mode"], "browser")
        overridden = self.images.set_variant_destination(
            first["id"], copy_variant["id"], {"mode": "batch"}
        )

        for variant in duplicated["variants"]:
            self.images.rename_variant(first["id"], variant["id"], filename="same.pdf")
        report = self.images.collision_report()
        self.assertEqual(len(report["conflicts"]), 1)
        self.assertEqual(report["conflicts"][0]["kind"], "batch")

        existing = Path(self.temp.name) / "existing.pdf"
        existing.write_bytes(b"existing")
        self.images.rename_variant(
            second["id"], second["variant"]["id"], filename="existing.pdf"
        )
        self.images.set_batch_destination("folder", self.temp.name)
        report = self.images.collision_report()
        existing_conflicts = [
            conflict for conflict in report["conflicts"] if conflict["kind"] == "existing"
        ]
        self.assertEqual(len(existing_conflicts), 1)
        with self.assertRaises(ValueError):
            local_app.safe_pdf_filename("../unsafe.pdf")
        removed = self.images.remove_variant(
            first["id"],
            next(variant["id"] for variant in overridden["variants"] if variant["id"] != original_id),
        )
        self.assertEqual(len(removed["variants"]), 1)
        with self.assertRaises(ValueError):
            self.images.remove_variant(first["id"], removed["variants"][0]["id"])

    def test_variant_settings_are_validated_independently_and_preserve_orientation(self):
        first = self.add(png(3, 2, 6), "first.png")
        second = self.add(png(2, 2), "second.png")
        settings = first["variant"]["settings"].copy()
        self.assertTrue(settings["auto_orient"])
        self.assertEqual(settings["tone_map"], "palette-range")
        self.assertEqual(settings["detail_mode"], "automatic")
        self.assertEqual(settings["charset"], "balanced")
        self.assertEqual(settings["dpi"], 300)
        if not settings["font_path"]:
            self.skipTest("No compatible font available")
        settings.update(invert=True, auto_orient=False, orientation_mode="portrait",
                        detail_mode="block", block_size=2)
        updated = self.images.update_settings(first["id"], settings)
        self.assertEqual(updated["variant"]["page_orientation"], "portrait")
        self.assertEqual(updated["effective_dimensions"], [3, 2])
        self.assertTrue(updated["variant"]["settings"]["invert"])
        settings["auto_orient"] = True
        updated = self.images.update_settings(first["id"], settings)
        self.assertEqual(updated["variant"]["page_orientation"], "portrait")
        settings.update(auto_orient=False, orientation_mode="auto")
        updated = self.images.update_settings(first["id"], settings)
        self.assertEqual(updated["variant"]["page_orientation"], "landscape")
        self.assertFalse(self.images.get(second["id"])["variant"]["settings"]["invert"])
        self.assertEqual(self.images.get(second["id"])["variant"]["page_orientation"], "portrait")

    def test_invalid_settings_rejected_without_changing_saved_variant(self):
        image = self.add(png(3, 2))
        valid = image["variant"]["settings"]
        if not valid["font_path"]:
            self.skipTest("No compatible font available")
        cases = [
            {"color_aware": True, "contrast": "1"},
            {"detail_mode": "block", "block_size": 0},
            {"detail_mode": "block", "block_size": 2, "font_size": 12},
            {"detail_mode": "font", "font_size": 1001},
            {"detail_mode": "automatic", "font_size": 12},
            {"charset": "custom", "characters": ""},
            {"charset": "custom", "characters": "aa"},
            {"charset": "custom", "characters": "é"},
            {"charset": "balanced", "characters": "A"},
            {"page_size": "custom", "page_width": 0, "page_height": 11},
            {"page_size": "custom", "page_width": 201, "page_height": 11},
            {"page_size": "custom", "page_width": float("nan"), "page_height": 11},
            {"margin": 4.25}, {"leading_em": 0}, {"leading_em": 11},
            {"dpi": 0}, {"dpi": 1201}, {"dpi": True},
            {"font_path": "/does/not/exist.ttf"}, {"converter": "/does/not/exist"},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                settings = {**valid, **changes}
                with self.assertRaises(ValueError):
                    self.images.update_settings(image["id"], settings)
                self.assertEqual(self.images.get(image["id"])["variant"]["settings"], valid)
        valid_custom = {**valid, "detail_mode": "font", "font_size": 12,
                        "charset": "custom", "characters": " .@",
                        "page_size": "custom", "page_width": 24, "page_height": 36,
                        "leading_em": 1.2}
        self.images.update_settings(image["id"], valid_custom)

    def test_updating_inactive_variant_settings_preserves_selection(self):
        image = self.add(png(3, 2), "variants.png")
        original_id = image["variant"]["id"]
        duplicated = self.images.add_variant(image["id"], "Second")
        selected_id = duplicated["selected_variant"]
        original = next(item for item in duplicated["variants"] if item["id"] == original_id)
        settings = original["settings"].copy()
        settings["invert"] = True

        updated = self.images.update_variant_settings(image["id"], original_id, settings)

        self.assertEqual(updated["selected_variant"], selected_id)
        self.assertEqual(updated["variant"]["id"], selected_id)
        self.assertTrue(next(item for item in updated["variants"] if item["id"] == original_id)["settings"]["invert"])

    def test_font_upload_is_validated_and_scoped_to_session(self):
        if not self.images.fonts:
            self.skipTest("No compatible font available")
        font = Path(self.images.fonts[0]["path"])
        added = self.images.add_font(io.BytesIO(font.read_bytes()), "custom.ttf")
        self.assertTrue(Path(added["path"]).is_relative_to(self.session.path))
        self.assertIn(added, self.images.list_fonts())
        before = set(self.session.path.iterdir())
        with self.assertRaises(ValueError):
            self.images.add_font(io.BytesIO(b"not a font"), "invalid.ttf")
        self.assertEqual(set(self.session.path.iterdir()), before)

    def test_completed_pdf_delivery_requires_auth_and_allows_blob_preview(self):
        server = local_app.AppServer(self.images)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        job_id = "a" * 32
        pdf = b"%PDF-1.4\nexample\n%%EOF"
        output = self.session.path / "example.pdf"
        output.write_bytes(pdf)
        server.queue.jobs[job_id] = {
            "id": job_id, "status": "completed", "output": str(output),
            "filename": "example.pdf", "destination": {"mode": "browser"},
        }
        server.queue.order.append(job_id)
        local_output = Path(self.temp.name) / "local.pdf"
        local_output.write_bytes(pdf)
        local_job_id = "b" * 32
        server.queue.jobs[local_job_id] = {
            "id": local_job_id, "status": "completed", "output": str(local_output),
            "filename": "local.pdf",
            "destination": {"mode": "folder", "folder": self.temp.name},
        }
        server.queue.order.append(local_job_id)

        def request(path, headers=None, method="GET"):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            connection.request(method, path, headers=headers or {})
            response = connection.getresponse()
            result = response.status, dict(response.getheaders()), response.read()
            connection.close()
            return result

        status, headers, _body = request("/")
        self.assertEqual(status, 200)
        self.assertIn("frame-src blob:", headers["Content-Security-Policy"])
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        auth = {"X-Session-Token": server.token, "Origin": server.origin}
        for action in ("preview", "download"):
            endpoint = f"/api/jobs/{job_id}/{action}"
            self.assertEqual(request(endpoint)[0], 403)
            status, headers, body = request(endpoint, auth)
            self.assertEqual(status, 200)
            self.assertEqual(headers["Content-Type"], "application/pdf")
            self.assertEqual(body, pdf)
            if action == "download":
                self.assertEqual(headers["Content-Disposition"], 'attachment; filename="example.pdf"')
        self.assertEqual(request("/api/jobs.zip")[0], 403)
        status, _headers, body = request("/api/jobs.zip", auth)
        self.assertEqual(status, 200)
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            self.assertEqual(archive.namelist(), ["example.pdf"])
            self.assertEqual(archive.read("example.pdf"), pdf)
        for action in ("preview", "download"):
            status, _headers, _body = request(f"/api/jobs/{local_job_id}/{action}", auth)
            self.assertEqual(status, 404)
        self.assertEqual(request(f"/api/jobs/{job_id}", method="DELETE")[0], 403)
        self.assertEqual(request(f"/api/jobs/{job_id}", auth, "DELETE")[0], 200)
        self.assertFalse(output.exists())
        self.assertEqual(request(f"/api/jobs/{local_job_id}", auth, "DELETE")[0], 200)
        self.assertTrue(local_output.exists())
        self.assertEqual(request("/api/jobs.zip", auth)[0], 404)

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
        status, fonts = request("GET", "/api/fonts", headers=auth)
        self.assertEqual(status, 200)
        if fonts:
            settings = image["variant"]["settings"]
            status, updated = request("POST", f"/api/images/{image['id']}/settings",
                                      json.dumps({**settings, "invert": True}), auth)
            self.assertEqual(status, 200)
            self.assertTrue(updated["variant"]["settings"]["invert"])
            status, error = request("POST", f"/api/images/{image['id']}/settings",
                                    json.dumps({**settings, "color_aware": True, "contrast": "1"}), auth)
            self.assertEqual(status, 400)
            self.assertIn("contrast", error["error"])
            self.assertTrue(self.images.get(image["id"])["variant"]["settings"]["invert"])
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        connection.request("GET", f"/api/images/{image['id']}/source", headers=auth)
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "image/png")
        thumbnail = response.read()
        self.assertTrue(thumbnail.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertTrue(png_dimensions(thumbnail)[0] <= local_app.SOURCE_THUMBNAIL_MAX_EDGE)
        self.assertTrue(png_dimensions(thumbnail)[1] <= local_app.SOURCE_THUMBNAIL_MAX_EDGE)
        connection.close()
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=30)
        connection.request("GET", f"/api/images/{image['id']}/source?auto_orient=1", headers=auth)
        response = connection.getresponse()
        oriented_thumbnail = response.read()
        connection.close()
        self.assertEqual(response.status, 200)
        self.assertTrue(oriented_thumbnail.startswith(b"\x89PNG\r\n\x1a\n"))
        status, changed = request("POST", f"/api/images/{image['id']}/orientation",
                                  json.dumps({"auto_orient": False, "orientation_mode": "auto"}),
                                  auth)
        self.assertEqual(status, 200)
        self.assertEqual(changed["variant"]["page_orientation"], "landscape")
        self.assertEqual(request("POST", "/api/shutdown", b"", auth)[0], 200)
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())

    def test_detail_equivalents_endpoint_uses_saved_settings(self):
        if not self.images.fonts:
            self.skipTest("No compatible font available")
        image = self.add(png(240, 160), "detail.png")
        variant = image["variant"]
        server = local_app.AppServer(self.images)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        auth = {"X-Session-Token": server.token, "Origin": server.origin}
        path = f"/api/images/{image['id']}/variants/{variant['id']}/detail-equivalents"

        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=30)
        connection.request("GET", path, headers=auth)
        response = connection.getresponse()
        automatic = json.loads(response.read())
        connection.close()
        self.assertEqual(response.status, 200)
        self.assertEqual(automatic["block_size"], 1)
        self.assertGreater(automatic["font_size"], 0)

        settings = variant["settings"].copy()
        settings.update(detail_mode="font", block_size=None, font_size=12)
        self.images.update_variant_settings(image["id"], variant["id"], settings)
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=30)
        connection.request("GET", path, headers=auth)
        response = connection.getresponse()
        font = json.loads(response.read())
        connection.close()
        self.assertEqual(response.status, 200)
        self.assertGreaterEqual(font["block_size"], 1)
        self.assertEqual(font["font_size"], 12)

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

    def test_tonal_treatment_mappings_defaults_and_mode_transition(self):
        settings = local_app.default_settings(self.converter, self.images.fonts)
        self.assertFalse(settings["color_aware"])
        self.assertTrue(settings["color_managed"])
        self.assertTrue(settings["palette_cache"])
        self.assertTrue(settings["auto_orient"])
        self.assertEqual(local_app.tonal_treatment(False, "palette-range", "0"), "emphasize-detail")
        self.assertEqual(local_app.tonal_treatment(False, "absolute", "0"), "preserve-brightness")
        self.assertEqual(local_app.tonal_treatment(False, "absolute", "1"), "increase-contrast")
        self.assertEqual(local_app.tonal_treatment(True, "palette-range", "0"), "preserve-color-differences")
        self.assertEqual(local_app.tonal_treatment(True, "absolute", "0"), "match-source-colors")
        for treatment, expected in (
            ("emphasize-detail", (False, "palette-range", "0")),
            ("preserve-brightness", (False, "absolute", "0")),
            ("increase-contrast", (False, "absolute", "1")),
            ("preserve-color-differences", (True, "palette-range", "0")),
            ("match-source-colors", (True, "absolute", "0")),
        ):
            with self.subTest(treatment=treatment):
                changed = local_app.apply_tonal_treatment(settings, treatment)
                self.assertEqual(
                    (changed["color_aware"], changed["tone_map"], changed["contrast"]),
                    expected,
                )
        color = local_app.apply_tonal_treatment(settings, "preserve-color-differences")
        monochrome = local_app.apply_tonal_treatment(color, "emphasize-detail")
        self.assertFalse(monochrome["color_aware"])
        self.assertEqual(monochrome["contrast"], "0")

    def test_metadata_classifier_is_specific_and_recovery_is_saved(self):
        self.assertEqual(local_app.metadata_error_kind("Invalid PNG EXIF orientation"), "orientation")
        self.assertEqual(local_app.metadata_error_kind("Invalid embedded ICC profile"), "color-profile")
        self.assertEqual(local_app.metadata_error_kind("Conflicting PNG sRGB and cHRM metadata"), "color-profile")
        self.assertEqual(local_app.metadata_error_kind("Unsupported JPEG ICC profile"), "color-profile")
        self.assertIsNone(local_app.metadata_error_kind("Converter executable unavailable"))
        self.assertIsNone(local_app.metadata_error_kind("Target font size cannot fit"))

        image = self.add(png(3, 2))
        settings = copy.deepcopy(image["variant"]["settings"])
        settings["retry_without_color_profile"] = True
        updated = self.images.update_variant_settings(image["id"], image["variant"]["id"], settings)
        variant = updated["variant"]
        self.assertTrue(variant["settings"]["retry_without_color_profile"])
        duplicate = self.images.duplicate_variant(image["id"], variant["id"])
        copy_variant = next(item for item in duplicate["variants"] if item["name"] != "Original")
        self.assertTrue(copy_variant["settings"]["retry_without_color_profile"])
        reversed_settings = copy.deepcopy(settings)
        reversed_settings["retry_without_color_profile"] = False
        reversed_image = self.images.update_variant_settings(image["id"], variant["id"], reversed_settings)
        reversed_variant = next(item for item in reversed_image["variants"] if item["id"] == variant["id"])
        self.assertFalse(reversed_variant["settings"]["retry_without_color_profile"])

    def test_preview_error_messages_are_compact_and_actionable(self):
        cases = (
            ("empty rendered cell for character code 32", "Preview too detailed"),
            ("unable to measure the selected font palette", "Preview too detailed"),
            ("image grid cannot fit inside the selected page", "Preview is too large"),
            ("Preview converter unavailable", "converter is unavailable"),
            ("Unable to decode HEIF thumbnail", "could not be previewed"),
            ("Unexpected low-level converter failure", "Check the settings"),
        )
        for detail, expected in cases:
            with self.subTest(detail=detail):
                message = local_app.preview_error_message(detail)
                self.assertIn(expected, message)
                self.assertLessEqual(len(message), 120)

    def test_preview_cache_and_orientation_recovery_are_variant_specific(self):
        image = self.add(png(3, 2))
        variant = image["variant"]
        preview = local_app.PreviewQueue(self.images)
        first_settings = copy.deepcopy(variant["settings"])
        _image, _variant, normal_key = preview.key_for(image["id"], variant["id"])

        first_settings["retry_without_color_profile"] = True
        updated = self.images.update_variant_settings(image["id"], variant["id"], first_settings)
        changed_variant = updated["variant"]
        _image, _variant, recovered_key = preview.key_for(image["id"], changed_variant["id"])
        self.assertNotEqual(normal_key, recovered_key)

        first_settings["retry_without_color_profile"] = False
        first_settings["use_stored_orientation"] = True
        stored = self.images.update_variant_settings(image["id"], variant["id"], first_settings)
        stored_variant = stored["variant"]
        self.assertEqual(stored_variant["page_orientation"], "landscape")
        self.assertTrue(stored_variant["settings"]["use_stored_orientation"])

    def test_converter_detection_and_override_validation(self):
        executable = Path(self.temp.name) / "detected-converter"
        executable.write_text("#!/bin/sh\nexit 0\n")
        executable.chmod(0o755)
        self.assertEqual(local_app.detect_converter(str(executable)), executable.resolve())

        missing = Path(self.temp.name) / "missing-converter"
        self.assertIsNone(local_app.detect_converter(str(missing)))
        non_executable = Path(self.temp.name) / "non-executable-converter"
        non_executable.write_text("not executable")
        non_executable.chmod(0o644)
        self.assertIsNone(local_app.detect_converter(str(non_executable)))

        with mock.patch.dict(os.environ, {"ASCII_ART_CONVERTER": str(executable)}):
            self.assertEqual(local_app.detect_converter(), executable.resolve())

    def test_frontend_simplification_contract(self):
        html = (ROOT / "web" / "index.html").read_text()
        app = (ROOT / "web" / "app.js").read_text()
        for label in (
            "Monochrome", "Color", "Tonal treatment",
            "Invert image colors", "Retry without color profile", "Use stored orientation",
            "Character measurement resolution", "All printable ASCII characters", "Maximum detail",
        ):
            self.assertIn(label, html)
        self.assertIn("Emphasize detail", app)
        self.assertIn("preserve-color-differences", app)
        self.assertIn("match-source-colors", app)
        self.assertIn("increase-contrast", app)
        self.assertNotIn('id="color-managed"', html)
        self.assertNotIn('id="palette-cache"', html)
        self.assertNotIn('id="converter"', html)


if __name__ == "__main__":
    unittest.main()
