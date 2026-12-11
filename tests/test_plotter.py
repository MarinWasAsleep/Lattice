"""Tests for P1.4: plotter geometry engine, open-path SVG export and PlotterRenderer."""

from __future__ import annotations

import math
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
import pytest

import lattice.dither  # noqa: F401
import lattice.plotter as plotter_module
import lattice.renderers  # noqa: F401
from lattice.cell import (
    CellGrid,
    CellRenderer,
    FloatFrameRenderer,
    RenderStyle,
    get_renderer,
)
from lattice.pipeline import PaletteSpec, PipelineSpec, render, render_with_palette
from lattice.plotter import (
    MAX_FLOW_SEEDS,
    MAX_OCC_BUCKETS,
    MAX_QUADRATIC_PATHS,
    PlotPath,
    _bounded_grid_pitch,
    generate_flow_field,
    generate_hatching,
    generate_stipple,
    lloyd_relax,
    optimize_paths,
    rdp_simplify,
    travel_distance,
)
from lattice.renderers import options as option_tools
from lattice.renderers.plotter import PlotterRenderer, paths_for
from lattice.svg_plotter import (
    INKSCAPE_NS,
    SVG_NS,
    _fmt,
    export_plotter_svg,
    render_plotter_svg,
)

BW_PALETTE = np.array([[0.0, 0.0, 0.0], [1.0, 1.0, 1.0]], dtype=np.float32)
RGB_PALETTE = np.array(
    [
        [0.0, 0.0, 0.0],
        [0.8, 0.1, 0.1],
        [0.1, 0.3, 0.8],
        [1.0, 1.0, 1.0],
    ],
    dtype=np.float32,
)


def _make_grid(
    luma: np.ndarray,
    index: np.ndarray | None = None,
    *,
    cell_w: int = 2,
    cell_h: int = 2,
) -> CellGrid:
    """Build a synthetic CellGrid from a (rows, cols) luma array."""
    luma_f = np.ascontiguousarray(luma, dtype=np.float32)
    rows, cols = luma_f.shape
    if index is None:
        idx = np.zeros((rows, cols), dtype=np.int32)
    else:
        idx = np.ascontiguousarray(index, dtype=np.int32)
    return CellGrid(
        cols=cols,
        rows=rows,
        cell_w=cell_w,
        cell_h=cell_h,
        index=idx,
        coverage=np.ascontiguousarray(luma_f, dtype=np.float32),
        luma=luma_f,
        samples=luma_f[:, :, None],
    )


def _palette_rgb8_set(palette: np.ndarray, bg_hex: str) -> set[tuple[int, int, int]]:
    """Return the exact set of uint8 RGB triples allowed in a palette-exact render."""
    rgb = np.floor(np.clip(palette[:, :3], 0.0, 1.0) * 255.0 + 0.5).astype(np.intp)
    allowed = {(int(r), int(g), int(b)) for r, g, b in rgb}
    digits = bg_hex.strip().lstrip("#")
    allowed.add((int(digits[0:2], 16), int(digits[2:4], 16), int(digits[4:6], 16)))
    return allowed


# ---------------------------------------------------------------------------
# 0. PlotPath safety and ownership
# ---------------------------------------------------------------------------


def test_plot_path_owns_independent_copy_and_rejects_non_finite() -> None:
    """PlotPath copies sliced views so large buffers are not retained, and rejects NaN/inf."""
    big = np.arange(200, dtype=np.float32).reshape(100, 2)
    view = big[10:15]
    p = PlotPath(points=view, palette_index=0)
    assert p.points.base is None
    big[10, 0] = -999.0
    assert float(p.points[0, 0]) == 20.0

    # eq=False avoids numpy ambiguous truth-value crash on equality checks
    p2 = PlotPath(points=p.points, palette_index=0)
    assert (p == p2) is False

    for bad_pts in (
        np.array([[float("nan"), 1.0]], dtype=np.float32),
        np.array([[float("inf"), 1.0]], dtype=np.float32),
        np.array([[0.0, float("-inf")]], dtype=np.float32),
    ):
        with pytest.raises(ValueError):
            PlotPath(points=bad_pts, palette_index=0)

    with pytest.raises(ValueError):
        PlotPath(points=np.array([[0.0, 0.0]], dtype=np.float32), palette_index=True)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 1. Stipple (Weighted Voronoi / LBG + TSP art)
# ---------------------------------------------------------------------------


def test_lloyd_relax_decreases_weighted_voronoi_energy() -> None:
    """Weighted Lloyd relaxation must monotonically reduce Voronoi energy."""
    rho = np.full((64, 64), 0.2, dtype=np.float32)
    rho[:, :32] = 0.9
    rng = np.random.default_rng(7)
    sx = rng.uniform(0.0, 64.0, size=60)
    sy = rng.uniform(0.0, 64.0, size=60)

    _, _, energies = lloyd_relax(sx, sy, rho, iterations=10)
    assert len(energies) == 10
    assert energies[-1] < energies[0]
    for prev, curr in zip(energies, energies[1:], strict=False):
        assert curr <= prev + 1e-6


def test_stipple_denser_in_dark_regions_and_deterministic() -> None:
    """Dark half receives far more stipples than light half; seed controls determinism."""
    luma = np.empty((40, 40), dtype=np.float32)
    luma[:, :20] = 0.05  # dark left half (ink = 0.95)
    luma[:, 20:] = 0.92  # light right half (ink = 0.08)
    grid = _make_grid(luma, cell_w=2, cell_h=2)

    paths_a = generate_stipple(grid, density=1.5, iterations=8, seed=42)
    paths_b = generate_stipple(grid, density=1.5, iterations=8, seed=42)
    paths_c = generate_stipple(grid, density=1.5, iterations=8, seed=99)

    assert len(paths_a) > 20
    assert len(paths_a) == len(paths_b)
    for pa, pb in zip(paths_a, paths_b, strict=True):
        assert np.array_equal(pa.points, pb.points)
        assert pa.palette_index == pb.palette_index
        assert pa.radius == pb.radius

    pts_a = np.vstack([p.points for p in paths_a])
    pts_c = np.vstack([p.points for p in paths_c])
    assert not np.array_equal(pts_a, pts_c)

    dark_count = int(np.sum(pts_a[:, 0] < 40.0))
    light_count = int(np.sum(pts_a[:, 0] >= 40.0))
    assert dark_count > light_count * 4


def test_stipple_white_image_returns_empty() -> None:
    """A completely white grid carries zero ink and emits no stipples."""
    grid = _make_grid(np.ones((16, 16), dtype=np.float32))
    assert generate_stipple(grid, density=1.0, iterations=5, seed=0) == []


def test_stipple_tsp_mode_connects_each_colour_and_is_deterministic() -> None:
    """TSP mode yields one deterministic continuous polyline per colour, shorter than random."""
    luma = np.full((32, 32), 0.15, dtype=np.float32)
    index = np.zeros((32, 32), dtype=np.int32)
    index[:, 16:] = 1
    grid = _make_grid(luma, index=index, cell_w=2, cell_h=2)

    dots = generate_stipple(grid, density=1.0, iterations=6, seed=11, tsp=False)
    tours = generate_stipple(grid, density=1.0, iterations=6, seed=11, tsp=True)
    tours_again = generate_stipple(grid, density=1.0, iterations=6, seed=11, tsp=True)

    assert len(tours) == 2
    assert [t.palette_index for t in tours] == [0, 1]
    assert sum(t.points.shape[0] for t in tours) == len(dots)

    for tour, repeat in zip(tours, tours_again, strict=True):
        assert np.array_equal(tour.points, repeat.points)
        assert tour.points.shape[0] >= 10
        pts = tour.points
        tour_len = float(np.sum(np.hypot(np.diff(pts[:, 0]), np.diff(pts[:, 1]))))
        rng = np.random.default_rng(123)
        shuffled = pts[rng.permutation(pts.shape[0])]
        rand_len = float(np.sum(np.hypot(np.diff(shuffled[:, 0]), np.diff(shuffled[:, 1]))))
        assert tour_len < rand_len * 0.6


# ---------------------------------------------------------------------------
# 2. Flow Field (Sobel Streamlines, Bounded Memory, Exact Spacing)
# ---------------------------------------------------------------------------


def test_flow_field_follows_sobel_contours_and_is_deterministic() -> None:
    """On a horizontal luma ramp (vertical contours), streamlines run predominantly vertically."""
    ramp = np.linspace(0.0, 0.7, 48, dtype=np.float32)
    luma = np.repeat(ramp[None, :], 48, axis=0)
    grid = _make_grid(luma, cell_w=2, cell_h=2)

    paths = generate_flow_field(grid, density=1.0, spacing=6.0, seed=0)
    paths_repeat = generate_flow_field(grid, density=1.0, spacing=6.0, seed=0)
    assert len(paths) >= 4
    assert len(paths) == len(paths_repeat)
    for pa, pb in zip(paths, paths_repeat, strict=True):
        assert np.array_equal(pa.points, pb.points)
        assert pa.palette_index == pb.palette_index

    dx_sum = 0.0
    dy_sum = 0.0
    for p in paths:
        assert p.points.shape[0] >= 2
        diffs = np.abs(np.diff(p.points, axis=0))
        dx_sum += float(diffs[:, 0].sum())
        dy_sum += float(diffs[:, 1].sum())
    assert dy_sum > dx_sum * 4.0


def test_flow_field_enforces_minimum_spacing_and_stops_in_light_band() -> None:
    """Distinct streamlines respect min_spacing and stay out of bright white regions."""
    luma = np.full((40, 40), 0.2, dtype=np.float32)
    luma[16:24, :] = 1.0
    grid = _make_grid(luma, cell_w=2, cell_h=2)

    spacing = 8.0
    paths = generate_flow_field(grid, density=1.0, spacing=spacing, angle=0.0, seed=5)
    assert len(paths) >= 4

    for p in paths:
        ys = p.points[:, 1]
        assert not np.any((ys > 35.0) & (ys < 45.0))

    for i in range(len(paths)):
        pi = paths[i].points
        for j in range(i + 1, len(paths)):
            pj = paths[j].points
            diff = pi[:, None, :] - pj[None, :, :]
            dmin = float(np.sqrt(np.min(np.sum(diff * diff, axis=2))))
            assert dmin >= spacing - 1e-3


def test_flow_field_large_spacing_32_never_drops_occupancy_vertices() -> None:
    """At spacing=32 and step_size=1.5 (>21 vertices per bucket), exact spacing still holds."""
    luma = np.full((128, 128), 0.1, dtype=np.float32)
    grid = _make_grid(luma, cell_w=2, cell_h=2)  # 256x256 canvas

    spacing = 32.0
    paths = generate_flow_field(
        grid, density=1.0, spacing=spacing, angle=0.0, max_steps=160, step_size=1.5, seed=7
    )
    assert len(paths) >= 4

    for i in range(len(paths)):
        pi = paths[i].points
        for j in range(i + 1, len(paths)):
            pj = paths[j].points
            diff = pi[:, None, :] - pj[None, :, :]
            dmin = float(np.sqrt(np.min(np.sum(diff * diff, axis=2))))
            assert dmin >= spacing - 1e-3


def test_flow_field_bounded_grid_pitch_prevents_oom_on_huge_canvas() -> None:
    """4000x3000 at spacing=1, density=4 stays under MAX_FLOW_SEEDS and MAX_OCC_BUCKETS."""
    w, h = 4000, 3000
    seed_pitch = _bounded_grid_pitch(w, h, 1.0, MAX_FLOW_SEEDS)
    bucket_sz = _bounded_grid_pitch(w, h, 1.0, MAX_OCC_BUCKETS)

    assert math.ceil(w / seed_pitch) * math.ceil(h / seed_pitch) <= MAX_FLOW_SEEDS
    assert math.ceil(w / bucket_sz) * math.ceil(h / bucket_sz) <= MAX_OCC_BUCKETS
    assert bucket_sz >= 1.0


def test_flow_field_caps_seeds_and_buckets_before_tracing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """generate_flow_field itself never hands more than MAX_FLOW_SEEDS seeds or buckets to numba."""
    luma = np.full((800, 800), 0.2, dtype=np.float32)
    grid = _make_grid(luma, cell_w=2, cell_h=2)  # 1600x1600 canvas

    seen: dict[str, int | float] = {}

    def spy(
        seeds_x: np.ndarray,
        seeds_y: np.ndarray,
        _ink: np.ndarray,
        _ux: np.ndarray,
        _uy: np.ndarray,
        _width: int,
        _height: int,
        _cell_w: float,
        _cell_h: float,
        _min_spacing: float,
        bucket_size: float,
        _step_size: float,
        _max_steps: int,
        _threshold: float,
        _fb_x: float,
        _fb_y: float,
        max_points: int,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        seen["n_seeds"] = int(seeds_x.shape[0])
        seen["bucket_size"] = float(bucket_size)
        seen["max_points"] = int(max_points)
        return (
            np.empty((0, 2), dtype=np.float32),
            np.empty(0, dtype=np.int32),
            np.empty(0, dtype=np.int32),
        )

    monkeypatch.setattr(plotter_module, "_trace_streamlines_numba", spy)
    # Unbounded, this canvas would ask for 1600x1600 seeds and buckets.
    paths = plotter_module.generate_flow_field(
        grid, density=4.0, spacing=1.0, angle=0.0, max_steps=20
    )
    assert paths == []

    n_seeds = int(seen["n_seeds"])
    bucket_size = float(seen["bucket_size"])
    assert 0 < n_seeds <= MAX_FLOW_SEEDS
    buckets_w = math.ceil(1600 / bucket_size)
    buckets_h = math.ceil(1600 / bucket_size)
    assert buckets_w * buckets_h <= MAX_OCC_BUCKETS
    assert int(seen["max_points"]) == plotter_module.MAX_FLOW_POINTS


# ---------------------------------------------------------------------------
# 3. Hatching (Multi-layer Cross-Hatching)
# ---------------------------------------------------------------------------


def _segment_orientation_bucket(path: PlotPath) -> int:
    """Return orientation angle in [0, 180) rounded to nearest 5 degrees."""
    dx = float(path.points[-1, 0] - path.points[0, 0])
    dy = float(path.points[-1, 1] - path.points[0, 1])
    ang = math.degrees(math.atan2(dy, dx)) % 180.0
    return int(round(ang / 5.0) * 5) % 180


def test_hatching_adds_layers_with_darkness_and_is_deterministic() -> None:
    """Light=0 layers, midtone=1 layer, shadow=2 layers, deep shadow=3 layers."""
    light = _make_grid(np.full((30, 30), 0.95, dtype=np.float32), cell_w=2, cell_h=2)
    mid = _make_grid(np.full((30, 30), 0.60, dtype=np.float32), cell_w=2, cell_h=2)
    shadow = _make_grid(np.full((30, 30), 0.30, dtype=np.float32), cell_w=2, cell_h=2)
    deep = _make_grid(np.full((30, 30), 0.05, dtype=np.float32), cell_w=2, cell_h=2)

    p_light = generate_hatching(light, spacing=6.0, angle=30.0)
    p_mid = generate_hatching(mid, spacing=6.0, angle=30.0)
    p_shadow = generate_hatching(shadow, spacing=6.0, angle=30.0)
    p_deep = generate_hatching(deep, spacing=6.0, angle=30.0)
    p_deep_repeat = generate_hatching(deep, spacing=6.0, angle=30.0)

    assert len(p_light) == 0
    assert {_segment_orientation_bucket(p) for p in p_mid} == {30}
    assert {_segment_orientation_bucket(p) for p in p_shadow} == {30, 120}
    assert {_segment_orientation_bucket(p) for p in p_deep} == {30, 75, 120}
    assert len(p_deep) > len(p_shadow) > len(p_mid) > 0
    assert len(p_deep) == len(p_deep_repeat)
    for pa, pb in zip(p_deep, p_deep_repeat, strict=True):
        assert np.array_equal(pa.points, pb.points)
        assert pa.palette_index == pb.palette_index


# ---------------------------------------------------------------------------
# 4. Path Optimisation (RDP, Merge, Nearest-Neighbour + O(n log n) Fallback)
# ---------------------------------------------------------------------------


def test_rdp_simplify_edge_cases_and_validation() -> None:
    """RDP handles N=1, N=2, tol=0, reduces low-jitter vertices and rejects NaN/inf."""
    p1 = np.array([[3.0, 4.0]], dtype=np.float32)
    assert np.array_equal(rdp_simplify(p1, 0.5), p1)

    p2 = np.array([[0.0, 0.0], [10.0, 5.0]], dtype=np.float32)
    assert np.array_equal(rdp_simplify(p2, 0.5), p2)

    xs = np.linspace(0.0, 100.0, 50, dtype=np.float32)
    ys = np.sin(xs * 0.5) * 0.1
    line = np.column_stack((xs, ys)).astype(np.float32)

    # tol=0 leaves all points intact
    assert rdp_simplify(line, tol=0.0).shape[0] == 50

    simplified = rdp_simplify(line, tol=0.5)
    assert simplified.shape[0] == 2
    assert np.allclose(simplified[0], line[0])
    assert np.allclose(simplified[-1], line[-1])

    corner = np.array(
        [[0.0, 0.0], [25.0, 0.0], [50.0, 0.0], [50.0, 25.0], [50.0, 50.0]],
        dtype=np.float32,
    )
    simp_corner = rdp_simplify(corner, tol=0.5)
    assert simp_corner.shape[0] == 3
    assert np.allclose(simp_corner[1], [50.0, 0.0])

    with pytest.raises(ValueError):
        rdp_simplify(line, tol=float("nan"))
    with pytest.raises(ValueError):
        rdp_simplify(np.array([[0.0, float("inf")], [1.0, 1.0]], dtype=np.float32), tol=0.5)


def test_optimize_paths_merges_preserves_stipples_and_is_deterministic() -> None:
    """optimize_paths merges close same-colour segments, keeps stipples & palette indices."""
    seg_a = PlotPath(np.array([[0.0, 0.0], [10.0, 0.0]], dtype=np.float32), palette_index=0)
    seg_b = PlotPath(np.array([[20.0, 0.0], [10.5, 0.0]], dtype=np.float32), palette_index=0)
    seg_c = PlotPath(np.array([[20.2, 0.0], [30.0, 0.0]], dtype=np.float32), palette_index=1)
    dot_a = PlotPath(np.array([[20.1, 0.0]], dtype=np.float32), palette_index=0, radius=1.1)
    dot_b = PlotPath(np.array([[20.2, 0.0]], dtype=np.float32), palette_index=0, radius=0.9)

    merged = optimize_paths(
        [seg_a, seg_b, dot_a, dot_b, seg_c], simplify_tol=0.0, merge_tol=1.5, sort_nearest=False
    )
    assert len(merged) == 4
    assert merged[0].palette_index == 0 and merged[0].points.shape[0] == 4
    # 1-point stipples must never be merged into polylines or each other
    assert merged[1].points.shape == (1, 2) and merged[1].palette_index == 0
    assert merged[2].points.shape == (1, 2) and merged[2].palette_index == 0
    assert merged[3].palette_index == 1

    # Travel reduction + determinism on shuffled segments
    rng = np.random.default_rng(42)
    segments: list[PlotPath] = []
    for row in range(8):
        for col in range(8):
            x0, y0 = float(col * 12), float(row * 12)
            xs = np.linspace(x0, x0 + 8.0, 10, dtype=np.float32)
            ys = np.full(10, y0, dtype=np.float32)
            pidx = (row + col) % 2
            segments.append(PlotPath(points=np.column_stack((xs, ys)), palette_index=pidx))
    perm = rng.permutation(len(segments))
    shuffled = [segments[int(i)] for i in perm]

    before_travel = travel_distance(shuffled)
    before_points = sum(p.points.shape[0] for p in shuffled)

    opt_a = optimize_paths(shuffled, simplify_tol=0.5, merge_tol=1.5, sort_nearest=True)
    opt_b = optimize_paths(shuffled, simplify_tol=0.5, merge_tol=1.5, sort_nearest=True)
    assert len(opt_a) == len(opt_b)
    for pa, pb in zip(opt_a, opt_b, strict=True):
        assert np.array_equal(pa.points, pb.points)
        assert pa.palette_index == pb.palette_index

    assert sum(p.points.shape[0] for p in opt_a) < before_points
    assert travel_distance(opt_a) < before_travel * 0.4


def test_optimize_paths_large_input_uses_fast_boustrophedon_fallback() -> None:
    """Above MAX_QUADRATIC_PATHS, optimize_paths stays fast (O(n log n)) and cuts travel."""
    count = MAX_QUADRATIC_PATHS + 2000
    rng = np.random.default_rng(7)
    xs = rng.uniform(0.0, 1000.0, size=count).astype(np.float32)
    ys = rng.uniform(0.0, 1000.0, size=count).astype(np.float32)
    paths = [
        PlotPath(
            points=np.array([[xs[i], ys[i]], [xs[i] + 3.0, ys[i]]], dtype=np.float32),
            palette_index=0,
        )
        for i in range(count)
    ]

    before = travel_distance(paths)
    t0 = time.perf_counter()
    optimised = optimize_paths(paths, simplify_tol=0.0, merge_tol=0.0, sort_nearest=True)
    elapsed = time.perf_counter() - t0
    after = travel_distance(optimised)

    assert len(optimised) == count
    assert elapsed < 3.0
    assert after < before * 0.25

    # The fallback is deterministic: same input, same byte-identical path order.
    repeat = optimize_paths(paths, simplify_tol=0.0, merge_tol=0.0, sort_nearest=True)
    assert len(repeat) == len(optimised)
    for pa, pb in zip(optimised, repeat, strict=True):
        assert np.array_equal(pa.points, pb.points)
        assert pa.palette_index == pb.palette_index


# ---------------------------------------------------------------------------
# 5. Plotter SVG Export (Atomic Writes, vpype Safety, Finite Validation)
# ---------------------------------------------------------------------------


def test_fmt_never_emits_scientific_notation_and_rejects_non_finite() -> None:
    """_fmt outputs clean fixed decimals without scientific notation."""
    assert _fmt(0.0) == "0"
    assert _fmt(-0.0001) == "0"
    assert _fmt(1_000_000.0) == "1000000"
    assert _fmt(0.001) == "0.001"
    assert _fmt(12.500) == "12.5"
    with pytest.raises(ValueError):
        _fmt(float("nan"))
    with pytest.raises(ValueError):
        _fmt(float("inf"))


def test_render_plotter_svg_rejects_nan_inf_and_invalid_args() -> None:
    """render_plotter_svg rejects NaN/inf dimensions, stroke_width and tolerances."""
    paths = [PlotPath(np.array([[0.0, 0.0], [5.0, 5.0]], dtype=np.float32), 0)]
    for kwargs in (
        {"width": float("nan"), "height": 50},
        {"width": 50, "height": float("inf")},
        {"width": 50, "height": 50, "stroke_width": float("nan")},
        {"width": 50, "height": 50, "simplify_tol": float("inf")},
        {"width": 50, "height": 50, "merge_tol": float("nan")},
        {"width": True, "height": 50},
    ):
        with pytest.raises(ValueError):
            render_plotter_svg(paths, BW_PALETTE, **kwargs)  # type: ignore[arg-type]


def test_export_plotter_svg_structure_layers_and_open_paths(tmp_path: Path) -> None:
    """SVG export emits valid Inkscape-layered XML with open paths and fill='none'."""
    paths = [
        PlotPath(np.array([[2.0, 3.0], [10.0, 3.0], [15.0, 8.0]], dtype=np.float32), 0),
        PlotPath(np.array([[4.0, 12.0]], dtype=np.float32), 1, radius=1.2),
        PlotPath(np.array([[1.0, 1.0], [9.0, 9.0]], dtype=np.float32), 2),
    ]
    out_file = tmp_path / "plot.svg"
    result = export_plotter_svg(
        paths,
        RGB_PALETTE,
        width=100,
        height=80,
        path=out_file,
        stroke_width=0.8,
        background="#ffffff",
        optimize=True,
        unit="mm",
        vpype_optimize=False,
    )

    assert result.output == out_file
    assert result.layer_count == 3
    assert result.path_count == 3
    assert result.vpype_applied is False
    assert result.size > 0
    assert out_file.is_file()
    # Atomic write left no .partial file behind
    assert list(tmp_path.iterdir()) == [out_file]

    root = ET.fromstring(out_file.read_text(encoding="utf-8"))
    assert root.tag == f"{{{SVG_NS}}}svg"
    assert root.attrib["width"] == "100mm"
    assert root.attrib["height"] == "80mm"

    rects = root.findall(f"{{{SVG_NS}}}rect")
    assert len(rects) == 1
    assert rects[0].attrib["fill"] == "#FFFFFF"

    groups = root.findall(f"{{{SVG_NS}}}g")
    assert len(groups) == 3
    for idx, g in enumerate(groups, start=1):
        assert g.attrib["id"] == f"layer-{idx:02d}"
        assert g.attrib[f"{{{INKSCAPE_NS}}}groupmode"] == "layer"
        assert g.attrib["fill"] == "none"
        assert g.attrib[f"{{{INKSCAPE_NS}}}label"] == g.attrib["stroke"]

    svg_paths = root.findall(f".//{{{SVG_NS}}}path")
    assert len(svg_paths) == 2
    for el in svg_paths:
        d = el.attrib["d"]
        assert d.startswith("M ")
        assert " L " in d
        assert "Z" not in d and "z" not in d

    circles = root.findall(f".//{{{SVG_NS}}}circle")
    assert len(circles) == 1


def test_export_plotter_svg_vpype_atomic_and_error_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """vpype uses resolved absolute paths + atomic temp file and keeps initial SVG on failure."""
    paths = [PlotPath(np.array([[0.0, 0.0], [10.0, 10.0]], dtype=np.float32), 0)]

    # Case 1: vpype absent
    monkeypatch.setattr("lattice.svg_plotter.shutil.which", lambda _name: None)
    out_missing = tmp_path / "no_vpype.svg"
    res_missing = export_plotter_svg(
        paths, BW_PALETTE, 50, 50, out_missing, vpype_optimize=True
    )
    assert res_missing.vpype_applied is False
    initial_content = out_missing.read_text(encoding="utf-8")
    ET.fromstring(initial_content)

    # Case 2: vpype present and succeeds on a filename starting with '-'
    recorded: dict[str, object] = {}
    optimised_svg = '<svg xmlns="http://www.w3.org/2000/svg" width="50" height="50"></svg>\n'

    def fake_ok(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        recorded["cmd"] = cmd
        recorded["kwargs"] = kwargs
        Path(cmd[-1]).write_text(optimised_svg, encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr("lattice.svg_plotter.shutil.which", lambda _name: "/usr/bin/vpype")
    monkeypatch.setattr("lattice.svg_plotter.subprocess.run", fake_ok)
    dash_file = tmp_path / "-leading-dash.svg"
    res_ok = export_plotter_svg(paths, BW_PALETTE, 50, 50, dash_file, vpype_optimize=True)

    assert res_ok.vpype_applied is True
    assert dash_file.read_text(encoding="utf-8") == optimised_svg
    cmd = recorded["cmd"]
    assert isinstance(cmd, list)
    assert cmd[:6] == [
        "/usr/bin/vpype",
        "read",
        str(dash_file.resolve()),
        "linemerge",
        "linesimplify",
        "linesort",
    ]
    assert cmd[6] == "write"
    assert Path(cmd[7]).is_absolute()
    assert cmd[7] != str(dash_file.resolve())
    assert not Path(cmd[7]).exists()  # moved atomically onto target
    kwargs = recorded["kwargs"]
    assert isinstance(kwargs, dict)
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["timeout"] == 60

    # Case 3: TimeoutExpired leaves original SVG byte-for-byte intact and cleans temp file
    def fake_timeout(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.TimeoutExpired(cmd, 60)

    monkeypatch.setattr("lattice.svg_plotter.subprocess.run", fake_timeout)
    out_timeout = tmp_path / "timeout.svg"
    res_timeout = export_plotter_svg(paths, BW_PALETTE, 50, 50, out_timeout, vpype_optimize=True)
    assert res_timeout.vpype_applied is False
    assert out_timeout.read_text(encoding="utf-8") == initial_content

    # Case 4: OSError leaves original SVG intact
    def fake_oserror(_cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        raise OSError("exec failed")

    monkeypatch.setattr("lattice.svg_plotter.subprocess.run", fake_oserror)
    out_oserr = tmp_path / "oserr.svg"
    res_oserr = export_plotter_svg(paths, BW_PALETTE, 50, 50, out_oserr, vpype_optimize=True)
    assert res_oserr.vpype_applied is False
    assert out_oserr.read_text(encoding="utf-8") == initial_content

    # Case 5: non-zero exit code leaves original SVG intact
    def fake_fail(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        Path(cmd[-1]).write_text("corrupted", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 2, b"", b"error")

    monkeypatch.setattr("lattice.svg_plotter.subprocess.run", fake_fail)
    out_fail = tmp_path / "fail.svg"
    res_fail = export_plotter_svg(paths, BW_PALETTE, 50, 50, out_fail, vpype_optimize=True)
    assert res_fail.vpype_applied is False
    assert out_fail.read_text(encoding="utf-8") == initial_content

    # No leftover temporary files in tmp_path
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.startswith(".")]
    assert leftovers == []


# ---------------------------------------------------------------------------
# 6. Edge-case Grid Shapes, PlotterRenderer, Pipeline and Multi-colour Renders
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("shape", "fill"),
    [
        ((1, 1), 0.2),
        ((1, 5), 0.2),
        ((5, 1), 0.2),
        ((16, 16), 0.0),  # completely black
        ((16, 16), 0.5),  # flat mid-grey (zero Sobel gradient -> fallback angle)
    ],
)
@pytest.mark.parametrize("mode", ("stipple", "flow_field", "hatching"))
def test_plotter_handles_degenerate_and_flat_grids(
    shape: tuple[int, int], fill: float, mode: str
) -> None:
    """All three modes handle 1x1, 1x5, 5x1, all-black and flat grids cleanly."""
    grid = _make_grid(np.full(shape, fill, dtype=np.float32), cell_w=2, cell_h=2)
    renderer = PlotterRenderer()
    style = RenderStyle(options={"mode": mode, "iterations": 3, "seed": 1})
    img = renderer.render(grid, BW_PALETTE, style)
    assert img.size == (shape[1] * 2, shape[0] * 2)


def test_plotter_renderer_protocol_and_defaults_identity() -> None:
    """PlotterRenderer is registered, satisfies protocols and matches defaults_for()."""
    renderer = get_renderer("plotter")
    assert isinstance(renderer, PlotterRenderer)
    assert isinstance(renderer, CellRenderer)
    assert isinstance(renderer, FloatFrameRenderer)
    assert renderer.cell_aspect() == 1.0
    assert renderer.subgrid() == (1, 1)
    assert renderer.consumes() == frozenset({"index", "luma"})

    luma = np.linspace(0.0, 1.0, 20 * 20, dtype=np.float32).reshape(20, 20)
    grid = _make_grid(luma, cell_w=2, cell_h=2)

    img_empty = renderer.render(grid, BW_PALETTE, RenderStyle(options={}))
    img_defaults = renderer.render(
        grid, BW_PALETTE, RenderStyle(options=option_tools.defaults_for("plotter"))
    )
    assert img_empty.size == (40, 40)
    assert np.array_equal(np.asarray(img_empty), np.asarray(img_defaults))


@pytest.mark.parametrize(
    "style_dict",
    [
        {"mode": "stipple", "density": 1.2, "iterations": 4, "line_width": 3.0, "seed": 3},
        {"mode": "stipple", "tsp": True, "line_width": 2.5, "seed": 3},
        {"mode": "flow_field", "spacing": 5.0, "line_width": 2.0, "seed": 3},
        {"mode": "hatching", "spacing": 5.0, "angle": 30.0, "line_width": 2.0,
         "background": "#f0f0e8"},
    ],
)
def test_plotter_renderer_pipeline_multicolour_thick_lines_palette_exact(
    style_dict: dict[str, object],
) -> None:
    """All modes stay strictly palette-exact with >2 colours, line_width>1 and pixel_size>2."""
    h, w = 64, 64
    src = np.zeros((h, w, 3), dtype=np.float32)
    # Three distinct coloured quadrants + dark core so multiple palette colours appear
    src[:, :24] = [0.75, 0.1, 0.1]
    src[:, 24:48] = [0.1, 0.3, 0.75]
    src[:, 48:] = [0.05, 0.05, 0.05]

    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
        pixel_size=4,
        renderer="plotter",
        renderer_style=style_dict,
    )
    out = render_with_palette(src, spec, RGB_PALETTE)
    assert out.shape == (h, w, 3)
    assert out.dtype == np.uint8

    bg = str(style_dict.get("background", "#ffffff"))
    allowed = _palette_rgb8_set(RGB_PALETTE, bg)
    observed = {tuple(int(c) for c in px) for px in out.reshape(-1, 3)}
    assert observed <= allowed
    # Background plus at least two distinct ink colours drawn
    assert len(observed) >= 3


def test_plotter_renderer_pipeline_default_render() -> None:
    """pipeline.render works end-to-end with renderer='plotter'."""
    ramp = np.linspace(0.05, 0.95, 48, dtype=np.float32)
    src = np.ascontiguousarray(np.repeat(ramp[None, :, None], 48, axis=0).repeat(3, axis=2))
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
        pixel_size=2,
        renderer="plotter",
        renderer_style={"mode": "flow_field", "spacing": 6.0},
    )
    out = render(src, spec)
    assert out.shape == (48, 48, 3)
    assert out.dtype == np.uint8


def test_plotter_paths_for_round_trips_to_svg() -> None:
    """paths_for() exposes the same PlotPaths used by render() for direct SVG export."""
    luma = np.full((24, 24), 0.2, dtype=np.float32)
    index = np.zeros((24, 24), dtype=np.int32)
    index[:, 12:] = 1
    grid = _make_grid(luma, index=index, cell_w=2, cell_h=2)

    style = RenderStyle(options={"mode": "hatching", "spacing": 6.0, "angle": 45.0})
    renderer = PlotterRenderer()
    via_method = renderer.paths_for(grid, RGB_PALETTE, style)
    via_func = paths_for(grid, RGB_PALETTE, style)

    assert len(via_method) == len(via_func) > 0
    svg_text, final_paths, layers = render_plotter_svg(
        via_method, RGB_PALETTE, width=48, height=48
    )
    assert layers == 2
    assert len(final_paths) > 0
    ET.fromstring(svg_text)


def test_plotter_renderer_and_generators_reject_invalid_and_non_finite_options() -> None:
    """Invalid, NaN, inf and bool options raise ValueError cleanly."""
    grid = _make_grid(np.full((8, 8), 0.3, dtype=np.float32))
    renderer = PlotterRenderer()
    for bad in (
        {"mode": "unknown"},
        {"density": 0.0},
        {"density": True},
        {"density": float("inf")},
        {"iterations": -1},
        {"iterations": True},
        {"line_width": 99.0},
        {"line_width": False},
        {"spacing": 0.1},
        {"angle": 200.0},
        {"angle": float("-inf")},
        {"tsp": "yes"},
        {"seed": -5},
        {"seed": True},
        {"background": "not-a-colour"},
    ):
        with pytest.raises(ValueError):
            renderer.render(grid, BW_PALETTE, RenderStyle(options=bad))

    # Non-finite values passed directly to generators raise ValueError
    with pytest.raises(ValueError):
        generate_hatching(grid, angle=float("nan"))
    with pytest.raises(ValueError):
        generate_hatching(grid, spacing=float("inf"))
    with pytest.raises(ValueError):
        generate_flow_field(grid, angle=float("inf"))
    with pytest.raises(ValueError):
        generate_flow_field(grid, spacing=float("nan"))
    with pytest.raises(ValueError):
        generate_stipple(grid, density=float("nan"))
    with pytest.raises(ValueError):
        optimize_paths([], simplify_tol=float("nan"))
    with pytest.raises(ValueError):
        optimize_paths([], merge_tol=float("inf"))
