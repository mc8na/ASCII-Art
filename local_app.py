#!/usr/bin/env python3
"""Local, session-only browser interface for image intake."""

import argparse
import copy
import fcntl
import hashlib
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import stat
import subprocess
import struct
import sys
import tempfile
import threading
import time
import zipfile
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote
import webbrowser
from functools import lru_cache

from ascii_conversion import ConversionRequest, read_conversion_result
from ascii_pdf import (
    DEFAULT_FONT, MEASUREMENT_DPI, converter_grid_dimensions, grid_fit_size_dimensions,
    image_dimensions, load_pdf_backend, palette_cache_path, palette_profile_matches,
    parse_margin, parse_page, restore_cached_palette, store_cached_palette,
    validate_palette_font,
)

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
MAX_UPLOAD = 50 * 1024 * 1024
MAX_PIXELS = 50_000_000
SOURCE_THUMBNAIL_MAX_EDGE = 512
SOURCE_THUMBNAIL_MAX_BYTES = 4 * 1024 * 1024
DECODED_SOURCE_CACHE_VERSION = "native-normalized-ppm-v1"
HEIF_PRIMARY_SELECTION_VERSION = "heif-primary-still-v1"
SESSION_NAME = re.compile(r"session-[0-9a-f]{32}\Z")
IMAGE_ID = re.compile(r"[0-9a-f]{32}\Z")
MAX_FONT = 10 * 1024 * 1024
FONT_LOCK = threading.Lock()


def validate_font(path):
    try:
        from measure_palette import font_leading
    except ImportError as exc:
        raise ValueError("Install the Python dependencies in requirements.txt to validate fonts.") from exc
    with FONT_LOCK:
        load_pdf_backend(path)
        font_leading(path)


@lru_cache(maxsize=1)
def local_fonts():
    try:
        import measure_palette
    except ImportError as exc:
        raise ValueError("Install the Python dependencies in requirements.txt to validate fonts.") from exc
    candidates = [Path(DEFAULT_FONT)]
    if sys.platform == "darwin":
        for root in (Path("/System/Library/Fonts"), Path("/Library/Fonts"),
                     Path.home() / "Library/Fonts"):
            if root.is_dir():
                candidates.extend(sorted(root.rglob("*.ttf")))
                candidates.extend(sorted(root.rglob("*.TTF")))
    elif shutil.which("fc-list"):
        result = subprocess.run(["fc-list", "--format=%{file}\\n"], capture_output=True,
                                text=True, timeout=30)
        if result.returncode:
            raise ValueError(f"Unable to list local fonts: {result.stderr.strip()}")
        candidates.extend(Path(name) for name in sorted(result.stdout.splitlines())
                          if name.lower().endswith(".ttf"))
    else:
        for root in (Path("/usr/share/fonts"), Path("/usr/local/share/fonts"),
                     Path.home() / ".local/share/fonts", Path.home() / ".fonts"):
            if root.is_dir():
                candidates.extend(sorted(root.rglob("*.ttf")))
    fonts = []
    seen = set()
    for candidate in candidates:
        path = str(candidate.resolve())
        if path in seen or not Path(path).is_file():
            continue
        seen.add(path)
        try:
            validate_font(Path(path))
        except ValueError:
            continue
        fonts.append({"path": path, "name": Path(path).name})
    return tuple(fonts)


def default_settings(converter, fonts):
    return {
        "color_aware": False, "invert": False, "auto_orient": True,
        "use_stored_orientation": False, "color_managed": True,
        "retry_without_color_profile": False,
        "tone_map": "palette-range", "contrast": "0",
        "detail_mode": "automatic", "block_size": None, "font_size": None,
        "charset": "balanced", "characters": "",
        "font_path": fonts[0]["path"] if fonts else "",
        "page_size": "Letter", "page_width": None, "page_height": None,
        "orientation_mode": "auto", "margin": 0.5, "leading_em": None,
        "dpi": MEASUREMENT_DPI, "palette_cache": True,
        "converter": str(converter), "verbose": False,
    }


def tonal_treatment(color_aware, tone_map, contrast):
    if color_aware:
        if (tone_map, contrast) == ("palette-range", "0"):
            return "preserve-color-differences"
        if (tone_map, contrast) == ("absolute", "0"):
            return "match-source-colors"
    elif (tone_map, contrast) == ("palette-range", "0"):
        return "emphasize-detail"
    elif (tone_map, contrast) == ("absolute", "0"):
        return "preserve-brightness"
    elif (tone_map, contrast) == ("absolute", "1"):
        return "increase-contrast"
    raise ValueError("Invalid tonal treatment.")


def apply_tonal_treatment(settings, treatment):
    result = copy.deepcopy(settings)
    choices = {
        "emphasize-detail": (False, "palette-range", "0"),
        "preserve-brightness": (False, "absolute", "0"),
        "increase-contrast": (False, "absolute", "1"),
        "preserve-color-differences": (True, "palette-range", "0"),
        "match-source-colors": (True, "absolute", "0"),
    }
    if treatment not in choices:
        raise ValueError("Invalid tonal treatment.")
    color, tone_map, contrast = choices[treatment]
    result["color_aware"] = color
    result["tone_map"] = tone_map
    result["contrast"] = contrast
    return result


def preview_error_message(detail):
    text = str(detail).lower()
    if "empty rendered cell" in text or "unable to measure" in text:
        return "Preview too detailed. Increase font size or DPI, reduce margins, or choose Automatic detail."
    if "image grid cannot fit" in text or "page is too small" in text:
        return "Preview is too large for the page. Increase page size or reduce margins."
    if "font" in text and any(marker in text for marker in (
            "missing", "cannot", "does not contain", "load", "unsupported", "compat",
    )):
        return "Selected font cannot be used. Choose another font and try again."
    if "timed out" in text or "timeout" in text:
        return "Preview took too long. Reduce the detail level or try again."
    if "could not be decoded" in text or "unable to decode" in text or "unsupported image" in text:
        return "The image could not be previewed. Try another image or export a copy."
    if "pymupdf" in text or "renderer" in text or "pdf" in text:
        return "Preview could not be rendered. Check the settings and try again."
    if "converter" in text and ("unavailable" in text or "executable" in text):
        return "The preview converter is unavailable. Reinstall the app dependencies and try again."
    if "unable to publish preview" in text:
        return "Preview could not be prepared. Try again."
    return "Preview could not be generated. Check the settings and try again."


def metadata_error_kind(detail):
    text = detail.lower()
    orientation_markers = (
        "invalid png exif orientation", "invalid jpeg exif orientation",
        "invalid webp exif orientation", "webp exif metadata is too large",
        "exif metadata is too large", "invalid heif exif orientation",
    )
    if any(marker in text for marker in orientation_markers):
        return "orientation"
    color_markers = (
        "invalid embedded icc profile", "unsupported icc profile",
        "unable to initialize icc", "conflicting png srgb and chrm metadata",
        "png chr m metadata", "png chrm metadata", "png chrom metadata", "png chr m",
        "invalid png gamma metadata", "png chromaticities", "png iccp",
        "unsupported jpeg icc", "invalid jpeg metadata", "invalid jpeg icc",
        "webp icc profile is too large", "invalid webp icc", "heif icc profile",
        "heif color metadata",
    )
    if any(marker in text for marker in color_markers):
        return "color-profile"
    return None


def validate_settings(settings, fonts):
    if not isinstance(settings, dict) or set(settings) != set(default_settings("", [])):
        raise ValueError("Invalid settings fields.")
    for key in ("color_aware", "invert", "auto_orient", "use_stored_orientation",
                "color_managed", "retry_without_color_profile", "palette_cache", "verbose"):
        if type(settings[key]) is not bool:
            raise ValueError(f"{key} must be a checkbox value.")
    for key, choices in (
        ("tone_map", ("palette-range", "absolute")), ("contrast", ("0", "1")),
        ("detail_mode", ("automatic", "block", "font")), ("charset", ("balanced", "measured", "custom")),
        ("page_size", ("Letter", "A4", "custom")), ("orientation_mode", ("auto", "portrait", "landscape")),
    ):
        if settings[key] not in choices:
            raise ValueError(f"Invalid {key}.")
    if settings["color_aware"] and settings["contrast"] == "1":
        raise ValueError("Color-aware output cannot use contrast stretching (contrast 1).")
    block, size = settings["block_size"], settings["font_size"]
    if settings["detail_mode"] == "block":
        if type(block) is not int or not 1 <= block <= 2**53 - 1 or size is not None:
            raise ValueError("Block size must be a positive integer, with no target font size.")
    elif settings["detail_mode"] == "font":
        if (block is not None or type(size) not in (int, float)
                or not 0 < size <= 1000):
            raise ValueError("Target font size must be greater than 0 and at most 1000 pt, with no block size.")
    elif block is not None or size is not None:
        raise ValueError("Automatic detail cannot include a block size or target font size.")
    characters = settings["characters"]
    if not isinstance(characters, str):
        raise ValueError("Custom characters must be text.")
    ConversionRequest(converter=Path("."), input_path=Path("."), text_output=Path("."),
                      charset=None if settings["charset"] == "custom" else settings["charset"],
                      characters=characters if settings["charset"] == "custom" else None).command()
    if settings["charset"] != "custom" and characters:
        raise ValueError("Custom characters can only be used with the custom character choice.")
    if not isinstance(settings["font_path"], str) or settings["font_path"] not in {font["path"] for font in fonts}:
        raise ValueError("Choose a compatible local font or upload a TrueType font.")
    validate_font(Path(settings["font_path"]))
    page_size = settings["page_size"]
    width, height = settings["page_width"], settings["page_height"]
    if page_size == "custom":
        if any(type(n) not in (int, float) or not 0 < n <= 200 for n in (width, height)):
            raise ValueError("Custom page dimensions must be greater than 0 and at most 200 inches.")
        try:
            page = parse_page(f"{width}x{height}")
        except argparse.ArgumentTypeError as exc:
            raise ValueError(str(exc)) from exc
    else:
        if width is not None or height is not None:
            raise ValueError("Custom dimensions require the custom page size.")
        page = parse_page(page_size)
    margin = settings["margin"]
    if type(margin) not in (int, float):
        raise ValueError("Margin must be a number.")
    try:
        margin = parse_margin(str(margin))
    except argparse.ArgumentTypeError as exc:
        raise ValueError(str(exc)) from exc
    if margin * 2 >= min(page):
        raise ValueError("Margins must leave usable space on the page.")
    leading = settings["leading_em"]
    if leading is not None and (type(leading) not in (int, float) or not 0 < leading <= 10):
        raise ValueError("Line spacing must be greater than 0 and at most 10 em.")
    dpi = settings["dpi"]
    if type(dpi) is not int or not 1 <= dpi <= 1200:
        raise ValueError("Measurement DPI must be an integer between 1 and 1200.")
    converter = settings["converter"]
    if not isinstance(converter, str) or not converter or not Path(converter).is_file() or not os.access(converter, os.X_OK):
        raise ValueError("Converter path must be an executable regular file.")
    if settings["retry_without_color_profile"] and not settings["color_managed"]:
        raise ValueError("Retry without color profile requires color management to be enabled.")
    if not settings["palette_cache"]:
        raise ValueError("The local app always uses the palette cache.")


def open_lock(path, create=False):
    flags = os.O_RDWR | os.O_NOFOLLOW
    if create:
        flags |= os.O_CREAT
    fd = os.open(path, flags, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError(f"Not a regular lock file: {path}")
    return os.fdopen(fd, "r+")


class SessionDirectory:
    def __init__(self, base=None):
        self.root = Path(base or tempfile.gettempdir()) / f"ascii-art-{os.getuid()}"
        try:
            self.root.mkdir(mode=0o700)
        except FileExistsError:
            pass
        info = self.root.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise ValueError(f"Session root must be a private directory owned by you: {self.root}")
        self.lock = None
        with open_lock(self.root / ".root-lock", create=True) as root_lock:
            fcntl.flock(root_lock, fcntl.LOCK_EX)
            self._cleanup_stale()
            name = "session-" + secrets.token_hex(16)
            self.path = self.root / name
            self.path.mkdir(mode=0o700)
            try:
                self.lock = open_lock(self.path / ".lock", create=True)
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                (self.path / ".session").write_text(name, encoding="ascii")
            except BaseException:
                if self.lock:
                    self.lock.close()
                shutil.rmtree(self.path)
                raise

    def _cleanup_stale(self):
        for path in self.root.iterdir():
            if not SESSION_NAME.fullmatch(path.name) or not stat.S_ISDIR(path.lstat().st_mode):
                continue
            marker = path / ".session"
            try:
                if not stat.S_ISREG(marker.lstat().st_mode) or marker.read_text("ascii") != path.name:
                    continue
                with open_lock(path / ".lock") as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    shutil.rmtree(path)
            except (FileNotFoundError, UnicodeError):
                continue

    def close(self):
        if self.lock is None:
            return
        try:
            with open_lock(self.root / ".root-lock") as root_lock:
                fcntl.flock(root_lock, fcntl.LOCK_EX)
                shutil.rmtree(self.path)
        finally:
            self.lock.close()
            self.lock = None


def media_type(path):
    data = path.read_bytes()
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        pos = 2
        saw_mpf = False
        while pos + 4 <= len(data):
            if data[pos] != 0xff:
                pos += 1
                continue
            marker = data[pos + 1]
            pos += 2
            if marker in (0xda, 0xd9):
                break
            if pos + 2 > len(data):
                break
            segment_size = int.from_bytes(data[pos:pos + 2], "big")
            if segment_size < 2 or pos + segment_size > len(data):
                break
            payload = pos + 2
            end = pos + segment_size
            if marker == 0xe2 and payload + 16 <= end:
                mpf_payload = data[payload:end]
                if mpf_payload.startswith(b"MPF\0"):
                    little = mpf_payload[4:6] == b"II"
                    big = mpf_payload[4:6] == b"MM"
                    if little or big:
                        signature = (int.from_bytes(mpf_payload[6:8], "little") if little
                                     else int.from_bytes(mpf_payload[6:8], "big"))
                        root = (int.from_bytes(mpf_payload[8:12], "little") if little
                                else int.from_bytes(mpf_payload[8:12], "big"))
                        if signature == 42 and 0 <= root <= len(mpf_payload) - 6:
                            entry_offset = 4 + root
                            if entry_offset + 2 <= len(mpf_payload):
                                entry_count = (int.from_bytes(mpf_payload[entry_offset:entry_offset + 2], "little")
                                               if little else
                                               int.from_bytes(mpf_payload[entry_offset:entry_offset + 2], "big"))
                                if entry_count and entry_offset + 2 + entry_count * 12 <= len(mpf_payload):
                                    saw_mpf = True
                                    break
            pos = end
        return "image/mpo" if saw_mpf else "image/jpeg"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        box_size = int.from_bytes(data[:4], "big")
        if box_size == 1:
            if len(data) < 16:
                raise ValueError("Unsupported or truncated ISO-BMFF container.")
            box_size = int.from_bytes(data[8:16], "big")
            brand_start = 16
            compatible_start = 24
        elif box_size == 0:
            box_size = len(data)
            brand_start = 8
            compatible_start = 16
        else:
            brand_start = 8
            compatible_start = 16
        if box_size < 16 or box_size > len(data):
            raise ValueError("Unsupported or truncated ISO-BMFF container.")
        is_avif = ((box_size - brand_start >= 4 and
                    data[brand_start:brand_start + 4] in (b"avif", b"avis")) or
                   any(data[offset:offset + 4] in (b"avif", b"avis")
                       for offset in range(compatible_start,
                                            box_size - 3,
                                            4)))
        if is_avif:
                return "image/avif"
        return "image/heif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"II\x2a\x00") or data.startswith(b"MM\x00\x2a"):
        return "image/tiff"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"P6"):
        return "image/x-portable-pixmap"
    raise ValueError("Unsupported image. Choose a P6 PPM, PNG, JPEG/MPO, still WebP, HEIC/HEIF, AVIF, TIFF, or static GIF.")


def page_orientation(dimensions):
    return "landscape" if dimensions[0] > dimensions[1] else "portrait"


def safe_pdf_filename(name):
    if not isinstance(name, str):
        raise ValueError("Filename must be text.")
    name = name.strip()
    if not name or len(name) > 255 or any(char in '\\/' or ord(char) < 32 or ord(char) == 127 for char in name):
        raise ValueError("Use a filename without folders or control characters.")
    stem = name[:-4] if name.lower().endswith(".pdf") else name
    stem = stem.strip(" .")
    if not stem:
        raise ValueError("Filename must include a name.")
    if stem in (".", ".."):
        raise ValueError("Filename is not allowed.")
    return stem + ".pdf"


def effective_page_size(settings, orientation):
    if settings["page_size"] == "Letter":
        width, height = 8.5, 11.0
    elif settings["page_size"] == "A4":
        width, height = 210 / 25.4, 297 / 25.4
    else:
        width, height = settings["page_width"], settings["page_height"]
    if orientation == "landscape":
        width, height = height, width
    return width, height


def settings_to_pdf_command(settings, input_path, output_path, text_path, profile_path,
                            converter):
    command = [
        sys.executable, str(ROOT / "ascii_pdf.py"),
        str(input_path), str(output_path),
        "--image", "--font", settings["font_path"],
        "--margin", str(settings["margin"]),
        "--dpi", str(settings["dpi"]),
        "--contrast", settings["contrast"],
        "--converter", str(converter),
        "--text-output", str(text_path),
        "--profile-output", str(profile_path),
    ]
    orientation = settings["_effective_orientation"]
    width, height = effective_page_size(settings, orientation)
    command.extend(("--page-size", f"{width:g}x{height:g}"))
    if settings["detail_mode"] == "block":
        command.extend(("--block-size", str(settings["block_size"])))
    elif settings["detail_mode"] == "font":
        command.extend(("--font-size", str(settings["font_size"])))
    if settings["charset"] == "measured":
        command.extend(("--charset", "measured"))
    elif settings["charset"] == "balanced":
        command.extend(("--charset", "balanced"))
    else:
        command.extend(("--characters", settings["characters"]))
    command.extend(("--tone-map", settings["tone_map"]))
    if settings["invert"]:
        command.append("--invert")
    if settings["color_aware"]:
        command.append("--color-aware")
    if settings["auto_orient"] and not settings["use_stored_orientation"]:
        command.append("--auto-orient")
    if settings["color_managed"] and not settings["retry_without_color_profile"]:
        command.append("--color-managed")
    if settings["leading_em"] is not None:
        command.extend(("--leading-em", str(settings["leading_em"])))
    if not settings["palette_cache"]:
        command.append("--no-palette-cache")
    if settings["verbose"]:
        command.append("--verbose")
    return command


def detail_equivalents(settings, input_path, converter):
    from measure_palette import font_leading

    auto_orient = settings["auto_orient"] and not settings["use_stored_orientation"]
    color_managed = settings["color_managed"] and not settings["retry_without_color_profile"]
    width, height = image_dimensions(
        converter, input_path, auto_orient=auto_orient, color_managed=color_managed,
    )
    _, font = load_pdf_backend(settings["font_path"])
    leading, _ = font_leading(settings["font_path"], settings["leading_em"])
    advance = font.face.charWidths[ord("M")] / 1000
    page = tuple(value * 72 for value in effective_page_size(
        settings, settings["_effective_orientation"],
    ))
    margin = settings["margin"] * 72

    def fitted_size(block_size):
        columns, rows = converter_grid_dimensions(
            converter, width, height, block_size, advance, leading,
        )
        return grid_fit_size_dimensions(columns, rows, font, page, margin, leading)

    if settings["detail_mode"] == "font":
        target = settings["font_size"]
        low, high = 1, max(width, height)
        while low < high:
            candidate = (low + high) // 2
            if fitted_size(candidate) >= target:
                high = candidate
            else:
                low = candidate + 1
        block_size = low
        font_size = min(target, fitted_size(block_size))
    else:
        block_size = settings["block_size"] if settings["detail_mode"] == "block" else 1
        font_size = fitted_size(block_size)
    return {"block_size": block_size, "font_size": min(1000, font_size)}


class ImageSession:
    def __init__(self, directory, converter):
        self.directory = Path(directory)
        self.converter = Path(converter)
        self.source_thumbnail_directory = self.directory / "source-thumbnails"
        self.source_thumbnail_directory.mkdir(mode=0o700, exist_ok=True)
        self.source_thumbnail_lock = threading.Lock()
        self.decoded_source_directory = self.directory / "decoded-sources"
        self.decoded_source_directory.mkdir(mode=0o700, exist_ok=True)
        self.decoded_source_lock = threading.Lock()
        self.images = {}
        self.lock = threading.Lock()
        self.fonts = list(local_fonts())
        self.batch_destination = {"mode": "browser", "folder": None}

    def _variant(self, image, variant_id=None):
        variants = image.setdefault("variants", [])
        if variants and "variant" not in image:
            image["variant"] = variants[0]
        if variant_id is None:
            variant_id = image.get("selected_variant") or (variants[0]["id"] if variants else None)
        for variant in variants:
            if variant["id"] == variant_id:
                image["selected_variant"] = variant_id
                image["variant"] = variant
                return variant
        raise KeyError("Variant not found.")

    def add(self, source, name):
        image_id = secrets.token_hex(16)
        path = self.directory / (image_id + ".image")
        validation = self.directory / (image_id + ".txt")
        try:
            with path.open("xb") as target:
                shutil.copyfileobj(source, target, 1024 * 1024)
            kind = media_type(path)
            stored = image_dimensions(self.converter, path)
            if stored[0] * stored[1] > MAX_PIXELS:
                raise ValueError(f"Image exceeds the {MAX_PIXELS:,}-pixel intake limit.")
            orientation_metadata_error = False
            try:
                oriented = image_dimensions(self.converter, path, auto_orient=True)
            except ValueError as exc:
                error_kind = metadata_error_kind(str(exc))
                if error_kind != "orientation":
                    raise
                orientation_metadata_error = True
                oriented = stored
            validation_input = path
            normalized_validation, was_normalized = self.normalized_source(
                image_id,
                not orientation_metadata_error,
                False,
            )
            if was_normalized:
                validation_input = normalized_validation
            env = os.environ.copy()
            env["TMPDIR"] = str(self.directory)
            env["XDG_CACHE_HOME"] = str(self.directory / "palette-cache")
            validation_command = [str(self.converter), str(validation_input), str(validation), "0",
                                  "--block-size", str(max(stored))]
            if not was_normalized and not orientation_metadata_error:
                validation_command.append("--auto-orient")
            try:
                result = subprocess.run(
                    validation_command,
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=120, env=env,
                )
            except subprocess.TimeoutExpired as exc:
                raise ValueError("Image validation timed out after 120 seconds.") from exc
            if result.returncode:
                raise ValueError("Image could not be decoded: " +
                                 (result.stderr.strip() or "converter failed"))
            validation.unlink(missing_ok=True)
            self.source_thumbnail(image_id,
                                  kind != "image/x-portable-pixmap" and not orientation_metadata_error,
                                  False)
            variant = {
                "id": secrets.token_hex(16),
                "name": "Original",
                "filename": safe_pdf_filename(Path(name).stem + "-original"),
                "destination": None,
                "auto_orient": True,
                "orientation_mode": "auto",
                "page_orientation": page_orientation(oriented),
                "status": "not generated",
                "settings": default_settings(self.converter, self.fonts),
            }
            variant["orientation_metadata_error"] = orientation_metadata_error
            variant["settings"]["use_stored_orientation"] = orientation_metadata_error
            variant["page_orientation"] = page_orientation(oriented)
            image = {
                "id": image_id, "name": name, "media_type": kind,
                "stored_dimensions": stored, "oriented_dimensions": oriented,
                "effective_dimensions": oriented,
                "orientation_metadata_error": orientation_metadata_error,
                "variants": [variant], "variant": variant,
                "selected_variant": variant["id"],
            }
            with self.lock:
                self.images[image_id] = image
            return image
        except BaseException:
            path.unlink(missing_ok=True)
            self.invalidate_decoded_sources(image_id)
            raise
        finally:
            validation.unlink(missing_ok=True)

    def update(self, image_id, auto_orient, orientation_mode):
        if type(auto_orient) is not bool or orientation_mode not in ("auto", "portrait", "landscape"):
            raise ValueError("Invalid orientation settings.")
        with self.lock:
            image = self.images.get(image_id)
            if image is None:
                raise KeyError("Image not found.")
            variant = image["variant"]
            variant["auto_orient"] = auto_orient
            variant["orientation_mode"] = orientation_mode
            variant["settings"]["auto_orient"] = auto_orient
            variant["settings"]["orientation_mode"] = orientation_mode
            dimensions = (image["stored_dimensions"] if variant["settings"]["use_stored_orientation"]
                          else image["oriented_dimensions" if auto_orient else "stored_dimensions"])
            image["effective_dimensions"] = dimensions
            variant["page_orientation"] = (
                page_orientation(dimensions) if orientation_mode == "auto" else orientation_mode
            )
            return json.loads(json.dumps(image))

    def update_settings(self, image_id, settings):
        with self.lock:
            image = self.images.get(image_id)
            if image is None:
                raise KeyError("Image not found.")
            validate_settings(settings, self.fonts)
            variant = image["variant"]
            variant["settings"] = settings.copy()
            variant["auto_orient"] = settings["auto_orient"]
            variant["orientation_mode"] = settings["orientation_mode"]
            dimensions = (image["stored_dimensions"] if settings["use_stored_orientation"]
                          else image["oriented_dimensions" if settings["auto_orient"] else "stored_dimensions"])
            image["effective_dimensions"] = dimensions
            variant["page_orientation"] = (
                page_orientation(dimensions) if settings["orientation_mode"] == "auto"
                else settings["orientation_mode"]
            )
            return json.loads(json.dumps(image))

    def select_variant(self, image_id, variant_id):
        with self.lock:
            image = self.images.get(image_id)
            if image is None:
                raise KeyError("Image not found.")
            self._variant(image, variant_id)
            return json.loads(json.dumps(image))

    def add_variant(self, image_id, name=None, filename=None, source_variant_id=None):
        with self.lock:
            image = self.images.get(image_id)
            if image is None:
                raise KeyError("Image not found.")
            source = self._variant(image, source_variant_id)
            number = len(image["variants"]) + 1
            variant = copy.deepcopy(source)
            variant["id"] = secrets.token_hex(16)
            variant["name"] = name.strip() if isinstance(name, str) and name.strip() else f"Variant {number}"
            if filename is not None:
                variant["filename"] = safe_pdf_filename(filename)
            else:
                base = safe_pdf_filename(Path(image["name"]).stem)[:-4]
                variant["filename"] = safe_pdf_filename(f"{base}-variant-{number}")
            variant["destination"] = None
            variant["status"] = "not generated"
            dimensions = (image["stored_dimensions"] if variant["settings"]["use_stored_orientation"]
                          else image["oriented_dimensions" if variant["auto_orient"] else "stored_dimensions"])
            variant["page_orientation"] = (
                page_orientation(dimensions) if variant["orientation_mode"] == "auto"
                else variant["orientation_mode"]
            )
            image["variants"].append(variant)
            image["selected_variant"] = variant["id"]
            image["variant"] = variant
            return json.loads(json.dumps(image))

    def duplicate_variant(self, image_id, variant_id, name=None):
        with self.lock:
            image = self.images.get(image_id)
            if image is None:
                raise KeyError("Image not found.")
            source = self._variant(image, variant_id)
            number = len(image["variants"]) + 1
            variant = copy.deepcopy(source)
            variant["id"] = secrets.token_hex(16)
            variant["name"] = (name.strip() if isinstance(name, str) and name.strip()
                               else f"{source['name']} copy")
            variant["filename"] = safe_pdf_filename(
                f"{Path(source['filename']).stem}-{number}"
            )
            variant["status"] = "not generated"
            image["variants"].append(variant)
            image["selected_variant"] = variant["id"]
            image["variant"] = variant
            return json.loads(json.dumps(image))

    def rename_variant(self, image_id, variant_id, name=None, filename=None):
        with self.lock:
            image = self.images.get(image_id)
            if image is None:
                raise KeyError("Image not found.")
            variant = self._variant(image, variant_id)
            if name is not None:
                if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
                    raise ValueError("Variant name must contain 1 to 100 characters.")
                variant["name"] = name.strip()
            if filename is not None:
                variant["filename"] = safe_pdf_filename(filename)
            return json.loads(json.dumps(image))

    def remove_variant(self, image_id, variant_id):
        with self.lock:
            image = self.images.get(image_id)
            if image is None:
                raise KeyError("Image not found.")
            variants = image["variants"]
            if len(variants) <= 1:
                raise ValueError("Each image must keep at least one variant.")
            if not any(variant["id"] == variant_id for variant in variants):
                raise KeyError("Variant not found.")
            image["variants"] = [variant for variant in variants if variant["id"] != variant_id]
            if image.get("selected_variant") == variant_id:
                image["selected_variant"] = image["variants"][0]["id"]
            image["variant"] = next(
                variant for variant in image["variants"]
                if variant["id"] == image["selected_variant"]
            )
            return json.loads(json.dumps(image))

    def update_variant_settings(self, image_id, variant_id, settings):
        with self.lock:
            image = self.images.get(image_id)
            if image is None:
                raise KeyError("Image not found.")
            validate_settings(settings, self.fonts)
            variant = next((item for item in image["variants"] if item["id"] == variant_id), None)
            if variant is None:
                raise KeyError("Variant not found.")
            variant["settings"] = copy.deepcopy(settings)
            variant["auto_orient"] = settings["auto_orient"]
            variant["orientation_mode"] = settings["orientation_mode"]
            dimensions = (image["stored_dimensions"] if settings["use_stored_orientation"]
                          else image["oriented_dimensions" if settings["auto_orient"] else "stored_dimensions"])
            variant["page_orientation"] = (
                page_orientation(dimensions) if settings["orientation_mode"] == "auto"
                else settings["orientation_mode"]
            )
            image["effective_dimensions"] = dimensions
            return json.loads(json.dumps(image))

    def apply_settings_to_all(self, settings):
        with self.lock:
            validate_settings(settings, self.fonts)
            for image in self.images.values():
                for variant in image.setdefault("variants", [image["variant"]]):
                    variant["settings"] = copy.deepcopy(settings)
                    variant["auto_orient"] = settings["auto_orient"]
                    variant["orientation_mode"] = settings["orientation_mode"]
                    dimensions = (image["stored_dimensions"] if settings["use_stored_orientation"]
                                  else image["oriented_dimensions" if settings["auto_orient"] else "stored_dimensions"])
                    variant["page_orientation"] = (
                        page_orientation(dimensions) if settings["orientation_mode"] == "auto"
                        else settings["orientation_mode"]
                    )
                image["effective_dimensions"] = (
                    image["stored_dimensions"] if settings["use_stored_orientation"]
                    else image["oriented_dimensions"] if settings["auto_orient"]
                    else image["stored_dimensions"]
                )
            return json.loads(json.dumps(list(self.images.values())))

    def set_batch_destination(self, mode, folder=None):
        if mode not in ("browser", "folder"):
            raise ValueError("Destination mode must be browser or folder.")
        if mode == "browser":
            self.batch_destination = {"mode": "browser", "folder": None}
            return copy.deepcopy(self.batch_destination)
        folder = self.validate_folder(folder)
        self.batch_destination = {"mode": "folder", "folder": str(folder)}
        return copy.deepcopy(self.batch_destination)

    def validate_folder(self, folder):
        if not isinstance(folder, str) or not folder.strip():
            raise ValueError("Choose a local destination folder.")
        path = Path(folder).expanduser()
        try:
            path = path.resolve(strict=True)
        except FileNotFoundError as exc:
            raise ValueError("Destination folder does not exist.") from exc
        if not path.is_dir():
            raise ValueError("Destination must be a folder.")
        if not os.access(path, os.W_OK):
            raise ValueError("Destination folder is not writable.")
        return path

    def set_variant_destination(self, image_id, variant_id, destination):
        if not isinstance(destination, dict):
            raise ValueError("Invalid destination override.")
        mode = destination.get("mode")
        if mode not in (None, "browser", "folder", "batch"):
            raise ValueError("Invalid destination mode.")
        with self.lock:
            image = self.images.get(image_id)
            if image is None:
                raise KeyError("Image not found.")
            variant = self._variant(image, variant_id)
            if mode in (None, "batch"):
                variant["destination"] = None
            elif mode == "browser":
                variant["destination"] = {"mode": "browser", "folder": None}
            else:
                variant["destination"] = {
                    "mode": "folder",
                    "folder": str(self.validate_folder(destination.get("folder"))),
                }
            return json.loads(json.dumps(image))

    def collision_report(self, policy="ask"):
        if policy not in ("ask", "replace", "rename", "skip"):
            raise ValueError("Invalid collision policy.")
        names = set()
        conflicts = []
        for image in self.images.values():
            for variant in image["variants"]:
                filename = safe_pdf_filename(variant["filename"])
                key = filename.lower()
                destination = variant["destination"] or self.batch_destination
                folder = Path(destination["folder"]) if destination["mode"] == "folder" else None
                location = str(folder) if folder else "browser"
                existing = False
                if folder:
                    existing = (folder / filename).exists()
                location_key = (location.lower(), key)
                duplicate = location_key in names
                if duplicate:
                    suggested = self._unique_filename(filename, names, location)
                    conflicts.append({
                        "image_id": image["id"], "variant_id": variant["id"],
                        "filename": filename, "location": location,
                        "kind": "batch", "suggested_filename": suggested,
                    })
                    names.add((location.lower(), suggested.lower()))
                elif existing:
                    suggested = self._unique_filename(filename, names, location)
                    conflicts.append({
                        "image_id": image["id"], "variant_id": variant["id"],
                        "filename": filename, "location": location,
                        "kind": "existing", "suggested_filename": suggested,
                    })
                    names.add((location.lower(), suggested.lower()))
                names.add(location_key)
        return {"policy": policy, "conflicts": conflicts}

    def _unique_filename(self, filename, names, location):
        stem = Path(filename).stem
        suffix = 2
        while True:
            candidate = safe_pdf_filename(f"{stem}-{suffix}")
            if (location.lower(), candidate.lower()) not in names:
                return candidate
            suffix += 1

    def batch_destination_info(self):
        return copy.deepcopy(self.batch_destination)

    def add_font(self, source, name):
        path = self.directory / (secrets.token_hex(16) + ".ttf")
        try:
            with path.open("xb") as target:
                shutil.copyfileobj(source, target, 1024 * 1024)
            validate_font(path)
            font = {"path": str(path), "name": name + " (uploaded)"}
            with self.lock:
                self.fonts.append(font)
            return font
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    def list_fonts(self):
        with self.lock:
            return list(self.fonts)

    def get(self, image_id):
        with self.lock:
            image = self.images.get(image_id)
            return json.loads(json.dumps(image)) if image is not None else None

    def remove_image(self, image_id):
        if not re.fullmatch(r"[0-9a-f]{32}", image_id):
            raise KeyError("Image not found.")
        with self.lock:
            if image_id not in self.images:
                raise KeyError("Image not found.")
            with self.source_thumbnail_lock:
                with self.decoded_source_lock:
                    for path in self.source_thumbnail_directory.glob(f"{image_id}-*.png"):
                        path.unlink(missing_ok=True)
                    for path in self.decoded_source_directory.glob(f"{image_id}-*.ppm"):
                        path.unlink(missing_ok=True)
                    (self.directory / f"{image_id}.image").unlink(missing_ok=True)
            del self.images[image_id]
        return {"removed": True}

    @staticmethod
    def _valid_source_thumbnail(data):
        if not (29 <= len(data) <= SOURCE_THUMBNAIL_MAX_BYTES):
            return False
        if data[:8] != b"\x89PNG\r\n\x1a\n":
            return False
        offset = 8
        saw_header = False
        saw_data = False
        while offset < len(data):
            if len(data) - offset < 12:
                return False
            length = struct.unpack(">I", data[offset:offset + 4])[0]
            end = offset + length + 12
            if end > len(data):
                return False
            kind = data[offset + 4:offset + 8]
            payload = data[offset + 8:offset + 8 + length]
            checksum = struct.unpack(">I", data[offset + 8 + length:end])[0]
            if zlib.crc32(data[offset + 4:offset + 8 + length]) & 0xffffffff != checksum:
                return False
            if not saw_header:
                if kind != b"IHDR" or length != 13:
                    return False
                width, height, depth, color, compression, filtering, interlace = struct.unpack(
                    ">IIBBBBB", payload,
                )
                if (not 0 < width <= SOURCE_THUMBNAIL_MAX_EDGE or
                        not 0 < height <= SOURCE_THUMBNAIL_MAX_EDGE or
                        depth != 8 or color != 2 or compression != 0 or
                        filtering != 0 or interlace != 0):
                    return False
                saw_header = True
            elif kind == b"IHDR":
                return False
            elif kind == b"IDAT":
                saw_data = True
            elif kind == b"IEND":
                return length == 0 and saw_data and end == len(data)
            offset = end
        return False

    @staticmethod
    def _source_digest(path):
        digest = hashlib.sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _valid_decoded_ppm(path, expected_dimensions=None):
        try:
            if path.stat().st_size > 300 * 1024 * 1024:
                return False
            with path.open("rb") as source:
                if source.readline().strip() != b"P6":
                    return False
                dimensions = source.readline().split()
                if len(dimensions) != 2:
                    return False
                width, height = int(dimensions[0]), int(dimensions[1])
                if not (0 < width and 0 < height):
                    return False
                if width * height > MAX_PIXELS:
                    return False
                if expected_dimensions is not None and (width, height) != expected_dimensions:
                    return False
                if source.readline().strip() != b"65535":
                    return False
                raster_offset = source.tell()
                return path.stat().st_size == raster_offset + width * height * 6
        except (OSError, ValueError):
            return False

    def normalized_source(self, image_id, auto_orient, color_managed, process_callback=None):
        source_path = self.directory / f"{image_id}.image"
        if not source_path.is_file() or media_type(source_path) == "image/x-portable-pixmap":
            return source_path, False
        digest = self._source_digest(source_path)
        mode = f"{'oriented' if auto_orient else 'stored'}-{'managed' if color_managed else 'plain'}"
        cache_name = f"{image_id}-{digest}-{mode}-{DECODED_SOURCE_CACHE_VERSION}-{HEIF_PRIMARY_SELECTION_VERSION}.ppm"
        cache_path = self.decoded_source_directory / cache_name
        expected = (None if auto_orient is False else None)
        with self.decoded_source_lock:
            if cache_path.is_file() and self._valid_decoded_ppm(cache_path, expected):
                return cache_path, True
            cache_path.unlink(missing_ok=True)
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{image_id}-", suffix=".ppm", dir=self.decoded_source_directory,
            )
            os.close(descriptor)
            temporary_path = Path(temporary_name)
            try:
                command = [str(self.converter), "--normalize", str(source_path), str(temporary_path)]
                if auto_orient:
                    command.append("--auto-orient")
                if color_managed:
                    command.append("--color-managed")
                process_env = os.environ.copy()
                process_env["TMPDIR"] = str(self.directory)
                process_env["XDG_CACHE_HOME"] = str(self.directory / "palette-cache")
                try:
                    if process_callback is None:
                        result = subprocess.run(
                            command, cwd=str(ROOT), capture_output=True,
                            text=True, encoding="utf-8", errors="replace",
                            timeout=120, env=process_env,
                        )
                    else:
                        process = subprocess.Popen(
                            command, cwd=str(ROOT), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8",
                            errors="replace", env=process_env,
                        )
                        process_callback(process)
                        try:
                            stdout, stderr = process.communicate(timeout=120)
                        except subprocess.TimeoutExpired:
                            process.terminate()
                            stdout, stderr = process.communicate()
                            return source_path, False
                        class NormalizeResult:
                            pass
                        result = NormalizeResult()
                        result.returncode = process.returncode
                        result.stdout = stdout
                        result.stderr = stderr
                except subprocess.TimeoutExpired:
                    return source_path, False
                if result.returncode:
                    return source_path, False
                if not self._valid_decoded_ppm(temporary_path):
                    return source_path, False
                os.chmod(temporary_path, 0o600)
                os.replace(temporary_path, cache_path)
                return cache_path, True
            finally:
                temporary_path.unlink(missing_ok=True)

    def invalidate_decoded_sources(self, image_id):
        with self.decoded_source_lock:
            for stale_path in self.decoded_source_directory.glob(f"{image_id}-*.ppm"):
                stale_path.unlink(missing_ok=True)

    def source_thumbnail(self, image_id, auto_orient, color_managed):
        mode = f"{'oriented' if auto_orient else 'stored'}-{'managed' if color_managed else 'plain'}"
        source_path = self.directory / f"{image_id}.image"
        source_digest = hashlib.sha256(source_path.read_bytes()).hexdigest()[:16]
        cache_path = self.source_thumbnail_directory / f"{image_id}-{source_digest}-{mode}.png"
        is_ppm = media_type(source_path) == "image/x-portable-pixmap"
        with self.source_thumbnail_lock:
            for stale_path in self.source_thumbnail_directory.glob(f"{image_id}-*.png"):
                if stale_path != cache_path:
                    stale_path.unlink(missing_ok=True)
            try:
                cached = (cache_path.read_bytes()
                          if cache_path.stat().st_size <= SOURCE_THUMBNAIL_MAX_BYTES else b"")
            except FileNotFoundError:
                cached = None
            if cached is not None:
                if self._valid_source_thumbnail(cached):
                    return cached
                cache_path.unlink(missing_ok=True)

            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{image_id}-", suffix=".tmp", dir=self.source_thumbnail_directory,
            )
            os.close(descriptor)
            temporary_path = Path(temporary_name)
            try:
                normalized_path, normalized = self.normalized_source(
                    image_id, auto_orient, color_managed,
                )
                thumbnail_source = normalized_path if normalized else source_path
                command = [str(self.converter), "--thumbnail", str(thumbnail_source),
                           str(temporary_path), str(SOURCE_THUMBNAIL_MAX_EDGE)]
                if not normalized and not is_ppm and auto_orient:
                    command.append("--auto-orient")
                if not normalized and not is_ppm and color_managed:
                    command.append("--color-managed")
                process_env = os.environ.copy()
                process_env["TMPDIR"] = str(self.directory)
                process_env["XDG_CACHE_HOME"] = str(self.directory / "palette-cache")
                try:
                    result = subprocess.run(command, cwd=str(ROOT), capture_output=True,
                                            text=True, encoding="utf-8", errors="replace",
                                            timeout=120, env=process_env)
                except subprocess.TimeoutExpired as exc:
                    kind_name = media_type(source_path).removeprefix("image/").upper()
                    raise ValueError(f"{kind_name} thumbnail generation timed out after 120 seconds.") from exc
                if result.returncode:
                    detail = result.stderr.strip() or result.stdout.strip() or "Image decoder failed."
                    kind_name = media_type(source_path).removeprefix("image/").upper()
                    raise ValueError(f"Unable to decode {kind_name} thumbnail: {detail[-2000:]}")
                if temporary_path.stat().st_size > SOURCE_THUMBNAIL_MAX_BYTES:
                    kind_name = media_type(source_path).removeprefix("image/").upper()
                    raise ValueError(f"{kind_name} thumbnail exceeded the 4 MiB PNG size limit.")
                data = temporary_path.read_bytes()
                if not self._valid_source_thumbnail(data):
                    kind_name = media_type(source_path).removeprefix("image/").upper()
                    raise ValueError(f"{kind_name} decoder did not produce a valid bounded PNG thumbnail.")
                os.chmod(temporary_path, 0o600)
                os.replace(temporary_path, cache_path)
                return data
            finally:
                temporary_path.unlink(missing_ok=True)

    def list_images(self):
        with self.lock:
            return json.loads(json.dumps(list(self.images.values())))


def conversion_worker_count():
    raw = os.environ.get("ASCII_ART_WORKERS", "2")
    try:
        count = int(raw)
    except (TypeError, ValueError):
        return 2
    return max(1, min(count, 8))


class ConversionQueue:
    def __init__(self, session, worker_count=None):
        self.session = session
        self.lock = threading.Lock()
        self.publication_lock = threading.Lock()
        self.jobs = {}
        self.order = []
        self.processes = {}
        self.workers = {}
        self.worker_count = (conversion_worker_count() if worker_count is None
                            else self._validate_worker_count(worker_count))

    @staticmethod
    def _validate_worker_count(worker_count):
        if type(worker_count) is not int or not 1 <= worker_count <= 8:
            raise ValueError("Worker count must be an integer from 1 through 8.")
        return worker_count

    def set_worker_count(self, worker_count):
        worker_count = self._validate_worker_count(worker_count)
        with self.lock:
            if any(self.jobs[job_id]["status"] in ("queued", "running", "cancel_requested")
                   for job_id in self.order):
                raise ValueError("Worker count can only change when no jobs are active.")
            self.worker_count = worker_count
        self._ensure_workers()

    def snapshot(self):
        with self.lock:
            return [dict(job) for job in (self.jobs[job_id] for job_id in self.order)]

    def discard(self, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                raise KeyError("Job not found.")
            if job["status"] != "completed":
                raise ValueError("Only completed jobs can be discarded.")
            destination = job.get("destination") or {}
            output = job.get("output")
            if output and destination.get("mode") != "folder":
                path = Path(output)
                if not path.is_relative_to(self.session.directory):
                    raise ValueError("Refusing to delete a PDF outside the session.")
                if path.exists() or path.is_symlink():
                    if not path.is_file() and not path.is_symlink():
                        raise ValueError("Refusing to delete a non-file output.")
                    path.unlink()
            del self.jobs[job_id]
            self.order.remove(job_id)
            return {"removed": True}

    def remove_image(self, image_id):
        with self.lock:
            if any(job["image_id"] == image_id and
                   job["status"] in ("queued", "running", "cancel_requested")
                   for job in self.jobs.values()):
                raise ValueError("Cannot delete an image with active conversion jobs.")
            return self.session.remove_image(image_id)

    def start(self, policy="ask"):
        if policy not in ("ask", "replace", "rename", "skip"):
            raise ValueError("Choose replace, rename, or skip for filename conflicts.")
        report = self.session.collision_report(policy)
        if policy == "ask" and report["conflicts"]:
            raise ValueError("Resolve filename conflicts before generation.")
        used = set()
        jobs = []
        for image in self.session.list_images():
            for variant in image["variants"]:
                conflict = any(
                    item["image_id"] == image["id"] and item["variant_id"] == variant["id"]
                    for item in report["conflicts"]
                )
                if conflict and policy == "skip":
                    continue
                filename = safe_pdf_filename(variant["filename"])
                destination = variant["destination"] or self.session.batch_destination
                location = destination["folder"] if destination["mode"] == "folder" else "browser"
                location_key = str(location).lower()
                if conflict and policy == "rename":
                    stem = Path(filename).stem
                    suffix = 2
                    while ((location_key, filename.lower()) in used or
                           (destination["mode"] == "folder" and
                            (Path(destination["folder"]) / filename).exists())):
                        filename = safe_pdf_filename(f"{stem}-{suffix}")
                        suffix += 1
                else:
                    filename_key = (location_key, filename.lower())
                    if filename_key in used:
                        if policy == "replace":
                            filename = filename
                        else:
                            stem = Path(filename).stem
                            suffix = 2
                            while (location_key, filename.lower()) in used:
                                filename = safe_pdf_filename(f"{stem}-{suffix}")
                                suffix += 1
                used.add((location_key, filename.lower()))
                job_id = secrets.token_hex(16)
                jobs.append({
                    "id": job_id,
                    "image_id": image["id"],
                    "variant_id": variant["id"],
                    "filename": filename,
                    "destination": copy.deepcopy(destination),
                    "status": "queued",
                    "message": "",
                    "output": None,
                    "replace": policy == "replace",
                    "warnings": [],
                })
        if not jobs:
            raise ValueError("No jobs to generate.")
        with self.lock:
            if any(self.session.get(job["image_id"]) is None for job in jobs):
                raise ValueError("An image was deleted before generation started. Try again.")
            for job in jobs:
                self.jobs[job["id"]] = job
                self.order.append(job["id"])
        self._ensure_workers()
        return [job["id"] for job in jobs]

    def cancel(self, job_id):
        process = None
        with self.publication_lock:
            with self.lock:
                job = self.jobs.get(job_id)
                if job is None:
                    raise KeyError("Job not found.")
                if job["status"] == "queued":
                    job["status"] = "canceled"
                    job["message"] = "Canceled before conversion started."
                elif job["status"] == "running":
                    job["status"] = "cancel_requested"
                    job["message"] = "Cancellation requested."
                    process = self.processes.get(job_id)
                snapshot = dict(job)
        if process is not None:
            try:
                process.terminate()
            except OSError:
                pass
        return snapshot

    def cancel_all(self):
        processes = []
        with self.publication_lock:
            with self.lock:
                job_ids = list(self.order)
                for job_id in job_ids:
                    job = self.jobs[job_id]
                    if job["status"] == "queued":
                        job["status"] = "canceled"
                        job["message"] = "Canceled before conversion started."
                    elif job["status"] == "running":
                        job["status"] = "cancel_requested"
                        job["message"] = "Cancellation requested."
                        process = self.processes.get(job_id)
                        if process is not None:
                            processes.append(process)
        for process in processes:
            try:
                process.terminate()
            except OSError:
                pass
        return self.snapshot()

    def _set_status(self, job_id, status, message="", output=None, warnings=None):
        with self.lock:
            job = self.jobs[job_id]
            job["status"] = status
            job["message"] = message
            if output is not None:
                job["output"] = output
            if warnings is not None:
                job["warnings"] = warnings

    def _ensure_workers(self):
        with self.lock:
            count = self.worker_count
            for slot in range(count):
                worker = self.workers.get(slot)
                if worker is None or not worker.is_alive():
                    worker = threading.Thread(target=self._run_worker, args=(slot,), daemon=True)
                    self.workers[slot] = worker
                    worker.start()

    def _run_worker(self, slot):
        while True:
            with self.lock:
                if slot >= self.worker_count:
                    return
                next_job = None
                for job_id in self.order:
                    job = self.jobs[job_id]
                    if job["status"] == "queued":
                        job["status"] = "running"
                        job["message"] = "Converting..."
                        next_job = job
                        break
                if next_job is None:
                    return
            try:
                self._convert(next_job)
            except Exception as exc:
                with self.lock:
                    canceled = next_job["status"] == "cancel_requested"
                self._set_status(next_job["id"], "canceled" if canceled else "failed",
                                 "Canceled during conversion." if canceled else str(exc)[-8000:])

    def _convert(self, job):
        job_id = job["id"]
        image = self.session.get(job["image_id"])
        if image is None:
            self._set_status(job_id, "failed", "Source image no longer exists.")
            return
        variant = next(
            (item for item in image["variants"] if item["id"] == job["variant_id"]),
            None,
        )
        if variant is None:
            self._set_status(job_id, "failed", "Variant no longer exists.")
            return
        with self.lock:
            if job["status"] == "cancel_requested":
                job["status"] = "canceled"
                job["message"] = "Canceled before conversion started."
                return
        work = Path(tempfile.mkdtemp(prefix="ascii-job-", dir=self.session.directory))
        staged_pdf = work / "result.pdf"
        text_path = work / "result.txt"
        profile_path = work / "result.profile"
        process = None
        terminal_status = "failed"
        terminal_message = ""
        terminal_output = None
        terminal_warnings = None
        terminal_metadata_error = None
        try:
            settings = copy.deepcopy(variant["settings"])
            settings["_effective_orientation"] = variant["page_orientation"]
            def register_normalize_process(normalize_process):
                with self.lock:
                    self.processes[job_id] = normalize_process
                    cancel_requested = job["status"] == "cancel_requested"
                if cancel_requested:
                    try:
                        normalize_process.terminate()
                    except OSError:
                        pass

            input_path, normalized = self.session.normalized_source(
                image["id"],
                settings["auto_orient"] and not settings["use_stored_orientation"],
                settings["color_managed"] and not settings["retry_without_color_profile"],
                process_callback=register_normalize_process,
            )
            with self.lock:
                self.processes.pop(job_id, None)
            with self.lock:
                if job["status"] == "cancel_requested":
                    terminal_status = "canceled"
                    terminal_message = "Canceled during conversion."
                    return
            if normalized:
                settings["auto_orient"] = False
                settings["use_stored_orientation"] = True
                settings["color_managed"] = False
                settings["retry_without_color_profile"] = False
            command = settings_to_pdf_command(
                settings,
                input_path,
                staged_pdf,
                text_path,
                profile_path,
                Path(settings["converter"]),
            )
            process_env = os.environ.copy()
            process_env["TMPDIR"] = str(work)
            process_env["XDG_CACHE_HOME"] = str(self.session.directory / "palette-cache")
            process = subprocess.Popen(
                command,
                cwd=str(ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=process_env,
            )
            with self.lock:
                self.processes[job_id] = process
                cancel_requested = job["status"] == "cancel_requested"
            if cancel_requested:
                try:
                    process.terminate()
                except OSError:
                    pass
            stdout, stderr = process.communicate()
            with self.lock:
                if job["status"] == "cancel_requested":
                    process_status = "cancel_requested"
                else:
                    process_status = None
            if process_status:
                terminal_status = "canceled"
                terminal_message = "Canceled during conversion."
                return
            if process.returncode != 0:
                detail = stderr.strip() or stdout.strip() or f"Converter exited with status {process.returncode}."
                terminal_metadata_error = metadata_error_kind(detail)
                terminal_status = "failed"
                terminal_message = detail[-8000:]
                terminal_warnings = [terminal_message] if terminal_metadata_error else None
                return
            if not staged_pdf.is_file() or staged_pdf.stat().st_size == 0:
                terminal_status = "failed"
                terminal_message = "Converter finished without producing a PDF."
                return

            destination = job["destination"]
            with self.publication_lock:
                with self.lock:
                    canceled_before_publish = job["status"] == "cancel_requested"
                if canceled_before_publish:
                    terminal_status = "canceled"
                    terminal_message = "Canceled before PDF publication."
                    return
                if destination["mode"] == "folder":
                    folder = self.session.validate_folder(destination["folder"])
                    target = folder / job["filename"]
                    if target.is_symlink():
                        raise ValueError("Refusing to publish over a symbolic link.")
                    publication_descriptor, publication_name = tempfile.mkstemp(
                        prefix=".ascii-publish-", suffix=".pdf", dir=folder,
                    )
                    os.close(publication_descriptor)
                    publication_temp = Path(publication_name)
                    try:
                        with publication_temp.open("wb") as published, staged_pdf.open("rb") as staged:
                            shutil.copyfileobj(staged, published)
                        os.chmod(publication_temp, 0o600)
                        if job["replace"]:
                            os.replace(publication_temp, target)
                        else:
                            try:
                                os.link(publication_temp, target, follow_symlinks=False)
                            except FileExistsError as exc:
                                raise ValueError(
                                    f"{job['filename']} appeared after the conflict check. "
                                    "Generation stopped; resolve the collision before retrying."
                                ) from exc
                    finally:
                        publication_temp.unlink(missing_ok=True)
                    result_path = str(target)
                else:
                    finals = self.session.directory / "final"
                    finals.mkdir(mode=0o700, exist_ok=True)
                    final = finals / f"{job_id}.pdf"
                    os.replace(staged_pdf, final)
                    result_path = str(final)
                warnings = [line for line in stderr.splitlines() if line.strip()]
                with self.lock:
                    job["status"] = "completed"
                    job["message"] = "PDF generated successfully."
                    job["output"] = result_path
                    job["warnings"] = warnings
            with self.lock:
                cancellation_arrived = job["status"] == "cancel_requested"
            success_message = (
                "PDF published successfully after cancellation arrived during publication."
                if cancellation_arrived else "PDF generated successfully."
            )
            terminal_status = "completed"
            terminal_message = success_message
            terminal_output = result_path
            terminal_warnings = warnings
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            with self.lock:
                canceled = job["status"] == "cancel_requested"
            terminal_status = "canceled" if canceled else "failed"
            terminal_message = "Canceled during conversion." if canceled else str(exc)
        finally:
            text_path.unlink(missing_ok=True)
            profile_path.unlink(missing_ok=True)
            shutil.rmtree(work, ignore_errors=True)
            with self.lock:
                self.processes.pop(job_id, None)
                if terminal_metadata_error:
                    job["metadata_error"] = terminal_metadata_error
            self._set_status(job_id, terminal_status, terminal_message,
                             output=terminal_output, warnings=terminal_warnings)


PREVIEW_RENDER_VERSION = "ascii-direct-preview-v3"
PREVIEW_MAX_EDGE = 480
PREVIEW_MAX_CELLS = 180_000
PREVIEW_OVERSAMPLE = 8


class PreviewQueue:
    def __init__(self, session):
        self.session = session
        self.directory = session.directory / "previews"
        self.directory.mkdir(mode=0o700, exist_ok=True)
        self.lock = threading.Lock()
        self.pending = {}
        self.worker = None
        self.process = None
        self.stop_requested = False

    def _png_is_valid(self, path):
        try:
            with path.open("rb") as source:
                header = source.read(24)
            if len(header) != 24 or header[:8] != b"\x89PNG\r\n\x1a\n" or header[12:16] != b"IHDR":
                return False
            width, height = struct.unpack(">II", header[16:24])
            return 0 < width <= PREVIEW_MAX_EDGE and 0 < height <= PREVIEW_MAX_EDGE
        except (OSError, struct.error):
            return False

    def cache_path(self, key):
        return self.directory / f"{key}.png"

    def key_for(self, image_id, variant_id):
        image = self.session.get(image_id)
        if image is None:
            raise KeyError("Image not found.")
        variant = next((item for item in image["variants"] if item["id"] == variant_id), None)
        if variant is None:
            raise KeyError("Variant not found.")
        source = self.session.directory / f"{image_id}.image"
        digest = hashlib.sha256()
        with source.open("rb") as source_file:
            for chunk in iter(lambda: source_file.read(1024 * 1024), b""):
                digest.update(chunk)
        payload = {
            "source_sha256": digest.hexdigest(),
            "settings": variant["settings"],
            "effective_orientation": variant["page_orientation"],
            "render_version": PREVIEW_RENDER_VERSION,
        }
        key = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        return image, variant, key

    def status(self, image_id, variant_id):
        image, variant, key = self.key_for(image_id, variant_id)
        path = self.cache_path(key)
        if path.is_file() and self._png_is_valid(path):
            return {"key": key, "status": "ready", "request_id": None, "error": ""}
        with self.lock:
            pending = self.pending.get(key)
        if pending is not None:
            return {"key": key, "status": pending["status"],
                    "request_id": pending["request_id"], "error": pending["error"],
                    "metadata_error": pending.get("metadata_error")}
        return {"key": key, "status": "empty", "request_id": None, "error": ""}

    def request(self, image_id, variant_id):
        image, variant, key = self.key_for(image_id, variant_id)
        path = self.cache_path(key)
        if path.is_file() and self._png_is_valid(path):
            return {"key": key, "status": "ready", "request_id": None, "error": ""}
        with self.lock:
            pending = self.pending.get(key)
            if pending is not None:
                if pending["status"] == "failed":
                    del self.pending[key]
                else:
                    return {"key": key, "status": pending["status"],
                            "request_id": pending["request_id"], "error": pending["error"],
                            "metadata_error": pending.get("metadata_error")}
            request_id = secrets.token_hex(16)
            self.pending[key] = {"request_id": request_id, "status": "pending",
                                 "error": "", "metadata_error": None,
                                 "image_id": image_id, "variant_id": variant_id,
                                 "settings": copy.deepcopy(variant["settings"]),
                                 "effective_orientation": variant["page_orientation"]}
            if self.worker is None or not self.worker.is_alive():
                self.worker = threading.Thread(target=self._run, daemon=True)
                self.worker.start()
        return {"key": key, "status": "pending", "request_id": request_id, "error": ""}

    def _set_result(self, key, status, error="", metadata_error=None):
        with self.lock:
            pending = self.pending.get(key)
            if pending is not None:
                pending["status"] = status
                pending["error"] = preview_error_message(error) if status == "failed" and error else ""
                pending["metadata_error"] = metadata_error

    def _run(self):
        while True:
            next_key = None
            with self.lock:
                if self.stop_requested:
                    return
                for key, pending in self.pending.items():
                    if pending["status"] == "pending":
                        next_key = key
                        break
                if next_key is None:
                    if self.worker is threading.current_thread():
                        self.worker = None
                    return
            self._convert(next_key)

    def _convert(self, key):
        with self.lock:
            pending = self.pending.get(key)
            if pending is None:
                return
            pending["status"] = "running"
            image_id = pending["image_id"]
            variant_id = pending["variant_id"]
            settings = copy.deepcopy(pending["settings"])
            settings["_effective_orientation"] = pending["effective_orientation"]
        work = Path(tempfile.mkdtemp(prefix="ascii-preview-", dir=self.session.directory))
        text_path = work / "preview.txt"
        color_path = work / "preview-colors.ppm"
        profile_path = work / "preview.profile"
        report_path = work / "preview-report.txt"
        thumbnail_path = None
        success_status = "failed"
        result_error = ""
        metadata_error = None
        process_env = os.environ.copy()
        process_env["TMPDIR"] = str(work)
        process_env["XDG_CACHE_HOME"] = str(self.session.directory / "palette-cache")

        def run_process(command, purpose):
            try:
                process = subprocess.Popen(
                    command, cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, encoding="utf-8", errors="replace", env=process_env,
                )
            except OSError as exc:
                raise ValueError(f"Unable to run preview converter: {exc}") from exc
            with self.lock:
                self.process = process
            try:
                stdout, stderr = process.communicate()
            finally:
                with self.lock:
                    if self.process is process:
                        self.process = None
            if process.returncode:
                detail = stderr.strip() or stdout.strip() or f"Process exited with status {process.returncode}."
                error = ValueError(f"Unable to {purpose}: {detail[-8000:]}")
                error.metadata_error = metadata_error_kind(detail)
                raise error

        try:
            try:
                from PIL import Image, ImageDraw, ImageFont
            except ImportError as exc:
                raise ValueError("Pillow is required to render the preview.") from exc
            from measure_palette import font_leading

            descriptor, thumbnail_name = tempfile.mkstemp(
                prefix=f".{key}-", suffix=".png", dir=self.directory,
            )
            os.close(descriptor)
            thumbnail_path = Path(thumbnail_name)
            input_path, normalized = self.session.normalized_source(
                image_id,
                settings["auto_orient"] and not settings["use_stored_orientation"],
                settings["color_managed"] and not settings["retry_without_color_profile"],
            )
            if normalized:
                settings["auto_orient"] = False
                settings["use_stored_orientation"] = True
                settings["color_managed"] = False
                settings["retry_without_color_profile"] = False
            converter = Path(settings["converter"])
            auto_orient = settings["auto_orient"] and not settings["use_stored_orientation"]
            color_managed = settings["color_managed"] and not settings["retry_without_color_profile"]
            source_width, source_height = image_dimensions(
                converter, input_path, auto_orient=auto_orient, color_managed=color_managed,
            )
            _, font = load_pdf_backend(settings["font_path"])
            leading, metrics_source = font_leading(settings["font_path"], settings["leading_em"])
            advance = font.face.charWidths[ord("M")] / 1000
            page = effective_page_size(settings, settings["_effective_orientation"])
            page_points = tuple(value * 72 for value in page)
            margin_points = settings["margin"] * 72

            if settings["detail_mode"] == "font":
                target_size = settings["font_size"]
                low, high = 1, max(source_width, source_height)
                while low < high:
                    candidate = (low + high) // 2
                    columns, rows = converter_grid_dimensions(
                        converter, source_width, source_height, candidate, advance, leading,
                    )
                    fit = grid_fit_size_dimensions(
                        columns, rows, font, page_points, margin_points, leading,
                    )
                    if fit >= target_size:
                        high = candidate
                    else:
                        low = candidate + 1
                block_size = low
            else:
                block_size = settings["block_size"] if settings["detail_mode"] == "block" else 1

            columns, rows = converter_grid_dimensions(
                converter, source_width, source_height, block_size, advance, leading,
            )
            while columns * rows > PREVIEW_MAX_CELLS:
                block_size *= 2
                columns, rows = converter_grid_dimensions(
                    converter, source_width, source_height, block_size, advance, leading,
                )
            fitted_size = grid_fit_size_dimensions(
                columns, rows, font, page_points, margin_points, leading,
            )
            if settings["detail_mode"] == "font":
                if fitted_size + 1e-8 < settings["font_size"]:
                    raise ValueError("page is too small to fit the preview at the target font size")
                render_size = min(settings["font_size"], fitted_size)
            else:
                render_size = fitted_size
            if not 0 < render_size <= 1000:
                raise ValueError("image grid cannot fit inside the selected page and margins")

            profile_cache = palette_cache_path(
                Path(settings["font_path"]), render_size, settings["dpi"], leading,
                metrics_source, cache_home=self.session.directory / "palette-cache",
            )
            profile = restore_cached_palette(
                profile_cache, profile_path, font, Path(settings["font_path"]),
                render_size, settings["dpi"], advance, leading, metrics_source,
            )
            if profile is None:
                measure_command = [
                    sys.executable, str(ROOT / "measure_palette.py"),
                    "--font", settings["font_path"], "--font-size", f"{render_size:.17g}",
                    "--dpi", str(settings["dpi"]), "--profile", str(profile_path),
                    "--report", str(report_path),
                ]
                if settings["leading_em"] is not None:
                    measure_command.extend(("--leading-em", f"{settings['leading_em']:.17g}"))
                run_process(measure_command, "measure the preview palette")
                profile = validate_palette_font(font, Path(settings["font_path"]), profile_path)
                if not palette_profile_matches(
                    profile, render_size, settings["dpi"], advance, leading, metrics_source,
                ):
                    raise ValueError("preview palette metrics differ from the selected font")
                if settings["palette_cache"]:
                    store_cached_palette(profile_path, profile_cache)

            conversion = ConversionRequest(
                converter=converter, input_path=input_path, text_output=text_path,
                contrast=settings["contrast"], block_size=block_size,
                charset=None if settings["charset"] == "custom" else settings["charset"],
                characters=settings["characters"] if settings["charset"] == "custom" else None,
                palette=profile_path, tone_map=settings["tone_map"], invert=settings["invert"],
                color_output=color_path if settings["color_aware"] else None,
                auto_orient=auto_orient, color_managed=color_managed,
            )
            run_process(conversion.command(), "convert the preview grid")
            converted = read_conversion_result(conversion)
            if len(converted.rows[0]) != columns or len(converted.rows) != rows:
                raise ValueError("Preview converter returned unexpected grid dimensions.")

            scale = min(1.0, PREVIEW_MAX_EDGE / max(page_points))
            png_width = max(1, round(page_points[0] * scale))
            png_height = max(1, round(page_points[1] * scale))
            if max(png_width, png_height) > PREVIEW_MAX_EDGE:
                raise ValueError("Rendered preview exceeded the PNG size limit.")
            scale *= PREVIEW_OVERSAMPLE
            image = Image.new("RGB", (png_width * PREVIEW_OVERSAMPLE,
                                      png_height * PREVIEW_OVERSAMPLE), "white")
            draw = ImageDraw.Draw(image)
            font_size_pixels = max(1, round(render_size * scale))
            preview_font = ImageFont.truetype(settings["font_path"], font_size_pixels)
            x_min, y_min, x_max, y_max = (value / 1000 for value in font.face.bbox)
            left = max(0, -x_min)
            width_units = columns * advance + left + max(0, x_max - advance)
            height_units = (rows - 1) * leading + y_max - y_min
            x_origin = (page_points[0] - width_units * render_size) / 2 + left * render_size
            baseline = (page_points[1] + height_units * render_size) / 2 - y_max * render_size
            for row_index, row in enumerate(converted.rows):
                x = x_origin * scale
                y = (page_points[1] - baseline + row_index * leading * render_size) * scale
                if converted.colors is None:
                    draw.text((x, y), row, font=preview_font, fill=(0, 0, 0), anchor="ls")
                    continue
                start = 0
                while start < len(row):
                    offset = (row_index * len(row) + start) * 6
                    color_data = converted.colors[offset:offset + 6]
                    end = start + 1
                    while end < len(row):
                        next_offset = (row_index * len(row) + end) * 6
                        if converted.colors[next_offset:next_offset + 6] != color_data:
                            break
                        end += 1
                    color = tuple(
                        round(int.from_bytes(color_data[index:index + 2], "big") * 255 / 65535)
                        for index in (0, 2, 4)
                    )
                    draw.text(
                        (x + start * advance * render_size * scale, y),
                        row[start:end], font=preview_font, fill=color, anchor="ls",
                    )
                    start = end
            image = image.resize((png_width, png_height), Image.Resampling.LANCZOS)
            image.save(thumbnail_path, format="PNG")
            if not self._png_is_valid(thumbnail_path):
                raise ValueError("Preview renderer did not produce a valid bounded PNG.")
            success_status = "ready"
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            result_error = str(exc)
            metadata_error = getattr(exc, "metadata_error", None)
        finally:
            text_path.unlink(missing_ok=True)
            profile_path.unlink(missing_ok=True)
            shutil.rmtree(work, ignore_errors=True)
            if thumbnail_path is not None:
                if success_status == "ready":
                    try:
                        os.chmod(thumbnail_path, 0o600)
                        os.replace(thumbnail_path, self.cache_path(key))
                    except OSError as exc:
                        success_status = "failed"
                        result_error = f"Unable to publish preview: {exc}"
                thumbnail_path.unlink(missing_ok=True)
            self._set_result(key, success_status, result_error,
                             metadata_error if success_status == "failed" else None)

    def shutdown(self):
        with self.lock:
            self.stop_requested = True
            process = self.process
            for pending in self.pending.values():
                if pending["status"] in ("pending", "running"):
                    pending["status"] = "failed"
                    pending["error"] = "Preview generation canceled during session shutdown."
        if process is not None:
            try:
                process.terminate()
            except OSError:
                pass


class AppServer(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, session):
        super().__init__(("127.0.0.1", 0), Handler)
        self.session = session
        self.queue = ConversionQueue(session)
        self.preview_queue = PreviewQueue(session)
        self.token = secrets.token_urlsafe(32)
        self.origin = f"http://127.0.0.1:{self.server_port}"

    def server_close(self):
        self.preview_queue.shutdown()
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def log_message(self, format, *args):
        pass

    def respond(self, status, body, content_type="application/json; charset=utf-8", extra_headers=None):
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self'; style-src 'self'; "
                         "img-src 'self' blob:; connect-src 'self'; "
                         "frame-src blob:; "
                         "base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def json_response(self, status, data):
        self.respond(status, json.dumps(data).encode("utf-8"))

    def allowed_host(self):
        return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

    def authorized(self):
        origin = self.headers.get("Origin")
        token = self.headers.get("X-Session-Token", "")
        return (self.allowed_host() and (origin is None or origin == self.server.origin)
                and secrets.compare_digest(token.encode("utf-8"), self.server.token.encode("ascii")))

    def do_GET(self):
        if not self.allowed_host():
            self.json_response(403, {"error": "Invalid host."})
            return
        static = {"/": ("index.html", "text/html; charset=utf-8"),
                  "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                  "/style.css": ("style.css", "text/css; charset=utf-8")}
        if self.path in static:
            filename, kind = static[self.path]
            try:
                self.respond(200, (WEB / filename).read_bytes(), kind)
            except OSError as exc:
                self.json_response(500, {"error": f"Unable to read application files: {exc}"})
            return
        if self.path == "/api/images":
            if not self.authorized():
                self.json_response(403, {"error": "Unauthorized request."})
                return
            self.json_response(200, self.server.session.list_images())
            return
        if self.path == "/api/fonts":
            if not self.authorized():
                self.json_response(403, {"error": "Unauthorized request."})
                return
            self.json_response(200, self.server.session.list_fonts())
            return
        if self.path == "/api/destination":
            if not self.authorized():
                self.json_response(403, {"error": "Unauthorized request."})
                return
            self.json_response(200, self.server.session.batch_destination_info())
            return
        match = re.fullmatch(
            r"/api/images/([0-9a-f]{32})/variants/([0-9a-f]{32})/detail-equivalents",
            self.path,
        )
        if match:
            if not self.authorized():
                self.json_response(403, {"error": "Unauthorized request."})
                return
            image_id, variant_id = match.groups()
            image = self.server.session.get(image_id)
            variant = next(
                (item for item in image["variants"] if item["id"] == variant_id), None,
            ) if image else None
            if variant is None:
                self.json_response(404, {"error": "Image or variant not found."})
                return
            settings = copy.deepcopy(variant["settings"])
            settings["_effective_orientation"] = variant["page_orientation"]
            try:
                values = detail_equivalents(
                    settings, self.server.session.directory / f"{image_id}.image",
                    Path(settings["converter"]),
                )
                self.json_response(200, values)
            except (OSError, ValueError) as exc:
                self.json_response(400, {"error": str(exc)})
            return
        match = re.fullmatch(
            r"/api/images/([0-9a-f]{32})/variants/([0-9a-f]{32})/preview/status",
            self.path,
        )
        if match:
            if not self.authorized():
                self.json_response(403, {"error": "Unauthorized request."})
                return
            try:
                self.json_response(200, self.server.preview_queue.status(*match.groups()))
            except KeyError as exc:
                self.json_response(404, {"error": str(exc)})
            except OSError as exc:
                self.json_response(500, {"error": f"Unable to inspect preview: {exc}"})
            return
        match = re.fullmatch(
            r"/api/images/([0-9a-f]{32})/variants/([0-9a-f]{32})/preview/([0-9a-f]{64})\.png",
            self.path,
        )
        if match:
            if not self.authorized():
                self.json_response(403, {"error": "Unauthorized request."})
                return
            image_id, variant_id, key = match.groups()
            try:
                _image, _variant, current_key = self.server.preview_queue.key_for(image_id, variant_id)
                if key != current_key:
                    self.json_response(409, {"error": "Preview is stale for the current saved settings."})
                    return
                path = self.server.preview_queue.cache_path(key)
                if not path.is_file() or not self.server.preview_queue._png_is_valid(path):
                    self.json_response(404, {"error": "Preview PNG is not available."})
                    return
                body = path.read_bytes()
                self.respond(200, body, "image/png")
            except KeyError as exc:
                self.json_response(404, {"error": str(exc)})
            except OSError as exc:
                self.json_response(500, {"error": f"Unable to read preview: {exc}"})
            return
        if self.path == "/api/collisions":
            if not self.authorized():
                self.json_response(403, {"error": "Unauthorized request."})
                return
            policy = unquote(self.path.partition("?")[2].partition("=")[2]) if False else "ask"
            self.json_response(200, self.server.session.collision_report(policy))
            return
        if self.path == "/api/jobs":
            if not self.authorized():
                self.json_response(403, {"error": "Unauthorized request."})
                return
            self.json_response(200, self.server.queue.snapshot())
            return
        match = re.fullmatch(r"/api/jobs/([0-9a-f]{32})/(download|preview)", self.path)
        if match:
            if not self.authorized():
                self.json_response(403, {"error": "Unauthorized request."})
                return
            job_id, action = match.groups()
            job = self.server.queue.jobs.get(job_id)
            if job is None or job["status"] != "completed" or not job["output"]:
                self.json_response(404, {"error": "Completed PDF not available."})
                return
            path = Path(job["output"])
            if not path.is_file() or not path.is_relative_to(self.server.session.directory):
                self.json_response(404, {"error": "PDF is not available for browser delivery."})
                return
            try:
                if action == "download":
                    headers = {"Content-Disposition": f'attachment; filename="{job["filename"]}"'}
                    body = path.read_bytes()
                    self.respond(200, body, "application/pdf",
                                 {"Content-Disposition": f'attachment; filename="{job["filename"]}"'})
                else:
                    body = path.read_bytes()
                    self.respond(200, body, "application/pdf")
            except OSError as exc:
                self.json_response(500, {"error": f"Unable to read completed PDF: {exc}"})
            return
        if self.path == "/api/jobs.zip":
            if not self.authorized():
                self.json_response(403, {"error": "Unauthorized request."})
                return
            completed = [
                job for job in self.server.queue.snapshot()
                if job["status"] == "completed" and job["output"]
                and (job.get("destination") or {}).get("mode") != "folder"
                and Path(job["output"]).is_relative_to(self.server.session.directory)
                and Path(job["output"]).is_file()
            ]
            if not completed:
                self.json_response(404, {"error": "No completed browser PDFs are available."})
                return
            try:
                from io import BytesIO
                archive = BytesIO()
                used = set()
                with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as output:
                    for job in completed:
                        path = Path(job["output"])
                        if not path.is_file() or not path.is_relative_to(self.server.session.directory):
                            continue
                        filename = job["filename"]
                        key = filename.lower()
                        if key in used:
                            stem = Path(filename).stem
                            suffix = 2
                            while filename.lower() in used:
                                filename = safe_pdf_filename(f"{stem}-{suffix}")
                                suffix += 1
                        used.add(filename.lower())
                        output.write(path, filename)
                body = archive.getvalue()
                self.close_connection = True
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", 'attachment; filename="ascii-art-pdfs.zip"')
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            except OSError as exc:
                self.json_response(500, {"error": f"Unable to create ZIP: {exc}"})
            return
        source_path, query_marker, source_query = self.path.partition("?")
        has_source_query = bool(query_marker)
        match = re.fullmatch(r"/api/images/([0-9a-f]{32})/source", source_path)
        if match:
            if has_source_query and not self.authorized():
                self.json_response(404, {"error": "Not found."})
                return
            if not self.authorized():
                self.json_response(403, {"error": "Unauthorized request."})
                return
            image = self.server.session.get(match.group(1))
            if image is None:
                self.json_response(404, {"error": "Image not found."})
                return
            try:
                settings = image["variant"]["settings"]
                kind = image["media_type"]
                auto_orient = bool(kind != "image/x-portable-pixmap" and
                                   settings.get("auto_orient") and
                                   not settings.get("use_stored_orientation"))
                color_managed = bool(settings.get("color_managed") and
                                     not settings.get("retry_without_color_profile"))
                if kind == "image/x-portable-pixmap" and has_source_query:
                    self.json_response(404, {"error": "Not found."})
                    return
                if has_source_query:
                    query = parse_qs(source_query, keep_blank_values=True, strict_parsing=True)
                    if set(query) - {"auto_orient", "color_managed"}:
                        raise ValueError("Invalid thumbnail options.")
                    if len(query.get("auto_orient", [])) > 1 or len(query.get("color_managed", [])) > 1:
                        raise ValueError("Invalid thumbnail options.")
                    if "auto_orient" in query:
                        value = query["auto_orient"][0]
                        if value not in ("0", "1"):
                            raise ValueError("Invalid thumbnail orientation option.")
                        auto_orient = value == "1"
                    if "color_managed" in query:
                        value = query["color_managed"][0]
                        if value not in ("0", "1"):
                            raise ValueError("Invalid thumbnail color option.")
                        color_managed = value == "1" and kind != "image/x-portable-pixmap"
                data = self.server.session.source_thumbnail(
                    image["id"], auto_orient, kind != "image/x-portable-pixmap" and color_managed,
                )
                self.respond(200, data, "image/png")
            except ValueError as exc:
                self.json_response(400, {"error": str(exc)})
            except OSError as exc:
                self.json_response(500, {"error": f"Unable to read image: {exc}"})
            return
        self.json_response(404, {"error": "Not found."})

    def do_DELETE(self):
        if not self.authorized():
            self.close_connection = True
            self.json_response(403, {"error": "Unauthorized request."})
            return
        match = re.fullmatch(r"/api/jobs/([0-9a-f]{32})", self.path)
        if match:
            try:
                self.json_response(200, self.server.queue.discard(match.group(1)))
            except KeyError as exc:
                self.json_response(404, {"error": str(exc)})
            except ValueError as exc:
                self.json_response(409, {"error": str(exc)})
            except OSError as exc:
                self.json_response(500, {"error": f"Unable to discard completed PDF: {exc}"})
            return
        match = re.fullmatch(r"/api/images/([0-9a-f]{32})", self.path)
        if match:
            try:
                self.json_response(200, self.server.queue.remove_image(match.group(1)))
            except KeyError as exc:
                self.json_response(404, {"error": str(exc)})
            except ValueError as exc:
                self.json_response(409, {"error": str(exc)})
            except OSError as exc:
                self.json_response(500, {"error": f"Unable to delete image: {exc}"})
            return
        match = re.fullmatch(
            r"/api/images/([0-9a-f]{32})/variants/([0-9a-f]{32})",
            self.path,
        )
        if match:
            try:
                result = self.server.session.remove_variant(*match.groups())
                self.json_response(200, result)
            except KeyError as exc:
                self.json_response(404, {"error": str(exc)})
            except ValueError as exc:
                self.json_response(400, {"error": str(exc)})
            return
        self.json_response(404, {"error": "Not found."})

    def do_POST(self):
        if not self.authorized() or self.headers.get("Origin") != self.server.origin:
            self.close_connection = True
            self.json_response(403, {"error": "Unauthorized request."})
            return
        try:
            if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1:
                raise ValueError
            length = int(self.headers.get("Content-Length", ""))
            if length < 0:
                raise ValueError
        except ValueError:
            self.close_connection = True
            self.json_response(400, {"error": "A valid content length is required."})
            return
        limit = MAX_UPLOAD if self.path == "/api/images" else MAX_FONT if self.path == "/api/fonts" else 16384
        if length > limit:
            self.close_connection = True
            self.json_response(413, {"error": f"Request exceeds the {limit} byte limit."})
            return
        try:
            if self.path in ("/api/images", "/api/fonts"):
                name = unquote(self.headers.get("X-File-Name", ""), errors="strict")
                if not name or len(name) > 255 or any(ord(char) < 32 or ord(char) == 127 for char in name):
                    raise ValueError("Invalid filename.")
                if self.path == "/api/fonts" and not name.lower().endswith(".ttf"):
                    raise ValueError("Choose a TrueType .ttf font.")
                with tempfile.TemporaryFile(dir=self.server.session.directory) as upload:
                    remaining = length
                    while remaining:
                        chunk = self.rfile.read(min(remaining, 1024 * 1024))
                        if not chunk:
                            raise ValueError("Upload ended unexpectedly.")
                        upload.write(chunk)
                        remaining -= len(chunk)
                    upload.seek(0)
                    result = (self.server.session.add(upload, name) if self.path == "/api/images"
                              else self.server.session.add_font(upload, name))
                self.json_response(201, result)
                return
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Request ended unexpectedly.")
            match = re.fullmatch(r"/api/images/([0-9a-f]{32})/variants", self.path)
            if match:
                data = json.loads(body) if body else {}
                if not isinstance(data, dict):
                    raise ValueError("Invalid variant data.")
                self.json_response(201, self.server.session.add_variant(
                    match.group(1),
                    name=data.get("name"),
                    filename=data.get("filename"),
                    source_variant_id=data.get("source_variant_id"),
                ))
                return
            match = re.fullmatch(
                r"/api/images/([0-9a-f]{32})/variants/([0-9a-f]{32})",
                self.path,
            )
            if match:
                image_id, variant_id = match.groups()
                data = json.loads(body) if body else {}
                if not isinstance(data, dict):
                    raise ValueError("Invalid variant data.")
                if data.get("action") == "select":
                    self.json_response(200, self.server.session.select_variant(image_id, variant_id))
                elif data.get("action") == "duplicate":
                    self.json_response(201, self.server.session.duplicate_variant(
                        image_id, variant_id, data.get("name")
                    ))
                elif data.get("action") == "rename":
                    self.json_response(200, self.server.session.rename_variant(
                        image_id, variant_id, data.get("name"), data.get("filename")
                    ))
                else:
                    raise ValueError("Invalid variant action.")
                return
            match = re.fullmatch(
                r"/api/images/([0-9a-f]{32})/variants/([0-9a-f]{32})/preview",
                self.path,
            )
            if match:
                image_id, variant_id = match.groups()
                try:
                    self.json_response(202, self.server.preview_queue.request(image_id, variant_id))
                except KeyError as exc:
                    self.json_response(404, {"error": str(exc)})
                except OSError as exc:
                    self.json_response(500, {"error": f"Unable to inspect preview: {exc}"})
                return
            match = re.fullmatch(
                r"/api/images/([0-9a-f]{32})/variants/([0-9a-f]{32})/settings",
                self.path,
            )
            if match:
                image_id, variant_id = match.groups()
                self.json_response(200, self.server.session.update_variant_settings(
                    image_id, variant_id, json.loads(body)
                ))
                return
            match = re.fullmatch(
                r"/api/images/([0-9a-f]{32})/variants/([0-9a-f]{32})/destination",
                self.path,
            )
            if match:
                image_id, variant_id = match.groups()
                self.json_response(200, self.server.session.set_variant_destination(
                    image_id, variant_id, json.loads(body)
                ))
                return
            if self.path == "/api/apply-settings":
                data = json.loads(body)
                if not isinstance(data, dict) or "settings" not in data:
                    raise ValueError("Invalid apply-settings request.")
                self.json_response(200, self.server.session.apply_settings_to_all(data["settings"]))
                return
            if self.path == "/api/destination":
                data = json.loads(body)
                if not isinstance(data, dict):
                    raise ValueError("Invalid destination request.")
                self.json_response(200, self.server.session.set_batch_destination(
                    data.get("mode"), data.get("folder")
                ))
                return
            if self.path == "/api/jobs/start":
                data = json.loads(body) if body else {}
                if not isinstance(data, dict):
                    raise ValueError("Invalid generation request.")
                policy = data.get("collision_policy", "ask")
                if policy == "ask":
                    report = self.server.session.collision_report()
                    if report["conflicts"]:
                        raise ValueError("Resolve filename conflicts before generation.")
                job_ids = self.server.queue.start(policy)
                self.json_response(202, {"job_ids": job_ids})
                return
            match = re.fullmatch(r"/api/jobs/([0-9a-f]{32})/cancel", self.path)
            if match:
                self.json_response(200, self.server.queue.cancel(match.group(1)))
                return
            if self.path == "/api/jobs/cancel-all":
                self.json_response(200, self.server.queue.cancel_all())
                return
            if self.path == "/api/folders/choose":
                folder = None
                data = json.loads(body) if body else {}
                if isinstance(data, dict):
                    folder = data.get("folder")
                if folder:
                    chosen = folder
                elif sys.platform == "darwin":
                    result = subprocess.run([
                        "osascript", "-e",
                        'POSIX path of (choose folder with prompt "Choose PDF destination")',
                    ], capture_output=True, text=True, timeout=30)
                    if result.returncode:
                        self.json_response(200, {"canceled": True})
                        return
                    chosen = result.stdout.strip()
                elif shutil.which("zenity"):
                    result = subprocess.run([
                        "zenity", "--file-selection", "--directory",
                        "--title=Choose PDF destination",
                    ], capture_output=True, text=True, timeout=30)
                    if result.returncode:
                        self.json_response(200, {"canceled": True})
                        return
                    chosen = result.stdout.strip()
                else:
                    raise ValueError(
                        "No native folder chooser is available on this system."
                    )
                self.json_response(200, {"folder": str(self.server.session.validate_folder(chosen))})
                return
            match = re.fullmatch(r"/api/images/([0-9a-f]{32})/orientation", self.path)
            if match:
                data = json.loads(body)
                if not isinstance(data, dict) or set(data) != {"auto_orient", "orientation_mode"}:
                    raise ValueError("Invalid orientation settings.")
                self.json_response(200, self.server.session.update(match.group(1), **data))
                return
            match = re.fullmatch(r"/api/images/([0-9a-f]{32})/settings", self.path)
            if match:
                self.json_response(200, self.server.session.update_settings(match.group(1), json.loads(body)))
                return
            if self.path == "/api/shutdown":
                self.json_response(200, {"message": "Closing session."})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            self.json_response(404, {"error": "Not found."})
        except KeyError as exc:
            self.close_connection = True
            self.json_response(404, {"error": str(exc)})
        except (ValueError, UnicodeError) as exc:
            self.close_connection = True
            self.json_response(400, {"error": str(exc)})
        except (OSError, subprocess.SubprocessError) as exc:
            self.close_connection = True
            self.json_response(500, {"error": f"Local operation failed: {exc}"})


def detect_converter(explicit=None):
    candidates = []
    override = explicit or os.environ.get("ASCII_ART_CONVERTER")
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate.resolve()
        return None
    candidates.extend((ROOT / "ppm-ascii", Path("ppm-ascii")))
    found = set()
    for candidate in candidates:
        path = candidate if candidate.is_absolute() else Path(shutil.which(str(candidate)) or candidate)
        resolved = str(path.resolve())
        if resolved in found:
            continue
        found.add(resolved)
        if path.is_file() and os.access(path, os.X_OK):
            return path.resolve()
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-browser", action="store_true", help="print the URL without opening a browser")
    parser.add_argument("--converter", help="override the ppm-ascii executable")
    args = parser.parse_args()
    converter = detect_converter(args.converter)
    if converter is None:
        print("The ppm-ascii converter could not be detected or is not executable.", file=sys.stderr)
        print("Build it, set ASCII_ART_CONVERTER=/path/to/ppm-ascii, or run with --converter /path/to/ppm-ascii.", file=sys.stderr)
        return 1
    directory = None
    server = None
    status = 0
    try:
        directory = SessionDirectory()
        server = AppServer(ImageSession(directory.path, converter))
        url = f"{server.origin}/#{server.token}"
        print(f"Open {url}\nUse Close session in the app, or press Ctrl-C to stop.", flush=True)
        if not args.no_browser and not webbrowser.open(url):
            print("Unable to open a browser automatically; open the URL above.", file=sys.stderr)
        def terminate(_signal, _frame):
            threading.Thread(target=server.shutdown, daemon=True).start()
        signal.signal(signal.SIGTERM, terminate)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError) as exc:
        print(f"Local app error: {exc}", file=sys.stderr)
        status = 1
    finally:
        if server is not None:
            server.server_close()
        if directory is not None:
            try:
                directory.close()
            except OSError as exc:
                print(f"Unable to clean session files: {exc}", file=sys.stderr)
                status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
