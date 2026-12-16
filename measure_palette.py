#!/usr/bin/env python3
"""Measure printable ASCII glyph darkness in a monospaced TrueType font."""

import argparse
from io import BytesIO
import hashlib
import math
from pathlib import Path
import sys

import pymupdf
from reportlab import Version as REPORTLAB_VERSION
from reportlab.pdfbase.pdfmetrics import registerFont
from reportlab.pdfbase.ttfonts import TTFError, TTFont
from reportlab.pdfgen import canvas

import ascii_pdf


FONT_SIZE = 12
DPI = 300
FALLBACK_LEADING = 1.2
MAX_DARKNESS = 1_000_000
MAX_MEASUREMENT_PIXELS = 50_000_000
CHARACTERS = tuple(range(32, 127))
FONT_NAME = "PaletteMeasurementFont"
CELLS_PER_ROW = 3
CELL_ROWS = 3


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--font", type=Path, default=Path(ascii_pdf.DEFAULT_FONT))
    parser.add_argument("--font-size", type=float, default=FONT_SIZE,
                        help=f"measurement font size in points (default: {FONT_SIZE})")
    parser.add_argument("--dpi", type=int, default=DPI,
                        help=f"measurement rasterization resolution (default: {DPI})")
    parser.add_argument("--leading-em", type=float,
                        help="override font-derived line spacing in em")
    parser.add_argument("--header", type=Path,
                        help="also emit a C header instead of using a runtime profile")
    parser.add_argument("--profile", type=Path,
                        default=Path(__file__).with_name("character_palette.profile"))
    parser.add_argument("--report", type=Path, default=Path(__file__).with_name("character_palette.txt"))
    return parser.parse_args()


def font_leading(path, override=None):
    if override is not None:
        if not math.isfinite(override) or not 0 < override <= 10:
            raise ValueError("leading override must be greater than 0 and at most 10 em")
        return override, "override"

    try:
        from fontTools.ttLib import TTFont as FontToolsFont, TTLibError
    except ImportError as exc:
        raise ValueError("fontTools is required to read font vertical metrics; install requirements.txt") from exc

    try:
        font = FontToolsFont(str(path), lazy=True)
    except (OSError, TTLibError) as exc:
        raise ValueError(f"unable to read vertical metrics from font '{path}': {exc}") from exc
    try:
        try:
            units_per_em = font["head"].unitsPerEm
        except (KeyError, AttributeError):
            units_per_em = 0
        if units_per_em > 0:
            os2 = font.get("OS/2")
            if os2 is not None and os2.fsSelection & (1 << 7):
                try:
                    typographic = (
                        os2.sTypoAscender - os2.sTypoDescender + os2.sTypoLineGap
                    ) / units_per_em
                except (AttributeError, ZeroDivisionError, TypeError):
                    typographic = 0
                if math.isfinite(typographic) and 0 < typographic <= 10:
                    return typographic, "OS/2_typographic"

            hhea = font.get("hhea")
            if hhea is not None:
                try:
                    hhea_leading = (hhea.ascent - hhea.descent + hhea.lineGap) / units_per_em
                except (AttributeError, ZeroDivisionError, TypeError):
                    hhea_leading = 0
                if math.isfinite(hhea_leading) and 0 < hhea_leading <= 10:
                    return hhea_leading, "hhea"
    except (TTLibError, OSError) as exc:
        raise ValueError(f"unable to read vertical metrics from font '{path}': {exc}") from exc
    finally:
        font.close()
    return FALLBACK_LEADING, "fallback_1.2em"


def load_font(path):
    try:
        font = TTFont(FONT_NAME, str(path))
    except (OSError, TTFError) as exc:
        raise ValueError(f"unable to load font '{path}': {exc}") from exc
    reference_advance = font.face.charWidths.get(ord("M"))
    if reference_advance is None:
        raise ValueError("font is missing the reference M glyph")
    for code in CHARACTERS:
        advance = font.face.charWidths.get(code)
        if advance is None or abs(advance - reference_advance) > 0.001:
            raise ValueError("font must contain printable ASCII glyphs with equal advances")
    registerFont(font)
    return font


def cell_geometry(font, font_size, leading_em):
    advance = font.face.charWidths[ord("M")] / 1000 * font_size
    leading = leading_em * font_size
    y_min, y_max = font.face.bbox[1], font.face.bbox[3]
    baseline = leading / 2 - (y_min + y_max) / 2000 * font_size
    x_min, x_max = font.face.bbox[0], font.face.bbox[2]
    left = max(0, -x_min / 1000 * font_size)
    right = max(0, x_max / 1000 * font_size - advance)
    padding = max(left, right, 2)
    return advance, leading, baseline, padding


def measure_glyphs(font, font_size=FONT_SIZE, dpi=DPI, leading_em=FALLBACK_LEADING):
    advance, leading, baseline, padding = cell_geometry(font, font_size, leading_em)
    page_width = 2 * padding + CELLS_PER_ROW * advance
    page_height = 2 * padding + CELL_ROWS * leading
    scale = dpi / 72
    pixel_width = math.ceil(page_width * scale)
    pixel_height = math.ceil(page_height * scale)
    if (pixel_width > 32767 or pixel_height > 32767 or
            pixel_width * pixel_height > MAX_MEASUREMENT_PIXELS):
        raise ValueError("font size and DPI exceed the supported measurement raster limits; "
                         "reduce --dpi or the font size")
    pdf_stream = BytesIO()
    pdf = canvas.Canvas(pdf_stream, pagesize=(page_width, page_height), pageCompression=0)

    for code in CHARACTERS:
        for row in range(CELL_ROWS):
            text = pdf.beginText(padding, padding + baseline + row * leading)
            text.setFont(FONT_NAME, font_size)
            text.textOut(chr(code) * CELLS_PER_ROW)
            pdf.drawText(text)
        pdf.showPage()
    pdf.save()

    result = []
    with pymupdf.open(stream=pdf_stream.getvalue(), filetype="pdf") as document:
        matrix = pymupdf.Matrix(scale, scale)
        for code, page in zip(CHARACTERS, document):
            pixmap = page.get_pixmap(matrix=matrix, colorspace=pymupdf.csRGB, alpha=False)
            cell_left = round((padding + advance) * scale)
            cell_right = round((padding + 2 * advance) * scale)
            cell_top = round((padding + leading) * scale)
            cell_bottom = round((padding + 2 * leading) * scale)
            if cell_right > pixmap.width or cell_bottom > pixmap.height:
                raise ValueError("rendered glyph cell exceeded the measurement page")
            samples = memoryview(pixmap.samples)
            total = 0
            pixels = 0
            for y in range(cell_top, cell_bottom):
                start = (y * pixmap.width + cell_left) * pixmap.n
                end = (y * pixmap.width + cell_right) * pixmap.n
                row = samples[start:end]
                total += sum(row)
                pixels += len(row) // pixmap.n
            if not pixels:
                raise ValueError(f"empty rendered cell for character code {code}; "
                                 "increase --dpi or the font size")
            average_brightness = total / (pixels * pixmap.n * 255)
            darkness = round((1 - average_brightness) * MAX_DARKNESS)
            result.append((code, darkness))
    return result


def choose_balanced(entries, count=11):
    ordered = sorted(entries, key=lambda entry: (entry[1], entry[0]))
    minimum, maximum = ordered[0][1], ordered[-1][1]
    selected = []
    for index in range(count):
        target = minimum + (maximum - minimum) * index / (count - 1)
        candidate = min(
            (entry for entry in ordered if entry not in selected),
            key=lambda entry: (abs(entry[1] - target), entry[1], entry[0]),
        )
        selected.append(candidate)
    return sorted(selected, key=lambda entry: (entry[1], entry[0]))


def c_byte(value):
    return f"0x{value:02x}"


def write_header(path, entries, balanced):
    lines = [
        "/* Generated by measure_palette.py; do not edit by hand. */",
        "#ifndef CHARACTER_PALETTE_H",
        "#define CHARACTER_PALETTE_H",
        "",
        "#define CHARACTER_PALETTE_MAX_DARKNESS 1000000u",
        "",
        "typedef struct {",
        "    unsigned char character;",
        "    unsigned int darkness;",
        "} CharacterPaletteEntry;",
        "",
        "static const CharacterPaletteEntry measuredPalette[] = {",
    ]
    lines.extend(f"    {{{c_byte(code)}, {darkness}u}}," for code, darkness in entries)
    lines.extend(["};", "", "static const CharacterPaletteEntry balancedPalette[] = {"])
    lines.extend(f"    {{{c_byte(code)}, {darkness}u}}," for code, darkness in balanced)
    lines.extend(["};", "", "#endif", ""])
    path.write_text("\n".join(lines), encoding="ascii")


def font_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_profile(path, entries, balanced, font, font_path, font_size, dpi,
                  leading_em, metric_source):
    advance = font.face.charWidths[ord("M")] / 1000
    balanced_codes = {code for code, _ in balanced}
    digest = font_digest(font_path)
    lines = [
        "ASCIIART-PALETTE 2",
        f"font_size {font_size:.17g}",
        f"dpi {dpi}",
        f"font_sha256 {digest}",
        f"renderer reportlab-{REPORTLAB_VERSION},pymupdf-{pymupdf.VersionBind}",
        f"metrics_source {metric_source}",
        f"advance {advance:.17g}",
        f"leading {leading_em:.17g}",
    ]
    lines.extend(
        f"{code} {darkness} {int(code in balanced_codes)}"
        for code, darkness in entries
    )
    path.write_text("\n".join(lines) + "\n", encoding="ascii")


def display_character(code):
    if code == 32:
        return "SPACE"
    if code == 92:
        return r"\ (backslash)"
    if code == 9:
        return "TAB"
    return chr(code)


def write_report(path, entries, balanced, font_path, font, font_size, dpi,
                 leading_em, metric_source):
    balanced_codes = {code for code, _ in balanced}
    advance = font.face.charWidths[ord("M")] / 1000
    lines = [
        f"Measured monospaced ASCII palette: {font_path}",
        f"Font size: {font_size:g} pt; line spacing: {leading_em:g} em; rasterization: {dpi} DPI",
        f"Line spacing source: {metric_source}",
        f"Renderer: ReportLab {REPORTLAB_VERSION}; PyMuPDF {pymupdf.VersionBind}",
        "Black glyphs on white background; average brightness covers the full fixed cell.",
        "Darkness is 1 - normalized average brightness; values range from 0 (white) to 1 (black).",
        f"Cell: {advance:.9g} em advance by {leading_em:g} em; baseline centers the font bounding box vertically.",
        "Each glyph is rendered in a repeated 3x3 block; the center cell includes neighboring overhangs.",
        "Sort order: increasing darkness, then increasing ASCII code.",
        "",
        "Rank  Char                 Code  Brightness  Darkness  Balanced",
    ]
    for rank, (code, darkness) in enumerate(entries, 1):
        lines.append(
            f"{rank:>4}  {display_character(code):<20}  {code:>4}  "
            f"{(MAX_DARKNESS - darkness) / MAX_DARKNESS:>10.6f}  "
            f"{darkness / MAX_DARKNESS:>8.6f}  "
            f"{'*' if code in balanced_codes else ''}"
        )
    lines.append("")
    lines.append("Balanced 11-character set (light to dark):")
    lines.append("".join(chr(code) for code, _ in balanced))
    path.write_text("\n".join(lines) + "\n", encoding="ascii")


def main():
    args = parse_args()
    try:
        if not math.isfinite(args.font_size) or not 0 < args.font_size <= 1000:
            raise ValueError("font size must be greater than 0 and at most 1000 pt")
        if not 1 <= args.dpi <= 1200:
            raise ValueError("DPI must be between 1 and 1200")
        leading_em, metric_source = font_leading(args.font, args.leading_em)
        font = load_font(args.font)
        measured = measure_glyphs(font, args.font_size, args.dpi, leading_em)
        ordered = sorted(measured, key=lambda entry: (entry[1], entry[0]))
        balanced = choose_balanced(ordered)
        write_profile(args.profile, ordered, balanced, font, args.font,
                      args.font_size, args.dpi, leading_em, metric_source)
        if args.header:
            write_header(args.header, ordered, balanced)
        write_report(args.report, ordered, balanced, args.font, font,
                     args.font_size, args.dpi, leading_em, metric_source)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
