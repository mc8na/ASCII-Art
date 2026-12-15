import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class PPMCLITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build_dir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.build_dir.cleanup)
        cls.executable = Path(cls.build_dir.name) / "ppm"
        subprocess.run(
            [
                "gcc",
                "-std=c11",
                "-Wall",
                "-Wextra",
                "-Wpedantic",
                "-g",
                "-o",
                str(cls.executable),
                str(ROOT / "ppm.c"),
            ],
            check=True,
        )

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.directory = Path(self.temp_dir.name)
        self.output = self.directory / "output.txt"

    def run_ppm(self, *args):
        return subprocess.run(
            [str(self.executable), *(str(arg) for arg in args)],
            capture_output=True,
            timeout=10,
        )

    def test_mode_zero_sample_matches_existing_output(self):
        result = self.run_ppm(ROOT / "Ski.ppm", self.output, "0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_bytes(), (ROOT / "Ski.txt").read_bytes())

    def test_mode_zero_grayscale_mapping(self):
        image = self.directory / "gray.ppm"
        image.write_bytes(
            b"P6\n3 1\n255\n" + bytes([0, 0, 0, 128, 128, 128, 255, 255, 255])
        )
        result = self.run_ppm(image, self.output, "0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_bytes(), b"@+`\n")

    def test_missing_arguments_report_usage(self):
        result = self.run_ppm()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Usage:", result.stderr)

    def test_missing_input_reports_error(self):
        result = self.run_ppm(self.directory / "missing.ppm", self.output, "0")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Unable to open", result.stderr)

    def test_truncated_raster_reports_error(self):
        image = self.directory / "truncated.ppm"
        image.write_bytes(b"P6\n2 2\n255\n\xff")
        result = self.run_ppm(image, self.output, "0")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Error loading image", result.stderr)


if __name__ == "__main__":
    unittest.main()
