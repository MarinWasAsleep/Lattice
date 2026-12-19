"""Shared helpers for the dither strength parameter (CONTRACT §14)."""

from __future__ import annotations

import numpy as np

from lattice.color import METRIC_LAB2000, _nearest_euclidean, _nearest_lab2000
from lattice.pipeline import RESERVED_LAB_WEIGHTS
from lattice.types import Image, Indices, Palette

STRENGTH = "strength"
METRIC_KEY = "_color_metric"

ALPHA_KEY = "_alpha_mask"
ALPHA_EPS = 1e-4

DEFAULT_LAB_WEIGHTS = (1.0, 1.0, 1.0)


def metric_of(params: dict) -> int:
    """Return the colour metric code the pipeline injected, defaulting to sRGB."""
    return int(params.get(METRIC_KEY, 0))


def lab_weights_of(params: dict) -> tuple[float, float, float]:
    """Return the (kL, kC, kH) CIEDE2000 weights the pipeline injected, as a float triple.

    The pipeline sets RESERVED_LAB_WEIGHTS only for a "lab2000" render whose weights
    differ from (1.0, 1.0, 1.0); every other call gets the standard CIEDE2000 triple,
    so weight-less calls stay bit-identical.
    """
    kl, kc, kh = params.get(RESERVED_LAB_WEIGHTS, DEFAULT_LAB_WEIGHTS)
    return (float(kl), float(kc), float(kh))


def alpha_of(params: dict, shape: tuple[int, int] | None = None) -> np.ndarray | None:
    """Return the alpha mask the pipeline injected, or None when the image is opaque.

    The mask is normalised to a contiguous float32 (H, W) array in [0, 1]; when
    ``shape`` is given, the mask must match it exactly, otherwise ValueError.
    """
    arr = params.get(ALPHA_KEY)
    if arr is None:
        return None
    mask = np.ascontiguousarray(arr, dtype=np.float32)
    if mask.ndim != 2:
        raise ValueError(f"{ALPHA_KEY} must be a 2-D array, got ndim={mask.ndim}")
    if shape is not None and mask.shape != tuple(shape):
        raise ValueError(
            f"{ALPHA_KEY} has shape {mask.shape}, expected {tuple(shape)}"
        )
    return mask


def nearest_in_space(
    img: Image,
    palette: Palette,
    code: int,
    weights: tuple[float, float, float] = DEFAULT_LAB_WEIGHTS,
) -> Indices:
    """Return the nearest palette index for data already in the metric's working space.

    ``weights`` is the (kL, kC, kH) triple that scales the CIEDE2000 terms when ``code``
    is lab2000; the default (1.0, 1.0, 1.0) is the standard distance and is
    bit-identical to not passing the argument.
    """
    if code == METRIC_LAB2000:
        kl, kc, kh = weights
        return _nearest_lab2000(img, palette, kl, kc, kh)
    return _nearest_euclidean(img, palette)


def blend_toward_nearest(
    img: Image,
    palette: Palette,
    indices: Indices,
    strength: float,
    code: int,
    weights: tuple[float, float, float] = DEFAULT_LAB_WEIGHTS,
) -> Indices:
    """Blend an algorithm result toward the nearest-colour map, in colour space.

    ``strength = 0`` returns the nearest-colour map exactly and ``strength = 1``
    returns the algorithm result untouched, which is the invariant of §14. ``weights``
    is forwarded to the nearest-colour lookup for the lab2000 metric.
    """
    if strength >= 1.0:
        return indices
    nearest = nearest_in_space(img, palette, code, weights)
    if strength <= 0.0:
        return nearest
    weight = np.float32(strength)
    mixed = palette[indices] * weight + palette[nearest] * np.float32(1.0 - strength)
    return nearest_in_space(
        np.ascontiguousarray(mixed, dtype=np.float32), palette, code, weights
    )
