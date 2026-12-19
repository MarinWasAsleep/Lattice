"""The bitmask renderer family: braille, sextant, quadrant, half_block (§9).

One code path, four geometries. The sub-point decision belongs to the
dithering algorithm, run by the pipeline at subgrid resolution (S3): each
renderer packs ``grid.subindex`` into one block character per cell.

Codepoint ranges (E1, see NOTES in the card):

- ``braille`` 2x4: U+2800 + an 8-dot bitmask; all 256 patterns are assigned.
- ``sextant`` 2x3: U+1FB00..U+1FB3B (Unicode 13.0 BLOCK SEXTANT-*) plus U+0020
  and U+2588 FULL BLOCK. Dots are row-major: 1=top-left, 2=top-right,
  3=middle-left, 4=middle-right, 5=bottom-left, 6=bottom-right. The block
  cannot express four patterns: empty -> U+0020, all six dots -> U+2588, and
  the two solid columns {1,3,5} / {2,4,6} -> the documented 3-dot
  approximations U+1FB06 and U+1FB0A (upper two-thirds blocks, E1).
- ``quadrant`` 2x2: U+2596..U+259F (Unicode 15.1 quadrant names) plus the
  exact half/full blocks U+2580, U+2584, U+2588, U+258C, U+2590 and U+0020.
- ``half_block`` 1x2: U+2580, U+2584, U+2588 and U+0020 (background).

The four geometries are four registered renderers sharing this class: the
pipeline derives the sub-point resolution from ``subgrid()`` before it ever
sees a style (pipeline.py §5 step 6), so the geometry cannot be a style
option. Options: ``threshold`` (0..1, default 0.5), ``fg``/``bg`` (``#rrggbb``
hex colours), ``mode`` and ``invert``. There is no ``dither`` option (removed,
H11/S3): an unknown option in the style is ignored.

``mode="mono"`` (the default, and byte for byte the historical output) paints
every dot in ``fg``; ``mode="fg_colour"`` paints each cell's dots in its own
palette entry, so a dither reads as colour rather than as a tone — falling back
to the lit sub-points, then to ``fg``, for a cell whose own colour is the paper
itself. ``invert`` flips which sub-points carry ink, which is what a dark canvas
(``bg="#0B0B0C"``) needs: the bright sub-points light up dots instead of the
dark ones.

``bg`` and ``fg`` accept ``#rrggbb``, ``#rrggbbaa`` and ``"transparent"`` (Lot R4):
with a transparent or semi-transparent paper, or a ``grid.alpha`` coverage plane,
``render_frame`` returns a 4-channel straight-alpha frame: each lit dot is composited
over the paper Porter-Duff style, the whole cell is then modulated by its
``grid.alpha``, and a cell at or below the coverage epsilon is a full hole
(0, 0, 0, 0). With an opaque paper and no grid alpha the frame stays the historical
3-channel one, bit for bit.
"""

from __future__ import annotations

import re
from typing import Final

import numpy as np
from PIL import Image as PILImage

from lattice import color
from lattice.cell import CellGrid, CellRenderer, RenderStyle, register_renderer
from lattice.renderers.glyph_ramp import _CELL_ALPHA_EPS, _apply_cell_alpha
from lattice.types import Palette

_HEX_COLOUR = re.compile(r"#[0-9a-fA-F]{6}\Z")
_HEX_COLOUR_ALPHA = re.compile(r"#[0-9a-fA-F]{8}")
TRANSPARENT = "transparent"
_EPSILON = 1e-6
MODES: Final = ("mono", "fg_colour")
_GEOMETRY_ORDER: Final = ("braille", "sextant", "quadrant", "half_block")
# Two colours this close are the same colour: an ink that near the paper is invisible.
_INK_TOLERANCE: Final = 1e-3

# Sub-point k is ordered y-major, x-minor: k = y * sx + x, matching the
# pipeline's subindex packing and its default k-point stencil (S3).
_BRAILLE_DOT_BITS: Final = (0x01, 0x08, 0x02, 0x10, 0x04, 0x20, 0x40, 0x80)
_BRAILLE_BASE: Final = 0x2800
# Sextant: mask bit k = dot k+1, row-major (1=top-left, 2=top-right,
# 3=middle-left, 4=middle-right, 5=bottom-left, 6=bottom-right), built from
# the Unicode BLOCK SEXTANT-* names (L8 FIX: the previous table was
# column-major and transposed 54 of 60 patterns). The block lacks empty, full
# and the two solid columns {1,3,5}/{2,4,6}: empty -> U+0020, full -> U+2588,
# the columns -> the documented 3-dot approximations U+1FB06 (SEXTANT-123)
# and U+1FB0A (SEXTANT-124), never a 2-dot glyph that drops a dot (E1).
_SEXTANT_CODEPOINTS: Final = (
    0x0020, 0x1FB00, 0x1FB01, 0x1FB02,
    0x1FB03, 0x1FB04, 0x1FB05, 0x1FB06,
    0x1FB07, 0x1FB08, 0x1FB09, 0x1FB0A,
    0x1FB0B, 0x1FB0C, 0x1FB0D, 0x1FB0E,
    0x1FB0F, 0x1FB10, 0x1FB11, 0x1FB12,
    0x1FB13, 0x1FB06, 0x1FB14, 0x1FB15,
    0x1FB16, 0x1FB17, 0x1FB18, 0x1FB19,
    0x1FB1A, 0x1FB1B, 0x1FB1C, 0x1FB1D,
    0x1FB1E, 0x1FB1F, 0x1FB20, 0x1FB21,
    0x1FB22, 0x1FB23, 0x1FB24, 0x1FB25,
    0x1FB26, 0x1FB27, 0x1FB0A, 0x1FB28,
    0x1FB29, 0x1FB2A, 0x1FB2B, 0x1FB2C,
    0x1FB2D, 0x1FB2E, 0x1FB2F, 0x1FB30,
    0x1FB31, 0x1FB32, 0x1FB33, 0x1FB34,
    0x1FB35, 0x1FB36, 0x1FB37, 0x1FB38,
    0x1FB39, 0x1FB3A, 0x1FB3B, 0x2588,
)
_QUADRANT_CODEPOINTS: Final = (
    0x0020, 0x2598, 0x259D, 0x2580, 0x2596, 0x258C, 0x259E, 0x259B,
    0x2597, 0x259A, 0x2590, 0x259C, 0x2584, 0x2599, 0x259F, 0x2588,
)
_HALF_BLOCK_CODEPOINTS: Final = (0x0020, 0x2580, 0x2584, 0x2588)

_GEOMETRIES: Final = {
    "braille": (2, 4, _BRAILLE_DOT_BITS, _BRAILLE_BASE),
    "sextant": (2, 3, _SEXTANT_CODEPOINTS, None),
    "quadrant": (2, 2, _QUADRANT_CODEPOINTS, None),
    "half_block": (1, 2, _HALF_BLOCK_CODEPOINTS, None),
}

_THRESHOLD = "threshold"
_FG = "fg"
_BG = "bg"
_MODE = "mode"
_INVERT = "invert"
_DEFAULTS: Final = {
    "threshold": 0.5,
    "fg": "#000000",
    "bg": "#ffffff",
    "mode": "mono",
    "invert": False,
}


class BitmaskRenderer:
    """Pack sub-point palette decisions into one block character per cell."""

    # Lot R4: this renderer composites grid.alpha itself (premultiplied over, then
    # unpremultiplied), so the pipeline must not multiply the alpha a second time.
    _handles_grid_alpha = True

    def __init__(self, geometry: str) -> None:
        """Store the geometry; raise ValueError on an unknown geometry name."""
        if geometry not in _GEOMETRIES:
            raise ValueError(f"unknown bitmask geometry: {geometry!r}")
        self._geometry = geometry
        self.name = geometry
        self._sx, self._sy = (
            int(value) for value in _GEOMETRIES[geometry][:2]
        )

    def cell_aspect(self) -> float:
        """Return sx / sy: width dots over height dots of one cell."""
        return self._sx / self._sy

    def subgrid(self) -> tuple[int, int]:
        """Return the (sx, sy) sub-point grid of this geometry (S3)."""
        return (self._sx, self._sy)

    def consumes(self) -> frozenset[str]:
        """Return {"subindex", "index"}: the sub-point decisions, and the colour per cell."""
        return frozenset({"subindex", "index"})

    def codepoints(self, grid: CellGrid, palette: Palette, style: RenderStyle) -> np.ndarray:
        """Return the (rows, cols) int32 Unicode codepoint of every cell."""
        option = self._options(style)
        bits_or_table, base = _GEOMETRIES[self._geometry][2:]
        dots = self._on_dots(grid, palette, option[_THRESHOLD], option[_INVERT])
        masks = np.zeros((grid.rows, grid.cols), dtype=np.int64)
        if base is not None:
            for k, bit in enumerate(bits_or_table):
                masks |= dots[:, :, k].astype(np.int64) * bit
            return np.ascontiguousarray(base + masks, dtype=np.int32)
        for k in range(self._sx * self._sy):
            masks |= dots[:, :, k].astype(np.int64) << k
        table = np.asarray(bits_or_table, dtype=np.int32)
        return np.ascontiguousarray(np.take(table, masks), dtype=np.int32)

    def _on_dots(
        self, grid: CellGrid, palette: Palette, threshold: float, invert: bool = False
    ) -> np.ndarray:
        """Return the (rows, cols, sx*sy) bool ink mask of the sub-points.

        A sub-point takes ink when its palette entry is darker than ``threshold``; ``invert``
        reads the relative luminance the other way round, so on a dark canvas the bright
        sub-points are the ones that light up.
        """
        if grid.subindex is None:
            raise ValueError(
                f"{self.name!r} needs grid.subindex (S3, subgrid "
                f"{self._sx}x{self._sy}); the pipeline fills it "
                "at sub-point resolution"
            )
        expected = (grid.rows, grid.cols, self._sx * self._sy)
        if grid.subindex.shape != expected:
            raise ValueError(
                f"{self.name!r} expected grid.subindex of shape {expected}, "
                f"got {grid.subindex.shape}"
            )
        linear = color.srgb_to_linear(palette)
        lum = (np.float32(0.2126) * linear[:, 0] + np.float32(0.7152) * linear[:, 1]
               + np.float32(0.0722) * linear[:, 2])
        lum_min, lum_max = float(lum.min()), float(lum.max())
        if lum_max == lum_min:
            # Degenerate palette: no contrast to threshold, so no ink — all
            # paper, matching the pipeline's _coverage_table convention where
            # coverage 0 means no ink (L8 FIX, H11).
            return np.zeros(
                (grid.rows, grid.cols, self._sx * self._sy), dtype=bool
            )
        rel = (lum - lum_min) / (lum_max - lum_min)
        if invert:
            rel = np.float32(1.0) - rel
        return rel[grid.subindex] < np.float32(threshold)

    def render_frame(self, grid: CellGrid, palette: Palette, style: RenderStyle) -> np.ndarray:
        """Return the unrounded frame: (H, W, 3) when opaque, (H, W, 4) straight alpha else.

        The 3-channel path is the historical one, bit for bit: an opaque paper, an
        opaque ink and no grid alpha paint every lit sub-point in its cell's ink over
        the paper. As soon as the paper or the ink is not fully opaque, or the grid
        carries a per-cell alpha plane (Lot R4), the frame is 4-channel: each lit dot
        is composited over the paper Porter-Duff style and the whole cell is then
        modulated by ``grid.alpha`` (a cell at or below the coverage epsilon is a full
        hole, (0, 0, 0, 0)).
        """
        option = self._options(style)
        ink = self._ink_colours(grid, palette, option)
        dots = self._on_dots(grid, palette, option[_THRESHOLD], option[_INVERT])
        paper = _colour_rgba(option[_BG])
        want_alpha = bool(paper[3] < 1.0 or ink[..., 3].min() < 1.0 or grid.alpha is not None)
        channels = 4 if want_alpha else 3
        frame = np.empty(
            (grid.rows * grid.cell_h, grid.cols * grid.cell_w, channels), dtype=np.float32
        )
        blocks = frame.reshape(grid.rows, grid.cell_h, grid.cols, grid.cell_w, channels)
        blocks[...] = paper if want_alpha else paper[:3]
        x_spans = _spans(grid.cell_w, self._sx)
        y_spans = _spans(grid.cell_h, self._sy)
        cell_ink = ink.reshape(grid.rows, grid.cols, 4)
        cell_ink_view = cell_ink[..., :channels].reshape(grid.rows, 1, grid.cols, 1, channels)
        for k in range(self._sx * self._sy):
            if not dots[:, :, k].any():
                continue
            y0, y1 = y_spans[k // self._sx]
            x0, x1 = x_spans[k % self._sx]
            on = dots[:, :, k].reshape(grid.rows, 1, grid.cols, 1, 1)
            patch = blocks[:, y0:y1, :, x0:x1, :]
            if want_alpha:
                painted = _over(paper, cell_ink)
                patch[...] = np.where(on, painted.reshape(grid.rows, 1, grid.cols, 1, 4), patch)
            else:
                patch[...] = np.where(on, cell_ink_view, patch)
        if want_alpha and grid.alpha is not None:
            _apply_cell_alpha(blocks, grid)
        return np.ascontiguousarray(frame, dtype=np.float32)

    def render(self, grid: CellGrid, palette: Palette, style: RenderStyle) -> PILImage.Image:
        """Rasterise the dots into an RGB image, or an RGBA one when alpha is carried."""
        frame = self.render_frame(grid, palette, style)
        if frame.shape[2] == 4:
            return color.to_pil_rgba(color.to_rgba8(frame))
        return color.to_pil(color.to_rgb8(frame))

    def layout(self, grid: CellGrid, palette: Palette, style: RenderStyle) -> list[tuple]:
        """Return one (character, x, y, width, height, fill) per cell (§3).

        A cell whose ``grid.alpha`` coverage is zero emits no character at all (Lot R4).
        """
        option = self._options(style)
        codepoints = self.codepoints(grid, palette, style)
        ink = self._ink_colours(grid, palette, option)
        placed: list[tuple] = []
        for r in range(grid.rows):
            for c in range(grid.cols):
                if grid.alpha is not None and float(grid.alpha[r, c]) <= _CELL_ALPHA_EPS:
                    continue
                placed.append((
                    chr(int(codepoints[r, c])),
                    float(c * grid.cell_w), float(r * grid.cell_h),
                    float(grid.cell_w), float(grid.cell_h),
                    _hex(ink[r, c]) if option[_MODE] == "fg_colour" else option[_FG].lower(),
                ))
        return placed

    def _ink_colours(self, grid: CellGrid, palette: Palette, option: dict) -> np.ndarray:
        """Return the (rows, cols, 4) RGBA ink of every cell: the fg option, or its palette colour.

        In ``fg_colour`` a cell is inked with its own palette entry. A cell whose colour is the
        paper itself would light dots nobody can see, so its ink is read from the sub-points
        that actually carry a dot instead, and ``fg`` takes over only when those match the
        paper too: a lit dot never disappears into the background. On a paper with alpha < 1
        (Lot R4, ``bg="transparent"``) no palette colour is invisible on it, so the fallback
        never fires and every cell keeps its own colour.
        """
        fg = _colour_rgba(option[_FG])
        if option[_MODE] != "fg_colour" or palette is None:
            return np.broadcast_to(fg, (grid.rows, grid.cols, 4)).astype(np.float32)
        rows = np.ascontiguousarray(
            np.asarray(palette, dtype=np.float32)[np.asarray(grid.index, np.intp), :3],
            dtype=np.float32,
        )
        ink = np.concatenate(
            [rows, np.ones(rows.shape[:2] + (1,), dtype=np.float32)], axis=-1
        )
        paper = _colour_rgba(option[_BG])
        if paper[3] < 1.0:
            return np.ascontiguousarray(ink, dtype=np.float32)
        hidden = np.abs(rows - paper[:3]).max(axis=-1) < _INK_TOLERANCE
        if not bool(hidden.any()):
            return np.ascontiguousarray(ink, dtype=np.float32)
        lit = self._lit_colours(grid, palette, option)
        visible = np.abs(lit - paper[:3]).max(axis=-1) >= _INK_TOLERANCE
        fallback_rgb = np.where(visible[:, :, None], lit, fg[:3])
        fallback = np.concatenate(
            [fallback_rgb,
             np.broadcast_to(fg[3:], fallback_rgb.shape[:-1] + (1,)).astype(np.float32)],
            axis=-1,
        )
        return np.ascontiguousarray(np.where(hidden[:, :, None], fallback, ink), dtype=np.float32)

    def _lit_colours(self, grid: CellGrid, palette: Palette, option: dict) -> np.ndarray:
        """Return the mean palette colour of the lit sub-points of every cell.

        A cell with no lit sub-point draws nothing, so ``fg`` fills it in (any colour would do);
        the mean carries the ink a colour dither actually put inside the cell.
        """
        dots = self._on_dots(grid, palette, option[_THRESHOLD], option[_INVERT])
        colours = np.asarray(palette, dtype=np.float32)[np.asarray(grid.subindex, np.intp), :3]
        weight = dots.astype(np.float32)
        count = weight.sum(axis=2)
        mean = (colours * weight[..., None]).sum(axis=2) / np.maximum(
            count, np.float32(1.0)
        )[..., None]
        return np.ascontiguousarray(
            np.where((count > 0)[..., None], mean, _colour(option[_FG])), dtype=np.float32
        )

    def _options(self, style: RenderStyle) -> dict:
        """Return validated threshold/fg/bg/mode/invert; unknown options stay ignored."""
        threshold = float(style.options.get(_THRESHOLD, _DEFAULTS[_THRESHOLD]))
        if not 0.0 <= threshold <= 1.0:
            raise ValueError(
                f"bitmask option {_THRESHOLD!r} must be in [0, 1], got {threshold!r}"
            )
        fg = str(style.options.get(_FG, _DEFAULTS[_FG]))
        bg = str(style.options.get(_BG, _DEFAULTS[_BG]))
        mode = str(style.options.get(_MODE, _DEFAULTS[_MODE]))
        invert = style.options.get(_INVERT, _DEFAULTS[_INVERT])
        if not _valid_colour(fg):
            raise ValueError(
                f"bitmask option {_FG!r} must be #rrggbb, #rrggbbaa or 'transparent', got {fg!r}"
            )
        if not _valid_colour(bg):
            raise ValueError(
                f"bitmask option {_BG!r} must be #rrggbb, #rrggbbaa or 'transparent', got {bg!r}"
            )
        if mode not in MODES:
            raise ValueError(f"bitmask option {_MODE!r} must be one of {MODES}, got {mode!r}")
        if not isinstance(invert, bool):
            raise ValueError(f"bitmask option {_INVERT!r} must be a boolean, got {invert!r}")
        return {_THRESHOLD: threshold, _FG: fg, _BG: bg, _MODE: mode, _INVERT: invert}


def _hex(rgb: np.ndarray) -> str:
    """Format one float32 RGB row as "#rrggbb"."""
    red, green, blue = (int(round(float(value) * 255.0)) for value in np.asarray(rgb)[:3])
    return f"#{red:02x}{green:02x}{blue:02x}"



def _valid_colour(text: str) -> bool:
    """Return True for "#rrggbb", "#rrggbbaa" or "transparent" (Lot R4)."""
    cleaned = text.strip().lower()
    return (cleaned == TRANSPARENT
            or _HEX_COLOUR.fullmatch(cleaned) is not None
            or _HEX_COLOUR_ALPHA.fullmatch(cleaned) is not None)


def _colour_rgba(value: str) -> np.ndarray:
    """Parse "#rrggbb", "#rrggbbaa" or "transparent" into a float32 (4,) RGBA row in [0, 1]."""
    text = value.strip().lower()
    if text == TRANSPARENT:
        return np.zeros(4, dtype=np.float32)
    digits = text.lstrip("#")
    rgb = [int(digits[at : at + 2], 16) / 255.0 for at in (0, 2, 4)]
    alpha = int(digits[6:8], 16) / 255.0 if len(digits) == 8 else 1.0
    return np.asarray([*rgb, alpha], dtype=np.float32)


def _colour(hex_code: str) -> np.ndarray:
    """Parse a colour into a float32 (3,) sRGB row in [0, 1]."""
    return _colour_rgba(hex_code)[:3]


def _over(paper: np.ndarray, ink: np.ndarray) -> np.ndarray:
    """Porter-Duff over of ink (n, 4) straight rows over one paper (4,) row, straight out.

    ``out_a = ink_a + paper_a * (1 - ink_a)`` and the premultiplied colour
    ``ink_rgb * ink_a + paper_rgb * paper_a * (1 - ink_a)`` is unpremultiplied at the
    end, so an opaque dot keeps its own colour and a dot over a transparent paper
    emits exactly its own RGBA, with no halo.
    """
    paper = np.asarray(paper, dtype=np.float32).reshape(4)
    ink = np.asarray(ink, dtype=np.float32).reshape(-1, 4)
    src_a = ink[:, 3:4]
    dst_a = paper[3:4]
    alpha = src_a + dst_a * (1.0 - src_a)
    rgb_pre = ink[:, :3] * src_a + paper[:3] * dst_a * (1.0 - src_a)
    return np.ascontiguousarray(
        np.concatenate([rgb_pre / np.maximum(alpha, np.float32(_EPSILON)), alpha], axis=-1),
        dtype=np.float32,
    )


def _spans(length: int, count: int) -> list[tuple[int, int]]:
    """Split length pixels into count [start, end) spans of at least 1 pixel.

    Identical to pipeline._spans, so the filled bands cover exactly the
    pixels the pipeline averaged into each sub-point (S3).
    """
    edges = [index * length // count for index in range(count + 1)]
    return [(start, min(length, max(start + 1, end)))
            for start, end in zip(edges, edges[1:], strict=False)]


def register_bitmask_renderers() -> tuple[CellRenderer, ...]:
    """Register the four bitmask renderers under their geometry names."""
    return tuple(register_renderer(BitmaskRenderer(geometry))
                 for geometry in _GEOMETRY_ORDER)


register_bitmask_renderers()
