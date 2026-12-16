#!/usr/bin/env python3
"""Lay out a rectangular ASCII art file on one printable PDF page."""

import argparse
import math
import os
from pathlib import Path
import stat
import sys
import tempfile

DEFAULT_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"
REFERENCE_ADVANCE = 1233 / 2048
LEADING = 1.2
MAX_PAGE_POINTS = 14400


def parse_page(value):
    sizes = {"letter": (8.5, 11), "a4": (210 / 25.4, 297 / 25.4)}
    if value.lower() in sizes:
        return sizes[value.lower()]
    try:
        width, height = value.lower().split("x")
        dimensions = (float(width), float(height))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("use Letter, A4, or WIDTHxHEIGHT in inches") from exc
    if not all(math.isfinite(n) and 0 < n <= MAX_PAGE_POINTS / 72 for n in dimensions):
        raise argparse.ArgumentTypeError("page dimensions must be positive and at most 200 inches")
    return dimensions


def parse_margin(value):
    try:
        margin = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("margin must be a nonnegative number of inches") from exc
    if not math.isfinite(margin) or margin < 0:
        raise argparse.ArgumentTypeError("margin must be a nonnegative number of inches")
    return margin


def read_grid(path):
    data = path.read_bytes()
    rows = data.split(b"\n")
    if rows[-1] == b"":
        rows.pop()
    if not rows or not rows[0]:
        raise ValueError("input must contain a nonempty rectangular grid")
    width = len(rows[0])
    if any(len(row) != width for row in rows):
        raise ValueError("input rows must all have the same number of characters")
    if any(byte < 32 or byte > 126 for row in rows for byte in row):
        raise ValueError("input must contain only printable ASCII characters and LF line endings")
    return [row.decode("ascii") for row in rows]


def render(rows, output, font_path, page, margin):
    try:
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont, TTFError
        from reportlab.pdfgen import canvas
    except ImportError as exc:
        raise ValueError("ReportLab is required; install requirements.txt") from exc

    try:
        font = TTFont("ASCIIArtMono", str(font_path))
    except (OSError, TTFError) as exc:
        raise ValueError(f"unable to load font '{font_path}': {exc}") from exc
    for code in range(32, 127):
        width = font.face.charWidths.get(code)
        if width is None or abs(width / 1000 - REFERENCE_ADVANCE) > 0.000001:
            raise ValueError("font must be monospaced with the DejaVu Sans Mono reference advance")
    pdfmetrics.registerFont(font)
    advance = font.face.charWidths[ord("M")] / 1000
    x_min, y_min, x_max, y_max = (v / 1000 for v in font.face.bbox)
    left = max(0, -x_min)
    right = max(0, x_max - advance)
    width_units = len(rows[0]) * advance + left + right
    height_units = (len(rows) - 1) * LEADING + y_max - y_min
    available_width, available_height = (dimension - 2 * margin for dimension in page)
    if available_width <= 0 or available_height <= 0:
        raise ValueError("margins leave no printable area")
    size = min(available_width / width_units, available_height / height_units)
    if size < 4:
        print(f"Warning: fitted font size is {size:.2f} pt and may be difficult to read", file=sys.stderr)

    # Use the font bounding box, including overhang, to center and fit all glyphs.
    x = (page[0] - width_units * size) / 2 + left * size
    baseline = (page[1] + height_units * size) / 2 - y_max * size
    pdf = canvas.Canvas(output, pagesize=page)
    pdf.setFont("ASCIIArtMono", size)
    for row in rows:
        text = pdf.beginText(x, baseline)
        text.setFont("ASCIIArtMono", size)
        text.textOut(row)
        pdf.drawText(text)
        baseline -= LEADING * size
    pdf.showPage()
    pdf.save()


def create_pdf(input_path, output_path, font_path, page, margin):
    rows = read_grid(input_path)
    try:
        info = output_path.lstat()
    except FileNotFoundError:
        info = None
    if info is not None:
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("output must be a regular file, not a symlink or device")
        if os.path.samefile(input_path, output_path):
            raise ValueError("input and output must not refer to the same file")
    fd, temporary = tempfile.mkstemp(prefix=".ascii-pdf-", dir=output_path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            render(rows, stream, font_path, page, margin)
            stream.flush()
            if info is not None:
                os.fchmod(stream.fileno(), stat.S_IMODE(info.st_mode))
        os.replace(temporary, output_path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="rectangular ASCII text file")
    parser.add_argument("output", type=Path, help="PDF output file")
    parser.add_argument("--font", type=Path, default=Path(DEFAULT_FONT), help="DejaVu Sans Mono TTF path")
    parser.add_argument("--page-size", type=parse_page, default=(8.5, 11),
                        help="Letter, A4, or WIDTHxHEIGHT in inches (default: Letter)")
    parser.add_argument("--landscape", action="store_true", help="swap page width and height")
    parser.add_argument("--margin", type=parse_margin, default=0.5, help="margin in inches (default: 0.5)")
    args = parser.parse_args()
    page = args.page_size[::-1] if args.landscape else args.page_size
    try:
        create_pdf(args.input, args.output, args.font, tuple(n * 72 for n in page), args.margin * 72)
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
