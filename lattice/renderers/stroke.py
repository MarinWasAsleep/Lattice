"""The StrokeRenderer: a ribbon along the ink's ridge, filled with lit bands (§A.7, §A.8).

``stroke`` does not dither either. It takes the already-quantised ``CellGrid``, traces one
polyline down the image — the ridge of its ink, which is the construction ``placed``'s ``path``
geometry already uses — and strokes it as a ribbon of half-width ``width``, filled with ``bands``
concentric slabs. Each slab is shaded by ``lattice.stroke.band_shading``, whose highlight follows
the direction of the segment it wraps, so the mark reads as a lit cylinder: dark along one edge,
bright near the other, with the specular flash on band 33 of 40 rather than in the middle. The
document's two paragraphs are §A.7 (the ribbon: width profile, dash type, dot profile) and §A.8
(the bands and their cylinder shading).

The canvas is exactly ``grid.cols * cell_w`` by ``grid.rows * cell_h`` pixels and the grid arrives
on whole cells, like ``pixel``, ``glyph_ramp`` and ``placed``. The output holds one colour: the
declared ``base_colour`` multiplied by each band's factor, clipped to [0, 1], over the declared
``bg``. There is no palette colour in it, and no random draw either — the geometry is a pure
function of the grid and the options, so two renders of one grid are byte-identical and
``seed`` has nothing to seed, which is why this renderer has no seed option.

``consumes()`` claims ``luma`` alone, which is the one grid field this renderer reads: no palette
entry and no cell index enters the drawing (the colour is ``base_colour``, not the cell's), and
the ridge the stroke follows is the ink, i.e. ``luma``, through ``placed``'s own ``_ink_path`` —
copied nowhere, imported, so the two geometries cannot drift. An index-derived ridge would not be
a substitute: a dithered palette carries a handful of levels, so every per-row maximum ties and an
argmax ridge collapses onto the left edge of the canvas (measured on the committed baseline
source: pinned at x = 2 px, against the luma ridge's 198 px to 40 px sweep).

Two limitations are inherited and real. The ridge is per row: a row whose cells all carry no ink
is skipped, and a flat image whose rows all peak in the same column gives a straight line, which
is a straight ribbon. And ``layout()`` reports an axis-aligned box per band segment, because
``GlyphPlacement`` carries no rotation and no polygon: an SVG export therefore approximates a
turned band by its bounding box, which keeps one ``<text>`` per segment and leaves
``lattice/svg.py`` untouched (§3, §11).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from PIL import Image as PILImage
from PIL import ImageDraw

from lattice import color
from lattice.cell import CellGrid, CellRenderer, RenderStyle, register_renderer
from lattice.renderers.glyph_ramp import GlyphPlacement
from lattice.renderers.placed import _ink_path  # the ridge's one home: imported, not copied
from lattice.stroke import (
    COLOUR_TYPES,
    DOT_TYPES,
    LINE_TYPES,
    PROFILES,
    band_shading,
    dot_profile,
    line_type,
    ribbon,
    width_profile,
)
from lattice.types import Palette

NAME = "stroke"
CELL_ASPECT = 1.0
BAND_CHARACTER = "█"
DEFAULT_BASE_COLOUR = "#c0c0c0"
DEFAULT_BG = "#000000"
DEFAULT_BANDS = 40
DEFAULT_LIGHT_DIRECTION = 135.0
DEFAULT_WIDTH = 8.0
BANDS_BOUNDS = (2, 100)
LIGHT_BOUNDS = (0.0, 360.0)
WIDTH_BOUNDS = (1.0, 64.0)
DEFAULT_COLOUR_TYPE = "lit"
COLOUR_NAMES = {"lit": 0, "cylinder": 3}
"""The two colour types of §A.8 under the names the ``colour_type`` option stores."""
TAPER = 0.25
"""The far end of a taper, as a fraction of ``width``: there is no second width option."""
SWING_AMPLITUDE = 0.5
"""A dash type's swing, as a fraction of ``width``: there is no amplitude option either."""
SWING_PERIOD = 8.0
"""A dash type's period, in path samples."""
_HEX_DIGITS = frozenset("0123456789abcdef")
_ALPHA_EPS = 1e-4
TRANSPARENT = "transparent"


@dataclass(frozen=True)
class StrokeOptions:
    """Validated options of one stroke render (§A.7, §A.8); there is no seed to declare."""

    bands: int = DEFAULT_BANDS
    light_direction: float = DEFAULT_LIGHT_DIRECTION
    colour_type: int = 0
    light_effect: bool = True
    base_colour: str = DEFAULT_BASE_COLOUR
    bg: str = DEFAULT_BG
    width: float = DEFAULT_WIDTH
    profile: str = "constant"
    line_type: int = 0
    dot_type: int = 0


@dataclass(frozen=True)
class Band:
    """One drawn band segment: its quad in the image frame and its shaded colour."""

    polygon: tuple[tuple[float, float], ...]
    colour: tuple[int, int, int]


class StrokeRenderer:
    """Stroke the ridge of the ink as a banded ribbon: one lit cylinder per stroke."""

    name = NAME
    _handles_grid_alpha = True

    def cell_aspect(self) -> float:
        """Return 1.0: a cell is as wide as it is high, so the canvas is the grid's pixels."""
        return CELL_ASPECT

    def subgrid(self) -> tuple[int, int]:
        """Return (1, 1): the ridge is traced per row of cells, with no sub-points."""
        return (1, 1)

    def consumes(self) -> frozenset[str]:
        """Return {"luma"}: the ink whose ridge the stroke follows (module docstring)."""
        return frozenset({"luma"})

    def render(self, grid: CellGrid, palette: Palette, style: RenderStyle) -> PILImage.Image:
        """Rasterise the stroke of grid into an image of the exact grid geometry."""
        return _frame(grid, _read_options(style))

    def render_frame(self, grid: CellGrid, palette: Palette, style: RenderStyle) -> np.ndarray:
        """Return the unrounded frame, float32 in [0, 1].

        Three channels over an opaque paper without per-cell alpha (the historical frame);
        four straight-alpha channels as soon as the paper is transparent or the grid
        carries alpha.
        """
        frame = _frame(grid, _read_options(style))
        if frame.mode == "RGBA":
            return color.to_float_rgba(frame)
        return color.to_float(frame)

    def layout(
        self, grid: CellGrid, palette: Palette | None = None, style: RenderStyle | None = None
    ) -> list[GlyphPlacement]:
        """Return one placed band segment per drawn segment, as §3 and §11's six fields.

        The box is the axis-aligned one the quad spans, ``GlyphPlacement`` carrying no rotation
        (module docstring); the fill is the band's shaded colour and the paper the declared bg.
        ``palette`` is accepted and unused: no cell colour enters a stroke, so the export does
        not need one either.
        """
        if isinstance(palette, RenderStyle):
            palette, style = None, palette
        if style is None:
            raise TypeError("layout() needs a RenderStyle: layout(grid, palette, style)")
        options = _read_options(style)
        paper = options.bg.strip().lower()
        return [_placed(band, paper) for band in _bands(grid, options)]


def ridge_path(grid: CellGrid) -> np.ndarray:
    """Return the polyline the stroke follows: the ridge of the image's ink (§A.5's geometry).

    This is ``placed``'s construction, imported rather than copied: per row the column of highest
    luma, averaged twice with a three-point window, with a row that carries no ink skipped.
    """
    return _ink_path(grid)


def _placed(band: Band, paper: str) -> GlyphPlacement:
    """Return one band segment as a glyph box: its bounding box, its colour and its paper."""
    xs = [point[0] for point in band.polygon]
    ys = [point[1] for point in band.polygon]
    left, top = min(xs), min(ys)
    return GlyphPlacement(
        BAND_CHARACTER,
        float(left),
        float(top),
        float(max(xs) - left),
        float(max(ys) - top),
        _hex(band.colour),
        paper,
    )


def _read_options(style: RenderStyle) -> StrokeOptions:
    """Validate style.options into typed options; unknown keys are ignored (§6)."""
    raw = dict(style.options)
    profile = raw.get("profile", "constant")
    if profile not in PROFILES:
        raise ValueError(f"stroke profile must be one of {PROFILES}, got {profile!r}")
    light_effect = raw.get("light_effect", True)
    if not isinstance(light_effect, bool):
        raise ValueError(f"stroke light_effect must be a boolean, got {light_effect!r}")
    return StrokeOptions(
        bands=_integer(raw, "bands", DEFAULT_BANDS, BANDS_BOUNDS),
        light_direction=_number(raw, "light_direction", DEFAULT_LIGHT_DIRECTION, LIGHT_BOUNDS),
        colour_type=_colour_type(raw),
        light_effect=light_effect,
        base_colour=_colour(raw, "base_colour", DEFAULT_BASE_COLOUR),
        bg=_colour(raw, "bg", DEFAULT_BG),
        width=_number(raw, "width", DEFAULT_WIDTH, WIDTH_BOUNDS),
        profile=str(profile),
        line_type=_integer(raw, "line_type", 0, (0, len(LINE_TYPES) - 1)),
        dot_type=_integer(raw, "dot_type", 0, (0, len(DOT_TYPES) - 1)),
    )


def _colour_type(raw: dict) -> int:
    """Return the colour type as 0 or 3, from either its name or its printed number."""
    value = raw.get("colour_type", DEFAULT_COLOUR_TYPE)
    if isinstance(value, str) and value in COLOUR_NAMES:
        return COLOUR_NAMES[value]
    if isinstance(value, int) and not isinstance(value, bool) and value in COLOUR_TYPES:
        return int(value)
    raise ValueError(
        f"stroke colour_type must be one of {tuple(COLOUR_NAMES)} or {COLOUR_TYPES}, "
        f"got {value!r}"
    )


def _number(raw: dict, key: str, default: float, bounds: tuple[float, float]) -> float:
    """Return one float option, rejected when it leaves its declared range."""
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"stroke {key} must be a number, got {value!r}")
    if not math.isfinite(float(value)):
        raise ValueError(f"stroke {key} must be finite, got {value!r}")
    low, high = bounds
    if not low <= float(value) <= high:
        raise ValueError(f"stroke {key} must be in [{low}, {high}], got {value!r}")
    return float(value)


def _integer(raw: dict, key: str, default: int, bounds: tuple[int, int]) -> int:
    """Return one integer option, rejected when it is not a whole number inside its range."""
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"stroke {key} must be an integer, got {value!r}")
    low, high = bounds
    if not low <= int(value) <= high:
        raise ValueError(f"stroke {key} must be in [{low}, {high}], got {value!r}")
    return int(value)


def _colour(raw: dict, key: str, default: str) -> str:
    """Return one colour option, rejected unless it is a colour this key accepts.

    ``bg`` accepts #rrggbb, #rrggbbaa and 'transparent'; every other colour option
    (``base_colour``) stays a plain opaque #rrggbb, since a shaded band has no alpha.
    """
    value = raw.get(key, default)
    valid = _is_colour(value) if key == "bg" else (
        isinstance(value, str) and _hex_digits(value) is not None)
    if not isinstance(value, str) or not valid:
        allowed = "#rrggbb, #rrggbbaa or 'transparent'" if key == "bg" else "#rrggbb"
        raise ValueError(f"stroke {key} must be {allowed}, got {value!r}")
    return value


def _is_colour(value: str) -> bool:
    """Return True for #rrggbb, #rrggbbaa or 'transparent'."""
    if value.strip().lower() == TRANSPARENT:
        return True
    digits = value.strip().lower().lstrip("#")
    return len(digits) in (6, 8) and _HEX_DIGITS.issuperset(digits)


def _hex_digits(value: str) -> str | None:
    """Return the six hex digits of a #rrggbb colour, or None for anything else."""
    digits = value.strip().lower().lstrip("#")
    return digits if len(digits) == 6 and _HEX_DIGITS.issuperset(digits) else None


def _parse(value: str) -> np.ndarray:
    """Return one #rrggbb, #rrggbbaa or 'transparent' colour as float32 (4,) RGBA."""
    text = value.strip().lower()
    if text == TRANSPARENT:
        return np.zeros(4, dtype=np.float32)
    digits = text.lstrip("#")
    if len(digits) not in (6, 8) or not _HEX_DIGITS.issuperset(digits):
        raise ValueError(
            f"stroke colour must be #rrggbb, #rrggbbaa or 'transparent', got {value!r}")
    channels = [int(digits[at : at + 2], 16) / 255.0 for at in (0, 2, 4)]
    alpha = int(digits[6:8], 16) / 255.0 if len(digits) == 8 else 1.0
    return np.asarray([*channels, alpha], dtype=np.float32)


def _rgba_mode(bg: np.ndarray, grid: CellGrid) -> bool:
    """Return True when the frame must carry alpha: bg transparency or per-cell alpha."""
    return bool(bg[3] < 1.0 or grid.alpha is not None)


def _rgb8(row: np.ndarray) -> tuple[int, int, int]:
    """Return one float32 sRGB row as three bytes, rounded half up like color.to_rgb8."""
    values = np.floor(np.clip(np.asarray(row, dtype=np.float32), 0.0, 1.0) * 255.0 + 0.5)
    return (int(values[0]), int(values[1]), int(values[2]))


def _rgba8(row: np.ndarray) -> tuple[int, int, int, int]:
    """Return one float32 RGBA row as four bytes, rounded half up like color.to_rgba8."""
    values = np.floor(np.clip(np.asarray(row, dtype=np.float32), 0.0, 1.0) * 255.0 + 0.5)
    return (int(values[0]), int(values[1]), int(values[2]), int(values[3]))


def _hex(rgb: tuple[int, int, int]) -> str:
    """Return one byte triple as "#rrggbb"."""
    return f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"


def _canvas(grid: CellGrid) -> tuple[int, int]:
    """Return the (width, height) in pixels of the frame this renderer must produce."""
    return grid.cols * grid.cell_w, grid.rows * grid.cell_h


def _shaded(base: np.ndarray, factor: float) -> tuple[int, int, int]:
    """Return one band's colour: the base colour times its factor, clipped to [0, 1]."""
    values = np.floor(np.clip(base * np.float32(factor), 0.0, 1.0) * 255.0 + 0.5)
    return (int(values[0]), int(values[1]), int(values[2]))


def _bands(grid: CellGrid, options: StrokeOptions) -> list[Band]:
    """Return every drawn band segment of one stroke, in drawing order (module docstring).

    A band segment is drawn when its quad has a non-zero area, its bounding box still touches
    the canvas and its centre is not on a transparent cell: nothing is clamped to the border,
    so ``layout()`` never places a box nobody drew, and a hole carries no ribbon.
    """
    path = ridge_path(grid)
    if path.shape[0] < 2:
        return []
    points = _swung(path, options)
    left, right = ribbon(points, _half_widths(points.shape[0], options))
    base = _parse(options.base_colour)
    canvas = _canvas(grid)
    drawn: list[Band] = []
    for segment in range(left.shape[0]):
        factors = band_shading(
            options.bands,
            options.light_direction,
            options.colour_type,
            options.light_effect,
            direction=_direction(points, segment),
        )
        for band in range(options.bands):
            quad = _quad(left[segment], right[segment], band, options.bands)
            if not _touches(quad, canvas):
                continue
            if _quad_alpha(grid, quad) <= _ALPHA_EPS:
                continue
            drawn.append(Band(quad, _shaded(base, float(factors[band]))))
    return drawn


def _quad_alpha(grid: CellGrid, quad: tuple[tuple[float, float], ...]) -> float:
    """Return the alpha of the cell under a quad's centre; 1 without a coverage plane.

    A band segment whose centre falls on a hole is not drawn at all, so neither the
    raster nor ``layout()`` puts a segment in a transparent region.
    """
    if grid.alpha is None:
        return 1.0
    x = sum(point[0] for point in quad) / len(quad)
    y = sum(point[1] for point in quad) / len(quad)
    col = min(grid.cols - 1, max(0, int(x // grid.cell_w)))
    row = min(grid.rows - 1, max(0, int(y // grid.cell_h)))
    plane = np.asarray(grid.alpha, dtype=np.float32).reshape(grid.rows, grid.cols)
    return float(plane[row, col])


def _swung(path: np.ndarray, options: StrokeOptions) -> np.ndarray:
    """Return the centreline moved perpendicular by the dash type's swing at every sample."""
    if options.line_type == 0:
        return path
    count = path.shape[0]
    amplitude = options.width * SWING_AMPLITUDE
    swing = np.asarray(
        [line_type(options.line_type, at, count, amplitude, SWING_PERIOD) for at in range(count)],
        dtype=np.float64,
    )
    return path + _normals(path) * swing[:, None]


def _normals(path: np.ndarray) -> np.ndarray:
    """Return the unit normal of the polyline at every sample, from its central differences."""
    tangent_x = np.gradient(path[:, 0])
    tangent_y = np.gradient(path[:, 1])
    length = np.hypot(tangent_x, tangent_y)
    safe = np.where(length > 0.0, length, 1.0)
    return np.stack([tangent_y / safe, -tangent_x / safe], axis=1)


def _half_widths(count: int, options: StrokeOptions) -> np.ndarray:
    """Return the half-width of every sample: width, times the profile, then the dot profile."""
    profile = width_profile(options.profile, count, options.width, options.width * TAPER)
    dot = np.asarray(
        [dot_profile(options.dot_type, at, count) for at in range(count)], dtype=np.float64
    )
    return np.ascontiguousarray(profile * dot)


def _direction(path: np.ndarray, segment: int) -> tuple[float, float]:
    """Return the (dx, dy) of one segment, or rightwards when the segment has no extent."""
    delta = path[segment + 1] - path[segment]
    if delta[0] == 0.0 and delta[1] == 0.0:
        return (1.0, 0.0)
    return (float(delta[0]), float(delta[1]))


def _quad(
    left: np.ndarray, right: np.ndarray, band: int, bands: int
) -> tuple[tuple[float, float], ...]:
    """Return one band's quad between the two offset polylines of one segment.

    Band c spans the fractions ``c/bands`` and ``(c+1)/bands`` of the way from the -normal edge
    (``right``, band 0, the darkest one) to the +normal edge (``left``), which is exactly the v
    the shading samples, so the ribbon shows the ramp along its thickness.
    """
    low, high = band / bands, (band + 1) / bands
    return (
        _mix(right[0], left[0], low),
        _mix(right[1], left[1], low),
        _mix(right[1], left[1], high),
        _mix(right[0], left[0], high),
    )


def _mix(start: np.ndarray, end: np.ndarray, ratio: float) -> tuple[float, float]:
    """Return the point ``start + ratio * (end - start)`` as a float pair."""
    return (
        float(start[0] + (end[0] - start[0]) * ratio),
        float(start[1] + (end[1] - start[1]) * ratio),
    )


def _touches(quad: tuple[tuple[float, float], ...], canvas: tuple[int, int]) -> bool:
    """Return True when a quad has an area and its bounding box overlaps the canvas."""
    xs = [point[0] for point in quad]
    ys = [point[1] for point in quad]
    left, right, top, bottom = min(xs), max(xs), min(ys), max(ys)
    width, height = canvas
    if right - left <= 0.0 or bottom - top <= 0.0:
        return False
    return right > 0.0 and left < width and bottom > 0.0 and top < height


def _frame(grid: CellGrid, options: StrokeOptions) -> PILImage.Image:
    """Return the (rows*cell_h, cols*cell_w) image of one stroke render.

    An opaque paper without per-cell alpha keeps the historical RGB canvas, byte for byte.
    A transparent or semi-transparent paper, or a grid carrying alpha, is drawn on an RGBA
    canvas whose ink stays fully opaque and whose paper keeps its own alpha; the per-cell
    alpha then masks both, so a transparent cell carries no ribbon and no paper.
    """
    width, height = _canvas(grid)
    if width < 1 or height < 1:
        raise ValueError(f"stroke needs a non-empty canvas, got {width}x{height}")
    bg = _parse(options.bg)
    if not _rgba_mode(bg, grid):
        canvas = PILImage.new("RGB", (width, height), _rgb8(bg))
        draw = ImageDraw.Draw(canvas)
        for band in _bands(grid, options):
            draw.polygon([(x, y) for x, y in band.polygon], fill=band.colour)
        return canvas
    canvas = PILImage.new("RGBA", (width, height), _rgba8(bg))
    draw = ImageDraw.Draw(canvas)
    for band in _bands(grid, options):
        red, green, blue = band.colour
        draw.polygon([(x, y) for x, y in band.polygon], fill=(red, green, blue, 255))
    return _masked(canvas, grid)


def _masked(canvas: PILImage.Image, grid: CellGrid) -> PILImage.Image:
    """Multiply an RGBA canvas's alpha by the grid's per-cell alpha and clear hidden pixels."""
    if grid.alpha is None:
        return canvas
    array = np.asarray(canvas, dtype=np.float32) / 255.0
    plane = np.asarray(grid.alpha, dtype=np.float32).reshape(grid.rows, grid.cols)
    upscaled = np.repeat(np.repeat(plane, grid.cell_h, axis=0), grid.cell_w, axis=1)
    cell_alpha = np.ascontiguousarray(upscaled[: array.shape[0], : array.shape[1]], np.float32)
    hidden = cell_alpha <= _ALPHA_EPS
    array[:, :, 3] *= np.where(hidden, np.float32(0.0), cell_alpha)
    array[:, :, :3][array[:, :, 3] <= _ALPHA_EPS] = 0.0
    return PILImage.fromarray(np.ascontiguousarray(color.to_rgba8(array)), "RGBA")


def register_stroke_renderer() -> CellRenderer:
    """Register the StrokeRenderer under "stroke" and return it."""
    return register_renderer(StrokeRenderer())


register_stroke_renderer()
