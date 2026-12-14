"""Shared helpers for the dither strength parameter (CONTRACT §14)."""

from __future__ import annotations

import numpy as np

from lattice.color import METRIC_LAB2000, _nearest_euclidean, _nearest_lab2000
from lattice.types import Image, Indices, Palette

STRENGTH = "strength"
METRIC_KEY = "_color_metric"

ALPHA_KEY = "_alpha_mask"
ALPHA_EPS = 1e-4


def metric_of(params: dict) -> int:
    """Return the colour metric code the pipeline injected, defaulting to sRGB."""
    return int(params.get(METRIC_KEY, 0))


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


def nearest_in_space(img: Image, palette: Palette, code: int) -> Indices:
    """Return the nearest palette index for data already in the metric's working space."""
    if code == METRIC_LAB2000:
        return _nearest_lab2000(img, palette)
    return _nearest_euclidean(img, palette)


def blend_toward_nearest(
    img: Image, palette: Palette, indices: Indices, strength: float, code: int
) -> Indices:
    """Blend an algorithm result toward the nearest-colour map, in colour space.

    ``strength = 0`` returns the nearest-colour map exactly and ``strength = 1``
    returns the algorithm result untouched, which is the invariant of §14.
    """
    if strength >= 1.0:
        return indices
    nearest = nearest_in_space(img, palette, code)
    if strength <= 0.0:
        return nearest
    weight = np.float32(strength)
    mixed = palette[indices] * weight + palette[nearest] * np.float32(1.0 - strength)
    return nearest_in_space(np.ascontiguousarray(mixed, dtype=np.float32), palette, code)
