import importlib.util
import hashlib
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf")
ALTERNATE_FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf")
PROPORTIONAL_FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
HAS_MEASUREMENT_DEPS = (
    importlib.util.find_spec("pymupdf") is not None
    and importlib.util.find_spec("reportlab") is not None
)


@unittest.skipUnless(HAS_MEASUREMENT_DEPS and FONT.exists(),
                     "requires ReportLab, PyMuPDF, and DejaVu Sans Mono")
class CharacterPaletteTests(unittest.TestCase):
    def test_measurement_outputs_are_complete_and_sorted(self):
        with tempfile.TemporaryDirectory() as temporary:
            header = Path(temporary) / "palette.h"
            report = Path(temporary) / "palette.txt"
            profile = Path(temporary) / "palette.profile"
            result = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(ROOT / "measure_palette.py"),
                    "--header",
                    str(header),
                    "--profile",
                    str(profile),
                    "--report",
                    str(report),
                ],
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

            header_text = header.read_text(encoding="ascii")
            measured_section = header_text.split("static const CharacterPaletteEntry measuredPalette[] = {", 1)[1]
            measured_section = measured_section.split("};", 1)[0]
            entries = [
                (int(code, 16), int(darkness))
                for code, darkness in re.findall(r"\{0x([0-9a-f]{2}), (\d+)u\}", measured_section)
            ]
            self.assertEqual(len(entries), 95)
            self.assertEqual({code for code, _ in entries}, set(range(32, 127)))
            self.assertEqual(entries, sorted(entries, key=lambda entry: (entry[1], entry[0])))

            balanced_section = header_text.split("static const CharacterPaletteEntry balancedPalette[] = {", 1)[1]
            balanced_section = balanced_section.split("};", 1)[0]
            balanced = [
                (int(code, 16), int(darkness))
                for code, darkness in re.findall(r"\{0x([0-9a-f]{2}), (\d+)u\}", balanced_section)
            ]
            self.assertEqual(len(balanced), 11)
            self.assertEqual(balanced, sorted(balanced, key=lambda entry: (entry[1], entry[0])))
            self.assertEqual(len({code for code, _ in balanced}), 11)

            report_text = report.read_text(encoding="ascii")
            self.assertIn("rasterization: 300 DPI", report_text)
            self.assertIn("full fixed cell", report_text)
            self.assertEqual(report_text.splitlines()[-1], "".join(chr(code) for code, _ in balanced))
            profile_text = profile.read_text(encoding="ascii")
            self.assertIn(f"font_sha256 {hashlib.sha256(FONT.read_bytes()).hexdigest()}", profile_text)
            self.assertIn("advance 0.60205078125", profile_text)
            self.assertIn("ASCIIART-PALETTE 2", profile_text)
            self.assertIn("font_size 12", profile_text)
            self.assertIn("dpi 300", profile_text)
            self.assertIn("metrics_source hhea", profile_text)
            self.assertIn("leading 1.1640625", profile_text)
            self.assertIn("renderer reportlab-", profile_text)

    def test_measurement_settings_can_be_overridden(self):
        with tempfile.TemporaryDirectory() as temporary:
            profile = Path(temporary) / "custom.profile"
            report = Path(temporary) / "custom.txt"
            result = subprocess.run(
                [
                    sys.executable, "-B", str(ROOT / "measure_palette.py"),
                    "--font-size", "9.5", "--dpi", "144", "--leading-em", "1.3",
                    "--profile", str(profile), "--report", str(report),
                ],
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            profile_text = profile.read_text(encoding="ascii")
            self.assertIn("font_size 9.5", profile_text)
            self.assertIn("dpi 144", profile_text)
            self.assertIn("metrics_source override", profile_text)
            self.assertIn("leading 1.3", profile_text)
            report_text = report.read_text(encoding="ascii")
            self.assertIn("Font size: 9.5 pt", report_text)
            self.assertIn("line spacing: 1.3 em", report_text)

    @unittest.skipUnless(ALTERNATE_FONT.exists(), "requires an alternate monospaced TTF font")
    def test_measurement_accepts_a_different_monospaced_font(self):
        with tempfile.TemporaryDirectory() as temporary:
            profile = Path(temporary) / "bold.profile"
            report = Path(temporary) / "bold.txt"
            result = subprocess.run(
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
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(str(ALTERNATE_FONT), report.read_text(encoding="ascii"))
            self.assertIn(
                f"font_sha256 {hashlib.sha256(ALTERNATE_FONT.read_bytes()).hexdigest()}",
                profile.read_text(encoding="ascii"),
            )

    @unittest.skipUnless(PROPORTIONAL_FONT.exists(), "requires a proportional TTF font")
    def test_measurement_rejects_proportional_fonts(self):
        with tempfile.TemporaryDirectory() as temporary:
            result = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(ROOT / "measure_palette.py"),
                    "--font",
                    str(PROPORTIONAL_FONT),
                    "--profile",
                    str(Path(temporary) / "proportional.profile"),
                    "--report",
                    str(Path(temporary) / "proportional.txt"),
                ],
                capture_output=True,
                timeout=30,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"equal advances", result.stderr)


if __name__ == "__main__":
    unittest.main()
