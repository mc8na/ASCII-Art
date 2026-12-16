"""Reusable request and result types for the ppm-ascii converter."""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ConversionRequest:
    converter: Path
    input_path: Path
    text_output: Path
    contrast: str = "0"
    block_size: int | None = None
    legacy_layout: bool = False
    charset: str | None = None
    characters: str | None = None
    palette: Path | None = None
    tone_map: str | None = None
    invert: bool = False
    color_output: Path | None = None

    def command(self):
        if self.contrast not in ("0", "1"):
            raise ValueError("contrast must be 0 or 1")
        if self.block_size is not None and self.block_size <= 0:
            raise ValueError("block size must be positive")
        if self.legacy_layout and self.block_size is not None:
            raise ValueError("legacy layout and block size cannot be combined")
        if self.charset is not None and self.charset not in ("legacy", "measured", "balanced"):
            raise ValueError("charset must be legacy, measured, or balanced")
        if self.charset is not None and self.characters is not None:
            raise ValueError("charset and custom characters cannot be combined")
        if self.characters is not None and (
            not self.characters or
            any(not 32 <= ord(character) <= 126 for character in self.characters) or
            len(set(self.characters)) != len(self.characters)
        ):
            raise ValueError("custom characters must be unique printable ASCII")
        if self.tone_map is not None and self.tone_map not in ("absolute", "palette-range"):
            raise ValueError("tone map must be absolute or palette-range")
        if self.color_output is not None:
            if self.palette is None or self.contrast != "0":
                raise ValueError("color output requires a palette and contrast mode 0")
            if self.color_output.resolve(strict=False) == self.text_output.resolve(strict=False):
                raise ValueError("color output and text output must be different files")

        command = [str(self.converter), str(self.input_path), str(self.text_output), self.contrast]
        if self.block_size is not None:
            command.extend(("--block-size", str(self.block_size)))
        if self.legacy_layout:
            command.append("--legacy")
        if self.charset is not None:
            command.extend(("--charset", self.charset))
        if self.characters is not None:
            command.extend(("--characters", self.characters))
        if self.palette is not None:
            command.extend(("--palette", str(self.palette)))
        if self.tone_map is not None:
            command.extend(("--tone-map", self.tone_map))
        if self.invert:
            command.append("--invert")
        if self.color_output is not None:
            command.extend(("--color-grid", str(self.color_output)))
        return command


@dataclass(frozen=True)
class ConversionResult:
    rows: tuple[str, ...]
    colors: bytes | None = None


def read_grid(path):
    data = Path(path).read_bytes()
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


def read_color_grid(path, columns, rows):
    header = f"P6\n{columns} {rows}\n65535\n".encode("ascii")
    size = columns * rows * 6
    with Path(path).open("rb") as stream:
        if stream.read(len(header)) != header:
            raise ValueError("converter returned an invalid color grid header")
        data = stream.read(size + 1)
    if len(data) != size:
        raise ValueError("converter returned an invalid color grid length")
    return data


def read_conversion_result(request):
    rows = read_grid(request.text_output)
    colors = (
        read_color_grid(request.color_output, len(rows[0]), len(rows))
        if request.color_output is not None else None
    )
    return ConversionResult(tuple(rows), colors)
