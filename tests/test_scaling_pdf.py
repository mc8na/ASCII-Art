import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import ascii_conversion
import ascii_pdf

try:
    from pypdf import PdfReader
except ImportError:
    PdfReader = None

try:
    import pymupdf as fitz
except ImportError:
    fitz = None

ROOT = Path(__file__).resolve().parents[1]
FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf")
ALTERNATE_FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf")


class ScalingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.build.cleanup)
        cls.exe = Path(cls.build.name) / "converter"
        subprocess.run(["gcc", "-std=c11", "-Wall", "-Wextra", "-Wpedantic", "-Werror",
                        "-O2", "-o", str(cls.exe), str(ROOT / "ppm.c"), "-lpng", "-ljpeg",
                        "-lwebpdemux", "-lwebp", "-llcms2", "-lexif"],
                       check=True)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.image = Path(self.tmp.name) / "image.ppm"
        self.output = Path(self.tmp.name) / "out.txt"

    def image_data(self, rows, maximum=255):
        samples = b"".join(v.to_bytes(1 if maximum < 256 else 2, "big") * 3
                           for row in rows for v in row)
        self.image.write_bytes(f"P6\n{len(rows[0])} {len(rows)}\n{maximum}\n".encode() + samples)

    def convert(self, *options, mode="0"):
        return subprocess.run([str(self.exe), str(self.image), str(self.output), mode, *options],
                              capture_output=True, timeout=30)

    def test_default_aspect_corrected_dimensions(self):
        self.image_data([[0] * 8 for _ in range(8)])
        self.assertEqual(self.convert().returncode, 0)
        self.assertEqual(self.output.read_bytes(), (b"@" * 8 + b"\n") * 4)

    def test_dimension_preflight_uses_the_image_decoder(self):
        self.image_data([[0] * 7 for _ in range(5)])
        result = subprocess.run(
            [str(self.exe), "--dimensions", str(self.image)],
            capture_output=True, timeout=30
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"7 5\n")
        grid = subprocess.run(
            [str(self.exe), "--grid-dimensions", "7", "5", "2", "0.5", "1"],
            capture_output=True, timeout=30
        )
        self.assertEqual(grid.returncode, 0, grid.stderr)
        self.assertEqual(grid.stdout, b"4 2\n")

        self.image.write_bytes(b"P6\n7 5\n255\n")
        result = subprocess.run(
            [str(self.exe), "--dimensions", str(self.image)],
            capture_output=True, timeout=30
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"7 5\n")
        self.assertNotEqual(self.convert().returncode, 0)

    def test_block_mean_and_partial_blocks(self):
        self.image_data([[0, 255, 255], [0, 255, 255], [255, 255, 0]])
        result = self.convert("--block-size", "2", "--tone-map", "palette-range")
        self.assertEqual(result.returncode, 0, result.stderr)
        # Two block rows, equally weighted during vertical area resampling.
        rows = self.output.read_text(encoding="ascii").splitlines()
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(rows[0]), 2)
        self.assertNotEqual(rows[0][0], rows[0][1])

    def test_uniform_white_survives_fractional_row_weights(self):
        self.image_data([[255] * 3 for _ in range(5)])
        self.assertEqual(self.convert().returncode, 0)
        self.assertEqual(self.output.read_bytes(), b"   \n" * 3)

    def test_fractional_vertical_area_averaging(self):
        self.image_data([[0], [255], [0], [0], [255]])
        self.assertEqual(self.convert("--tone-map", "palette-range").returncode, 0)
        rows = self.output.read_text(encoding="ascii").splitlines()
        self.assertEqual(len(rows), 3)
        self.assertGreater(len(set(rows)), 1)

    def test_color_grid_uses_matching_partial_and_fractional_blocks(self):
        pixels = [
            [(255, 0, 0), (255, 0, 0), (0, 255, 0)],
            [(255, 0, 0), (255, 0, 0), (0, 255, 0)],
            [(0, 0, 255), (0, 0, 255), (255, 255, 255)],
            [(0, 0, 255), (0, 0, 255), (255, 255, 255)],
            [(255, 255, 255), (255, 255, 255), (255, 0, 0)],
        ]
        self.image.write_bytes(
            b"P6\n3 5\n255\n" + bytes(component for row in pixels for pixel in row for component in pixel)
        )
        colors = Path(self.tmp.name) / "colors.ppm"
        profile = ROOT / "character_palette.profile"
        result = self.convert("--block-size", "2", "--palette", profile,
                              "--characters", "@", "--color-grid", colors)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_bytes(), b"@@\n@@\n")
        header = b"P6\n2 2\n65535\n"
        data = colors.read_bytes()
        self.assertTrue(data.startswith(header))
        entries = [line.split() for line in profile.read_text(encoding="ascii").splitlines()[-95:]]
        coverage = next(int(darkness) for code, darkness, _ in entries if code == "64") / 1_000_000
        targets = [(2/3, 0, 1/3), (1/3, 1, 1/3),
                   (2/3, 2/3, 1), (1, 1/3, 1/3)]
        actual = [int.from_bytes(data[index:index + 2], "big")
                  for index in range(len(header), len(data), 2)]
        expected = [round(max(0, min(1, 1 - (1 - channel) / coverage)) * 65535)
                    for target in targets for channel in target]
        self.assertEqual(len(actual), len(expected))
        for value, reference in zip(actual, expected):
            self.assertLessEqual(abs(value - reference), 1)

    def test_color_grid_normalizes_16_bit_samples(self):
        colors = Path(self.tmp.name) / "colors.ppm"
        profile = ROOT / "character_palette.profile"
        for tone in ("absolute", "palette-range"):
            results = []
            for maximum in (255, 65535):
                sample = maximum // 3
                data = b"".join(value.to_bytes(1 if maximum == 255 else 2, "big")
                                for value in (maximum, sample, 0))
                self.image.write_bytes(f"P6\n1 1\n{maximum}\n".encode() + data)
                result = self.convert("--palette", profile, "--characters", "@",
                                      "--color-grid", colors, "--tone-map", tone)
                self.assertEqual(result.returncode, 0, result.stderr)
                results.append(colors.read_bytes())
                colors.unlink()
            self.assertEqual(results[0], results[1])

    def test_inverted_color_grid_matches_complemented_source(self):
        samples = bytes((0, 0, 0, 255, 255, 255, 255, 0, 0,
                         0, 255, 0, 0, 0, 255, 128, 64, 200,
                         31, 82, 244, 120, 120, 120, 240, 190, 160,
                         255, 0, 255, 0, 255, 255, 255, 255, 0,
                         17, 100, 230, 12, 34, 56, 254, 253, 252))
        header = b"P6\n3 5\n255\n"
        colors = Path(self.tmp.name) / "colors.ppm"
        profile = ROOT / "character_palette.profile"
        for block in ("1", "2"):
            for characters in (" .@8", "@"):
                for tone in ("absolute", "palette-range"):
                    with self.subTest(block=block, characters=characters, tone=tone):
                        options = ("--block-size", block, "--palette", profile,
                                   "--characters", characters, "--color-grid", colors,
                                   "--tone-map", tone)
                        self.image.write_bytes(header + bytes(255 - value for value in samples))
                        result = self.convert(*options)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        expected = self.output.read_bytes(), colors.read_bytes()
                        colors.unlink()
                        self.image.write_bytes(header + samples)
                        result = self.convert(*options, "--invert")
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual((self.output.read_bytes(), colors.read_bytes()), expected)
                        colors.unlink()

    def test_color_grid_palette_range_preserves_negative_ink(self):
        self.image.write_bytes(b"P6\n1 1\n255\n" + bytes((244, 149, 89)))
        colors = Path(self.tmp.name) / "colors.ppm"
        profile = ROOT / "character_palette.profile"
        for character in ("@", "."):
            with self.subTest(character=character):
                options = ("--palette", profile, "--characters", character, "--color-grid", colors,
                           "--invert")
                result = self.convert(*options)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(colors.read_bytes(), b"P6\n1 1\n65535\n" + bytes(6))
                colors.unlink()
                result = self.convert(*options, "--tone-map", "palette-range")
                self.assertEqual(result.returncode, 0, result.stderr)
                ink = [int.from_bytes(colors.read_bytes()[-6:][offset:offset + 2], "big")
                       for offset in (0, 2, 4)]
                self.assertEqual(ink, [11 * 257, 106 * 257, 166 * 257])
                self.assertEqual(self.output.read_text(encoding="ascii"), character + "\n")
                colors.unlink()

    def test_color_grid_joint_matching_against_reference(self):
        pixels = [(255, 255, 255), (230, 230, 230), (128, 128, 128),
                  (0, 0, 0), (255, 0, 0), (0, 255, 0), (0, 0, 255), (240, 190, 160),
                  (11, 106, 166)]
        self.image.write_bytes(b"P6\n9 1\n255\n" + bytes(value for pixel in pixels for value in pixel))
        colors = Path(self.tmp.name) / "colors.ppm"
        profile = ROOT / "character_palette.profile"
        entries = [line.split() for line in profile.read_text(encoding="ascii").splitlines()[-95:]]
        palette = [(chr(int(code)), int(darkness)) for code, darkness, _ in entries
                   if chr(int(code)) in " .@8"]
        for tone in ("absolute", "palette-range"):
            with self.subTest(tone=tone):
                result = self.convert("--palette", profile, "--characters", " .@8",
                                      "--color-grid", colors, "--tone-map", tone)
                self.assertEqual(result.returncode, 0, result.stderr)
                expected_characters = []
                expected_colors = []
                for pixel in pixels:
                    target = [component / 255 for component in pixel]
                    if tone == "palette-range":
                        maximum = max(darkness for _, darkness in palette) / 1_000_000
                        target = [1 - maximum * (1 - component) for component in target]
                    candidates = []
                    for character, darkness in palette:
                        coverage = darkness / 1_000_000
                        ink = [int(max(0, min(1, 1 - (1 - component) / coverage)) * 65535 + 0.5)
                               if coverage else 0 for component in target]
                        error = math.sqrt(sum((1 - coverage + coverage * value / 65535 - component) ** 2
                                              for value, component in zip(ink, target)) / 3)
                        candidates.append((character, darkness, ink, error))
                    minimum = min(candidate[3] for candidate in candidates)
                    target_darkness = (1 - sum(weight * component for weight, component in
                                               zip((0.299, 0.587, 0.114), target))) * 1_000_000
                    selected = min((candidate for candidate in candidates if candidate[3] <= minimum + 1/255),
                                   key=lambda candidate: (abs(candidate[1] - target_darkness),
                                                          candidate[1], ord(candidate[0])))
                    expected_characters.append(selected[0])
                    expected_colors.extend(selected[2])
                self.assertEqual(self.output.read_text(encoding="ascii"), "".join(expected_characters) + "\n")
                data = colors.read_bytes().removeprefix(b"P6\n9 1\n65535\n")
                actual = [int.from_bytes(data[index:index + 2], "big") for index in range(0, len(data), 2)]
                self.assertEqual(actual, expected_colors)
                colors.unlink()

    def test_color_grid_palette_range_with_space_only(self):
        self.image.write_bytes(b"P6\n2 1\n255\n" + bytes((0, 0, 0, 11, 106, 166)))
        colors = Path(self.tmp.name) / "colors.ppm"
        result = self.convert("--palette", ROOT / "character_palette.profile", "--characters", " ",
                              "--color-grid", colors, "--tone-map", "palette-range")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_bytes(), b"  \n")
        self.assertEqual(colors.read_bytes(), b"P6\n2 1\n65535\n" + bytes(12))

    def test_color_grid_respects_preset_character_sets(self):
        self.image.write_bytes(b"P6\n3 1\n255\n" + bytes((255, 0, 0, 128, 128, 128, 255, 255, 255)))
        colors = Path(self.tmp.name) / "colors.ppm"
        profile = ROOT / "character_palette.profile"
        entries = [line.split() for line in profile.read_text(encoding="ascii").splitlines()[-95:]]
        allowed = {
            "balanced": {chr(int(code)) for code, _, balanced in entries if balanced == "1"},
            "measured": {chr(int(code)) for code, _, _ in entries},
        }
        for charset in ("balanced", "measured"):
            result = self.convert("--palette", profile, "--charset", charset, "--color-grid", colors)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(set(self.output.read_text(encoding="ascii").rstrip("\n")) <= allowed[charset])
            colors.unlink()

    def test_color_grid_validates_private_output_options(self):
        self.image_data([[0]])
        self.output.write_bytes(b"keep")
        colors = Path(self.tmp.name) / "colors.ppm"
        colors.write_bytes(b"keep")
        profile = ROOT / "character_palette.profile"
        for options in (("--color-grid", colors),
                        ("--palette", profile, "--color-grid", colors),
                        ("--palette", profile, "--color-grid", self.output)):
            with self.subTest(options=options):
                result = self.convert(*options)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.output.read_bytes(), b"keep")
                self.assertEqual(colors.read_bytes(), b"keep")

    def test_conversion_api_validates_requests_and_reads_grid_results(self):
        self.image_data([[0, 255], [128, 64]])
        colors = Path(self.tmp.name) / "colors.ppm"
        request = ascii_conversion.ConversionRequest(
            converter=self.exe, input_path=self.image, text_output=self.output,
            block_size=1, palette=ROOT / "character_palette.profile",
            tone_map="palette-range", color_output=colors,
        )
        result = subprocess.run(request.command(), capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

        converted = ascii_conversion.read_conversion_result(request)
        self.assertEqual(converted.rows, tuple(ascii_conversion.read_grid(self.output)))
        self.assertEqual(
            len(converted.colors), len(converted.rows[0]) * len(converted.rows) * 6
        )

        invalid = ascii_conversion.ConversionRequest(
            converter=self.exe, input_path=self.image, text_output=self.output,
            charset="balanced", characters="x",
        )
        with self.assertRaisesRegex(ValueError, "cannot be combined"):
            invalid.command()


    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires FIFO support")
    def test_scaled_fifo_input(self):
        os.mkfifo(self.image)
        def write_image():
            with self.image.open("wb") as stream:
                stream.write(b"P6\n4 4\n255\n" + b"\x00" * 48)
        writer = threading.Thread(target=write_image, daemon=True)
        writer.start()
        result = self.convert("--block-size", "2")
        writer.join(timeout=10)
        self.assertFalse(writer.is_alive())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_bytes(), b"@@\n")

    def test_reduction_before_quantization_and_contrast(self):
        self.image_data([[20, 20, 220, 220], [20, 20, 220, 220]])
        absolute = self.convert("--block-size", "2", mode="0")
        self.assertEqual(absolute.returncode, 0, absolute.stderr)
        absolute_row = self.output.read_bytes().rstrip(b"\n")
        self.assertEqual(absolute_row[0:1], b"@")
        self.assertNotEqual(absolute_row[1:2], b" ")

        stretched = self.convert("--block-size", "2", mode="1")
        self.assertEqual(stretched.returncode, 0, stretched.stderr)
        stretched_row = self.output.read_bytes().rstrip(b"\n")
        self.assertEqual(stretched_row, b"@ ")
        self.assertNotEqual(absolute_row, stretched_row)

    def test_uniform_16_bit_and_large_block(self):
        self.image_data([[32768] * 3 for _ in range(5)], maximum=65535)
        for mode in ("0", "1"):
            result = self.convert("--block-size", "999", mode=mode)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.output.read_bytes(), b"@\n")

    def test_help_groups_options_and_v1_profile_hint_is_documented(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "ascii_pdf.py"), "--help"],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("shared options:", result.stdout)
        self.assertIn("raster image options (--image)", result.stdout)
        self.assertIn("text/PDF layout and conversion options:", result.stdout)

    def test_palette_profile_controls_character_set_and_cell_ratio(self):
        self.image_data([[0] * 8 for _ in range(8)])
        profile = ROOT / "character_palette.profile"
        result = self.convert("--palette", profile)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_bytes(), (b"@" * 8 + b"\n") * 4)

        entries = [line.split() for line in profile.read_text(encoding="ascii").splitlines()[-95:]]
        balanced = {chr(int(code)) for code, _, selected in entries if selected == "1"}
        self.image_data([[0, 128, 255]])
        result = self.convert("--palette", profile)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(set(self.output.read_text(encoding="ascii").strip()) <= balanced)

        self.image_data([[0] * 8 for _ in range(8)])
        modified_profile = Path(self.tmp.name) / "shorter-cell.profile"
        data = profile.read_text(encoding="ascii").replace(
            "advance 0.60205078125\n", "advance 0.3\n"
        )
        modified_profile.write_text(data, encoding="ascii")
        result = self.convert("--palette", modified_profile)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_bytes(), (b"@" * 8 + b"\n") * 2)

    def test_invalid_options_preserve_output(self):
        self.image_data([[0]])
        self.output.write_bytes(b"keep")
        for args in (("--block-size", "0"), ("--block-size", "-1"),
                     ("--block-size", "999999999999999999999999999999"),
                     ("--block-size",), ("--legacy",),
                     ("--unknown",)):
            with self.subTest(args=args):
                result = self.convert(*args)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(result.stderr)
                self.assertEqual(self.output.read_bytes(), b"keep")


@unittest.skipUnless(PdfReader is not None and fitz is not None and FONT.exists(),
                     "requires pypdf, PyMuPDF, and DejaVu Sans Mono")
class PDFTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.build.cleanup)
        cls.converter = Path(cls.build.name) / "ppm-ascii"
        subprocess.run(["gcc", "-std=c11", "-Wall", "-Wextra", "-Wpedantic", "-Werror",
                        "-O2", "-o", str(cls.converter), str(ROOT / "ppm.c"), "-lpng",
                        "-ljpeg", "-lwebpdemux", "-lwebp", "-llcms2", "-lexif"], check=True)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.input = Path(self.tmp.name) / "art.txt"
        self.output = Path(self.tmp.name) / "art.pdf"

    def convert(self, *options):
        command = [sys.executable, str(ROOT / "ascii_pdf.py"),
                   str(self.input), str(self.output), *options]
        if self.input.suffix.lower() == ".pdf":
            command.extend(("--converter", str(self.converter)))
        return subprocess.run(command,
                              capture_output=True, timeout=30)

    def write_black_ppm(self, path, width, height):
        path.write_bytes(
            f"P6\n{width} {height}\n255\n".encode("ascii")
            + b"\x00\x00\x00" * width * height
        )

    def test_color_aware_pdf_renders_searchable_colored_characters(self):
        self.input = Path(self.tmp.name) / "colors.ppm"
        self.output = Path(self.tmp.name) / "colors.pdf"
        row = bytes([255, 0, 0] * 2 + [255, 255, 255] + [0, 0, 255] * 2)
        self.input.write_bytes(b"P6\n5 4\n255\n" + row * 4)
        result = self.convert("--image", "--color-aware", "--converter", str(self.converter),
                      "--characters", " @", "--block-size", "1", "--font-size", "60")
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = self.output.with_suffix(".txt").read_text(encoding="ascii").splitlines()
        self.assertEqual(rows, ["@@ @@", "@@ @@"])
        self.assertEqual(PdfReader(self.output).pages[0].extract_text().splitlines(), rows)
        with fitz.open(self.output) as document:
            page = document[0]
            spans = [span for block in page.get_text("dict")["blocks"] if "lines" in block
                     for line in block["lines"] for span in line["spans"]]
            self.assertEqual({span["color"] for span in spans if span["text"].strip()},
                             {0xff0000, 0x0000ff})
            pixmap = page.get_pixmap(alpha=False)
            samples = pixmap.samples
            self.assertTrue(any(samples[index] > 200 and samples[index + 1] < 100 and
                                samples[index + 2] < 100 for index in range(0, len(samples), 3)))
            self.assertTrue(any(samples[index] < 100 and samples[index + 1] < 100 and
                                samples[index + 2] > 200 for index in range(0, len(samples), 3)))

    def test_color_aware_invert_pdf_matches_complemented_source(self):
        self.input = Path(self.tmp.name) / "colors.ppm"
        row = bytes([255, 0, 0] * 2 + [255, 255, 255] + [0, 0, 255] * 2)
        header = b"P6\n5 4\n255\n"
        options = ("--image", "--color-aware", "--converter", str(self.converter),
                   "--characters", " @", "--block-size", "1", "--font-size", "60")

        def output_data():
            rows = self.output.with_suffix(".txt").read_text(encoding="ascii").splitlines()
            with fitz.open(self.output) as document:
                spans = [(span["text"], span["color"]) for block in document[0].get_text("dict")["blocks"]
                         if "lines" in block for line in block["lines"] for span in line["spans"]]
            return rows, spans

        self.input.write_bytes(header + bytes(255 - value for value in row) * 4)
        result = self.convert(*options)
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = output_data()
        self.input.write_bytes(header + row * 4)
        result = self.convert(*options, "--invert")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output_data(), expected)
        self.assertEqual({color for text, color in expected[1] if text.strip()},
                         {0x00ffff, 0xffff00, 0x000000})
        self.assertEqual(PdfReader(self.output).pages[0].extract_text().splitlines(), expected[0])

    def test_color_aware_range_default_preserves_dark_negative_colors(self):
        self.input = Path(self.tmp.name) / "colors.ppm"
        row = bytes((244, 149, 89, 196, 119, 72))
        self.input.write_bytes(b"P6\n2 2\n255\n" + row * 2)
        options = ("--image", "--color-aware", "--invert", "--converter", str(self.converter),
                   "--characters", "@", "--block-size", "1", "--font-size", "60")
        results = []
        for tone in ((), ("--tone-map", "palette-range"), ("--tone-map", "absolute")):
            result = self.convert(*options, *tone)
            self.assertEqual(result.returncode, 0, result.stderr)
            with fitz.open(self.output) as document:
                spans = [span for block in document[0].get_text("dict")["blocks"] if "lines" in block
                         for line in block["lines"] for span in line["spans"]]
                results.append([(span["text"], span["color"]) for span in spans])
        self.assertEqual(results[0], results[1])
        self.assertEqual({color for _, color in results[0]}, {0x0b6aa6, 0x3b88b7})
        self.assertEqual({color for _, color in results[2]}, {0x000000})

    def test_color_grid_validation_rejects_bad_data(self):
        from ascii_conversion import read_color_grid

        colors = Path(self.tmp.name) / "colors.ppm"
        for data in (b"", b"P6\n2 1\n65535\n" + b"\x00" * 6,
                     b"P6\n1 1\n65535\n" + b"\x00" * 5,
                     b"P6\n1 1\n65535\n" + b"\x00" * 7):
            with self.subTest(data=data):
                colors.write_bytes(data)
                with self.assertRaises(ValueError):
                    read_color_grid(colors, 1, 1)

    def test_bad_converter_color_grid_does_not_replace_outputs(self):
        import ascii_pdf

        self.input = Path(self.tmp.name) / "input.ppm"
        self.write_black_ppm(self.input, 2, 2)
        paths = (self.output, self.output.with_suffix(".txt"), self.output.with_suffix(".profile"))
        for path in paths:
            path.write_bytes(b"keep")
        original_run = ascii_pdf.run_converter

        def corrupt_color_grid(command, description):
            result = original_run(command, description)
            if "--color-grid" in command:
                Path(command[command.index("--color-grid") + 1]).write_bytes(b"invalid")
            return result

        with patch.object(ascii_pdf, "run_converter", side_effect=corrupt_color_grid):
            with self.assertRaisesRegex(ValueError, "color grid"):
                ascii_pdf.create_image_pdf(self.input, paths[0], paths[1], paths[2], FONT, (612, 792), 36,
                                           converter=self.converter, color_aware=True, font_size=12)
        self.assertTrue(all(path.read_bytes() == b"keep" for path in paths))

    def test_color_aware_rejects_incompatible_options_without_outputs(self):
        self.input = Path(self.tmp.name) / "input.ppm"
        self.write_black_ppm(self.input, 2, 2)
        for option in (("--contrast", "1"),):
            with self.subTest(option=option):
                result = self.convert("--image", "--color-aware", *option)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"--color-aware", result.stderr)
                self.assertFalse(self.output.exists())
                self.assertFalse(self.output.with_suffix(".txt").exists())
                self.assertFalse(self.output.with_suffix(".profile").exists())
        result = self.convert("--color-aware")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"requires --image", result.stderr)
        result = self.convert("--no-palette-cache")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"requires --image", result.stderr)

    def test_palette_cache_reuses_profiles_and_recovers_from_corruption(self):
        self.input = Path(self.tmp.name) / "input.ppm"
        self.write_black_ppm(self.input, 2, 2)
        cache_home = Path(self.tmp.name) / "cache"
        original_run = ascii_pdf.run_converter
        measurement_commands = []

        def count_measurements(command, description):
            if len(command) > 1 and Path(command[1]).name == "measure_palette.py":
                measurement_commands.append(command)
            return original_run(command, description)

        with patch.dict(os.environ, {"XDG_CACHE_HOME": str(cache_home)}):
            with patch.object(ascii_pdf, "run_converter", side_effect=count_measurements):
                for name in ("first", "second"):
                    base = Path(self.tmp.name) / name
                    ascii_pdf.create_image_pdf(
                        self.input, base.with_suffix(".pdf"), base.with_suffix(".txt"),
                        base.with_suffix(".profile"), FONT, (612, 792), 36,
                        converter=self.converter, font_size=12,
                    )
                self.assertEqual(len(measurement_commands), 1)
                cached_profile = next(cache_home.rglob("*.profile"))
                cached_profile.write_bytes(b"corrupt")
                base = Path(self.tmp.name) / "recovered"
                ascii_pdf.create_image_pdf(
                    self.input, base.with_suffix(".pdf"), base.with_suffix(".txt"),
                    base.with_suffix(".profile"), FONT, (612, 792), 36,
                    converter=self.converter, font_size=12,
                )
                self.assertEqual(len(measurement_commands), 2)

                base = Path(self.tmp.name) / "uncached"
                ascii_pdf.create_image_pdf(
                    self.input, base.with_suffix(".pdf"), base.with_suffix(".txt"),
                    base.with_suffix(".profile"), FONT, (612, 792), 36,
                    converter=self.converter, font_size=12, use_palette_cache=False,
                )
                self.assertEqual(len(measurement_commands), 3)

    def test_palette_cache_key_covers_measurement_inputs(self):
        with patch.object(ascii_pdf, "current_renderer_id", return_value="renderer-a"):
            baseline = ascii_pdf.palette_cache_path(FONT, 12, 300, 1.2, "hhea")
            variants = (
                ascii_pdf.palette_cache_path(FONT, 13, 300, 1.2, "hhea"),
                ascii_pdf.palette_cache_path(FONT, 12, 301, 1.2, "hhea"),
                ascii_pdf.palette_cache_path(FONT, 12, 300, 1.3, "hhea"),
                ascii_pdf.palette_cache_path(FONT, 12, 300, 1.2, "override"),
            )
        with patch.object(ascii_pdf, "current_renderer_id", return_value="renderer-b"):
            variants += (ascii_pdf.palette_cache_path(FONT, 12, 300, 1.2, "hhea"),)
        self.assertTrue(all(path != baseline for path in variants))
        if ALTERNATE_FONT.exists():
            alternate = ascii_pdf.palette_cache_path(ALTERNATE_FONT, 12, 300, 1.2, "hhea")
            self.assertNotEqual(alternate, baseline)

    def test_image_outputs_roll_back_when_a_replacement_fails(self):
        directory = Path(self.tmp.name)
        text_output = directory / "image.txt"
        profile_output = directory / "image.profile"
        pdf_output = directory / "image.pdf"
        sources = []
        for name, destination in (("new text", text_output),
                                  ("new profile", profile_output),
                                  ("new pdf", pdf_output)):
            source = directory / f"staged-{name.split()[1]}"
            source.write_bytes(name.encode("ascii"))
            sources.append((source, destination))

        original_commit = ascii_pdf.commit_output
        for fail_at in (1, 2, 3):
            with self.subTest(fail_at=fail_at):
                text_output.unlink(missing_ok=True)
                profile_output.write_bytes(b"old profile")
                pdf_output.write_bytes(b"old pdf")
                calls = 0

                def fail_at_position(source, destination):
                    nonlocal calls
                    calls += 1
                    if calls == fail_at:
                        raise OSError("injected replacement failure")
                    original_commit(source, destination)

                with patch.object(ascii_pdf, "commit_output", side_effect=fail_at_position):
                    with self.assertRaisesRegex(OSError, "injected replacement failure"):
                        ascii_pdf.commit_outputs(tuple(sources))

                self.assertFalse(text_output.exists())
                self.assertEqual(profile_output.read_bytes(), b"old profile")
                self.assertEqual(pdf_output.read_bytes(), b"old pdf")
                self.assertFalse(list(directory.glob(".ascii-backup-*")))

    def test_image_workflow_writes_a_locked_text_pdf_and_profile(self):
        self.input = Path(self.tmp.name) / "image.ppm"
        self.output = Path(self.tmp.name) / "image.pdf"
        self.write_black_ppm(self.input, 256, 256)
        result = self.convert("--image", "--converter", str(self.converter))
        self.assertEqual(result.returncode, 0, result.stderr)

        text_path = self.output.with_suffix(".txt")
        profile_path = self.output.with_suffix(".profile")
        self.assertTrue(text_path.is_file())
        self.assertTrue(profile_path.is_file())
        rows = text_path.read_text(encoding="ascii").splitlines()
        self.assertTrue(rows)
        self.assertEqual(len(rows[0]), 256)
        self.assertEqual(len(rows), 132)
        self.assertTrue(all(len(row) == len(rows[0]) for row in rows))
        self.assertIn(b"--block-size", result.stderr)

        metadata = {}
        for line in profile_path.read_text(encoding="ascii").splitlines()[1:8]:
            key, value = line.split(maxsplit=1)
            metadata[key] = value
        fitted_size = float(metadata["font_size"])
        self.assertGreater(fitted_size, 0)
        self.assertLess(fitted_size, 4)
        from reportlab.pdfbase.ttfonts import TTFont
        font = TTFont("TestFit", str(FONT))
        advance = font.face.charWidths[ord("M")] / 1000
        x_min, y_min, x_max, y_max = (value / 1000 for value in font.face.bbox)
        expected_size = min(
            540 / (256 * advance + max(0, -x_min) + max(0, x_max - advance)),
            720 / (131 * float(metadata["leading"]) + y_max - y_min),
        )
        self.assertAlmostEqual(fitted_size, expected_size)
        self.assertEqual(metadata["dpi"], "300")
        self.assertEqual(metadata["leading"], "1.1640625")
        self.assertTrue(metadata["renderer"].startswith("reportlab-"))

        pdf = PdfReader(self.output)
        extracted = pdf.pages[0].extract_text().splitlines()
        self.assertEqual(extracted, rows)
        sizes = []
        pdf.pages[0].extract_text(
            visitor_text=lambda text, cm, tm, font, size: sizes.append(size)
            if text.strip() else None
        )
        self.assertTrue(sizes)
        self.assertTrue(all(abs(size - fitted_size) < 1e-5 for size in sizes))

        reused = Path(self.tmp.name) / "reused.pdf"
        reuse_result = subprocess.run(
            [
                sys.executable, "-B", str(ROOT / "ascii_pdf.py"),
                str(text_path), str(reused), "--palette", str(profile_path),
            ],
            capture_output=True, timeout=30
        )
        self.assertEqual(reuse_result.returncode, 0, reuse_result.stderr)
        self.assertEqual(PdfReader(reused).pages[0].extract_text().splitlines(), rows)

        mismatched_profile = Path(self.tmp.name) / "mismatched.profile"
        profile_text = profile_path.read_text(encoding="ascii")
        renderer_line = next(line for line in profile_text.splitlines()
                             if line.startswith("renderer "))
        mismatched_profile.write_text(
            profile_text.replace(renderer_line, "renderer reportlab-other,pymupdf-other"),
            encoding="ascii",
        )
        mismatch = subprocess.run(
            [
                sys.executable, "-B", str(ROOT / "ascii_pdf.py"),
                str(text_path), str(Path(self.tmp.name) / "mismatch.pdf"),
                "--palette", str(mismatched_profile),
            ],
            capture_output=True, timeout=30
        )
        self.assertNotEqual(mismatch.returncode, 0)
        self.assertIn(b"renderer version", mismatch.stderr)

        oversized_text = Path(self.tmp.name) / "oversized.txt"
        oversized_text.write_text(("@" * 1000 + "\n") * 100, encoding="ascii")
        too_large = subprocess.run(
            [
                sys.executable, "-B", str(ROOT / "ascii_pdf.py"),
                str(oversized_text), str(Path(self.tmp.name) / "too-large.pdf"),
                "--palette", str(profile_path),
            ],
            capture_output=True, timeout=30
        )
        self.assertNotEqual(too_large.returncode, 0)
        self.assertIn(b"does not fit", too_large.stderr)

    def test_explicit_block_size_shrinks_and_records_final_font_size(self):
        self.input = Path(self.tmp.name) / "explicit.ppm"
        self.output = Path(self.tmp.name) / "explicit.pdf"
        self.write_black_ppm(self.input, 128, 128)
        result = self.convert(
            "--image", "--converter", str(self.converter),
            "--block-size", "1", "--font-size", "12", "--page-size", "4x4"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        profile = self.output.with_suffix(".profile").read_text(encoding="ascii")
        font_size = float(next(line.split()[1] for line in profile.splitlines()
                               if line.startswith("font_size ")))
        self.assertGreater(font_size, 0)
        self.assertLess(font_size, 12)
        rows = self.output.with_suffix(".txt").read_text(encoding="ascii").splitlines()
        self.assertEqual(len(rows[0]), 128)
        self.assertEqual(len(rows), 66)
        reused = Path(self.tmp.name) / "explicit-reused.pdf"
        reuse_result = subprocess.run(
            [
                sys.executable, "-B", str(ROOT / "ascii_pdf.py"),
                str(self.output.with_suffix(".txt")), str(reused),
                "--palette", str(self.output.with_suffix(".profile")),
            ],
            capture_output=True, timeout=30
        )
        self.assertEqual(reuse_result.returncode, 0, reuse_result.stderr)

    def test_manual_reduction_increases_fitted_font_size(self):
        self.input = Path(self.tmp.name) / "image.ppm"
        self.write_black_ppm(self.input, 128, 128)
        options = ("--image", "--converter", str(self.converter))
        result = self.convert(*options)
        self.assertEqual(result.returncode, 0, result.stderr)
        original_profile = self.output.with_suffix(".profile").read_text(encoding="ascii")
        original_size = float(next(line.split()[1] for line in original_profile.splitlines()
                                   if line.startswith("font_size ")))

        result = self.convert(*options, "--block-size", "2")
        self.assertEqual(result.returncode, 0, result.stderr)
        profile = self.output.with_suffix(".profile").read_text(encoding="ascii")
        reduced_size = float(next(line.split()[1] for line in profile.splitlines()
                                  if line.startswith("font_size ")))
        rows = self.output.with_suffix(".txt").read_text(encoding="ascii").splitlines()
        self.assertEqual(len(rows[0]), 64)
        self.assertEqual(len(rows), 33)
        self.assertGreater(reduced_size, original_size)
        self.assertGreater(reduced_size, 12)
        self.assertNotIn(b"Warning:", result.stderr)

        result = self.convert(*options, "--block-size", "2", "--font-size", "12")
        self.assertEqual(result.returncode, 0, result.stderr)
        profile = self.output.with_suffix(".profile").read_text(encoding="ascii")
        self.assertIn("\nfont_size 12\n", profile)
        rows = self.output.with_suffix(".txt").read_text(encoding="ascii").splitlines()
        self.assertEqual(len(rows[0]), 64)

    def test_explicit_font_size_selects_reduction(self):
        self.input = Path(self.tmp.name) / "image.ppm"
        self.write_black_ppm(self.input, 256, 256)
        result = self.convert("--image", "--converter", str(self.converter), "--font-size", "12")
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = self.output.with_suffix(".txt").read_text(encoding="ascii").splitlines()
        self.assertLess(len(rows[0]), 256)
        profile = self.output.with_suffix(".profile").read_text(encoding="ascii")
        self.assertIn("\nfont_size 12\n", profile)

    def test_image_tone_map_preserves_details_and_has_absolute_opt_out(self):
        self.input = Path(self.tmp.name) / "tones.ppm"
        pixels = bytes((58, 50, 44, 244, 149, 89, 247, 247, 247))
        self.input.write_bytes(b"P6\n3 8\n255\n" + pixels * 8)
        options = ("--image", "--converter", str(self.converter),
                   "--font-size", "12", "--block-size", "1")
        result = self.convert(*options)
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = self.output.with_suffix(".txt").read_text(encoding="ascii").splitlines()
        self.assertTrue(all(row == rows[0] for row in rows))
        self.assertEqual(rows[0][-1], " ")
        self.assertEqual(len(set(rows[0])), 3)
        self.assertEqual(PdfReader(self.output).pages[0].extract_text().splitlines(), rows)

        contrast = self.convert(*options, "--contrast", "1")
        self.assertEqual(contrast.returncode, 0, contrast.stderr)
        self.assertEqual(self.output.with_suffix(".txt").read_text(encoding="ascii").splitlines(),
                         rows)

        result = self.convert(*options, "--tone-map", "absolute")
        self.assertEqual(result.returncode, 0, result.stderr)
        absolute = self.output.with_suffix(".txt").read_text(encoding="ascii").splitlines()
        self.assertEqual(absolute[0][0], absolute[0][1])
        self.assertNotEqual(absolute[0][-1], " ")

    def test_invert_image_pdf_matches_inverted_text_grid(self):
        self.input = Path(self.tmp.name) / "invert.ppm"
        self.input.write_bytes(b"P6\n2 8\n255\n" + bytes([0] * 3 + [255] * 3) * 8)
        options = ("--image", "--converter", str(self.converter), "--font-size", "12",
                   "--block-size", "1", "--characters", " .@")
        normal = self.convert(*options)
        self.assertEqual(normal.returncode, 0, normal.stderr)
        rows = self.output.with_suffix(".txt").read_text(encoding="ascii").splitlines()
        self.assertTrue(all(row == "@ " for row in rows))
        inverted = self.convert(*options, "--invert", "--contrast", "1")
        self.assertEqual(inverted.returncode, 0, inverted.stderr)
        inverted_rows = self.output.with_suffix(".txt").read_text(encoding="ascii").splitlines()
        self.assertEqual(inverted_rows, [" @"] * len(rows))
        self.assertEqual(PdfReader(self.output).pages[0].extract_text().splitlines(),
                         inverted_rows)

    def test_invert_pdf_input_and_reject_existing_text_input(self):
        self.input = Path(self.tmp.name) / "source.pdf"
        document = fitz.open()
        for side in (0, 1):
            page = document.new_page(width=144, height=144)
            page.draw_rect(fitz.Rect(side * 72, 0, (side + 1) * 72, 144),
                           color=(0, 0, 0), fill=(0, 0, 0))
        document.save(self.input)
        document.close()
        options = ("--characters", " .@", "--dpi", "72", "--block-size", "4")
        normal = self.convert(*options)
        self.assertEqual(normal.returncode, 0, normal.stderr)
        original = [page.extract_text() for page in PdfReader(self.output).pages]
        inverted = self.convert(*options, "--invert")
        self.assertEqual(inverted.returncode, 0, inverted.stderr)
        actual = [page.extract_text() for page in PdfReader(self.output).pages]
        self.assertEqual(len(actual), 2)
        self.assertTrue(all("@" in page and " " in page for page in original))
        expected = []
        with fitz.open(self.input) as document:
            for index, page in enumerate(document):
                pixmap = page.get_pixmap(colorspace=fitz.csRGB, alpha=False)
                negative = fitz.Pixmap(fitz.csRGB, pixmap.width, pixmap.height,
                                       bytes(255 - value for value in pixmap.samples), False)
                image_path = Path(self.tmp.name) / f"negative-{index}.png"
                grid_path = Path(self.tmp.name) / f"negative-{index}.txt"
                negative.save(str(image_path))
                result = subprocess.run([str(self.converter), str(image_path), str(grid_path), "0",
                                         "--block-size", "4", "--characters", " .@"],
                                        capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                expected.append([row.rstrip() for row in grid_path.read_text().splitlines()])
        self.assertEqual([[row.rstrip() for row in page.splitlines()] for page in actual], expected)

        self.input = Path(self.tmp.name) / "existing.txt"
        self.input.write_text("@ \n", encoding="ascii")
        self.output.write_bytes(b"keep")
        rejected = self.convert("--invert")
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn(b"image/PDF conversion options", rejected.stderr)
        self.assertEqual(self.output.read_bytes(), b"keep")

    def test_unmeasurable_fitted_size_reports_error_without_replacing_outputs(self):
        self.input = Path(self.tmp.name) / "image.ppm"
        self.write_black_ppm(self.input, 128, 128)
        paths = (self.output, self.output.with_suffix(".txt"), self.output.with_suffix(".profile"))
        for path in paths:
            path.write_bytes(b"keep")
        result = self.convert(
            "--image", "--converter", str(self.converter),
            "--page-size", "4x4", "--dpi", "1"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"empty rendered cell", result.stderr)
        self.assertIn(b"increase --dpi or the font size", result.stderr)
        self.assertTrue(all(path.read_bytes() == b"keep" for path in paths))

        self.write_black_ppm(self.input, 1, 1)
        result = self.convert(
            "--image", "--converter", str(self.converter), "--page-size", "200x200"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"1000 pt measurement limit", result.stderr)
        self.assertTrue(all(path.read_bytes() == b"keep" for path in paths))

        result = self.convert(
            "--image", "--converter", str(self.converter),
            "--page-size", "10x10", "--dpi", "1200"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"measurement raster limits", result.stderr)
        self.assertIn(b"reduce --dpi", result.stderr)
        self.assertTrue(all(path.read_bytes() == b"keep" for path in paths))

    def test_pdf_preserves_grid_font_and_page_bounds(self):
        lines = ["@  x ", " `+  ", " xx @"]
        self.input.write_text("\n".join(lines) + "\n", encoding="ascii")
        result = self.convert("--page-size", "24x36", "--landscape")
        self.assertEqual(result.returncode, 0, result.stderr)
        pdf = PdfReader(self.output)
        self.assertEqual(len(pdf.pages), 1)
        page = pdf.pages[0]
        self.assertEqual((float(page.mediabox.width), float(page.mediabox.height)),
                         (36 * 72, 24 * 72))
        captured = []
        def visitor(text, cm, tm, font, size):
            if text.strip():
                captured.append((text.rstrip("\n"), tm[4], tm[5], size))
        page.extract_text(visitor_text=visitor)
        self.assertEqual([item[0] for item in captured], lines)
        embedded = [entry.get_object() for entry in page["/Resources"]["/Font"].values()
                    if "DejaVuSansMono" in str(entry.get_object().get("/BaseFont", ""))]
        self.assertEqual(len(embedded), 1)
        self.assertIn("/FontFile2", embedded[0]["/FontDescriptor"])
        for _, x, y, size in captured:
            self.assertGreaterEqual(x - 0.558594 * size, 36 - 0.01)
            self.assertLessEqual(x + (len(lines[0]) * 1233 / 2048 + 0.12) * size,
                                 36 * 72 - 36 + 0.01)
            self.assertGreaterEqual(y - 0.374512 * size, 36 - 0.01)
            self.assertLessEqual(y + 1.028321 * size, 24 * 72 - 36 + 0.01)

    @unittest.skipUnless(ALTERNATE_FONT.exists(), "requires an alternate monospaced TTF font")
    def test_pdf_input_uses_matching_alternate_font_profile(self):
        profile = Path(self.tmp.name) / "alternate.profile"
        report = Path(self.tmp.name) / "alternate.txt"
        subprocess.run(
            [
                sys.executable,
                "-B",
                str(ROOT / "measure_palette.py"),
                "--font",
                str(ALTERNATE_FONT),
                "--profile",
                str(profile),
                "--report",
                str(report),
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        source = fitz.open()
        source.new_page(width=144, height=144)
        self.input = Path(self.tmp.name) / "source.pdf"
        source.save(self.input)
        source.close()

        result = self.convert("--font", str(ALTERNATE_FONT), "--palette", str(profile),
                              "--charset", "balanced")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertGreater(self.output.stat().st_size, 0)

        mismatch = self.convert("--font", str(FONT), "--palette", str(profile))
        self.assertNotEqual(mismatch.returncode, 0)
        self.assertIn(b"different font file", mismatch.stderr)

    def test_fit_warns_and_default_letter(self):
        self.input.write_text(("@" * 824 + "\n") * 375, encoding="ascii")
        result = self.convert()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"Warning:", result.stderr)
        pdf = PdfReader(self.output)
        self.assertEqual(len(pdf.pages), 1)
        self.assertEqual((float(pdf.pages[0].mediabox.width), float(pdf.pages[0].mediabox.height)),
                         (612, 792))
        self.assertEqual(pdf.pages[0].extract_text().splitlines(), ["@" * 824] * 375)

    def test_invalid_input_and_output_leave_existing_file(self):
        for data in (b"", b"aa\nb\n", b"a\t\n", b"\xff\n"):
            with self.subTest(data=data):
                self.input.write_bytes(data)
                self.output.write_bytes(b"keep")
                result = self.convert()
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(result.stderr)
                self.assertEqual(self.output.read_bytes(), b"keep")
        self.input.write_bytes(b"abc\n")
        for args in (("--page-size", "0x4"), ("--page-size", "201x5"),
                     ("--margin", "5"), ("--font", "/no/such/font")):
            with self.subTest(args=args):
                result = self.convert(*args)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(result.stderr)
                self.assertEqual(self.output.read_bytes(), b"keep")

    def test_refuses_alias_and_symlink(self):
        self.input.write_text("abc\n", encoding="ascii")
        self.output.symlink_to(self.input)
        result = self.convert()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.input.read_bytes(), b"abc\n")
        self.output.unlink()
        os.link(self.input, self.output)
        result = self.convert()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.input.read_bytes(), b"abc\n")

    def test_pdf_input_preserves_all_page_sizes_and_orientation(self):
        self.input = Path(self.tmp.name) / "source.pdf"
        document = fitz.open()
        first = document.new_page(width=288, height=144)
        first.draw_rect(fitz.Rect(10, 10, 278, 134), color=(0, 0, 0), fill=(0, 0, 0))
        second = document.new_page(width=144, height=288)
        second.draw_rect(fitz.Rect(10, 10, 134, 278), color=(0, 0, 0), fill=(0, 0, 0))
        source_sizes = [(page.rect.width, page.rect.height) for page in document]
        document.save(self.input)
        document.close()

        result = self.convert()
        self.assertEqual(result.returncode, 0, result.stderr)
        output = PdfReader(self.output)
        self.assertEqual(len(output.pages), 2)
        for page, size in zip(output.pages, source_sizes):
            self.assertEqual((float(page.mediabox.width), float(page.mediabox.height)), size)
            self.assertTrue(page.extract_text().strip())
