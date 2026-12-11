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
    DEFAULT_ANGLE,
    DEFAULT_DENSITY,
    DEFAULT_ITERATIONS,
    DEFAULT_MODE,
    DEFAULT_SEED,
    DEFAULT_SPACING,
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
_HEX_DIGITS = frozenset("0123456789abcdef")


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


class PlotterRenderer:
    """Generate and rasterise pen-plotter paths (stipple, flow_field, hatching)."""

    name = NAME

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
        """Rasterise plotter paths onto an RGB canvas with exact palette colours."""
        options = _read_options(style)
        return _rasterise(grid, palette, _paths(grid, options), options)

    def render_frame(self, grid: CellGrid, palette: Palette, style: RenderStyle) -> np.ndarray:
        """Return the rendered frame as float32 (rows*cell_h, cols*cell_w, 3) in [0, 1]."""
        return color.to_float(self.render(grid, palette, style))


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
    """Return one validated #rrggbb colour option."""
    value = raw.get(key, default)
    if not isinstance(value, str) or _hex_digits(value) is None:
        raise ValueError(f"plotter {key} must be #rrggbb, got {value!r}")
    return value


def _hex_digits(value: str) -> str | None:
    """Return the six lowercase hex digits of a #rrggbb string, or None."""
    digits = value.strip().lower().lstrip("#")
    return digits if len(digits) == 6 and _HEX_DIGITS.issuperset(digits) else None


def _parse_rgb8(value: str) -> tuple[int, int, int]:
    """Parse #rrggbb into an (r, g, b) uint8 tuple."""
    digits = _hex_digits(value)
    if digits is None:
        raise ValueError(f"plotter colour must be #rrggbb, got {value!r}")
    return (int(digits[0:2], 16), int(digits[2:4], 16), int(digits[4:6], 16))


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
    """Draw paths onto a palette-exact un-antialiased RGB Pillow canvas."""
    width = int(grid.cols * grid.cell_w)
    height = int(grid.rows * grid.cell_h)
    if width < 1 or height < 1:
        raise ValueError(f"plotter needs a non-empty canvas, got {width}x{height}")

    canvas = PILImage.new("RGB", (width, height), _parse_rgb8(options.background))
    if not paths:
        return canvas

    colours = _palette_rgb8(palette)
    n_colours = len(colours)
    if n_colours == 0:
        return canvas

    draw = ImageDraw.Draw(canvas)
    stroke_px = max(1, int(round(options.line_width)))
    joint = "curve" if stroke_px > 1 else None

    for item in paths:
        rgb = colours[min(n_colours - 1, max(0, item.palette_index))]
        pts = item.points
        if pts.shape[0] == 1:
            ix = int(round(float(pts[0, 0])))
            iy = int(round(float(pts[0, 1])))
            r_scale = item.radius if item.radius is not None else 1.0
            rad = int(round(max(0.0, r_scale * options.line_width * 0.5)))
            if rad <= 0:
                if 0 <= ix < width and 0 <= iy < height:
                    draw.point((ix, iy), fill=rgb)
            else:
                draw.ellipse((ix - rad, iy - rad, ix + rad, iy + rad), fill=rgb)
        else:
            coords = [(int(round(float(x))), int(round(float(y)))) for x, y in pts]
            draw.line(coords, fill=rgb, width=stroke_px, joint=joint)

    return canvas


def register_plotter_renderer() -> CellRenderer:
    """Register PlotterRenderer under 'plotter' and return it."""
    return register_renderer(PlotterRenderer())


register_plotter_renderer()


__all__ = [
    "ANGLE_BOUNDS",
    "CELL_ASPECT",
    "DEFAULT_BACKGROUND",
    "DEFAULT_LINE_WIDTH",
    "DENSITY_BOUNDS",
    "ITERATIONS_BOUNDS",
    "LINE_WIDTH_BOUNDS",
    "NAME",
    "SEED_BOUNDS",
    "SPACING_BOUNDS",
    "PlotterOptions",
    "PlotterRenderer",
    "paths_for",
    "register_plotter_renderer",
]
