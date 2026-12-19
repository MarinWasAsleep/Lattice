"""The GlyphShapeRenderer: one monospace character per cell, chosen by shape (§9).

Six sampling circles per cell (top/middle/bottom x left/right) give every glyph a
six-component shape vector: the fraction of each circle covered by the glyph's ink. Each
component of that vector is divided by the maximum of that component across the alphabet
(the §9 normalisation, AMD-011), so every circle spans the full [0, 1] range instead of
clustering near zero; the cell vector itself stays in raw fractions, so a flat cell reads
as flat instead of being stretched into a shape it does not have. A cell's vector is read
from ``grid.samples`` -- the six circle centres, which the pipeline samples through
``sample_points()`` -- and matched to the nearest glyph vector. Both sides are compared in
the coverage domain: ``ink = 1 - linear_to_srgb(samples)``, so a 50% grey reads as 0.5 ink,
the same unit as a disk's covered area. Shape vectors are precomputed per (font, cell size,
alphabet) in one bounded module-level cache that never changes the output (§3 invariant 2,
H11).

Two style options extend the render without touching its defaults: ``mode="fg_colour"`` draws
each cell's glyph in its own palette entry instead of ``fg`` (falling back to ``fg`` for a cell
whose palette colour is the paper itself, so a drawn shape never disappears into the
background), and ``invert`` reads the ink the other way round, so a dark canvas
(``bg="#0B0B0C"``) draws the bright subjects as ink instead of the dark background.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import NamedTuple

import numpy as np
from PIL import Image as PILImage

from lattice import color
from lattice.cell import CellGrid, CellRenderer, RenderStyle, register_renderer
from lattice.renderers.glyph_ramp import (
    _CELL_ALPHA_EPS,
    GlyphPlacement,
    _apply_cell_alpha,
    _font_key,
    _glyph_mask,
    _groups,
)
from lattice.renderers.glyph_ramp import (
    _hex as _rgba_hex,
)
from lattice.types import Palette

NAME = "glyph_shape"
CELL_ASPECT = 0.5
DEFAULT_ALPHABET = "".join(chr(code) for code in range(32, 127))  # printable ASCII, blank first
DEFAULT_FG = "#000000"
DEFAULT_BG = "#ffffff"
TRANSPARENT = "transparent"
MODES = ("mono", "fg_colour")
CIRCLES = 6
# Circle centres in cell coordinates, y-major: top/middle/bottom x left/right (§3, §9).
_CIRCLE_X = (0.28, 0.72)
_CIRCLE_Y = (0.22, 0.50, 0.78)
_CIRCLE_RADIUS = 0.13  # of the cell's short side: a disk, not a point
_SHAPE_CACHE_SIZE = 32  # one table is (alphabet x 6) floats per cell size; 32 bounds it to ~12 MB
_HEX_DIGITS = frozenset("0123456789abcdef")
_EPSILON = 1e-6
# Two colours this close are the same colour: an ink that near the paper is invisible.
_INK_TOLERANCE = 1e-3


@dataclass(frozen=True)
class GlyphShapeOptions:
    """Validated options of one glyph_shape render; there is no size option (H11)."""

    alphabet: str = DEFAULT_ALPHABET
    font: str | None = None
    fg: str = DEFAULT_FG
    bg: str = DEFAULT_BG
    normalise: bool = True
    mode: str = "mono"
    invert: bool = False


class ShapeTable(NamedTuple):
    """The alphabet's shape vectors: raw disk fractions and their normalised form (§9)."""

    raw: np.ndarray  # (n, 6) float32, ink fraction per circle
    maxima: np.ndarray  # (6,) float32, the alphabet maximum of each component
    normalised: np.ndarray  # (n, 6) float32, raw divided by maxima


class GlyphShapeRenderer:
    """Draw one monospace character per cell, its shape chosen by the six-circle stencil."""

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
        """Return {"samples"}: the six circle samples pick the glyph, nothing else is read.

        The *glyph choice* reads ``samples`` alone: neither ``luma`` nor ``index`` moves it, and
        ``luma`` is never read at all (§3, §9, AMD-011). The ink is a style question, not an
        input one — ``fg``/``bg`` colour the shapes in ``mono`` — with one documented exception:
        ``mode="fg_colour"`` reads ``grid.index`` and the palette to ink each cell with its own
        colour, and falls back to ``fg`` where that colour is the paper itself.
        """
        return frozenset({"samples"})

    def sample_points(self) -> np.ndarray:
        """Return the (6, 2) stencil: circle centres, top/middle/bottom x left/right (§3)."""
        return np.asarray([(x, y) for y in _CIRCLE_Y for x in _CIRCLE_X], dtype=np.float32)

    def render(self, grid: CellGrid, palette: Palette, style: RenderStyle) -> PILImage.Image:
        """Rasterise the shape-matched glyphs of grid into an image of the grid geometry."""
        frame = self.render_frame(grid, palette, style)
        if frame.shape[2] == 4:
            return color.to_pil_rgba(color.to_rgba8(frame))
        return color.to_pil(color.to_rgb8(frame))

    def render_frame(self, grid: CellGrid, palette: Palette, style: RenderStyle) -> np.ndarray:
        """Return the unrounded frame: float32 (H, W, 3), or (H, W, 4) straight alpha.

        The frame carries an alpha channel as soon as the paper or the ink is not fully
        opaque (``bg="transparent"`` / ``#rrggbbaa``) or the grid brings its own per-cell
        coverage; otherwise it is the historical 3-channel frame, bit for bit.
        """
        return _frame(grid, palette, _read_options(style))

    def layout(
        self, grid: CellGrid, palette: Palette | None = None, style: RenderStyle | None = None
    ) -> list[GlyphPlacement]:
        """Return one placed glyph per cell, row-major (§3, §11).

        Both the §3 ``layout(grid, style)`` form and the ``layout(grid, palette, style)`` form
        the other glyph renderers use are accepted; the palette never changes the character.
        A cell whose ``grid.alpha`` coverage is zero emits no glyph at all (Lot R4).
        """
        palette, style = _layout_arguments(palette, style)
        options = _read_options(style)
        index = _assignments(grid, options)
        ink = _cell_ink(grid, palette, options)
        placed: list[GlyphPlacement] = []
        for row in range(grid.rows):
            for col in range(grid.cols):
                if grid.alpha is not None and float(grid.alpha[row, col]) <= _CELL_ALPHA_EPS:
                    continue
                fill = _rgba_hex(ink[row, col]) if ink.ndim == 3 else options.fg.lower()
                placed.append(GlyphPlacement(
                    options.alphabet[int(index[row, col])],
                    float(col * grid.cell_w), float(row * grid.cell_h),
                    float(grid.cell_w), float(grid.cell_h),
                    fill, options.bg.lower(),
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


def _read_options(style: RenderStyle) -> GlyphShapeOptions:
    """Validate style.options and return the typed options of one glyph_shape render.

    Unknown keys are ignored, so a preset written by a newer app still renders (§6).
    """
    raw = dict(style.options)
    alphabet = raw.get("alphabet", DEFAULT_ALPHABET)
    if not isinstance(alphabet, str) or not alphabet:
        raise ValueError(f"glyph_shape alphabet must be a non-empty string, got {alphabet!r}")
    font = raw.get("font")
    if font is not None and not isinstance(font, str):
        raise ValueError(f"glyph_shape font must be a path string or null, got {font!r}")
    _font_identity(font)  # ValueError naming the path, before anything is drawn or laid out
    mode = raw.get("mode", "mono")
    if mode not in MODES:
        raise ValueError(f"glyph_shape mode must be one of {MODES}, got {mode!r}")
    return GlyphShapeOptions(
        alphabet=alphabet,
        font=font,
        fg=_colour_option(raw, "fg", DEFAULT_FG),
        bg=_colour_option(raw, "bg", DEFAULT_BG),
        normalise=_flag_option(raw, "normalise", True),
        mode=str(mode),
        invert=_flag_option(raw, "invert", False),
    )


def _flag_option(raw: dict, key: str, default: bool) -> bool:
    """Return one boolean option, rejecting a non-boolean before anything is drawn."""
    value = raw.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"glyph_shape {key} must be a boolean, got {value!r}")
    return value


def _font_identity(path: str | None) -> tuple[str | None, int, int]:
    """Return glyph_ramp's font cache key, re-raising its error under this renderer's name."""
    try:
        return _font_key(path)
    except ValueError as exc:
        raise ValueError(f"glyph_shape font file not found: {path}") from exc


def _colour_option(raw: dict, key: str, default: str) -> str:
    """Return one colour option as text, validating it before any drawing happens."""
    value = raw.get(key, default)
    if not isinstance(value, str):
        raise ValueError(f"glyph_shape {key} must be a colour string, got {value!r}")
    _parse_colour(value)  # ValueError naming the accepted forms, before anything is drawn
    return value


def _parse_colour(value: str) -> np.ndarray:
    """Parse "#rrggbb", "#rrggbbaa" or "transparent" into a float32 (4,) RGBA row in [0, 1]."""
    text = value.strip().lower()
    if text == TRANSPARENT:
        return np.zeros(4, dtype=np.float32)
    digits = text.lstrip("#")
    if len(digits) not in (6, 8) or not _HEX_DIGITS.issuperset(digits):
        raise ValueError(
            f"glyph_shape colour must be #rrggbb, #rrggbbaa or 'transparent', got {value!r}"
        )
    rgb = [int(digits[at : at + 2], 16) / 255.0 for at in (0, 2, 4)]
    alpha = int(digits[6:8], 16) / 255.0 if len(digits) == 8 else 1.0
    return np.asarray([*rgb, alpha], dtype=np.float32)


def _circle_weights(cell_w: int, cell_h: int) -> np.ndarray:
    """Return the (6, cell_h*cell_w) float32 disk weights of the six sampling circles.

    Row k holds the normalised disk of circle k, so a glyph's shape vector is one matmul.
    A cell too small to contain a disk falls back to its nearest pixel, never to an empty row.
    """
    rows, cols = np.mgrid[0:cell_h, 0:cell_w]
    radius = max(0.5, _CIRCLE_RADIUS * float(min(cell_w, cell_h)))
    weights = np.zeros((CIRCLES, cell_h * cell_w), dtype=np.float32)
    for k, (centre_x, centre_y) in enumerate((x, y) for y in _CIRCLE_Y for x in _CIRCLE_X):
        x, y = centre_x * cell_w, centre_y * cell_h
        disk = (cols + 0.5 - x) ** 2 + (rows + 0.5 - y) ** 2 <= radius * radius
        if not disk.any():
            disk[min(cell_h - 1, int(y)), min(cell_w - 1, int(x))] = True
        weights[k] = disk.reshape(-1) / np.float32(disk.sum())
    return weights


@lru_cache(maxsize=_SHAPE_CACHE_SIZE)
def _shape_table(
    font_key: tuple[str | None, int, int], cell_w: int, cell_h: int, alphabet: str
) -> ShapeTable:
    """Return the read-only shape vectors of alphabet, cached per font, cell and alphabet.

    Every input is part of the key, the cache is bounded, and the returned arrays are not
    writable, so no caller can observe or cause a change of the rendered output (§3, H11).
    """
    masks = np.stack([
        _glyph_mask(char, font_key[0], cell_w, cell_h).reshape(-1) for char in alphabet
    ])
    raw = np.ascontiguousarray(masks @ _circle_weights(cell_w, cell_h).T, dtype=np.float32)
    maxima = np.ascontiguousarray(raw.max(axis=0), dtype=np.float32)
    divisor = np.where(maxima > 0.0, maxima, np.float32(1.0)).astype(np.float32)
    normalised = np.ascontiguousarray(raw / divisor, dtype=np.float32)
    for array in (raw, maxima, normalised):
        array.setflags(write=False)
    return ShapeTable(raw=raw, maxima=maxima, normalised=normalised)


def _table(options: GlyphShapeOptions, cell_w: int, cell_h: int) -> ShapeTable:
    """Return the cached shape table of one render's font, cell size and alphabet."""
    return _shape_table(_font_key(options.font), cell_w, cell_h, options.alphabet)


def _ink_vectors(grid: CellGrid, invert: bool = False) -> np.ndarray:
    """Return the (rows, cols, 6) ink fraction of every cell, read from grid.samples.

    ``samples`` holds the source luminance at the six circle centres in linear light (§3,
    S2). The glyph vectors are covered *areas*, so the samples are re-encoded to sRGB
    before the complement: a 50% grey then reads as 0.5 ink instead of 0.786, and both
    sides of the nearest-neighbour search are the same quantity. ``invert`` reads the
    complement the other way round, so on a dark canvas the bright subjects carry the ink
    and the background stays empty.
    """
    samples = np.asarray(grid.samples, dtype=np.float32)
    expected = (grid.rows, grid.cols, CIRCLES)
    if samples.shape != expected:
        raise ValueError(
            f"glyph_shape needs grid.samples of shape {expected} (six circles, §3), "
            f"got {samples.shape}"
        )
    encoded = color.linear_to_srgb(samples)
    ink = encoded if invert else np.float32(1.0) - encoded
    return np.ascontiguousarray(np.clip(ink, 0.0, 1.0), dtype=np.float32)


def _assignments(grid: CellGrid, options: GlyphShapeOptions) -> np.ndarray:
    """Return the (rows, cols) intp alphabet index of every cell's nearest shape vector.

    The glyph vectors are normalised per component by the alphabet maximum (§9, AMD-011),
    so each circle spans the full [0, 1] range and the sparse corners carry as much weight
    as the dense middle. Under AMD-011 the cell vector stays in raw disk fractions -- the
    unit of the un-normalised alphabet -- so a flat cell still reads as flat instead of
    being stretched into a shape it does not have. ``normalise=False`` matches raw
    fractions on both sides, which is the clustering behaviour §9's normalisation fixes.
    """
    table = _table(options, grid.cell_w, grid.cell_h)
    reference = table.normalised if options.normalise else table.raw
    flat = _ink_vectors(grid, options.invert).reshape(-1, CIRCLES)
    squared = (reference * reference).sum(axis=1)[None, :]
    distance = squared - np.float32(2.0) * (flat @ reference.T)
    return np.argmin(distance, axis=1).reshape(grid.rows, grid.cols)


def _cell_ink(
    grid: CellGrid, palette: Palette | None, options: GlyphShapeOptions
) -> np.ndarray:
    """Return the (4,) or (rows, cols, 4) RGBA ink of every cell: fg, or the cell colour.

    A cell whose palette colour is the paper itself (a distance below ``_INK_TOLERANCE``)
    falls back to ``fg``: a glyph never disappears into an opaque background because its
    cell happens to share the paper's colour. On a paper with alpha < 1 (Lot R4,
    ``bg="transparent"``) no palette colour is invisible on it, so the fallback never
    fires and every cell keeps its own colour.
    """
    fg = _parse_colour(options.fg)
    if options.mode != "fg_colour" or palette is None:
        return fg
    cells = np.ascontiguousarray(
        np.asarray(palette, dtype=np.float32)[np.asarray(grid.index, np.intp), :3],
        dtype=np.float32,
    )
    ink = np.concatenate(
        [cells, np.ones(cells.shape[:2] + (1,), dtype=np.float32)], axis=-1
    )
    paper = _parse_colour(options.bg)
    if paper[3] < 1.0:
        return ink
    hidden = np.abs(cells - paper[:3]).max(axis=-1) < _INK_TOLERANCE
    if not bool(hidden.any()):
        return ink
    return np.ascontiguousarray(np.where(hidden[..., None], fg, ink), dtype=np.float32)


def _blend(paper: np.ndarray, ink: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """Composite glyph ink over paper (Porter-Duff over), straight alpha out.

    Same contract as glyph_ramp._blend: ``src_a = coverage * ink_alpha``,
    ``out_a = src_a + paper_a * (1 - src_a)``, premultiplied colour unpremultiplied at
    the end, so a glyph on a transparent paper keeps its own colour with no halo.
    ``paper`` is a (4,) row broadcast over the ``ink`` (n, 4) cells of one group.
    """
    paper = np.broadcast_to(paper, ink.shape)
    weight = mask[None, :, :, None]
    src_a = ink[:, None, None, 3:4] * weight
    dst_a = paper[:, None, None, 3:4]
    alpha = src_a + dst_a * (1.0 - src_a)
    rgb_pre = (ink[:, None, None, :3] * src_a
               + paper[:, None, None, :3] * dst_a * (1.0 - src_a))
    return np.concatenate([rgb_pre / np.maximum(alpha, np.float32(_EPSILON)), alpha], axis=-1)


def _frame(
    grid: CellGrid, palette: Palette | None, options: GlyphShapeOptions
) -> np.ndarray:
    """Return the (rows*cell_h, cols*cell_w, C) float32 frame of one glyph_shape render.

    With an opaque paper, an opaque ink and no grid alpha the frame is the historical
    3-channel one, bit for bit: ``mono`` ink is one colour for the whole frame, so its
    glyphs composite with a single scalar mask (``bg + mask * (fg - bg)`` broadcast over
    every cell of a group at once, which is what keeps a 1024-square render inside its
    budget), and only ``fg_colour`` builds the per-cell ink block. As soon as the paper
    or the ink carries alpha, or the grid brings per-cell coverage (Lot R4), the frame
    is 4-channel straight alpha, composited Porter-Duff over and modulated by
    ``grid.alpha``.
    """
    index = _assignments(grid, options)
    ink, paper = _cell_ink(grid, palette, options), _parse_colour(options.bg)
    want_alpha = bool(paper[3] < 1.0 or ink[..., 3].min() < 1.0 or grid.alpha is not None)
    channels = 4 if want_alpha else 3
    frame = np.empty((grid.rows * grid.cell_h, grid.cols * grid.cell_w, channels),
                     dtype=np.float32)
    view = frame.reshape(grid.rows, grid.cell_h, grid.cols, grid.cell_w, channels)
    view[...] = paper if want_alpha else paper[:3]
    per_cell = ink.ndim == 3
    for value, cells in enumerate(_groups(index, len(options.alphabet))):
        if cells.size == 0:
            continue
        rows, cols = np.divmod(cells, grid.cols)
        mask = _glyph_mask(options.alphabet[value], options.font, grid.cell_w, grid.cell_h)
        if want_alpha:
            cell_ink = ink[rows, cols] if per_cell else ink[None, :]
            view[rows, :, cols, :, :] = _blend(paper, cell_ink, mask)
        elif per_cell:
            view[rows, :, cols, :, :] = paper[:3] + mask[None, :, :, None] * (
                ink[rows, cols][:, None, None, :3] - paper[:3]
            )
        else:
            view[rows, :, cols, :, :] = paper[:3] + mask[None, :, :, None] * (ink[:3] - paper[:3])
    if want_alpha and grid.alpha is not None:
        _apply_cell_alpha(view, grid)
    return np.ascontiguousarray(frame, dtype=np.float32)


def register_glyph_shape_renderer() -> CellRenderer:
    """Register the GlyphShapeRenderer under "glyph_shape" and return it."""
    return register_renderer(GlyphShapeRenderer())


register_glyph_shape_renderer()
