"""Tests for Lot R4: transparent RGBA raster & SVG support across all 10 renderers."""

from __future__ import annotations

import numpy as np
import pytest

import lattice.dither  # noqa: F401
import lattice.renderers  # noqa: F401
from lattice.cell import CellGrid, RenderStyle, get_renderer
from lattice.modes.glyph.document import grid_bundle
from lattice.pipeline import PaletteSpec, PipelineSpec, render, render_rgba
from lattice.renderers.options import specs_for, valid
from lattice.svg import render_svg
from lattice.svg_plotter import render_plotter_svg

ALL_NON_PIXEL = (
    "glyph_ramp",
    "glyph_shape",
    "braille",
    "quadrant",
    "sextant",
    "half_block",
    "text",
    "placed",
    "stroke",
    "plotter",
)

BW = PaletteSpec(source="custom", colors=["#000000", "#FFFFFF"])
RED_BW = PaletteSpec(source="custom", colors=["#000000", "#FF0000", "#FFFFFF"])


def _bg_key(renderer_name: str) -> str:
    """Return the background style key of a renderer ('background' for plotter, else 'bg')."""
    return "background" if renderer_name == "plotter" else "bg"


def _circle_rgba(
    size: int = 64, *, rgb: tuple[float, float, float] = (0.2, 0.2, 0.2)
) -> np.ndarray:
    """Return a float32 (size, size, 4) dark circle on a fully transparent background."""
    yy, xx = np.mgrid[0:size, 0:size].astype(np.float32)
    cy = (size - 1) / 2.0
    cx = (size - 1) / 2.0
    dist = np.hypot(xx - cx, yy - cy)
    alpha = (dist <= size * 0.30).astype(np.float32)
    out = np.zeros((size, size, 4), dtype=np.float32)
    active = alpha > 0.0
    out[active, 0] = rgb[0]
    out[active, 1] = rgb[1]
    out[active, 2] = rgb[2]
    out[:, :, 3] = alpha
    return np.ascontiguousarray(out, dtype=np.float32)


def _gradient_rgb(size: int = 64) -> np.ndarray:
    """Return a float32 (size, size, 3) diagonal greyscale gradient."""
    yy, xx = np.mgrid[0:size, 0:size].astype(np.float32)
    grad = ((xx + yy) / (2.0 * (size - 1))).astype(np.float32)
    return np.ascontiguousarray(np.repeat(grad[:, :, None], 3, axis=2), dtype=np.float32)


@pytest.mark.parametrize("renderer_name", ALL_NON_PIXEL)
def test_options_accept_transparent_for_all_renderers(renderer_name: str) -> None:
    """options.valid accepts 'transparent' and '#rrggbbaa' on every renderer's bg option."""
    key = _bg_key(renderer_name)
    specs = {spec.key: spec for spec in specs_for(renderer_name)}
    assert key in specs
    assert valid(renderer_name, specs[key], "transparent")
    assert valid(renderer_name, specs[key], "#11223380")
    assert valid(renderer_name, specs[key], "#ffffff")


@pytest.mark.parametrize("renderer_name", ALL_NON_PIXEL)
def test_bg_transparent_produces_true_rgba_on_all_renderers(renderer_name: str) -> None:
    """Every renderer with transparent bg returns clean RGBA with both transparent and ink px."""
    src = _gradient_rgb(64)
    style: dict[str, object] = {_bg_key(renderer_name): "transparent"}
    if renderer_name in ("glyph_ramp", "glyph_shape", "braille", "quadrant", "sextant",
                         "half_block", "text"):
        style["fg"] = "#FFFFFF"
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=BW,
        pixel_size=8,
        renderer=renderer_name,
        renderer_style=style,
    )
    out = render_rgba(src, spec)
    assert out.ndim == 3 and out.shape == (64, 64, 4)
    assert out.dtype == np.uint8
    assert np.any(out[:, :, 3] == 0), f"{renderer_name} had no transparent background pixels"
    assert np.any(out[:, :, 3] > 0), f"{renderer_name} drew no visible ink"

    # Backward compatibility: render() with RGB 3ch input still returns 3-channel RGB8.
    out_rgb = render(src, spec)
    assert out_rgb.shape == (64, 64, 3)


@pytest.mark.parametrize("renderer_name", ("glyph_ramp", "glyph_shape", "text"))
def test_white_glyphs_on_transparent_have_no_grey_halo(renderer_name: str) -> None:
    """Anti-aliased white glyphs on transparent bg must stay pure white RGB=(255,255,255)."""
    src = _gradient_rgb(64)
    style: dict[str, object] = {"fg": "#FFFFFF", "bg": "transparent"}
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=BW,
        pixel_size=12,
        renderer=renderer_name,
        renderer_style=style,
    )
    out = render_rgba(src, spec)
    semi = (out[:, :, 3] > 10) & (out[:, :, 3] < 245)
    assert np.any(semi), f"{renderer_name} produced no anti-aliased glyph pixels"
    # Unpremultiplied straight alpha: semi-transparent white glyph pixels must stay ~255 RGB.
    assert int(out[semi, 0].min()) >= 250
    assert int(out[semi, 1].min()) >= 250
    assert int(out[semi, 2].min()) >= 250


@pytest.mark.parametrize("renderer_name", ALL_NON_PIXEL)
def test_grid_alpha_suppresses_output_in_transparent_cells(renderer_name: str) -> None:
    """Transparent regions in an RGBA source emit no glyphs, marks, strokes or opaque paper."""
    src = _circle_rgba(64, rgb=(0.15, 0.15, 0.15))
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=BW,
        pixel_size=8,
        renderer=renderer_name,
        renderer_style={},
    )
    out = render(src, spec)
    assert out.shape == (64, 64, 4)
    assert out.dtype == np.uint8
    # All four corners are well outside the circle and must be strictly transparent (0,0,0,0).
    for y, x in ((0, 0), (0, 63), (63, 0), (63, 63)):
        np.testing.assert_array_equal(out[y, x], [0, 0, 0, 0])
    # Inside the circle we must have visible opaque/ink output.
    assert np.any(out[24:40, 24:40, 3] > 0)


@pytest.mark.parametrize("renderer_name", ALL_NON_PIXEL)
def test_svg_export_has_no_opaque_bg_rect_when_transparent(renderer_name: str) -> None:
    """SVG export parity: bg='transparent' emits no opaque full-canvas background <rect>."""
    src = _gradient_rgb(48)
    style: dict[str, object] = {_bg_key(renderer_name): "transparent"}
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=BW,
        pixel_size=8,
        renderer=renderer_name,
        renderer_style=style,
    )
    bundle = grid_bundle(src, spec)
    if renderer_name == "plotter":
        renderer = get_renderer("plotter")
        paths = renderer.paths_for(bundle.grid, bundle.palette, bundle.style)  # type: ignore[attr-defined]
        svg_text, _, _ = render_plotter_svg(
            paths,
            bundle.palette,
            bundle.grid.cols * bundle.grid.cell_w,
            bundle.grid.rows * bundle.grid.cell_h,
            background="transparent",
        )
    else:
        svg_text, _ = render_svg(bundle.grid, bundle.palette, bundle.renderer, bundle.style)
    assert "<svg" in svg_text
    assert 'fill="#ffffff"' not in svg_text.lower() or renderer_name == "placed"
    # No opaque white full-size backdrop rect.
    w = bundle.grid.cols * bundle.grid.cell_w
    h = bundle.grid.rows * bundle.grid.cell_h
    assert f'width="{w}" height="{h}" fill="#ffffff"' not in svg_text.lower()


def test_svg_pixel_export_skips_transparent_grid_cells() -> None:
    """Pixel SVG export skips cells where grid.alpha <= 1e-4 instead of drawing black rects."""
    src = _circle_rgba(32, rgb=(1.0, 0.0, 0.0))
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=RED_BW,
        pixel_size=4,
        renderer="pixel",
    )
    bundle = grid_bundle(src, spec)
    assert bundle.grid.alpha is not None
    svg_text, _ = render_svg(bundle.grid, bundle.palette, bundle.renderer, bundle.style)
    assert "<rect" in svg_text
    # Corner cell (0, 0) is transparent and must not emit a rect at x="0" y="0".
    assert 'x="0" y="0"' not in svg_text


# --- Lot R4 review: exact alpha, text export, SVG and plotter coverage ---


def _cell_px(renderer_name: str, pixel_size: int) -> tuple[int, int]:
    """Return the (cell_w, cell_h) the pipeline's step-6 rule gives a renderer."""
    aspect = float(get_renderer(renderer_name).cell_aspect())
    if aspect >= 1.0:
        return pixel_size, max(1, int(round(pixel_size / aspect)))
    return max(1, int(round(pixel_size * aspect))), pixel_size


def _alpha_grid(
    renderer_name: str, pixel_size: int, alpha_value: float, rows: int = 8, cols: int = 8
) -> CellGrid:
    """Return a CellGrid with a luma ramp, a two-colour index and a uniform alpha plane."""
    cell_w, cell_h = _cell_px(renderer_name, pixel_size)
    yy, xx = np.mgrid[0:rows, 0:cols].astype(np.float32)
    luma = (xx + yy) / max(1.0, (rows - 1) + (cols - 1))
    return CellGrid(
        cols=cols,
        rows=rows,
        cell_w=cell_w,
        cell_h=cell_h,
        index=((xx + yy) % 2).astype(np.int32),
        coverage=np.full((rows, cols), 0.5, dtype=np.float32),
        luma=np.ascontiguousarray(luma, dtype=np.float32),
        samples=np.full((rows, cols, 4), 0.5, dtype=np.float32),
        alpha=np.full((rows, cols), alpha_value, dtype=np.float32),
    )


@pytest.mark.parametrize("renderer_name", ("text", "placed"))
@pytest.mark.parametrize("alpha_value", (0.004, 0.5))
@pytest.mark.parametrize("pixel_size", (6, 7, 11, 13))
def test_raster_alpha_never_exceeds_grid_alpha(
    renderer_name: str, alpha_value: float, pixel_size: int
) -> None:
    """A premultiplied frame's straight alpha stays <= grid.alpha (+ 1/255 of rounding)."""
    grid = _alpha_grid(renderer_name, pixel_size, alpha_value)
    palette = np.array([[0.0, 0.0, 0.0], [1.0, 1.0, 1.0]], dtype=np.float32)
    frame = get_renderer(renderer_name).render_frame(grid, palette, RenderStyle(options={}))  # type: ignore[attr-defined]
    assert frame.shape[2] == 4
    assert float(np.nanmax(frame[:, :, 3])) <= alpha_value + 1.0 / 255.0


def _uniform_alpha_image(size: int = 64, alpha: float = 0.5) -> np.ndarray:
    """Return a float32 RGBA gradient whose every pixel carries the same alpha."""
    out = np.empty((size, size, 4), dtype=np.float32)
    out[:, :, :3] = _gradient_rgb(size)
    out[:, :, 3] = alpha
    return np.ascontiguousarray(out, dtype=np.float32)


def _hole_bundle(renderer_name: str):
    """Return the grid bundle of a circled RGBA source, whose corners are full holes."""
    src = _circle_rgba(64, rgb=(0.1, 0.1, 0.1))
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=BW,
        pixel_size=8,
        renderer=renderer_name,
        renderer_style={"fg": "#000000"},
    )
    bundle = grid_bundle(src, spec)
    assert bundle.grid.alpha is not None
    return bundle


@pytest.mark.parametrize("renderer_name", ("glyph_ramp", "glyph_shape", "braille"))
@pytest.mark.parametrize("fmt", ("txt", "ansi", "html"))
def test_textout_exports_holes_as_blank_cells(renderer_name: str, fmt: str) -> None:
    """A layout that omits transparent cells still exports cols * rows tokens per format."""
    from lattice.textout import render_text

    bundle = _hole_bundle(renderer_name)
    text = render_text(bundle.grid, bundle.palette, bundle.renderer, bundle.style, fmt=fmt)
    assert text
    if fmt == "html":
        assert text.count("<span") == bundle.grid.rows * bundle.grid.cols
        assert f'data-cols="{bundle.grid.cols}"' in text
        return
    lines = text.splitlines()
    assert len(lines) == bundle.grid.rows
    if fmt == "txt":
        assert all(len(line.split(" ")) == bundle.grid.cols for line in lines)


@pytest.mark.parametrize("fmt", ("txt", "ansi", "html"))
def test_textout_still_refuses_the_text_renderer_on_a_holey_grid(fmt: str) -> None:
    """The flowing text renderer is never accepted as a cell grid, holes or not."""
    from lattice.textout import render_text

    bundle = _hole_bundle("text")
    with pytest.raises(ValueError, match="text"):
        render_text(bundle.grid, bundle.palette, bundle.renderer, bundle.style, fmt=fmt)


def test_stroke_base_colour_rejects_alpha_but_bg_accepts_it() -> None:
    """options.valid mirrors stroke.py: base_colour is opaque-only, bg accepts transparency."""
    specs = {spec.key: spec for spec in specs_for("stroke")}
    assert valid("stroke", specs["base_colour"], "transparent") is False
    assert valid("stroke", specs["base_colour"], "#11223380") is False
    assert valid("stroke", specs["base_colour"], "#c0c0c0") is True
    assert valid("stroke", specs["bg"], "transparent") is True
    assert valid("stroke", specs["bg"], "#11223380") is True


@pytest.mark.parametrize(
    "renderer_name", ("glyph_ramp", "glyph_shape", "braille", "placed", "stroke", "text")
)
def test_svg_fill_opacity_on_a_partial_alpha_grid(renderer_name: str) -> None:
    """On grid.alpha == 0.5 the SVG export carries fill-opacity instead of painting opaque."""
    src = _uniform_alpha_image(64, 0.5)
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=BW,
        pixel_size=8,
        renderer=renderer_name,
        renderer_style={},
    )
    bundle = grid_bundle(src, spec)
    assert bundle.grid.alpha is not None
    assert float(np.min(bundle.grid.alpha)) > 0.4
    svg_text, _ = render_svg(bundle.grid, bundle.palette, bundle.renderer, bundle.style)
    assert "fill-opacity" in svg_text


def test_stroke_layout_places_no_segment_in_a_transparent_half() -> None:
    """A band segment whose centre falls on a hole is never placed by stroke.layout()."""
    cols, rows, cell = 32, 16, 4
    yy, xx = np.mgrid[0:rows, 0:cols].astype(np.float32)
    peak = np.round(cols / 2.0 + 2.0 * np.sin(yy[:, 0] / 2.0)).astype(np.intp)
    luma = np.zeros((rows, cols), dtype=np.float32)
    luma[np.arange(rows), np.clip(peak, 0, cols - 1)] = 1.0
    alpha = np.zeros((rows, cols), dtype=np.float32)
    alpha[:, cols // 2 :] = 1.0
    grid = CellGrid(
        cols=cols,
        rows=rows,
        cell_w=cell,
        cell_h=cell,
        index=np.zeros((rows, cols), dtype=np.int32),
        coverage=np.full((rows, cols), 0.5, dtype=np.float32),
        luma=luma,
        samples=np.full((rows, cols, 4), 0.5, dtype=np.float32),
        alpha=alpha,
    )
    style = RenderStyle(options={"bands": 8, "width": 8.0})
    placed = get_renderer("stroke").layout(grid, BW, style)  # type: ignore[attr-defined]
    assert placed
    boundary = (cols // 2) * cell
    for band in placed:
        assert band.x + band.width / 2.0 >= boundary - 1e-6


def test_plotter_svg_background_skips_transparent_cells() -> None:
    """A holey alpha plane replaces the full-frame background rect with per-cell runs."""
    plane = np.ones((4, 4), dtype=np.float32)
    plane[0, :] = 0.0
    plane[1, 1] = 0.5
    svg_text, _, _ = render_plotter_svg(
        [], BW, 32.0, 32.0, background="#ffffff", alpha=plane
    )
    assert 'width="32" height="32"' not in svg_text
    assert "fill-opacity" in svg_text
    # Row 0 (a full hole) emits nothing; row 1 splits at its half-alpha cell (three runs);
    # the two last rows carry a single run each.
    assert svg_text.count("<rect") == 5
    assert 'y="0"' not in svg_text


def test_plotter_background_accepts_transparency_and_eight_digits() -> None:
    """The plotter CLI's background validator mirrors the exporter's parser."""
    from lattice.modes.dither.cli import _plotter_background

    assert _plotter_background("transparent") == "transparent"
    assert _plotter_background("#11223380") == "#11223380"
    assert _plotter_background("#aabbcc") == "#AABBCC"
    with pytest.raises(ValueError, match="background"):
        _plotter_background("#FFF")


def test_plotter_svg_semi_transparent_everywhere_emits_fill_opacity() -> None:
    """A grid with uniform 0.5 alpha (no holes) must still carry fill-opacity, not opaque."""
    plane = np.full((4, 4), 0.5, dtype=np.float32)
    svg_text, _, _ = render_plotter_svg(
        [], BW, 32.0, 32.0, background="#ffffff", alpha=plane
    )
    assert 'fill-opacity="0.5"' in svg_text


def test_ansi_export_resets_style_before_transparent_hole() -> None:
    """In ANSI output, a transparent hole after a coloured cell must emit SGR reset first."""
    from lattice.textout import render_text

    src = np.zeros((16, 32, 4), dtype=np.float32)
    src[:, :16, :3] = 0.0
    src[:, :16, 3] = 1.0
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=BW,
        pixel_size=8,
        renderer="glyph_ramp",
        renderer_style={"fg": "#000000", "bg": "#ffffff"},
    )
    bundle = grid_bundle(src, spec)
    ansi = render_text(bundle.grid, bundle.palette, bundle.renderer, bundle.style, fmt="ansi")
    # Every line has opaque left cells followed by transparent right holes: SGR reset must
    # appear before the trailing space of the holes, not only at end of line.
    first_line = ansi.splitlines()[0]
    assert "\x1b[0m\u00b7" in first_line
    assert not first_line.endswith("\x1b[0m")
