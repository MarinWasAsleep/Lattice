"""Per-effect opacity, blend modes and mask-weighted composition (Lot P1.1).

Pure NumPy float32, with no Qt import: the CLI, the cache keys and the render pipeline all
use this module on headless machines too.
"""

from __future__ import annotations

import math

import numpy as np

from lattice import color
from lattice.types import Image

BLEND_MODES = (
    "normal",
    "multiply",
    "screen",
    "overlay",
    "difference",
    "lighten",
    "darken",
)


def validate_opacity(value: object) -> float:
    """Return value as a finite float in [0.0, 1.0], rejecting bools and non-numbers."""
    if isinstance(value, (bool, np.bool_)):
        raise ValueError(f"opacity must be a finite number in [0.0, 1.0], got {value!r}")
    if not isinstance(value, (int, float, np.integer, np.floating)):
        raise ValueError(f"opacity must be a finite number in [0.0, 1.0], got {value!r}")
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        raise ValueError(f"opacity must be a finite number in [0.0, 1.0], got {value!r}")
    return number


def validate_blend_mode(mode: object) -> str:
    """Return mode when it is one of BLEND_MODES, raising ValueError otherwise."""
    if not isinstance(mode, str) or mode not in BLEND_MODES:
        raise ValueError(f"blend_mode must be one of {BLEND_MODES}, got {mode!r}")
    return mode


def blend_rgb(base: Image, top: Image, mode: str = "normal") -> Image:
    """Blend two float32 (H, W, 3) RGB images in [0, 1] with the named blend mode."""
    validate_blend_mode(mode)
    base_arr = np.asarray(base)
    top_arr = np.asarray(top)
    if base_arr.ndim != 3 or base_arr.shape[2] != 3:
        raise ValueError(f"blend_rgb expects an (H, W, 3) base image, got {base_arr.shape}")
    if top_arr.shape != base_arr.shape:
        raise ValueError(
            f"blend_rgb expects matching shapes, got {base_arr.shape} and {top_arr.shape}"
        )
    base_f = np.asarray(base_arr, dtype=np.float32)
    top_f = np.asarray(top_arr, dtype=np.float32)
    if mode == "normal":
        out = top_f
    elif mode == "multiply":
        out = base_f * top_f
    elif mode == "screen":
        out = np.float32(1.0) - (np.float32(1.0) - base_f) * (np.float32(1.0) - top_f)
    elif mode == "overlay":
        low = np.float32(2.0) * base_f * top_f
        high = np.float32(1.0) - np.float32(2.0) * (np.float32(1.0) - base_f) * (
            np.float32(1.0) - top_f
        )
        out = np.where(base_f < np.float32(0.5), low, high)
    elif mode == "difference":
        out = np.abs(base_f - top_f)
    elif mode == "lighten":
        out = np.maximum(base_f, top_f)
    else:
        out = np.minimum(base_f, top_f)
    return np.ascontiguousarray(np.clip(out, 0.0, 1.0), dtype=np.float32)


def _mask_plane(mask_plane: object, shape: tuple[int, int]) -> np.ndarray:
    """Validate mask_plane as an (H, W) float32 plane clipped to [0, 1]."""
    plane = np.asarray(mask_plane, dtype=np.float32)
    if plane.ndim == 3 and plane.shape[2] == 1:
        plane = plane[:, :, 0]
    if plane.ndim != 2 or plane.shape != shape:
        raise ValueError(f"mask_plane must be {shape}, got {plane.shape}")
    plane = np.nan_to_num(plane, nan=0.0, posinf=1.0, neginf=0.0)
    return np.ascontiguousarray(np.clip(plane, 0.0, 1.0), dtype=np.float32)


def compose_effect(
    before: Image,
    after: Image,
    *,
    opacity: float = 1.0,
    blend_mode: str = "normal",
    mask_plane: np.ndarray | None = None,
) -> Image:
    """Compose an effect result over its input with opacity, blend mode and optional mask.

    The default (opacity 1, normal blend mode, no mask) is a bit-identical no-op returning
    after untouched. An opacity of 0 returns an intact copy of before. RGB and RGBA inputs
    are both supported; RGBA is interpolated in premultiplied space so transparent edges
    never pick up a dark or light halo.
    """
    amount = validate_opacity(opacity)
    mode = validate_blend_mode(blend_mode)
    before_arr = np.asarray(before)
    after_arr = np.asarray(after)
    if before_arr.ndim != 3 or before_arr.shape[2] not in (3, 4):
        raise ValueError(f"expected an (H, W, 3) or (H, W, 4) image, got {before_arr.shape}")
    if after_arr.shape != before_arr.shape:
        raise ValueError(
            f"compose_effect expects matching shapes, got {before_arr.shape} and {after_arr.shape}"
        )
    plane = None if mask_plane is None else _mask_plane(mask_plane, before_arr.shape[:2])
    if amount == 1.0 and mode == "normal" and plane is None:
        return after
    if amount == 0.0:
        return np.ascontiguousarray(before_arr, dtype=np.float32).copy()

    if plane is None:
        weight = np.float32(amount)
    else:
        weight = (np.float32(amount) * plane).astype(np.float32)

    if before_arr.shape[2] == 3:
        base = np.asarray(before_arr, dtype=np.float32)
        blended = blend_rgb(base, after_arr, mode)
        weight_rgb = weight if plane is None else weight[:, :, None]
        with np.errstate(invalid="ignore"):
            mixed = (np.float32(1.0) - weight_rgb) * base + weight_rgb * blended
        kept = np.where(weight_rgb == 0.0, base, mixed)
        return np.ascontiguousarray(np.clip(kept, 0.0, 1.0), dtype=np.float32)

    base_rgba = np.ascontiguousarray(before_arr, dtype=np.float32)
    top_rgba = np.ascontiguousarray(after_arr, dtype=np.float32)
    base_rgb = base_rgba[:, :, :3]
    top_rgb = top_rgba[:, :, :3]
    blended_mode = blend_rgb(base_rgb, top_rgb, mode)
    # W3C compositing/blending: on a partially transparent base the blend only contributes
    # in proportion to the base coverage, the rest of the candidate colour is the top
    # colour itself. Where the base has no visible pixel this also keeps hidden colour
    # under alpha zero out of the blend entirely.
    base_alpha = base_rgba[:, :, 3:4]
    blended_rgb = (np.float32(1.0) - base_alpha) * top_rgb + base_alpha * blended_mode
    visible_base = base_rgba[:, :, 3] > np.float32(1e-4)
    blended_rgb = np.where(visible_base[:, :, None], blended_rgb, top_rgb)
    candidate = np.concatenate([blended_rgb, top_rgba[:, :, 3:4]], axis=2)
    pre_base = color.premultiply(base_rgba)
    pre_candidate = color.premultiply(candidate)
    weight_rgba = weight if plane is None else weight[:, :, None]
    with np.errstate(invalid="ignore"):
        premixed = (np.float32(1.0) - weight_rgba) * pre_base + weight_rgba * pre_candidate
    straight = color.unpremultiply(np.ascontiguousarray(premixed, dtype=np.float32))
    kept = np.where(weight_rgba == 0.0, base_rgba, straight)
    return np.ascontiguousarray(np.clip(kept, 0.0, 1.0), dtype=np.float32)


__all__ = ["BLEND_MODES", "blend_rgb", "compose_effect"]
