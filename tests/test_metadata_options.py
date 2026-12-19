import contextlib
import io
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

import ascii_conversion
import ascii_pdf
from tests.native_build import converter_flags


ROOT = Path(__file__).resolve().parents[1]


def png_chunk(kind, data):
    return (struct.pack(">I", len(data)) + kind + data +
            struct.pack(">I", zlib.crc32(kind + data)))


def rgb_png(rows, gamma=None, exif=None):
    header = struct.pack(">IIBBBBB", len(rows[0]), len(rows), 8, 2, 0, 0, 0)
    pixels = b"".join(b"\0" + b"".join(bytes(pixel) for pixel in row) for row in rows)
    return (b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", header) +
            (png_chunk(b"gAMA", struct.pack(">I", gamma)) if gamma else b"") +
            (png_chunk(b"eXIf", exif) if exif else b"") +
            png_chunk(b"IDAT", zlib.compress(pixels)) + png_chunk(b"IEND", b""))


class MetadataOptionTests(unittest.TestCase):
    def test_request_flags_are_opt_in(self):
        paths = dict(converter=Path("converter"), input_path=Path("input"),
                     text_output=Path("output"))
        self.assertEqual(ascii_conversion.ConversionRequest(**paths).command(),
                         ["converter", "input", "output", "0"])
        self.assertEqual(
            ascii_conversion.ConversionRequest(
                **paths, auto_orient=True, color_managed=True
            ).command(),
            ["converter", "input", "output", "0", "--auto-orient", "--color-managed"],
        )

    def test_dimension_preflight_receives_flags(self):
        with patch.object(ascii_pdf, "run_converter", return_value="3 7\n") as run:
            self.assertEqual(ascii_pdf.image_dimensions(
                Path("converter"), Path("input"), auto_orient=True, color_managed=True
            ), (3, 7))
        run.assert_called_once_with(
            ["converter", "--dimensions", "input", "--auto-orient", "--color-managed"],
            "inspect image dimensions",
        )

    def test_cli_passes_flags_only_for_image_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "image"
            image.write_bytes(b"image")
            output = Path(directory) / "output.pdf"
            for flag in ("--auto-orient", "--color-managed"):
                with self.subTest(flag=flag), \
                        patch.object(sys, "argv", ["ascii_pdf.py", str(image), str(output), flag]), \
                        contextlib.redirect_stderr(io.StringIO()), \
                        self.assertRaises(SystemExit) as exc:
                    ascii_pdf.main()
                self.assertEqual(exc.exception.code, 2)
            with patch.object(sys, "argv", [
                "ascii_pdf.py", str(image), str(output), "--image",
                "--auto-orient", "--color-managed", "--verbose",
            ]), patch.object(ascii_pdf, "create_image_pdf") as create:
                self.assertEqual(ascii_pdf.main(), 0)
            self.assertTrue(create.call_args.kwargs["auto_orient"])
            self.assertTrue(create.call_args.kwargs["color_managed"])
            self.assertTrue(create.call_args.kwargs["verbose"])


class MetadataImagePDFTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import fitz
            import reportlab
            import fontTools
        except ImportError as exc:
            raise unittest.SkipTest(f"PDF dependencies unavailable: {exc}")
        if not Path(ascii_pdf.DEFAULT_FONT).exists():
            raise unittest.SkipTest("reference font unavailable")
        cls.build = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.build.cleanup)
        cls.converter = Path(cls.build.name) / "ppm-ascii"
        subprocess.run(["gcc", "-std=c11", "-Wall", "-Wextra", "-Wpedantic", "-Werror",
                        "-O2", "-o", str(cls.converter), str(ROOT / "ppm.c"),
                        *converter_flags()],
                       check=True)

    def test_oriented_managed_image_matches_srgb_reference(self):
        import fitz

        # Little-endian TIFF, orientation 6 (rotate 90 degrees clockwise).
        exif = (b"II\x2a\x00\x08\x00\x00\x00\x01\x00"
                b"\x12\x01\x03\x00\x01\x00\x00\x00\x06\x00\x00\x00"
                b"\x00\x00\x00\x00")
        source = [[(64, 0, 255), (128, 255, 0), (255, 64, 128)],
                  [(0, 128, 64), (255, 0, 64), (64, 128, 255)]]
        # PNG gAMA=1 describes linear samples; these are their sRGB equivalents.
        mapped = {0: 0, 64: 137, 128: 188, 255: 255}
        reference = [[tuple(mapped[c] for c in source[y][x]) for y in (1, 0)]
                     for x in range(3)]
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            images = [rgb_png(source, gamma=100000, exif=exif), rgb_png(reference)]
            rendered = []
            for index, data in enumerate(images):
                image = directory / f"{index}.png"
                output = directory / f"{index}.pdf"
                image.write_bytes(data)
                command = [
                    sys.executable, "-B", str(ROOT / "ascii_pdf.py"), str(image), str(output),
                    "--image", "--converter", str(self.converter), "--color-aware",
                    "--tone-map", "absolute", "--block-size", "1", "--font-size", "12",
                    "--no-palette-cache",
                ]
                if index == 0:
                    command.extend(("--auto-orient", "--color-managed"))
                result = subprocess.run(command, capture_output=True, timeout=120)
                self.assertEqual(result.returncode, 0, result.stderr)
                with fitz.open(output) as document:
                    rendered.append((output.with_suffix(".txt").read_bytes(),
                                     document[0].get_pixmap().samples))
            self.assertEqual(rendered[0], rendered[1])


if __name__ == "__main__":
    unittest.main()
