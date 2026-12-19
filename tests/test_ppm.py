import os
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import unittest

import ascii_pdf
from tests.native_build import converter_flags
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
                *converter_flags(),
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

    def test_source_thumbnail_supports_8_and_16_bit_ppm(self):
        for maximum, width_scale in ((255, 1), (65535, 2)):
            with self.subTest(maximum=maximum):
                image = self.directory / f"thumbnail-{maximum}.ppm"
                raster = b"".join(
                    value.to_bytes(width_scale, "big") * 3
                    for value in (0, 128, 255)
                )
                image.write_bytes(f"P6\n3 1\n{maximum}\n".encode() + raster)
                thumbnail = self.directory / f"thumbnail-{maximum}.png"
                result = self.run_ppm("--thumbnail", image, thumbnail, 2)
                self.assertEqual(result.returncode, 0, result.stderr)
                data = thumbnail.read_bytes()
                self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
                self.assertEqual(struct.unpack(">II", data[16:24]), (2, 1))

    def test_grayscale_mapping_with_and_without_contrast(self):
        image = self.directory / "sample.ppm"
        image.write_bytes(b"P6\n4 1\n255\n" + bytes([40] * 3 + [90] * 3 +
                                                   [140] * 3 + [200] * 3))
        for mode, expected in (("0", b"@@@E\n"), ("1", b"@@@ \n")):
            with self.subTest(mode=mode):
                result = self.run_ppm(image, self.output, mode)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.output.read_bytes(), expected)

    def test_mode_zero_grayscale_mapping(self):
        image = self.directory / "gray.ppm"
        image.write_bytes(
            b"P6\n3 1\n255\n" + bytes([0, 0, 0, 128, 128, 128, 255, 255, 255])
        )
        result = self.run_ppm(image, self.output, "0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_bytes(), b"@@ \n")

    def test_explicit_balanced_charset_matches_default(self):
        default = self.run_ppm(ROOT / "Ski.ppm", self.output, "0", "--block-size", "1")
        self.assertEqual(default.returncode, 0, default.stderr)
        expected = self.output.read_bytes()
        explicit = self.run_ppm(ROOT / "Ski.ppm", self.output, "0", "--block-size", "1",
                                "--charset", "balanced")
        self.assertEqual(explicit.returncode, 0, explicit.stderr)
        self.assertEqual(self.output.read_bytes(), expected)

    def test_measured_palettes_map_black_and_white_to_extremes(self):
        image = self.directory / "palette-extremes.ppm"
        image.write_bytes(b"P6\n2 1\n255\n" + bytes([0, 0, 0, 255, 255, 255]))
        for charset in ("measured", "balanced"):
            with self.subTest(charset=charset):
                result = self.run_ppm(image, self.output, "0", "--charset", charset)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.output.read_bytes(), b"@ \n")

    def test_custom_character_set_uses_measured_density(self):
        image = self.directory / "custom-palette.ppm"
        image.write_bytes(
            b"P6\n3 1\n255\n" + bytes([0, 0, 0, 249, 249, 249, 255, 255, 255])
        )
        for characters in (" .@", "@. ", ". @"):
            with self.subTest(characters=characters):
                result = self.run_ppm(image, self.output, "0", "--characters", characters)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.output.read_bytes(), b"@. \n")

        result = self.run_ppm(image, self.output, "0", "--characters", "x")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_bytes(), b"xxx\n")

    def test_palette_range_maps_image_extremes_and_intermediate_tones(self):
        image = self.directory / "tones.ppm"
        for maximum, scale in ((255, 1), (65535, 257)):
            width = 1 if maximum == 255 else 2
            samples = b"".join((value * scale).to_bytes(width, "big") * 3
                               for value in (40, 145, 250))
            image.write_bytes(f"P6\n3 1\n{maximum}\n".encode() + samples)
            for geometry_args in ((), ("--block-size", "1")):
                for contrast in ("0", "1"):
                    with self.subTest(maximum=maximum, contrast=contrast):
                        result = self.run_ppm(
                            image, self.output, contrast, *geometry_args,
                            "--characters", " .@", "--tone-map", "palette-range"
                        )
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(self.output.read_bytes(), b"@. \n")

    def test_palette_range_uses_selected_palette_and_uniform_falls_back_to_absolute(self):
        image = self.directory / "tones.ppm"
        image.write_bytes(b"P6\n2 1\n255\n" + bytes([40] * 3 + [250] * 3))
        for characters, expected in ((".@", b"@.\n"), ("x", b"xx\n")):
            result = self.run_ppm(image, self.output, "0",
                                  "--characters", characters, "--tone-map", "palette-range")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.output.read_bytes(), expected)

        result = self.run_ppm(image, self.output, "0",
                      "--charset", "balanced", "--tone-map", "palette-range")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_bytes(), b"@ \n")

        image.write_bytes(b"P6\n2 1\n255\n" + bytes([250] * 6))
        arguments = (image, self.output, "0", "--characters", " .@")
        result = self.run_ppm(*arguments, "--tone-map", "absolute")
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = self.output.read_bytes()
        result = self.run_ppm(*arguments, "--tone-map", "palette-range")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_bytes(), expected)

    def test_invalid_character_sets_report_errors(self):
        image = self.directory / "invalid-palette.ppm"
        image.write_bytes(b"P6\n1 1\n255\n\x00\x00\x00")
        for options, message in (
            (("--charset", "unknown"), b"Invalid charset"),
            (("--characters", ""), b"1 to 95"),
            (("--characters", "aa"), b"duplicates"),
            (("--characters", "a\n"), b"printable ASCII"),
            (("--charset", "balanced", "--characters", "x"), b"cannot be combined"),
        ):
            with self.subTest(options=options):
                result = self.run_ppm(image, self.output, "0", *options)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertFalse(self.output.exists())

    def test_contrast_stretches_grayscale_without_reversing_polarity(self):
        image = self.directory / "contrast.ppm"
        for maximum, scale in ((255, 1), (65535, 257)):
            with self.subTest(maximum=maximum):
                width = 1 if maximum < 256 else 2
                samples = [value * scale for value in (40, 40, 40, 90, 90, 90, 140, 140, 140)]
                raster = b"".join(value.to_bytes(width, "big") for value in samples)
                image.write_bytes(f"P6\n3 1\n{maximum}\n".encode() + raster)
                normal = self.run_ppm(image, self.output, "0")
                self.assertEqual(normal.returncode, 0, normal.stderr)
                self.assertEqual(self.output.read_bytes(), b"@@@\n")
                stretched = self.run_ppm(image, self.output, "1")
                self.assertEqual(stretched.returncode, 0, stretched.stderr)
                self.assertEqual(self.output.read_bytes(), b"@@ \n")

    def test_invert_matches_complemented_source(self):
        image = self.directory / "invert.ppm"
        negative = self.directory / "negative.ppm"
        values = (0, 25, 26, 40, 90, 127, 128, 140, 200, 230, 249, 250, 254, 255, 17)
        for maximum in (255, 65535):
            width = 1 if maximum == 255 else 2
            samples = [component * (maximum // 255)
                       for value in values for component in (value, 255 - value, value // 2)]
            header = f"P6\n5 3\n{maximum}\n".encode()
            image.write_bytes(header + b"".join(value.to_bytes(width, "big") for value in samples))
            negative.write_bytes(header + b"".join((maximum - value).to_bytes(width, "big")
                                                    for value in samples))
            for geometry in ((), ("--block-size", "2")):
                for mode in ("0", "1"):
                    for palette in ((), ("--charset", "measured"),
                                    ("--charset", "balanced"), ("--characters", " .@")):
                        for tone in ("absolute", "palette-range"):
                            with self.subTest(maximum=maximum, geometry=geometry, mode=mode,
                                              palette=palette, tone=tone):
                                options = (*geometry, *palette, "--tone-map", tone)
                                result = self.run_ppm(negative, self.output, mode, *options)
                                self.assertEqual(result.returncode, 0, result.stderr)
                                expected = self.output.read_bytes()
                                result = self.run_ppm(image, self.output, mode, *options, "--invert")
                                self.assertEqual(result.returncode, 0, result.stderr)
                                self.assertEqual(self.output.read_bytes(), expected)

    def test_invert_measured_custom_and_uniform_palettes(self):
        image = self.directory / "invert-measured.ppm"
        image.write_bytes(b"P6\n3 1\n255\n" + bytes([40] * 3 + [145] * 3 + [250] * 3))
        for geometry in ((), ("--block-size", "1")):
            for mode in ("0", "1"):
                with self.subTest(geometry=geometry, mode=mode):
                    result = self.run_ppm(
                        image, self.output, mode, *geometry, "--characters", " .@",
                        "--tone-map", "palette-range", "--invert"
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.output.read_bytes(), b" .@\n")
        for charset in ("measured", "balanced"):
            result = self.run_ppm(image, self.output, "1", "--charset", charset, "--invert")
            self.assertEqual(result.returncode, 0, result.stderr)
            output = self.output.read_bytes()
            self.assertEqual(output[0], ord(" "))
            self.assertEqual(output[2], ord("@"))
        image.write_bytes(b"P6\n2 1\n255\n" + bytes([255] * 6))
        result = self.run_ppm(image, self.output, "0", "--characters", " .@", "--invert")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_bytes(), b"@@\n")
        result = self.run_ppm(image, self.output, "0", "--characters", "x", "--invert")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_bytes(), b"xx\n")

    def test_v1_profile_is_rejected_by_c_and_python_readers(self):
        image = self.directory / "sample.ppm"
        image.write_bytes(b"P6\n1 1\n255\n" + bytes([128] * 3))
        profile = self.directory / "v1.profile"
        lines = (ROOT / "character_palette.profile").read_text(encoding="ascii").splitlines()
        v1_lines = [
            "ASCIIART-PALETTE 1",
            *lines[1:3],
            lines[3],
            lines[6],
            lines[7],
            *lines[8:],
        ]
        profile.write_text("\n".join(v1_lines) + "\n", encoding="ascii")

        c_result = self.run_ppm(image, self.output, "0", "--palette", profile)
        self.assertNotEqual(c_result.returncode, 0)
        self.assertIn(b"unsupported ASCIIART-PALETTE 1", c_result.stderr)
        self.assertIn(b"Regenerate it", c_result.stderr)

        with self.assertRaisesRegex(ValueError, "ASCIIART-PALETTE 1 is unsupported.*regenerate"):
            ascii_pdf.read_palette_profile(profile, ROOT / "Ski.ppm")

    def test_invert_profile_matches_complement_with_unordered_entries_and_ties(self):
        image = self.directory / "profile-invert.ppm"
        image.write_bytes(b"P6\n2 1\n255\n" + bytes([0] * 3 + [255] * 3))
        profile = self.directory / "unordered.profile"
        lines = (ROOT / "character_palette.profile").read_text(encoding="ascii").splitlines()
        entries = [line.split() for line in lines[8:]]
        next(entry for entry in entries if entry[0] == "96")[1] = "0"
        entries.reverse()
        profile.write_text("\n".join(lines[:8] + [" ".join(entry) for entry in entries]) + "\n",
                           encoding="ascii")
        result = self.run_ppm(image, self.output, "0", "--palette", profile, "--invert")
        self.assertEqual(result.returncode, 0, result.stderr)
        actual = self.output.read_bytes()
        image.write_bytes(b"P6\n2 1\n255\n" + bytes([255] * 3 + [0] * 3))
        result = self.run_ppm(image, self.output, "0", "--palette", profile)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actual, self.output.read_bytes())

    def test_contrast_stretches_luminance_not_individual_channels(self):
        image = self.directory / "color-contrast.ppm"
        image.write_bytes(
            b"P6\n3 1\n255\n" + bytes([0, 0, 100, 100, 0, 0, 0, 100, 0])
        )
        result = self.run_ppm(image, self.output, "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_bytes(), b"@@ \n")

    def test_contrast_leaves_uniform_brightness_unchanged(self):
        image = self.directory / "uniform.ppm"
        fixtures = []
        for maximum, scale in ((255, 1), (65535, 257)):
            width = 1 if maximum < 256 else 2
            for value in (0, 64, 255):
                raster = (value * scale).to_bytes(width, "big") * 6
                fixtures.append((maximum, raster))
        fixtures.append((65535, b"\x2c\x88\x00\x00\x00\x00\x00\x00\x00\x00\x74\xcc"))
        for maximum, raster in fixtures:
            with self.subTest(maximum=maximum, raster=raster):
                image.write_bytes(f"P6\n2 1\n{maximum}\n".encode() + raster)
                normal = self.run_ppm(image, self.output, "0")
                self.assertEqual(normal.returncode, 0, normal.stderr)
                expected = self.output.read_bytes()
                stretched = self.run_ppm(image, self.output, "1")
                self.assertEqual(stretched.returncode, 0, stretched.stderr)
                self.assertEqual(self.output.read_bytes(), expected)

    def test_missing_arguments_report_usage(self):
        result = self.run_ppm()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Usage:", result.stderr)

    def test_invalid_mode_reports_error(self):
        image = self.directory / "pixel.ppm"
        image.write_bytes(b"P6\n1 1\n255\n\x00\x00\x00")
        for mode in ("", "garbage", "0x", "01", " 0", "+1", "-0", "999999999999999999999"):
            with self.subTest(mode=mode):
                result = self.run_ppm(image, self.output, mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"contrast_flag must be 0 or 1", result.stderr)
                self.assertFalse(self.output.exists())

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
    def test_large_image_uses_bounded_memory(self):
        if not address_space_limit_supported(32 * 1024 * 1024):
            self.skipTest("host cannot lower RLIMIT_AS on this platform")
        image = self.directory / "large.ppm"
        width = height = 4096
        with image.open("wb") as stream:
            stream.write(f"P6\n{width} {height}\n255\n".encode())
            for _ in range(height):
                stream.write(b"\x00\x00\x00" * width)

        def limit_memory():
            _, hard = resource.getrlimit(resource.RLIMIT_AS)
            limit = 32 * 1024 * 1024
            if hard != resource.RLIM_INFINITY:
                limit = min(limit, hard)
            resource.setrlimit(resource.RLIMIT_AS, (limit, hard))

        scaled_rows = (height * 2055 + 4096 // 2) // 4096
        result = subprocess.run(
            [str(self.executable), str(image), str(self.output), "0"],
            capture_output=True,
            timeout=120,
            preexec_fn=limit_memory,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.stat().st_size, (width + 1) * scaled_rows)
        with self.output.open("rb") as stream:
            self.assertEqual(stream.readline(), b"@" * width + b"\n")

    def test_full_range_quantization_is_consistent_across_modes_and_depths(self):
        image = self.directory / "boundaries.ppm"
        for maximum, scale in ((255, 1), (65535, 257)):
            with self.subTest(maximum=maximum):
                width = 1 if maximum < 256 else 2
                samples = [value * scale for value in (0, 51, 102, 204, 255)]
                raster = b"".join(value.to_bytes(width, "big") * 3 for value in samples)
                image.write_bytes(f"P6\n5 1\n{maximum}\n".encode() + raster)
                for mode in ("0", "1"):
                    result = self.run_ppm(image, self.output, mode)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.output.read_bytes(), b"@@@a \n")

    def test_balanced_quantization_for_color_samples(self):
        image = self.directory / "colors.ppm"
        colors = ((0, 0, 0), (500, 300, 100), (100, 800, 700), (1000, 1000, 1000))
        raster = b"".join(value.to_bytes(2, "big") for pixel in colors for value in pixel)
        image.write_bytes(b"P6\n4 1\n1000\n" + raster)
        expected = b"@@@ \n"
        for mode in ("0", "1"):
            result = self.run_ppm(image, self.output, mode)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.output.read_bytes(), expected)

    def test_input_aliases_and_output_symlinks_are_rejected(self):
        image = self.directory / "pixel.ppm"
        original = b"P6\n1 1\n255\n\x00\x00\x00"
        image.write_bytes(original)
        hardlink = self.directory / "hardlink"
        os.link(image, hardlink)
        symlink = self.directory / "symlink"
        symlink.symlink_to(image)
        for output in (image, hardlink, symlink):
            with self.subTest(output=output):
                result = self.run_ppm(image, output, "0")
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(result.stderr)
                self.assertEqual(image.read_bytes(), original)
        self.assertTrue(symlink.is_symlink())

    def test_symlink_to_unrelated_output_is_rejected(self):
        image = self.directory / "pixel.ppm"
        image.write_bytes(b"P6\n1 1\n255\n\x00\x00\x00")
        target = self.directory / "target"
        target.write_bytes(b"untouched")
        self.output.symlink_to(target)
        result = self.run_ppm(image, self.output, "0")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"symbolic link", result.stderr)
        self.assertEqual(target.read_bytes(), b"untouched")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires FIFO support")
    def test_nonseekable_input_still_converts(self):
        image = self.directory / "image.fifo"
        os.mkfifo(image)
        process = subprocess.Popen(
            [str(self.executable), str(image), str(self.output), "1"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        def write_image():
            with image.open("wb") as stream:
                stream.write(b"P6\n2 1\n255\n\x40\x40\x40\x80\x80\x80")

        writer = threading.Thread(target=write_image, daemon=True)
        writer.start()
        try:
            _, stderr = process.communicate(timeout=10)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()
        writer.join(timeout=1)
        self.assertFalse(writer.is_alive())
        self.assertEqual(process.returncode, 0, stderr)
        self.assertEqual(self.output.read_bytes(), b"@ \n")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires FIFO support")
    def test_closed_fifo_output_reports_write_failure(self):
        image = self.directory / "pixel.ppm"
        image.write_bytes(b"P6\n512 512\n255\n" + b"\x00\x00\x00" * (512 * 512))
        fifo = self.directory / "output.fifo"
        os.mkfifo(fifo)
        process = subprocess.Popen(
            [str(self.executable), str(image), str(fifo), "0"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        def read_and_close():
            with fifo.open("rb") as stream:
                stream.read(1)

        reader = threading.Thread(target=read_and_close, daemon=True)
        reader.start()
        try:
            _, stderr = process.communicate(timeout=10)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()
        reader.join(timeout=1)
        self.assertFalse(reader.is_alive())
        self.assertGreater(process.returncode, 0)
        self.assertTrue(b"Error writing output" in stderr or
                        b"Error closing output" in stderr, stderr)

    def test_existing_output_is_replaced_and_permissions_preserved(self):
        image = self.directory / "pixel.ppm"
        image.write_bytes(b"P6\n1 1\n255\n\x00\x00\x00")
        self.output.write_bytes(b"old")
        self.output.chmod(0o640)
        result = self.run_ppm(image, self.output, "0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_bytes(), b"@\n")
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o640)

    @unittest.skipUnless(sys.platform.startswith("linux"), "requires GNU linker wrapping")
    def test_failed_atomic_output_preserves_existing_output(self):
        executable = self.directory / "ppm-with-rename-error"
        subprocess.run(
            [
                "gcc", "-std=c11", "-Wall", "-Wextra", "-Wpedantic", "-Werror",
                "-o", str(executable), str(ROOT / "ppm.c"),
                str(ROOT / "tests" / "inject_output_error.c"),
                *converter_flags(),
                "-Wl,--wrap=rename", "-Wl,--wrap=fputc",
            ],
            check=True,
        )
        image = self.directory / "pixel.ppm"
        image.write_bytes(b"P6\n3 1\n255\n" + b"\x00\x00\x00" * 3)
        for failure, message in (("rename", b"Unable to replace output"),
                                 ("write", b"Error writing output")):
            with self.subTest(failure=failure):
                self.output.write_bytes(b"keep existing output")
                env = os.environ.copy()
                env["PPM_TEST_FAIL"] = failure
                result = subprocess.run(
                    [str(executable), str(image), str(self.output), "0"],
                    capture_output=True,
                    timeout=10,
                    env=env,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertEqual(self.output.read_bytes(), b"keep existing output")
                self.assertEqual(list(self.directory.glob(".ppm-tmp-*")), [])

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

    @unittest.skipUnless(sys.platform.startswith("linux"), "requires Linux directory read errors")
    def test_input_read_error_reports_error(self):
        result = self.run_ppm(self.directory, self.output, "0")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Error reading image", result.stderr)
        self.assertFalse(self.output.exists())

    @unittest.skipUnless(sys.platform.startswith("linux"), "requires GNU stdio")
    def test_raster_read_error_reports_error(self):
        executable = self.directory / "ppm-with-read-error"
        subprocess.run(
            [
                "gcc", "-std=c11", "-Wall", "-Wextra", "-Wpedantic", "-Werror",
                "-o", str(executable), str(ROOT / "ppm.c"),
                str(ROOT / "tests" / "inject_read_error.c"), "-Wl,--wrap=fopen",
                *converter_flags(),
            ],
            check=True,
        )
        result = subprocess.run(
            [str(executable), "simulated-read-error", str(self.output), "0"],
            capture_output=True,
            timeout=10,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Error reading image", result.stderr)
        self.assertFalse(self.output.exists())

    @unittest.skipUnless(
        Path("/dev/full").exists()
        and stat.S_ISCHR(Path("/dev/full").stat().st_mode)
        and os.access("/dev/full", os.W_OK),
        "requires writable /dev/full",
    )
    def test_output_write_or_close_failure_reports_error(self):
        image = self.directory / "pixel.ppm"
        image.write_bytes(b"P6\n1 1\n255\n\x00\x00\x00")
        for source in (image, ROOT / "Ski.ppm"):
            with self.subTest(source=source):
                result = self.run_ppm(source, "/dev/full", "0")
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(
                    b"Error writing output file" in result.stderr
                    or b"Error closing output file" in result.stderr,
                    result.stderr,
                )

    def test_header_comments_and_whitespace(self):
        image = self.directory / "comments.ppm"
        image.write_bytes(
            b"P6# after magic\r"
            b"  # before width\n2# after width\n"
            b"1# after height\r255# after maxval\n"
            + bytes([0, 0, 0, 255, 255, 255])
        )
        result = self.run_ppm(image, self.output, "0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_bytes(), b"@ \n")

    def test_raster_separator_and_first_byte_are_preserved(self):
        image = self.directory / "first-byte.ppm"
        for separator in (b" ", b"\t", b"\n", b"\r", b"\v", b"\f"):
            for first_byte in (0, 9, 10, 13, 32, 35, 255):
                with self.subTest(separator=separator, first_byte=first_byte):
                    image.write_bytes(
                        b"P6 1 1 255" + separator + bytes([first_byte, 0, 0])
                    )
                    result = self.run_ppm(image, self.output, "0")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    actual = self.output.read_bytes()
                    reference = self.directory / "reference.ppm"
                    reference.write_bytes(b"P6\n1 1\n255\n" + bytes([first_byte, 0, 0]))
                    result = self.run_ppm(reference, self.output, "0")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.output.read_bytes(), actual)

    def test_supported_maximum_values_and_big_endian_samples(self):
        image = self.directory / "depth.ppm"
        expected = None
        for maximum in (1, 255, 256, 65535):
            with self.subTest(maximum=maximum):
                width = 1 if maximum < 256 else 2
                samples = (0, 0, 0, maximum, 0, 0, 0, maximum, 0,
                           0, 0, maximum, maximum, maximum, maximum)
                raster = b"".join(value.to_bytes(width, "big") for value in samples)
                image.write_bytes(f"P6\n5 1\n{maximum}\n".encode() + raster)
                result = self.run_ppm(image, self.output, "0")
                self.assertEqual(result.returncode, 0, result.stderr)
                converted = self.output.read_bytes()
                self.assertEqual(len(converted), 6)
                self.assertEqual(converted[0:1], b"@")
                self.assertEqual(converted[-2:-1], b" ")
                if expected is None:
                    expected = converted
                else:
                    self.assertEqual(converted, expected)

    def test_equivalent_midtones_across_sample_depths(self):
        image = self.directory / "midtones.ppm"
        for maximum, sample in ((2, 1), (256, 128), (65534, 32767)):
            with self.subTest(maximum=maximum):
                width = 1 if maximum < 256 else 2
                raster = sample.to_bytes(width, "big") * 3
                image.write_bytes(f"P6\n1 1\n{maximum}\n".encode() + raster)
                result = self.run_ppm(image, self.output, "0")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.output.read_bytes(), b"@\n")

    def test_16_bit_mixed_color_uses_big_endian_sample_values(self):
        image = self.directory / "color-16.ppm"
        image.write_bytes(b"P6\n1 1\n65535\n\x12\x34\xab\xcd\xfe\xdc")
        result = self.run_ppm(image, self.output, "0")
        self.assertEqual(result.returncode, 0, result.stderr)
        actual = self.output.read_bytes()
        image.write_bytes(b"P6\n1 1\n255\n" + bytes((18, 171, 254)))
        result = self.run_ppm(image, self.output, "0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actual, self.output.read_bytes())

    def test_invalid_headers_report_error(self):
        image = self.directory / "invalid-header.ppm"
        headers = (
            b"P3\n1 1\n255\n",
            b"P6x 1 1 255\n",
            b"P6\n1x 1\n255\n",
            b"P6\n1 1\n0\n",
            b"P6\n1 1\n65536\n",
            b"P6\n1 1\n255x",
            b"P6\n1 1\n255# unterminated",
        )
        for header in headers:
            with self.subTest(header=header):
                image.write_bytes(header)
                result = self.run_ppm(image, self.output, "0")
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(result.stderr)

    def test_out_of_range_samples_report_error(self):
        image = self.directory / "invalid-sample.ppm"
        for maximum, raster in ((100, bytes([101, 0, 0])),
                                (256, b"\x01\x01\x00\x00\x00\x00")):
            with self.subTest(maximum=maximum):
                image.write_bytes(f"P6\n1 1\n{maximum}\n".encode() + raster)
                result = self.run_ppm(image, self.output, "0")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"Invalid pixel value", result.stderr)

    def test_truncated_16_bit_raster_reports_error(self):
        image = self.directory / "truncated-16.ppm"
        image.write_bytes(b"P6\n1 1\n256\n\x01\x00\x00")
        result = self.run_ppm(image, self.output, "0")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Error loading image", result.stderr)


if __name__ == "__main__":
    unittest.main()
