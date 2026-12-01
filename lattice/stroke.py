"""Pure stroke geometry and cylinder shading: the ribbon of §A.7 and the bands of §A.8.

This is what the ``stroke`` renderer and its SVG export are built on, and it is the transcription
of two paragraphs of ``MECANIQUES.md``: §A.7 strokes a ribbon (a centreline offset to both sides by
its own normal, a width profile along the line, seven dash types and six dot profiles) and §A.8
fills that same ribbon with N concentric bands shaded like a lit cylinder. Nothing here knows about
a canvas, a palette, a toolkit or the registry, so the arithmetic can be pinned by the numbers the
document prints instead of by a screenshot, and a background worker may call it.

The shading is the one part where a transcribed line and a printed measurement disagree, and the
measurement wins: with 40 bands, the light effect on and colour type 0, §A.8 prints a factor running
from 0.20 to 1.16 with its maximum on band 33, off centre. Sampling band c at ``v = c / (N - 1)``
puts the sine's maximum exactly half-way between bands 32 and 33, equal to the last bit, so that
reading cannot produce 33 at all; ``v = c / N`` (band c covers the slab ``[c/N, (c+1)/N)`` of the
ribbon and is shaded by its near edge) reproduces all three printed numbers: 0.2000, 1.1564 and a
unique peak on band 33. A test pins them.

Every function is total on its declared range and raises ``ValueError`` naming the offender
otherwise: an unknown profile, dash type, dot type or colour type is a caller's bug, never a
silent fallback to type 0.
"""

from __future__ import annotations

import math

import numpy as np

__all__ = [
    "COLOUR_TYPES",
    "DOT_TYPES",
    "LINE_TYPES",
    "PROFILES",
    "band_shading",
    "dot_profile",
    "line_type",
    "ribbon",
    "width_profile",
]

PROFILES = ("constant", "linear", "inverse")
"""The three width profiles of §A.7, by the name the ``profile`` option stores."""

LINE_TYPES = ("solid", "zigzag", "wave", "zigzag_fine", "wave_fine", "zigzag_wide", "wave_wide")
"""The seven dash types of §A.7, in option-index order; only zigzag and wave print a formula."""

DOT_TYPES = ("none", "taper_out", "taper_in", "lens", "raised_dip", "diamond", "raised_cosine")
"""The dot profiles of §A.7; index 0 draws no dot, 1 to 6 multiply the local half-width."""

COLOUR_TYPES = (0, 3)
"""The two colour types of §A.8: 0 lit with a specular flash, 3 a plain sine cylinder."""

_SWING_SCALE = (1.0, 1.0, 0.5, 0.5, 2.0, 2.0)
"""Period multiplier of dash types 1 to 6: the two printed swings, then half and twice them."""

_SPECULAR_FLOOR = 0.95
"""The sine value above which §A.8's specular term switches on, and where it vanishes."""


def ribbon(points: np.ndarray, widths: np.ndarray | float) -> tuple[np.ndarray, np.ndarray]:
    """Return the two polylines a ribbon offsets a centreline to, one pair per segment.

    ``points`` is an (n, 2) centreline and ``widths`` the half-width at each point (a single
    number is broadcast over every point); a segment's half-width is the mean of its two ends'.
    For a segment from (x0, y0) to (x1, y1), of length len and half-width w, the perpendicular
    offset is ``(sx, sy) = ((y1 - y0) * w / len, (x1 - x0) * w / len)``: on a horizontal segment
    it is vertical and exactly w long, and the ribbon between the two results is 2w thick,
    because the width is the half-width.

    Both results are float64 ``(n - 1, 2, 2)``: ``[segment, endpoint, (x, y)]``, so
    ``left[s] = (points[s], points[s + 1]) + offset`` and ``right[s]`` the same minus it. The
    offset is per segment rather than per point because a point between two segments has two
    different normals, and the document's formula is the segment's. A zero-length segment has no
    normal and is offset by nothing, which keeps slicing by segment index honest.
    """
    path = np.asarray(points, dtype=np.float64).reshape(-1, 2)
    per_point = _per_point_widths(widths, path.shape[0])
    if path.shape[0] < 2:
        return np.zeros((0, 2, 2), dtype=np.float64), np.zeros((0, 2, 2), dtype=np.float64)
    delta = np.diff(path, axis=0)
    length = np.hypot(delta[:, 0], delta[:, 1])
    safe = np.where(length > 0.0, length, 1.0)
    half = (per_point[:-1] + per_point[1:]) / 2.0
    offset = np.stack(
        [delta[:, 1] * half / safe, delta[:, 0] * half / safe], axis=1
    )
    offset = np.where((length > 0.0)[:, None], offset, 0.0)
    starts, ends = path[:-1], path[1:]
    left = np.ascontiguousarray(np.stack([starts + offset, ends + offset], axis=1))
    right = np.ascontiguousarray(np.stack([starts - offset, ends - offset], axis=1))
    return left, right


def _per_point_widths(widths: np.ndarray | float, count: int) -> np.ndarray:
    """Return widths as one float64 half-width per point, rejecting a length that is not one."""
    values = np.asarray(widths, dtype=np.float64)
    if values.ndim == 0:
        return np.full(count, float(values), dtype=np.float64)
    flat = np.ascontiguousarray(values.reshape(-1), dtype=np.float64)
    if flat.size != count:
        raise ValueError(f"ribbon needs one width per point ({count}), got {flat.size}")
    return flat


def width_profile(kind: str, count: int, d: float, d2: float) -> np.ndarray:
    """Return the half-width of each of count samples along the line (§A.7).

    ``d`` is the half-width at the centre of the profile and ``d2`` the one at its far end,
    ``cx = (count - 1) / 2`` is the centre sample and ``cEnd`` the distance from it to an end, so
    ``(j - cx) / cEnd`` runs from -1 on the first sample to +1 on the last. The three profiles:

    * constant: ``w = d``;
    * linear: ``w = (d2 - d) * (j - cx) / cEnd + d``;
    * inverse: ``w = (d - d2) * (1 - (j - cx) / cEnd) + d2``.

    Once expanded the last two are one mapping -- ``(d2 - d) * (j - cx) / cEnd + d`` either way
    -- and that is the document's arithmetic rather than a slip here. Both names are kept because
    §A.7 names them, and a test pins the identity so the day one of them changes the other is
    inspected instead of silently drifting.
    """
    if kind not in PROFILES:
        raise ValueError(f"width profile must be one of {PROFILES}, got {kind!r}")
    size = max(int(count), 1)
    j = np.arange(size, dtype=np.float64)
    centre = (size - 1) / 2.0
    reach = centre if centre > 0.0 else 1.0
    ratio = (j - centre) / reach
    if kind == "constant":
        values = np.full(size, float(d), dtype=np.float64)
    elif kind == "linear":
        values = (float(d2) - float(d)) * ratio + float(d)
    else:
        values = (float(d) - float(d2)) * (1.0 - ratio) + float(d2)
    return np.ascontiguousarray(values, dtype=np.float64)


def line_type(kind: int, j: int, count: int, amplitude: float, period: float) -> float:
    """Return the perpendicular swing of one dash type at sample j of one line (§A.7).

    Two of the seven types print a formula, with L the period in samples:

    * zigzag: ``swing = (j mod L - L/2) * amplitude / L``, the sign flipping on every block of L
      samples -- which is what keeps the triangle continuous across a block edge, since the end
      of one block and the start of the next land on the same height;
    * wave: ``swing = sin(2j/L) * amplitude / 2``.

    L is ``period`` clamped to one sample, so a degenerate period cannot divide by zero. §A.7
    lists seven dash types and prints only these two, so the other five are the smallest reading
    that fills the seven slots with arithmetic the document does print: type 0 is no swing, and
    3/4 and 5/6 are the two printed swings at half and at twice the period. ``count`` is the
    number of samples along the line; no printed swing needs it, and it is accepted so every
    stroke profile takes the same record, exactly as ``placement.spiral`` accepts an unused
    ``spacing``.
    """
    if isinstance(kind, bool) or not isinstance(kind, int) or not 0 <= kind < len(LINE_TYPES):
        raise ValueError(f"line type must be an index of {LINE_TYPES}, got {kind!r}")
    if kind == 0:
        return 0.0
    length = max(float(period), 1.0) * _SWING_SCALE[kind - 1]
    sample = float(j)
    if kind % 2 == 1:
        block = int(math.floor(sample / length))
        base = sample - block * length - length / 2.0
        swing = base * float(amplitude) / length
        return -swing if block % 2 else swing
    return math.sin(2.0 * sample / length) * float(amplitude) / 2.0


def dot_profile(kind: int, x: float, count: int) -> float:
    """Return the half-width factor of one dot type at abscissa x on a line of count samples.

    L is ``count``: a profile spans one period over the samples of the line, so L/2 is the middle
    sample. Five of the six print a formula, with w = 1 the fattest point and 0 no ink at all:

    * 1: ``w = (L - x) / L``, full at the start, gone at the end;
    * 2: ``w = x / L``, the same the other way round;
    * 3: ``u = 2x/L - 1`` and ``w = sqrt(|1 - u*u|)``, a lens that is 0 at both ends;
    * 5: the diamond, ``2x/L`` below the middle sample and ``2(1 - x/L)`` above it;
    * 6: ``w = 0.5 - 0.5 * cos(2*pi*x/L)``, the raised cosine, 0 at both ends and 1 at the middle;
    * 0: no dot, so the factor is 1 everywhere.

    Type 4 prints no formula in §A.7 and is read here as the complement of 6,
    ``0.5 + 0.5 * cos(2*pi*x/L)``: the only shape of the family the document does print, so the
    one reading that adds no new arithmetic. It is this module's reading and not a transcription.
    A factor below zero would flip the ribbon over its centreline, so the result is floored at 0.
    """
    if isinstance(kind, bool) or not isinstance(kind, int) or not 0 <= kind < len(DOT_TYPES):
        raise ValueError(f"dot type must be an index of {DOT_TYPES}, got {kind!r}")
    if kind == 0:
        return 1.0
    length = max(float(count), 1.0)
    at = float(x)
    if kind == 1:
        value = (length - at) / length
    elif kind == 2:
        value = at / length
    elif kind == 3:
        u = 2.0 * at / length - 1.0
        value = math.sqrt(abs(1.0 - u * u))
    elif kind == 5:
        value = 2.0 * at / length if at <= length / 2.0 else 2.0 * (1.0 - at / length)
    elif kind == 6:
        value = 0.5 - 0.5 * math.cos(2.0 * math.pi * at / length)
    else:
        value = 0.5 + 0.5 * math.cos(2.0 * math.pi * at / length)
    return max(0.0, float(value))


def band_shading(
    bands: int,
    light_direction: float,
    colour_type: int = 0,
    light_effect: bool = True,
    *,
    direction: tuple[float, float] = (1.0, 0.0),
) -> np.ndarray:
    """Return the colour factor of every one of ``bands`` concentric bands (§A.8).

    Band c of N covers the slab ``[c/N, (c+1)/N)`` across the ribbon, so ``v = c/N``; ``direction``
    is the segment the bands wrap, whose angle enters the highlight as ``r1 = atan2(dy, dx)`` with
    ``r2 = (180 - light_direction) / 180 * pi`` and ``highlight = sin(r1 + r2)`` -- one highlight
    per segment, which is what makes a stroke turn its lit edge as the path turns.

    Then, with ``v = c/(bands-1)`` replaced by ``v = c/bands`` for the reason the module docstring
    gives:

    * with the light effect, ``v = ((v - 0.5) * highlight + 0.5) * 0.9 + v * 0.1``, which at
      ``highlight = 1`` is the identity and at -1 pushes the dark end darker;
    * colour type 0, ``v = sin(((1 - v) * 0.6 + 0.4) * pi)``, then a specular term of
      ``(v - 0.95 + 1) ** 3 - 1`` on the bands whose v clears 0.95 -- zero at the floor, so the
      term switches on without a step;
    * colour type 3, ``v = sin(v * pi)``, the plain cylinder;
    * the factor is ``v * 0.8 + 0.2``, plus that specular term.

    Measured, at 40 bands, the light effect on, colour type 0 and ``highlight = 1`` (a segment at
    45 degrees lit from 135): the factor runs from 0.2000 to 1.1564 and peaks on band 33.
    """
    size = int(bands)
    if size < 2:
        raise ValueError(f"band_shading needs at least two bands, got {bands!r}")
    if colour_type not in COLOUR_TYPES:
        raise ValueError(f"colour type must be one of {COLOUR_TYPES}, got {colour_type!r}")
    c = np.arange(size, dtype=np.float64)
    v = c / size
    if light_effect:
        v = ((v - 0.5) * _highlight(direction, light_direction) + 0.5) * 0.9 + v * 0.1
    if colour_type == 0:
        v = np.sin(((1.0 - v) * 0.6 + 0.4) * np.pi)
        factor = v * 0.8 + 0.2
        specular = (v - _SPECULAR_FLOOR + 1.0) ** 3 - 1.0
        factor = np.where(v > _SPECULAR_FLOOR, factor + specular, factor)
    else:
        factor = np.sin(v * np.pi) * 0.8 + 0.2
    return np.ascontiguousarray(factor, dtype=np.float64)


def _highlight(direction: tuple[float, float], light_direction: float) -> float:
    """Return sin(r1 + r2), the highlight of one segment direction (module docstring above)."""
    dx, dy = float(direction[0]), float(direction[1])
    r1 = math.atan2(dy, dx)
    r2 = (180.0 - float(light_direction)) / 180.0 * math.pi
    return math.sin(r1 + r2)
