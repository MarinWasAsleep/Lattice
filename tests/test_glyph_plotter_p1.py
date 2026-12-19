"""Tests for Lot P1.3B: plotter engraving/contour modes, Glyph options, ramps and ANSI."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

import lattice.renderers  # noqa: F401  (registers the built-in renderers)
from lattice.cell import CellGrid, RenderStyle, get_renderer
from lattice.plotter import (
    MODES,
    generate_contour_lines,
    generate_paths,
    generate_wavy_intaglio,
)
from lattice.renderers import options as option_tools
from lattice.renderers.glyph_ramp import GlyphRampRenderer, _font_size
from lattice.renderers.plotter import PlotterRenderer
from lattice.svg import render_svg
from lattice.svg_plotter import render_plotter_svg
from lattice.textout import FORMATS, render_text

ROOT = Path(__file__).resolve().parents[1]
RAMPS_FILE = ROOT / "lattice" / "data" / "ramps.json"
BW = np.array([[0.0, 0.0, 0.0], [1.0, 1.0, 1.0]], dtype=np.float32)
RGB = np.array(
    [
        [0.0, 0.0, 0.0],
        [1.0, 0.0, 0.0],
        [0.0, 0.0, 1.0],
        [1.0, 1.0, 1.0],
    ],
    dtype=np.float32,
)
SGR = re.compile(r"\x1b\[([0-9;]*)m")


def _grid(
    luma: np.ndarray,
    index: np.ndarray | None = None,
    *,
    alpha: np.ndarray | None = None,
    cell_w: int = 2,
    cell_h: int = 2,
) -> CellGrid:
    """Build a synthetic CellGrid with optional palette indices and alpha plane."""
    luma_f = np.ascontiguousarray(luma, dtype=np.float32)
    rows, cols = luma_f.shape
    idx = (
        np.zeros((rows, cols), dtype=np.int32)
        if index is None else np.ascontiguousarray(index, dtype=np.int32)
    )
    return CellGrid(
        cols=cols,
        rows=rows,
        cell_w=cell_w,
        cell_h=cell_h,
        index=idx,
        coverage=luma_f.copy(),
        luma=luma_f.copy(),
        samples=luma_f[:, :, None],
        alpha=None if alpha is None else np.ascontiguousarray(alpha, dtype=np.float32),
    )


def _cells_of_points(points: np.ndarray, grid: CellGrid) -> tuple[np.ndarray, np.ndarray]:
    """Return the (rows, cols) cell indices hit by canvas points."""
    cols = np.clip((points[:, 0] / grid.cell_w).astype(np.intp), 0, grid.cols - 1)
    rows = np.clip((points[:, 1] / grid.cell_h).astype(np.intp), 0, grid.rows - 1)
    return rows, cols


# --- plotter modes: wavy_intaglio and contour_lines -------------------------------


def test_plotter_modes_declare_the_new_generators() -> None:
    assert {"wavy_intaglio", "contour_lines"} <= set(MODES)


def test_wavy_intaglio_is_deterministic_coloured_and_exportable() -> None:
    luma = np.linspace(0.0, 0.9, 48, dtype=np.float32)[None, :].repeat(48, axis=0)
    index = np.zeros((48, 48), dtype=np.int32)
    index[:, 24:] = 1
    grid = _grid(luma, index=index)

    first = generate_wavy_intaglio(grid, spacing=6.0, angle=30.0)
    repeat = generate_wavy_intaglio(grid, spacing=6.0, angle=30.0)
    assert first and len(first) == len(repeat)
    for pa, pb in zip(first, repeat, strict=True):
        assert np.array_equal(pa.points, pb.points)
        assert pa.palette_index == pb.palette_index
        assert pa.points.shape[0] >= 2
    assert {p.palette_index for p in first} <= {0, 1}
    assert set(p.palette_index for p in first) == {0, 1}

    svg_text, final_paths, layers = render_plotter_svg(first, BW, width=96, height=96)
    assert layers == 2
    assert 0 < len(final_paths) <= len(first)
    assert "<svg" in svg_text and 'fill="none"' in svg_text


def test_wavy_intaglio_cuts_light_regions_and_alpha_holes() -> None:
    luma = np.full((40, 40), 0.1, dtype=np.float32)
    luma[:, 20:] = 1.0  # ink = 0, below threshold
    alpha = np.ones((40, 40), dtype=np.float32)
    alpha[10:20, 5:15] = 0.0
    grid = _grid(luma, alpha=alpha)

    paths = generate_wavy_intaglio(grid, spacing=5.0, angle=20.0, threshold=0.08)
    assert paths
    for path in paths:
        rows, cols = _cells_of_points(path.points, grid)
        assert not np.any(cols >= 20), "wavy stroke entered a light region"
        assert not np.any(alpha[rows, cols] <= 0.0), "wavy stroke entered an alpha hole"


def test_wavy_intaglio_amplitude_changes_geometry() -> None:
    luma = np.full((32, 32), 0.2, dtype=np.float32)
    grid = _grid(luma)
    flat = generate_wavy_intaglio(grid, spacing=6.0, angle=0.0, amplitude=0.0)
    wavy = generate_wavy_intaglio(grid, spacing=6.0, angle=0.0, amplitude=2.0)
    assert flat and wavy
    assert float(np.ptp(flat[0].points[:, 1])) == 0.0
    assert float(np.ptp(wavy[0].points[:, 1])) > 0.5
    assert not np.array_equal(flat[0].points, wavy[0].points)


def test_wavy_intaglio_dispatch_and_validation() -> None:
    grid = _grid(np.full((16, 16), 0.2, dtype=np.float32))
    assert generate_paths(grid, mode="wavy_intaglio", spacing=6.0, angle=10.0)
    with pytest.raises(ValueError):
        generate_wavy_intaglio(grid, spacing=float("nan"))
    with pytest.raises(ValueError):
        generate_wavy_intaglio(grid, amplitude=float("inf"))
    with pytest.raises(ValueError):
        generate_wavy_intaglio(grid, threshold=-0.1)


def test_wavy_intaglio_tiny_spacing_is_floored_and_terminates() -> None:
    grid = _grid(np.full((12, 12), 0.2, dtype=np.float32), cell_w=4, cell_h=4)
    baseline = generate_wavy_intaglio(grid, spacing=1.0, angle=0.0)
    paths = generate_wavy_intaglio(grid, spacing=1e-300, angle=0.0)
    assert len(paths) == len(baseline)
    assert all(path.points.shape[0] >= 2 for path in paths)


def test_contour_lines_extract_topographic_isolines() -> None:
    ramp = np.linspace(0.0, 1.0, 32, dtype=np.float32)
    luma = np.repeat(ramp[None, :], 32, axis=0)
    index = np.zeros((32, 32), dtype=np.int32)
    index[:, 16:] = 1
    grid = _grid(luma, index=index)

    paths = generate_contour_lines(grid, levels=8, smooth=1)
    repeat = generate_contour_lines(grid, levels=8, smooth=1)
    assert len(paths) >= 8
    assert len(paths) == len(repeat)
    for pa, pb in zip(paths, repeat, strict=True):
        assert np.array_equal(pa.points, pb.points)
        assert pa.palette_index == pb.palette_index
        assert pa.points.shape[0] >= 2
        assert bool(np.all(np.isfinite(pa.points)))
    assert set(p.palette_index for p in paths) <= {0, 1}
    assert set(p.palette_index for p in paths) == {0, 1}

    # More levels means more contours; a flat field has no isolines at all.
    assert len(generate_contour_lines(grid, levels=3, smooth=1)) < len(paths)
    flat = _grid(np.full((8, 8), 0.5, dtype=np.float32))
    assert generate_contour_lines(flat) == []
    assert generate_contour_lines(_grid(np.full((1, 1), 0.5, dtype=np.float32))) == []


def test_contour_lines_respect_alpha_and_validation() -> None:
    ramp = np.linspace(0.0, 1.0, 32, dtype=np.float32)
    luma = np.repeat(ramp[None, :], 32, axis=0)
    alpha = np.ones((32, 32), dtype=np.float32)
    alpha[8:24, 8:24] = 0.0
    grid = _grid(luma, alpha=alpha)
    paths = generate_contour_lines(grid, levels=6, smooth=1)
    assert paths
    for path in paths:
        rows, cols = _cells_of_points(path.points, grid)
        assert not np.any(alpha[rows, cols] <= 0.0)

    assert generate_paths(grid, mode="contour_lines", levels=4, smooth=0)
    with pytest.raises(ValueError):
        generate_contour_lines(grid, levels=0)
    with pytest.raises(ValueError):
        generate_contour_lines(grid, levels=100)
    with pytest.raises(ValueError):
        generate_contour_lines(grid, levels=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        generate_contour_lines(grid, smooth=-1)
    assert generate_contour_lines(grid, levels=np.int64(4), smooth=1)


def test_plotter_renderer_exposes_new_modes_and_default_options() -> None:
    luma = np.linspace(0.05, 0.95, 24, dtype=np.float32)[None, :].repeat(24, axis=0)
    grid = _grid(luma)
    renderer = get_renderer("plotter")
    assert isinstance(renderer, PlotterRenderer)
    for mode in ("wavy_intaglio", "contour_lines"):
        style = RenderStyle(options={"mode": mode})
        assert renderer.paths_for(grid, BW, style)
        image = renderer.render(grid, BW, style)
        assert image.size == (48, 48)

    specs = {spec.key: spec for spec in option_tools.specs_for("plotter")}
    assert set(specs["mode"].choices) == {
        "stipple", "flow_field", "hatching", "wavy_intaglio", "contour_lines",
    }
    for key in ("frequency", "amplitude", "threshold", "levels", "smooth"):
        assert key in specs
    defaults = option_tools.defaults_for("plotter")
    assert option_tools.clean("plotter", defaults) == {}
    plain = np.asarray(renderer.render(grid, BW, RenderStyle(options={})))
    with_defaults = np.asarray(renderer.render(grid, BW, RenderStyle(options=defaults)))
    assert np.array_equal(plain, with_defaults)

    defaults = option_tools.defaults_for("glyph_ramp")
    glyph_specs = {spec.key: spec for spec in option_tools.specs_for("glyph_ramp")}
    assert (glyph_specs["character_offset"].kind, glyph_specs["character_offset"].default) == (
        "int", 0)
    assert (glyph_specs["character_offset"].minimum, glyph_specs["character_offset"].maximum) == (
        -32, 32)
    assert (glyph_specs["size_by_luma"].kind, glyph_specs["size_by_luma"].default) == (
        "bool", False)
    assert option_tools.clean("glyph_ramp", defaults) == {}


# --- Glyph improvements: character_offset and Text-as-Halftone ---------------------


def test_glyph_character_offset_shifts_cyclically_and_zero_is_identical() -> None:
    luma = np.linspace(0.0, 1.0, 10, dtype=np.float32)[None, :]
    grid = _grid(luma)
    renderer = GlyphRampRenderer()
    base_chars = [e.character for e in renderer.layout(grid, BW, RenderStyle(options={}))]
    zero_chars = [
        e.character
        for e in renderer.layout(grid, BW, RenderStyle(options={"character_offset": 0}))
    ]
    assert zero_chars == base_chars

    shifted = [
        e.character
        for e in renderer.layout(grid, BW, RenderStyle(options={"character_offset": 2}))
    ]
    ramp = "@%#*+=-:. "
    count = len(ramp)
    assert shifted == [ramp[(ramp.index(char) + 2) % count] for char in base_chars]
    wrapped = [
        e.character
        for e in renderer.layout(grid, BW, RenderStyle(options={"character_offset": -1}))
    ]
    assert wrapped == [ramp[(ramp.index(char) - 1) % count] for char in base_chars]

    plain_pixels = np.asarray(renderer.render(grid, BW, RenderStyle(options={})))
    zero_pixels = np.asarray(
        renderer.render(grid, BW, RenderStyle(options={"character_offset": 0}))
    )
    assert np.array_equal(plain_pixels, zero_pixels)


@pytest.mark.parametrize("bad", [33, -33, 1.5, "2", True])
def test_glyph_character_offset_rejects_invalid_values(bad: object) -> None:
    grid = _grid(np.zeros((1, 2), dtype=np.float32))
    with pytest.raises(ValueError, match="character_offset"):
        GlyphRampRenderer().render(
            grid, BW, RenderStyle(options={"character_offset": bad})
        )


def test_glyph_size_by_luma_scales_glyphs_dark_to_light() -> None:
    luma = np.array([[0.0, 0.25, 0.5, 0.75, 1.0]], dtype=np.float32)
    grid = _grid(luma, cell_w=8, cell_h=16)
    renderer = GlyphRampRenderer()
    base = _font_size(8, 16, None)
    placed = renderer.layout(
        grid, BW, RenderStyle(options={"size_by_luma": True})
    )
    sizes = [entry.size for entry in placed]
    assert all(size is not None and size > 0 for size in sizes)
    assert sizes == sorted(sizes, reverse=True)
    assert sizes[0] == float(base)
    assert sizes[-1] < sizes[0]
    assert sizes[-1] >= max(1.0, round(base * 0.35) - 1)

    default_placed = renderer.layout(grid, BW, RenderStyle(options={}))
    assert all(entry.size is None for entry in default_placed)
    plain = np.asarray(renderer.render(grid, BW, RenderStyle(options={})))
    spelled = np.asarray(
        renderer.render(
            grid,
            BW,
            RenderStyle(options={"size_by_luma": False, "character_offset": 0}),
        )
    )
    assert np.array_equal(plain, spelled)
    scaled = np.asarray(
        renderer.render(grid, BW, RenderStyle(options={"size_by_luma": True}))
    )
    assert not np.array_equal(plain, scaled)


def test_glyph_size_by_luma_stays_coherent_with_svg_export() -> None:
    luma = np.array([[0.0, 0.25, 0.5, 0.75, 1.0]], dtype=np.float32)
    grid = _grid(luma, cell_w=8, cell_h=16)
    renderer = GlyphRampRenderer()
    style = RenderStyle(options={"size_by_luma": True})
    placed = renderer.layout(grid, BW, style)
    for col, entry in enumerate(placed):
        assert entry.size is not None
        if entry.size < grid.cell_h:
            assert entry.x == pytest.approx(
                col * grid.cell_w + (grid.cell_w - entry.size) / 2.0
            )
            assert entry.y == pytest.approx((grid.cell_h - entry.size) / 2.0)
    reduced = [
        (col, entry) for col, entry in enumerate(placed)
        if entry.size is not None and entry.size < max(e.size or 0.0 for e in placed)
    ]
    assert reduced
    for col, entry in reduced:
        assert entry.x > col * grid.cell_w
        assert entry.y > 0.0

    page, warnings = render_svg(grid, BW, renderer, style)
    assert not warnings
    font_sizes = {
        int(float(value))
        for value in re.findall(r'font-size="([^"]+)"', page)
    }
    assert font_sizes == {int(entry.size) for entry in placed if entry.size is not None}
    assert len(font_sizes) > 1
    elements = re.findall(
        r'<text x="([^"]+)" y="([^"]+)"[^>]*font-size="([^"]+)"', page
    )
    assert len(elements) == len(placed)
    for (x_text, y_text, size_text), entry in zip(elements, placed, strict=True):
        assert entry.size is not None
        assert float(x_text) == pytest.approx(entry.x)
        assert float(y_text) == pytest.approx(entry.y + 0.8 * entry.size)
        assert int(float(size_text)) == int(entry.size)


# --- Historical ramps ---------------------------------------------------------------


def _valid_catalogue() -> dict:
    """Return the shipped ramps document and check its schema basics."""
    return json.loads(RAMPS_FILE.read_text(encoding="utf-8"))


def test_historical_ramp_categories_are_present_and_valid() -> None:
    doc = _valid_catalogue()
    categories = {category["id"]: category for category in doc["categories"]}
    assert {"cp437", "petscii", "box_drawing"} <= set(categories)
    assert categories["cp437"]["name"] == "CP437 / DOS"
    assert categories["petscii"]["name"] == "PETSCII / C64"
    assert categories["box_drawing"]["name"] == "Box Drawing"

    for category_id in ("cp437", "petscii", "box_drawing"):
        category = categories[category_id]
        ladder = category["ladder"]
        assert len(set(ladder)) == len(ladder)
        assert ladder[0] not in " ·"
        assert ladder[-1] == " "
        assert 1 <= len(category["ramps"]) <= 4
        for ramp in category["ramps"]:
            assert ramp["script"] == "latin"
            assert 2 <= len(ramp["ramp"]) <= len(ladder)
            positions = [ladder.index(char) for char in ramp["ramp"]]
            assert positions == sorted(set(positions))

    box = next(ramp["ramp"] for ramp in categories["box_drawing"]["ramps"]
               if ramp["id"] == "box_junctions")
    assert set("╋╬╂┿┼─│") <= set(box)


# --- ANSI 16 and 256 colour export --------------------------------------------------


def _ansi_text(style: dict[str, object], **kwargs: object) -> str:
    grid = _grid(np.zeros((1, 1), dtype=np.float32))
    return render_text(
        grid, BW, get_renderer("glyph_ramp"), RenderStyle(options=style), **kwargs
    )


def test_textout_keeps_the_historical_formats_tuple() -> None:
    assert FORMATS == ("txt", "ansi", "html")
    grid = _grid(np.zeros((2, 2), dtype=np.float32))
    renderer = get_renderer("glyph_ramp")
    assert render_text(grid, BW, renderer, fmt="ansi", color_mode="truecolor") == render_text(
        grid, BW, renderer, fmt="ansi"
    )


def test_ansi_256_maps_to_xterm_cube_and_grey_ramp() -> None:
    black_on_white = _ansi_text({"fg": "#000000", "bg": "#ffffff"}, fmt="ansi",
                                color_mode="256")
    assert "\x1b[48;5;231m" in black_on_white  # pure white cube corner
    assert "\x1b[38;5;16m" in black_on_white  # pure black cube corner
    assert "\x1b[48;5;231m\x1b[38;5;16m" in black_on_white

    red_on_black = _ansi_text({"fg": "#ff0000", "bg": "#000000"}, fmt="ansi256")
    assert "\x1b[48;5;16m" in red_on_black
    assert "\x1b[38;5;196m" in red_on_black  # pure red cube corner
    assert SGR.findall(red_on_black)
    assert all(
        sequence in {"0"} or sequence.startswith(("38;5;", "48;5;"))
        for sequence in SGR.findall(red_on_black)
    )

    grey_on_white = _ansi_text({"fg": "#080808", "bg": "#ffffff"}, fmt="ansi",
                               color_mode="256")
    assert "\x1b[38;5;232m" in grey_on_white  # first step of the 24-grey ramp


def test_ansi_16_emits_standard_sgr_codes() -> None:
    black_on_white = _ansi_text({"fg": "#000000", "bg": "#ffffff"}, fmt="ansi",
                                color_mode="16")
    assert "\x1b[107m" in black_on_white  # bright white background
    assert "\x1b[30m" in black_on_white  # black foreground
    assert "\x1b[48;2;" not in black_on_white and "\x1b[38;2;" not in black_on_white

    red_on_dark_red = _ansi_text({"fg": "#ff0000", "bg": "#800000"}, fmt="ansi16")
    assert "\x1b[41m" in red_on_dark_red  # dark red background
    assert "\x1b[91m" in red_on_dark_red  # bright red foreground
    bright_bg = _ansi_text({"fg": "#000000", "bg": "#ff0000"}, fmt="ansi",
                           color_mode="16")
    assert "\x1b[101m" in bright_bg  # bright red background


def test_ansi_rejects_unknown_colour_mode() -> None:
    with pytest.raises(ValueError, match="8"):
        _ansi_text({}, fmt="ansi", color_mode="8")
    with pytest.raises(ValueError, match="ansi256"):
        _ansi_text({}, fmt="ansi256", color_mode="16")
    with pytest.raises(ValueError, match="ansi16"):
        _ansi_text({}, fmt="ansi16", color_mode="256")
    assert _ansi_text({}, fmt="ansi256", color_mode="256") == _ansi_text({}, fmt="ansi256")


def test_p1_modules_import_without_qt() -> None:
    snippet = (
        f"import sys; sys.path.insert(0, {str(ROOT)!r}); "
        "import lattice.plotter, lattice.renderers.plotter; "
        "import lattice.renderers.options, lattice.renderers.glyph_ramp; "
        "import lattice.textout; "
        "assert 'PySide6' not in sys.modules, 'PySide6 was imported'"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", snippet],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
