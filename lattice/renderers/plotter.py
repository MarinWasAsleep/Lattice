"""The PlotterRenderer: pen-plotter vector geometry rasterised palette-exact.

Generates open vector paths from ``CellGrid`` using one of three deterministic modes
(``stipple``, ``flow_field``, ``hatching``) in ``lattice.plotter`` and rasterises them
with exact palette colours over the declared ``background`` without antialiasing, so
renders remain palette-exact and byte-deterministic.

Also exposes ``paths_for(grid, palette, style)`` so callers can export the exact same
vector paths to a multi-layer plotter SVG via ``lattice.svg_plotter``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from PIL import Image as PILImage
from PIL import ImageDraw

from lattice import color
from lattice.cell import CellGrid, CellRenderer, RenderStyle, register_renderer
from lattice.plotter import (
    DEFAULT_AMPLITUDE,
    DEFAULT_ANGLE,
    DEFAULT_CONTOUR_LEVELS,
    DEFAULT_CONTOUR_SMOOTH,
    DEFAULT_DENSITY,
    DEFAULT_FREQUENCY,
    DEFAULT_ITERATIONS,
    DEFAULT_MODE,
    DEFAULT_SEED,
    DEFAULT_SPACING,
    DEFAULT_WAVY_THRESHOLD,
    MODES,
    PlotPath,
    generate_paths,
)
from lattice.types import Palette

NAME = "plotter"
CELL_ASPECT = 1.0
DEFAULT_LINE_WIDTH = 1.0
DEFAULT_BACKGROUND = "#ffffff"
DENSITY_BOUNDS = (0.1, 4.0)
ITERATIONS_BOUNDS = (0, 50)
LINE_WIDTH_BOUNDS = (0.5, 8.0)
SPACING_BOUNDS = (1.0, 32.0)
ANGLE_BOUNDS = (0.0, 180.0)
SEED_BOUNDS = (0, 2**31 - 1)
FREQUENCY_BOUNDS = (0.01, 2.0)
AMPLITUDE_BOUNDS = (0.0, 20.0)
WAVY_THRESHOLD_BOUNDS = (0.0, 1.0)
CONTOUR_LEVELS_BOUNDS = (1, 32)
CONTOUR_SMOOTH_BOUNDS = (0, 8)
_HEX_DIGITS = frozenset("0123456789abcdef")
_ALPHA_EPS = 1e-4
TRANSPARENT = "transparent"


@dataclass(frozen=True)
class PlotterOptions:
    """Validated options of one plotter render."""

    mode: str = DEFAULT_MODE
    density: float = DEFAULT_DENSITY
    iterations: int = DEFAULT_ITERATIONS
    line_width: float = DEFAULT_LINE_WIDTH
    spacing: float = DEFAULT_SPACING
    angle: float = DEFAULT_ANGLE
    tsp: bool = False
    seed: int = DEFAULT_SEED
    background: str = DEFAULT_BACKGROUND
    frequency: float = DEFAULT_FREQUENCY
    amplitude: float = DEFAULT_AMPLITUDE
    threshold: float = DEFAULT_WAVY_THRESHOLD
    levels: int = DEFAULT_CONTOUR_LEVELS
    smooth: int = DEFAULT_CONTOUR_SMOOTH


class PlotterRenderer:
    """Generate and rasterise pen-plotter paths (stipple, flow_field, hatching)."""

    name = NAME
    _handles_grid_alpha = True

    def cell_aspect(self) -> float:
        """Return 1.0: canvas geometry matches grid cells directly."""
        return CELL_ASPECT

    def subgrid(self) -> tuple[int, int]:
        """Return (1, 1): paths are driven by cell luminance and palette indices."""
        return (1, 1)

    def consumes(self) -> frozenset[str]:
        """Return {"index", "luma"}: index colours paths, luma drives ink density."""
        return frozenset({"index", "luma"})

    def paths_for(
        self,
        grid: CellGrid,
        palette: Palette | None = None,
        style: RenderStyle | None = None,
    ) -> list[PlotPath]:
        """Return the vector PlotPaths generated for grid under style."""
        if isinstance(palette, RenderStyle):
            style = palette
        resolved = RenderStyle(options={}) if style is None else style
        return _paths(grid, _read_options(resolved))

    def render(self, grid: CellGrid, palette: Palette, style: RenderStyle) -> PILImage.Image:
        """Rasterise plotter paths onto a palette-exact canvas with exact palette colours."""
        options = _read_options(style)
        return _rasterise(grid, palette, _paths(grid, options), options)

    def render_frame(self, grid: CellGrid, palette: Palette, style: RenderStyle) -> np.ndarray:
        """Return the rendered frame as float32 in [0, 1], RGB or straight-alpha RGBA."""
        frame = self.render(grid, palette, style)
        if frame.mode == "RGBA":
            return color.to_float_rgba(frame)
        return color.to_float(frame)


def paths_for(
    grid: CellGrid,
    palette: Palette | None = None,
    style: RenderStyle | None = None,
) -> list[PlotPath]:
    """Module-level helper returning the PlotPaths for one plotter render."""
    if isinstance(palette, RenderStyle):
        style = palette
    resolved = RenderStyle(options={}) if style is None else style
    return _paths(grid, _read_options(resolved))


def _paths(grid: CellGrid, options: PlotterOptions) -> list[PlotPath]:
    """Generate PlotPaths for grid according to validated options."""
    return generate_paths(
        grid,
        mode=options.mode,
        density=options.density,
        iterations=options.iterations,
        spacing=options.spacing,
        angle=options.angle,
        tsp=options.tsp,
        seed=options.seed,
        frequency=options.frequency,
        amplitude=options.amplitude,
        threshold=options.threshold,
        levels=options.levels,
        smooth=options.smooth,
    )


def _read_options(style: RenderStyle) -> PlotterOptions:
    """Validate style.options into PlotterOptions; unknown keys are ignored."""
    raw = dict(style.options)
    mode = raw.get("mode", DEFAULT_MODE)
    if mode not in MODES:
        raise ValueError(f"plotter mode must be one of {MODES}, got {mode!r}")
    tsp = raw.get("tsp", False)
    if not isinstance(tsp, bool):
        raise ValueError(f"plotter tsp must be a boolean, got {tsp!r}")
    return PlotterOptions(
        mode=str(mode),
        density=_number(raw, "density", DEFAULT_DENSITY, DENSITY_BOUNDS),
        iterations=_integer(raw, "iterations", DEFAULT_ITERATIONS, ITERATIONS_BOUNDS),
        line_width=_number(raw, "line_width", DEFAULT_LINE_WIDTH, LINE_WIDTH_BOUNDS),
        spacing=_number(raw, "spacing", DEFAULT_SPACING, SPACING_BOUNDS),
        angle=_number(raw, "angle", DEFAULT_ANGLE, ANGLE_BOUNDS),
        tsp=tsp,
        seed=_integer(raw, "seed", DEFAULT_SEED, SEED_BOUNDS),
        background=_colour(raw, "background", DEFAULT_BACKGROUND),
        frequency=_number(raw, "frequency", DEFAULT_FREQUENCY, FREQUENCY_BOUNDS),
        amplitude=_number(raw, "amplitude", DEFAULT_AMPLITUDE, AMPLITUDE_BOUNDS),
        threshold=_number(raw, "threshold", DEFAULT_WAVY_THRESHOLD, WAVY_THRESHOLD_BOUNDS),
        levels=_integer(raw, "levels", DEFAULT_CONTOUR_LEVELS, CONTOUR_LEVELS_BOUNDS),
        smooth=_integer(raw, "smooth", DEFAULT_CONTOUR_SMOOTH, CONTOUR_SMOOTH_BOUNDS),
    )


def _number(raw: dict, key: str, default: float, bounds: tuple[float, float]) -> float:
    """Return one validated float option within bounds."""
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"plotter {key} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"plotter {key} must be finite, got {value!r}")
    low, high = bounds
    if not low <= number <= high:
        raise ValueError(f"plotter {key} must be in [{low}, {high}], got {value!r}")
    return number


def _integer(raw: dict, key: str, default: int, bounds: tuple[int, int]) -> int:
    """Return one validated integer option within bounds."""
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"plotter {key} must be an integer, got {value!r}")
    low, high = bounds
    if not low <= value <= high:
        raise ValueError(f"plotter {key} must be in [{low}, {high}], got {value!r}")
    return int(value)


def _colour(raw: dict, key: str, default: str) -> str:
    """Return one validated #rrggbb, #rrggbbaa or 'transparent' colour option."""
    value = raw.get(key, default)
    if not isinstance(value, str) or not _is_colour(value):
        raise ValueError(
            f"plotter {key} must be #rrggbb, #rrggbbaa or 'transparent', got {value!r}")
    return value


def _is_colour(value: str) -> bool:
    """Return True for #rrggbb, #rrggbbaa or 'transparent'."""
    if value.strip().lower() == TRANSPARENT:
        return True
    digits = value.strip().lower().lstrip("#")
    return len(digits) in (6, 8) and _HEX_DIGITS.issuperset(digits)


def _parse_rgba8(value: str) -> tuple[int, int, int, int]:
    """Parse #rrggbb, #rrggbbaa or 'transparent' into an (r, g, b, a) uint8 tuple."""
    text = value.strip().lower()
    if text == TRANSPARENT:
        return (0, 0, 0, 0)
    digits = text.lstrip("#")
    if len(digits) not in (6, 8) or not _HEX_DIGITS.issuperset(digits):
        raise ValueError(
            f"plotter colour must be #rrggbb, #rrggbbaa or 'transparent', got {value!r}")
    alpha = int(digits[6:8], 16) if len(digits) == 8 else 255
    return (int(digits[0:2], 16), int(digits[2:4], 16), int(digits[4:6], 16), alpha)


def _palette_rgb8(palette: Palette) -> list[tuple[int, int, int]]:
    """Convert float32 (K, 3) palette rows to uint8 tuples, rounded half up."""
    entries = np.asarray(palette, dtype=np.float32)
    rgb = np.floor(np.clip(entries[:, :3], 0.0, 1.0) * 255.0 + 0.5).astype(np.intp)
    return [(int(row[0]), int(row[1]), int(row[2])) for row in rgb]


def _rasterise(
    grid: CellGrid,
    palette: Palette,
    paths: list[PlotPath],
    options: PlotterOptions,
) -> PILImage.Image:
    """Draw paths onto a palette-exact un-antialiased Pillow canvas.

    An opaque background without per-cell alpha keeps the historical RGB canvas, byte for
    byte. A transparent or semi-transparent background, or a grid carrying alpha, is drawn
    on an RGBA canvas: the ink stays fully opaque, the paper keeps its own alpha, and the
    per-cell alpha then clears the transparent cells.
    """
    width = int(grid.cols * grid.cell_w)
    height = int(grid.rows * grid.cell_h)
    if width < 1 or height < 1:
        raise ValueError(f"plotter needs a non-empty canvas, got {width}x{height}")

    background = _parse_rgba8(options.background)
    rgba = bool(background[3] < 255 or grid.alpha is not None)
    if not rgba:
        canvas = PILImage.new("RGB", (width, height), background[:3])
        if not paths:
            return canvas
        colours = _palette_rgb8(palette)
        if len(colours) == 0:
            return canvas
        draw = ImageDraw.Draw(canvas)
        stroke_px = max(1, int(round(options.line_width)))
        joint = "curve" if stroke_px > 1 else None
        for item in paths:
            _draw_path(draw, item, colours, options, stroke_px, joint, width, height, None)
        return canvas

    canvas = PILImage.new("RGBA", (width, height), background)
    if paths:
        colours = _palette_rgb8(palette)
        if colours:
            draw = ImageDraw.Draw(canvas)
            stroke_px = max(1, int(round(options.line_width)))
            joint = "curve" if stroke_px > 1 else None
            for item in paths:
                _draw_path(draw, item, colours, options, stroke_px, joint, width, height, True)
    return _masked(canvas, grid)


def _draw_path(
    draw: ImageDraw.ImageDraw,
    item: PlotPath,
    colours: list[tuple[int, int, int]],
    options: PlotterOptions,
    stroke_px: int,
    joint: str | None,
    width: int,
    height: int,
    alpha: bool | None,
) -> None:
    """Draw one plotter primitive with its exact palette colour (opaque on an RGBA canvas)."""
    rgb = colours[min(len(colours) - 1, max(0, item.palette_index))]
    fill: tuple[int, ...] = (*rgb, 255) if alpha else rgb
    pts = item.points
    if pts.shape[0] == 1:
        ix = int(round(float(pts[0, 0])))
        iy = int(round(float(pts[0, 1])))
        r_scale = item.radius if item.radius is not None else 1.0
        rad = int(round(max(0.0, r_scale * options.line_width * 0.5)))
        if rad <= 0:
            if 0 <= ix < width and 0 <= iy < height:
                draw.point((ix, iy), fill=fill)
        else:
            draw.ellipse((ix - rad, iy - rad, ix + rad, iy + rad), fill=fill)
    else:
        coords = [(int(round(float(x))), int(round(float(y)))) for x, y in pts]
        draw.line(coords, fill=fill, width=stroke_px, joint=joint)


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


def register_plotter_renderer() -> CellRenderer:
    """Register PlotterRenderer under 'plotter' and return it."""
    return register_renderer(PlotterRenderer())


register_plotter_renderer()


__all__ = [
    "AMPLITUDE_BOUNDS",
    "ANGLE_BOUNDS",
    "CELL_ASPECT",
    "CONTOUR_LEVELS_BOUNDS",
    "CONTOUR_SMOOTH_BOUNDS",
    "DEFAULT_BACKGROUND",
    "DEFAULT_LINE_WIDTH",
    "DENSITY_BOUNDS",
    "FREQUENCY_BOUNDS",
    "ITERATIONS_BOUNDS",
    "LINE_WIDTH_BOUNDS",
    "NAME",
    "SEED_BOUNDS",
    "SPACING_BOUNDS",
    "WAVY_THRESHOLD_BOUNDS",
    "PlotterOptions",
    "PlotterRenderer",
    "paths_for",
    "register_plotter_renderer",
]
