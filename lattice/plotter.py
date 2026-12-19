"""Generative pen-plotter geometry engine (pure NumPy/Numba, Qt-free).

Provides three deterministic vector path generators driven by a quantised ``CellGrid``:

* ``stipple``: weighted Voronoi / LBG stippling via exact bucket-accelerated Lloyd
  relaxation, with an optional single-line TSP art mode (nearest-neighbour + bounded 2-opt).
* ``flow_field``: Sobel tangent streamlines integrated by RK2 (midpoint) with an
  intrusive linked-list spatial occupancy grid enforcing exact minimum spacing with
  strictly bounded memory.
* ``hatching``: multi-layer parallel cross-hatching (base angle, +90 deg, +45 deg)
  clipped cleanly to open segments outside light regions.

Also provides plotter path optimisation (iterative Ramer-Douglas-Peucker simplification,
greedy nearest-neighbour ordering with automatic O(n log n) boustrophedon fallback above
``MAX_QUADRATIC_PATHS``, endpoint merging with segment reversal) and pen-up travel
distance measurement.
"""

from __future__ import annotations

import math
import numbers
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
from numba import njit

from lattice.cell import CellGrid

MODES = ("stipple", "flow_field", "hatching", "wavy_intaglio", "contour_lines")
DEFAULT_MODE = "stipple"
DEFAULT_DENSITY = 1.0
DEFAULT_ITERATIONS = 8
DEFAULT_SPACING = 6.0
DEFAULT_ANGLE = 45.0
DEFAULT_SEED = 0
DEFAULT_MAX_STEPS = 80
DEFAULT_THRESHOLD = 0.15
DEFAULT_STEP_SIZE = 1.5
DEFAULT_FREQUENCY = 0.25
DEFAULT_AMPLITUDE = 2.5
DEFAULT_WAVY_THRESHOLD = 0.08
DEFAULT_CONTOUR_LEVELS = 8
DEFAULT_CONTOUR_SMOOTH = 1
HATCH_THRESHOLDS = (0.25, 0.55, 0.80)

MAX_FLOW_SEEDS = 150_000
MAX_OCC_BUCKETS = 500_000
MAX_FLOW_POINTS = 500_000
MAX_INTAGLIO_POINTS = MAX_FLOW_POINTS
MAX_QUADRATIC_PATHS = 10_000

_MAX_VORONOI_SIDE = 200
_MAX_STIPPLES = 6000
_STIPPLE_BASE_AREA = 36.0
_MIN_INK_WEIGHT = 1e-4
_MIN_SEGMENT_LEN = 0.5
_ALPHA_EPS = 1e-4


def _check_finite_float(name: str, value: float, *, minimum: float | None = None) -> float:
    """Validate that value is a finite non-bool float (optionally >= minimum)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number, got {value!r}")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if minimum is not None and num < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value!r}")
    return num


@dataclass(frozen=True, eq=False)
class PlotPath:
    """One vector plotter primitive: a stipple point (N=1) or open polyline (N>=2)."""

    points: np.ndarray
    palette_index: int
    radius: float | None = None

    def __post_init__(self) -> None:
        pts = np.array(self.points, dtype=np.float32, copy=True, order="C")
        if pts.ndim != 2 or pts.shape[1] != 2 or pts.shape[0] < 1:
            raise ValueError(
                f"PlotPath points must have shape (N, 2) with N >= 1, got {pts.shape}"
            )
        if not bool(np.all(np.isfinite(pts))):
            raise ValueError("PlotPath points must contain only finite coordinates")
        if isinstance(self.palette_index, bool) or not isinstance(
            self.palette_index, (int, np.integer)
        ):
            raise ValueError(
                f"PlotPath palette_index must be an int, got {self.palette_index!r}"
            )
        pidx = int(self.palette_index)
        if pidx < 0:
            raise ValueError(f"PlotPath palette_index must be >= 0, got {self.palette_index!r}")
        object.__setattr__(self, "points", pts)
        object.__setattr__(self, "palette_index", pidx)
        if self.radius is not None:
            rad = _check_finite_float("radius", self.radius, minimum=0.0)
            object.__setattr__(self, "radius", rad)


def _ink_field(grid: CellGrid) -> np.ndarray:
    """Return (rows, cols) float32 ink density in [0, 1], dark=1 and light=0.

    When the grid carries per-cell alpha, a transparent cell carries no ink at all: its
    density is forced to zero, so stipples, flow-field streamlines and hatching segments
    stop at the transparent void instead of drawing through it.
    """
    luma = np.asarray(grid.luma, dtype=np.float32).reshape(grid.rows, grid.cols)
    ink = 1.0 - np.clip(luma, np.float32(0.0), np.float32(1.0))
    if grid.alpha is not None:
        plane = np.asarray(grid.alpha, dtype=np.float32).reshape(grid.rows, grid.cols)
        ink = np.where(plane > _ALPHA_EPS, ink, np.float32(0.0))
    return np.ascontiguousarray(ink, dtype=np.float32)


def _canvas_size(grid: CellGrid) -> tuple[int, int]:
    """Return (width, height) in pixels of the grid's canvas."""
    return int(grid.cols * grid.cell_w), int(grid.rows * grid.cell_h)


@njit(cache=True)
def _lloyd_step_numba(
    sx: np.ndarray,
    sy: np.ndarray,
    rho: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, float]:
    """Run one exact bucket-accelerated weighted Lloyd step and return (new_sx, new_sy, energy)."""
    gh, gw = rho.shape
    n = sx.shape[0]
    new_sx = sx.copy()
    new_sy = sy.copy()
    if n == 0 or gh == 0 or gw == 0:
        return new_sx, new_sy, 0.0

    cell_sz = math.sqrt(float(gw * gh) / float(n))
    if cell_sz < 1.0:
        cell_sz = 1.0
    bx_count = max(1, int(math.ceil(gw / cell_sz)))
    by_count = max(1, int(math.ceil(gh / cell_sz)))
    n_buckets = bx_count * by_count

    counts = np.zeros(n_buckets, dtype=np.int32)
    for i in range(n):
        bx = int(sx[i] / cell_sz)
        if bx < 0:
            bx = 0
        elif bx >= bx_count:
            bx = bx_count - 1
        by = int(sy[i] / cell_sz)
        if by < 0:
            by = 0
        elif by >= by_count:
            by = by_count - 1
        counts[by * bx_count + bx] += 1

    offsets = np.zeros(n_buckets + 1, dtype=np.int32)
    for b in range(n_buckets):
        offsets[b + 1] = offsets[b] + counts[b]

    cursor = offsets[:-1].copy()
    bucket_sites = np.empty(n, dtype=np.int32)
    for i in range(n):
        bx = int(sx[i] / cell_sz)
        if bx < 0:
            bx = 0
        elif bx >= bx_count:
            bx = bx_count - 1
        by = int(sy[i] / cell_sz)
        if by < 0:
            by = 0
        elif by >= by_count:
            by = by_count - 1
        b = by * bx_count + bx
        bucket_sites[cursor[b]] = i
        cursor[b] += 1

    sum_w = np.zeros(n, dtype=np.float64)
    sum_x = np.zeros(n, dtype=np.float64)
    sum_y = np.zeros(n, dtype=np.float64)
    energy = 0.0

    for py in range(gh):
        fy = py + 0.5
        cby = int(fy / cell_sz)
        if cby >= by_count:
            cby = by_count - 1
        for px in range(gw):
            w = float(rho[py, px])
            if w <= 0.0:
                continue
            fx = px + 0.5
            cbx = int(fx / cell_sz)
            if cbx >= bx_count:
                cbx = bx_count - 1

            best_id = -1
            best_d2 = 0.0
            max_r = max(cbx, bx_count - 1 - cbx, cby, by_count - 1 - cby)

            for r in range(max_r + 1):
                if best_id != -1 and r > 0:
                    min_dist = (r - 1) * cell_sz
                    if min_dist * min_dist > best_d2:
                        break
                if r == 0:
                    b = cby * bx_count + cbx
                    for k in range(offsets[b], offsets[b + 1]):
                        sid = bucket_sites[k]
                        dx = fx - sx[sid]
                        dy = fy - sy[sid]
                        d2 = dx * dx + dy * dy
                        if best_id == -1 or d2 < best_d2 or (d2 == best_d2 and sid < best_id):
                            best_d2 = d2
                            best_id = sid
                else:
                    x0 = cbx - r
                    x1 = cbx + r
                    y0 = cby - r
                    y1 = cby + r

                    cx0 = 0 if x0 < 0 else x0
                    cx1 = bx_count - 1 if x1 >= bx_count else x1
                    if y0 >= 0:
                        row_off = y0 * bx_count
                        for bx in range(cx0, cx1 + 1):
                            b = row_off + bx
                            for k in range(offsets[b], offsets[b + 1]):
                                sid = bucket_sites[k]
                                dx = fx - sx[sid]
                                dy = fy - sy[sid]
                                d2 = dx * dx + dy * dy
                                if (
                                    best_id == -1
                                    or d2 < best_d2
                                    or (d2 == best_d2 and sid < best_id)
                                ):
                                    best_d2 = d2
                                    best_id = sid
                    if y1 < by_count:
                        row_off = y1 * bx_count
                        for bx in range(cx0, cx1 + 1):
                            b = row_off + bx
                            for k in range(offsets[b], offsets[b + 1]):
                                sid = bucket_sites[k]
                                dx = fx - sx[sid]
                                dy = fy - sy[sid]
                                d2 = dx * dx + dy * dy
                                if (
                                    best_id == -1
                                    or d2 < best_d2
                                    or (d2 == best_d2 and sid < best_id)
                                ):
                                    best_d2 = d2
                                    best_id = sid

                    cy0 = 0 if (y0 + 1) < 0 else (y0 + 1)
                    cy1 = by_count - 1 if (y1 - 1) >= by_count else (y1 - 1)
                    if x0 >= 0:
                        for by in range(cy0, cy1 + 1):
                            b = by * bx_count + x0
                            for k in range(offsets[b], offsets[b + 1]):
                                sid = bucket_sites[k]
                                dx = fx - sx[sid]
                                dy = fy - sy[sid]
                                d2 = dx * dx + dy * dy
                                if (
                                    best_id == -1
                                    or d2 < best_d2
                                    or (d2 == best_d2 and sid < best_id)
                                ):
                                    best_d2 = d2
                                    best_id = sid
                    if x1 < bx_count:
                        for by in range(cy0, cy1 + 1):
                            b = by * bx_count + x1
                            for k in range(offsets[b], offsets[b + 1]):
                                sid = bucket_sites[k]
                                dx = fx - sx[sid]
                                dy = fy - sy[sid]
                                d2 = dx * dx + dy * dy
                                if (
                                    best_id == -1
                                    or d2 < best_d2
                                    or (d2 == best_d2 and sid < best_id)
                                ):
                                    best_d2 = d2
                                    best_id = sid

            if best_id >= 0:
                sum_w[best_id] += w
                sum_x[best_id] += w * fx
                sum_y[best_id] += w * fy
                energy += w * best_d2

    for i in range(n):
        if sum_w[i] > 0.0:
            new_sx[i] = sum_x[i] / sum_w[i]
            new_sy[i] = sum_y[i] / sum_w[i]

    return new_sx, new_sy, energy


def lloyd_relax(
    sx: np.ndarray,
    sy: np.ndarray,
    rho: np.ndarray,
    iterations: int,
) -> tuple[np.ndarray, np.ndarray, list[float]]:
    """Run ``iterations`` weighted Lloyd passes and return (sx, sy, energy_history)."""
    cur_x = np.ascontiguousarray(sx, dtype=np.float64)
    cur_y = np.ascontiguousarray(sy, dtype=np.float64)
    density = np.ascontiguousarray(rho, dtype=np.float32)
    energies: list[float] = []
    for _ in range(max(0, int(iterations))):
        cur_x, cur_y, energy = _lloyd_step_numba(cur_x, cur_y, density)
        energies.append(float(energy))
    return cur_x, cur_y, energies


@njit(cache=True)
def _tsp_open_tour_numba(pts: np.ndarray, max_passes: int = 12, window: int = 250) -> np.ndarray:
    """Build a short open TSP path via greedy nearest-neighbour + bounded 2-opt."""
    n = pts.shape[0]
    if n <= 2:
        return pts.copy()

    start = 0
    best_origin = pts[0, 0] * pts[0, 0] + pts[0, 1] * pts[0, 1]
    for i in range(1, n):
        d2 = pts[i, 0] * pts[i, 0] + pts[i, 1] * pts[i, 1]
        if d2 < best_origin:
            best_origin = d2
            start = i

    visited = np.zeros(n, dtype=np.uint8)
    order = np.empty(n, dtype=np.int32)
    order[0] = start
    visited[start] = 1
    cur = start

    for step in range(1, n):
        cx = pts[cur, 0]
        cy = pts[cur, 1]
        best_j = -1
        best_d2 = 0.0
        for j in range(n):
            if visited[j] == 0:
                dx = pts[j, 0] - cx
                dy = pts[j, 1] - cy
                d2 = dx * dx + dy * dy
                if best_j == -1 or d2 < best_d2:
                    best_d2 = d2
                    best_j = j
        order[step] = best_j
        visited[best_j] = 1
        cur = best_j

    for _ in range(max_passes):
        improved = False
        for i in range(n - 2):
            a = order[i]
            b = order[i + 1]
            ax = pts[a, 0]
            ay = pts[a, 1]
            bx = pts[b, 0]
            by = pts[b, 1]
            dab = math.hypot(bx - ax, by - ay)

            j_limit = n - 1
            if i + 2 + window < j_limit:
                j_limit = i + 2 + window

            for j in range(i + 2, j_limit + 1):
                c = order[j]
                cx = pts[c, 0]
                cy = pts[c, 1]
                if j == n - 1:
                    if math.hypot(cx - ax, cy - ay) + 1e-6 < dab:
                        lo = i + 1
                        hi = j
                        while lo < hi:
                            tmp = order[lo]
                            order[lo] = order[hi]
                            order[hi] = tmp
                            lo += 1
                            hi -= 1
                        b = order[i + 1]
                        bx = pts[b, 0]
                        by = pts[b, 1]
                        dab = math.hypot(bx - ax, by - ay)
                        improved = True
                else:
                    d = order[j + 1]
                    dx_p = pts[d, 0]
                    dy_p = pts[d, 1]
                    before = dab + math.hypot(dx_p - cx, dy_p - cy)
                    after = math.hypot(cx - ax, cy - ay) + math.hypot(dx_p - bx, dy_p - by)
                    if after + 1e-6 < before:
                        lo = i + 1
                        hi = j
                        while lo < hi:
                            tmp = order[lo]
                            order[lo] = order[hi]
                            order[hi] = tmp
                            lo += 1
                            hi -= 1
                        b = order[i + 1]
                        bx = pts[b, 0]
                        by = pts[b, 1]
                        dab = math.hypot(bx - ax, by - ay)
                        improved = True
        if not improved:
            break

    out = np.empty((n, 2), dtype=np.float32)
    for i in range(n):
        idx = order[i]
        out[i, 0] = pts[idx, 0]
        out[i, 1] = pts[idx, 1]
    return out


def generate_stipple(
    grid: CellGrid,
    *,
    density: float = DEFAULT_DENSITY,
    iterations: int = DEFAULT_ITERATIONS,
    seed: int = DEFAULT_SEED,
    tsp: bool = False,
    count: int | None = None,
) -> list[PlotPath]:
    """Generate weighted Voronoi stipples (or single-line TSP art per colour)."""
    density_f = _check_finite_float("density", density, minimum=0.0)
    if isinstance(iterations, bool) or not isinstance(iterations, int) or iterations < 0:
        raise ValueError(f"iterations must be a non-negative int, got {iterations!r}")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError(f"seed must be an int, got {seed!r}")
    if not isinstance(tsp, bool):
        raise ValueError(f"tsp must be a bool, got {tsp!r}")
    if count is not None and (isinstance(count, bool) or not isinstance(count, int) or count < 0):
        raise ValueError(f"count must be a non-negative int or None, got {count!r}")

    width, height = _canvas_size(grid)
    if width < 1 or height < 1 or grid.rows < 1 or grid.cols < 1:
        return []
    ink = _ink_field(grid)

    if max(width, height) <= _MAX_VORONOI_SIDE:
        gw, gh = width, height
    else:
        scale = _MAX_VORONOI_SIDE / float(max(width, height))
        gw = max(1, int(round(width * scale)))
        gh = max(1, int(round(height * scale)))

    xs = np.minimum(
        grid.cols - 1,
        ((np.arange(gw, dtype=np.float64) + 0.5) * grid.cols / gw).astype(np.intp),
    )
    ys = np.minimum(
        grid.rows - 1,
        ((np.arange(gh, dtype=np.float64) + 0.5) * grid.rows / gh).astype(np.intp),
    )
    rho = np.ascontiguousarray(ink[ys[:, None], xs[None, :]], dtype=np.float32)
    rho = np.where(rho >= _MIN_INK_WEIGHT, rho, np.float32(0.0))

    total_weight = float(rho.sum())
    if total_weight <= 0.0:
        return []

    if count is not None:
        n_points = int(count)
    else:
        if density_f <= 0.0:
            return []
        mean_ink = total_weight / float(gw * gh)
        ink_area = mean_ink * float(width * height)
        n_points = int(round((ink_area / _STIPPLE_BASE_AREA) * density_f))
        n_points = max(1, min(_MAX_STIPPLES, n_points))

    if n_points <= 0:
        return []

    rng = np.random.default_rng(int(seed))
    flat = rho.ravel().astype(np.float64)
    cdf = np.cumsum(flat)
    cdf /= cdf[-1]
    sampled = np.searchsorted(cdf, rng.random(n_points), side="right")
    sampled = np.minimum(sampled, flat.size - 1)
    sx = (sampled % gw).astype(np.float64) + rng.random(n_points)
    sy = (sampled // gw).astype(np.float64) + rng.random(n_points)

    sx, sy, _ = lloyd_relax(sx, sy, rho, int(iterations))

    scale_x = float(width) / float(gw)
    scale_y = float(height) / float(gh)
    cx = np.clip(sx * scale_x, 0.0, float(width) - 1e-3)
    cy = np.clip(sy * scale_y, 0.0, float(height) - 1e-3)

    cols = np.clip(np.floor(cx / grid.cell_w).astype(np.intp), 0, grid.cols - 1)
    rows = np.clip(np.floor(cy / grid.cell_h).astype(np.intp), 0, grid.rows - 1)
    indices = np.asarray(grid.index, dtype=np.int32)[rows, cols]
    local_ink = ink[rows, cols]

    if not tsp:
        paths: list[PlotPath] = []
        for i in range(n_points):
            pt = np.array([[cx[i], cy[i]]], dtype=np.float32)
            radius = 0.5 + 0.75 * float(local_ink[i])
            paths.append(PlotPath(points=pt, palette_index=int(indices[i]), radius=radius))
        return paths

    paths = []
    for pidx in sorted(set(int(v) for v in indices)):
        mask = indices == pidx
        pts = np.ascontiguousarray(np.column_stack((cx[mask], cy[mask])), dtype=np.float32)
        if pts.shape[0] == 1:
            paths.append(PlotPath(points=pts, palette_index=pidx, radius=1.0))
        else:
            tour = _tsp_open_tour_numba(pts)
            paths.append(PlotPath(points=tour, palette_index=pidx))
    return paths


def _smooth_luma(luma: np.ndarray, passes: int = 2) -> np.ndarray:
    """Apply separable 3x3 Gaussian smoothing with edge replication."""
    out = np.ascontiguousarray(luma, dtype=np.float32)
    for _ in range(passes):
        padded = np.pad(out, ((1, 1), (0, 0)), mode="edge")
        out = 0.25 * padded[:-2, :] + 0.5 * padded[1:-1, :] + 0.25 * padded[2:, :]
        padded = np.pad(out, ((0, 0), (1, 1)), mode="edge")
        out = 0.25 * padded[:, :-2] + 0.5 * padded[:, 1:-1] + 0.25 * padded[:, 2:]
    return np.ascontiguousarray(out, dtype=np.float32)


def _sobel_tangent_field(
    luma: np.ndarray,
    cell_w: int,
    cell_h: int,
    fallback_angle_deg: float,
) -> tuple[np.ndarray, np.ndarray]:
    """Compute normalised Sobel tangent vectors (-gy, gx) on the cell grid."""
    smooth = _smooth_luma(luma, passes=2)
    p = np.pad(smooth, ((1, 1), (1, 1)), mode="edge")
    gx = (
        -p[:-2, :-2] + p[:-2, 2:]
        - 2.0 * p[1:-1, :-2] + 2.0 * p[1:-1, 2:]
        - p[2:, :-2] + p[2:, 2:]
    )
    gy = (
        -p[:-2, :-2] - 2.0 * p[:-2, 1:-1] - p[:-2, 2:]
        + p[2:, :-2] + 2.0 * p[2:, 1:-1] + p[2:, 2:]
    )
    tx = -gy * float(cell_w)
    ty = gx * float(cell_h)
    mag = np.hypot(tx, ty)
    rad = math.radians(float(fallback_angle_deg))
    fb_x = np.float32(math.cos(rad))
    fb_y = np.float32(math.sin(rad))
    valid = mag > 1e-5
    safe = np.where(valid, mag, np.float32(1.0))
    ux = np.where(valid, tx / safe, fb_x).astype(np.float32)
    uy = np.where(valid, ty / safe, fb_y).astype(np.float32)
    return np.ascontiguousarray(ux), np.ascontiguousarray(uy)


@njit(cache=True)
def _sample_bilinear(field: np.ndarray, fx: float, fy: float) -> float:
    """Bilinearly sample a 2D float32 array at cell-centre coordinates (fx, fy)."""
    rows, cols = field.shape
    if fx < 0.0:
        fx = 0.0
    elif fx > cols - 1:
        fx = float(cols - 1)
    if fy < 0.0:
        fy = 0.0
    elif fy > rows - 1:
        fy = float(rows - 1)

    x0 = int(math.floor(fx))
    y0 = int(math.floor(fy))
    x1 = x0 + 1 if x0 + 1 < cols else x0
    y1 = y0 + 1 if y0 + 1 < rows else y0
    tx = fx - x0
    ty = fy - y0

    v00 = float(field[y0, x0])
    v10 = float(field[y0, x1])
    v01 = float(field[y1, x0])
    v11 = float(field[y1, x1])
    top = v00 + (v10 - v00) * tx
    bot = v01 + (v11 - v01) * tx
    return top + (bot - top) * ty


@njit(cache=True)
def _sample_tangent(
    ux: np.ndarray,
    uy: np.ndarray,
    x: float,
    y: float,
    cell_w: float,
    cell_h: float,
    fb_x: float,
    fb_y: float,
) -> tuple[float, float]:
    """Sample normalised tangent vector at canvas pixel (x, y)."""
    fx = x / cell_w - 0.5
    fy = y / cell_h - 0.5
    vx = _sample_bilinear(ux, fx, fy)
    vy = _sample_bilinear(uy, fx, fy)
    mag = math.hypot(vx, vy)
    if mag < 1e-5:
        return fb_x, fb_y
    return vx / mag, vy / mag


@njit(cache=True)
def _occ_is_clear(
    x: float,
    y: float,
    line_id: int,
    step_idx: int,
    self_skip: int,
    bucket_size: float,
    min_spacing_sq: float,
    head: np.ndarray,
    pts_buf: np.ndarray,
    occ_next: np.ndarray,
    occ_line: np.ndarray,
    occ_step: np.ndarray,
) -> bool:
    """Return True if (x, y) is at least min_spacing from every occupied vertex."""
    occ_h, occ_w = head.shape
    cx = int(x / bucket_size)
    if cx < 0:
        cx = 0
    elif cx >= occ_w:
        cx = occ_w - 1
    cy = int(y / bucket_size)
    if cy < 0:
        cy = 0
    elif cy >= occ_h:
        cy = occ_h - 1

    y0 = cy - 1 if cy > 0 else 0
    y1 = cy + 1 if cy + 1 < occ_h else occ_h - 1
    x0 = cx - 1 if cx > 0 else 0
    x1 = cx + 1 if cx + 1 < occ_w else occ_w - 1

    for gy in range(y0, y1 + 1):
        for gx in range(x0, x1 + 1):
            node = head[gy, gx]
            while node != -1:
                if occ_line[node] == line_id:
                    if abs(step_idx - occ_step[node]) <= self_skip:
                        node = occ_next[node]
                        continue
                dx = x - float(pts_buf[node, 0])
                dy = y - float(pts_buf[node, 1])
                if dx * dx + dy * dy < min_spacing_sq:
                    return False
                node = occ_next[node]
    return True


@njit(cache=True)
def _occ_insert(
    pt_idx: int,
    x: float,
    y: float,
    line_id: int,
    step_idx: int,
    bucket_size: float,
    head: np.ndarray,
    occ_next: np.ndarray,
    occ_line: np.ndarray,
    occ_step: np.ndarray,
) -> None:
    """Link one accepted vertex into the intrusive spatial hash bucket."""
    occ_h, occ_w = head.shape
    cx = int(x / bucket_size)
    if cx < 0:
        cx = 0
    elif cx >= occ_w:
        cx = occ_w - 1
    cy = int(y / bucket_size)
    if cy < 0:
        cy = 0
    elif cy >= occ_h:
        cy = occ_h - 1
    occ_line[pt_idx] = line_id
    occ_step[pt_idx] = step_idx
    occ_next[pt_idx] = head[cy, cx]
    head[cy, cx] = pt_idx


@njit(cache=True)
def _trace_streamlines_numba(
    seeds_x: np.ndarray,
    seeds_y: np.ndarray,
    ink: np.ndarray,
    ux: np.ndarray,
    uy: np.ndarray,
    width: int,
    height: int,
    cell_w: float,
    cell_h: float,
    min_spacing: float,
    bucket_size: float,
    step_size: float,
    max_steps: int,
    threshold: float,
    fb_x: float,
    fb_y: float,
    max_points: int,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Trace RK2 streamlines with an unbounded-per-bucket intrusive spatial hash."""
    occ_w = max(1, int(math.ceil(width / bucket_size)))
    occ_h = max(1, int(math.ceil(height / bucket_size)))
    head = np.full((occ_h, occ_w), -1, dtype=np.int32)

    min_spacing_sq = min_spacing * min_spacing
    self_skip = max(2, int(math.ceil(min_spacing / max(step_size, 0.25))) + 2)
    half_steps = max(1, max_steps // 2)

    n_seeds = seeds_x.shape[0]
    buf_cap = min(max_points, max(1024, min(n_seeds, 16_384) * 4))
    pts_buf = np.empty((buf_cap, 2), dtype=np.float32)
    occ_next = np.empty(buf_cap, dtype=np.int32)
    occ_line = np.empty(buf_cap, dtype=np.int32)
    occ_step = np.empty(buf_cap, dtype=np.int32)

    starts = np.empty(n_seeds, dtype=np.int32)
    lengths = np.empty(n_seeds, dtype=np.int32)

    fwd_x = np.empty(half_steps + 1, dtype=np.float32)
    fwd_y = np.empty(half_steps + 1, dtype=np.float32)
    bwd_x = np.empty(half_steps + 1, dtype=np.float32)
    bwd_y = np.empty(half_steps + 1, dtype=np.float32)

    n_lines = 0
    total_pts = 0
    w_f = float(width)
    h_f = float(height)

    for s in range(n_seeds):
        if total_pts + 2 > max_points:
            break
        sx = float(seeds_x[s])
        sy = float(seeds_y[s])
        if sx < 0.0 or sx >= w_f or sy < 0.0 or sy >= h_f:
            continue
        if _sample_bilinear(ink, sx / cell_w - 0.5, sy / cell_h - 0.5) < threshold:
            continue
        if not _occ_is_clear(
            sx, sy, -1, 0, self_skip, bucket_size, min_spacing_sq,
            head, pts_buf, occ_next, occ_line, occ_step,
        ):
            continue

        line_id = n_lines
        fx, fy = sx, sy
        n_fwd = 0
        for step in range(1, half_steps + 1):
            u1, v1 = _sample_tangent(ux, uy, fx, fy, cell_w, cell_h, fb_x, fb_y)
            mx = fx + 0.5 * step_size * u1
            my = fy + 0.5 * step_size * v1
            if mx < 0.0 or mx >= w_f or my < 0.0 or my >= h_f:
                break
            u2, v2 = _sample_tangent(ux, uy, mx, my, cell_w, cell_h, fb_x, fb_y)
            nx = fx + step_size * u2
            ny = fy + step_size * v2
            if nx < 0.0 or nx >= w_f or ny < 0.0 or ny >= h_f:
                break
            if _sample_bilinear(ink, nx / cell_w - 0.5, ny / cell_h - 0.5) < threshold:
                break
            if not _occ_is_clear(
                nx, ny, line_id, step, self_skip, bucket_size, min_spacing_sq,
                head, pts_buf, occ_next, occ_line, occ_step,
            ):
                break
            collided = False
            if step > self_skip:
                for prev in range(step - self_skip):
                    px_p = sx if prev == 0 else float(fwd_x[prev - 1])
                    py_p = sy if prev == 0 else float(fwd_y[prev - 1])
                    dx_s = nx - px_p
                    dy_s = ny - py_p
                    if dx_s * dx_s + dy_s * dy_s < min_spacing_sq:
                        collided = True
                        break
            if collided:
                break
            fwd_x[n_fwd] = nx
            fwd_y[n_fwd] = ny
            n_fwd += 1
            fx, fy = nx, ny

        bx, by = sx, sy
        n_bwd = 0
        for step in range(1, half_steps + 1):
            u1, v1 = _sample_tangent(ux, uy, bx, by, cell_w, cell_h, fb_x, fb_y)
            mx = bx - 0.5 * step_size * u1
            my = by - 0.5 * step_size * v1
            if mx < 0.0 or mx >= w_f or my < 0.0 or my >= h_f:
                break
            u2, v2 = _sample_tangent(ux, uy, mx, my, cell_w, cell_h, fb_x, fb_y)
            nx = bx - step_size * u2
            ny = by - step_size * v2
            if nx < 0.0 or nx >= w_f or ny < 0.0 or ny >= h_f:
                break
            if _sample_bilinear(ink, nx / cell_w - 0.5, ny / cell_h - 0.5) < threshold:
                break
            if not _occ_is_clear(
                nx, ny, line_id, -step, self_skip, bucket_size, min_spacing_sq,
                head, pts_buf, occ_next, occ_line, occ_step,
            ):
                break
            collided = False
            for prev_f in range(n_fwd):
                if step + (prev_f + 1) <= self_skip:
                    continue
                dx_s = nx - float(fwd_x[prev_f])
                dy_s = ny - float(fwd_y[prev_f])
                if dx_s * dx_s + dy_s * dy_s < min_spacing_sq:
                    collided = True
                    break
            if not collided and step > self_skip:
                for prev_b in range(step - self_skip):
                    px_p = sx if prev_b == 0 else float(bwd_x[prev_b - 1])
                    py_p = sy if prev_b == 0 else float(bwd_y[prev_b - 1])
                    dx_s = nx - px_p
                    dy_s = ny - py_p
                    if dx_s * dx_s + dy_s * dy_s < min_spacing_sq:
                        collided = True
                        break
            if collided:
                break
            bwd_x[n_bwd] = nx
            bwd_y[n_bwd] = ny
            n_bwd += 1
            bx, by = nx, ny

        line_len = n_bwd + 1 + n_fwd
        if line_len < 2:
            continue
        if total_pts + line_len > max_points:
            break

        if total_pts + line_len > buf_cap:
            new_cap = min(max_points, max(buf_cap * 2, total_pts + line_len))
            new_buf = np.empty((new_cap, 2), dtype=np.float32)
            new_next = np.empty(new_cap, dtype=np.int32)
            new_line = np.empty(new_cap, dtype=np.int32)
            new_step = np.empty(new_cap, dtype=np.int32)
            for k in range(total_pts):
                new_buf[k, 0] = pts_buf[k, 0]
                new_buf[k, 1] = pts_buf[k, 1]
                new_next[k] = occ_next[k]
                new_line[k] = occ_line[k]
                new_step[k] = occ_step[k]
            pts_buf = new_buf
            occ_next = new_next
            occ_line = new_line
            occ_step = new_step
            buf_cap = new_cap

        starts[n_lines] = total_pts
        lengths[n_lines] = line_len
        step_counter = 0
        for k in range(n_bwd - 1, -1, -1):
            px_v = float(bwd_x[k])
            py_v = float(bwd_y[k])
            pts_buf[total_pts, 0] = px_v
            pts_buf[total_pts, 1] = py_v
            _occ_insert(
                total_pts, px_v, py_v, line_id, step_counter, bucket_size,
                head, occ_next, occ_line, occ_step,
            )
            total_pts += 1
            step_counter += 1

        pts_buf[total_pts, 0] = sx
        pts_buf[total_pts, 1] = sy
        _occ_insert(
            total_pts, sx, sy, line_id, step_counter, bucket_size,
            head, occ_next, occ_line, occ_step,
        )
        total_pts += 1
        step_counter += 1

        for k in range(n_fwd):
            px_v = float(fwd_x[k])
            py_v = float(fwd_y[k])
            pts_buf[total_pts, 0] = px_v
            pts_buf[total_pts, 1] = py_v
            _occ_insert(
                total_pts, px_v, py_v, line_id, step_counter, bucket_size,
                head, occ_next, occ_line, occ_step,
            )
            total_pts += 1
            step_counter += 1

        n_lines += 1

    return pts_buf[:total_pts], starts[:n_lines], lengths[:n_lines]


def _split_polyline_by_palette(
    pts: np.ndarray,
    grid: CellGrid,
) -> list[PlotPath]:
    """Split one polyline into single-colour PlotPaths, smoothing isolated 1-point blips."""
    cols = np.clip(np.floor(pts[:, 0] / grid.cell_w).astype(np.intp), 0, grid.cols - 1)
    rows = np.clip(np.floor(pts[:, 1] / grid.cell_h).astype(np.intp), 0, grid.rows - 1)
    colours = np.asarray(grid.index, dtype=np.int32)[rows, cols].copy()
    n = colours.shape[0]
    if n < 2:
        return []
    if n >= 3:
        for i in range(1, n - 1):
            if colours[i] != colours[i - 1] and colours[i - 1] == colours[i + 1]:
                colours[i] = colours[i - 1]

    out: list[PlotPath] = []
    changes = (np.flatnonzero(colours[1:] != colours[:-1]) + 1).tolist()
    run_start = 0
    for change in changes:
        seg = pts[run_start : change + 1]
        out.append(PlotPath(points=seg, palette_index=int(colours[run_start])))
        run_start = change
    if n - run_start >= 2:
        out.append(PlotPath(points=pts[run_start:n], palette_index=int(colours[run_start])))
    return out


def _bounded_grid_pitch(
    width: int, height: int, initial_pitch: float, max_cells: int
) -> float:
    """Return pitch >= initial_pitch such that ceil(w/pitch) * ceil(h/pitch) <= max_cells."""
    pitch = max(1.0, float(initial_pitch))
    nx = max(1, int(math.ceil(width / pitch)))
    ny = max(1, int(math.ceil(height / pitch)))
    if nx * ny <= max_cells:
        return pitch
    pitch = max(pitch, math.sqrt((float(width) * float(height)) / float(max_cells)))
    while (
        max(1, int(math.ceil(width / pitch)))
        * max(1, int(math.ceil(height / pitch)))
        > max_cells
    ):
        pitch *= 1.05
    return pitch


def generate_flow_field(
    grid: CellGrid,
    *,
    density: float = DEFAULT_DENSITY,
    spacing: float = DEFAULT_SPACING,
    angle: float = DEFAULT_ANGLE,
    max_steps: int = DEFAULT_MAX_STEPS,
    threshold: float = DEFAULT_THRESHOLD,
    step_size: float = DEFAULT_STEP_SIZE,
    seed: int = DEFAULT_SEED,
) -> list[PlotPath]:
    """Generate Sobel tangent streamlines integrated by RK2 with bounded-memory occupancy."""
    density_f = _check_finite_float("density", density, minimum=0.0)
    spacing_f = _check_finite_float("spacing", spacing, minimum=0.0)
    angle_f = _check_finite_float("angle", angle)
    threshold_f = _check_finite_float("threshold", threshold, minimum=0.0)
    step_size_f = _check_finite_float("step_size", step_size, minimum=0.0)
    if isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps < 1:
        raise ValueError(f"max_steps must be a positive int, got {max_steps!r}")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError(f"seed must be an int, got {seed!r}")
    if density_f <= 0.0 or spacing_f <= 0.0 or step_size_f <= 0.0:
        return []

    width, height = _canvas_size(grid)
    if width < 1 or height < 1 or grid.rows < 1 or grid.cols < 1:
        return []

    luma = np.asarray(grid.luma, dtype=np.float32).reshape(grid.rows, grid.cols)
    ink = _ink_field(grid)
    ux, uy = _sobel_tangent_field(luma, grid.cell_w, grid.cell_h, angle_f)

    min_spacing = max(1.0, spacing_f / max(0.25, density_f))
    seed_pitch = _bounded_grid_pitch(width, height, max(1.0, min_spacing * 0.75), MAX_FLOW_SEEDS)
    bucket_size = _bounded_grid_pitch(width, height, min_spacing, MAX_OCC_BUCKETS)

    rng = np.random.default_rng(int(seed))
    nx_seeds = max(1, int(math.ceil(width / seed_pitch)))
    ny_seeds = max(1, int(math.ceil(height / seed_pitch)))
    gx, gy = np.meshgrid(
        np.arange(nx_seeds, dtype=np.float64),
        np.arange(ny_seeds, dtype=np.float64),
        indexing="xy",
    )
    cand_x = (gx.ravel() + rng.uniform(0.1, 0.9, size=nx_seeds * ny_seeds)) * seed_pitch
    cand_y = (gy.ravel() + rng.uniform(0.1, 0.9, size=nx_seeds * ny_seeds)) * seed_pitch
    in_bounds = (cand_x < width) & (cand_y < height)
    cand_x = cand_x[in_bounds]
    cand_y = cand_y[in_bounds]

    c_cols = np.clip(np.floor(cand_x / grid.cell_w).astype(np.intp), 0, grid.cols - 1)
    c_rows = np.clip(np.floor(cand_y / grid.cell_h).astype(np.intp), 0, grid.rows - 1)
    cand_ink = ink[c_rows, c_cols]
    keep = cand_ink >= threshold_f
    cand_x = cand_x[keep]
    cand_y = cand_y[keep]
    cand_ink = cand_ink[keep]
    if cand_x.size == 0:
        return []

    tie = rng.random(cand_x.size) * 1e-4
    order = np.argsort(-(cand_ink.astype(np.float64) + tie), kind="mergesort")
    if order.size > MAX_FLOW_SEEDS:
        order = order[:MAX_FLOW_SEEDS]
    seeds_x = np.ascontiguousarray(cand_x[order], dtype=np.float32)
    seeds_y = np.ascontiguousarray(cand_y[order], dtype=np.float32)

    rad = math.radians(angle_f)
    pts_buf, starts, lengths = _trace_streamlines_numba(
        seeds_x,
        seeds_y,
        ink,
        ux,
        uy,
        width,
        height,
        float(grid.cell_w),
        float(grid.cell_h),
        float(min_spacing),
        float(bucket_size),
        max(0.25, step_size_f),
        max(2, int(max_steps)),
        threshold_f,
        math.cos(rad),
        math.sin(rad),
        MAX_FLOW_POINTS,
    )

    paths: list[PlotPath] = []
    for i in range(starts.shape[0]):
        s = int(starts[i])
        n = int(lengths[i])
        paths.extend(_split_polyline_by_palette(pts_buf[s : s + n], grid))
    return paths


@njit(cache=True)
def _clip_line_to_rect(
    ox: float,
    oy: float,
    dx: float,
    dy: float,
    width: float,
    height: float,
) -> tuple[bool, float, float]:
    """Clip ray (ox, oy) + t * (dx, dy) against [0, width] x [0, height]."""
    t0 = -1e30
    t1 = 1e30
    eps = 1e-12

    if abs(dx) < eps:
        if ox < 0.0 or ox > width:
            return False, 0.0, 0.0
    else:
        tx0 = (0.0 - ox) / dx
        tx1 = (width - ox) / dx
        if tx0 > tx1:
            tx0, tx1 = tx1, tx0
        if tx0 > t0:
            t0 = tx0
        if tx1 < t1:
            t1 = tx1

    if abs(dy) < eps:
        if oy < 0.0 or oy > height:
            return False, 0.0, 0.0
    else:
        ty0 = (0.0 - oy) / dy
        ty1 = (height - oy) / dy
        if ty0 > ty1:
            ty0, ty1 = ty1, ty0
        if ty0 > t0:
            t0 = ty0
        if ty1 < t1:
            t1 = ty1

    if t1 <= t0:
        return False, 0.0, 0.0
    return True, t0, t1


@njit(cache=True)
def _hatch_layer_numba(
    ink: np.ndarray,
    index: np.ndarray,
    width: int,
    height: int,
    cell_w: int,
    cell_h: int,
    spacing: float,
    angle_rad: float,
    threshold: float,
) -> tuple[np.ndarray, np.ndarray]:
    """Trace one parallel hatch layer and return (segments (M, 2, 2), palette_indices (M,))."""
    rows, cols = ink.shape
    dx = math.cos(angle_rad)
    dy = math.sin(angle_rad)
    nx = -dy
    ny = dx

    w_f = float(width)
    h_f = float(height)
    p0 = 0.0
    p1 = w_f * nx
    p2 = h_f * ny
    p3 = w_f * nx + h_f * ny
    n_min = min(p0, p1, p2, p3)
    n_max = max(p0, p1, p2, p3)

    cap = 1024
    segs = np.empty((cap, 2, 2), dtype=np.float32)
    pidx_out = np.empty(cap, dtype=np.int32)
    count = 0

    sample_step = 0.75
    d = n_min + 0.5 * spacing
    line_idx = 0

    while d < n_max:
        ox = d * nx
        oy = d * ny
        ok, t0, t1 = _clip_line_to_rect(ox, oy, dx, dy, w_f, h_f)
        if ok and (t1 - t0) >= _MIN_SEGMENT_LEN:
            if line_idx % 2 == 0:
                t_start = t0
                t_end = t1
            else:
                t_start = t1
                t_end = t0

            n_steps = max(1, int(math.ceil(abs(t_end - t_start) / sample_step)))
            dt = (t_end - t_start) / float(n_steps)

            in_seg = False
            sx = 0.0
            sy = 0.0
            ex = 0.0
            ey = 0.0
            cur_pidx = 0

            for k in range(n_steps + 1):
                t = t_start + k * dt
                x = ox + t * dx
                y = oy + t * dy
                col = int(x / cell_w)
                if col < 0:
                    col = 0
                elif col >= cols:
                    col = cols - 1
                row = int(y / cell_h)
                if row < 0:
                    row = 0
                elif row >= rows:
                    row = rows - 1

                if float(ink[row, col]) >= threshold:
                    pidx = int(index[row, col])
                    if not in_seg:
                        in_seg = True
                        sx = x
                        sy = y
                        ex = x
                        ey = y
                        cur_pidx = pidx
                    elif pidx == cur_pidx:
                        ex = x
                        ey = y
                    else:
                        ex = x
                        ey = y
                        if math.hypot(ex - sx, ey - sy) >= _MIN_SEGMENT_LEN:
                            if count >= cap:
                                new_cap = cap * 2
                                new_segs = np.empty((new_cap, 2, 2), dtype=np.float32)
                                new_pidx = np.empty(new_cap, dtype=np.int32)
                                for m in range(count):
                                    new_segs[m] = segs[m]
                                    new_pidx[m] = pidx_out[m]
                                segs = new_segs
                                pidx_out = new_pidx
                                cap = new_cap
                            segs[count, 0, 0] = sx
                            segs[count, 0, 1] = sy
                            segs[count, 1, 0] = ex
                            segs[count, 1, 1] = ey
                            pidx_out[count] = cur_pidx
                            count += 1
                        sx = x
                        sy = y
                        cur_pidx = pidx
                else:
                    if in_seg:
                        if math.hypot(ex - sx, ey - sy) >= _MIN_SEGMENT_LEN:
                            if count >= cap:
                                new_cap = cap * 2
                                new_segs = np.empty((new_cap, 2, 2), dtype=np.float32)
                                new_pidx = np.empty(new_cap, dtype=np.int32)
                                for m in range(count):
                                    new_segs[m] = segs[m]
                                    new_pidx[m] = pidx_out[m]
                                segs = new_segs
                                pidx_out = new_pidx
                                cap = new_cap
                            segs[count, 0, 0] = sx
                            segs[count, 0, 1] = sy
                            segs[count, 1, 0] = ex
                            segs[count, 1, 1] = ey
                            pidx_out[count] = cur_pidx
                            count += 1
                        in_seg = False

            if in_seg and math.hypot(ex - sx, ey - sy) >= _MIN_SEGMENT_LEN:
                if count >= cap:
                    new_cap = cap * 2
                    new_segs = np.empty((new_cap, 2, 2), dtype=np.float32)
                    new_pidx = np.empty(new_cap, dtype=np.int32)
                    for m in range(count):
                        new_segs[m] = segs[m]
                        new_pidx[m] = pidx_out[m]
                    segs = new_segs
                    pidx_out = new_pidx
                    cap = new_cap
                segs[count, 0, 0] = sx
                segs[count, 0, 1] = sy
                segs[count, 1, 0] = ex
                segs[count, 1, 1] = ey
                pidx_out[count] = cur_pidx
                count += 1

        d += spacing
        line_idx += 1

    return segs[:count], pidx_out[:count]


def generate_hatching(
    grid: CellGrid,
    *,
    spacing: float = DEFAULT_SPACING,
    angle: float = DEFAULT_ANGLE,
    density: float = DEFAULT_DENSITY,
    thresholds: tuple[float, float, float] = HATCH_THRESHOLDS,
) -> list[PlotPath]:
    """Generate multi-layer cross-hatching (angle, angle+90, angle+45) cut to open segments."""
    spacing_f = _check_finite_float("spacing", spacing, minimum=0.0)
    angle_f = _check_finite_float("angle", angle)
    density_f = _check_finite_float("density", density, minimum=0.0)
    for t in thresholds:
        _check_finite_float("thresholds", t, minimum=0.0)

    if spacing_f <= 0.0 or density_f <= 0.0:
        return []

    width, height = _canvas_size(grid)
    if width < 1 or height < 1 or grid.rows < 1 or grid.cols < 1:
        return []

    ink = _ink_field(grid)
    index = np.ascontiguousarray(grid.index, dtype=np.int32).reshape(grid.rows, grid.cols)
    eff_spacing = max(1.0, spacing_f / max(0.25, density_f))

    layer_angles = (angle_f, angle_f + 90.0, angle_f + 45.0)
    paths: list[PlotPath] = []
    for layer_angle, thresh in zip(layer_angles, thresholds, strict=True):
        segs, pidxs = _hatch_layer_numba(
            ink,
            index,
            width,
            height,
            int(grid.cell_w),
            int(grid.cell_h),
            eff_spacing,
            math.radians(layer_angle),
            float(thresh),
        )
        for i in range(segs.shape[0]):
            paths.append(PlotPath(points=segs[i], palette_index=int(pidxs[i])))
    return paths


def generate_wavy_intaglio(
    grid: CellGrid,
    *,
    spacing: float = DEFAULT_SPACING,
    angle: float = DEFAULT_ANGLE,
    frequency: float = DEFAULT_FREQUENCY,
    amplitude: float = DEFAULT_AMPLITUDE,
    threshold: float = DEFAULT_WAVY_THRESHOLD,
) -> list[PlotPath]:
    """Generate parallel engraving lines whose sinusoidal wobble follows local ink density.

    Lines run at ``angle`` degrees and are sliced wherever the local ink density
    (``1 - luma``) falls below ``threshold`` or where the cell is transparent, so no pen
    stroke ever crosses a light area or a hole. The wave displacement along the line normal
    is ``amplitude * ink * sin(2 * pi * frequency * t)``.
    """
    spacing_f = _check_finite_float("spacing", spacing, minimum=0.0)
    angle_f = _check_finite_float("angle", angle)
    frequency_f = _check_finite_float("frequency", frequency, minimum=0.0)
    amplitude_f = _check_finite_float("amplitude", amplitude, minimum=0.0)
    threshold_f = _check_finite_float("threshold", threshold, minimum=0.0)
    if spacing_f <= 0.0 or frequency_f <= 0.0:
        return []
    spacing_f = max(1.0, spacing_f)

    width, height = _canvas_size(grid)
    if width < 1 or height < 1 or grid.rows < 1 or grid.cols < 1:
        return []

    ink = _ink_field(grid)
    rows, cols = int(grid.rows), int(grid.cols)
    alpha_plane = (
        np.asarray(grid.alpha, dtype=np.float32).reshape(rows, cols)
        if grid.alpha is not None else None
    )
    cell_w = float(grid.cell_w)
    cell_h = float(grid.cell_h)
    w_f = float(width)
    h_f = float(height)

    rad = math.radians(angle_f)
    dx = math.cos(rad)
    dy = math.sin(rad)
    nx = -dy
    ny = dx
    corners = ((0.0, 0.0), (w_f, 0.0), (0.0, h_f), (w_f, h_f))
    projections = [cx * nx + cy * ny for cx, cy in corners]
    n_min = min(projections)
    n_max = max(projections)

    paths: list[PlotPath] = []
    # At least 8 samples per wave period keeps peaks and troughs; the cap bounds memory.
    sample_step = min(0.75, 1.0 / max(1.0, 8.0 * frequency_f))
    d = n_min + 0.5 * spacing_f
    line_idx = 0
    total_points = 0

    while d < n_max:
        if total_points >= MAX_INTAGLIO_POINTS:
            break
        ox = d * nx
        oy = d * ny
        ok, t0, t1 = _clip_line_to_rect(ox, oy, dx, dy, w_f, h_f)
        if ok and (t1 - t0) >= _MIN_SEGMENT_LEN:
            if line_idx % 2 == 0:
                t_start, t_end = t0, t1
            else:
                t_start, t_end = t1, t0
            n_steps = max(1, int(math.ceil(abs(t_end - t_start) / sample_step)))
            n_steps = min(n_steps, MAX_INTAGLIO_POINTS)
            dt = (t_end - t_start) / float(n_steps)
            t = t_start + np.arange(n_steps + 1, dtype=np.float64) * dt
            bx = ox + t * dx
            by = oy + t * dy

            fx = np.clip(bx / cell_w - 0.5, 0.0, float(cols - 1))
            fy = np.clip(by / cell_h - 0.5, 0.0, float(rows - 1))
            x0 = np.floor(fx).astype(np.intp)
            y0 = np.floor(fy).astype(np.intp)
            x1 = np.minimum(x0 + 1, cols - 1)
            y1 = np.minimum(y0 + 1, rows - 1)
            tx = fx - x0
            ty = fy - y0
            v00 = ink[y0, x0].astype(np.float64)
            v10 = ink[y0, x1].astype(np.float64)
            v01 = ink[y1, x0].astype(np.float64)
            v11 = ink[y1, x1].astype(np.float64)
            top = v00 + (v10 - v00) * tx
            bottom = v01 + (v11 - v01) * tx
            base_ink = top + (bottom - top) * ty

            wave = np.sin(2.0 * math.pi * frequency_f * (t - t0))
            disp = amplitude_f * base_ink * wave
            px = bx + nx * disp
            py = by + ny * disp
            inside = (px >= 0.0) & (px < w_f) & (py >= 0.0) & (py < h_f)
            col = np.clip(np.floor(px / cell_w).astype(np.intp), 0, cols - 1)
            row = np.clip(np.floor(py / cell_h).astype(np.intp), 0, rows - 1)
            valid = (base_ink >= threshold_f) & inside & (ink[row, col] >= threshold_f)
            if alpha_plane is not None:
                valid &= alpha_plane[row, col] > _ALPHA_EPS
            if bool(valid.any()):
                padded = np.concatenate(([False], valid, [False]))
                changes = np.flatnonzero(padded[1:] != padded[:-1])
                for start, stop in zip(changes[0::2], changes[1::2], strict=True):
                    n_run = int(stop - start)
                    if n_run < 2:
                        continue
                    remaining = MAX_INTAGLIO_POINTS - total_points
                    if remaining < 2:
                        break
                    if n_run > remaining:
                        n_run = int(remaining)
                        stop = start + n_run
                    pts = np.column_stack((px[start:stop], py[start:stop])).astype(np.float32)
                    length = float(np.sum(np.hypot(np.diff(pts[:, 0]), np.diff(pts[:, 1]))))
                    if length < _MIN_SEGMENT_LEN:
                        continue
                    total_points += n_run
                    paths.extend(_split_polyline_by_palette(pts, grid))
                    if total_points >= MAX_INTAGLIO_POINTS:
                        break
        d += spacing_f
        line_idx += 1

    return paths


def _contour_edge_point(
    edge_name: str,
    tl: float,
    tr: float,
    br: float,
    bl: float,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    threshold: float,
) -> tuple[float, float]:
    """Return the threshold crossing on one edge of a marching-squares cell."""
    if edge_name == "T":
        va, vb, xa, ya, xb, yb = tl, tr, x0, y0, x1, y0
    elif edge_name == "R":
        va, vb, xa, ya, xb, yb = tr, br, x1, y0, x1, y1
    elif edge_name == "B":
        va, vb, xa, ya, xb, yb = bl, br, x0, y1, x1, y1
    else:  # "L"
        va, vb, xa, ya, xb, yb = tl, bl, x0, y0, x0, y1
    denom = vb - va
    frac = 0.5 if abs(denom) < 1e-12 else (threshold - va) / denom
    frac = min(1.0, max(0.0, frac))
    return (xa + (xb - xa) * frac, ya + (yb - ya) * frac)


def _chain_contour_segments(
    segments: list[tuple[tuple[float, float], tuple[float, float]]],
) -> list[list[tuple[float, float]]]:
    """Link marching-squares segments into clean open or closed polylines."""
    if not segments:
        return []

    def key_of(point: tuple[float, float]) -> tuple[int, int]:
        return (int(round(point[0] * 1000.0)), int(round(point[1] * 1000.0)))

    adjacency: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for seg_id, (a, b) in enumerate(segments):
        adjacency.setdefault(key_of(a), []).append((seg_id, 0))
        adjacency.setdefault(key_of(b), []).append((seg_id, 1))

    used = [False] * len(segments)

    def _take_next(key: tuple[int, int]) -> tuple[float, float] | None:
        for seg_id, endpoint in adjacency.get(key, ()):
            if used[seg_id]:
                continue
            used[seg_id] = True
            a, b = segments[seg_id]
            return b if endpoint == 0 else a
        return None

    chains: list[list[tuple[float, float]]] = []
    for seg_id in range(len(segments)):
        if used[seg_id]:
            continue
        used[seg_id] = True
        a, b = segments[seg_id]
        chain: deque[tuple[float, float]] = deque((a, b))
        closed = key_of(a) == key_of(b)
        budget = len(segments) + 2
        while not closed and budget > 0:
            budget -= 1
            nxt = _take_next(key_of(chain[-1]))
            if nxt is None:
                break
            chain.append(nxt)
            closed = key_of(nxt) == key_of(chain[0])
        while not closed and budget > 0:
            budget -= 1
            prev = _take_next(key_of(chain[0]))
            if prev is None:
                break
            chain.appendleft(prev)
            closed = key_of(prev) == key_of(chain[-1])
        if closed and len(chain) >= 2:
            chain[-1] = chain[0]
        cleaned: list[tuple[float, float]] = []
        for point in chain:
            if not cleaned or (
                abs(point[0] - cleaned[-1][0]) > 1e-6
                or abs(point[1] - cleaned[-1][1]) > 1e-6
            ):
                cleaned.append(point)
        if len(cleaned) >= 2:
            chains.append(cleaned)
    return chains


def generate_contour_lines(
    grid: CellGrid,
    *,
    levels: int = DEFAULT_CONTOUR_LEVELS,
    smooth: int = DEFAULT_CONTOUR_SMOOTH,
) -> list[PlotPath]:
    """Extract topographic isolines of the luminance field with Marching Squares.

    Each contour is chained into clean open or closed polylines and painted with the most
    frequent palette index it traverses. Transparent cells from ``grid.alpha`` are excluded
    from every square, so contours never cross an alpha hole.
    """
    if (
        isinstance(levels, bool)
        or not isinstance(levels, numbers.Integral)
        or not 1 <= int(levels) <= 64
    ):
        raise ValueError(f"levels must be an int in [1, 64], got {levels!r}")
    levels_i = int(levels)
    if isinstance(smooth, bool) or not isinstance(smooth, int) or smooth < 0:
        raise ValueError(f"smooth must be a non-negative int, got {smooth!r}")

    width, height = _canvas_size(grid)
    rows, cols = int(grid.rows), int(grid.cols)
    if width < 1 or height < 1 or rows < 2 or cols < 2:
        return []

    luma = np.asarray(grid.luma, dtype=np.float32).reshape(rows, cols)
    field = _smooth_luma(luma, passes=smooth) if smooth > 0 else np.ascontiguousarray(luma)
    alpha_plane = (
        np.asarray(grid.alpha, dtype=np.float32).reshape(rows, cols)
        if grid.alpha is not None else None
    )
    index_plane = np.ascontiguousarray(grid.index, dtype=np.int32).reshape(rows, cols)

    if alpha_plane is not None:
        opaque = alpha_plane > np.float32(_ALPHA_EPS)
        values = field[opaque]
    else:
        opaque = None
        values = field.ravel()
    if values.size == 0:
        return []
    v_min = float(values.min())
    v_max = float(values.max())
    if v_max - v_min <= 1e-6:
        return []

    if opaque is not None:
        squares_ok = opaque[:-1, :-1] & opaque[:-1, 1:] & opaque[1:, :-1] & opaque[1:, 1:]
    else:
        squares_ok = np.ones((rows - 1, cols - 1), dtype=bool)

    cell_w = float(grid.cell_w)
    cell_h = float(grid.cell_h)
    thresholds = [v_min + (v_max - v_min) * (k + 1) / float(levels_i + 1)
                  for k in range(levels_i)]

    tl_plane = field[:-1, :-1]
    tr_plane = field[:-1, 1:]
    br_plane = field[1:, 1:]
    bl_plane = field[1:, :-1]
    paths: list[PlotPath] = []
    for threshold in thresholds:
        cases = (
            (tl_plane >= threshold).astype(np.uint8)
            | ((tr_plane >= threshold).astype(np.uint8) << 1)
            | ((br_plane >= threshold).astype(np.uint8) << 2)
            | ((bl_plane >= threshold).astype(np.uint8) << 3)
        )
        if opaque is not None:
            cases = np.where(squares_ok, cases, np.uint8(0))
        active = (cases > 0) & (cases < 15)
        active_rows, active_cols = np.nonzero(active)
        segments: list[tuple[tuple[float, float], tuple[float, float]]] = []
        for r, c in zip(active_rows.tolist(), active_cols.tolist(), strict=True):
            tl = float(field[r, c])
            tr = float(field[r, c + 1])
            br = float(field[r + 1, c + 1])
            bl = float(field[r + 1, c])
            case = int(cases[r, c])
            x0 = (c + 0.5) * cell_w
            x1 = x0 + cell_w
            y0 = (r + 0.5) * cell_h
            y1 = y0 + cell_h

            center = 0.25 * (tl + tr + br + bl)
            if case == 1:
                pairs = (("L", "T"),)
            elif case == 2:
                pairs = (("T", "R"),)
            elif case == 3:
                pairs = (("L", "R"),)
            elif case == 4:
                pairs = (("R", "B"),)
            elif case == 5:
                pairs = (("T", "R"), ("B", "L")) if center >= threshold else (
                    ("L", "T"), ("R", "B"))
            elif case == 6:
                pairs = (("T", "B"),)
            elif case == 7:
                pairs = (("L", "B"),)
            elif case == 8:
                pairs = (("B", "L"),)
            elif case == 9:
                pairs = (("T", "B"),)
            elif case == 10:
                pairs = (("L", "T"), ("R", "B")) if center >= threshold else (
                    ("T", "R"), ("B", "L"))
            elif case == 11:
                pairs = (("R", "B"),)
            elif case == 12:
                pairs = (("L", "R"),)
            elif case == 13:
                pairs = (("T", "R"),)
            else:  # case == 14
                pairs = (("L", "T"),)
            for first, second in pairs:
                pa = _contour_edge_point(
                    first, tl, tr, br, bl, x0, y0, x1, y1, threshold
                )
                pb = _contour_edge_point(
                    second, tl, tr, br, bl, x0, y0, x1, y1, threshold
                )
                if abs(pa[0] - pb[0]) > 1e-9 or abs(pa[1] - pb[1]) > 1e-9:
                    segments.append((pa, pb))

        for chain in _chain_contour_segments(segments):
            pts = np.asarray(chain, dtype=np.float32)
            point_cols = np.clip(
                np.floor(pts[:, 0] / cell_w).astype(np.intp), 0, cols - 1
            )
            point_rows = np.clip(
                np.floor(pts[:, 1] / cell_h).astype(np.intp), 0, rows - 1
            )
            cell_indices = index_plane[point_rows, point_cols]
            if cell_indices.size == 0:
                continue
            counts = np.bincount(cell_indices)
            palette_index = int(np.argmax(counts))
            paths.append(PlotPath(points=pts, palette_index=palette_index))
    return paths


def generate_paths(
    grid: CellGrid,
    *,
    mode: str = DEFAULT_MODE,
    density: float = DEFAULT_DENSITY,
    iterations: int = DEFAULT_ITERATIONS,
    spacing: float = DEFAULT_SPACING,
    angle: float = DEFAULT_ANGLE,
    tsp: bool = False,
    seed: int = DEFAULT_SEED,
    frequency: float = DEFAULT_FREQUENCY,
    amplitude: float = DEFAULT_AMPLITUDE,
    threshold: float = DEFAULT_WAVY_THRESHOLD,
    levels: int = DEFAULT_CONTOUR_LEVELS,
    smooth: int = DEFAULT_CONTOUR_SMOOTH,
) -> list[PlotPath]:
    """Dispatch path generation for one of the five plotter modes."""
    if mode == "stipple":
        return generate_stipple(
            grid, density=density, iterations=iterations, seed=seed, tsp=tsp
        )
    if mode == "flow_field":
        return generate_flow_field(
            grid, density=density, spacing=spacing, angle=angle, seed=seed
        )
    if mode == "hatching":
        return generate_hatching(grid, spacing=spacing, angle=angle, density=density)
    if mode == "wavy_intaglio":
        return generate_wavy_intaglio(
            grid,
            spacing=spacing,
            angle=angle,
            frequency=frequency,
            amplitude=amplitude,
            threshold=threshold,
        )
    if mode == "contour_lines":
        return generate_contour_lines(grid, levels=levels, smooth=smooth)
    raise ValueError(f"plotter mode must be one of {MODES}, got {mode!r}")


@njit(cache=True)
def _rdp_simplify_numba(pts: np.ndarray, tol: float) -> np.ndarray:
    """Iterative Ramer-Douglas-Peucker polyline simplification."""
    n = pts.shape[0]
    if n <= 2 or tol <= 0.0:
        return pts.copy()

    keep = np.zeros(n, dtype=np.uint8)
    keep[0] = 1
    keep[n - 1] = 1
    tol_sq = tol * tol

    stack_lo = np.empty(n, dtype=np.int32)
    stack_hi = np.empty(n, dtype=np.int32)
    stack_lo[0] = 0
    stack_hi[0] = n - 1
    sp = 1

    while sp > 0:
        sp -= 1
        lo = stack_lo[sp]
        hi = stack_hi[sp]
        if hi - lo <= 1:
            continue

        ax = float(pts[lo, 0])
        ay = float(pts[lo, 1])
        bx = float(pts[hi, 0])
        by = float(pts[hi, 1])
        vx = bx - ax
        vy = by - ay
        len2 = vx * vx + vy * vy

        best_idx = -1
        best_d2 = -1.0
        for i in range(lo + 1, hi):
            px = float(pts[i, 0])
            py = float(pts[i, 1])
            if len2 <= 1e-12:
                dx = px - ax
                dy = py - ay
                d2 = dx * dx + dy * dy
            else:
                t = ((px - ax) * vx + (py - ay) * vy) / len2
                if t < 0.0:
                    t = 0.0
                elif t > 1.0:
                    t = 1.0
                dx = px - (ax + t * vx)
                dy = py - (ay + t * vy)
                d2 = dx * dx + dy * dy
            if d2 > best_d2:
                best_d2 = d2
                best_idx = i

        if best_idx != -1 and best_d2 > tol_sq:
            keep[best_idx] = 1
            stack_lo[sp] = lo
            stack_hi[sp] = best_idx
            sp += 1
            stack_lo[sp] = best_idx
            stack_hi[sp] = hi
            sp += 1

    out_count = 0
    for i in range(n):
        if keep[i] != 0:
            out_count += 1
    out = np.empty((out_count, 2), dtype=np.float32)
    idx = 0
    for i in range(n):
        if keep[i] != 0:
            out[idx, 0] = pts[i, 0]
            out[idx, 1] = pts[i, 1]
            idx += 1
    return out


def rdp_simplify(points: np.ndarray, tol: float) -> np.ndarray:
    """Simplify a (N, 2) polyline with Ramer-Douglas-Peucker tolerance ``tol``."""
    tol_f = _check_finite_float("tol", tol, minimum=0.0)
    pts = np.array(points, dtype=np.float32, copy=True, order="C")
    if pts.ndim != 2 or pts.shape[1] != 2 or pts.shape[0] < 1:
        raise ValueError(f"points must have shape (N, 2) with N >= 1, got {pts.shape}")
    if not bool(np.all(np.isfinite(pts))):
        raise ValueError("points must contain only finite coordinates")
    return _rdp_simplify_numba(pts, tol_f)


@njit(cache=True)
def _nearest_order_numba(
    starts: np.ndarray,
    ends: np.ndarray,
    start_x: float,
    start_y: float,
) -> tuple[np.ndarray, np.ndarray, float, float]:
    """Greedy nearest-neighbour ordering testing both orientations of every path."""
    n = starts.shape[0]
    visited = np.zeros(n, dtype=np.uint8)
    order = np.empty(n, dtype=np.int32)
    flip = np.zeros(n, dtype=np.uint8)
    cur_x = start_x
    cur_y = start_y

    for step in range(n):
        best_j = -1
        best_d2 = 0.0
        best_flip = 0
        for j in range(n):
            if visited[j] != 0:
                continue
            dx0 = float(starts[j, 0]) - cur_x
            dy0 = float(starts[j, 1]) - cur_y
            d0 = dx0 * dx0 + dy0 * dy0
            if best_j == -1 or d0 < best_d2:
                best_d2 = d0
                best_j = j
                best_flip = 0
            dx1 = float(ends[j, 0]) - cur_x
            dy1 = float(ends[j, 1]) - cur_y
            d1 = dx1 * dx1 + dy1 * dy1
            if d1 < best_d2:
                best_d2 = d1
                best_j = j
                best_flip = 1
        visited[best_j] = 1
        order[step] = best_j
        flip[step] = best_flip
        if best_flip == 0:
            cur_x = float(ends[best_j, 0])
            cur_y = float(ends[best_j, 1])
        else:
            cur_x = float(starts[best_j, 0])
            cur_y = float(starts[best_j, 1])

    return order, flip, cur_x, cur_y


def _boustrophedon_order(
    starts: np.ndarray,
    ends: np.ndarray,
    pen_x: float,
    pen_y: float,
) -> tuple[np.ndarray, np.ndarray, float, float]:
    """O(n log n) boustrophedon band sort + local orientation flip for large path sets."""
    n = starts.shape[0]
    mids = 0.5 * (starts.astype(np.float64) + ends.astype(np.float64))
    mx = mids[:, 0]
    my = mids[:, 1]
    y_min = float(my.min())
    y_max = float(my.max())
    n_bands = max(1, int(math.sqrt(float(n))))
    band_h = max(1.0, (y_max - y_min) / float(n_bands))
    bands = np.floor((my - y_min) / band_h).astype(np.int64)
    directed_x = np.where((bands & 1) == 0, mx, -mx)
    order = np.lexsort((directed_x, bands)).astype(np.int32)

    flip = np.zeros(n, dtype=np.uint8)
    cur_x = float(pen_x)
    cur_y = float(pen_y)
    for pos in range(n):
        j = int(order[pos])
        sx = float(starts[j, 0])
        sy = float(starts[j, 1])
        ex = float(ends[j, 0])
        ey = float(ends[j, 1])
        d0 = (sx - cur_x) ** 2 + (sy - cur_y) ** 2
        d1 = (ex - cur_x) ** 2 + (ey - cur_y) ** 2
        if d1 < d0:
            flip[pos] = 1
            cur_x, cur_y = sx, sy
        else:
            cur_x, cur_y = ex, ey
    return order, flip, cur_x, cur_y


def travel_distance(paths: Sequence[PlotPath]) -> float:
    """Return total pen-up Euclidean travel distance between consecutive paths."""
    if len(paths) < 2:
        return 0.0
    total = 0.0
    for i in range(len(paths) - 1):
        end_pt = paths[i].points[-1]
        start_pt = paths[i + 1].points[0]
        total += math.hypot(
            float(start_pt[0] - end_pt[0]),
            float(start_pt[1] - end_pt[1]),
        )
    return total


def _merge_consecutive(paths: list[PlotPath], merge_tol: float) -> list[PlotPath]:
    """Merge consecutive same-colour polylines whose endpoints are within ``merge_tol``."""
    if len(paths) < 2 or merge_tol <= 0.0:
        return paths
    merged: list[PlotPath] = [paths[0]]
    tol = float(merge_tol)
    for curr in paths[1:]:
        prev = merged[-1]
        if (
            prev.palette_index != curr.palette_index
            or prev.points.shape[0] < 2
            or curr.points.shape[0] < 2
        ):
            merged.append(curr)
            continue

        a = prev.points
        b = curr.points
        d_ee = math.hypot(float(a[-1, 0] - b[0, 0]), float(a[-1, 1] - b[0, 1]))
        d_er = math.hypot(float(a[-1, 0] - b[-1, 0]), float(a[-1, 1] - b[-1, 1]))
        d_se = math.hypot(float(a[0, 0] - b[-1, 0]), float(a[0, 1] - b[-1, 1]))
        d_sr = math.hypot(float(a[0, 0] - b[0, 0]), float(a[0, 1] - b[0, 1]))

        best = min(d_ee, d_er, d_se, d_sr)
        if best > tol:
            merged.append(curr)
            continue

        if best == d_ee:
            tail = b[1:] if d_ee < 1e-4 else b
            joined = np.concatenate([a, tail], axis=0)
        elif best == d_er:
            rev = b[::-1]
            tail = rev[1:] if d_er < 1e-4 else rev
            joined = np.concatenate([a, tail], axis=0)
        elif best == d_se:
            head = b[:-1] if d_se < 1e-4 else b
            joined = np.concatenate([head, a], axis=0)
        else:
            rev = b[::-1]
            head = rev[:-1] if d_sr < 1e-4 else rev
            joined = np.concatenate([head, a], axis=0)
        merged[-1] = PlotPath(points=joined, palette_index=prev.palette_index)
    return merged


def optimize_paths(
    paths: Sequence[PlotPath],
    *,
    simplify_tol: float = 0.5,
    merge_tol: float = 1.5,
    sort_nearest: bool = True,
) -> list[PlotPath]:
    """Optimise plotter paths: RDP simplify, nearest-neighbour/boustrophedon sort, merge."""
    simp_tol = _check_finite_float("simplify_tol", simplify_tol, minimum=0.0)
    mrg_tol = _check_finite_float("merge_tol", merge_tol, minimum=0.0)
    if not isinstance(sort_nearest, bool):
        raise ValueError(f"sort_nearest must be a bool, got {sort_nearest!r}")
    if not paths:
        return []

    work: list[PlotPath] = []
    if simp_tol > 0.0:
        for p in paths:
            if p.points.shape[0] >= 3:
                pts = rdp_simplify(p.points, simp_tol)
                work.append(PlotPath(points=pts, palette_index=p.palette_index, radius=p.radius))
            else:
                work.append(p)
    else:
        work = list(paths)

    if sort_nearest and len(work) > 1:
        by_colour: dict[int, list[PlotPath]] = {}
        for p in work:
            by_colour.setdefault(p.palette_index, []).append(p)

        ordered: list[PlotPath] = []
        pen_x, pen_y = 0.0, 0.0
        for pidx in sorted(by_colour):
            group = by_colour[pidx]
            if len(group) == 1:
                ordered.append(group[0])
                pen_x = float(group[0].points[-1, 0])
                pen_y = float(group[0].points[-1, 1])
                continue
            starts = np.ascontiguousarray(
                np.array([p.points[0] for p in group], dtype=np.float32)
            )
            ends = np.ascontiguousarray(
                np.array([p.points[-1] for p in group], dtype=np.float32)
            )
            if len(group) <= MAX_QUADRATIC_PATHS:
                order, flip, pen_x, pen_y = _nearest_order_numba(starts, ends, pen_x, pen_y)
            else:
                order, flip, pen_x, pen_y = _boustrophedon_order(starts, ends, pen_x, pen_y)
            for idx_pos in range(order.shape[0]):
                item = group[int(order[idx_pos])]
                if flip[idx_pos] != 0 and item.points.shape[0] >= 2:
                    item = PlotPath(
                        points=item.points[::-1],
                        palette_index=item.palette_index,
                        radius=item.radius,
                    )
                ordered.append(item)
        work = ordered

    if mrg_tol > 0.0:
        work = _merge_consecutive(work, mrg_tol)

    return work


__all__ = [
    "DEFAULT_AMPLITUDE",
    "DEFAULT_ANGLE",
    "DEFAULT_CONTOUR_LEVELS",
    "DEFAULT_CONTOUR_SMOOTH",
    "DEFAULT_DENSITY",
    "DEFAULT_FREQUENCY",
    "DEFAULT_ITERATIONS",
    "DEFAULT_MAX_STEPS",
    "DEFAULT_MODE",
    "DEFAULT_SEED",
    "DEFAULT_SPACING",
    "DEFAULT_STEP_SIZE",
    "DEFAULT_THRESHOLD",
    "DEFAULT_WAVY_THRESHOLD",
    "HATCH_THRESHOLDS",
    "MAX_FLOW_POINTS",
    "MAX_FLOW_SEEDS",
    "MAX_OCC_BUCKETS",
    "MAX_QUADRATIC_PATHS",
    "MODES",
    "PlotPath",
    "generate_contour_lines",
    "generate_flow_field",
    "generate_hatching",
    "generate_paths",
    "generate_stipple",
    "generate_wavy_intaglio",
    "lloyd_relax",
    "optimize_paths",
    "rdp_simplify",
    "travel_distance",
]
