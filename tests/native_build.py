import shlex
import subprocess


def pkg_config_flags(*packages):
    try:
        result = subprocess.run(
            ["pkg-config", "--cflags", "--libs", *packages],
            check=True, capture_output=True, text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return []
    return shlex.split(result.stdout)


def converter_flags():
    return pkg_config_flags(
        "libpng", "libjpeg", "libwebpdemux", "libwebp", "libexif", "lcms2", "libheif", "libtiff-4",
    ) or ["-lpng", "-ljpeg", "-lwebpdemux", "-lwebp", "-lexif", "-llcms2", "-lheif", "-ltiff"]