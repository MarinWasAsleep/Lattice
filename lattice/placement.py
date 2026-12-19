"""Pure placement geometry: where a pattern instance goes, never how it is drawn (§A.1–A.5).

This is the module decision D4 of ``docs/grill/2026-12-01-lattice-mecaniques.md`` gives the
corpus geometries: :func:`brick`, :func:`weave`, :func:`spiral`, :func:`phyllotaxis` and
:func:`along_path`, each returning one :class:`Placement` of positions, rotations, scales and
grid indices. It serves the ``placed`` renderer and its SVG export, so it must stay free of Qt,
PIL, the registry, the pipeline and the renderers: a background worker and a headless script
both call it. The arithmetic is the one transcribed from ``MECANIQUES.md``; where a transcribed
line contradicts the document's own printed measurements, the measurement wins and a comment
says which numbers forced the reading.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

__all__ = [
    "Placement",
    "along_path",
    "brick",
    "instance_seed",
    "phyllotaxis",
    "spiral",
    "weave",
]

GOLDEN_ANGLE = 137.507764
"""Fibonacci angle in degrees, as printed by ``MECANIQUES.md`` §A.6 (137,507764…°)."""

DECO_SEED_MODULUS = 0x7FFFFFFF
"""Modulus of the Deco per-instance colour seed (§A.1)."""

_GRID_NONE = -1


@dataclass(frozen=True, eq=False)
class Placement:
    """One entry per instance: image-frame position, rotation, scale and grid index.

    ``eq`` is off because equality over numpy arrays is not a boolean; compare the arrays
    field by field instead (``np.array_equal``), which is also how determinism is tested.
    """

    x: np.ndarray  # float64, pixel abscissa in the image frame
    y: np.ndarray  # float64, pixel ordinate in the image frame
    angle: np.ndarray  # float64, rotation in degrees
    scale: np.ndarray  # float64, >= 0
    row: np.ndarray  # int32, grid row, -1 when the geometry has no grid
    col: np.ndarray  # int32, grid column, -1 when the geometry has no grid

    def __post_init__(self) -> None:
        """Coerce every field to its documented dtype and reject inconsistent lengths."""
        for name in ("x", "y", "angle", "scale"):
            value = np.ascontiguousarray(getattr(self, name), dtype=np.float64).reshape(-1)
            object.__setattr__(self, name, value)
        for name in ("row", "col"):
            value = np.ascontiguousarray(getattr(self, name), dtype=np.int32).reshape(-1)
            object.__setattr__(self, name, value)
        fields = (self.x, self.y, self.angle, self.scale, self.row, self.col)
        sizes = {field.size for field in fields}
        if len(sizes) != 1:
            raise ValueError(f"placement fields disagree on length: {sorted(sizes)}")
        if np.any(self.scale < 0.0):
            raise ValueError("instance scale must be >= 0")

    def __len__(self) -> int:
        """Return the number of instances."""
        return int(self.x.size)


def instance_seed(row: int, col: int) -> int:
    """Return the Deco per-instance seed ``(row*214013 + col*2531011) mod 0x7fffffff``.

    This is the colour-seed formula of the Deco generators (§A.1), not a Lattice invention:
    a ruby port of the same idea reuses it verbatim, so it belongs here rather than in a
    renderer. The same cell keeps the same colour from one render to the next, and two
    neighbouring cells still differ.
    """
    return int((int(row) * 214013 + int(col) * 2531011) % DECO_SEED_MODULUS)


def brick(
    width: float,
    height: float,
    count_x: int,
    count_y: int,
    offset_percent: float,
    spacing: float = 0.0,
) -> Placement:
    """Place a rectangular grid whose rows slide by ``offset_percent`` of the pattern width.

    ``MECANIQUES.md`` §A.1: ``shift_px(row) = ((offset/100*row) mod 1 - 1) * patternWidth``,
    ``x = col*patternWidth + shift_px(row)``, ``y = row*patternHeight``. ``spacing`` is the
    document's optional gap; at 0 the positions are the documented ones.

    The document's ``- 1`` puts the first row one full width to the left, so ``offset = 50``
    alternates -40 px and -20 px on a 40 px pattern instead of 0 and -20: the half-brick
    overlap is exact because the offset is applied to the whole grid, not to alternate rows.
    """
    rows, cols = np.meshgrid(
        np.arange(count_y, dtype=np.int32),
        np.arange(count_x, dtype=np.int32),
        indexing="ij",
    )
    rows = rows.reshape(-1)
    cols = cols.reshape(-1)
    shift = (np.mod(offset_percent / 100.0 * rows, 1.0) - 1.0) * width
    x = cols * (width + spacing) + shift
    y = rows * (height + spacing)
    zeros = np.zeros(rows.size, dtype=np.float64)
    return Placement(
        x=x,
        y=y,
        angle=zeros,
        scale=np.ones(rows.size, dtype=np.float64),
        row=rows,
        col=cols,
    )


def weave(width: float, height: float, count_x: int, count_y: int, seed: int) -> Placement:
    """Place a square lattice whose pieces are turned by multiples of 90°, in both directions.

    ``MECANIQUES.md`` §A.2: ``angle = 90*(col + row + 2*floor(rand()*2))``, with
    ``mult = +1`` on even columns and ``-1`` on odd ones and
    ``translate_x = -mult*(row mod 2)*(height - width)/2 - 2*sizeStep``, where
    ``sizeStep = (width + height)/2``. The pieces therefore never touch at a right angle: they
    cross, which is the weave. Every random draw comes from ``default_rng(seed)``, so two calls
    with the same seed return identical arrays.
    """
    rng = np.random.default_rng(seed)
    rows, cols = np.meshgrid(
        np.arange(count_y, dtype=np.int32),
        np.arange(count_x, dtype=np.int32),
        indexing="ij",
    )
    rows = rows.reshape(-1)
    cols = cols.reshape(-1)
    size_step = (width + height) / 2.0
    quarter_turns = np.floor(rng.random(rows.size) * 2.0)
    angle = 90.0 * (cols + rows + 2.0 * quarter_turns)
    mult = np.where(np.mod(cols, 2) == 0, 1.0, -1.0)
    translate_x = -mult * np.mod(rows, 2) * (height - width) / 2.0 - 2.0 * size_step
    return Placement(
        x=cols * size_step + translate_x,
        y=rows * size_step,
        angle=angle,
        scale=np.ones(rows.size, dtype=np.float64),
        row=rows,
        col=cols,
    )


def spiral(
    width: float,
    height: float,
    ring_offset: float,
    pattern_offset: float,
    spacing: float,
    bounds: tuple[float, float, float, float],
    angle_start: float = -90.0,
) -> Placement:
    """Place an Archimedean spiral of instances, dense at the centre and open at the rim.

    ``MECANIQUES.md`` §A.3: ``radius(t) = height/2 + ((height - 1 + ring_offset)/360)*t``, one
    turn adds exactly one pattern height, and the angular step divides the current
    circumference by the pattern width, so the arc covered by one step tends towards the
    pattern width as the radius grows. The loop stops once the radius reaches
    ``half-diagonal of bounds``; the rotation ``-t + 2*floor(0.5 + t/2)`` is rounded to an even
    degree so a cache can reuse the render of a neighbouring angle. ``bounds`` is
    ``(x_min, y_min, x_max, y_max)`` and gives both the centre and the stopping radius.

    Two readings of the document's angular step were measured against its own printed numbers
    (§A.3, the three mean gaps of consecutive instances) before choosing this one:

    * ``360 / (6.28 * (radius - height/2) / (width + pattern_offset))`` — the transcribed line.
      With width = height = 40, spacing 0 and a 500 px half-diagonal it yields 452 instances and
      mean gaps of 64.4 / 47.0 / 43.3 px, i.e. it *loosens* towards the centre; the document
      prints 529 instances and 30.9 / 36.6 / 39.0 px, tightening at the centre.
    * ``360 / (6.28 * (radius + height/2) / (width + pattern_offset))`` — used here. It
      reproduces the document's 529 instances and its three mean gaps (30.8 / 36.6 / 39.0 px)
      together with the gaps' printed ranges, so the transcribed minus sign is a slip of the
      extraction, not the behaviour of the corpus script.

    ``6.28`` is printed for ``2*pi``; the rounded value costs one instance (528 instead of the
    documented 529), so the exact constant is used. ``spacing`` is part of the parameter set
    §A.3 lists but does not enter the documented arithmetic: it is accepted so the ``placed``
    renderer can hand every geometry the same record, and it is not consumed here.
    """
    b = (height - 1.0 + ring_offset) / 360.0
    if b == 0.0:
        raise ValueError("spiral needs height - 1 + ring_offset != 0 to wind at all")
    x_min, y_min, x_max, y_max = bounds
    center_x = (x_min + x_max) / 2.0
    center_y = (y_min + y_max) / 2.0
    stop_radius = math.hypot(x_max - x_min, y_max - y_min) / 2.0

    turns: list[float] = []
    radii: list[float] = []
    t = float(angle_start)
    while True:
        radius = height / 2.0 + b * t
        # The winding passes through the centre: a far-back start angle or an inward ring
        # offset makes the radius negative, which is the same spiral seen from the other side.
        # The step uses |radius| so it stays finite at the crossing, and the loop stops on the
        # distance from the centre, which leaves the documented configuration untouched.
        if abs(radius) >= stop_radius:
            break
        turns.append(t)
        radii.append(radius)
        t += 360.0 / (2.0 * math.pi * (abs(radius) + height / 2.0) / (width + pattern_offset))
    if not radii:
        return _empty_placement()

    angles = np.asarray(turns, dtype=np.float64)
    radius_array = np.asarray(radii, dtype=np.float64)
    theta = np.radians(angles)
    rotation = -angles + 2.0 * np.floor(0.5 + angles / 2.0)
    return Placement(
        x=center_x + radius_array * np.cos(theta),
        y=center_y + radius_array * np.sin(theta),
        angle=rotation,
        scale=np.ones(radius_array.size, dtype=np.float64),
        row=np.full(radius_array.size, _GRID_NONE, dtype=np.int32),
        col=np.full(radius_array.size, _GRID_NONE, dtype=np.int32),
    )


def phyllotaxis(
    count: int,
    r0: float,
    golden_angle: float = GOLDEN_ANGLE,
    center: tuple[float, float] = (0.0, 0.0),
) -> Placement:
    """Place ``count`` instances on the sunflower pattern ``theta_k = k*golden_angle``.

    ``MECANIQUES.md`` §A.6: ``theta_k = k*137.507764°`` and ``r_k = r0*1.01**(-k)``, so each
    instance sits a factor 1.01 closer than the previous one, which is what makes the packing
    look even. ``center`` is the origin of the pattern in the image frame; the corpus formula
    only fixes the positions, so the instances stay upright.
    """
    k = np.arange(int(count), dtype=np.float64)
    theta = np.radians(k * golden_angle)
    radius = r0 * 1.01 ** (-k)
    return Placement(
        x=center[0] + radius * np.cos(theta),
        y=center[1] + radius * np.sin(theta),
        angle=np.zeros(k.size, dtype=np.float64),
        scale=np.ones(k.size, dtype=np.float64),
        row=np.full(k.size, _GRID_NONE, dtype=np.int32),
        col=np.full(k.size, _GRID_NONE, dtype=np.int32),
    )


def along_path(
    points: np.ndarray,
    width: float,
    height: float,
    spacing: float,
    alternate: bool = False,
    angle_from_path: float = 0.0,
    scale_along: float = 1.0,
) -> Placement:
    """Place instances regularly along a polyline, rotated onto its normal.

    ``MECANIQUES.md`` §A.5: ``step = (height + spacing)`` clamped to 1 px, and
    ``rotation = 90 + degrees(atan2(n.y, n.x)) + dir*angle_from_path`` with
    ``dir = -1`` on even indices when ``alternate`` is set and ``+1`` otherwise. The normal is
    the tangent turned by -90°, so a rightward path leaves the pattern at rotation 0.

    Tangents are finite differences over the placed samples: central inside, one-sided at the
    first and the last sample (which take the direction of the first and of the last segment).
    A polyline of one point has no direction and leaves every instance upright.

    ``addSpaceToFit`` stretches the steps so the last instance lands on the end of the path.
    At ``scale_along = 1`` the step becomes ``length / floor(length/step)``; above 1 the steps
    follow the geometric series ``step*s**k``, with
    ``n = floor(log(length*(s-1)/step + 1)/log(s) - 1)`` and
    ``step = length / ((s**(n+1) - 1)/(s - 1))``, so the ``n+1`` increments sum to the length
    and the last of the ``n+1`` instances sits exactly on the end (the first one therefore
    starts one fitted step in). Any other ``scale_along`` keeps the constant step of §A.5.
    """
    path = np.asarray(points, dtype=np.float64).reshape(-1, 2)
    if path.shape[0] == 0:
        return _empty_placement()
    segments = np.diff(path, axis=0)
    lengths = np.hypot(segments[:, 0], segments[:, 1])
    total = float(lengths.sum())
    if total <= 0.0:
        return _empty_placement()

    step = max(1.0, height + spacing)
    if scale_along > 1.0:
        growth = math.log(total * (scale_along - 1.0) / step + 1.0) / math.log(scale_along) - 1.0
        count = max(int(math.floor(growth)), 1)
        series = (scale_along ** (count + 1) - 1.0) / (scale_along - 1.0)
        fitted = total / series
        positions = fitted * (scale_along ** (np.arange(count + 1) + 1.0) - 1.0) / (
            scale_along - 1.0
        )
    else:
        count = max(int(math.floor(total / step)), 1)
        positions = (total / count) * np.arange(count + 1, dtype=np.float64)

    x, y = _sample_polyline(path, segments, lengths, positions)
    # Tangents are finite differences over the placed samples: central inside, and the first
    # and last sample fall back on the one segment they have, so the ends stay defined.
    tangent_x = np.gradient(x)
    tangent_y = np.gradient(y)
    if x.size == 1:
        tangent_x = np.ones(1, dtype=np.float64)
        tangent_y = np.zeros(1, dtype=np.float64)
    # The normal is the tangent turned by -90°, i.e. (t.y, -t.x): a rightward path is upright.
    theta = np.degrees(np.arctan2(-tangent_x, tangent_y))
    direction = np.ones(x.size, dtype=np.float64)
    if alternate:
        direction[::2] = -1.0
    return Placement(
        x=x,
        y=y,
        angle=90.0 + theta + direction * angle_from_path,
        scale=np.ones(x.size, dtype=np.float64),
        row=np.full(x.size, _GRID_NONE, dtype=np.int32),
        col=np.full(x.size, _GRID_NONE, dtype=np.int32),
    )


def _sample_polyline(
    path: np.ndarray,
    segments: np.ndarray,
    lengths: np.ndarray,
    travelled: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Return the polyline points sitting at the given travelled distances."""
    starts = np.concatenate(([0.0], np.cumsum(lengths)))[:-1]
    index = np.clip(np.searchsorted(starts, travelled, side="right") - 1, 0, lengths.size - 1)
    safe = np.where(lengths[index] > 0.0, lengths[index], 1.0)
    ratio = np.clip((travelled - starts[index]) / safe, 0.0, 1.0)
    points = path[index] + segments[index] * ratio[:, None]
    return points[:, 0], points[:, 1]


def _empty_placement() -> Placement:
    """Return a placement with no instance, which every geometry can legitimately produce."""
    empty_float = np.empty(0, dtype=np.float64)
    empty_int = np.empty(0, dtype=np.int32)
    return Placement(
        x=empty_float,
        y=empty_float,
        angle=empty_float,
        scale=empty_float,
        row=empty_int,
        col=empty_int,
    )
