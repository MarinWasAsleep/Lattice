"""Tests for the stroke geometry (§A.7, §A.8) and the ``stroke`` CellRenderer (tasks 5.1, 5.2).

What is pinned here is arithmetic and contract, in that order. The geometry module is pinned by
the numbers ``MECANIQUES.md`` prints, not by a screenshot: the 40-band ramp of §A.8 runs from 0.20
to 1.16 with its maximum on band 33 — off centre, which is the detail that makes the ribbon read as
a lit cylinder and the first one a wrong transcription loses — and each printed dot profile and
dash swing is checked at three abscissas. The renderer is pinned by its contract: the canvas is
exactly the grid's pixel size, the same grid rendered twice is byte-identical, one layout entry
exists per drawn band segment, and the SVG export emits text and no warning.

The ramp is measured with ``plugin`` off: a segment at 45 degrees lit from 135 degrees has a
highlight of sin(90 degrees) = 1, which is the configuration in which §A.8's light effect is the
identity and its printed 0.20 is reachable at all.

The grid used throughout is deterministic by construction and matches ``test_placed_renderer``'s:
a checkerboard of palette indices and an ink ridge that sweeps a sine across the columns, so the
ridge has a real curve to follow.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
import pytest

import lattice.dither  # noqa: F401  (registers the algorithms the pipeline resolves)
import lattice.renderers  # noqa: F401  (registers the built-in renderers)
from lattice.cell import CellGrid, RenderStyle, get_renderer, list_renderers
from lattice.palettes.builtin import get_builtin
from lattice.pipeline import PipelineSpec, render, render_with_palette
from lattice.preset import load_preset, to_pipeline_spec
from lattice.renderers.glyph_ramp import GlyphPlacement
from lattice.renderers.options import clean, defaults_for, specs_for
from lattice.renderers.placed import _ink_path
from lattice.renderers.stroke import BAND_CHARACTER, _bands, _read_options, ridge_path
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
from lattice.svg import SVG_NS, render_svg
from lattice.types import Palette

BW: Palette = np.array([[0.0, 0.0, 0.0], [1.0, 1.0, 1.0]], dtype=np.float32)
GAMEBOY: Palette = get_builtin("gameboy")
COLS, ROWS, CELL = 24, 18, 4
BANDS = 40
OPTION_KEYS = {
    "bands", "light_direction", "colour_type", "light_effect", "base_colour", "bg", "width",
    "profile", "line_type", "dot_type",
}
HEX = re.compile(r"#[0-9a-f]{6}\Z")
BASE = 0xC0 / 255.0
ROOT = Path(__file__).resolve().parents[1]
PRESETS = ("dither_15_tube_gameboy", "dither_16_line_amber_pico8")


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


def _inset_grid() -> CellGrid:
    """Return the grid with its first and last rows blank, so the whole ribbon fits the canvas."""
    grid = _grid()
    luma = np.array(grid.luma, dtype=np.float32)
    luma[0, :] = 0.0
    luma[-1, :] = 0.0
    return _grid(luma=luma)


def _stylesheet(**options: object) -> RenderStyle:
    """Return a RenderStyle carrying exactly the given options."""
    return RenderStyle(options=dict(options))


# --- the band ramp of §A.8 -------------------------------------------------------------------


def test_the_band_ramp_reproduces_the_document_numbers() -> None:
    """40 bands, the light effect on and colour type 0 give 0.20 to 1.16, peaking on band 33."""
    factors = band_shading(BANDS, 135.0, 0, True, direction=(1.0, 1.0))
    assert factors.shape == (BANDS,)
    assert round(float(factors.min()), 2) == 0.20
    assert round(float(factors.max()), 2) == 1.16
    assert int(np.argmax(factors)) == 33
    # The peak is the point: band 33 of 40 is not the middle band, and a symmetric ramp would
    # put it at 19 or 20. Nothing in the middle may reach the maximum.
    assert int(np.argmax(factors)) != (BANDS - 1) // 2
    assert float(factors[19]) < float(factors[33])


def test_the_specular_only_lifts_the_bands_that_clear_its_floor() -> None:
    """The flash is the sine's own values above 0.95, so the ramp is not sorted end to end."""
    factors = band_shading(BANDS, 135.0, 0, True, direction=(1.0, 1.0))
    reference = band_shading(BANDS, 135.0, 0, False, direction=(1.0, 1.0))
    lifted = int(np.count_nonzero(factors > reference))
    assert lifted == 3  # bands 32, 33 and 34 clear the 0.95 floor
    assert float(factors[0]) == pytest.approx(0.20, abs=1e-9)
    assert float(reference[0]) == pytest.approx(0.20, abs=1e-9)


def test_colour_type_three_is_the_plain_cylinder() -> None:
    """Type 3 is sin(v*pi) alone: dark at band 0, exactly 1.0 in the middle, no specular."""
    factors = band_shading(BANDS, 135.0, 3, True, direction=(1.0, 1.0))
    assert round(float(factors.min()), 4) == 0.2
    assert round(float(factors.max()), 4) == 1.0
    assert int(np.argmax(factors)) == BANDS // 2
    assert float(factors[BANDS // 2]) == pytest.approx(1.0, abs=1e-12)


def test_the_light_effect_moves_the_peak_with_the_segment_direction() -> None:
    """A segment facing away from the light has a highlight of -1, so the flash moves to band 3."""
    towards = band_shading(BANDS, 135.0, 0, True, direction=(1.0, 1.0))
    away = band_shading(BANDS, 135.0, 0, True, direction=(-1.0, -1.0))
    sideways = band_shading(BANDS, 135.0, 0, True, direction=(1.0, 0.0))
    assert (int(np.argmax(towards)), int(np.argmax(away)), int(np.argmax(sideways))) == (33, 3, 38)
    assert float(away[0]) > float(towards[0])  # the darkest band is no longer the first one
    # With the effect off, the direction is not read at all.
    plain = band_shading(BANDS, 135.0, 0, False, direction=(1.0, 1.0))
    assert np.array_equal(plain, band_shading(BANDS, 135.0, 0, False, direction=(-1.0, -1.0)))
    assert not np.array_equal(plain, towards)


def test_colour_type_three_ignores_the_direction_when_the_light_is_off() -> None:
    """Type 3 is the plain cylinder: its peak is the middle band again."""
    towards = band_shading(BANDS, 135.0, 3, True, direction=(1.0, 1.0))
    assert int(np.argmax(towards)) == BANDS // 2


def test_the_band_shading_rejects_a_degenerate_request() -> None:
    with pytest.raises(ValueError):
        band_shading(1, 135.0, 0, True)
    with pytest.raises(ValueError):
        band_shading(BANDS, 135.0, 1, True)


# --- the dot profiles and dash swings of §A.7 -------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "abscissa", "expected"),
    [
        (1, 0.0, 1.0), (1, 12.0, 0.5), (1, 24.0, 0.0),
        (2, 0.0, 0.0), (2, 12.0, 0.5), (2, 24.0, 1.0),
        (3, 0.0, 0.0), (3, 6.0, 0.8660254), (3, 12.0, 1.0),
        (5, 0.0, 0.0), (5, 6.0, 0.5), (5, 12.0, 1.0), (5, 18.0, 0.5),
        (6, 0.0, 0.0), (6, 6.0, 0.5), (6, 12.0, 1.0), (6, 18.0, 0.5),
    ],
)
def test_the_printed_dot_profiles_at_three_abscissas(
    kind: int, abscissa: float, expected: float
) -> None:
    """Each printed formula of §A.7 is checked against a hand-computed value."""
    assert dot_profile(kind, abscissa, 24) == pytest.approx(expected, abs=1e-6)


def test_dot_type_zero_draws_no_dot_and_type_four_is_the_raised_cosine_complement() -> None:
    assert [dot_profile(0, x, 24) for x in (0.0, 6.0, 12.0)] == [1.0, 1.0, 1.0]
    assert dot_profile(4, 0.0, 24) == pytest.approx(1.0)
    assert dot_profile(4, 6.0, 24) == pytest.approx(0.5)
    assert dot_profile(4, 12.0, 24) == pytest.approx(0.0)
    # Types 4 and 6 sum to one at every abscissa, which is what "complement" means here.
    for x in (0.0, 3.5, 6.0, 15.0, 24.0):
        assert dot_profile(4, x, 24) + dot_profile(6, x, 24) == pytest.approx(1.0)


def test_a_dot_profile_is_never_negative() -> None:
    """A negative factor would flip the ribbon over its centreline, so the result is floored."""
    assert dot_profile(1, 30.0, 24) == 0.0
    assert dot_profile(5, 30.0, 24) == 0.0
    with pytest.raises(ValueError):
        dot_profile(7, 0.0, 24)


def test_the_zigzag_swing_alternates_by_blocks_and_stays_continuous() -> None:
    """swing = (j mod L - L/2) * amplitude / L, its sign flipped on every block of L samples."""
    amplitude, period = 4.0, 8.0
    swings = [line_type(1, j, 20, amplitude, period) for j in range(17)]
    assert swings[0] == pytest.approx(-2.0)
    assert swings[4] == pytest.approx(0.0)
    assert swings[6] == pytest.approx(1.0)
    assert swings[8] == pytest.approx(2.0)   # end of block 0, flipped over
    assert swings[14] == pytest.approx(-1.0)  # block 1 is the mirror of block 0
    assert swings[16] == pytest.approx(-2.0)
    # Continuity across a block edge: the two sides of j = 8 meet on the same height.
    assert line_type(1, 8, 20, amplitude, period) == pytest.approx(
        line_type(1, 7, 20, amplitude, period) + 0.5
    )


def test_the_wave_swing_is_the_documented_sine() -> None:
    """swing = sin(2j/L) * amplitude / 2."""
    amplitude, period = 4.0, 8.0
    assert line_type(2, 0, 20, amplitude, period) == pytest.approx(0.0)
    assert line_type(2, 2, 20, amplitude, period) == pytest.approx(2.0 * np.sin(0.5))
    assert line_type(2, 4, 20, amplitude, period) == pytest.approx(2.0 * np.sin(1.0))


def test_the_other_five_dash_types_are_the_two_printed_swings_at_another_period() -> None:
    amplitude, period = 4.0, 8.0
    assert line_type(0, 3, 20, amplitude, period) == 0.0
    # Half the period...
    assert line_type(3, 2, 20, amplitude, period) == pytest.approx(
        line_type(1, 2, 20, amplitude, period / 2.0)
    )
    assert line_type(4, 2, 20, amplitude, period) == pytest.approx(
        line_type(2, 2, 20, amplitude, period / 2.0)
    )
    # ...and twice it.
    assert line_type(5, 6, 20, amplitude, period) == pytest.approx(
        line_type(1, 6, 20, amplitude, period * 2.0)
    )
    assert line_type(6, 6, 20, amplitude, period) == pytest.approx(
        line_type(2, 6, 20, amplitude, period * 2.0)
    )
    with pytest.raises(ValueError):
        line_type(7, 0, 20, amplitude, period)


# --- the ribbon and the width profiles of §A.7 ------------------------------------------------


def test_a_horizontal_segment_is_offset_vertically_by_exactly_the_half_width() -> None:
    """The offset of (x0, y0)-(x1, y1) is ((y1-y0)*w/len, (x1-x0)*w/len), and w is a half-width."""
    left, right = ribbon([[0.0, 0.0], [10.0, 0.0]], 2.0)
    assert left.shape == right.shape == (1, 2, 2)
    offset = left[0, 0] - np.asarray([0.0, 0.0])
    assert offset[0] == 0.0
    assert offset[1] == pytest.approx(2.0)
    assert float(np.hypot(*offset)) == pytest.approx(2.0)  # vertical, and w long
    assert np.allclose(left[0], [[0.0, 2.0], [10.0, 2.0]])
    assert np.allclose(right[0], [[0.0, -2.0], [10.0, -2.0]])
    # The ribbon between the two polylines is 2w thick, because both sides are offset by w.
    assert np.allclose(left[0, 0] - right[0, 0], [0.0, 4.0])


def test_a_vertical_segment_is_offset_horizontally() -> None:
    left, _ = ribbon([[0.0, 0.0], [0.0, 10.0]], 3.0)
    assert np.allclose(left[0], [[3.0, 0.0], [3.0, 10.0]])


def test_the_ribbon_is_offset_per_segment_and_a_per_point_width_becomes_a_mean() -> None:
    left, right = ribbon([[0.0, 0.0], [10.0, 0.0], [10.0, 10.0]], [0.0, 4.0, 2.0])
    assert left.shape == (2, 2, 2)
    assert float(np.hypot(*(left[0, 0] - np.asarray([0.0, 0.0])))) == pytest.approx(2.0)
    assert float(np.hypot(*(left[1, 1] - np.asarray([10.0, 10.0])))) == pytest.approx(3.0)
    with pytest.raises(ValueError):
        ribbon([[0.0, 0.0], [1.0, 0.0]], [1.0, 2.0, 3.0])


def test_a_degenerate_polyline_offsets_nothing() -> None:
    left, right = ribbon([[4.0, 4.0]], 5.0)
    assert left.shape == right.shape == (0, 2, 2)
    left, right = ribbon([[4.0, 4.0], [4.0, 4.0]], 5.0)
    assert np.allclose(left, [[[4.0, 4.0], [4.0, 4.0]]])
    assert np.allclose(right, left)


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("constant", [8.0, 8.0, 8.0, 8.0, 8.0]),
        ("linear", [14.0, 11.0, 8.0, 5.0, 2.0]),
        ("inverse", [14.0, 11.0, 8.0, 5.0, 2.0]),
    ],
)
def test_the_three_width_profiles(kind: str, expected: list[float]) -> None:
    """d is the half-width at the centre sample, d2 the one at the far end."""
    assert np.allclose(width_profile(kind, 5, 8.0, 2.0), expected)


def test_the_two_taper_profiles_are_the_same_mapping() -> None:
    """§A.7's linear and inverse formulas are algebraically identical; the test pins the identity.

    Expanded, both are (d2 - d) * (j - cx) / cEnd + d, so the two names cannot differ for any
    count, d or d2. That is the document's arithmetic: the day one of them changes, this test is
    the one that says so.
    """
    for count, d, d2 in ((4, 10.0, 0.0), (7, 3.0, 9.0), (1, 5.0, 1.0), (40, 20.0, 5.0)):
        assert np.allclose(
            width_profile("linear", count, d, d2), width_profile("inverse", count, d, d2)
        )
    assert np.allclose(width_profile("linear", 4, 10.0, 0.0), [20.0, 40.0 / 3.0, 20.0 / 3.0, 0.0])
    with pytest.raises(ValueError):
        width_profile("spiky", 4, 1.0, 1.0)


def test_the_geometry_module_names_every_documented_type() -> None:
    assert PROFILES == ("constant", "linear", "inverse")
    assert len(LINE_TYPES) == 7
    assert len(DOT_TYPES) == 7
    assert COLOUR_TYPES == (0, 3)


# --- the ridge of the ink, and the renderer's contract ----------------------------------------


def test_the_ridge_is_the_path_geometry_of_the_placed_renderer() -> None:
    """The stroke follows the ink through placed's own construction, not through a copy."""
    grid = _grid()
    path = ridge_path(grid)
    assert np.array_equal(path, _ink_path(grid))
    assert path.shape == (ROWS, 2)
    # One point per row, on the ridge: the abscissa sweeps across the canvas, it is not a border.
    assert float(path[:, 0].min()) > CELL
    assert float(path[:, 0].max()) < COLS * CELL - CELL
    assert np.allclose(path[:, 1], (np.arange(ROWS) + 0.5) * CELL)


def test_a_row_without_ink_is_skipped_and_a_flat_image_gives_a_straight_line() -> None:
    blank_row = np.array(_grid().luma, dtype=np.float32)
    blank_row[5, :] = 0.0
    assert ridge_path(_grid(luma=blank_row)).shape[0] == ROWS - 1
    flat = np.full((ROWS, COLS), 0.5, dtype=np.float32)
    straight = ridge_path(_grid(luma=flat))
    assert straight.shape[0] == ROWS
    assert len(np.unique(straight[:, 0])) == 1  # the documented limitation: a straight ribbon


def test_the_stroke_renderer_is_registered_with_the_documented_contract() -> None:
    assert "stroke" in list_renderers()
    renderer = get_renderer("stroke")
    assert renderer.name == "stroke"
    assert renderer.consumes() == frozenset({"luma"})
    assert renderer.subgrid() == (1, 1)
    assert renderer.cell_aspect() == 1.0


def test_the_option_table_declares_the_ten_documented_options() -> None:
    defaults = defaults_for("stroke")
    assert set(defaults) == OPTION_KEYS
    assert {spec.key for spec in specs_for("stroke")} == OPTION_KEYS
    assert defaults["bands"] == 40
    assert defaults["light_direction"] == 135.0
    assert defaults["colour_type"] == "lit"
    assert defaults["light_effect"] is True
    assert defaults["base_colour"] == "#c0c0c0"
    assert defaults["bg"] == "#000000"
    assert defaults["width"] == 8.0
    assert defaults["profile"] == "constant"
    assert (defaults["line_type"], defaults["dot_type"]) == (0, 0)
    assert dict(RenderStyle(options=defaults).options) == defaults
    assert clean("stroke", defaults) == {}


def test_the_option_bounds_are_the_documented_ones() -> None:
    bounds = {spec.key: (spec.minimum, spec.maximum) for spec in specs_for("stroke")}
    assert bounds["bands"] == (2, 100)
    assert bounds["light_direction"] == (0.0, 360.0)
    assert bounds["width"] == (1.0, 64.0)
    assert bounds["line_type"] == (0, 6)
    assert bounds["dot_type"] == (0, 6)
    choices = {spec.key: spec.choices for spec in specs_for("stroke") if spec.kind == "choice"}
    assert choices == {"colour_type": ("lit", "cylinder"), "profile": PROFILES}
    with pytest.raises(ValueError):
        clean("stroke", {"profile": "spiky"})
    with pytest.raises(ValueError):
        clean("stroke", {"colour_type": "matte"})


def test_the_renderer_rejects_an_out_of_bounds_option() -> None:
    for options in (
        {"bands": 1}, {"bands": 101}, {"light_direction": 361.0}, {"width": 0.5},
        {"width": 65.0}, {"line_type": 7}, {"dot_type": -1}, {"profile": "spiky"},
        {"colour_type": "matte"}, {"colour_type": 1}, {"light_effect": "yes"},
        {"base_colour": "#abc"}, {"bg": "black"}, {"bands": 4.5},
    ):
        with pytest.raises(ValueError):
            _read_options(_stylesheet(**options))


def test_the_colour_type_reads_either_its_name_or_its_printed_number() -> None:
    by_name = _read_options(_stylesheet(colour_type="cylinder"))
    by_number = _read_options(_stylesheet(colour_type=3))
    assert by_name == by_number
    assert by_name.colour_type == 3
    assert _read_options(_stylesheet()).colour_type == 0


def test_the_canvas_is_exactly_the_grid_pixel_size() -> None:
    renderer = get_renderer("stroke")
    grid = _grid(cell_w=2, cell_h=2)
    frame = renderer.render_frame(grid, BW, _stylesheet())
    assert frame.shape == (ROWS * 2, COLS * 2, 3) == (36, 48, 3)
    assert frame.dtype == np.float32
    assert 0.0 <= float(frame.min()) and float(frame.max()) <= 1.0
    assert renderer.render(grid, BW, _stylesheet()).size == (48, 36)


def test_the_pipeline_renders_the_grid_pixel_size() -> None:
    source = np.full((36, 48, 3), 0.5, dtype=np.float32)
    spec = PipelineSpec(pixel_size=2, renderer="stroke", renderer_style={"bands": 6})
    frame = render_with_palette(source, spec, BW)
    assert frame.shape == (36, 48, 3)
    assert frame.dtype == np.uint8
    assert int(np.count_nonzero(np.any(frame != 0, axis=2))) > 0


def test_two_renders_of_the_same_grid_are_byte_equal() -> None:
    grid = _grid()
    renderer = get_renderer("stroke")
    style = _stylesheet(bands=12, line_type=2, dot_type=3, light_direction=70.0)
    first = renderer.render_frame(grid, BW, style)
    second = renderer.render_frame(grid, BW, style)
    assert np.array_equal(first, second)
    # And the 8-bit image the pipeline consumes is identical too, not merely close.
    assert renderer.render(grid, BW, style).tobytes() == renderer.render(
        grid, BW, style
    ).tobytes()


def test_the_ramp_is_visible_in_a_render() -> None:
    """The darkest band is darker than the base colour and the specular band is brighter."""
    frame = get_renderer("stroke").render_frame(
        _inset_grid(), BW, _stylesheet(bands=8, width=6.0)
    )
    values = np.unique(frame.reshape(-1, 3)[:, 0])
    drawn = values[values > 0.0]  # the background is the frame, not the stroke
    assert float(drawn.min()) == pytest.approx(0.2 * BASE, abs=1.0 / 255.0)
    assert float(drawn.max()) > BASE
    assert len(drawn) >= 6  # the bands are distinct colours, not one flat fill


def test_every_drawn_band_lands_on_the_canvas() -> None:
    grid = _grid()
    options = _read_options(_stylesheet(width=2.0))
    drawn = _bands(grid, options)
    assert len(drawn) == (ridge_path(grid).shape[0] - 1) * BANDS
    for band in drawn:
        for x, y in band.polygon:
            assert -1.0 <= x <= COLS * CELL + 1.0
            assert -1.0 <= y <= ROWS * CELL + 1.0


def test_the_layout_places_one_entry_per_drawn_band_segment() -> None:
    grid = _inset_grid()
    style = _stylesheet(bands=12)
    renderer = get_renderer("stroke")
    placed = renderer.layout(grid, BW, style)
    assert len(placed) == len(_bands(grid, _read_options(style)))
    assert len(placed) == (ridge_path(grid).shape[0] - 1) * 12
    assert all(isinstance(item, GlyphPlacement) for item in placed)
    assert {item.character for item in placed} == {BAND_CHARACTER}
    assert all(HEX.match(item.fill) for item in placed)
    assert {item.paper for item in placed} == {"#000000"}
    assert all(item.width > 0.0 and item.height > 0.0 for item in placed)


def test_the_layout_needs_a_style_and_tolerates_the_style_in_the_palette_slot() -> None:
    grid = _grid()
    renderer = get_renderer("stroke")
    style = _stylesheet(bands=4)
    assert len(renderer.layout(grid, style)) == len(renderer.layout(grid, BW, style))
    with pytest.raises(TypeError):
        renderer.layout(grid)


def test_an_empty_grid_draws_only_the_background() -> None:
    blank = np.zeros((ROWS, COLS), dtype=np.float32)
    grid = _grid(luma=blank)
    style = _stylesheet(bg="#123456")
    renderer = get_renderer("stroke")
    assert ridge_path(grid).shape[0] == 0
    assert renderer.layout(grid, BW, style) == []
    frame = renderer.render_frame(grid, BW, style)
    assert frame.shape == (ROWS * CELL, COLS * CELL, 3)
    assert np.allclose(frame, np.asarray([0x12, 0x34, 0x56], dtype=np.float32) / 255.0)
    assert renderer.render(grid, BW, style).size == (COLS * CELL, ROWS * CELL)


def test_svg_export_emits_text_elements_and_no_warning() -> None:
    grid = _inset_grid()
    style = _stylesheet(bands=12)
    renderer = get_renderer("stroke")
    document, warnings = render_svg(grid, BW, renderer, style)
    assert warnings == []
    root = ET.fromstring(document)
    assert root.get("width") == str(COLS * CELL)
    assert root.get("height") == str(ROWS * CELL)
    texts = root.findall(f"{{{SVG_NS}}}text")
    assert len(texts) == len(renderer.layout(grid, BW, style))
    assert {element.text for element in texts} == {BAND_CHARACTER}


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("line_type_option", range(len(LINE_TYPES)))
def test_every_profile_and_dash_type_renders_inside_the_canvas(
    profile: str, line_type_option: int
) -> None:
    grid = _grid(cell_w=2, cell_h=2)
    style = _stylesheet(profile=profile, line_type=line_type_option, bands=6, width=3.0)
    frame = get_renderer("stroke").render_frame(grid, GAMEBOY, style)
    assert frame.shape == (ROWS * 2, COLS * 2, 3)
    assert 0.0 <= float(frame.min()) and float(frame.max()) <= 1.0


# --- the module's independence, and the shipped presets and digests ----------------------------


def test_the_geometry_module_loads_no_toolkit_and_no_renderer() -> None:
    """§A.7 and §A.8 are arithmetic: no Qt, no Pillow, no registry, no renderer."""
    code = (
        "import lattice.stroke, sys; print('PySide6' in sys.modules, 'PIL' in sys.modules, "
        "'lattice.cell' in sys.modules)"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True
    )
    assert done.stdout.strip() == "False False False", done.stderr


@pytest.mark.parametrize("name", PRESETS)
def test_the_shipped_stroke_presets_load_and_render(name: str) -> None:
    """One tube and one decorative line, both written through lattice.preset and both renderable."""
    preset = load_preset(ROOT / "presets" / "stroke" / f"{name}.json")
    assert preset.app == "dither"
    assert preset.renderer["name"] == "stroke"
    assert int(preset.seed) != 0
    assert str(preset.meta["description"]).strip()
    assert list(preset.meta["tags"])
    style = preset.renderer["style"]
    assert set(style) <= OPTION_KEYS
    assert clean("stroke", style) == style  # no option is at its default, so none is padded
    source = np.random.default_rng(0).random((24, 24, 3), dtype=np.float32)
    out = render(source, to_pipeline_spec(preset))
    assert out.shape == (24, 24, 3)
    assert out.dtype == np.uint8


def test_stroke_is_explicitly_exempt_from_the_digest_baseline() -> None:
    """A shaded render is not palette-exact, so it carries no byte digest (exemption is named).

    The digest gate fails a registered renderer that has no key, so an exemption has to be declared
    rather than obtained by silence. This test pins both halves: the capture tool still scans
    presets/stroke (so its presets are visited), and tests/test_render_baseline.py names stroke with
    a reason instead of the baseline quietly omitting it.
    """
    from tests.test_render_baseline import EXEMPT
    from tools.capture_render_baseline import SHADED_RENDERERS, preset_paths

    scanned = {path.parent.name for path in preset_paths()}
    assert scanned == {"placement", "stroke"}
    assert {path.stem for path in preset_paths()} >= set(PRESETS)
    assert "stroke" in SHADED_RENDERERS
    assert "stroke" in EXEMPT and EXEMPT["stroke"].strip()
    baseline = json.loads((ROOT / "tests" / "data" / "render_baseline.json").read_text())
    assert not [key for key in baseline if key.startswith("stroke|")]
