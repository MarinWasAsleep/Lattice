"""Text as an image source: rasterise a string into a float image, without Qt (Lot P1.4).

``render_text_source`` turns a piece of text into the same float arrays the renderers
consume: float32 (H, W, 3) in [0, 1] over an opaque background, or float32 (H, W, 4)
over a fully transparent canvas when no background is given, so a text source can be
piped straight into the dithering pipeline or kept as an RGBA layer.

The module is pure NumPy + Pillow + :mod:`lattice.renderers.fonts`: it never imports a
GUI toolkit, so the CLI and the headless tools can synthesise images from text. The font
is the caller's ``font_path`` when given, else the best installed monospace face of
``default_mono_font()``, else Pillow's own bundled default when the machine has no
usable system font at all.
"""

from __future__ import annotations

import math
import os
import re
from pathlib import Path

import numpy as np
from PIL import Image as PILImage
from PIL import ImageDraw, ImageFont

from lattice.renderers.fonts import default_mono_font
from lattice.types import Image

MIN_SIZE = 16
MAX_SIZE = 8000
MIN_FONT_SIZE = 6
MIN_FIT_SIZE = 8
MAX_TEXT_CHARS = 10_000
MAX_TEXT_LINES = 500
ALIGNMENTS = ("left", "center", "right")
_COLOR = re.compile(r"^#(?:[0-9A-Fa-f]{6}|[0-9A-Fa-f]{8})$")


def _parse_color(value: object, what: str) -> tuple[int, int, int, int]:
    """Return (R, G, B, A) of a #RRGGBB or #RRGGBBAA colour, raising ValueError otherwise."""
    if not isinstance(value, str) or not _COLOR.match(value):
        raise ValueError(f"{what} must be #RRGGBB or #RRGGBBAA, got {value!r}")
    digits = value[1:]
    channels = tuple(int(digits[i : i + 2], 16) for i in range(0, len(digits), 2))
    if len(channels) == 3:
        channels += (255,)
    return channels  # type: ignore[return-value]


def _load_font(font_path: str | Path | None, size: int) -> ImageFont.ImageFont:
    """Load the font at font_path at size, else the default mono font, else Pillow's default.

    An explicit font_path that is missing or unusable is a caller error and raises
    ValueError; a machine without any system font is not, and falls back to Pillow's
    bundled default font so the render still happens.
    """
    if font_path is not None:
        try:
            location = os.fspath(font_path)
        except TypeError:
            raise ValueError(
                f"font_path must be a str or os.PathLike, got {font_path!r}"
            ) from None
        if not isinstance(location, str):
            raise ValueError(
                f"font_path must be a str or os.PathLike (not bytes), got {font_path!r}"
            )
        path = Path(location)
        if not path.is_file():
            raise ValueError(f"font file not found: {font_path}")
        try:
            return ImageFont.truetype(str(path), size)
        except OSError as exc:
            raise ValueError(f"font file is not a usable font: {font_path}") from exc
    default = default_mono_font()
    if default is not None:
        try:
            return ImageFont.truetype(default, size)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=size)
    except OSError:  # pragma: no cover - Pillow without FreeType ignores the size
        return ImageFont.load_default()


def _measure(draw: ImageDraw.ImageDraw, lines: list[str], font: ImageFont.ImageFont,
             line_spacing: float) -> tuple[float, float, float]:
    """Return (max line width, block height, line height) of the laid-out lines."""
    ascent, descent = font.getmetrics()
    line_height = (ascent + descent) * line_spacing
    width = max((draw.textlength(line, font=font) for line in lines), default=0.0)
    block = (len(lines) - 1) * line_height + (ascent + descent)
    return float(width), float(block), float(line_height)


def _fit(draw: ImageDraw.ImageDraw, lines: list[str], font_path: str | Path | None,
         size: int, avail_w: float, avail_h: float, line_spacing: float
         ) -> tuple[ImageFont.ImageFont, float, float, float]:
    """Return (font, block height, line height, size) shrunk to fit, floored at MIN_FIT_SIZE."""
    while True:
        font = _load_font(font_path, size)
        width, block, line_height = _measure(draw, lines, font, line_spacing)
        if (width <= avail_w and block <= avail_h) or size <= MIN_FIT_SIZE:
            return font, block, line_height, size
        scale = min(avail_w / max(width, 1e-6), avail_h / max(block, 1e-6))
        size = max(MIN_FIT_SIZE, min(int(size * scale), size - 1))


def _check_size(name: str, value: object) -> int:
    """Return value as an int canvas dimension in [MIN_SIZE, MAX_SIZE]."""
    if isinstance(value, bool) or not isinstance(value, (int, np.integer)):
        raise ValueError(f"{name} must be an integer, got {value!r}")
    if not MIN_SIZE <= value <= MAX_SIZE:
        raise ValueError(f"{name} must be in [{MIN_SIZE}, {MAX_SIZE}], got {value}")
    return int(value)


def render_text_source(text: str, *, width: int = 1024, height: int = 512,
                       font_path: str | Path | None = None, font_size: int = 96,
                       fg: str = "#FFFFFF", bg: str | None = None, align: str = "center",
                       padding: int = 32, line_spacing: float = 1.2,
                       auto_fit: bool = True) -> Image:
    """Render text into a float32 image of (height, width, 3) or (height, width, 4).

    With ``bg=None`` (or the literal ``"transparent"``) the canvas is RGBA and fully
    transparent where no ink is drawn; any other ``bg`` gives an opaque RGB canvas of
    that colour. ``fg`` may carry an alpha (#RRGGBBAA), used on the RGBA canvas only.
    Multi-line text (``\\n``) is aligned per line inside the padded content box and the
    whole block is centred vertically. With ``auto_fit`` the font size is reduced until
    the text fits the content box, down to a floor of 8 px.
    """
    if not isinstance(text, str) or not text:
        raise ValueError("text must be a non-empty string")
    if len(text) > MAX_TEXT_CHARS:
        raise ValueError(f"text must be at most {MAX_TEXT_CHARS} characters, got {len(text)}")
    if isinstance(font_size, bool) or not isinstance(font_size, (int, np.integer)):
        raise ValueError(f"font_size must be an integer, got {font_size!r}")
    if font_size < MIN_FONT_SIZE:
        raise ValueError(f"font_size must be >= {MIN_FONT_SIZE}, got {font_size}")
    if align not in ALIGNMENTS:
        raise ValueError(f"align must be one of {ALIGNMENTS}, got {align!r}")
    if isinstance(padding, bool) or not isinstance(padding, (int, np.integer)) or padding < 0:
        raise ValueError(f"padding must be an integer >= 0, got {padding!r}")
    if (
        isinstance(line_spacing, bool)
        or not isinstance(line_spacing, (int, float, np.integer, np.floating))
        or not math.isfinite(float(line_spacing))
        or float(line_spacing) <= 0
    ):
        raise ValueError(f"line_spacing must be > 0 and finite, got {line_spacing!r}")
    width = _check_size("width", width)
    height = _check_size("height", height)
    if 2 * padding >= width or 2 * padding >= height:
        raise ValueError(f"padding {padding} leaves no room in a {width}x{height} canvas")
    fg_rgba = _parse_color(fg, "fg")
    transparent = bg is None or (isinstance(bg, str) and bg.strip().lower() == "transparent")
    bg_rgb = (0, 0, 0) if transparent else _parse_color(bg, "bg")[:3]

    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if len(lines) > MAX_TEXT_LINES:
        raise ValueError(f"text must have at most {MAX_TEXT_LINES} lines, got {len(lines)}")
    avail_w = float(width - 2 * padding)
    avail_h = float(height - 2 * padding)

    if transparent:
        canvas = PILImage.new("RGBA", (width, height), (0, 0, 0, 0))
        fill: tuple[int, ...] = fg_rgba
    else:
        canvas = PILImage.new("RGB", (width, height), bg_rgb)
        fill = fg_rgba[:3]
    draw = ImageDraw.Draw(canvas)

    if auto_fit:
        font, block, line_height, _ = _fit(draw, lines, font_path, int(font_size),
                                            avail_w, avail_h, float(line_spacing))
    else:
        font = _load_font(font_path, int(font_size))
        _, block, line_height = _measure(draw, lines, font, float(line_spacing))

    y = padding + (avail_h - block) / 2.0
    ascent, descent = font.getmetrics()
    line_box = ascent + descent
    for index, line in enumerate(lines):
        line_top = y + index * line_height
        if line_top >= height or line_top + line_box <= 0:
            continue
        line_width = draw.textlength(line, font=font)
        if align == "left":
            x = float(padding)
        elif align == "right":
            x = width - padding - line_width
        else:
            x = padding + (avail_w - line_width) / 2.0
        if x >= width or x + line_width <= 0:
            continue
        draw.text((x, line_top), line, font=font, fill=fill)

    return np.ascontiguousarray(np.asarray(canvas, dtype=np.float32) / 255.0)


__all__ = ["ALIGNMENTS", "MAX_SIZE", "MAX_TEXT_CHARS", "MAX_TEXT_LINES", "MIN_FIT_SIZE",
           "MIN_FONT_SIZE", "MIN_SIZE", "render_text_source"]
