"""The PlacedRenderer: one mark per instance of a placement geometry (§A.1–A.6, D4).

``placed`` does not dither. It takes the already-quantised ``CellGrid`` and places one mark per
instance of a geometry — spiral, brick, weave, phyllotaxis or the path traced by the ink — so the
trame stops being a grid. The geometry is colour-blind: it only says where an instance sits and
how it is turned, and the grid gives the colour, ``palette[grid.index[row, col]]`` for
``row = y // cell_h`` and ``col = x // cell_w`` clamped inside the grid. That split is the whole
point of the module: the same geometry colours itself from the Dither's palette and from the
Glyph's, because neither is asked anything about colour.

The canvas is exactly ``grid.cols * cell_w`` by ``grid.rows * cell_h`` pixels, like ``pixel`` and
``glyph_ramp``, and the geometry receives a pattern of ``cell_w * instance_scale`` by
``cell_h * instance_scale`` pixels, so the corpus spacing — expressed in pattern widths — keeps
its meaning at any pixel size (§3, §A). ``brick`` and ``weave`` position a pattern's top-left
corner (§A.1, §A.2) while ``spiral``, ``phyllotaxis`` and the path place a centre, so this module
shifts the two lattices by half a box and draws every mark as a centred box.

There is no path source in the pipeline and D3 forbids adding one, so the path geometry is built
from the ink: per row, the column of highest luma, averaged by a three-point moving average twice
so the polyline has a usable normal (§A.5 wants tangents, and the per-row maxima alone only ever
point sideways or down). Two limitations are real and intended: a flat image gives a straight
line, and a row whose cells are all black carries no ink and is skipped.

An instance whose whole box would leave the canvas is dropped, never clamped — clamping would pile
instances on the border, and the corpus shifts (brick's slide, weave's ``-2 sizeStep`` translate)
put them there by design. The clip tests the instance box, so a mark turned by a non-multiple of
90° can still overhang it by up to ``(sqrt(2) - 1) / 2`` of the box and the canvas crops that
overhang. Every random draw — weave's quarter turns, ``jitter`` — comes from
``numpy.random.default_rng`` seeded with the style's ``seed`` (default 0), from separate streams:
the renderer never reads a clock nor a global generator, so two renders of one grid are
byte-identical (§3 invariant 2).

The output only ever holds palette colours and the declared background: a turned square or circle
is resampled with NEAREST, never bilinear, so no grey halo is invented along an instance edge and a
placed trame stays a trame. The ``glyph`` shape is the one exception and by nature — a font's
rasterisation is blended, exactly as ``glyph_ramp`` draws it.

``consumes()`` claims ``index`` (colour) and ``luma`` (the ink that traces the path); ``luma`` is
read by the ``path`` geometry only, and the claim is the union over the five geometries because
the contract is per renderer, not per option. ``samples``, ``subindex`` and ``coverage`` are not
read at all.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from functools import lru_cache

import numpy as np
from PIL import Image as PILImage
from PIL import ImageDraw, ImageFont

from lattice import color
from lattice.cell import CellGrid, CellRenderer, RenderStyle, register_renderer
from lattice.placement import Placement, along_path, brick, phyllotaxis, spiral, weave
from lattice.renderers.glyph_ramp import GlyphPlacement
from lattice.types import Palette

NAME = "placed"
CELL_ASPECT = 1.0
PLACEMENTS = ("spiral", "brick", "weave", "phyllotaxis", "path")
SHAPES = ("square", "circle", "glyph")
SQUARE_CHARACTER = "█"
CIRCLE_CHARACTER = "●"
DEFAULT_GLYPH = "●"
DEFAULT_BG = "#000000"
DEFAULT_SEED = 0
BRICK_OFFSET = 50.0
"""The corpus's half-brick slide, in percent of the pattern width (§A.1); no option exposes it."""
SPACING_BOUNDS = (0.0, 20.0)
RING_OFFSET_BOUNDS = (-50.0, 100.0)
PATTERN_OFFSET_BOUNDS = (0.3, 1.5)
INSTANCE_SCALE_BOUNDS = (0.25, 3.0)
JITTER_BOUNDS = (0.0, 0.5)
SEED_BOUNDS = (0, 2**31 - 1)
_SMOOTHING_PASSES = 2
# A rotated square or circle is turned with NEAREST so a placed trame never invents a colour;
# the glyph keeps BILINEAR, because a font's own rasterisation is blended (glyph_ramp too).
_RESAMPLE = {
    "square": PILImage.Resampling.NEAREST,
    "circle": PILImage.Resampling.NEAREST,
    "glyph": PILImage.Resampling.BILINEAR,
}
_JITTER_STREAM = 1
_MASK_CACHE_SIZE = 64
_FONT_CACHE_SIZE = 8
_HEX_DIGITS = frozenset("0123456789abcdef")
_EPSILON = 1e-9
_ALPHA_EPS = 1e-4
TRANSPARENT = "transparent"


@dataclass(frozen=True)
class PlacedOptions:
    """Validated options of one placed render (§A, D4); there is no margin or size option."""

    placement: str = "spiral"
    shape: str = "square"
    glyph: str = DEFAULT_GLYPH
    spacing: float = 0.0
    ring_offset: float = 0.0
    pattern_offset: float = 1.0
    instance_scale: float = 1.0
    jitter: float = 0.0
    keep_upright: bool = False
    bg: str = DEFAULT_BG
    seed: int = DEFAULT_SEED


class PlacedRenderer:
    """Draw one mark per instance of a placement geometry, coloured by the cell it lands on."""

    name = NAME
    _handles_grid_alpha = True

    def cell_aspect(self) -> float:
        """Return 1.0: an instance box is as wide as a cell is wide (§3, §A)."""
        return CELL_ASPECT

    def subgrid(self) -> tuple[int, int]:
        """Return (1, 1): instances are placed on whole cells, with no sub-points."""
        return (1, 1)

    def consumes(self) -> frozenset[str]:
        """Return {"index", "luma"}: index colours each instance, luma traces the path."""
        return frozenset({"index", "luma"})

    def render(self, grid: CellGrid, palette: Palette, style: RenderStyle) -> PILImage.Image:
        """Rasterise the placed instances of grid into an image of the exact grid geometry."""
        frame = self.render_frame(grid, palette, style)
        if frame.shape[2] == 4:
            return color.to_pil_rgba(color.to_rgba8(frame))
        return color.to_pil(color.to_rgb8(frame))

    def render_frame(self, grid: CellGrid, palette: Palette, style: RenderStyle) -> np.ndarray:
        """Return the unrounded frame, float32 in [0, 1].

        Three channels over an opaque paper without per-cell alpha (the historical frame);
        four straight-alpha channels as soon as the paper is transparent or the grid
        carries alpha, the marks being composited in premultiplied space.
        """
        options = _read_options(style)
        bg = _parse_colour(options.bg)
        if not _rgba_mode(bg, grid):
            return _frame_rgb(grid, palette, options, bg)
        return _frame_rgba(grid, palette, options, bg)

    def layout(
        self, grid: CellGrid, palette: Palette | None = None, style: RenderStyle | None = None
    ) -> list[GlyphPlacement]:
        """Return one placed instance per mark: its character, box, palette ink and paper (§3, §11).

        The box is axis-aligned: ``GlyphPlacement`` carries no rotation, so a turned instance is
        exported as the box it was turned in, which is what keeps one ``<text>`` per instance and
        leaves ``lattice/svg.py`` untouched.
        """
        if isinstance(palette, RenderStyle):
            palette, style = None, palette
        if style is None:
            raise TypeError("layout() needs a RenderStyle: layout(grid, palette, style)")
        if palette is None:
            raise ValueError(
                "placed layout needs the palette: the fill of an instance is its cell's colour"
            )
        options = _read_options(style)
        placement = _placement(grid, options)
        colours = _colours(grid, palette, placement)
        character = _character(options)
        box_w, box_h = _box(grid, options)
        paper = options.bg.strip().lower()
        return [
            GlyphPlacement(
                character,
                float(placement.x[at] - box_w / 2.0),
                float(placement.y[at] - box_h / 2.0),
                float(box_w),
                float(box_h),
                _hex(colours[at]),
                paper,
            )
            for at in range(len(placement))
        ]


def placement_for(grid: CellGrid, style: RenderStyle) -> Placement:
    """Return the instances one placed render draws: geometry, jitter, upright, canvas clip."""
    return _placement(grid, _read_options(style))


def _read_options(style: RenderStyle) -> PlacedOptions:
    """Validate style.options into typed options; unknown keys are ignored (§6)."""
    raw = dict(style.options)
    placement = raw.get("placement", "spiral")
    if placement not in PLACEMENTS:
        raise ValueError(f"placed placement must be one of {PLACEMENTS}, got {placement!r}")
    shape = raw.get("shape", "square")
    if shape not in SHAPES:
        raise ValueError(f"placed shape must be one of {SHAPES}, got {shape!r}")
    glyph = raw.get("glyph", DEFAULT_GLYPH)
    if not isinstance(glyph, str) or not glyph.strip():
        raise ValueError(f"placed glyph must be a non-empty string, got {glyph!r}")
    keep_upright = raw.get("keep_upright", False)
    if not isinstance(keep_upright, bool):
        raise ValueError(f"placed keep_upright must be a boolean, got {keep_upright!r}")
    return PlacedOptions(
        placement=str(placement),
        shape=str(shape),
        glyph=glyph,
        spacing=_number(raw, "spacing", 0.0, SPACING_BOUNDS),
        ring_offset=_number(raw, "ring_offset", 0.0, RING_OFFSET_BOUNDS),
        pattern_offset=_number(raw, "pattern_offset", 1.0, PATTERN_OFFSET_BOUNDS),
        instance_scale=_number(raw, "instance_scale", 1.0, INSTANCE_SCALE_BOUNDS),
        jitter=_number(raw, "jitter", 0.0, JITTER_BOUNDS),
        keep_upright=keep_upright,
        bg=_colour(raw, "bg", DEFAULT_BG),
        seed=_seed(raw),
    )


def _number(raw: dict, key: str, default: float, bounds: tuple[float, float]) -> float:
    """Return one float option, rejected when it leaves its declared range."""
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"placed {key} must be a number, got {value!r}")
    if not math.isfinite(float(value)):
        raise ValueError(f"placed {key} must be finite, got {value!r}")
    low, high = bounds
    if not low <= float(value) <= high:
        raise ValueError(f"placed {key} must be in [{low}, {high}], got {value!r}")
    return float(value)


def _seed(raw: dict) -> int:
    """Return the seed option, an integer inside the declared [0, 2**31 - 1] range."""
    value = raw.get("seed", DEFAULT_SEED)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"placed seed must be an integer, got {value!r}")
    low, high = SEED_BOUNDS
    if not low <= value <= high:
        raise ValueError(f"placed seed must be in [{low}, {high}], got {value!r}")
    return int(value)


def _colour(raw: dict, key: str, default: str) -> str:
    """Return one colour option as text, rejected unless it is #rrggbb, #rrggbbaa or transparent."""
    value = raw.get(key, default)
    if not isinstance(value, str) or not _is_colour(value):
        raise ValueError(
            f"placed {key} must be #rrggbb, #rrggbbaa or 'transparent', got {value!r}")
    return value


def _is_colour(value: str) -> bool:
    """Return True for #rrggbb, #rrggbbaa or 'transparent'."""
    if value.strip().lower() == TRANSPARENT:
        return True
    return _hex_digits(value) is not None or _hex8_digits(value) is not None


def _hex_digits(value: str) -> str | None:
    """Return the six hex digits of a #rrggbb colour, or None for anything else."""
    digits = value.strip().lower().lstrip("#")
    return digits if len(digits) == 6 and _HEX_DIGITS.issuperset(digits) else None


def _hex8_digits(value: str) -> str | None:
    """Return the eight hex digits of a #rrggbbaa colour, or None for anything else."""
    digits = value.strip().lower().lstrip("#")
    return digits if len(digits) == 8 and _HEX_DIGITS.issuperset(digits) else None


def _parse_colour(value: str) -> np.ndarray:
    """Return one #rrggbb, #rrggbbaa or 'transparent' colour as float32 (4,) RGBA."""
    text = value.strip().lower()
    if text == TRANSPARENT:
        return np.zeros(4, dtype=np.float32)
    digits = text.lstrip("#")
    if len(digits) not in (6, 8) or not _HEX_DIGITS.issuperset(digits):
        raise ValueError(
            f"placed colour must be #rrggbb, #rrggbbaa or 'transparent', got {value!r}")
    channels = [int(digits[at : at + 2], 16) / 255.0 for at in (0, 2, 4)]
    alpha = int(digits[6:8], 16) / 255.0 if len(digits) == 8 else 1.0
    return np.asarray([*channels, alpha], dtype=np.float32)


def _rgba_mode(bg: np.ndarray, grid: CellGrid) -> bool:
    """Return True when the frame must carry alpha: bg transparency or per-cell alpha."""
    return bool(bg[3] < 1.0 or grid.alpha is not None)


def _canvas(grid: CellGrid) -> tuple[int, int]:
    """Return the (width, height) in pixels of the frame this renderer must produce."""
    return grid.cols * grid.cell_w, grid.rows * grid.cell_h


def _box(grid: CellGrid, options: PlacedOptions) -> tuple[float, float]:
    """Return the (width, height) of one instance box and of the pattern it is spaced on."""
    return (grid.cell_w * options.instance_scale, grid.cell_h * options.instance_scale)


def _placement(grid: CellGrid, options: PlacedOptions) -> Placement:
    """Return the instances of one render: geometry, jitter, keep_upright, then canvas clip.

    When the grid carries per-cell alpha, an instance whose centre lands on a transparent
    cell is dropped: no mark is ever placed on the transparent void.
    """
    box = _box(grid, options)
    placement = _geometry(grid, options, box, _canvas(grid))
    if options.jitter > 0.0:
        placement = _jittered(placement, options, box)
    if options.keep_upright:
        placement = replace(placement, angle=np.zeros(len(placement), dtype=np.float64))
    return _visible(_inside(placement, box, _canvas(grid)), grid)


def _visible(placement: Placement, grid: CellGrid) -> Placement:
    """Return the instances whose cell is not transparent (all of them without alpha)."""
    if grid.alpha is None or len(placement) == 0:
        return placement
    keep = _cell_alphas(grid, placement) > _ALPHA_EPS
    if bool(keep.all()):
        return placement
    return Placement(
        x=placement.x[keep],
        y=placement.y[keep],
        angle=placement.angle[keep],
        scale=placement.scale[keep],
        row=placement.row[keep],
        col=placement.col[keep],
    )


def _cell_alphas(grid: CellGrid, placement: Placement) -> np.ndarray:
    """Return the alpha of every instance's cell, or ones when the grid has no alpha."""
    if grid.alpha is None:
        return np.ones(len(placement), dtype=np.float32)
    rows, columns = _cell_of(grid, placement.x, placement.y)
    plane = np.asarray(grid.alpha, dtype=np.float32).reshape(grid.rows, grid.cols)
    return np.ascontiguousarray(plane[rows, columns], dtype=np.float32)


def _geometry(
    grid: CellGrid, options: PlacedOptions, box: tuple[float, float], canvas: tuple[int, int]
) -> Placement:
    """Return the raw placement of the chosen geometry, before jitter and clipping."""
    box_w, box_h = box
    width, height = canvas
    if options.placement == "brick":
        count_x, count_y = _lattice_counts(box, canvas, options.spacing)
        return _centred(
            brick(box_w, box_h, count_x, count_y, BRICK_OFFSET, options.spacing), box
        )
    if options.placement == "weave":
        count_x, count_y = _lattice_counts(box, canvas, 0.0)
        return _centred(weave(box_w, box_h, count_x, count_y, options.seed), box)
    if options.placement == "phyllotaxis":
        radius, count = _phyllotaxis_extent(box, canvas)
        return phyllotaxis(count, radius, center=(width / 2.0, height / 2.0))
    if options.placement == "spiral":
        return spiral(box_w, box_h, options.ring_offset, options.pattern_offset,
                      options.spacing, _spiral_bounds(box, canvas))
    return _along_ink(grid, options, box)


def _lattice_counts(
    box: tuple[float, float], canvas: tuple[int, int], spacing: float
) -> tuple[int, int]:
    """Return how many boxes fit across and down the canvas at the given gap."""
    counts = [
        max(1, int(math.floor((length - size) / (size + spacing))) + 1)
        for size, length in zip(box, canvas, strict=True)
    ]
    return counts[0], counts[1]


def _centred(placement: Placement, box: tuple[float, float]) -> Placement:
    """Turn a corner placement into a centre one: brick and weave place a top-left corner (§A.1)."""
    return replace(placement, x=placement.x + box[0] / 2.0, y=placement.y + box[1] / 2.0)


def _spiral_bounds(
    box: tuple[float, float], canvas: tuple[int, int]
) -> tuple[float, float, float, float]:
    """Return the canvas inset by half a box, whose half-diagonal stops the winding (§A.3)."""
    half_w, half_h = box[0] / 2.0, box[1] / 2.0
    return (half_w, half_h, canvas[0] - half_w, canvas[1] - half_h)


def _phyllotaxis_extent(
    box: tuple[float, float], canvas: tuple[int, int]
) -> tuple[float, float]:
    """Return (r0, count): the rim radius and the instances whose radius still differs (§A.6).

    ``r_k = r0 * 1.01 ** -k`` decays by one percent per instance, so the count is where the radius
    reaches half a pattern: further instances would all land on the same point of the centre.
    """
    radius = (min(canvas) - max(box)) / 2.0
    step = min(box)
    if radius <= 0.0 or step <= 0.0:
        return 0.0, 1
    count = int(math.floor(math.log(2.0 * radius / step) / math.log(1.01))) + 1
    return radius, max(1, count)


def _along_ink(
    grid: CellGrid, options: PlacedOptions, box: tuple[float, float]
) -> Placement:
    """Return the path geometry's instances, the path being traced by the ink (§A.5)."""
    return along_path(_ink_path(grid), box[0], box[1], options.spacing)


def _ink_path(grid: CellGrid) -> np.ndarray:
    """Return the smoothed polyline of each row's brightest cell, skipping rows without ink.

    When the grid carries per-cell alpha, a transparent cell carries no ink: it can
    neither be the row's brightest cell nor keep a row in the polyline.
    """
    if grid.rows < 1 or grid.cols < 1:
        return np.empty((0, 2), dtype=np.float64)
    luma = np.asarray(grid.luma, dtype=np.float64).reshape(grid.rows, grid.cols)
    if grid.alpha is not None:
        plane = np.asarray(grid.alpha, dtype=np.float32).reshape(grid.rows, grid.cols)
        luma = np.where(plane > _ALPHA_EPS, luma, 0.0)
    rows = np.arange(grid.rows)
    columns = np.argmax(luma, axis=1)
    inked = luma[rows, columns] > 0.0
    if not inked.any():
        return np.empty((0, 2), dtype=np.float64)
    points = np.stack(
        [(columns[inked] + 0.5) * grid.cell_w, (rows[inked] + 0.5) * grid.cell_h], axis=1
    )
    return _smoothed(points)


def _smoothed(points: np.ndarray) -> np.ndarray:
    """Return the polyline averaged with a three-point window, its two ends untouched.

    The per-row maxima jump from cell to cell, so the raw polyline's tangents are mostly
    horizontal or vertical; two passes give the normals of §A.5 a direction in between.
    """
    path = np.asarray(points, dtype=np.float64)
    for _ in range(_SMOOTHING_PASSES):
        if path.shape[0] < 3:
            break
        middle = (path[:-2] + path[1:-1] + path[2:]) / 3.0
        path = np.concatenate([path[:1], middle, path[-1:]], axis=0)
    return path


def _jittered(
    placement: Placement, options: PlacedOptions, box: tuple[float, float]
) -> Placement:
    """Return the placement with every centre moved by up to jitter box sizes, from the seed."""
    rng = np.random.default_rng([int(options.seed), _JITTER_STREAM])
    count = len(placement)
    offset_x = rng.uniform(-options.jitter, options.jitter, size=count) * box[0]
    offset_y = rng.uniform(-options.jitter, options.jitter, size=count) * box[1]
    return replace(placement, x=placement.x + offset_x, y=placement.y + offset_y)


def _inside(
    placement: Placement, box: tuple[float, float], canvas: tuple[int, int]
) -> Placement:
    """Return only the instances whose whole box fits inside the canvas (module docstring)."""
    half_w, half_h = box[0] / 2.0, box[1] / 2.0
    width, height = canvas
    keep = (
        (placement.x - half_w >= 0.0)
        & (placement.x + half_w <= width)
        & (placement.y - half_h >= 0.0)
        & (placement.y + half_h <= height)
    )
    if bool(keep.all()):
        return placement
    return Placement(
        x=placement.x[keep],
        y=placement.y[keep],
        angle=placement.angle[keep],
        scale=placement.scale[keep],
        row=placement.row[keep],
        col=placement.col[keep],
    )


def _cell_of(grid: CellGrid, x: np.ndarray, y: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Return the (row, col) cell each instance centre falls on, clamped inside the grid."""
    columns = np.floor(np.asarray(x, dtype=np.float64) / grid.cell_w).astype(np.intp)
    rows = np.floor(np.asarray(y, dtype=np.float64) / grid.cell_h).astype(np.intp)
    return (
        np.clip(rows, 0, max(0, grid.rows - 1)),
        np.clip(columns, 0, max(0, grid.cols - 1)),
    )


def _colours(grid: CellGrid, palette: Palette, placement: Placement) -> np.ndarray:
    """Return the (n, 3) float32 colour of every instance: the palette entry of its cell."""
    rows, columns = _cell_of(grid, placement.x, placement.y)
    entries = np.asarray(palette, dtype=np.float32)
    return np.ascontiguousarray(entries[np.asarray(grid.index, dtype=np.intp)[rows, columns], :3])


def _hex(rgb: np.ndarray) -> str:
    """Return one float32 sRGB row as "#rrggbb", rounded half up like color.to_rgb8."""
    values = np.floor(np.clip(rgb, 0.0, 1.0) * 255.0 + 0.5).astype(np.intp)
    return f"#{int(values[0]):02x}{int(values[1]):02x}{int(values[2]):02x}"


def _character(options: PlacedOptions) -> str:
    """Return the character the layout exports for the chosen shape (§11)."""
    if options.shape == "square":
        return SQUARE_CHARACTER
    if options.shape == "circle":
        return CIRCLE_CHARACTER
    return options.glyph


def _frame_rgb(
    grid: CellGrid, palette: Palette, options: PlacedOptions, bg: np.ndarray
) -> np.ndarray:
    """Return the historical (rows*cell_h, cols*cell_w, 3) float32 frame of one render."""
    width, height = _canvas(grid)
    canvas = np.full((height, width, 3), bg[:3], dtype=np.float32)
    placement = _placement(grid, options)
    if len(placement) == 0:
        return canvas
    colours = _colours(grid, palette, placement)
    box = _box(grid, options)
    for at in range(len(placement)):
        _draw(canvas, (placement.x[at], placement.y[at]), placement.angle[at], colours[at],
              options, box)
    return canvas


def _frame_rgba(
    grid: CellGrid, palette: Palette, options: PlacedOptions, bg: np.ndarray
) -> np.ndarray:
    """Return a straight-alpha (H, W, 4) frame, composited in premultiplied space.

    The paper and the marks are composited without the cell coverage, which ``_masked``
    applies exactly once to the whole premultiplied frame: folding it into the paper and
    the ink separately would let the straight alpha of a semi-transparent cell exceed
    ``grid.alpha``.
    """
    width, height = _canvas(grid)
    canvas = np.empty((height, width, 4), dtype=np.float32)
    canvas[:, :, :3] = bg[None, None, :3] * bg[3]
    canvas[:, :, 3] = bg[3]
    placement = _placement(grid, options)
    if len(placement) == 0:
        return _masked(canvas, grid)
    colours = _colours(grid, palette, placement)
    box = _box(grid, options)
    for at in range(len(placement)):
        _draw_premultiplied(canvas, (placement.x[at], placement.y[at]), placement.angle[at],
                            colours[at], options, box)
    return _masked(canvas, grid)


def _masked(frame: np.ndarray, grid: CellGrid) -> np.ndarray:
    """Multiply a premultiplied frame by the upscaled cell alpha, then unpremultiply.

    The coverage is applied exactly once, to all four premultiplied channels, so the
    straight alpha never exceeds ``grid.alpha``; a hole (alpha <= 1e-4) is cleared.
    """
    if grid.alpha is None:
        return color.unpremultiply(frame)
    plane = _paper_alpha(grid, frame.shape[0], frame.shape[1])
    plane = np.where(plane <= _ALPHA_EPS, np.float32(0.0), plane)
    frame *= plane[:, :, None]
    return color.unpremultiply(frame)


def _paper_alpha(grid: CellGrid, height: int, width: int) -> np.ndarray:
    """Return the per-pixel paper alpha: the grid's cell alpha, or fully opaque."""
    if grid.alpha is None:
        return np.ones((height, width), dtype=np.float32)
    plane = np.asarray(grid.alpha, dtype=np.float32).reshape(grid.rows, grid.cols)
    upscaled = np.repeat(np.repeat(plane, grid.cell_h, axis=0), grid.cell_w, axis=1)
    return np.ascontiguousarray(np.clip(upscaled[:height, :width], 0.0, 1.0), dtype=np.float32)


def _draw(
    canvas: np.ndarray,
    centre: tuple[float, float],
    angle: float,
    colour: np.ndarray,
    options: PlacedOptions,
    box: tuple[float, float],
) -> None:
    """Composite one instance's mark onto the frame, turned about its centre when it has to be."""
    mask = _mask(options.shape, options.glyph, box)
    if not _axis_aligned(angle):
        mask = _rotated(mask, angle, _RESAMPLE[options.shape])
    height, width = mask.shape
    top = int(round(centre[1] - height / 2.0))
    left = int(round(centre[0] - width / 2.0))
    rows = slice(max(0, top), min(canvas.shape[0], top + height))
    columns = slice(max(0, left), min(canvas.shape[1], left + width))
    if rows.start >= rows.stop or columns.start >= columns.stop:
        return
    patch = mask[rows.start - top : rows.stop - top, columns.start - left : columns.stop - left]
    weight = patch[:, :, None]
    canvas[rows, columns] = canvas[rows, columns] * (1.0 - weight) + colour * weight


def _draw_premultiplied(
    canvas: np.ndarray,
    centre: tuple[float, float],
    angle: float,
    colour: np.ndarray,
    options: PlacedOptions,
    box: tuple[float, float],
) -> None:
    """Porter-Duff one instance's mark over a premultiplied RGBA canvas.

    The mark's coverage is its ink mask alone; both the source and the destination stay
    premultiplied, so a mark turned with BILINEAR resampling (the glyph shape) keeps its
    pure palette colour on a transparent paper. The grid's per-cell alpha is applied once
    after every mark, by ``_masked``, which also clears the holes.
    """
    mask = _mask(options.shape, options.glyph, box)
    if not _axis_aligned(angle):
        mask = _rotated(mask, angle, _RESAMPLE[options.shape])
    height, width = mask.shape
    top = int(round(centre[1] - height / 2.0))
    left = int(round(centre[0] - width / 2.0))
    rows = slice(max(0, top), min(canvas.shape[0], top + height))
    columns = slice(max(0, left), min(canvas.shape[1], left + width))
    if rows.start >= rows.stop or columns.start >= columns.stop:
        return
    patch = mask[rows.start - top : rows.stop - top, columns.start - left : columns.stop - left]
    weight = patch[:, :, None]
    region = canvas[rows, columns]
    region[:, :, :3] = colour * weight + region[:, :, :3] * (1.0 - weight)
    region[:, :, 3] = patch + region[:, :, 3] * (1.0 - patch)


def _mask(shape: str, glyph: str, box: tuple[float, float]) -> np.ndarray:
    """Return the read-only (h, w) float32 ink mask of one instance box."""
    return _cached_mask(
        shape, glyph, max(1, int(round(box[0]))), max(1, int(round(box[1])))
    )


@lru_cache(maxsize=_MASK_CACHE_SIZE)
def _cached_mask(shape: str, glyph: str, width: int, height: int) -> np.ndarray:
    """Return the read-only ink mask of one mark, cached per shape, glyph and box (§3, H11).

    ``square`` fills the box, ``circle`` the ellipse inscribed in it, ``glyph`` the typed text
    (one character by default) in the bundled font at the box height, centred. The cache is
    bounded and keyed by its whole input, and the arrays it hands out are not writable, so it
    cannot change an output.
    """
    if shape == "square":
        mask = np.ones((height, width), dtype=np.float32)
    else:
        tile = PILImage.new("L", (width, height), 0)
        draw = ImageDraw.Draw(tile)
        if shape == "circle":
            draw.ellipse((0, 0, width - 1, height - 1), fill=255)
        else:
            draw.text((width / 2.0, height / 2.0), glyph, font=_font(height), fill=255,
                      anchor="mm")
        mask = np.asarray(tile, dtype=np.float32) / 255.0
    mask.setflags(write=False)
    return mask


@lru_cache(maxsize=_FONT_CACHE_SIZE)
def _font(size: int) -> ImageFont.ImageFont:
    """Return the bundled monospace-ish font at one box height, as §A.4's glyph wants."""
    return ImageFont.load_default(size=max(1, int(size)))


def _axis_aligned(angle: float) -> bool:
    """Return True when angle is a whole number of turns: no rotation, no resampling."""
    return math.isclose(math.fmod(float(angle), 360.0), 0.0, abs_tol=_EPSILON)


def _rotated(mask: np.ndarray, angle: float, resample: int) -> np.ndarray:
    """Return the mask turned by angle degrees about its centre, expanded to fit the result.

    Pillow turns counter-clockwise on a y-down image, so the angle is negated: the corpus turns
    the pattern clockwise on screen, as a canvas ``rotate(θ)`` does.

    ``resample`` is NEAREST for the square and the circle, so a turned mark is still the palette
    colour and the output only ever holds palette colours plus the background: a dither trame
    with a grey halo on every rotated edge would not be a dither trame. The price is a jagged
    edge on a large turned mark (a 24 px diamond at instance_scale 1 is visibly stepped), which
    ``keep_upright`` removes entirely. The glyph shape stays BILINEAR: a font rasterisation is
    blended by nature, exactly as ``glyph_ramp`` draws it.
    """
    tile = PILImage.fromarray(np.ascontiguousarray(mask * 255.0, dtype=np.uint8), "L")
    turned = tile.rotate(-float(angle), resample=resample, expand=True)
    return np.asarray(turned, dtype=np.float32) / 255.0


def register_placed_renderer() -> CellRenderer:
    """Register the PlacedRenderer under "placed" and return it."""
    return register_renderer(PlacedRenderer())


register_placed_renderer()
