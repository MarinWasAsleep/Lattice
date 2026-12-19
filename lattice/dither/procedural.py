"""Procedural threshold dithering: interleaved gradient noise, R2, simplex and Turing.

Every algorithm of this module builds a continuous threshold field over the frame, offsets
the pixel by it and quantises on the palette, exactly like the ordered matrices of
``lattice.dither.ordered``: the field replaces the tiled matrix, the rest of the chain is
the shared one (CONTRACT §14). ``turing_pattern`` lives in the ``other`` family because its
field is a reaction-diffusion pattern steered by the image itself, not a repeating tile.
"""

from __future__ import annotations

import math

import numpy as np
from numba import njit

from lattice.color import METRIC_LAB2000, METRIC_OKLAB, gaussian_blur, luminance
from lattice.dither._strength import (
    ALPHA_EPS,
    alpha_of,
    lab_weights_of,
    metric_of,
    nearest_in_space,
)
from lattice.dither.ordered import amplitude
from lattice.registry import register_algorithm
from lattice.types import Image, Indices, Palette, ParamSpec

_SPREAD = ParamSpec("spread", "Spread", "float", 1.0, 0.0, 2.0, 0.05)
_STRENGTH = ParamSpec("strength", "Strength", "float", 1.0, 0.0, 1.0, 0.05)
# Feature size of a coherent field, in pixels: 1 is a per-pixel field, 64 a soft cloud.
_SCALE = ParamSpec("scale", "Scale", "float", 12.0, 1.0, 64.0, 0.5)
_SEED = ParamSpec("seed", "Seed", "int", 0, 0, 2**31 - 1, 1)
_ITERATIONS = ParamSpec("iterations", "Iterations", "int", 8, 1, 32, 1)
_CONTRAST = ParamSpec("contrast", "Contrast", "float", 0.5, 0.0, 1.0, 0.05)

# Full threshold amplitude for the algorithms whose card exposes no spread knob.
_TURING_SPREAD = 1.0

# The plastic constant, whose powers give the two-dimensional R2 low-discrepancy sequence.
_PLASTIC = 1.32471795724474602596090885447809734073

# Twelve unit gradients of the classic 2-D simplex noise, as two parallel tables so the
# numba kernel can take them as arguments instead of reaching for module globals.
_GRAD_X = np.array(
    [1.0, -1.0, 1.0, -1.0, 1.0, -1.0, 1.0, -1.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float32
)
_GRAD_Y = np.array(
    [1.0, 1.0, -1.0, -1.0, 0.0, 0.0, 0.0, 0.0, 1.0, -1.0, 1.0, -1.0], dtype=np.float32
)


def _ign_field(height: int, width: int) -> np.ndarray:
    """Return Jorge Jimenez's interleaved gradient noise threshold field in [0, 1)."""
    xs = np.arange(width, dtype=np.float32)[None, :]
    ys = np.arange(height, dtype=np.float32)[:, None]
    phase = np.float32(0.06711056) * xs + np.float32(0.00583715) * ys
    grain = phase - np.floor(phase)
    value = np.float32(52.9829189) * grain
    return np.ascontiguousarray(value - np.floor(value), dtype=np.float32)


def _r2_field(height: int, width: int) -> np.ndarray:
    """Return Martin Roberts's R2 sequence threshold field in [0, 1), with no period.

    ``a1 = 1 / phi2`` and ``a2 = 1 / phi2 ** 2`` are the two generators of the plastic
    constant, so the additive recurrence never repeats a tile the way a matrix does: the
    thresholds are a low-discrepancy point set over the whole frame.
    """
    a1 = np.float32(1.0 / _PLASTIC)
    a2 = np.float32(1.0 / (_PLASTIC * _PLASTIC))
    xs = np.arange(width, dtype=np.float32)[None, :]
    ys = np.arange(height, dtype=np.float32)[:, None]
    value = np.float32(0.5) + a1 * xs + a2 * ys
    return np.ascontiguousarray(value - np.floor(value), dtype=np.float32)


def _permutation(seed: int) -> np.ndarray:
    """Return the doubled 512-entry permutation table of one seed."""
    table = np.random.default_rng(int(seed) & 0x7FFFFFFF).permutation(256)
    return np.ascontiguousarray(np.concatenate([table, table]), dtype=np.int32)


@njit(cache=True)
def _simplex_kernel(
    height: int,
    width: int,
    scale: np.float32,
    perm: np.ndarray,
    grad_x: np.ndarray,
    grad_y: np.ndarray,
) -> np.ndarray:
    """Return the 2-D simplex noise of a height x width grid, in roughly [-1, 1]; numba kernel."""
    out = np.empty((height, width), dtype=np.float32)
    skew = np.float32(0.36602540378443865)  # F2 = (sqrt(3) - 1) / 2
    unskew = np.float32(0.21132486540518713)  # G2 = (3 - sqrt(3)) / 6
    for y in range(height):
        py = np.float32(y) / scale
        for x in range(width):
            px = np.float32(x) / scale
            shear = (px + py) * skew
            i = int(np.floor(px + shear))
            j = int(np.floor(py + shear))
            origin = np.float32(i + j) * unskew
            x0 = px - (np.float32(i) - origin)
            y0 = py - (np.float32(j) - origin)
            if x0 > y0:
                i1 = 1
                j1 = 0
            else:
                i1 = 0
                j1 = 1
            x1 = x0 - np.float32(i1) + unskew
            y1 = y0 - np.float32(j1) + unskew
            x2 = x0 - np.float32(1.0) + np.float32(2.0) * unskew
            y2 = y0 - np.float32(1.0) + np.float32(2.0) * unskew
            ii = i & 255
            jj = j & 255
            total = np.float32(0.0)
            t0 = np.float32(0.5) - x0 * x0 - y0 * y0
            if t0 > 0.0:
                gi = perm[ii + perm[jj]] % 12
                t0 = t0 * t0
                total += t0 * t0 * (grad_x[gi] * x0 + grad_y[gi] * y0)
            t1 = np.float32(0.5) - x1 * x1 - y1 * y1
            if t1 > 0.0:
                gi = perm[ii + i1 + perm[jj + j1]] % 12
                t1 = t1 * t1
                total += t1 * t1 * (grad_x[gi] * x1 + grad_y[gi] * y1)
            t2 = np.float32(0.5) - x2 * x2 - y2 * y2
            if t2 > 0.0:
                gi = perm[ii + 1 + perm[jj + 1]] % 12
                t2 = t2 * t2
                total += t2 * t2 * (grad_x[gi] * x2 + grad_y[gi] * y2)
            out[y, x] = total * np.float32(70.0)
    return out


def _simplex_field(height: int, width: int, scale: float, seed: int) -> np.ndarray:
    """Return the simplex noise threshold field in [0, 1] of one frame and seed."""
    field = _simplex_kernel(
        int(height),
        int(width),
        np.float32(max(float(scale), 0.5)),
        _permutation(seed),
        _GRAD_X,
        _GRAD_Y,
    )
    return np.ascontiguousarray(
        np.clip(field * np.float32(0.5) + np.float32(0.5), 0.0, 1.0), dtype=np.float32
    )


def _upsample(field: np.ndarray, height: int, width: int) -> np.ndarray:
    """Bilinearly resample a coarse (rows, cols) field onto a height x width grid."""
    rows, cols = field.shape
    if (rows, cols) == (height, width):
        return np.ascontiguousarray(field, dtype=np.float32)
    ys = (np.arange(height, dtype=np.float32) + np.float32(0.5)) * np.float32(
        rows / height
    ) - np.float32(0.5)
    xs = (np.arange(width, dtype=np.float32) + np.float32(0.5)) * np.float32(
        cols / width
    ) - np.float32(0.5)
    y0 = np.clip(np.floor(ys), 0, rows - 1).astype(np.intp)
    x0 = np.clip(np.floor(xs), 0, cols - 1).astype(np.intp)
    y1 = np.clip(y0 + 1, 0, rows - 1)
    x1 = np.clip(x0 + 1, 0, cols - 1)
    fy = np.clip(ys - y0, 0.0, 1.0).astype(np.float32)[:, None]
    fx = np.clip(xs - x0, 0.0, 1.0).astype(np.float32)[None, :]
    one = np.float32(1.0)
    top = field[np.ix_(y0, x0)] * (one - fx) + field[np.ix_(y0, x1)] * fx
    bottom = field[np.ix_(y1, x0)] * (one - fx) + field[np.ix_(y1, x1)] * fx
    return np.ascontiguousarray(top * (one - fy) + bottom * fy, dtype=np.float32)


def _guide(img: Image, active: np.ndarray | None = None, code: int = 0) -> np.ndarray:
    """Return the (H, W) luminance guide in [0, 1] the Turing pattern follows.

    The guide is the luminance of the frame, min-max normalised, so it reads the same field
    whatever the working space of the colour metric holds: Oklab and CIELAB carry the
    lightness on their first channel, which is what the guide reads there, while sRGB and
    linear-light frames carry the usual Rec.709 luminance. A flat frame steers at 0.5.
    ``active`` restricts the range to the pixels the frame actually shows, so the colour
    stored under a transparent pixel can never reach the pattern.
    """
    data = np.nan_to_num(np.asarray(img, dtype=np.float32), nan=0.0, posinf=1.0, neginf=0.0)
    if code in (METRIC_OKLAB, METRIC_LAB2000):
        # Working space already converted: channel 0 is L, the others are the chroma axes.
        mean = data[:, :, 0]
    else:
        mean = luminance(data)
    sample = mean if active is None or not bool(active.any()) else mean[active]
    low = float(sample.min())
    high = float(sample.max())
    if not math.isfinite(low) or not math.isfinite(high) or high - low <= 1e-6:
        return np.full(mean.shape, 0.5, dtype=np.float32)
    return np.ascontiguousarray((mean - low) / (high - low), dtype=np.float32)


def _turing_field(
    height: int,
    width: int,
    scale: float,
    iterations: int,
    contrast: float,
    seed: int,
    guide: np.ndarray,
) -> np.ndarray:
    """Return a reaction-diffusion threshold field in [0, 1], steered by the guide.

    The field starts as seeded noise on a coarse grid and is iterated under a difference of
    Gaussians: a short activation radius against a wider inhibition one, which is the
    linearised form of a Turing activator-inhibitor pair. Clipping between passes keeps the
    blobs sharp; ``contrast`` widens them apart and the luminance guide damps the pattern in
    the highlights, so an image drives the texture instead of being buried by it.
    """
    step = max(1.0, float(scale))
    rows = max(1, int(math.ceil(height / step)))
    cols = max(1, int(math.ceil(width / step)))
    field = np.random.default_rng(int(seed) & 0x7FFFFFFF).random((rows, cols), dtype=np.float32)
    for _ in range(max(1, int(iterations))):
        activator = gaussian_blur(field, 1.0)
        inhibitor = gaussian_blur(field, 2.2)
        field = np.clip(field + (activator - inhibitor) * np.float32(0.75), 0.0, 1.0)
    field = np.clip(
        (field - np.float32(0.5)) * np.float32(1.0 + 3.0 * float(contrast)) + np.float32(0.5),
        0.0,
        1.0,
    )
    pattern = _upsample(field, height, width)
    damped = np.float32(1.0) - np.float32(0.5) * guide
    return np.ascontiguousarray(
        np.clip(np.float32(0.5) + (pattern - np.float32(0.5)) * damped, 0.0, 1.0),
        dtype=np.float32,
    )


def _quantise(
    img: Image,
    palette: Palette,
    field: np.ndarray,
    spread: float,
    strength: float,
    params: dict,
) -> Indices:
    """Offset every channel by the threshold field scaled by strength, then quantise.

    ``strength`` scales the amplitude of the field once, exactly as ``ordered._ordered``
    does: 0 cancels the field and returns the plain nearest-colour map, 1 gives the full
    amplitude. Scaling it twice, here and in a blend toward the nearest map, would make the
    response to the knob non-monotone.
    """
    height, width = img.shape[:2]
    amplitude_ = np.float32(amplitude(spread, palette.shape[0]) * strength)
    offset = (field[:, :, None] - np.float32(0.5)) * amplitude_
    value = np.ascontiguousarray(np.asarray(img, dtype=np.float32) + offset, dtype=np.float32)
    indices = nearest_in_space(value, palette, metric_of(params), lab_weights_of(params))
    alpha = alpha_of(params, (height, width))
    if alpha is not None:
        indices[alpha <= ALPHA_EPS] = 0
    return indices


@register_algorithm(
    "interleaved_gradient_noise",
    "Interleaved Gradient Noise",
    "ordered",
    (_SPREAD, _STRENGTH),
)
def interleaved_gradient_noise(img: Image, palette: Palette, params: dict) -> Indices:
    """Dither with Jorge Jimenez's interleaved gradient noise, a per-pixel pseudo-random field.

    The field is computed from the pixel coordinates alone, so it never tiles, needs no seed
    and costs one multiply-add per pixel: the look of a modern post-process dither.
    """
    height, width = img.shape[:2]
    return _quantise(
        img,
        palette,
        _ign_field(height, width),
        float(params["spread"]),
        float(params["strength"]),
        params,
    )


@register_algorithm("r2_sequence", "R2 Sequence", "ordered", (_SPREAD, _STRENGTH))
def r2_sequence(img: Image, palette: Palette, params: dict) -> Indices:
    """Dither with the R2 low-discrepancy sequence: even coverage, no visible period.

    Martin Roberts's R2 sequence lays its thresholds out with the plastic-constant
    generators, so the dot distribution stays uniform at every scale and never shows the
    repeating tile a Bayer matrix or a small noise texture would.
    """
    height, width = img.shape[:2]
    return _quantise(
        img,
        palette,
        _r2_field(height, width),
        float(params["spread"]),
        float(params["strength"]),
        params,
    )


@register_algorithm(
    "simplex_noise", "Simplex Noise", "ordered", (_SCALE, _SPREAD, _SEED, _STRENGTH)
)
def simplex_noise(img: Image, palette: Palette, params: dict) -> Indices:
    """Dither with a coherent simplex noise field: organic, seeded and deterministic.

    The threshold texture is smooth over ``scale`` pixels, which reads as paper grain or
    cloud rather than as white noise; the same seed always rebuilds the same field.
    """
    height, width = img.shape[:2]
    field = _simplex_field(
        height, width, float(params["scale"]), int(params["seed"])
    )
    return _quantise(
        img,
        palette,
        field,
        float(params["spread"]),
        float(params["strength"]),
        params,
    )


@register_algorithm(
    "turing_pattern",
    "Turing Pattern",
    "other",
    (_SCALE, _ITERATIONS, _CONTRAST, _SEED, _STRENGTH),
)
def turing_pattern(img: Image, palette: Palette, params: dict) -> Indices:
    """Dither with an iterative reaction-diffusion pattern steered by the image luminance.

    A difference-of-Gaussians field is iterated into activator-inhibitor blobs and damped
    where the image is bright, so the texture settles into the picture instead of sitting on
    top of it. The field is seeded and deterministic; the quantisation is the shared one.
    """
    height, width = img.shape[:2]
    alpha = alpha_of(params, (height, width))
    field = _turing_field(
        height,
        width,
        float(params["scale"]),
        int(params["iterations"]),
        float(params["contrast"]),
        int(params["seed"]),
        _guide(
            img,
            None if alpha is None else alpha > ALPHA_EPS,
            metric_of(params),
        ),
    )
    # The card gives this algorithm no spread knob: the iteration count and the contrast
    # already decide how hard the pattern pushes, so the amplitude stays at full spread.
    return _quantise(
        img,
        palette,
        field,
        _TURING_SPREAD,
        float(params["strength"]),
        params,
    )
