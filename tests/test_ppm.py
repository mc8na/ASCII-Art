import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    import resource
except ImportError:
    resource = None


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

    def test_invalid_and_overflowing_dimensions_report_error(self):
        image = self.directory / "invalid-size.ppm"
        dimensions = [
            b"0 1",
            b"1 0",
            b"-1 1",
            b"1 -1",
            b"18446744073709551616 1",
            b"18446744073709551615 2",
            b"6148914691236517206 1",
        ]
        for size in dimensions:
            with self.subTest(size=size):
                image.write_bytes(b"P6\n" + size + b"\n255\n")
                result = self.run_ppm(image, self.output, "0")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"Invalid image size", result.stderr)

    @unittest.skipUnless(resource and hasattr(resource, "RLIMIT_AS"), "requires RLIMIT_AS")
    def test_failed_image_allocation_reports_error(self):
        image = self.directory / "large.ppm"
        image.write_bytes(b"P6\n100000000 1\n255\n")

        def limit_memory():
            _, hard = resource.getrlimit(resource.RLIMIT_AS)
            limit = 64 * 1024 * 1024
            if hard != resource.RLIM_INFINITY:
                limit = min(limit, hard)
            resource.setrlimit(resource.RLIMIT_AS, (limit, hard))

        result = subprocess.run(
            [str(self.executable), str(image), str(self.output), "0"],
            capture_output=True,
            timeout=10,
            preexec_fn=limit_memory,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Unable to allocate memory", result.stderr)

    def test_unterminated_header_reports_error(self):
        image = self.directory / "unterminated.ppm"
        for header in (b"P6\n# comment", b"P6\n1 1\n255"):
            with self.subTest(header=header):
                image.write_bytes(header)
                result = self.run_ppm(image, self.output, "0")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"Invalid image header", result.stderr)

    def test_unwritable_output_reports_error(self):
        result = self.run_ppm(ROOT / "Ski.ppm", self.directory / "missing" / "out", "0")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Unable to open", result.stderr)


if __name__ == "__main__":
    unittest.main()
