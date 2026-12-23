#!/usr/bin/env python3
"""Convert raster images, ASCII text grids, or PDFs into printable PDFs."""

import argparse
from dataclasses import dataclass
import hashlib
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

from ascii_conversion import ConversionRequest, read_conversion_result, read_grid

DEFAULT_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"
LEADING = 1.2
MAX_PAGE_POINTS = 14400
MAX_RENDER_PIXELS = 50_000_000
DEFAULT_DPI = 150
TARGET_COLUMNS = 120
MEASUREMENT_DPI = 300


@dataclass(frozen=True)
class PaletteProfile:
    font_size: float
    dpi: int
    font_sha256: str
    advance: float
    leading: float
    renderer: str | None
    metrics_source: str | None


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


def current_renderer_id():
    try:
        import pymupdf
        from reportlab import Version as reportlab_version
    except ImportError as exc:
        raise ValueError("ReportLab and PyMuPDF are required to validate this profile") from exc
    return f"reportlab-{reportlab_version},pymupdf-{pymupdf.VersionBind}"


def read_palette_profile(path, font_path):
    try:
        lines = path.read_text(encoding="ascii").splitlines()
        if not lines:
            raise ValueError("unsupported palette profile format")
        if re.fullmatch(r"ASCIIART-PALETTE 1", lines[0]):
            raise ValueError(
                "ASCIIART-PALETTE 1 is unsupported; regenerate the profile with "
                "'python3 measure_palette.py --font-size 12 --dpi 300 --leading-em 1.2 "
                "--header character_palette.h'"
            )
        if not re.fullmatch(r"ASCIIART-PALETTE 2", lines[0]):
            raise ValueError("unsupported palette profile format; expected ASCIIART-PALETTE 2")
        expected = ("font_size", "dpi", "font_sha256", "renderer", "metrics_source", "advance", "leading")
        fields = {}
        for line, name in zip(lines[1:], expected):
            parts = line.split(maxsplit=1)
            if len(parts) != 2 or parts[0] != name:
                raise ValueError("unsupported palette profile format")
            fields[name] = parts[1]
        if len(lines) != len(expected) + 1 + 95:
            raise ValueError("palette profile must contain 95 glyph measurements")
        font_size = float(fields["font_size"])
        dpi = int(fields["dpi"])
        advance = float(fields["advance"])
        leading = float(fields["leading"])
        font_digest = hashlib.sha256(font_path.read_bytes()).hexdigest()
        glyphs = []
        for line in lines[len(expected) + 1:]:
            parts = line.split()
            if len(parts) != 3:
                raise ValueError("invalid glyph measurement")
            code, darkness, balanced = map(int, parts)
            if not (32 <= code <= 126 and 0 <= darkness <= 1_000_000 and balanced in (0, 1)):
                raise ValueError("invalid glyph measurement")
            glyphs.append((code, darkness, balanced))
    except (OSError, UnicodeError, KeyError, ValueError, OverflowError) as exc:
        raise ValueError(f"unable to read palette profile '{path}': {exc}") from exc
    if (font_size <= 0 or dpi <= 0 or not math.isfinite(advance) or
            not math.isfinite(leading) or advance <= 0 or not 0 < leading <= 10 or
            advance / leading > 2):
        raise ValueError(f"invalid metrics in palette profile '{path}'")
    if not math.isfinite(font_size) or font_size > 1000:
        raise ValueError(f"invalid font size in palette profile '{path}'")
    if not re.fullmatch(r"[a-fA-F0-9]{64}", fields["font_sha256"]):
        raise ValueError(f"invalid font hash in palette profile '{path}'")
    if (len({code for code, _, _ in glyphs}) != 95 or
            {code for code, _, _ in glyphs} != set(range(32, 127)) or
            sum(balanced for _, _, balanced in glyphs) != 11 or
            glyphs != sorted(glyphs, key=lambda glyph: (glyph[1], glyph[0]))):
        raise ValueError(f"invalid glyph order or coverage in palette profile '{path}'")
    if fields["font_sha256"] != font_digest:
        raise ValueError("palette profile was measured with a different font file")
    return PaletteProfile(
        font_size, dpi, fields["font_sha256"], advance, leading,
        fields.get("renderer"), fields.get("metrics_source")
    )


def validate_palette_font(font, font_path, palette_path):
    profile = read_palette_profile(palette_path, font_path)
    font_advance = font.face.charWidths[ord("M")] / 1000
    if abs(profile.advance - font_advance) > 0.000001:
        raise ValueError("palette profile advance does not match the selected PDF font")
    if profile.renderer is not None and profile.renderer != current_renderer_id():
        raise ValueError("palette profile renderer version does not match the installed renderer")
    return profile


def palette_profile_matches(profile, font_size, dpi, advance, leading, metrics_source):
    return (
        profile.dpi == dpi and profile.metrics_source == metrics_source and
        abs(profile.advance - advance) <= 0.000001 and
        abs(profile.leading - leading) <= 1e-9 and
        abs(profile.font_size - font_size) <= 1e-8
    )


def palette_cache_path(font_path, font_size, dpi, leading, metrics_source, cache_home=None):
    font_digest = hashlib.sha256()
    with font_path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            font_digest.update(chunk)
    key = "\n".join((
        font_digest.hexdigest(), f"{font_size:.17g}", str(dpi),
        f"{leading:.17g}", metrics_source, current_renderer_id(),
    ))
    cache_digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    cache_home = Path(cache_home or os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return cache_home / "ascii-art" / "palettes" / f"{cache_digest}.profile"


def verbose_diagnostic(verbose, message):
    if verbose:
        print(f"ascii_pdf: {message}", file=sys.stderr)


def restore_cached_palette(cache_path, profile_path, font, font_path, font_size,
                           dpi, advance, leading, metrics_source, verbose=False):
    try:
        cache_bytes = cache_path.read_bytes()
    except FileNotFoundError:
        verbose_diagnostic(verbose, "palette cache miss")
        return None
    except OSError:
        verbose_diagnostic(verbose, "palette cache unavailable")
        return None
    try:
        profile_path.write_bytes(cache_bytes)
        profile = validate_palette_font(font, font_path, profile_path)
        if not palette_profile_matches(profile, font_size, dpi, advance, leading, metrics_source):
            verbose_diagnostic(verbose, "palette cache miss: staged entry metrics differ")
            return None
        verbose_diagnostic(verbose, "palette cache hit")
        return profile
    except (OSError, ValueError):
        verbose_diagnostic(verbose, "palette cache miss: corrupt staged entry")
        return None


def store_cached_palette(profile_path, cache_path, verbose=False):
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        commit_output(profile_path, cache_path)
        verbose_diagnostic(verbose, "palette cache write succeeded")
    except (OSError, ValueError) as exc:
        verbose_diagnostic(verbose, f"palette cache write failed: {exc.__class__.__name__}")


def grid_fit_size_dimensions(columns, row_count, font, page, margin, leading=LEADING):
    advance = font.face.charWidths[ord("M")] / 1000
    x_min, y_min, x_max, y_max = (v / 1000 for v in font.face.bbox)
    left = max(0, -x_min)
    right = max(0, x_max - advance)
    width_units = columns * advance + left + right
    height_units = (row_count - 1) * leading + y_max - y_min
    available_width, available_height = (dimension - 2 * margin for dimension in page)
    if available_width <= 0 or available_height <= 0:
        raise ValueError("margins leave no printable area")
    return min(available_width / width_units, available_height / height_units)


def grid_fit_size(rows, font, page, margin, leading=LEADING):
    return grid_fit_size_dimensions(len(rows[0]), len(rows), font, page, margin, leading)


def draw_grid(rows, pdf, font, page, margin, *, leading=LEADING, locked_size=None,
              image_mode=False, colors=None):
    advance = font.face.charWidths[ord("M")] / 1000
    x_min, y_min, x_max, y_max = (v / 1000 for v in font.face.bbox)
    left = max(0, -x_min)
    right = max(0, x_max - advance)
    width_units = len(rows[0]) * advance + left + right
    height_units = (len(rows) - 1) * leading + y_max - y_min
    fit_size = grid_fit_size(rows, font, page, margin, leading)
    if locked_size is not None:
        if locked_size > fit_size + 1e-8:
            raise ValueError(
                f"grid does not fit the page at the profile's locked {locked_size:g} pt font size"
            )
        size = locked_size
    else:
        size = fit_size
    if size < 4:
        hint = "; rerun with a larger --block-size to reduce detail" if image_mode else ""
        print(f"Warning: fitted font size is {size:.2f} pt and may be difficult to read{hint}",
              file=sys.stderr)

    x = (page[0] - width_units * size) / 2 + left * size
    baseline = (page[1] + height_units * size) / 2 - y_max * size
    pdf.setPageSize(page)
    if colors is not None:
        if len(colors) != len(rows) * len(rows[0]) * 6:
            raise ValueError("color grid dimensions do not match the text grid")
        pdf.setFillColorRGB(1, 1, 1)
        pdf.rect(0, 0, page[0], page[1], stroke=0, fill=1)
        pdf.setFillColorRGB(0, 0, 0)
    pdf.setFont("ASCIIArtMono", size)
    for row_index, row in enumerate(rows):
        text = pdf.beginText(x, baseline)
        text.setFont("ASCIIArtMono", size)
        if colors is None:
            text.textOut(row)
        else:
            start = 0
            while start < len(row):
                offset = (row_index * len(row) + start) * 6
                color = colors[offset:offset + 6]
                end = start + 1
                while end < len(row):
                    next_offset = (row_index * len(row) + end) * 6
                    if colors[next_offset:next_offset + 6] != color:
                        break
                    end += 1
                red, green, blue = (int.from_bytes(color[index:index + 2], "big") / 65535
                                    for index in (0, 2, 4))
                text.setFillColorRGB(red, green, blue)
                text.textOut(row[start:end])
                start = end
        pdf.drawText(text)
        baseline -= leading * size
    pdf.showPage()


def render(rows, output, font_path, page, margin, palette_path=None, *, image_mode=False,
           colors=None):
    canvas, font = load_pdf_backend(font_path)
    profile = validate_palette_font(font, font_path, palette_path) if palette_path else None
    pdf = canvas.Canvas(str(output) if isinstance(output, Path) else output, pagesize=page)
    draw_grid(
        rows, pdf, font, page, margin,
        leading=profile.leading if profile else LEADING,
        locked_size=profile.font_size if profile else None,
        image_mode=image_mode,
        colors=colors,
    )
    pdf.save()


def render_pages(pages, output, font_path, margin, palette_path=None):
    canvas, font = load_pdf_backend(font_path)
    profile = validate_palette_font(font, font_path, palette_path) if palette_path else None
    page_iterator = iter(pages)
    try:
        rows, page = next(page_iterator)
    except StopIteration as exc:
        raise ValueError("PDF input must contain at least one page") from exc
    pdf = canvas.Canvas(output, pagesize=page)
    draw_grid(
        rows, pdf, font, page, margin,
        leading=profile.leading if profile else LEADING
    )
    for rows, page in page_iterator:
        draw_grid(
            rows, pdf, font, page, margin,
            leading=profile.leading if profile else LEADING
        )
    pdf.save()


def pdf_grids(input_path, converter, work_dir, dpi, contrast, block_size,
              charset, characters, palette, invert=False, verbose=False):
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
                request = ConversionRequest(
                    converter=Path(converter), input_path=image_path, text_output=text_path,
                    contrast=contrast,
                    block_size=(block_size if block_size is not None
                                else max(1, math.ceil(pixmap.width / TARGET_COLUMNS))),
                    charset=charset, characters=characters, palette=palette, invert=invert,
                )
                result = subprocess.run(
                    request.command(), capture_output=True, text=True, encoding="utf-8",
                    errors="replace"
                )
            except (OSError, RuntimeError, ValueError) as exc:
                raise ValueError(f"unable to process PDF page {index + 1}: {exc}") from exc
            if result.returncode:
                detail = result.stderr.strip()
                raise ValueError(
                    f"ASCII conversion failed for PDF page {index + 1}"
                    + (f": {detail}" if detail else "")
                )
            try:
                yield read_conversion_result(request).rows, page_size
            finally:
                for staged_path in (text_path, image_path):
                    try:
                        staged_path.unlink()
                    except FileNotFoundError:
                        pass
                    except OSError:
                        pass


def run_converter(command, description):
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace"
        )
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"unable to {description}: {exc}") from exc
    if result.returncode:
        detail = result.stderr.strip()
        raise ValueError(f"unable to {description}" + (f": {detail}" if detail else ""))
    return result.stdout


def image_dimensions(converter, image_path, *, auto_orient=False, color_managed=False):
    output = run_converter(
        [str(converter), "--dimensions", str(image_path),
         *(["--auto-orient"] if auto_orient else []),
         *(["--color-managed"] if color_managed else [])], "inspect image dimensions"
    )
    parts = output.split()
    if len(parts) != 2:
        raise ValueError("converter returned invalid image dimensions")
    try:
        width, height = (int(value) for value in parts)
    except ValueError as exc:
        raise ValueError("converter returned invalid image dimensions") from exc
    if width <= 0 or height <= 0:
        raise ValueError("converter returned invalid image dimensions")
    return width, height


def converter_grid_dimensions(converter, width, height, block_size, advance, leading):
    output = run_converter(
        [
            str(converter), "--grid-dimensions", str(width), str(height),
            str(block_size), f"{advance:.17g}", f"{leading:.17g}",
        ],
        "calculate converted grid dimensions",
    )
    parts = output.split()
    if len(parts) != 2:
        raise ValueError("converter returned invalid scaled image dimensions")
    try:
        columns, rows = (int(value) for value in parts)
    except ValueError as exc:
        raise ValueError("converter returned invalid scaled image dimensions") from exc
    if columns <= 0 or rows <= 0:
        raise ValueError("converter returned invalid scaled image dimensions")
    return columns, rows


def output_paths(input_path, pdf_path, text_path, profile_path):
    paths = (pdf_path, text_path, profile_path)
    normalized = [path.resolve(strict=False) for path in paths]
    if len(set(normalized)) != len(normalized):
        raise ValueError("PDF, text, and palette profile outputs must be different files")
    input_resolved = input_path.resolve(strict=False)
    for path in paths:
        try:
            info = path.lstat()
        except FileNotFoundError:
            info = None
        if info is not None and (not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
            raise ValueError(f"output '{path}' must be a regular file, not a symlink or device")
        if path.resolve(strict=False) == input_resolved:
            raise ValueError("input and output must not refer to the same file")
        if info is not None and input_path.exists() and os.path.samefile(input_path, path):
            raise ValueError("input and output must not refer to the same file")


def commit_output(source, destination):
    try:
        existing = destination.lstat()
    except FileNotFoundError:
        existing = None
    if existing is not None and (not stat.S_ISREG(existing.st_mode) or stat.S_ISLNK(existing.st_mode)):
        raise ValueError(f"output '{destination}' must be a regular file, not a symlink or device")
    mode = stat.S_IMODE(existing.st_mode) if existing else stat.S_IMODE(source.stat().st_mode)
    fd, temporary = tempfile.mkstemp(prefix=".ascii-output-", dir=destination.parent)
    try:
        with os.fdopen(fd, "wb") as target, source.open("rb") as input_stream:
            shutil.copyfileobj(input_stream, target)
            target.flush()
            os.fchmod(target.fileno(), mode)
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def snapshot_output(destination):
    try:
        existing = destination.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(existing.st_mode) or stat.S_ISLNK(existing.st_mode):
        raise ValueError(f"output '{destination}' must be a regular file, not a symlink or device")

    fd, temporary = tempfile.mkstemp(prefix=".ascii-backup-", dir=destination.parent)
    os.close(fd)
    os.unlink(temporary)
    try:
        os.link(destination, temporary, follow_symlinks=False)
    except (OSError, NotImplementedError):
        fd, temporary = tempfile.mkstemp(prefix=".ascii-backup-", dir=destination.parent)
        os.close(fd)
        try:
            shutil.copy2(destination, temporary)
        except BaseException:
            if os.path.exists(temporary):
                os.unlink(temporary)
            raise
    if not stat.S_ISREG(Path(temporary).lstat().st_mode):
        os.unlink(temporary)
        raise ValueError(f"unable to safely preserve output '{destination}'")
    return Path(temporary)


def remove_backup(backup):
    if backup is None:
        return
    try:
        backup.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        print(f"Warning: unable to remove output backup '{backup}': {exc}", file=sys.stderr)


def commit_outputs(sources):
    backups = []
    try:
        for _, destination in sources:
            backups.append((destination, snapshot_output(destination)))
    except BaseException:
        for _, backup in backups:
            remove_backup(backup)
        raise

    committed = []
    retained_backups = set()
    try:
        for source, destination in sources:
            commit_output(source, destination)
            committed.append(destination)
    except BaseException:
        for destination, backup in reversed(backups):
            if destination not in committed:
                continue
            try:
                if backup is None:
                    try:
                        destination.unlink()
                    except FileNotFoundError:
                        pass
                else:
                    os.replace(backup, destination)
            except OSError as exc:
                if backup is not None:
                    retained_backups.add(backup)
                    print(
                        f"Warning: unable to restore '{destination}'; backup retained at "
                        f"'{backup}': {exc}",
                        file=sys.stderr,
                    )
                else:
                    print(f"Warning: unable to remove new output '{destination}': {exc}",
                          file=sys.stderr)
        raise
    finally:
        for _, backup in backups:
            if backup not in retained_backups:
                remove_backup(backup)


def create_image_pdf(input_path, output_path, text_path, profile_path, font_path,
                     page, margin, *, converter=None, dpi=MEASUREMENT_DPI,
                     contrast="0", block_size=None, charset=None, characters=None,
                     font_size=None, leading_override=None, tone_map=None,
                     invert=False, color_aware=False, use_palette_cache=True,
                     auto_orient=False, color_managed=False, verbose=False):
    from measure_palette import font_leading

    converter = converter or Path(__file__).with_name("ppm-ascii")
    output_paths(input_path, output_path, text_path, profile_path)
    if not input_path.is_file():
        raise ValueError("image-to-PDF input must be a regular image file")
    if not 1 <= dpi <= 1200:
        raise ValueError("measurement DPI must be between 1 and 1200")
    if font_size is not None and (not math.isfinite(font_size) or not 0 < font_size <= 1000):
        raise ValueError("target font size must be greater than 0 and at most 1000 pt")
    if block_size is not None and block_size <= 0:
        raise ValueError("block size must be positive")
    if color_aware and contrast != "0":
        raise ValueError("--color-aware cannot be combined with --contrast 1")
    if tone_map is not None and tone_map not in ("absolute", "palette-range"):
        raise ValueError("tone map must be absolute or palette-range")
    if tone_map is None:
        tone_map = "palette-range"

    _, font = load_pdf_backend(font_path)
    leading, metric_source = font_leading(font_path, leading_override)
    advance = font.face.charWidths[ord("M")] / 1000
    with tempfile.TemporaryDirectory(prefix="ascii-image-pdf-") as directory:
        work_dir = Path(directory)
        staged_image = work_dir / "input.image"
        try:
            with input_path.open("rb") as source, staged_image.open("wb") as target:
                shutil.copyfileobj(source, target)
        except OSError as exc:
            raise ValueError(f"unable to stage image input '{input_path}': {exc}") from exc

        width, height = image_dimensions(converter, staged_image, auto_orient=auto_orient,
                                         color_managed=color_managed)
        if block_size is None and font_size is not None:
            low, high = 1, max(width, height)
            while low < high:
                candidate = (low + high) // 2
                columns, rows = converter_grid_dimensions(
                    converter, width, height, candidate, advance, leading
                )
                fit = grid_fit_size_dimensions(columns, rows, font, page, margin, leading)
                if fit >= font_size:
                    high = candidate
                else:
                    low = candidate + 1
            chosen_block = low
        else:
            chosen_block = block_size if block_size is not None else 1

        columns, rows = converter_grid_dimensions(
            converter, width, height, chosen_block, advance, leading
        )
        fit_size = grid_fit_size_dimensions(columns, rows, font, page, margin, leading)
        if block_size is None and font_size is not None and fit_size + 1e-8 < font_size:
            raise ValueError("page is too small to fit even a single image cell at the target font size")
        measured_size = min(font_size, fit_size) if font_size is not None else fit_size
        if measured_size <= 0 or not math.isfinite(measured_size):
            raise ValueError("image grid cannot fit inside the selected page and margins")
        if measured_size > 1000:
            raise ValueError(
                "fitted font size exceeds the 1000 pt measurement limit; "
                "use a smaller page, larger margins, or an explicit --font-size"
            )

        palette_path = work_dir / "palette.profile"
        report_path = work_dir / "palette-report.txt"
        measure_command = [
            sys.executable, str(Path(__file__).with_name("measure_palette.py")),
            "--font", str(font_path), "--font-size", f"{measured_size:.17g}",
            "--dpi", str(dpi), "--profile", str(palette_path), "--report", str(report_path),
        ]
        if leading_override is not None:
            measure_command.extend(("--leading-em", f"{leading_override:.17g}"))
        cache_path = (
            palette_cache_path(font_path, measured_size, dpi, leading, metric_source)
            if use_palette_cache else None
        )
        if not use_palette_cache:
            verbose_diagnostic(verbose, "palette cache bypass: reads and writes disabled")
        profile = (
            restore_cached_palette(
                cache_path, palette_path, font, font_path, measured_size,
                dpi, advance, leading, metric_source, verbose,
            )
            if cache_path else None
        )
        if profile is None:
            verbose_diagnostic(verbose, "selected conversion path: measure palette then convert image")
            run_converter(measure_command, "measure the selected font palette")
            profile = validate_palette_font(font, font_path, palette_path)
            if not palette_profile_matches(
                profile, measured_size, dpi, advance, leading, metric_source
            ):
                raise ValueError("measured palette metrics differ from the image preflight")
            if cache_path:
                store_cached_palette(palette_path, cache_path, verbose)

        staged_text = work_dir / "image.txt"
        color_path = work_dir / "colors.ppm"
        conversion = ConversionRequest(
            converter=Path(converter), input_path=staged_image, text_output=staged_text,
            contrast=contrast, block_size=chosen_block, charset=charset,
            characters=characters, palette=palette_path, tone_map=tone_map,
            invert=invert, color_output=color_path if color_aware else None,
            auto_orient=auto_orient, color_managed=color_managed,
        )
        run_converter(conversion.command(), "convert the image to ASCII")
        conversion_result = read_conversion_result(conversion)
        converted_rows = conversion_result.rows
        if (len(converted_rows[0]) != columns or len(converted_rows) != rows):
            raise ValueError(
                "converter output dimensions differ from image preflight "
                f"(expected {columns}x{rows}, got {len(converted_rows[0])}x{len(converted_rows)})"
            )

        colors = conversion_result.colors
        staged_pdf = work_dir / "image.pdf"
        render(converted_rows, staged_pdf, font_path, page, margin, palette_path,
               image_mode=True, colors=colors)
        commit_sources = (
            (staged_text, text_path),
            (palette_path, profile_path),
            (staged_pdf, output_path),
        )
        commit_outputs(commit_sources)
    return chosen_block, measured_size, columns, rows


def create_pdf(input_path, output_path, font_path, page, margin, *, converter=None,
               dpi=DEFAULT_DPI, contrast="0", block_size=None, charset=None,
               characters=None, palette=None, invert=False, verbose=False):
    is_pdf = is_pdf_file(input_path)
    if invert and not is_pdf:
        raise ValueError("--invert requires image or PDF input")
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
                    verbose_diagnostic(verbose, "selected conversion path: render PDF pages, convert each page, then write PDF")
                    pages = pdf_grids(
                        input_path, converter, Path(directory), dpi, contrast, block_size,
                        charset, characters, palette, invert, verbose
                    )
                    render_pages(pages, stream, font_path, margin, palette)
            else:
                verbose_diagnostic(verbose, "selected conversion path: render ASCII text grid directly to PDF")
                rows = read_grid(input_path)
                render(rows, stream, font_path, page, margin, palette)
            stream.flush()
            if info is not None:
                os.fchmod(stream.fileno(), stat.S_IMODE(info.st_mode))
        os.replace(temporary, output_path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="ASCII text grid, PDF document, or image with --image")
    parser.add_argument("output", type=Path, help="PDF output file")

    shared = parser.add_argument_group("shared options")
    shared.add_argument("--font", type=Path, default=Path(DEFAULT_FONT),
                        help="monospaced TTF font path")
    shared.add_argument("--margin", type=parse_margin, default=0.5,
                        help="page margin in inches (text: default 0.5; image/PDF: default 0.5)")
    shared.add_argument("--palette", type=Path,
                        help="text/PDF/image font profile; image mode creates a new profile")
    shared.add_argument("--charset", choices=("measured", "balanced"),
                        help="character palette for image or PDF input")
    shared.add_argument("--characters",
                        help="custom measured character subset for image or PDF input")
    shared.add_argument("--invert", action="store_true",
                        help="convert negative source for image or PDF input; not text")
    shared.add_argument("--dpi", type=int,
                        help="rasterization DPI (PDF default: 150; image default: 300)")
    shared.add_argument("--contrast", choices=("0", "1"), default="0",
                        help="raster contrast mode for image/PDF input (default: 0)")
    shared.add_argument("--block-size", type=int,
                        help="pixel averaging block; image/PDF input only")
    shared.add_argument("--verbose", action="store_true",
                        help="report cache state and selected conversion path to stderr")

    image = parser.add_argument_group("raster image options (--image)")
    image.add_argument("--image", action="store_true",
                        help="convert a raster image to a measured ASCII grid and matching PDF")
    image.add_argument("--color-aware", action="store_true",
                        help="jointly select glyphs and ink colors on white")
    image.add_argument("--auto-orient", action="store_true",
                        help="apply EXIF orientation")
    image.add_argument("--color-managed", action="store_true",
                        help="convert tagged raster colors to sRGB")
    image.add_argument("--font-size", type=float,
                        help="target font size in points (default: fit the grid to the page)")
    image.add_argument("--tone-map", choices=("palette-range", "absolute"),
                        help="palette-range (default) or absolute matching")
    image.add_argument("--leading-em", type=float,
                        help="override font-derived line spacing in em")
    image.add_argument("--text-output", type=Path,
                        help="ASCII grid output (default: PDF path with .txt suffix)")
    image.add_argument("--profile-output", type=Path,
                        help="palette profile output (default: PDF path with .profile suffix)")
    image.add_argument("--no-palette-cache", action="store_true",
                        help="do not read or write the measured palette cache")

    text_pdf = parser.add_argument_group("text/PDF layout and conversion options")
    text_pdf.add_argument("--page-size", type=parse_page, default=None,
                        help="text: Letter, A4, or WIDTHxHEIGHT inches (default: Letter)")
    text_pdf.add_argument("--landscape", action="store_true",
                        help="text only: swap page width and height")
    text_pdf.add_argument("--converter", type=Path,
                        help="image or PDF input: path to the ppm-ascii executable")
    args = parser.parse_args()
    if args.block_size is not None and args.block_size <= 0:
        parser.error("--block-size must be positive")
    page_size = args.page_size or (8.5, 11)
    page = page_size[::-1] if args.landscape else page_size
    try:
        is_pdf = is_pdf_file(args.input)
        if args.dpi is not None and (
            args.dpi <= 0 or args.dpi > (1200 if args.image else 600)
        ):
            parser.error(f"--dpi must be between 1 and {'1200' if args.image else '600'}")
        if args.charset is not None and args.characters is not None:
            parser.error("--charset and --characters cannot be combined")
        if args.color_aware and not args.image:
            parser.error("--color-aware requires --image")
        if (args.auto_orient or args.color_managed) and not args.image:
            parser.error("--auto-orient and --color-managed require --image")
        if args.no_palette_cache and not args.image:
            parser.error("--no-palette-cache requires --image")
        if args.color_aware and args.contrast != "0":
            parser.error("--color-aware cannot be combined with --contrast 1")
        if args.image:
            if is_pdf:
                parser.error("--image cannot be used with PDF input")
            if args.palette is not None:
                parser.error("--image creates its own measured palette profile")
            if (args.font_size is not None and
                    (not math.isfinite(args.font_size) or not 0 < args.font_size <= 1000)):
                parser.error("--font-size must be greater than 0 and at most 1000")
            if args.leading_em is not None and (
                not math.isfinite(args.leading_em) or not 0 < args.leading_em <= 10
            ):
                parser.error("--leading-em must be greater than 0 and at most 10")
            text_path = args.text_output or args.output.with_suffix(".txt")
            profile_path = args.profile_output or args.output.with_suffix(".profile")
            create_image_pdf(
                args.input, args.output, text_path, profile_path, args.font,
                tuple(n * 72 for n in page), args.margin * 72,
                converter=args.converter,
                dpi=args.dpi if args.dpi is not None else MEASUREMENT_DPI,
                contrast=args.contrast, block_size=args.block_size,
                charset=args.charset, characters=args.characters,
                font_size=args.font_size,
                leading_override=args.leading_em,
                tone_map=args.tone_map,
                invert=args.invert,
                color_aware=args.color_aware,
                use_palette_cache=not args.no_palette_cache,
                auto_orient=args.auto_orient,
                color_managed=args.color_managed,
                verbose=args.verbose,
            )
            return 0
        if args.font_size is not None or args.leading_em is not None or args.tone_map is not None or \
                args.text_output is not None or args.profile_output is not None:
            parser.error("--font-size, --leading-em, --tone-map, --text-output, and --profile-output require --image")
        if is_pdf and (args.page_size is not None or args.landscape):
            parser.error("PDF input preserves each source page's size and orientation")
        if is_pdf and args.palette is None and args.font.resolve() != Path(DEFAULT_FONT).resolve():
            parser.error("PDF input with a non-default --font requires its matching --palette")
        if not is_pdf and (
            args.converter is not None or args.dpi is not None or
            args.contrast != "0" or args.block_size is not None or
            args.charset is not None or args.characters is not None or args.invert
        ):
            parser.error("image/PDF conversion options can only be used with raster or PDF input")
        create_pdf(
            args.input, args.output, args.font, tuple(n * 72 for n in page),
            args.margin * 72, converter=args.converter,
            dpi=args.dpi if args.dpi is not None else DEFAULT_DPI,
            contrast=args.contrast, block_size=args.block_size, charset=args.charset,
            characters=args.characters, palette=args.palette, invert=args.invert,
            verbose=args.verbose,
        )
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
