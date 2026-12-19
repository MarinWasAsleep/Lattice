"""Pixel sort effect: stably reorder pixel runs inside a brightness band (CONTRACT §14).

Four scan modes share one band rule. ``rows``, ``columns`` and ``diagonal`` trace their lines
directly on the pixel grid; ``angle`` sorts along an arbitrary direction in [0, 360) degrees,
measured on screen coordinates (0 = rightwards, 90 = downwards, 45 = down-right, 180 =
leftwards, 270 = upwards). A direction within one degree of a cardinal axis takes the exact
grid path, so 0/90/180/270 are byte-identical to ``rows``/``columns`` in either orientation and
never resample.

Every other direction projects the grid onto its own scan lines instead of rotating an image:
pixel (y, x) belongs to exactly one line, ``line = rint(y cos t - x sin t)``, and is placed on
it by ``pos = x cos t + y sin t``. The lines are the groups of that projection, each walked in
increasing ``pos``, so the sort reorders pixels along the requested bearing. Nothing is
resampled and no pixel leaves its line: the result is an exact permutation of the input, and
when no run qualifies the output is the input byte for byte.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator

import numpy as np

from lattice.registry import register_effect
from lattice.types import Image, ParamSpec

_DIRECTIONS = ("angle", "rows", "columns", "diagonal")
_SORT_KEYS = ("luma", "hue", "saturation", "r", "g", "b")
_ANGLE_ONLY = (("direction", "==", "angle"),)

# Labels reuse existing i18n catalogue keys (test_i18n requires every effect
# parameter label to be translatable; those lines live outside this card's owns).
_PARAMS = (
    ParamSpec("black", "Darkness", "float", 0.0, 0.0, 1.0, 0.05),
    ParamSpec("brightness", "Brightness", "float", 0.5, 0.0, 1.0, 0.05),
    ParamSpec("white", "Threshold", "float", 1.0, 0.0, 1.0, 0.05),
    ParamSpec("direction", "Mode", "choice", "rows", choices=_DIRECTIONS),
    ParamSpec("angle", "Angle", "float", 0.0, 0.0, 360.0, 5.0, active_when=_ANGLE_ONLY),
    ParamSpec("key", "Colour metric", "choice", "luma", choices=_SORT_KEYS),
)

_LUMA = (0.2126, 0.7152, 0.0722)
_MASK_THRESHOLD = 0.5
# A free angle this close to a cardinal axis is that axis: the grid path draws no resampling
# artifact at all, and a rotation of a fraction of a degree would only blur the same picture.
_CARDINAL_TOLERANCE = 1.0
# (angle, axis, reversed scan) of the four exact paths an ``angle`` direction can take.
_CARDINALS = (
    (0.0, "rows", False),
    (90.0, "columns", False),
    (180.0, "rows", True),
    (270.0, "columns", True),
)


def _as_float(img: Image) -> np.ndarray:
    """Return a contiguous float32 copy of img in [0, 1], never touching the input."""
    out = np.array(img, dtype=np.float32, copy=True)
    return np.clip(out, 0.0, 1.0, out=out)


def _hue_key(rgb: np.ndarray) -> np.ndarray:
    """Return the HSV hue of every pixel as a float32 array in [0, 1)."""
    r, g, b = rgb[:, :, 0], rgb[:, :, 1], rgb[:, :, 2]
    maximum = np.maximum(np.maximum(r, g), b)
    minimum = np.minimum(np.minimum(r, g), b)
    delta = maximum - minimum
    with np.errstate(divide="ignore", invalid="ignore"):
        hue = np.where(
            delta > 1e-8,
            np.where(
                maximum == r,
                ((g - b) / delta) % 6.0,
                np.where(maximum == g, (b - r) / delta + 2.0, (r - g) / delta + 4.0),
            )
            / 6.0,
            0.0,
        )
    return hue.astype(np.float32)


def _saturation_key(rgb: np.ndarray) -> np.ndarray:
    """Return the HSV saturation of every pixel as a float32 array in [0, 1]."""
    maximum = np.maximum(np.maximum(rgb[:, :, 0], rgb[:, :, 1]), rgb[:, :, 2])
    minimum = np.minimum(np.minimum(rgb[:, :, 0], rgb[:, :, 1]), rgb[:, :, 2])
    with np.errstate(divide="ignore", invalid="ignore"):
        sat = np.where(maximum > 1e-8, (maximum - minimum) / maximum, 0.0)
    return sat.astype(np.float32)


def _channel(index: int) -> Callable[[np.ndarray], np.ndarray]:
    """Return a key function that reads one RGB channel."""

    def key(rgb: np.ndarray) -> np.ndarray:
        return rgb[:, :, index].astype(np.float32)

    return key


_KEYS: dict[str, Callable[[np.ndarray], np.ndarray]] = {
    "luma": lambda rgb: (
        _LUMA[0] * rgb[:, :, 0] + _LUMA[1] * rgb[:, :, 1] + _LUMA[2] * rgb[:, :, 2]
    ).astype(np.float32),
    "hue": _hue_key,
    "saturation": _saturation_key,
    "r": _channel(0),
    "g": _channel(1),
    "b": _channel(2),
}


def _line_indices(
    shape: tuple[int, int], direction: str
) -> Iterator[tuple[np.ndarray, np.ndarray]]:
    """Yield (rows, cols) index arrays tracing one scan line at a time."""
    height, width = shape
    if direction == "rows":
        for r in range(height):
            yield np.full(width, r), np.arange(width)
    elif direction == "columns":
        for c in range(width):
            yield np.arange(height), np.full(height, c)
    else:
        for offset in range(-(width - 1), height):
            lo = max(0, offset)
            hi = min(height, width + offset)
            line_rows = np.arange(lo, hi)
            yield line_rows, line_rows - offset


def _reversed_lines(
    lines: Iterable[tuple[np.ndarray, np.ndarray]]
) -> Iterator[tuple[np.ndarray, np.ndarray]]:
    """Yield the same scan lines walked backwards, so 180 and 270 sort the other way."""
    for rows, cols in lines:
        yield rows[::-1], cols[::-1]


def _sort_line(
    keys: np.ndarray,
    pixels: np.ndarray,
    allowed: np.ndarray | None,
    black: float,
    brightness: float,
    white: float,
) -> np.ndarray:
    """Stably sort the runs of pixels inside the band that start above brightness.

    A run starts at a pixel whose key passes ``brightness`` and continues while the
    key stays inside the ``black``..``white`` band; masked-out (not ``allowed``)
    pixels stop a run just like being outside the band.
    """
    out = pixels.copy()
    in_band = (keys >= black) & (keys <= white)
    if allowed is not None:
        in_band = in_band & allowed
    index = 0
    size = keys.size
    while index < size:
        if keys[index] > brightness:
            start = index
            while index < size and in_band[index]:
                index += 1
            if index == start:
                index += 1
            elif index > start + 1:
                order = np.argsort(keys[start:index], kind="stable")
                out[start:index] = pixels[start:index][order]
        else:
            index += 1
    return out


def _sort_lines(
    pixels: np.ndarray,
    keys: np.ndarray,
    allowed: np.ndarray | None,
    band: tuple[float, float, float],
    lines: Iterable[tuple[np.ndarray, np.ndarray]],
) -> None:
    """Sort every scan line of ``lines`` in place, one band rule for all of them."""
    black, brightness, white = band
    for rows, cols in lines:
        line_ok = allowed[rows, cols] if allowed is not None else None
        pixels[rows, cols] = _sort_line(
            keys[rows, cols], pixels[rows, cols], line_ok, black, brightness, white
        )


def _mask_plane(mask: object, shape: tuple[int, int]) -> np.ndarray:
    """Return a float32 (H, W) interval-map plane, validating the mask size."""
    data = np.asarray(mask, dtype=np.float32)
    if data.ndim == 3 and data.shape[2] == 1:
        data = data[:, :, 0]
    if data.ndim != 2 or data.shape != shape:
        raise ValueError(f"mask must be {shape}, got {data.shape}")
    return data


def _angular_gap(first: float, second: float) -> float:
    """Return the shortest distance, in degrees, between two bearings."""
    gap = abs(first - second) % 360.0
    return min(gap, 360.0 - gap)


def _cardinal_path(angle_deg: float) -> tuple[str, bool] | None:
    """Return the exact (axis, reversed) grid path of a cardinal angle, or None."""
    for cardinal, axis, reversed_scan in _CARDINALS:
        if _angular_gap(angle_deg, cardinal) <= _CARDINAL_TOLERANCE:
            return axis, reversed_scan
    return None


def _projection_lines(
    height: int, width: int, angle_deg: float
) -> Iterator[tuple[np.ndarray, np.ndarray]]:
    """Yield the (rows, cols) of every projected scan line, each ordered along its bearing.

    The bearing is measured on screen coordinates, so a pixel (y, x) sits on the line
    ``y cos t - x sin t`` (rounded to the nearest whole line) and at ``x cos t + y sin t``
    along it. Grouping the grid by that line and walking each group in increasing ``pos``
    gives the scan lines of the requested direction without touching a single sample: every
    pixel belongs to exactly one line, so a sort along these lines is a permutation.
    """
    y, x = np.indices((height, width))
    t = np.deg2rad(angle_deg)
    line = np.rint(y * np.cos(t) - x * np.sin(t)).astype(np.int32).ravel()
    pos = (x * np.cos(t) + y * np.sin(t)).ravel()
    order = np.lexsort((pos, line))
    sorted_lines = line[order]
    starts = np.concatenate(([0], np.flatnonzero(np.diff(sorted_lines)) + 1))
    for start, end in zip(starts, np.append(starts[1:], order.size), strict=True):
        rows, cols = np.divmod(order[start:end], width)
        yield rows, cols


# A run starts on a pixel brighter than `brightness` and only grows through pixels inside
# black..white, so a `white` at or below `brightness` leaves no run to sort (by design).
@register_effect(
    "pixel_sort", "Pixel sort", _PARAMS,
    starter={
        "black": 0.0,
        "brightness": 0.2,
        "white": 0.9,
        "direction": "angle",
        "angle": 0.0,
        "key": "luma",
    },
)
def pixel_sort(
    img: Image, params: dict, rng: np.random.Generator, *, mask: Image | None = None
) -> Image:
    """Stably sort runs of pixels that pass the brightness threshold inside the band.

    The sort is deterministic by construction and never draws on ``rng``, which the
    signature keeps only to match the uniform effect call interface.

    On RGBA the four channels travel together: the sort permutes whole (R, G, B, A)
    rows, the key still reads the colour planes, and a run that reaches past the
    silhouette drags the alpha of its pixels with it. A transparent pixel has a zero
    colour, so it takes the dark end of the run and lets the subject trail off into
    the void instead of stopping at a hard cut.
    """
    out = _as_float(img)
    band = (float(params["black"]), float(params["brightness"]), float(params["white"]))
    key = str(params["key"])
    direction = str(params["direction"])
    allowed = None
    if mask is not None:
        allowed = _mask_plane(mask, out.shape[:2]) > _MASK_THRESHOLD
    height, width = out.shape[:2]
    if direction != "angle":
        keys = _KEYS[key](out)
        _sort_lines(out, keys, allowed, band, _line_indices((height, width), direction))
        return out
    angle = float(params.get("angle", 0.0)) % 360.0
    cardinal = _cardinal_path(angle)
    if cardinal is not None:
        axis, reversed_scan = cardinal
        lines = _line_indices((height, width), axis)
        keys = _KEYS[key](out)
        _sort_lines(out, keys, allowed, band, _reversed_lines(lines) if reversed_scan else lines)
        return out
    if height == 0 or width == 0:
        return out
    keys = _KEYS[key](out)
    _sort_lines(out, keys, allowed, band, _projection_lines(height, width, angle))
    return out


# Every sort is a permutation of whole pixels, so an RGBA frame needs no conversion: the
# key reads the colour planes and the alpha plane rides along with them (Lot R3).
pixel_sort._supports_rgba = True
