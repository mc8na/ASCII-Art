#!/usr/bin/env python3
"""Lay out an ASCII text grid or rendered PDF pages in a printable PDF."""

import argparse
import hashlib
import math
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile

DEFAULT_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"
LEADING = 1.2
MAX_PAGE_POINTS = 14400
MAX_RENDER_PIXELS = 50_000_000
DEFAULT_DPI = 150
TARGET_COLUMNS = 120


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


def is_pdf_file(path):
    with path.open("rb") as stream:
        return b"%PDF-" in stream.read(1024)


def load_pdf_backend(font_path):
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
    advance = font.face.charWidths.get(ord("M"))
    if advance is None:
        raise ValueError("font must contain a printable ASCII M glyph")
    for code in range(32, 127):
        width = font.face.charWidths.get(code)
        if width is None or abs(width - advance) > 0.001:
            raise ValueError("font must contain printable ASCII glyphs with equal advances")
    pdfmetrics.registerFont(font)
    return canvas, font


def read_palette_metrics(path, font_path):
    try:
        with path.open(encoding="ascii") as stream:
            if stream.readline().strip() != "ASCIIART-PALETTE 1":
                raise ValueError("unsupported palette profile format")
            fields = {}
            for expected in ("font_size", "dpi", "font_sha256", "advance", "leading"):
                parts = stream.readline().split()
                if len(parts) != 2 or parts[0] != expected:
                    raise ValueError("invalid palette profile metadata")
                fields[expected] = parts[1]
        font_size = int(fields["font_size"])
        dpi = int(fields["dpi"])
        advance = float(fields["advance"])
        leading = float(fields["leading"])
        font_digest = hashlib.sha256(font_path.read_bytes()).hexdigest()
    except (OSError, UnicodeError, KeyError, ValueError) as exc:
        raise ValueError(f"unable to read palette profile '{path}': {exc}") from exc
    if (font_size <= 0 or dpi <= 0 or not math.isfinite(advance) or
            not math.isfinite(leading) or advance <= 0 or leading <= 0):
        raise ValueError(f"invalid metrics in palette profile '{path}'")
    if fields["font_sha256"] != font_digest:
        raise ValueError("palette profile was measured with a different font file")
    return advance, leading


def validate_palette_font(font, font_path, palette_path):
    profile_advance, profile_leading = read_palette_metrics(palette_path, font_path)
    font_advance = font.face.charWidths[ord("M")] / 1000
    if abs(profile_advance - font_advance) > 0.000001:
        raise ValueError("palette profile advance does not match the selected PDF font")
    if abs(profile_leading - LEADING) > 0.000001:
        raise ValueError("palette profile line spacing does not match the PDF renderer")


def draw_grid(rows, pdf, font, page, margin):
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
    pdf.setPageSize(page)
    pdf.setFont("ASCIIArtMono", size)
    for row in rows:
        text = pdf.beginText(x, baseline)
        text.setFont("ASCIIArtMono", size)
        text.textOut(row)
        pdf.drawText(text)
        baseline -= LEADING * size
    pdf.showPage()


def render(rows, output, font_path, page, margin):
    canvas, font = load_pdf_backend(font_path)
    pdf = canvas.Canvas(output, pagesize=page)
    draw_grid(rows, pdf, font, page, margin)
    pdf.save()


def render_pages(pages, output, font_path, margin, palette_path=None):
    canvas, font = load_pdf_backend(font_path)
    if palette_path is not None:
        validate_palette_font(font, font_path, palette_path)
    page_iterator = iter(pages)
    try:
        rows, page = next(page_iterator)
    except StopIteration as exc:
        raise ValueError("PDF input must contain at least one page") from exc
    pdf = canvas.Canvas(output, pagesize=page)
    draw_grid(rows, pdf, font, page, margin)
    for rows, page in page_iterator:
        draw_grid(rows, pdf, font, page, margin)
    pdf.save()


def pdf_grids(input_path, converter, work_dir, dpi, contrast, block_size,
              charset, characters, palette):
    try:
        import pymupdf as fitz
    except ImportError as exc:
        raise ValueError("PyMuPDF is required for PDF input; install requirements.txt") from exc

    try:
        document = fitz.open(str(input_path))
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"unable to open PDF '{input_path}': {exc}") from exc
    with document:
        if document.needs_pass:
            raise ValueError("password-protected PDFs are not supported")
        if document.page_count == 0:
            raise ValueError("PDF input must contain at least one page")
        for index in range(document.page_count):
            try:
                page = document.load_page(index)
                rect = page.rect
                page_size = (float(rect.width), float(rect.height))
            except (RuntimeError, ValueError) as exc:
                raise ValueError(f"unable to read PDF page {index + 1}: {exc}") from exc
            if not all(math.isfinite(value) and 0 < value <= MAX_PAGE_POINTS
                       for value in page_size):
                raise ValueError(f"PDF page {index + 1} has unsupported dimensions")
            render_width = math.ceil(page_size[0] * dpi / 72)
            render_height = math.ceil(page_size[1] * dpi / 72)
            if render_width * render_height > MAX_RENDER_PIXELS:
                raise ValueError(f"PDF page {index + 1} exceeds the 50-megapixel render limit")
            try:
                pixmap = page.get_pixmap(
                    matrix=fitz.Matrix(dpi / 72, dpi / 72),
                    colorspace=fitz.csRGB,
                    alpha=False,
                )
            except (RuntimeError, ValueError) as exc:
                raise ValueError(f"unable to render PDF page {index + 1}: {exc}") from exc

            image_path = work_dir / f"page-{index + 1}.png"
            text_path = work_dir / f"page-{index + 1}.txt"
            try:
                pixmap.save(str(image_path))
                chosen_block = (
                    block_size if block_size is not None
                    else max(1, math.ceil(pixmap.width / TARGET_COLUMNS))
                )
                command = [str(converter), str(image_path), str(text_path), contrast,
                           "--block-size", str(chosen_block)]
                if charset is not None:
                    command.extend(("--charset", charset))
                if characters is not None:
                    command.extend(("--characters", characters))
                if palette is not None:
                    command.extend(("--palette", str(palette)))
                result = subprocess.run(
                    command, capture_output=True, text=True, encoding="utf-8", errors="replace"
                )
            except (OSError, RuntimeError, ValueError) as exc:
                raise ValueError(f"unable to process PDF page {index + 1}: {exc}") from exc
            if result.returncode:
                detail = result.stderr.strip()
                raise ValueError(
                    f"ASCII conversion failed for PDF page {index + 1}"
                    + (f": {detail}" if detail else "")
                )
            yield read_grid(text_path), page_size


def create_pdf(input_path, output_path, font_path, page, margin, *, converter=None,
               dpi=DEFAULT_DPI, contrast="0", block_size=None, charset=None,
               characters=None, palette=None):
    is_pdf = is_pdf_file(input_path)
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
            if is_pdf:
                converter = converter or Path(__file__).with_name("ppm-ascii")
                with tempfile.TemporaryDirectory(prefix="ascii-pdf-pages-") as directory:
                    pages = pdf_grids(
                        input_path, converter, Path(directory), dpi, contrast, block_size,
                        charset, characters, palette
                    )
                    render_pages(pages, stream, font_path, margin, palette)
            else:
                rows = read_grid(input_path)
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
    parser.add_argument("input", type=Path, help="ASCII text grid or PDF document")
    parser.add_argument("output", type=Path, help="PDF output file")
    parser.add_argument("--font", type=Path, default=Path(DEFAULT_FONT),
                        help="monospaced TTF font path")
    parser.add_argument("--page-size", type=parse_page, default=None,
                        help="text input: Letter, A4, or WIDTHxHEIGHT in inches (default: Letter)")
    parser.add_argument("--landscape", action="store_true",
                        help="text input: swap page width and height")
    parser.add_argument("--margin", type=parse_margin, default=0.5, help="margin in inches (default: 0.5)")
    parser.add_argument("--converter", type=Path, help="path to the ppm-ascii executable (PDF input)")
    parser.add_argument("--dpi", type=int, default=DEFAULT_DPI,
                        help=f"PDF input render resolution (default: {DEFAULT_DPI})")
    parser.add_argument("--contrast", choices=("0", "1"), default="0",
                        help="contrast mode for PDF input (default: 0)")
    parser.add_argument("--block-size", type=int,
                        help="pixel averaging block for PDF input (default: fit about 120 columns)")
    parser.add_argument("--charset", choices=("legacy", "measured", "balanced"),
                        help="character palette for PDF input")
    parser.add_argument("--characters", help="custom measured character subset for PDF input")
    parser.add_argument("--palette", type=Path,
                        help="measured palette profile for PDF input and its selected font")
    args = parser.parse_args()
    if args.dpi <= 0 or args.dpi > 600:
        parser.error("--dpi must be between 1 and 600")
    if args.block_size is not None and args.block_size <= 0:
        parser.error("--block-size must be positive")
    page_size = args.page_size or (8.5, 11)
    page = page_size[::-1] if args.landscape else page_size
    try:
        is_pdf = is_pdf_file(args.input)
        if is_pdf and (args.page_size is not None or args.landscape):
            parser.error("PDF input preserves each source page's size and orientation")
        if args.charset is not None and args.characters is not None:
            parser.error("--charset and --characters cannot be combined")
        if is_pdf and args.palette is None and args.font.resolve() != Path(DEFAULT_FONT).resolve():
            parser.error("PDF input with a non-default --font requires its matching --palette")
        if not is_pdf and (
            args.converter is not None or args.dpi != DEFAULT_DPI or
            args.contrast != "0" or args.block_size is not None or
            args.charset is not None or args.characters is not None or args.palette is not None
        ):
            parser.error("PDF conversion options can only be used with PDF input")
        create_pdf(
            args.input, args.output, args.font, tuple(n * 72 for n in page),
            args.margin * 72, converter=args.converter, dpi=args.dpi,
            contrast=args.contrast, block_size=args.block_size, charset=args.charset,
            characters=args.characters, palette=args.palette
        )
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
