"""Tests for the ``placed`` CellRenderer and its options (tasks 3.1 and 3.2, §A, D4).

The renderer places one mark per instance of a geometry instead of dithering, so what is pinned
here is arithmetic: the canvas is exactly the grid's pixel size, every instance box sits inside
it, and the instance count of each of the five geometries is a literal. A count that moves means
instances were silently gained or dropped, which no pixel assertion would catch.

The grid used throughout is deterministic by construction: a checkerboard of palette indices and
an ink ridge that sweeps a sine across the columns, so the ``path`` geometry has a real curve to
follow. ``COUNTS`` are the numbers this grid produces at ``instance_scale`` 1, and the answer to
"how many instances does a 24x18 grid give" is that table.

Determinism is asserted, not assumed: two renders of one grid must be array-equal, and a changed
``seed`` must change the output, or the seed is not really read.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET

import numpy as np
import pytest

import lattice.dither  # noqa: F401  (registers the algorithms the pipeline resolves)
import lattice.renderers  # noqa: F401  (registers the built-in renderers)
from lattice import color
from lattice.cell import CellGrid, RenderStyle, get_renderer, list_renderers
from lattice.palettes.builtin import get_builtin
from lattice.pipeline import PipelineSpec, render_with_palette
from lattice.renderers.options import clean, defaults_for, specs_for
from lattice.renderers.placed import (
    CIRCLE_CHARACTER,
    PLACEMENTS,
    SQUARE_CHARACTER,
    _box,
    _read_options,
    placement_for,
)
from lattice.svg import SVG_NS, render_svg
from lattice.types import Palette

BW: Palette = np.array([[0.0, 0.0, 0.0], [1.0, 1.0, 1.0]], dtype=np.float32)
# Neither entry is the background, so "painted" and "the instance boxes" are the same question.
MARKS: Palette = np.array([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]], dtype=np.float32)
GAMEBOY: Palette = get_builtin("gameboy")
COLS, ROWS, CELL = 24, 18, 4
COUNTS = {"spiral": 451, "brick": 414, "weave": 396, "phyllotaxis": 285, "path": 35}
OPTION_KEYS = {
    "placement", "shape", "glyph", "spacing", "ring_offset", "pattern_offset",
    "instance_scale", "jitter", "keep_upright", "bg", "seed",
}
HEX = re.compile(r"#[0-9a-f]{6}\Z")


def _grid(
    cols: int = COLS,
    rows: int = ROWS,
    cell_w: int = CELL,
    cell_h: int = CELL,
    index: np.ndarray | None = None,
    luma: np.ndarray | None = None,
) -> CellGrid:
    """Build a CellGrid of a checkerboard index and a sine ink ridge, both deterministic."""
    across = np.arange(cols)[None, :].astype(np.float64)
    down = np.arange(rows)[:, None].astype(np.float64)
    if index is None:
        index = ((down + across) % 2.0).astype(np.int32)
    if luma is None:
        ridge = (cols - 1) / 2.0 + (cols / 2.0 - 3.0) * np.sin(2.0 * np.pi * down / rows)
        luma = np.exp(-0.5 * ((across - ridge) / 1.5) ** 2).astype(np.float32)
    ink = np.asarray(luma, dtype=np.float32)
    return CellGrid(
        cols=cols,
        rows=rows,
        cell_w=cell_w,
        cell_h=cell_h,
        index=np.asarray(index, dtype=np.int32),
        coverage=np.full((rows, cols), 0.5, dtype=np.float32),
        luma=ink,
        samples=ink[:, :, None],
    )


def _stylesheet(**options: object) -> RenderStyle:
    """Return a RenderStyle carrying exactly the given options."""
    return RenderStyle(options=dict(options))


def _axis_aligned_boxes(grid: CellGrid, style: RenderStyle) -> np.ndarray:
    """Return the pixels covered by the rounded instance boxes of an upright square render.

    The renderer draws an axis-aligned square as the integer box its layout reports, so this is
    the exact painted set when ``keep_upright`` holds and the corners are square.
    """
    instances = placement_for(grid, style)
    box_w, box_h = _box(grid, _read_options(style))
    width, height = int(round(box_w)), int(round(box_h))
    covered = np.zeros((grid.rows * grid.cell_h, grid.cols * grid.cell_w), dtype=bool)
    for x, y in zip(instances.x, instances.y, strict=True):
        top = int(round(y - box_h / 2.0))
        left = int(round(x - box_w / 2.0))
        rows = slice(max(0, top), max(0, min(covered.shape[0], top + height)))
        cols = slice(max(0, left), max(0, min(covered.shape[1], left + width)))
        covered[rows, cols] = True
    return covered


def _painted(frame: np.ndarray) -> np.ndarray:
    """Return the mask of pixels that differ from the render's black background."""
    return np.any(frame != np.float32(0.0), axis=2)


def test_the_placed_renderer_is_registered() -> None:
    assert "placed" in list_renderers()
    renderer = get_renderer("placed")
    assert renderer.name == "placed"
    assert renderer.consumes() == frozenset({"index", "luma"})
    assert renderer.subgrid() == (1, 1)
    assert renderer.cell_aspect() == 1.0


def test_the_option_defaults_round_trip_through_a_render_style() -> None:
    defaults = defaults_for("placed")
    assert set(defaults) == OPTION_KEYS
    assert {spec.key for spec in specs_for("placed")} == OPTION_KEYS
    assert defaults["placement"] == "spiral"
    assert defaults["shape"] == "square"
    assert defaults["bg"] == "#000000"
    assert defaults["seed"] == 0
    style = RenderStyle(options=defaults)  # raises unless every value round-trips through JSON
    assert dict(style.options) == defaults
    assert clean("placed", defaults) == {}


def test_the_option_bounds_are_the_documented_ones() -> None:
    bounds = {spec.key: (spec.minimum, spec.maximum) for spec in specs_for("placed")}
    assert bounds["spacing"] == (0.0, 20.0)
    assert bounds["ring_offset"] == (-50.0, 100.0)
    assert bounds["pattern_offset"] == (0.3, 1.5)
    assert bounds["instance_scale"] == (0.25, 3.0)
    assert bounds["jitter"] == (0.0, 0.5)
    assert bounds["seed"] == (0, 2**31 - 1)
    choices = {spec.key: spec.choices for spec in specs_for("placed") if spec.kind == "choice"}
    assert choices == {
        "placement": PLACEMENTS,
        "shape": ("square", "circle", "glyph"),
    }


def test_clean_rejects_a_value_outside_its_declared_choices() -> None:
    with pytest.raises(ValueError):
        clean("placed", {"placement": "spiralish"})
    with pytest.raises(ValueError):
        clean("placed", {"shape": "triangle"})


def test_the_renderer_rejects_an_out_of_bounds_option() -> None:
    for options in (
        {"spacing": 21.0},
        {"ring_offset": -51.0},
        {"pattern_offset": 0.2},
        {"instance_scale": 3.5},
        {"jitter": 0.6},
        {"seed": -1},
        {"bg": "#abc"},
    ):
        with pytest.raises(ValueError):
            _read_options(RenderStyle(options=options))


def test_the_canvas_is_exactly_the_grid_pixel_size() -> None:
    renderer = get_renderer("placed")
    grid = _grid(cell_w=2, cell_h=2)  # the pipeline's cell 2x2 for pixel_size 2 (aspect 1.0)
    frame = renderer.render_frame(grid, BW, _stylesheet())
    assert frame.shape == (ROWS * 2, COLS * 2, 3) == (36, 48, 3)
    assert frame.dtype == np.float32
    assert 0.0 <= float(frame.min()) and float(frame.max()) <= 1.0
    assert renderer.render(grid, BW, _stylesheet()).size == (48, 36)


def test_the_pipeline_renders_the_grid_pixel_size() -> None:
    source = np.full((36, 48, 3), 0.5, dtype=np.float32)
    spec = PipelineSpec(pixel_size=2, renderer="placed", renderer_style={"placement": "brick"})
    assert render_with_palette(source, spec, BW).shape == (36, 48, 3)


@pytest.mark.parametrize("placement", PLACEMENTS)
def test_every_instance_lands_inside_the_canvas(placement: str) -> None:
    grid = _grid()
    style = _stylesheet(placement=placement)
    instances = placement_for(grid, style)
    box_w, box_h = _box(grid, _read_options(style))
    assert len(instances) == COUNTS[placement]
    assert instances.x.min() - box_w / 2.0 >= 0.0
    assert instances.x.max() + box_w / 2.0 <= grid.cols * grid.cell_w
    assert instances.y.min() - box_h / 2.0 >= 0.0
    assert instances.y.max() + box_h / 2.0 <= grid.rows * grid.cell_h


@pytest.mark.parametrize("placement", PLACEMENTS)
def test_the_layout_count_is_the_placement_count(placement: str) -> None:
    grid = _grid()
    style = _stylesheet(placement=placement)
    placed = get_renderer("placed").layout(grid, BW, style)
    assert len(placed) == len(placement_for(grid, style)) == COUNTS[placement]
    assert all(HEX.match(item.fill) for item in placed)
    assert all(item.paper == "#000000" for item in placed)
    assert {item.character for item in placed} == {SQUARE_CHARACTER}


def test_the_layout_character_follows_the_shape() -> None:
    grid = _grid()
    renderer = get_renderer("placed")
    assert {item.character for item in renderer.layout(grid, BW, _stylesheet(shape="circle"))} == {
        CIRCLE_CHARACTER
    }
    glyphs = renderer.layout(grid, BW, _stylesheet(shape="glyph", glyph="A"))
    assert {item.character for item in glyphs} == {"A"}


def test_two_colours_of_cell_give_two_colours_of_mark() -> None:
    grid = _grid()  # checkerboard: half the cells are palette entry 1
    frame = get_renderer("placed").render_frame(grid, BW, _stylesheet())
    colours = np.unique(frame.reshape(-1, 3), axis=0).tolist()
    assert [0.0, 0.0, 0.0] in colours
    assert [1.0, 1.0, 1.0] in colours


def test_a_single_colour_grid_draws_one_colour_over_the_background() -> None:
    grid = _grid(index=np.ones((ROWS, COLS), dtype=np.int32))  # every cell is entry 1, white
    frame = get_renderer("placed").render_frame(grid, BW, _stylesheet(bg="#000000"))
    colours = np.unique(frame.reshape(-1, 3), axis=0).tolist()
    assert colours == [[0.0, 0.0, 0.0], [1.0, 1.0, 1.0]]


def test_two_renders_of_the_same_grid_are_array_equal() -> None:
    grid = _grid()
    renderer = get_renderer("placed")
    style = _stylesheet(placement="weave", jitter=0.3, seed=7)
    first = renderer.render_frame(grid, BW, style)
    second = renderer.render_frame(grid, BW, style)
    assert np.array_equal(first, second)
    # The seed is read, not decorative: another one moves the quarter turns and the jitter.
    other = renderer.render_frame(grid, BW, _stylesheet(placement="weave", jitter=0.3, seed=8))
    assert not np.array_equal(first, other)


@pytest.mark.parametrize("shape", ("square", "circle"))
@pytest.mark.parametrize("placement", ("spiral", "weave"))
def test_a_placed_trame_never_escapes_its_palette(shape: str, placement: str) -> None:
    """A turned mark is resampled with NEAREST, so no colour outside the palette is invented.

    Both placements turn instances (the spiral by a fraction of a degree, the weave by whole
    quarter turns), so this would catch a return to bilinear rotation, which blends a grey halo
    along every edge: the game boy palette on a checkerboard came out with 325 distinct colours
    instead of four.
    """
    grid = _grid()
    style = _stylesheet(placement=placement, shape=shape, bg="#123456")
    frame = get_renderer("placed").render_frame(grid, GAMEBOY, style)
    # Compared in the 8-bit output the renderer itself emits, so a float32 rounding of a
    # palette entry is not mistaken for an invented colour.
    allowed = {tuple(int(value) for value in row) for row in color.to_rgb8(GAMEBOY)}
    allowed.add((0x12, 0x34, 0x56))
    drawn = {tuple(int(value) for value in row) for row in color.to_rgb8(frame).reshape(-1, 3)}
    assert drawn <= allowed
    assert len(drawn) > 1  # the render is not an empty background either


def test_svg_export_emits_one_text_per_instance() -> None:
    grid = _grid()
    style = _stylesheet(placement="spiral", shape="glyph", glyph="A")
    document, warnings = render_svg(grid, BW, get_renderer("placed"), style)
    assert warnings == []
    root = ET.fromstring(document)
    assert root.get("width") == str(COLS * CELL)
    assert root.get("height") == str(ROWS * CELL)
    texts = root.findall(f"{{{SVG_NS}}}text")
    assert len(texts) == COUNTS["spiral"]
    assert {element.text for element in texts} == {"A"}


def test_keep_upright_and_zero_jitter_leave_the_square_axis_aligned() -> None:
    grid = _grid(cols=8, rows=6, cell_w=6, cell_h=3)
    renderer = get_renderer("placed")
    turned_style = _stylesheet(placement="weave", shape="square")
    upright_style = _stylesheet(placement="weave", shape="square", keep_upright=True)
    turned = placement_for(grid, turned_style)
    upright = placement_for(grid, upright_style)
    # The weave turns its pieces by whole quarter turns: it is the geometry's own rotation.
    assert len(turned) == len(upright) == 24
    assert any(float(angle) != 0.0 for angle in turned.angle)
    assert all(float(angle) % 90.0 == 0.0 for angle in turned.angle)
    assert np.all(upright.angle == 0.0)

    framed = renderer.render_frame(grid, MARKS, turned_style)
    square = renderer.render_frame(grid, MARKS, upright_style)
    assert not np.array_equal(framed, square)
    # Upright and unjittered, the painted pixels are exactly the instance boxes...
    boxes = _axis_aligned_boxes(grid, upright_style)
    assert np.array_equal(_painted(square), boxes)
    # ...while a turned square covers pixels its axis-aligned box does not, and vice versa.
    assert int(np.count_nonzero(_painted(framed) & ~boxes)) > 0
    assert int(np.count_nonzero(boxes & ~_painted(framed))) > 0


def test_an_empty_grid_along_the_path_draws_only_the_background() -> None:
    blank = np.zeros((ROWS, COLS), dtype=np.float32)
    grid = _grid(index=blank.astype(np.int32), luma=blank)
    style = _stylesheet(placement="path", bg="#123456")
    renderer = get_renderer("placed")
    assert len(placement_for(grid, style)) == 0  # no ink, so no row to follow
    assert renderer.layout(grid, BW, style) == []
    frame = renderer.render_frame(grid, BW, style)
    assert frame.shape == (ROWS * CELL, COLS * CELL, 3)
    assert np.allclose(frame, np.asarray([0x12, 0x34, 0x56], dtype=np.float32) / 255.0)
    assert renderer.render(grid, BW, style).size == (COLS * CELL, ROWS * CELL)
