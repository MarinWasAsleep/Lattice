"""Crop and resize engine for the print/portrait pre-treatment (Lot P0.4).

Pure Python, NumPy and Pillow: this module never imports PySide6 and runs headless.
Images are float32 (H, W, 3) RGB or (H, W, 4) straight-alpha RGBA in [0, 1]; no
function ever mutates its input, every result is a fresh contiguous float32 array.
"""

from __future__ import annotations

import math

import numpy as np
from PIL import Image as PILImage

from lattice import color
from lattice.types import Image

# Named aspect ratios (width, height) for portrait/print framing; "free" keeps the
# source ratio.
ASPECT_RATIOS: dict[str, tuple[int, int] | None] = {
    "free": None,
    "1:1": (1, 1),
    "4:5": (4, 5),
    "16:9": (16, 9),
    "9:16": (9, 16),
    "A4": (210, 297),
    "A4_landscape": (297, 210),
}

_RESAMPLING = {
    "lanczos": PILImage.Resampling.LANCZOS,
    "nearest": PILImage.Resampling.NEAREST,
    "bilinear": PILImage.Resampling.BILINEAR,
    "bicubic": PILImage.Resampling.BICUBIC,
    "box": PILImage.Resampling.BOX,
}


def _as_float_image(img: Image, name: str) -> np.ndarray:
    """Validate an (H, W, 3) or (H, W, 4) non-empty image and return it as float32."""
    array = np.asarray(img)
    if array.ndim != 3 or array.shape[2] not in (3, 4):
        raise ValueError(
            f"{name} expects a (H, W, 3) or (H, W, 4) image, got shape {array.shape}"
        )
    if array.shape[0] < 1 or array.shape[1] < 1:
        raise ValueError(f"{name} expects a non-empty image, got shape {array.shape}")
    return np.asarray(array, dtype=np.float32)


def _ratio_pair(ratio: str | tuple[float, float]) -> tuple[float, float] | None:
    """Resolve a ratio name or a (w, h) pair to a positive (w, h) pair; None means free."""
    if isinstance(ratio, str):
        if ratio not in ASPECT_RATIOS:
            raise ValueError(
                f"unknown aspect ratio {ratio!r}, expected one of {sorted(ASPECT_RATIOS)}"
            )
        pair = ASPECT_RATIOS[ratio]
        return None if pair is None else (float(pair[0]), float(pair[1]))
    try:
        pair = tuple(float(value) for value in ratio)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"ratio must be a name or a (w, h) pair, got {ratio!r}") from exc
    if len(pair) != 2 or not all(math.isfinite(value) and value > 0.0 for value in pair):
        raise ValueError(f"ratio must be two positive finite numbers, got {ratio!r}")
    return pair


def crop_aspect(
    img: Image,
    ratio: str | tuple[float, float],
    anchor: tuple[float, float] = (0.5, 0.5),
) -> Image:
    """Crop img to the largest rectangle of the given aspect ratio, placed by anchor.

    ``ratio`` is a name of ``ASPECT_RATIOS`` ("free" returns a full-size copy) or a
    positive (w, h) pair. ``anchor`` is the (x, y) position of the crop window inside
    the image: 0.0 pins the left/top edge, 1.0 the right/bottom one, and (0.5, 0.5)
    centers; components are clamped to [0, 1]. RGB and RGBA float32 images in
    [0, 1] are accepted; the input is never mutated.
    """
    array = _as_float_image(img, "crop_aspect")
    pair = _ratio_pair(ratio)
    if pair is None:
        return np.ascontiguousarray(np.array(array, dtype=np.float32, copy=True))
    try:
        anchor_pair = tuple(float(value) for value in anchor)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"anchor must be an (x, y) pair of numbers, got {anchor!r}") from exc
    if len(anchor_pair) != 2 or not all(math.isfinite(value) for value in anchor_pair):
        raise ValueError(f"anchor must be an (x, y) pair of finite numbers, got {anchor!r}")
    height, width = array.shape[:2]
    target = pair[0] / pair[1]
    if width / height > target:
        crop_w = max(1, min(width, int(round(height * target))))
        crop_h = height
    else:
        crop_w = width
        crop_h = max(1, min(height, int(round(width / target))))
    anchor_x = min(max(anchor_pair[0], 0.0), 1.0)
    anchor_y = min(max(anchor_pair[1], 0.0), 1.0)
    x0 = min(width - crop_w, max(0, int(round((width - crop_w) * anchor_x))))
    y0 = min(height - crop_h, max(0, int(round((height - crop_h) * anchor_y))))
    window = array[y0 : y0 + crop_h, x0 : x0 + crop_w]
    return np.ascontiguousarray(np.array(window, dtype=np.float32, copy=True))


def crop_rect(img: Image, x: int, y: int, width: int, height: int) -> Image:
    """Crop the [x, x + width) x [y, y + height) rectangle of img, bounds-checked.

    RGB and RGBA float32 images in [0, 1] are accepted; the rectangle must lie
    entirely inside the image and be at least one pixel wide and tall. The input is
    never mutated.
    """
    array = _as_float_image(img, "crop_rect")
    values = []
    for name, value in (("x", x), ("y", y), ("width", width), ("height", height)):
        if isinstance(value, bool) or not isinstance(value, (int, np.integer)):
            raise ValueError(f"crop_rect expects an integer {name}, got {value!r}")
        values.append(int(value))
    x, y, width, height = values
    image_h, image_w = array.shape[:2]
    if width < 1 or height < 1:
        raise ValueError(f"crop_rect needs a positive size, got {width}x{height}")
    if x < 0 or y < 0 or x + width > image_w or y + height > image_h:
        raise ValueError(
            f"crop_rect rectangle ({x}, {y}, {width}, {height}) is outside the "
            f"{image_w}x{image_h} image"
        )
    window = array[y : y + height, x : x + width]
    return np.ascontiguousarray(np.array(window, dtype=np.float32, copy=True))


def resize_image(
    img: Image,
    width: int | None = None,
    height: int | None = None,
    keep_aspect: bool = True,
    resample: str = "lanczos",
) -> Image:
    """Resize img to (width, height) with Pillow, RGBA in premultiplied space.

    With ``keep_aspect=True`` (default) both dimensions given means the image is
    fitted inside the box preserving its ratio, and a single given dimension derives
    the other from the source ratio. With ``keep_aspect=False`` the image is
    stretched to exactly (width, height), a missing side keeping the source size.
    RGB is resized channel by channel in Pillow "F" (float32) mode, so no 8-bit
    quantisation sneaks in; RGBA goes premultiply -> resize -> unpremultiply through
    lattice.color, which keeps semi-transparent edges their colour with zero halo.
    The input is never mutated; the result is a fresh float32 array with the same
    channel count.
    """
    array = _as_float_image(img, "resize_image")
    if resample not in _RESAMPLING:
        raise ValueError(f"unknown resample {resample!r}, expected one of {sorted(_RESAMPLING)}")
    filter_kind = _RESAMPLING[resample]
    new_w: int | None = None
    new_h: int | None = None
    for name, value in (("width", width), ("height", height)):
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, np.integer)):
            raise ValueError(f"resize_image expects an integer {name}, got {value!r}")
        if int(value) < 1:
            raise ValueError(f"resize_image expects {name} >= 1, got {value!r}")
        if name == "width":
            new_w = int(value)
        else:
            new_h = int(value)
    if new_w is None and new_h is None:
        raise ValueError("resize_image needs at least one of width or height")
    image_h, image_w = array.shape[:2]
    if keep_aspect:
        if new_w is None:
            new_w = max(1, int(round(image_w * new_h / image_h)))
        elif new_h is None:
            new_h = max(1, int(round(image_h * new_w / image_w)))
        else:
            scale = min(new_w / image_w, new_h / image_h)
            new_w = max(1, int(round(image_w * scale)))
            new_h = max(1, int(round(image_h * scale)))
    else:
        if new_w is None:
            new_w = image_w
        if new_h is None:
            new_h = image_h
    if (new_w, new_h) == (image_w, image_h):
        return np.ascontiguousarray(np.array(array, dtype=np.float32, copy=True))
    rgba = color.is_rgba(array)
    work = color.premultiply(array) if rgba else np.clip(array, 0.0, 1.0)
    planes = [
        np.asarray(
            PILImage.fromarray(np.ascontiguousarray(work[:, :, index]), "F").resize(
                (new_w, new_h), filter_kind
            ),
            dtype=np.float32,
        )
        for index in range(work.shape[2])
    ]
    out = np.stack(planes, axis=2)
    if rgba:
        out = color.unpremultiply(out)
    else:
        # LANCZOS (and bicubic) ring past [0, 1] on sharp edges; clip the overshoot away
        # so the RGB result stays a valid float image.
        out = np.clip(out, 0.0, 1.0)
    return np.ascontiguousarray(np.asarray(out, dtype=np.float32))


__all__ = [
    "ASPECT_RATIOS",
    "crop_aspect",
    "crop_rect",
    "resize_image",
]
