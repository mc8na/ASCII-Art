import subprocess
import tempfile
from pathlib import Path

from tests.native_build import pkg_config_flags
from tests.test_formats import jpeg_with_exif, png


ROOT = Path(__file__).resolve().parents[1]
DESTINATION = ROOT / "tests/fixtures/heif"


def run(*arguments):
    subprocess.run(arguments, check=True)


def main():
    DESTINATION.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        source = directory / "source.png"
        second = directory / "second.png"
        color = directory / "color.png"
        icc_source = directory / "icc.png"
        jpeg = directory / "source.jpg"
        jpeg1 = directory / "exif1.jpg"
        jpeg6 = directory / "exif6.jpg"
        icc = directory / "profile.icc"
        row = [bytes((255, 0, 0, 255)), bytes((0, 0, 0, 0)),
               bytes((0, 255, 0, 255)), bytes((0, 0, 255, 255))]
        color_row = [bytes((64, 80, 120, 255)), bytes((128, 64, 50, 128)),
                     bytes((32, 64, 128, 255)), bytes((100, 100, 100, 255))]
        source.write_bytes(png(4, 2, 8, 6, [row, row]))
        second.write_bytes(png(5, 3, 8, 2, [[bytes((0, 0, 0))] * 5] * 3))
        color.write_bytes(png(4, 2, 8, 6, [color_row, color_row]))
        make_jpeg = directory / "make-jpeg"
        make_icc = directory / "make-icc"
        run("gcc", "-O2", "-o", str(make_jpeg), str(ROOT / "tests/make_jpeg.c"),
            *(pkg_config_flags("libjpeg") or ["-ljpeg"]))
        run("gcc", "-O2", "-o", str(make_icc), str(ROOT / "tests/make_icc_profile.c"),
            *(pkg_config_flags("lcms2") or ["-llcms2"]))
        run(str(make_jpeg), str(jpeg), "color", "7", "5", "baseline")
        run(str(make_icc), str(icc))
        jpeg1.write_bytes(jpeg_with_exif(jpeg.read_bytes(), 1))
        jpeg6.write_bytes(jpeg_with_exif(jpeg.read_bytes(), 6))
        icc_source.write_bytes(png(4, 2, 8, 6, [color_row, color_row],
                                   icc_profile=icc.read_bytes()))
        def encode(name, *arguments):
            run("heif-enc", "-L", "-o", str(DESTINATION / name), *map(str, arguments))
        encode("rotated-alpha.heic", "--rotate-cw", "90", source)
        encode("collection.heic", source, second)
        encode("sequence.heic", "-S", source, source)
        encode("exif.heic", jpeg6)
        encode("exif-only.heic", jpeg1)
        encode("icc.heic", "--enable-two-colr-boxes", icc_source)
        encode("p3.heic", "--colour_primaries", "12", "--transfer_characteristic", "13",
               "--matrix_coefficients", "0", color)
        encode("unsupported.avif", "-A", source)


if __name__ == "__main__":
    main()