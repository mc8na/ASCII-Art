import os
import struct
import subprocess
import sys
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


def address_space_limit_supported(limit_bytes):
    if resource is None:
        return False
    code = (
        "import resource; _, hard = resource.getrlimit(resource.RLIMIT_AS); "
        "resource.setrlimit(resource.RLIMIT_AS, (int(__import__('os').environ['ASCII_TEST_AS_LIMIT']), hard))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "ASCII_TEST_AS_LIMIT": str(limit_bytes)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def chunk(kind, data):
    return (struct.pack(">I", len(data)) + kind + data +
            struct.pack(">I", zlib.crc32(kind + data)))


def png(width, height, depth, color, rows, palette=b"", transparency=b"", interlace=False,
        exif=None, gamma=None, srgb=False, icc_profile=None, chrm=None):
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
    metadata = ((chunk(b"eXIf", exif) if exif is not None else b"") +
                (chunk(b"gAMA", struct.pack(">I", gamma)) if gamma is not None else b"") +
                (chunk(b"sRGB", b"\0") if srgb else b"") +
                (chunk(b"iCCP", b"Native test profile\0\0" +
                       zlib.compress(icc_profile)) if icc_profile is not None else b"") +
                (chunk(b"cHRM", struct.pack(">8I", *chrm)) if chrm is not None else b""))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) +
            (chunk(b"PLTE", palette) if palette else b"") +
            (chunk(b"tRNS", transparency) if transparency else b"") +
            metadata + chunk(b"IDAT", zlib.compress(data)) + chunk(b"IEND", b""))


def exif_orientation(orientation):
    return (b"II\x2a\x00\x08\x00\x00\x00\x01\x00"
            b"\x12\x01\x03\x00\x01\x00\x00\x00" +
            struct.pack("<H", orientation) + b"\x00\x00\x00\x00\x00\x00")


def jpeg_with_exif(data, orientation):
    payload = b"Exif\0\0" + exif_orientation(orientation)
    marker = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    return data[:2] + marker + data[2:]


def jpeg_with_icc(data, profile, incomplete=False):
    parts = [profile[index:index + 65519] for index in range(0, len(profile), 65519)]
    count = len(parts) + int(incomplete)
    segments = b""
    for sequence, part in enumerate(parts, 1):
        payload = b"ICC_PROFILE\0" + bytes((sequence, count)) + part
        segments += b"\xff\xe2" + struct.pack(">H", len(payload) + 2) + payload
    return data[:2] + segments + data[2:]


def orient_rows(rows, orientation):
    height, width = len(rows), len(rows[0])
    if orientation == 1:
        return rows
    if orientation == 2:
        return [row[::-1] for row in rows]
    if orientation == 3:
        return [row[::-1] for row in rows[::-1]]
    if orientation == 4:
        return rows[::-1]
    if orientation == 5:
        return [[rows[y][x] for y in range(height)] for x in range(width)]
    if orientation == 6:
        return [[rows[y][x] for y in range(height - 1, -1, -1)] for x in range(width)]
    if orientation == 7:
        return [[rows[y][x] for y in range(height - 1, -1, -1)]
                for x in range(width - 1, -1, -1)]
    return [[rows[y][x] for y in range(height)] for x in range(width - 1, -1, -1)]


class FormatTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.build.cleanup)
        cls.exe = Path(cls.build.name) / "ppm-ascii"
        cls.generator = Path(cls.build.name) / "make-jpeg"
        cls.webp_generator = Path(cls.build.name) / "make-webp"
        cls.icc_generator = Path(cls.build.name) / "make-icc-profile"
        cls.icc_profile = Path(cls.build.name) / "native-test.icc"
        subprocess.run(["gcc", "-std=c11", "-Wall", "-Wextra", "-Wpedantic", "-Werror",
                        "-O2", "-o", str(cls.exe), str(ROOT / "ppm.c"), "-lpng", "-ljpeg",
                        "-lwebpdemux", "-lwebp", "-llcms2", "-lexif"],
                       check=True)
        subprocess.run(["gcc", "-std=c11", "-Wall", "-Wextra", "-Wpedantic", "-Werror",
                        "-O2", "-o", str(cls.generator), str(ROOT / "tests" / "make_jpeg.c"),
                        "-ljpeg"], check=True)
        subprocess.run(["gcc", "-std=c11", "-Wall", "-Wextra", "-Wpedantic", "-Werror",
                        "-O2", "-o", str(cls.webp_generator),
                        str(ROOT / "tests" / "make_webp.c"), "-lwebpmux", "-lwebp"],
                       check=True)
        subprocess.run(["gcc", "-std=c11", "-Wall", "-Wextra", "-Wpedantic", "-Werror",
                        "-O2", "-o", str(cls.icc_generator),
                        str(ROOT / "tests" / "make_icc_profile.c"), "-llcms2"], check=True)
        subprocess.run([str(cls.icc_generator), str(cls.icc_profile)], check=True)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.image = self.directory / "image.data"
        self.output = self.directory / "output.txt"

    def convert(self, mode="0", source=None, **kwargs):
        return subprocess.run([str(self.exe), str(source or self.image), str(self.output), mode],
                              capture_output=True, timeout=60, **kwargs)

    def dimensions(self, source=None, *options):
        return subprocess.run([str(self.exe), "--dimensions", str(source or self.image), *options],
                              capture_output=True, timeout=30)

    def make_jpeg(self, kind="gray", width=32, height=8, progressive=False):
        subprocess.run([str(self.generator), str(self.image), kind, str(width), str(height),
                        "progressive" if progressive else "baseline"], check=True)

    def test_webp_still_image_and_transparency(self):
        subprocess.run([str(self.webp_generator), str(self.image)], check=True)
        result = self.convert()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_bytes(), b"@@  \n")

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

    def test_exif_orientation_dimensions_for_png_jpeg_and_webp(self):
        self.make_jpeg(width=7, height=5)
        jpeg_data = self.image.read_bytes()
        for kind, data, width, height in (
                ("PNG", None, 3, 2),
                ("JPEG", jpeg_data, 7, 5)):
            for orientation in range(1, 9):
                with self.subTest(kind=kind, orientation=orientation):
                    if kind == "PNG":
                        self.image.write_bytes(png(
                            3, 2, 8, 0, [[b"\0"] * 3] * 2,
                            exif=exif_orientation(orientation)))
                    else:
                        self.image.write_bytes(jpeg_with_exif(data, orientation))
                    result = self.dimensions(None, "--auto-orient")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    expected = (height, width) if orientation >= 5 else (width, height)
                    self.assertEqual(result.stdout, f"{expected[0]} {expected[1]}\n".encode())
        for orientation in range(1, 9):
            with self.subTest(kind="WebP", orientation=orientation):
                subprocess.run([str(self.webp_generator), str(self.image),
                                "orientation", str(orientation)], check=True)
                result = self.dimensions(None, "--auto-orient")
                self.assertEqual(result.returncode, 0, result.stderr)
                expected = (3, 4) if orientation >= 5 else (4, 3)
                self.assertEqual(result.stdout, f"{expected[0]} {expected[1]}\n".encode())

    def test_exif_orientations_transform_png_pixels(self):
        source = [[bytes((x * 31, y * 37, (x * 17 + y * 23) % 256))
                   for x in range(7)] for y in range(5)]
        colors = self.directory / "colors.ppm"
        for orientation in range(1, 9):
            results = []
            fixtures = (
                (png(7, 5, 8, 2, source, exif=exif_orientation(orientation)), True),
                (png(7 if orientation < 5 else 5,
                     5 if orientation < 5 else 7, 8, 2,
                     orient_rows(source, orientation)), False),
            )
            for data, auto_orient in fixtures:
                self.image.write_bytes(data)
                command = [str(self.exe), str(self.image), str(self.output), "0",
                           "--palette", str(ROOT / "character_palette.profile"),
                           "--color-grid", str(colors)]
                if auto_orient:
                    command.append("--auto-orient")
                result = subprocess.run(command, capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                results.append((self.output.read_bytes(), colors.read_bytes()))
                colors.unlink()
            self.assertEqual(results[0], results[1], f"orientation {orientation}")

    def test_exif_orientations_transform_webp_pixels(self):
        colors = self.directory / "colors.ppm"
        for orientation in range(1, 9):
            results = []
            fixtures = (("orientation", True), ("orient-pixels", False))
            for operation, auto_orient in fixtures:
                subprocess.run([str(self.webp_generator), str(self.image), operation,
                                str(orientation)], check=True)
                command = [str(self.exe), str(self.image), str(self.output), "0",
                           "--palette", str(ROOT / "character_palette.profile"),
                           "--color-grid", str(colors)]
                if auto_orient:
                    command.append("--auto-orient")
                result = subprocess.run(command, capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                results.append((self.output.read_bytes(), colors.read_bytes()))
                colors.unlink()
            self.assertEqual(results[0], results[1], f"orientation {orientation}")

    def test_exif_orientations_transform_jpeg_pixels(self):
        palette = self.directory / "square.profile"
        lines = (ROOT / "character_palette.profile").read_text(encoding="ascii").splitlines()
        lines = ["advance 1" if line.startswith("advance ") else
                 "leading 1" if line.startswith("leading ") else line for line in lines]
        palette.write_text("\n".join(lines) + "\n", encoding="ascii")
        self.make_jpeg("gray-pattern", width=8, height=8)
        jpeg = self.image.read_bytes()
        colors = self.directory / "colors.ppm"

        def convert(data, auto_orient):
            self.image.write_bytes(data)
            command = [str(self.exe), str(self.image), str(self.output), "0",
                       "--palette", str(palette), "--color-grid", str(colors)]
            if auto_orient:
                command.append("--auto-orient")
            result = subprocess.run(command, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            output = (self.output.read_bytes(), colors.read_bytes())
            colors.unlink()
            return output

        baseline_text, baseline_grid = convert(jpeg, False)
        header = b"P6\n8 8\n65535\n"
        self.assertTrue(baseline_grid.startswith(header))
        pixels = [[tuple(int.from_bytes(baseline_grid[
            len(header) + (y * 8 + x) * 6 + channel * 2:
            len(header) + (y * 8 + x) * 6 + channel * 2 + 2], "big")
                         for channel in range(3)) for x in range(8)] for y in range(8)]
        text_rows = baseline_text.splitlines()
        for orientation in range(1, 9):
            expected_pixels = orient_rows(pixels, orientation)
            expected_width = len(expected_pixels[0])
            expected_height = len(expected_pixels)
            expected_grid = (f"P6\n{expected_width} {expected_height}\n65535\n".encode() +
                             b"".join(struct.pack(">HHH", *pixel)
                                      for row in expected_pixels for pixel in row))
            expected_text = b"\n".join(bytes(row) for row in orient_rows(text_rows, orientation))
            if baseline_text.endswith(b"\n"):
                expected_text += b"\n"
            actual_text, actual_grid = convert(jpeg_with_exif(jpeg, orientation), True)
            with self.subTest(orientation=orientation):
                self.assertEqual(actual_text, expected_text)
                self.assertEqual(actual_grid, expected_grid)

    def test_color_managed_png_gamma_and_srgb_alpha(self):
        linear = png(2, 1, 8, 6, [[bytes((128, 0, 0, 128)),
                                  bytes((64, 64, 64, 255))]], gamma=100000)
        reference = png(2, 1, 8, 6, [[bytes((188, 0, 0, 128)),
                                     bytes((137, 137, 137, 255))]], srgb=True)
        outputs = []
        colors = self.directory / "colors.ppm"
        for data in (linear, reference):
            self.image.write_bytes(data)
            result = subprocess.run(
                [str(self.exe), str(self.image), str(self.output), "0",
                 "--palette", str(ROOT / "character_palette.profile"),
                 "--color-grid", str(colors), "--color-managed"],
                capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            outputs.append((self.output.read_bytes(), colors.read_bytes()))
            colors.unlink()
        self.assertEqual(outputs[0], outputs[1])

    def test_png_gamma_uses_chromaticities_and_rejects_chrm_alone(self):
        chromaticities = (31270, 32900, 68000, 32000, 26500, 69000, 15000, 6000)
        samples = [[bytes((70, 120, 190)), bytes((190, 80, 30))]]
        gamma_image = png(2, 1, 8, 2, samples, gamma=50000, chrm=chromaticities)
        icc_reference = png(
            2, 1, 8, 2, samples, icc_profile=self.icc_profile.read_bytes())
        colors = self.directory / "colors.ppm"
        outputs = []
        for data in (gamma_image, icc_reference):
            self.image.write_bytes(data)
            result = subprocess.run(
                [str(self.exe), str(self.image), str(self.output), "0",
                 "--palette", str(ROOT / "character_palette.profile"),
                 "--color-grid", str(colors), "--color-managed"],
                capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            outputs.append((self.output.read_bytes(), colors.read_bytes()))
            colors.unlink()
        self.assertEqual(outputs[0], outputs[1])

        self.image.write_bytes(png(1, 1, 8, 2, [[bytes((100, 120, 140))]],
                                   chrm=chromaticities))
        result = subprocess.run(
            [str(self.exe), str(self.image), str(self.output), "0", "--color-managed"],
            capture_output=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"PNG cHRM metadata without gAMA", result.stderr)

    def test_non_srgb_icc_profiles_for_all_supported_formats(self):
        profile = self.icc_profile.read_bytes()
        samples = [[bytes((70, 120, 190)), bytes((190, 80, 30))]]
        png_plain = png(2, 1, 8, 2, samples)
        png_profiled = png(2, 1, 8, 2, samples, icc_profile=profile)
        self.make_jpeg("gradient", width=8, height=2)
        jpeg_plain = self.image.read_bytes()
        jpeg_profiled = jpeg_with_icc(jpeg_plain, profile)
        webp_plain_path = self.directory / "plain.webp"
        webp_profiled_path = self.directory / "profiled.webp"
        subprocess.run([str(self.webp_generator), str(webp_plain_path), "color"], check=True)
        subprocess.run([str(self.webp_generator), str(webp_profiled_path), "icc",
                        str(self.icc_profile)], check=True)
        webp_plain = webp_plain_path.read_bytes()
        webp_profiled = webp_profiled_path.read_bytes()

        colors = self.directory / "colors.ppm"
        for kind, untagged, tagged in (
                ("PNG", png_plain, png_profiled),
                ("JPEG", jpeg_plain, jpeg_profiled),
                ("WebP", webp_plain, webp_profiled)):
            results = []
            for data in (untagged, tagged):
                self.image.write_bytes(data)
                result = subprocess.run(
                    [str(self.exe), str(self.image), str(self.output), "0",
                     "--palette", str(ROOT / "character_palette.profile"),
                     "--color-grid", str(colors), "--color-managed"],
                    capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, f"{kind}: {result.stderr}")
                results.append((self.output.read_bytes(), colors.read_bytes()))
                colors.unlink()
            with self.subTest(format=kind):
                self.assertNotEqual(results[0], results[1], "ICC profile was ignored")

    def test_malformed_icc_metadata_is_rejected(self):
        invalid_profile = self.directory / "invalid.icc"
        invalid_profile.write_bytes(b"not an ICC profile")
        self.make_jpeg("rgb", width=8, height=2)
        jpeg_data = self.image.read_bytes()
        fixtures = (
            png(2, 1, 8, 2, [[bytes((10, 20, 30)), bytes((40, 50, 60))]],
                icc_profile=invalid_profile.read_bytes()),
            jpeg_with_icc(jpeg_data, b"x" * 8, incomplete=True),
        )
        webp = self.directory / "invalid-profile.webp"
        subprocess.run([str(self.webp_generator), str(webp), "icc", str(invalid_profile)],
                       check=True)
        fixtures += (webp.read_bytes(),)
        for data in fixtures:
            with self.subTest(format=data[:12]):
                self.image.write_bytes(data)
                self.output.write_bytes(b"keep")
                result = subprocess.run(
                    [str(self.exe), str(self.image), str(self.output), "0", "--color-managed"],
                    capture_output=True, timeout=30)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(result.stderr)
                self.assertEqual(self.output.read_bytes(), b"keep")

    def test_non_rgb_jpeg_icc_is_explicitly_rejected(self):
        self.make_jpeg("gray", width=8, height=2)
        data = jpeg_with_icc(self.image.read_bytes(), self.icc_profile.read_bytes())
        self.image.write_bytes(data)
        result = subprocess.run(
            [str(self.exe), str(self.image), str(self.output), "0", "--color-managed"],
            capture_output=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Unsupported JPEG ICC profile for grayscale or CMYK image",
                      result.stderr)

    def test_invalid_exif_orientation_is_rejected(self):
        invalid = png(1, 1, 8, 0, [[b"\0"]], exif=exif_orientation(9))
        self.image.write_bytes(invalid)
        self.output.write_bytes(b"keep")
        result = subprocess.run(
            [str(self.exe), str(self.image), str(self.output), "0", "--auto-orient"],
            capture_output=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Invalid PNG EXIF orientation", result.stderr)
        self.assertEqual(self.output.read_bytes(), b"keep")

    def test_animated_webp_is_rejected(self):
        subprocess.run([str(self.webp_generator), str(self.image), "animated"], check=True)
        result = self.convert()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Animated WebP images are not supported", result.stderr)

    def test_png_gray_palette_alpha_and_16bit(self):
        fixtures = [
              (png(3, 1, 8, 0, [[b"\0", b"\x80", b"\xff"]]), b"@@ \n"),
            (png(3, 1, 8, 3, [[b"\0", b"\1", b"\2"]],
                  palette=b"\0\0\0" * 3, transparency=b"\xff\x80\0"), b"@@ \n"),
            (png(3, 1, 16, 6, [[b"\0\0"*3 + b"\xff\xff",
                                 b"\0\0"*3 + b"\x80\x00",
                               b"\0\0"*3 + b"\0\0"]]), b"@@ \n"),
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
                        rows = self.output.read_bytes().splitlines()
                        self.assertEqual(len(rows), 4)
                        self.assertTrue(all(len(row) == 32 for row in rows))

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
        if not address_space_limit_supported(64 * 1024 * 1024):
            self.skipTest("host cannot lower RLIMIT_AS on this platform")
        self.make_jpeg(width=4096, height=4096)
        def limit():
            resource.setrlimit(resource.RLIMIT_AS, (64 * 1024 * 1024,) * 2)
        result = self.convert(preexec_fn=limit)
        self.assertEqual(result.returncode, 0, result.stderr)
        expected_rows = (4096 * 2055 + 4096 // 2) // 4096
        with self.output.open("rb") as stream:
            lines = 0
            for line in stream:
                self.assertEqual(len(line), 4097)
                lines += 1
        self.assertEqual(lines, expected_rows)
