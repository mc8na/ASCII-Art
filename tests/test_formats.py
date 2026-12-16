import os
import struct
import subprocess
import tempfile
import threading
import unittest
import zlib
from pathlib import Path

try:
    import resource
except ImportError:
    resource = None

ROOT = Path(__file__).resolve().parents[1]


def chunk(kind, data):
    return (struct.pack(">I", len(data)) + kind + data +
            struct.pack(">I", zlib.crc32(kind + data)))


def png(width, height, depth, color, rows, palette=b"", transparency=b"", interlace=False):
    header = struct.pack(">IIBBBBB", width, height, depth, color, 0, 0, int(interlace))
    data = b""
    if interlace:
        for x0, y0, dx, dy in ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8),
                               (2, 0, 4, 4), (0, 2, 2, 4), (1, 0, 2, 2),
                               (0, 1, 1, 2)):
            for y in range(y0, height, dy):
                pixels = rows[y][x0::dx]
                if pixels:
                    data += b"\0" + b"".join(pixels)
    else:
        data = b"".join(b"\0" + b"".join(row) for row in rows)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) +
            (chunk(b"PLTE", palette) if palette else b"") +
            (chunk(b"tRNS", transparency) if transparency else b"") +
            chunk(b"IDAT", zlib.compress(data)) + chunk(b"IEND", b""))


class FormatTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.build.cleanup)
        cls.exe = Path(cls.build.name) / "ppm-ascii"
        cls.generator = Path(cls.build.name) / "make-jpeg"
        cls.webp_generator = Path(cls.build.name) / "make-webp"
        subprocess.run(["gcc", "-std=c11", "-Wall", "-Wextra", "-Wpedantic", "-Werror",
                        "-O2", "-o", str(cls.exe), str(ROOT / "ppm.c"), "-lpng", "-ljpeg", "-lwebp"],
                       check=True)
        subprocess.run(["gcc", "-std=c11", "-Wall", "-Wextra", "-Wpedantic", "-Werror",
                        "-O2", "-o", str(cls.generator), str(ROOT / "tests" / "make_jpeg.c"),
                        "-ljpeg"], check=True)
        subprocess.run(["gcc", "-std=c11", "-Wall", "-Wextra", "-Wpedantic", "-Werror",
                        "-O2", "-o", str(cls.webp_generator),
                        str(ROOT / "tests" / "make_webp.c"), "-lwebpmux", "-lwebp"],
                       check=True)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.image = self.directory / "image.data"
        self.output = self.directory / "output.txt"

    def convert(self, mode="0", source=None, **kwargs):
        return subprocess.run([str(self.exe), str(source or self.image), str(self.output), mode,
                               "--legacy"],
                              capture_output=True, timeout=60, **kwargs)

    def dimensions(self, source=None):
        return subprocess.run([str(self.exe), "--dimensions", str(source or self.image)],
                              capture_output=True, timeout=30)

    def make_jpeg(self, kind="gray", width=32, height=8, progressive=False):
        subprocess.run([str(self.generator), str(self.image), kind, str(width), str(height),
                        "progressive" if progressive else "baseline"], check=True)

    def test_webp_still_image_and_transparency(self):
        subprocess.run([str(self.webp_generator), str(self.image)], check=True)
        result = self.convert()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_bytes(), b"@+``\n")

    def test_dimensions_for_supported_formats(self):
        self.image.write_bytes(png(3, 2, 8, 0, [[b"\0"] * 3] * 2))
        result = self.dimensions()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"3 2\n")

        self.make_jpeg(width=7, height=5)
        result = self.dimensions()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"7 5\n")

        subprocess.run([str(self.webp_generator), str(self.image)], check=True)
        result = self.dimensions()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"4 1\n")

    def test_animated_webp_is_rejected(self):
        subprocess.run([str(self.webp_generator), str(self.image), "animated"], check=True)
        result = self.convert()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Animated WebP images are not supported", result.stderr)

    def test_png_gray_palette_alpha_and_16bit(self):
        fixtures = [
            (png(3, 1, 8, 0, [[b"\0", b"\x80", b"\xff"]]), b"@+`\n"),
            (png(3, 1, 8, 3, [[b"\0", b"\1", b"\2"]],
                 palette=b"\0\0\0" * 3, transparency=b"\xff\x80\0"), b"@x`\n"),
            (png(3, 1, 16, 6, [[b"\0\0"*3 + b"\xff\xff",
                                 b"\0\0"*3 + b"\x80\x00",
                                 b"\0\0"*3 + b"\0\0"]]), b"@x`\n"),
        ]
        for data, expected in fixtures:
            with self.subTest(data=data[:30]):
                self.image.write_bytes(data)
                for mode in ("0", "1"):
                    result = self.convert(mode)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.output.read_bytes(), expected)

    def test_interlaced_rgb_and_contrast(self):
        rows = [[bytes((x * 20, y * 20, 40)) for x in range(9)] for y in range(9)]
        plain = png(9, 9, 8, 2, rows)
        interlaced = png(9, 9, 8, 2, rows, interlace=True)
        for mode in ("0", "1"):
            self.image.write_bytes(plain)
            self.assertEqual(self.convert(mode).returncode, 0)
            expected = self.output.read_bytes()
            self.image.write_bytes(interlaced)
            result = self.convert(mode)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.output.read_bytes(), expected)

    def test_png_16bit_precision_matches_ppm(self):
        samples = [(100, 40000, 65535, 32768), (32512, 32512, 32512, 65535),
                   (65535, 0, 17000, 0)]
        rows = [[b"".join(struct.pack(">H", value) for value in pixel)
                 for pixel in samples]]
        image = png(3, 1, 16, 6, rows)
        composite = [[(value * pixel[3] + 65535 * (65535 - pixel[3]) + 32767) // 65535
                      for value in pixel[:3]] for pixel in samples]
        ppm = b"P6\n3 1\n65535\n" + b"".join(
            struct.pack(">H", value) for pixel in composite for value in pixel)
        for mode in ("0", "1"):
            self.image.write_bytes(ppm)
            self.assertEqual(self.convert(mode).returncode, 0)
            expected = self.output.read_bytes()
            self.image.write_bytes(image)
            result = self.convert(mode)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.output.read_bytes(), expected)

    def test_color_grid_png_alpha_matches_composited_16bit_ppm(self):
        samples = [(100, 40000, 65535, 32768), (32512, 32512, 32512, 65535),
                   (65535, 0, 17000, 0)]
        rows = [[b"".join(struct.pack(">H", value) for value in pixel) for pixel in samples]]
        image = png(3, 1, 16, 6, rows)
        composite = [[(value * pixel[3] + 65535 * (65535 - pixel[3]) + 32767) // 65535
                      for value in pixel[:3]] for pixel in samples]
        ppm = b"P6\n3 1\n65535\n" + b"".join(
            struct.pack(">H", value) for pixel in composite for value in pixel)
        negative = b"P6\n3 1\n65535\n" + b"".join(
            struct.pack(">H", 65535 - value) for pixel in composite for value in pixel)
        colors = self.directory / "colors.ppm"
        for tone in ("absolute", "palette-range"):
            for inputs in (((ppm, False), (image, False)), ((negative, False), (image, True))):
                results = []
                for data, invert in inputs:
                    self.image.write_bytes(data)
                    result = subprocess.run(
                        [str(self.exe), str(self.image), str(self.output), "0", "--palette",
                         str(ROOT / "character_palette.profile"), "--color-grid", str(colors),
                         "--tone-map", tone, *(["--invert"] if invert else [])],
                        capture_output=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    results.append((self.output.read_bytes(), colors.read_bytes()))
                    colors.unlink()
                self.assertEqual(results[0], results[1])

    def test_jpeg_baseline_progressive_and_cmyk(self):
        for kind in ("gray", "rgb", "cmyk"):
            for progressive in (False, True):
                with self.subTest(kind=kind, progressive=progressive):
                    self.make_jpeg(kind, progressive=progressive)
                    for mode in ("0", "1"):
                        result = self.convert(mode)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        if kind == "rgb" and mode == "0":
                            expected = b"X" * 16 + b"+" * 16 + b"\n"
                        else:
                            expected = b"@" * 16 + b"`" * 16 + b"\n"
                        self.assertEqual(self.output.read_bytes(), expected * 8)

    def test_pipe_input(self):
        self.make_jpeg()
        jpeg = self.image.read_bytes()
        fixtures = (png(1, 1, 8, 0, [[b"\0"]]), jpeg)
        for data in fixtures:
            fifo = self.directory / "input.fifo"
            os.mkfifo(fifo)
            def write_input():
                with fifo.open("wb") as stream:
                    stream.write(data)
            thread = threading.Thread(target=write_input)
            thread.start()
            result = self.convert(source=fifo)
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
            fifo.unlink()
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_first_image_only(self):
        self.make_jpeg()
        jpeg = self.image.read_bytes()
        for data in (png(1, 1, 8, 0, [[b"\0"]]), jpeg):
            self.image.write_bytes(data)
            result = self.convert()
            self.assertEqual(result.returncode, 0, result.stderr)
            expected = self.output.read_bytes()
            self.image.write_bytes(data + b"not a second image")
            result = self.convert()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.output.read_bytes(), expected)

    def test_corrupt_and_truncated_preserve_output(self):
        valid_png = png(1, 1, 8, 0, [[b"\0"]])
        self.make_jpeg()
        valid_jpeg = self.image.read_bytes()
        bad_png = bytearray(valid_png)
        bad_png[-5] ^= 1
        bad_jpeg = bytearray(valid_jpeg)
        bad_jpeg[2:4] = b"\xff\x00"
        for data in (b"not an image", valid_png[:-5], bytes(bad_png),
                     valid_jpeg[:-2], bytes(bad_jpeg)):
            with self.subTest(data=data[:10]):
                self.image.write_bytes(data)
                self.output.write_bytes(b"keep")
                result = self.convert()
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(result.stderr)
                self.assertEqual(self.output.read_bytes(), b"keep")

    @unittest.skipUnless(resource is not None and hasattr(resource, "RLIMIT_AS"),
                         "requires RLIMIT_AS")
    def test_large_baseline_jpeg_under_memory_limit(self):
        self.make_jpeg(width=4096, height=4096)
        def limit():
            resource.setrlimit(resource.RLIMIT_AS, (64 * 1024 * 1024,) * 2)
        result = self.convert(preexec_fn=limit)
        self.assertEqual(result.returncode, 0, result.stderr)
        with self.output.open("rb") as stream:
            lines = 0
            for line in stream:
                self.assertEqual(len(line), 4097)
                lines += 1
        self.assertEqual(lines, 4096)
