"""The GlyphRampRenderer: one monospace character per cell, indexed by luma (§9).

The ramp contract is explicit and documented, never detected: darkest character first,
lightest last. ``grid.luma`` (S2) picks the character through its sRGB-perceptual encoding
(AMD-010), so a black/white palette still uses the full ramp. There is no ``size`` option
(H11): the font size derives from ``cell_h``. Module state is one bounded, input-keyed glyph
mask cache that never changes the output (§3 invariant 2, H11). Since H12 (2026-11-18),
``palette`` honours the declared ``bg`` (explicit ``"auto"`` = the darkest palette entry);
``palette`` and ``bg_colour`` use an ink two palette ranks off the cell colour; ``bg_colour``
picks its glyph on the |luma - background| gap / linear luma span, medium densities only.

Three style options extend the ramp without touching a single existing default (Script
Slayer, Dither Boy 6.7):

* ``inject`` replaces the ramp with the characters it is given, ordered by their *measured*
  ink coverage in the active font rather than by the order the user typed them; the line
  breaks and tabs of a paste are dropped, since none of them is a glyph;
* ``brightness_matched`` picks, per cell, the glyph whose rendered brightness (its coverage
  blended between the paper and the ink actually used) is closest to the cell's luma; a dark
  paper therefore draws dense glyphs where the image is bright, a light paper where it is
  dark, and no user ramp can ever invert. ``bg_colour`` is the one mode it cannot join: that
  mode's target is the |luma - background| gap, not an absolute brightness, so the option is
  ignored there;
* ``edges`` snaps the cells whose Sobel gradient exceeds ``edge_threshold`` to the contour
  glyph of their edge orientation (``-``, ``/``, ``|``, ``\\``), leaving the interior cells on
  the ramp. The kernels run on the sRGB-encoded luma (AMD-010), so a shadow contour reads as
  a contour instead of being flattened into linear light.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

import numpy as np
from PIL import Image as PILImage
from PIL import ImageDraw, ImageFont

from lattice import color
from lattice.cell import CellGrid, CellRenderer, RenderStyle, register_renderer
from lattice.renderers.fonts import default_mono_font
from lattice.types import Palette

NAME = "glyph_ramp"
DEFAULT_RAMP = "@%#*+=-:. "
CELL_ASPECT = 0.5
MODES = ("mono", "fg_colour", "bg_colour", "palette")
DEFAULT_FG = "#000000"
DEFAULT_BG = "#ffffff"
TRANSPARENT = "transparent"
AUTO_BG = "auto"
DEFAULT_EDGE_THRESHOLD = 0.25
# The contour glyph of each quantised edge tangent: horizontal, down-right, vertical, down-left.
EDGE_GLYPHS = ("-", "\\", "|", "/")
# The sRGB-coded Rec.709 weights: the ramp domain is the encoded one (AMD-010), so a glyph's
# rendered brightness is compared to the cell in that same domain.
_LUMA_WEIGHTS = (0.2126, 0.7152, 0.0722)
_EPSILON = 1e-6
# Below this per-cell coverage a cell is a hole: no glyph, no paper, (0, 0, 0, 0).
_CELL_ALPHA_EPS = 1e-4
_PROBE_SIZE = 100
_HEX_DIGITS = frozenset("0123456789abcdef")
# What a pasted character set drags along: none of them is a glyph of its own.
_CONTROL_CHARACTERS = str.maketrans("", "", "\r\n\t")
_MASK_CACHE_SIZE = 256
_SIZED_MASK_CACHE_SIZE = 1024


@dataclass(frozen=True)
class GlyphRampOptions:
    """Validated options of one glyph_ramp render (§9); there is no size option (H11)."""

    ramp: str = DEFAULT_RAMP
    font: str | None = None
    fg: str = DEFAULT_FG
    bg: str = DEFAULT_BG
    mode: str = "mono"
    offset: float = 0.0
    invert: bool = False
    inject: str = ""
    brightness_matched: bool = False
    edges: bool = False
    edge_threshold: float = DEFAULT_EDGE_THRESHOLD
    character_offset: int = 0
    size_by_luma: bool = False


class GlyphPlacement(NamedTuple):
    """One placed glyph: §3's six fields, plus the paper colour the cell was drawn on."""

    character: str
    x: float
    y: float
    width: float
    height: float
    fill: str
    paper: str
    size: float | None = None


class GlyphRampRenderer:
    """Draw one monospace character per cell; the H12 modes tie ink and glyph to the cell."""

    name = NAME
    # Lot R4: this renderer composites grid.alpha itself (premultiplied over, then
    # unpremultiplied), so the pipeline must not multiply the alpha a second time.
    _handles_grid_alpha = True

    def cell_aspect(self) -> float:
        """Return 0.5: the default monospace font ratio, width over height (§9)."""
        return CELL_ASPECT

    def subgrid(self) -> tuple[int, int]:
        """Return (1, 1): one glyph covers the whole cell, with no sub-points."""
        return (1, 1)

    def consumes(self) -> frozenset[str]:
        """Return {"luma", "index"}: luma picks the glyph, index the palette colour."""
        return frozenset({"luma", "index"})

    def render_frame(self, grid: CellGrid, palette: Palette, style: RenderStyle) -> np.ndarray:
        """Return the float32 frame: (H, W, 3) when opaque, (H, W, 4) straight alpha else.

        The frame carries an alpha channel as soon as the ink or the paper is not
        fully opaque (``bg="transparent"`` / ``#rrggbbaa``) or the grid brings its own
        per-cell coverage; otherwise it is the historical 3-channel frame.
        """
        return _frame(grid, palette, _read_options(style))

    def render(self, grid: CellGrid, palette: Palette, style: RenderStyle) -> PILImage.Image:
        """Rasterise the glyph ramp of grid into an image of the exact grid geometry."""
        frame = self.render_frame(grid, palette, style)
        if frame.shape[2] == 4:
            return color.to_pil_rgba(color.to_rgba8(frame))
        return color.to_pil(color.to_rgb8(frame))

    def layout(
        self, grid: CellGrid, palette: Palette | None = None, style: RenderStyle | None = None
    ) -> list[GlyphPlacement]:
        """Return one placed glyph per cell, row-major (§3, §11).

        ``fill``/``paper`` are the ink and background colours of the cell. A cell whose
        ``grid.alpha`` coverage is zero emits no glyph at all (Lot R4).
        """
        palette, style = _layout_arguments(palette, style)
        options = _read_options(style)
        characters, indices, ink, paper, sizes = _plan(grid, palette, options)
        placed: list[GlyphPlacement] = []
        for row in range(grid.rows):
            for col in range(grid.cols):
                if grid.alpha is not None and float(grid.alpha[row, col]) <= _CELL_ALPHA_EPS:
                    continue
                size = None if sizes is None else float(sizes[row, col])
                x = float(col * grid.cell_w)
                y = float(row * grid.cell_h)
                if size is not None and size < float(grid.cell_h):
                    x += (float(grid.cell_w) - size) / 2.0
                    y += (float(grid.cell_h) - size) / 2.0
                placed.append(GlyphPlacement(
                    characters[int(indices[row, col])], x, y,
                    float(grid.cell_w), float(grid.cell_h),
                    _hex(ink[row, col]), _hex(paper[row, col]), size,
                ))
        return placed


def _layout_arguments(
    palette: Palette | None, style: RenderStyle | None
) -> tuple[Palette | None, RenderStyle]:
    """Disambiguate layout()'s two call forms: (grid, style) and (grid, palette, style)."""
    if isinstance(palette, RenderStyle):
        return None, palette
    if style is None:
        raise TypeError("layout() needs a RenderStyle: layout(grid, style)")
    return palette, style


def _read_options(style: RenderStyle) -> GlyphRampOptions:
    """Validate style.options into typed options; unknown keys are ignored (§6)."""
    raw = dict(style.options)
    ramp = raw.get("ramp", DEFAULT_RAMP)
    if not isinstance(ramp, str) or not ramp:
        raise ValueError(f"glyph_ramp ramp must be a non-empty string, got {ramp!r}")
    mode = raw.get("mode", "mono")
    if mode not in MODES:
        raise ValueError(f"glyph_ramp mode must be one of {MODES}, got {mode!r}")
    font = raw.get("font")
    if font is not None and not isinstance(font, str):
        raise ValueError(f"glyph_ramp font must be a path string or null, got {font!r}")
    _font_key(font)  # ValueError naming the path, before anything is drawn or laid out
    offset = raw.get("offset", 0.0)
    if isinstance(offset, bool) or not isinstance(offset, (int, float)):
        raise ValueError(f"glyph_ramp offset must be a number, got {offset!r}")
    if not math.isfinite(float(offset)):
        raise ValueError(f"glyph_ramp offset must be finite, got {offset!r}")
    invert = raw.get("invert", False)
    if not isinstance(invert, bool):
        raise ValueError(f"glyph_ramp invert must be a boolean, got {invert!r}")
    bg = raw.get("bg", DEFAULT_BG)
    if not isinstance(bg, str):
        raise ValueError(f"glyph_ramp bg must be a colour string or 'auto', got {bg!r}")
    if bg.strip().lower() != AUTO_BG:
        _parse_colour(bg)
    inject = raw.get("inject", "")
    if inject is None:
        inject = ""
    if not isinstance(inject, str):
        raise ValueError(f"glyph_ramp inject must be a string, got {inject!r}")
    character_offset = raw.get("character_offset", 0)
    if isinstance(character_offset, bool) or not isinstance(character_offset, int):
        raise ValueError(
            f"glyph_ramp character_offset must be an int, got {character_offset!r}"
        )
    if not -32 <= character_offset <= 32:
        raise ValueError(
            f"glyph_ramp character_offset must be in [-32, 32], got {character_offset!r}"
        )
    return GlyphRampOptions(
        ramp=ramp,
        font=font,
        fg=_colour_option(raw, "fg", DEFAULT_FG),
        bg=bg,
        mode=mode,
        offset=float(offset),
        invert=invert,
        inject=_clean_inject(inject),
        brightness_matched=_flag_option(raw, "brightness_matched"),
        edges=_flag_option(raw, "edges"),
        edge_threshold=_threshold_option(raw, "edge_threshold", DEFAULT_EDGE_THRESHOLD),
        character_offset=character_offset,
        size_by_luma=_flag_option(raw, "size_by_luma"),
    )


def _clean_inject(text: str) -> str:
    """Return an injected character set without the line breaks and tabs of a paste.

    The set is a palette of characters ordered by measured ink, so a stray carriage return,
    newline or tab would become a glyph of its own — and one that is not even drawn. They are
    dropped rather than turned into spaces, which the user can still type.
    """
    return text.translate(_CONTROL_CHARACTERS)


def _flag_option(raw: dict, key: str, default: bool = False) -> bool:
    """Return one boolean option, rejecting a non-boolean before anything is drawn."""
    value = raw.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"glyph_ramp {key} must be a boolean, got {value!r}")
    return value


def _threshold_option(raw: dict, key: str, default: float) -> float:
    """Return one [0.05, 0.95] threshold option, rejecting a non-number or an outlier."""
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"glyph_ramp {key} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number) or not 0.05 <= number <= 0.95:
        raise ValueError(f"glyph_ramp {key} must be in [0.05, 0.95], got {value!r}")
    return number


def _colour_option(raw: dict, key: str, default: str) -> str:
    """Return one colour option as text, validating it before any drawing happens."""
    value = raw.get(key, default)
    if not isinstance(value, str):
        raise ValueError(f"glyph_ramp {key} must be a colour string, got {value!r}")
    _parse_colour(value)
    return value


def _parse_colour(value: str) -> tuple[float, float, float, float]:
    """Parse "#rrggbb", "#rrggbbaa" or "transparent" into RGBA floats in [0, 1]."""
    text = str(value).strip().lower()
    if text == TRANSPARENT:
        return (0.0, 0.0, 0.0, 0.0)
    digits = text.lstrip("#")
    if len(digits) not in (6, 8) or not _HEX_DIGITS.issuperset(digits):
        raise ValueError(
            f"glyph_ramp colour must be #rrggbb, #rrggbbaa or 'transparent', got {value!r}"
        )
    red, green, blue = (int(digits[at : at + 2], 16) / 255.0 for at in (0, 2, 4))
    alpha = int(digits[6:8], 16) / 255.0 if len(digits) == 8 else 1.0
    return (red, green, blue, alpha)


def _hex(rgba: np.ndarray) -> str:
    """Format one RGBA float row as "#rrggbb", "#rrggbbaa" or "transparent"."""
    alpha = int(round(float(rgba[3]) * 255.0))
    if alpha <= 0:
        return TRANSPARENT
    red, green, blue = (int(round(float(value) * 255.0)) for value in rgba[:3])
    if alpha >= 255:
        return f"#{red:02x}{green:02x}{blue:02x}"
    return f"#{red:02x}{green:02x}{blue:02x}{alpha:02x}"


def _font_key(path: str | None) -> tuple[str | None, int, int]:
    """Return a font's cache key: its path plus mtime and size (§3 invariant 2)."""
    if path is None:
        return (None, 0, 0)
    target = Path(path)
    if not target.is_file():
        raise ValueError(f"glyph_ramp font file not found: {path}")
    info = target.stat()
    return (path, info.st_mtime_ns, info.st_size)


def _load_font(path: str | None, size: int) -> ImageFont.FreeTypeFont:
    """Load the font at path at size, or Pillow's bundled default when path is None."""
    if path is None:
        return ImageFont.load_default(size=size)
    try:
        return ImageFont.truetype(path, size)
    except OSError as exc:
        raise ValueError(f"glyph_ramp font file is not a usable font: {path}") from exc


@lru_cache(maxsize=_MASK_CACHE_SIZE)
def _metrics(font_key: tuple[str | None, int, int]) -> tuple[float, float]:
    """Return the (line height, advance width) per point of the font, cached per font."""
    font = _load_font(font_key[0], _PROBE_SIZE)
    ascent, descent = font.getmetrics()
    return ((ascent + descent) / _PROBE_SIZE, float(font.getlength("M")) / _PROBE_SIZE)


def _font_size_for_key(
    cell_w: int, cell_h: int, font_key: tuple[str | None, int, int]
) -> int:
    """Return the point size whose advance and line height both fit one cell."""
    height_ratio, advance_ratio = _metrics(font_key)
    by_height = cell_h / height_ratio if height_ratio > 0.0 else float(cell_h)
    by_width = cell_w / advance_ratio if advance_ratio > 0.0 else float(cell_w)
    return max(1, int(round(min(by_height, by_width))))


def _font_size(cell_w: int, cell_h: int, path: str | None) -> int:
    """Return the point size whose advance and line height both fit one cell."""
    return _font_size_for_key(cell_w, cell_h, _font_key(path))


def _glyph_mask(char: str, path: str | None, cell_w: int, cell_h: int) -> np.ndarray:
    """Return the read-only (cell_h, cell_w) float32 ink mask of one centred glyph."""
    return _cached_mask(_font_key(path), char, cell_w, cell_h)


def _sized_glyph_mask_for_key(
    font_key: tuple[str | None, int, int], char: str, cell_w: int, cell_h: int,
    size: int, base_size: int,
) -> np.ndarray:
    """Return the ink mask of one glyph at an explicit size for an already-keyed font."""
    if size == base_size:
        return _cached_mask(font_key, char, cell_w, cell_h)
    return _cached_sized_mask(font_key, char, cell_w, cell_h, int(size))


def _sized_glyph_mask(
    char: str, path: str | None, cell_w: int, cell_h: int, size: int
) -> np.ndarray:
    """Return the read-only ink mask of one glyph drawn at an explicit pixel size."""
    font_key = _font_key(path)
    base_size = _font_size_for_key(cell_w, cell_h, font_key)
    return _sized_glyph_mask_for_key(font_key, char, cell_w, cell_h, size, base_size)


@lru_cache(maxsize=_SIZED_MASK_CACHE_SIZE)
def _cached_sized_mask(
    font_key: tuple[str | None, int, int], char: str, cell_w: int, cell_h: int, size: int
) -> np.ndarray:
    """Return the read-only ink mask of one glyph at a given pixel size, cached."""
    font = _load_font(font_key[0], size)
    canvas = PILImage.new("L", (cell_w, cell_h), 0)
    ImageDraw.Draw(canvas).text(
        (cell_w / 2.0, cell_h / 2.0), char, font=font, fill=255, anchor="mm"
    )
    mask = np.asarray(canvas, dtype=np.float32) / 255.0
    mask.setflags(write=False)
    return mask


@lru_cache(maxsize=_MASK_CACHE_SIZE)
def _cached_mask(
    font_key: tuple[str | None, int, int], char: str, cell_w: int, cell_h: int
) -> np.ndarray:
    """Return the read-only ink mask of one glyph, cached per font identity and cell."""
    font = _load_font(font_key[0], _font_size_for_key(cell_w, cell_h, font_key))
    canvas = PILImage.new("L", (cell_w, cell_h), 0)
    ImageDraw.Draw(canvas).text(
        (cell_w / 2.0, cell_h / 2.0), char, font=font, fill=255, anchor="mm"
    )
    mask = np.asarray(canvas, dtype=np.float32) / 255.0
    mask.setflags(write=False)
    return mask


def _palette_luma(palette: np.ndarray) -> np.ndarray:
    """Return the linear Rec.709 luminance of every palette entry (S2)."""
    linear = color.srgb_to_linear(np.asarray(palette, dtype=np.float32)[:, :3])
    return (np.float32(0.2126) * linear[:, 0] + np.float32(0.7152) * linear[:, 1]
            + np.float32(0.0722) * linear[:, 2])


def _ramp_indices(luma: np.ndarray, count: int, offset: float, invert: bool) -> np.ndarray:
    """Return the ramp index of every cell: darkest first, offset-shifted, inverted.

    ``luma`` is linear light (S2) and indexes the ramp through its sRGB-perceptual
    encoding (AMD-010); one unit of ``offset`` moves one glyph.
    """
    position = color.linear_to_srgb(np.asarray(luma, dtype=np.float32))
    scaled = (position + np.float32(offset)) * np.float32(count)
    index = np.clip(np.floor(scaled + np.float32(_EPSILON)).astype(np.intp), 0, count - 1)
    return (count - 1 - index) if invert else index


def _palette_colours(grid: CellGrid, palette: Palette) -> np.ndarray:
    """Return the (rows, cols, 4) opaque palette colour of every cell."""
    rgb = np.asarray(palette, dtype=np.float32)[np.asarray(grid.index, dtype=np.intp), :3]
    alpha = np.ones(rgb.shape[:2] + (1,), dtype=np.float32)
    return np.concatenate([rgb, alpha], axis=-1)


def _darkest(palette: Palette) -> np.ndarray:
    """Return the opaque darkest palette entry: the resolution of ``bg: "auto"`` (H12)."""
    rows = np.asarray(palette, dtype=np.float32)
    best = rows[int(np.argmin(_palette_luma(rows))), :3]
    return np.concatenate([best, np.ones(1, dtype=np.float32)])


def _cell_colours(
    options: GlyphRampOptions, grid: CellGrid, palette: np.ndarray | None
) -> tuple[np.ndarray, np.ndarray]:
    """Return (ink, paper) colours of every cell; without a palette every mode is fg on bg.

    ``mono`` fg on bg; ``fg_colour`` cell colour ink on bg; ``bg_colour`` the reverse,
    ``palette`` relative ink on the declared ``bg``; in both the ink is two palette ranks
    off the cell colour (H12).
    """
    ink = np.broadcast_to(np.asarray(_parse_colour(options.fg), np.float32),
                          (grid.rows, grid.cols, 4)).copy()
    if options.mode == "mono" or palette is None:
        return ink, _paper(options, grid, palette)
    cells = _palette_colours(grid, palette)
    if options.mode == "fg_colour":
        return cells, _paper(options, grid, palette)
    relative = _relative_ink(np.asarray(palette, np.float32), grid.index)
    if options.mode == "bg_colour":
        return relative, cells
    return relative, _paper(options, grid, palette)


def _paper(options: GlyphRampOptions, grid: CellGrid, palette: np.ndarray | None) -> np.ndarray:
    """Return the broadcast paper of every cell: bg, or the darkest tone for "auto"."""
    if options.bg.strip().lower() == AUTO_BG:
        if palette is None:
            raise ValueError("glyph_ramp bg 'auto' needs a palette to name its darkest entry")
        colour = _darkest(np.asarray(palette, np.float32))
    else:
        colour = np.asarray(_parse_colour(options.bg), np.float32)
    return np.broadcast_to(colour, (grid.rows, grid.cols, 4)).copy()


def _relative_ink(palette: np.ndarray, index: np.ndarray) -> np.ndarray:
    """Return the ink of every cell two palette ranks off its own colour (H12).

    The palette is sorted by luma once; a dark cell colour (luma < 0.5) takes the entry
    two ranks above, a light one two below, clamped into the palette.
    """
    rows = np.asarray(palette, dtype=np.float32)
    luma = _palette_luma(rows)
    order = np.argsort(luma, kind="stable")
    rank = np.empty(luma.shape[0], dtype=np.intp)
    rank[order] = np.arange(luma.shape[0])
    own = np.asarray(index, dtype=np.intp)
    jump = np.where(luma[own] < np.float32(0.5), 2, -2)
    chosen = np.clip(rank[own] + jump, 0, rows.shape[0] - 1)
    alpha = np.ones(own.shape + (1,), dtype=np.float32)
    return np.concatenate([rows[order[chosen], :3], alpha], axis=-1)


def _blend(paper: np.ndarray, ink: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """Composite glyph ink over paper (Porter-Duff over), straight alpha out.

    ``mask`` is the (cell_h, cell_w) glyph coverage: the source alpha is
    ``src_a = coverage * ink_alpha``, so ``out_a = src_a + paper_a * (1 - src_a)`` and
    the premultiplied colour is ``ink_rgb * src_a + paper_rgb * paper_a * (1 - src_a)``,
    unpremultiplied at the end: with an opaque ink this is exactly the historical
    ``paper + coverage * (ink - paper)``, and with a transparent paper the glyph keeps
    its own colour (a white glyph on 'transparent' stays pure white, never grey).
    """
    weight = mask[None, :, :, None]
    src_a = ink[:, None, None, 3:4] * weight
    dst_a = paper[:, None, None, 3:4]
    alpha = src_a + dst_a * (1.0 - src_a)
    rgb_pre = (ink[:, None, None, :3] * src_a
               + paper[:, None, None, :3] * dst_a * (1.0 - src_a))
    return np.concatenate([rgb_pre / np.maximum(alpha, np.float32(_EPSILON)), alpha], axis=-1)


def _groups(indices: np.ndarray, count: int) -> list[np.ndarray]:
    """Return, per ramp value, the flat cell positions that carry it (one stable sort)."""
    flat = np.asarray(indices, dtype=np.intp).ravel()
    order = np.argsort(flat, kind="stable")
    bounds = np.searchsorted(flat[order], np.arange(count + 1))
    return [order[bounds[value] : bounds[value + 1]] for value in range(count)]


def _glyph_ramp(
    options: GlyphRampOptions, grid: CellGrid, palette: np.ndarray | None
) -> tuple[str, np.ndarray]:
    """Return the ramp and the per-cell value that indexes it, for the mode.

    ``mono``, ``fg_colour`` and ``palette`` keep absolute luma on the whole ramp
    (AMD-010); ``bg_colour`` follows the |luma - background| gap (H12) / linear luma
    span (max-min), over the ramp bounded to medium densities (space and '@' removed).
    """
    if options.mode != "bg_colour" or palette is None:
        return options.ramp, grid.luma
    pal = np.asarray(palette, np.float32)
    luma = _palette_luma(pal)
    fond = luma[np.asarray(grid.index, dtype=np.intp)]
    ramp = options.ramp[1:-1] if len(options.ramp) >= 3 else options.ramp
    span = float(luma.max() - luma.min()) if luma.size else 1.0
    span = 1.0 if span <= _EPSILON else span  # degenerate palette: keep the raw gap
    return ramp, np.abs(grid.luma - fond) / np.float32(span)  # linear span, never a tuned exponent


def _distinct(text: str) -> str:
    """Return the characters of text, first occurrence first, without repeats."""
    return "".join(dict.fromkeys(text))


def _coverage(
    characters: str, font: str | None, cell_w: int, cell_h: int,
    font_key: tuple[str | None, int, int] | None = None,
) -> np.ndarray:
    """Return the measured ink coverage of every character, in [0, 1], in the active font."""
    key = _font_key(font) if font_key is None else font_key
    return np.asarray(
        [float(_cached_mask(key, char, cell_w, cell_h).mean()) for char in characters],
        dtype=np.float32,
    )


def _brightness_matched(options: GlyphRampOptions) -> bool:
    """Return True when the brightness match applies: it never does in ``bg_colour``.

    ``bg_colour`` indexes the |luma - background| gap on the bounded ramp (H12), a target that
    is not an absolute brightness: matching a glyph's rendered brightness there would fight the
    mode it composes with, so the option is ignored rather than silently re-tuning the gap.
    """
    return options.brightness_matched and options.mode != "bg_colour"


def _measured_ramp(
    ramp: str, options: GlyphRampOptions, grid: CellGrid,
    font_key: tuple[str | None, int, int] | None = None,
) -> str:
    """Return the ramp this render draws with: injected characters, densest first.

    ``inject`` replaces the ramp with its own character set — a space is added when the
    brightness-matched mode is on and the set has none, so an empty background is still
    reachable. Either way the characters are then ordered by their *measured* ink coverage
    in the active font, so the drawn ramp is a real density ramp whatever the user typed.
    """
    inject, matched = options.inject.strip(), _brightness_matched(options)
    characters = _distinct(options.inject) if inject else ramp
    if inject and matched and not any(char.isspace() for char in characters):
        characters += " "
    if not (inject or matched):
        return ramp
    coverage = _coverage(characters, options.font, grid.cell_w, grid.cell_h, font_key)
    order = np.argsort(-coverage, kind="stable")
    return "".join(characters[int(index)] for index in order)


def _encoded_luma(rgb: np.ndarray) -> np.ndarray:
    """Return the sRGB-coded Rec.709 luma of an RGB colour, over any leading shape."""
    clipped = np.clip(np.asarray(rgb, dtype=np.float32), 0.0, 1.0)
    return (np.float32(_LUMA_WEIGHTS[0]) * clipped[..., 0]
            + np.float32(_LUMA_WEIGHTS[1]) * clipped[..., 1]
            + np.float32(_LUMA_WEIGHTS[2]) * clipped[..., 2])


def _nearest_coverage(ladder: np.ndarray, wanted: np.ndarray) -> np.ndarray:
    """Return the position in an ascending coverage ladder closest to every wanted coverage."""
    if ladder.size <= 1:
        return np.zeros(wanted.shape, dtype=np.intp)
    right = np.clip(np.searchsorted(ladder, wanted), 1, ladder.size - 1)
    left = right - 1
    pick_left = np.abs(wanted - ladder[left]) <= np.abs(ladder[right] - wanted)
    return np.where(pick_left, left, right).astype(np.intp)


def _matched_indices(
    ramp: str, source: np.ndarray, options: GlyphRampOptions, grid: CellGrid,
    ink: np.ndarray, paper: np.ndarray,
    font_key: tuple[str | None, int, int] | None = None,
) -> np.ndarray:
    """Return, per cell, the glyph whose rendered brightness is closest to the cell's luma.

    A glyph renders as ``paper + coverage * (ink - paper)``, so the cell's brightness inverts
    into a *desired ink amount* between the paper and the ink actually used: 0 is bare paper,
    1 is the full ink. A dark paper therefore draws dense glyphs on the bright cells and
    leaves the shadows blank, and a light paper does the opposite — no ramp order, Unicode set
    or palette can invert the picture. The desired amount is then read on the ladder of
    *measured* coverages, rescaled to the span the font can really reach (no glyph covers a
    full cell, '@' least of all), so the whole ramp stays in use instead of saturating on the
    densest glyph. ``offset`` shifts the target brightness and ``invert`` mirrors it, both as
    in the plain ramp.
    """
    count = len(ramp)
    coverage = _coverage(ramp, options.font, grid.cell_w, grid.cell_h, font_key)
    order = np.argsort(coverage, kind="stable")
    ladder = coverage[order]
    target = np.clip(
        color.linear_to_srgb(np.asarray(source, dtype=np.float32)) + np.float32(options.offset),
        0.0, 1.0,
    )
    if options.invert:
        target = np.float32(1.0) - target
    paper_luma = _encoded_luma(paper[:, :, :3]) * np.clip(paper[:, :, 3], 0.0, 1.0)
    ink_luma = paper_luma + np.clip(ink[:, :, 3], 0.0, 1.0) * (
        _encoded_luma(ink[:, :, :3]) - paper_luma
    )
    contrast = ink_luma - paper_luma
    span = np.where(np.abs(contrast) > _EPSILON, contrast, np.float32(1.0))
    amount = np.clip((target - paper_luma) / span, 0.0, 1.0)
    wanted = ladder[0] + amount * (ladder[-1] - ladder[0])
    matched = order[_nearest_coverage(ladder, wanted)]
    plain = _ramp_indices(source, count, options.offset, options.invert)
    flat = np.abs(contrast) <= _EPSILON  # ink and paper are the same tone: no coverage to match
    return np.ascontiguousarray(np.where(flat, plain, matched), dtype=np.intp)


def _edge_buckets(grid: CellGrid, threshold: float) -> tuple[np.ndarray, np.ndarray]:
    """Return the Sobel contour cells of grid.luma and the bin of their edge tangent.

    ``grid.luma`` is linear light (S2), so it is encoded back to sRGB before the kernels run
    (AMD-010): in the encoded domain a shadow contour differs from its neighbour as much as a
    highlight one, where linear light would flatten it to a fraction of the gradient and hide
    it under any threshold. ``gx`` and ``gy`` are then the usual Sobel kernels on that encoded
    luma, with the border padded by replication so a picture edge does not read as a contour of
    the picture. The magnitude is divided by four — a full black/white step peaks there — so it
    compares to a threshold in [0, 1]. The *edge* runs perpendicular to the gradient; its
    bearing, folded into [0, 180), is quantised into the four contour directions of
    ``EDGE_GLYPHS``.
    """
    luma = color.linear_to_srgb(np.asarray(grid.luma, dtype=np.float32))
    padded = np.pad(luma, 1, mode="edge")
    gx = ((padded[:-2, 2:] + 2.0 * padded[1:-1, 2:] + padded[2:, 2:])
          - (padded[:-2, :-2] + 2.0 * padded[1:-1, :-2] + padded[2:, :-2]))
    gy = ((padded[2:, :-2] + 2.0 * padded[2:, 1:-1] + padded[2:, 2:])
          - (padded[:-2, :-2] + 2.0 * padded[:-2, 1:-1] + padded[:-2, 2:]))
    magnitude = np.clip(np.hypot(gx, gy) / np.float32(4.0), 0.0, 1.0)
    bearing = np.degrees(np.arctan2(gy, gx)) + 90.0
    bucket = np.floor((np.mod(bearing, 180.0) + 22.5) / 45.0).astype(np.intp) % 4
    return magnitude > np.float32(threshold), np.ascontiguousarray(bucket)


def _with_edges(
    characters: tuple[str, ...], indices: np.ndarray, grid: CellGrid,
    options: GlyphRampOptions,
) -> tuple[tuple[str, ...], np.ndarray]:
    """Return the glyph list and the per-cell index with the contour cells overridden."""
    is_edge, bucket = _edge_buckets(grid, options.edge_threshold)
    if not bool(is_edge.any()):
        return characters, indices
    glyphs = characters + EDGE_GLYPHS
    overridden = np.where(is_edge, len(characters) + bucket, indices)
    return glyphs, np.ascontiguousarray(overridden, dtype=np.intp)


def _glyph_sizes(
    grid: CellGrid, options: GlyphRampOptions,
    font_key: tuple[str | None, int, int] | None = None,
) -> np.ndarray | None:
    """Return per-cell pixel font sizes for the Text-as-Halftone mode, or None when off.

    Size spans 0.35x (bare paper) to 1.0x (full ink) of the cell-fitted font size, linearly
    proportional to local ink density (1 - sRGB-encoded luma).
    """
    if not options.size_by_luma:
        return None
    key = _font_key(options.font) if font_key is None else font_key
    base = _font_size_for_key(grid.cell_w, grid.cell_h, key)
    encoded = color.linear_to_srgb(np.asarray(grid.luma, dtype=np.float32))
    density = np.clip(np.float32(1.0) - encoded, np.float32(0.0), np.float32(1.0))
    scale = np.float32(0.35) + np.float32(0.65) * density
    sizes = np.rint(np.asarray(base, dtype=np.float32) * scale).astype(np.intp)
    return np.ascontiguousarray(np.maximum(sizes, 1))


def _effective_font(options: GlyphRampOptions) -> str | None:
    """Return options.font, or a system monospace font for ramps beyond Latin-1.

    Pillow's bundled default font covers ASCII and Latin-1 (code points <= 255) but renders
    Unicode block, box-drawing and geometric symbols as missing-glyph tofu boxes. Falling
    back to ``default_mono_font()`` only when the ramp uses code points > 255 keeps every
    ASCII/Latin-1 render bit-identical while making CP437, PETSCII, Box Drawing and circle
    ramps legible out of the box without hardcoding machine-specific font paths in presets.
    """
    if options.font is not None:
        return options.font
    probe = options.inject.strip() or options.ramp
    if any(ord(ch) > 255 for ch in probe):
        mono = default_mono_font()
        if mono is not None:
            return str(mono)
    return None


def _plan(
    grid: CellGrid, palette: np.ndarray | None, options: GlyphRampOptions,
    font_key: tuple[str | None, int, int] | None = None,
) -> tuple[tuple[str, ...], np.ndarray, np.ndarray, np.ndarray, np.ndarray | None]:
    """Return (glyphs, per-cell index, cell ink, cell paper, per-cell sizes) of one render.

    Every mode, ramp, injected set, brightness match, cyclic character offset and contour
    override is resolved here, so ``render``/``render_frame`` and ``layout`` cannot disagree
    about what a cell draws.
    """
    if font_key is None:
        font_key = _font_key(_effective_font(options))
    ink, paper = _cell_colours(options, grid, palette)
    ramp, source = _glyph_ramp(options, grid, palette)
    ramp = _measured_ramp(ramp, options, grid, font_key)
    if _brightness_matched(options):
        indices = _matched_indices(ramp, source, options, grid, ink, paper, font_key)
    else:
        indices = _ramp_indices(source, len(ramp), options.offset, options.invert)
    characters: tuple[str, ...] = tuple(ramp)
    if options.character_offset:
        indices = np.ascontiguousarray(
            np.mod(indices + np.intp(options.character_offset), np.intp(len(characters))),
            dtype=np.intp,
        )
    if options.edges:
        characters, indices = _with_edges(characters, indices, grid, options)
    return characters, indices, ink, paper, _glyph_sizes(grid, options, font_key)


def _apply_cell_alpha(view: np.ndarray, grid: CellGrid) -> None:
    """Modulate a (rows, cell_h, cols, cell_w, 4) straight-alpha view by grid.alpha.

    Scaling the premultiplied colour and the alpha by the cell coverage and then
    unpremultiplying leaves the straight RGB unchanged and scales the alpha, so only
    the alpha plane moves. A cell at or below _CELL_ALPHA_EPS becomes a full hole
    (0, 0, 0, 0): no glyph, no paper, and so does any pixel left below the
    unpremultiply epsilon, so no hidden colour can leak out of a near-zero alpha.
    """
    cell = np.asarray(grid.alpha, dtype=np.float32)[:, None, :, None]
    blank = cell <= np.float32(_CELL_ALPHA_EPS)
    alpha = np.where(blank, np.float32(0.0), view[..., 3] * cell)
    view[..., 3] = alpha
    hidden = blank | (alpha <= np.float32(_EPSILON))
    view[..., :3] = np.where(hidden[..., None], np.float32(0.0), view[..., :3])


def _frame(grid: CellGrid, palette: Palette, options: GlyphRampOptions) -> np.ndarray:
    """Return the (rows*cell_h, cols*cell_w, C) float32 frame of one glyph_ramp render.

    The frame is 4-channel (straight alpha) as soon as the ink or the paper is not
    fully opaque or the grid carries a per-cell alpha plane; with an opaque paper and
    no grid alpha it is the historical 3-channel frame, bit for bit.
    """
    font_key = _font_key(_effective_font(options))
    characters, indices, ink, paper, sizes = _plan(grid, palette, options, font_key)
    base_size = _font_size_for_key(grid.cell_w, grid.cell_h, font_key)
    count = len(characters)
    alpha = bool(ink[:, :, 3].min() < 1.0 or paper[:, :, 3].min() < 1.0
                 or grid.alpha is not None)
    frame = np.empty((grid.rows * grid.cell_h, grid.cols * grid.cell_w, 4), dtype=np.float32)
    view = frame.reshape(grid.rows, grid.cell_h, grid.cols, grid.cell_w, 4)
    view[...] = paper[:, None, :, None, :]
    sizes_flat = None if sizes is None else sizes.ravel()
    for value, cells in enumerate(_groups(indices, count)):
        if cells.size == 0:
            continue
        if sizes_flat is None:
            rows, cols = np.divmod(cells, grid.cols)
            mask = _cached_mask(font_key, characters[value], grid.cell_w, grid.cell_h)
            view[rows, :, cols, :, :] = _blend(paper[rows, cols], ink[rows, cols], mask)
            continue
        cell_sizes = sizes_flat[cells]
        for size in np.unique(cell_sizes):
            subset = cells[cell_sizes == size]
            rows, cols = np.divmod(subset, grid.cols)
            mask = _sized_glyph_mask_for_key(
                font_key, characters[value], grid.cell_w, grid.cell_h,
                int(size), base_size,
            )
            view[rows, :, cols, :, :] = _blend(paper[rows, cols], ink[rows, cols], mask)
    if grid.alpha is not None:
        _apply_cell_alpha(view, grid)
    return frame if alpha else np.ascontiguousarray(frame[:, :, :3])


def register_glyph_ramp_renderer() -> CellRenderer:
    """Register the GlyphRampRenderer under "glyph_ramp" and return it."""
    return register_renderer(GlyphRampRenderer())


register_glyph_ramp_renderer()
