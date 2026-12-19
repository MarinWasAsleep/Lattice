"""Colour conversions and image helpers shared by the whole application."""

from __future__ import annotations

import math

import numpy as np
from numba import njit
from PIL import Image as PILImage

from lattice.gamma_table import (
    GAMMA_GRID_COUNT,
    GAMMA_GRID_START,
    GAMMA_GRID_STEP,
    GAMMA_LUT,
)
from lattice.types import RGB8, RGBA8, Image, ImageRGBA, Indices, Palette

_CHUNK_BYTES = 256 * 1024 * 1024
_BYTES_PER_PALETTE_ENTRY = 16

METRIC_SRGB = 0
METRIC_LINEAR = 1
METRIC_OKLAB = 2
METRIC_LAB2000 = 3
METRIC_CODES: dict[str, int] = {
    "srgb": METRIC_SRGB,
    "linear": METRIC_LINEAR,
    "oklab": METRIC_OKLAB,
    "lab2000": METRIC_LAB2000,
}


def to_float(img: PILImage.Image) -> Image:
    """Convert any Pillow image to float32 RGB in [0, 1], compositing alpha over white."""
    if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        background = PILImage.new("RGBA", rgba.size, (255, 255, 255, 255))
        img = PILImage.alpha_composite(background, rgba).convert("RGB")
    elif img.mode != "RGB":
        img = img.convert("RGB")
    return np.ascontiguousarray(np.asarray(img, dtype=np.float32) / 255.0)


def to_rgb8(img: Image) -> RGB8:
    """Convert a float32 image in [0, 1] to uint8, rounding half up and clipping."""
    return np.floor(np.clip(img, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8)


def to_pil(rgb8: RGB8) -> PILImage.Image:
    """Wrap a uint8 RGB array in a Pillow image."""
    return PILImage.fromarray(np.ascontiguousarray(rgb8), "RGB")


_ALPHA_PIL_MODES = frozenset({"RGBA", "LA", "PA", "RGBa", "La"})


def is_rgba(img: np.ndarray) -> bool:
    """Return True when img is a (H, W, 4) array."""
    return bool(img.ndim == 3 and img.shape[2] == 4)


def _pil_min_alpha(img: PILImage.Image) -> int:
    """Return the minimum alpha (0 to 255) of a Pillow image carrying alpha.

    Pillow cannot convert ``La`` straight to RGBA, but ``LA`` keeps the alpha plane.
    Every other alpha mode, and every non-alpha mode with a ``transparency`` entry
    (tRNS chunk, palette key), converts to RGBA with the key already applied.
    """
    if img.mode == "La":
        return int(img.convert("LA").getextrema()[1][0])
    return int(img.convert("RGBA").getextrema()[3][0])


def has_transparency(img: PILImage.Image | np.ndarray) -> bool:
    """Return True when img carries at least one pixel below full opacity.

    Pillow images are inspected pixel-wise when they carry an alpha mode, or when they
    declare a ``transparency`` entry in ``img.info``: that covers palette keys and the
    tRNS chunk that RGB, L, 1 and I;16 PNGs can carry. A key that no pixel actually
    uses, or a fully opaque RGBA PNG, still returns False.

    NumPy arrays must be (H, W, 4); the alpha plane is compared against the dtype's
    full opacity (255 for uint8, 65535 for uint16, 1.0 for floats), and NaN counts as
    transparent rather than opaque.
    """
    if isinstance(img, PILImage.Image):
        if img.mode in _ALPHA_PIL_MODES or "transparency" in img.info:
            return _pil_min_alpha(img) < 255
        return False
    arr = np.asarray(img)
    if arr.ndim != 3 or arr.shape[2] != 4:
        return False
    alpha = arr[:, :, 3]
    if np.issubdtype(alpha.dtype, np.floating):
        return bool(np.any(~(alpha >= 1.0 - 1e-6)))
    if np.issubdtype(alpha.dtype, np.integer):
        return bool(np.any(alpha < np.iinfo(alpha.dtype).max))
    return False


def split_alpha(img: np.ndarray) -> tuple[Image, np.ndarray | None]:
    """Split img into a float32 (H, W, 3) RGB image and its float32 (H, W) alpha, or None."""
    if is_rgba(img):
        return (
            np.ascontiguousarray(img[:, :, :3], dtype=np.float32),
            np.ascontiguousarray(img[:, :, 3], dtype=np.float32),
        )
    return img, None


def _as_rgba_float(rgba: np.ndarray, name: str) -> np.ndarray:
    """Validate an RGBA array and return it as float32, C-contiguous.

    ``name`` is the public function name, used to build explicit error messages.
    Integer dtypes are rejected on purpose: treating a 0..255 uint8 buffer as 0..1
    would silently destroy every value, so the caller bug must fail loudly instead.
    """
    array = np.asarray(rgba)
    if array.ndim != 3 or array.shape[2] != 4:
        raise ValueError(f"{name} expects a (H, W, 4) array, got shape {array.shape}")
    if not np.issubdtype(array.dtype, np.floating):
        raise ValueError(f"{name} expects a floating-point array, got dtype {array.dtype}")
    return np.ascontiguousarray(array, dtype=np.float32)


def merge_alpha(rgb: Image, alpha: np.ndarray | None) -> Image:
    """Join a float32 (H, W, 3) image with an alpha plane into a clipped (H, W, 4) array."""
    rgb_arr = np.asarray(rgb)
    if rgb_arr.ndim != 3 or rgb_arr.shape[2] != 3:
        raise ValueError(
            f"merge_alpha expects a (H, W, 3) rgb array, got shape {rgb_arr.shape}"
        )
    if alpha is None:
        return rgb
    plane = np.asarray(alpha)
    if plane.ndim == 3 and plane.shape[2] == 1:
        plane = plane[:, :, 0]
    if plane.ndim != 2:
        raise ValueError(
            "merge_alpha expects an alpha array of shape (H, W) or (H, W, 1), "
            f"got shape {plane.shape}"
        )
    if plane.shape != rgb_arr.shape[:2]:
        raise ValueError(
            f"merge_alpha expects alpha shape {rgb_arr.shape[:2]}, got {plane.shape}"
        )
    plane_f = plane.astype(np.float32, copy=False)[:, :, None]
    merged = np.concatenate([np.asarray(rgb, dtype=np.float32), plane_f], axis=2)
    return np.ascontiguousarray(np.clip(merged, 0.0, 1.0), dtype=np.float32)


def to_float_rgba(img: PILImage.Image) -> ImageRGBA:
    """Convert any Pillow image to float32 RGBA straight alpha in [0, 1]."""
    if img.mode == "La":
        # Pillow cannot convert "La" straight to RGBA; "LA" keeps the alpha plane.
        img = img.convert("LA").convert("RGBA")
    elif img.mode != "RGBA":
        img = img.convert("RGBA")
    return np.ascontiguousarray(np.asarray(img, dtype=np.float32) / 255.0)


def to_float_auto(img: PILImage.Image) -> Image | ImageRGBA:
    """Return to_float_rgba(img) when img has transparency, else the RGB to_float(img)."""
    if has_transparency(img):
        return to_float_rgba(img)
    return to_float(img)


def to_rgba8(img: ImageRGBA) -> RGBA8:
    """Convert a float32 image in [0, 1] to uint8 RGBA, rounding half up and clipping.

    A (H, W, 3) input gets a fully opaque alpha channel; any other shape is rejected.
    """
    arr = np.asarray(img)
    if arr.ndim != 3 or arr.shape[2] not in (3, 4):
        raise ValueError(
            f"to_rgba8 expects a (H, W, 3) or (H, W, 4) array, got shape {arr.shape}"
        )
    arr = arr.astype(np.float32, copy=False)
    if arr.shape[2] == 3:
        alpha = np.full(arr.shape[:2] + (1,), 1.0, dtype=np.float32)
        arr = np.concatenate([arr, alpha], axis=2)
    return np.floor(np.clip(arr, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8)


def to_pil_rgba(rgba8: RGBA8) -> PILImage.Image:
    """Wrap a uint8 RGBA array in a Pillow image, rejecting any other shape."""
    if rgba8.ndim != 3 or rgba8.shape[2] != 4:
        raise ValueError(f"to_pil_rgba expects a (H, W, 4) array, got shape {rgba8.shape}")
    return PILImage.fromarray(np.ascontiguousarray(rgba8), "RGBA")


def to_pil_auto(img8: RGB8 | RGBA8) -> PILImage.Image:
    """Wrap a uint8 array in a Pillow image: RGBA when it has 4 channels, RGB otherwise."""
    if is_rgba(img8):
        return to_pil_rgba(img8)
    return to_pil(img8)


def premultiply(rgba: ImageRGBA) -> ImageRGBA:
    """Return a clipped copy of rgba with RGB multiplied by alpha (premultiplied alpha).

    Pixels whose alpha is zero or NaN get a zero RGB, so a NaN colour stored under a
    fully transparent pixel never leaks into the premultiplied buffer; a NaN alpha is
    normalised to zero, i.e. invisible.
    """
    arr = np.clip(_as_rgba_float(rgba, "premultiply"), 0.0, 1.0)
    out = arr.copy()
    alpha = arr[:, :, 3:4]
    visible = alpha > 0.0
    out[:, :, :3] = np.where(visible, arr[:, :, :3] * alpha, np.float32(0.0))
    out[:, :, 3:4] = np.nan_to_num(alpha, nan=0.0)
    return np.ascontiguousarray(out, dtype=np.float32)


def unpremultiply(rgba_pre: ImageRGBA, eps: float = 1e-6) -> ImageRGBA:
    """Divide premultiplied RGB by alpha; pixels with alpha <= eps become (0, 0, 0, 0).

    ``eps`` must be finite and non-negative. NaN alpha is treated as fully transparent
    and NaN RGB as zero colour, so no NaN ever reaches the output.
    """
    if not math.isfinite(eps) or eps < 0.0:
        raise ValueError(f"unpremultiply expects a finite eps >= 0, got {eps!r}")
    arr = _as_rgba_float(rgba_pre, "unpremultiply")
    alpha = np.clip(np.nan_to_num(arr[:, :, 3], nan=0.0), 0.0, 1.0)
    visible = alpha > eps
    rgb = np.zeros(arr.shape[:2] + (3,), dtype=np.float32)
    rgb_pre = np.nan_to_num(arr[:, :, :3], nan=0.0)
    rgb[visible] = np.clip(rgb_pre[visible] / alpha[visible, None], 0.0, 1.0)
    out_alpha = np.where(visible, alpha, 0.0).astype(np.float32)
    return np.ascontiguousarray(
        np.concatenate([rgb, out_alpha[:, :, None]], axis=2), dtype=np.float32
    )


def flatten_rgba(rgba: ImageRGBA, bg: tuple[float, float, float] = (1.0, 1.0, 1.0)) -> Image:
    """Alpha-composite straight RGBA over a uniform RGB background, as float32 (H, W, 3)."""
    arr = _as_rgba_float(rgba, "flatten_rgba")
    alpha = np.clip(arr[:, :, 3:4], 0.0, 1.0)
    rgb = np.clip(arr[:, :, :3], 0.0, 1.0)
    background = np.array(bg, dtype=np.float32).reshape(1, 1, 3)
    out = rgb * alpha + background * (1.0 - alpha)
    return np.ascontiguousarray(np.clip(out, 0.0, 1.0), dtype=np.float32)


def luminance(img: Image) -> np.ndarray:
    """Return the sRGB luminance of every pixel as a float32 (H, W) array."""
    return (0.2126 * img[:, :, 0] + 0.7152 * img[:, :, 1] + 0.0722 * img[:, :, 2]).astype(
        np.float32
    )


def validate_lab2000_weights(
    lab2000_weights: tuple[float, float, float] = (1.0, 1.0, 1.0),
) -> tuple[float, float, float]:
    """Validate a (kL, kC, kH) CIEDE2000 weight triple and return it as a float tuple.

    Every weight must be finite and strictly positive: a zero or negative weight
    would divide by zero inside the CIEDE2000 terms. The default (1.0, 1.0, 1.0)
    is the plain CIEDE2000 distance.
    """
    try:
        weights = tuple(float(weight) for weight in lab2000_weights)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"lab2000_weights must be three finite positive numbers, got {lab2000_weights!r}"
        ) from exc
    if len(weights) != 3 or not all(math.isfinite(w) and w > 0.0 for w in weights):
        raise ValueError(
            f"lab2000_weights must be three finite positive numbers, got {lab2000_weights!r}"
        )
    return weights


def nearest_index(
    img: Image,
    palette: Palette,
    metric: str = "srgb",
    lab2000_weights: tuple[float, float, float] = (1.0, 1.0, 1.0),
) -> Indices:
    """Return the index of the closest palette colour for every pixel, under metric.

    ``lab2000_weights`` is a (kL, kC, kH) triple that scales the CIEDE2000 terms when
    metric is "lab2000"; every other metric ignores it. The default (1.0, 1.0, 1.0)
    is the standard distance and is bit-identical to not passing the argument.
    """
    code = metric_code(metric)
    if code == METRIC_SRGB:
        return _nearest_euclidean(img, palette)
    work = to_working_space(img, code)
    converted = to_working_space(palette, code)
    if code == METRIC_LAB2000:
        kl, kc, kh = validate_lab2000_weights(lab2000_weights)
        return _nearest_lab2000(work, converted, kl, kc, kh)
    return _nearest_euclidean(work, converted)


def _nearest_euclidean(img: Image, palette: Palette) -> Indices:
    """Return the index of the closest palette colour by squared euclidean distance."""
    height, width = img.shape[:2]
    flat = np.ascontiguousarray(img, dtype=np.float32).reshape(-1, 3)
    k = palette.shape[0]
    step = max(1, _CHUNK_BYTES // (k * _BYTES_PER_PALETTE_ENTRY))
    out = np.empty(flat.shape[0], dtype=np.int32)
    for start in range(0, flat.shape[0], step):
        chunk = flat[start : start + step]
        diff = chunk[:, None, :] - palette[None, :, :]
        dist = np.einsum("ijk,ijk->ij", diff, diff)
        out[start : start + step] = np.argmin(dist, axis=1)
    return out.reshape(height, width)


def metric_code(metric: str | int) -> int:
    """Return the kernel code of a colour metric name, or pass an int code through."""
    if isinstance(metric, int):
        if metric not in METRIC_CODES.values():
            raise ValueError(f"unknown colour metric code: {metric}")
        return metric
    try:
        return METRIC_CODES[metric]
    except KeyError as exc:
        raise ValueError(f"unknown colour metric: {metric!r}") from exc


def to_working_space(img: Image, metric: str | int) -> Image:
    """Convert an sRGB image or palette to the space the metric compares in."""
    code = metric_code(metric)
    values = np.asarray(img, dtype=np.float32)
    if code == METRIC_SRGB:
        return np.ascontiguousarray(values)
    if code == METRIC_LINEAR:
        return srgb_to_linear(values)
    if code == METRIC_OKLAB:
        return srgb_to_oklab(values)
    return srgb_to_lab(values)


def srgb_to_oklab(img: Image) -> Image:
    """Convert sRGB values in [0, 1] to Oklab (Ottosson's matrices, no axis scaling)."""
    linear = srgb_to_linear(img)
    red, green, blue = linear[..., 0], linear[..., 1], linear[..., 2]
    long_ = np.float32(0.4122214708) * red + np.float32(0.5363325363) * green
    long_ = long_ + np.float32(0.0514459929) * blue
    medium = np.float32(0.2119034982) * red + np.float32(0.6806995451) * green
    medium = medium + np.float32(0.1073969566) * blue
    short = np.float32(0.0883024619) * red + np.float32(0.2817188376) * green
    short = short + np.float32(0.6299787005) * blue
    l_root, m_root, s_root = np.cbrt(long_), np.cbrt(medium), np.cbrt(short)
    lightness = np.float32(0.2104542553) * l_root + np.float32(0.7936177850) * m_root
    lightness = lightness - np.float32(0.0040720468) * s_root
    axis_a = np.float32(1.9779984951) * l_root - np.float32(2.4285922050) * m_root
    axis_a = axis_a + np.float32(0.4505937099) * s_root
    axis_b = np.float32(0.0259040371) * l_root + np.float32(0.7827717662) * m_root
    axis_b = axis_b - np.float32(0.8086757660) * s_root
    return np.ascontiguousarray(np.stack([lightness, axis_a, axis_b], axis=-1), dtype=np.float32)


def srgb_to_lab(img: Image) -> Image:
    """Convert sRGB values in [0, 1] to CIELAB under the D65 white point."""
    linear = srgb_to_linear(img)
    red, green, blue = linear[..., 0], linear[..., 1], linear[..., 2]
    x = np.float32(0.4124564) * red + np.float32(0.3575761) * green
    x = x + np.float32(0.1804375) * blue
    y = np.float32(0.2126729) * red + np.float32(0.7151522) * green
    y = y + np.float32(0.0721750) * blue
    z = np.float32(0.0193339) * red + np.float32(0.1191920) * green
    z = z + np.float32(0.9503041) * blue
    fx = _lab_curve(x / np.float32(0.95047))
    fy = _lab_curve(y)
    fz = _lab_curve(z / np.float32(1.08883))
    lightness = np.float32(116.0) * fy - np.float32(16.0)
    axis_a = np.float32(500.0) * (fx - fy)
    axis_b = np.float32(200.0) * (fy - fz)
    return np.ascontiguousarray(np.stack([lightness, axis_a, axis_b], axis=-1), dtype=np.float32)


def _lab_curve(values: np.ndarray) -> np.ndarray:
    """Apply the CIELAB companding function to normalised tristimulus values."""
    delta = np.float32(6.0 / 29.0)
    linear = values / (np.float32(3.0) * delta * delta) + np.float32(4.0 / 29.0)
    return np.where(values > delta**3, np.cbrt(values), linear)


@njit(cache=True)
def _ciede2000(
    lab1: np.ndarray, lab2: np.ndarray, kl: float = 1.0, kc: float = 1.0, kh: float = 1.0
) -> float:
    """Return the CIEDE2000 colour difference between two CIELAB triples.

    ``kl``, ``kc`` and ``kh`` are the perceptual weights of the lightness, chroma
    and hue terms (each term is ``delta / (k * S)``). The defaults 1.0 give the
    standard CIEDE2000 and are bit-identical to the unweighted formula, because
    ``1.0 * s == s`` exactly in floating point.
    """
    l1, a1, b1 = lab1[0], lab1[1], lab1[2]
    l2, a2, b2 = lab2[0], lab2[1], lab2[2]
    c1 = np.sqrt(a1 * a1 + b1 * b1)
    c2 = np.sqrt(a2 * a2 + b2 * b2)
    c_bar = (c1 + c2) / 2.0
    c_bar7 = c_bar**7
    g = 0.5 * (1.0 - np.sqrt(c_bar7 / (c_bar7 + 25.0**7)))
    a1p = (1.0 + g) * a1
    a2p = (1.0 + g) * a2
    c1p = np.sqrt(a1p * a1p + b1 * b1)
    c2p = np.sqrt(a2p * a2p + b2 * b2)
    h1p = _hue_degrees(b1, a1p)
    h2p = _hue_degrees(b2, a2p)
    delta_l = l2 - l1
    delta_c = c2p - c1p
    if c1p * c2p == 0.0:
        delta_h_angle = 0.0
    else:
        delta_h_angle = h2p - h1p
        if delta_h_angle > 180.0:
            delta_h_angle -= 360.0
        elif delta_h_angle < -180.0:
            delta_h_angle += 360.0
    delta_h = 2.0 * np.sqrt(c1p * c2p) * np.sin(np.radians(delta_h_angle) / 2.0)
    l_bar = (l1 + l2) / 2.0
    c_bar_p = (c1p + c2p) / 2.0
    if c1p * c2p == 0.0:
        h_bar = h1p + h2p
    else:
        h_bar = (h1p + h2p) / 2.0
        if abs(h1p - h2p) > 180.0:
            if h1p + h2p < 360.0:
                h_bar += 180.0
            else:
                h_bar -= 180.0
    t = (
        1.0
        - 0.17 * np.cos(np.radians(h_bar - 30.0))
        + 0.24 * np.cos(np.radians(2.0 * h_bar))
        + 0.32 * np.cos(np.radians(3.0 * h_bar + 6.0))
        - 0.20 * np.cos(np.radians(4.0 * h_bar - 63.0))
    )
    delta_theta = 30.0 * np.exp(-(((h_bar - 275.0) / 25.0) ** 2))
    c_bar_p7 = c_bar_p**7
    r_c = 2.0 * np.sqrt(c_bar_p7 / (c_bar_p7 + 25.0**7))
    l_offset = (l_bar - 50.0) ** 2
    s_l = 1.0 + (0.015 * l_offset) / np.sqrt(20.0 + l_offset)
    s_c = 1.0 + 0.045 * c_bar_p
    s_h = 1.0 + 0.015 * c_bar_p * t
    r_t = -np.sin(np.radians(2.0 * delta_theta)) * r_c
    term_l = delta_l / (kl * s_l)
    term_c = delta_c / (kc * s_c)
    term_h = delta_h / (kh * s_h)
    return np.sqrt(term_l * term_l + term_c * term_c + term_h * term_h + r_t * term_c * term_h)


@njit(cache=True)
def _hue_degrees(b: float, a: float) -> float:
    """Return the hue angle in degrees, in [0, 360), and 0 when the chroma is zero."""
    if a == 0.0 and b == 0.0:
        return 0.0
    angle = np.degrees(np.arctan2(b, a))
    if angle < 0.0:
        angle += 360.0
    return angle


@njit(cache=True)
def _nearest_lab2000(
    lab_img: np.ndarray,
    palette_lab: np.ndarray,
    kl: float = 1.0,
    kc: float = 1.0,
    kh: float = 1.0,
) -> np.ndarray:
    """Return the CIEDE2000-nearest palette index for every pixel of a CIELAB image.

    ``kl``, ``kc`` and ``kh`` weight the lightness, chroma and hue terms of the
    distance; the defaults 1.0 are the standard CIEDE2000.
    """
    height, width = lab_img.shape[0], lab_img.shape[1]
    out = np.empty((height, width), dtype=np.int32)
    for y in range(height):
        for x in range(width):
            best = 0
            best_distance = np.inf
            for index in range(palette_lab.shape[0]):
                distance = _ciede2000(lab_img[y, x], palette_lab[index], kl, kc, kh)
                if distance < best_distance:
                    best_distance = distance
                    best = index
            out[y, x] = best
    return out


def apply_palette(idx: Indices, palette: Palette) -> Image:
    """Map palette indices back to float32 colours."""
    return np.ascontiguousarray(palette[idx])


def adjust(
    img: Image, brightness: float, contrast: float, gamma: float, saturation: float = 0.0
) -> Image:
    """Apply gamma, contrast around 0.5, brightness and saturation, clipping to [0, 1]."""
    out = np.clip(img, 0.0, 1.0).astype(np.float32)
    if gamma != 1.0:
        # Discrete 8-bit curve from the committed table (see gamma_table.py):
        # index the grid, never call libm: so the render is bit-identical on
        # every platform. A gamma outside the grid clamps to the nearest curve.
        gi = int(round((float(gamma) - GAMMA_GRID_START) / GAMMA_GRID_STEP))
        gi = min(max(gi, 0), GAMMA_GRID_COUNT - 1)
        lut = np.asarray(GAMMA_LUT[gi], dtype=np.float32) / 255.0
        levels = np.clip(np.round(out * 255.0), 0, 255).astype(np.intp)
        out = lut[levels]
    if contrast != 0.0:
        out = (out - 0.5) * np.float32(1.0 + contrast) + 0.5
    if brightness != 0.0:
        out = out + np.float32(brightness)
    out = np.clip(out, 0.0, 1.0).astype(np.float32)
    if saturation != 0.0:
        out = _saturate(out, saturation)
    return np.ascontiguousarray(np.clip(out, 0.0, 1.0).astype(np.float32))


def srgb_to_linear(img: Image) -> Image:
    """Decode sRGB-encoded values in [0, 1] to linear light with the exact transfer function."""
    values = np.clip(np.asarray(img, dtype=np.float32), 0.0, 1.0)
    low = values / np.float32(12.92)
    high = np.power((values + np.float32(0.055)) / np.float32(1.055), np.float32(2.4))
    return np.ascontiguousarray(np.where(values <= 0.04045, low, high), dtype=np.float32)


def linear_to_srgb(img: Image) -> Image:
    """Encode linear-light values in [0, 1] back to sRGB with the exact transfer function."""
    values = np.clip(np.asarray(img, dtype=np.float32), 0.0, 1.0)
    low = values * np.float32(12.92)
    high = np.float32(1.055) * np.power(values, np.float32(1.0 / 2.4)) - np.float32(0.055)
    return np.ascontiguousarray(np.where(values <= 0.0031308, low, high), dtype=np.float32)


def _saturate(img: Image, saturation: float) -> Image:
    """Scale every pixel's chroma away from its luminance in linear light.

    ``saturation = -1`` collapses to grey, ``0`` is the identity and ``1`` doubles the
    distance to the luminance. The chroma is scaled rather than normalised so that the
    control stays smooth on nearly grey pixels.
    """
    linear = srgb_to_linear(img)
    lum = (
        np.float32(0.2126) * linear[:, :, 0]
        + np.float32(0.7152) * linear[:, :, 1]
        + np.float32(0.0722) * linear[:, :, 2]
    )[:, :, None]
    scaled = lum + (linear - lum) * np.float32(1.0 + saturation)
    return linear_to_srgb(scaled)


def fit_to_palette(img: Image, palette: Image) -> Image:
    """Map the image's tonal range onto the palette's, so every palette colour can be used.

    A palette is a *gamut*, and many real ones do not reach black or white: the Game Boy's
    brightest green sits at a luma of 0.661. Quantising a normal photograph to it clipped
    40.8% of the pixels onto that one colour, so the palette's two mid greens were never
    selected and the subject vanished. Mapping the source's own [min, max] onto the
    palette's [min, max] makes every colour reachable again.
    """
    out = np.array(img, dtype=np.float32, copy=True)
    source = np.clip(out, 0.0, 1.0)
    bottom = float(source.min())
    top = float(source.max())
    if top <= bottom:
        return np.ascontiguousarray(source, dtype=np.float32)
    target = np.clip(np.asarray(palette, dtype=np.float32), 0.0, 1.0)
    low, high = float(target.min()), float(target.max())
    if high <= low:
        return np.ascontiguousarray(source, dtype=np.float32)
    out = (source - bottom) / (top - bottom) * (high - low) + low
    return np.ascontiguousarray(np.clip(out, 0.0, 1.0), dtype=np.float32)


def auto_levels(img: Image, low: float = 0.5, high: float = 99.5) -> Image:
    """Stretch each channel between its low and high percentiles, clipping to [0, 1]."""
    out = np.array(img, dtype=np.float32, copy=True)
    for channel in range(3):
        plane = out[:, :, channel]
        bottom, top = np.percentile(plane, [low, high])
        if top > bottom:
            out[:, :, channel] = (plane - bottom) / (top - bottom)
    return np.ascontiguousarray(np.clip(out, 0.0, 1.0), dtype=np.float32)


def levels(img: Image, black_point: float = 0.0, white_point: float = 1.0) -> Image:
    """Stretch the [black_point, white_point] window of an RGB image onto [0, 1].

    Values at or below ``black_point`` become 0, values at or above ``white_point``
    become 1, and the range in between is linearly remapped and clipped to [0, 1].
    Only the exact default window (0.0, 1.0) is a strict no-op: the input is
    returned intact, bit-identical, without any arithmetic; any other window remaps
    for real, even a wider one. A degenerate window
    (``white_point <= black_point + 1e-6``) thresholds instead of dividing: pixels
    strictly above ``black_point`` become 1 and the rest 0, so no division by zero
    and no NaN can ever appear. Only (H, W, 3) RGB images are accepted; an alpha
    plane is the caller's business (the pipeline applies levels on the RGB planes).
    """
    array = np.asarray(img)
    if array.ndim != 3 or array.shape[2] != 3:
        raise ValueError(f"levels expects a (H, W, 3) image, got shape {array.shape}")
    black = float(black_point)
    white = float(white_point)
    if not (math.isfinite(black) and math.isfinite(white)):
        raise ValueError(
            f"levels expects finite black_point and white_point, "
            f"got ({black_point!r}, {white_point!r})"
        )
    values = np.asarray(array, dtype=np.float32)
    if black == 0.0 and white == 1.0:
        return values
    clipped = np.clip(values, 0.0, 1.0)
    if white <= black + 1e-6:
        return np.ascontiguousarray((clipped > black).astype(np.float32))
    out = (clipped - np.float32(black)) / np.float32(white - black)
    return np.ascontiguousarray(np.clip(out, 0.0, 1.0), dtype=np.float32)


def mix_bw(img: Image, weights: tuple[float, float, float]) -> Image:
    """Mix an RGB image into grey with raw weights, replicated on the three channels.

    The grey value is ``clip(w_r * R + w_g * G + w_b * B, 0, 1)``: the weights are
    applied directly and are NEVER normalised by their sum, so a filter like
    (0.7, 0.25, 0.05) keeps its colour cast and a dramatic mix like (1.2, -0.1, -0.1)
    can push the sum out of range and clip, exactly like Photoshop's Channel Mixer
    or DitherTONE's. Only (H, W, 3) RGB images are accepted.
    """
    array = np.asarray(img)
    if array.ndim != 3 or array.shape[2] != 3:
        raise ValueError(f"mix_bw expects a (H, W, 3) image, got shape {array.shape}")
    try:
        w = tuple(float(weight) for weight in weights)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"mix_bw expects three finite weights, got {weights!r}") from exc
    if len(w) != 3 or not all(math.isfinite(weight) for weight in w):
        raise ValueError(f"mix_bw expects three finite weights, got {weights!r}")
    values = np.clip(np.asarray(array, dtype=np.float32), 0.0, 1.0)
    grey = (
        np.float32(w[0]) * values[:, :, 0]
        + np.float32(w[1]) * values[:, :, 1]
        + np.float32(w[2]) * values[:, :, 2]
    )
    grey = np.clip(grey, 0.0, 1.0)[:, :, None]
    return np.ascontiguousarray(np.repeat(grey, 3, axis=2), dtype=np.float32)


def _gaussian_kernel(sigma: float) -> np.ndarray:
    """Return the normalised 1-D Gaussian kernel for a strictly positive sigma."""
    radius = max(1, int(np.ceil(3.0 * float(sigma))))
    offsets = np.arange(-radius, radius + 1, dtype=np.float32)
    kernel = np.exp(-0.5 * (offsets / np.float32(sigma)) ** 2)
    return kernel / kernel.sum()


def gaussian_blur(img: Image, sigma: float) -> Image:
    """Blur img with a separable Gaussian of the given sigma; sigma <= 0 is a no-op."""
    if is_rgba(img):
        return gaussian_blur_rgba(img, sigma)
    if sigma <= 0.0:
        return np.ascontiguousarray(img, dtype=np.float32)
    kernel = _gaussian_kernel(sigma)
    return _convolve_axis(_convolve_axis(img, kernel, 0), kernel, 1)


def _convolve_axis(img: Image, kernel: np.ndarray, axis: int) -> Image:
    """Convolve img along one axis with a 1-D kernel, replicating the edges."""
    radius = kernel.shape[0] // 2
    padding = [(0, 0)] * img.ndim
    padding[axis] = (radius, radius)
    padded = np.pad(np.asarray(img, dtype=np.float32), padding, mode="edge")
    out = np.zeros(img.shape, dtype=np.float32)
    for index, weight in enumerate(kernel):
        window = [slice(None)] * img.ndim
        window[axis] = slice(index, index + img.shape[axis])
        out += weight * padded[tuple(window)]
    return np.ascontiguousarray(out, dtype=np.float32)


def gaussian_blur_rgba(rgba: ImageRGBA, sigma: float) -> ImageRGBA:
    """Blur RGBA in premultiplied space, so semi-transparent edges keep their colour.

    ``sigma <= 0`` returns a fresh float32 copy of the input, which is never mutated.
    """
    arr = _as_rgba_float(rgba, "gaussian_blur_rgba")
    if sigma <= 0.0:
        return arr.copy()
    kernel = _gaussian_kernel(sigma)
    pre = premultiply(arr)
    return unpremultiply(_convolve_axis(_convolve_axis(pre, kernel, 0), kernel, 1))


def downscale(img: Image, factor: int) -> Image:
    """Average factor x factor blocks, replicating the edge when the size is not divisible."""
    if is_rgba(img):
        return downscale_rgba(img, factor)
    if factor <= 1:
        return np.ascontiguousarray(img, dtype=np.float32)
    height, width = img.shape[:2]
    pad_y = (-height) % factor
    pad_x = (-width) % factor
    work = img
    if pad_y or pad_x:
        work = np.pad(work, ((0, pad_y), (0, pad_x), (0, 0)), mode="edge")
    out_h = work.shape[0] // factor
    out_w = work.shape[1] // factor
    blocks = work.reshape(out_h, factor, out_w, factor, 3)
    return np.ascontiguousarray(blocks.mean(axis=(1, 3), dtype=np.float32))


def downscale_rgba(rgba: ImageRGBA, factor: int) -> ImageRGBA:
    """Average factor x factor RGBA blocks in premultiplied space, without dark or light halo.

    ``factor <= 1`` returns a fresh float32 copy of the input, which is never mutated.
    """
    arr = _as_rgba_float(rgba, "downscale_rgba")
    if factor <= 1:
        return arr.copy()
    work = premultiply(arr)
    height, width = work.shape[:2]
    pad_y = (-height) % factor
    pad_x = (-width) % factor
    if pad_y or pad_x:
        work = np.pad(work, ((0, pad_y), (0, pad_x), (0, 0)), mode="edge")
    out_h = work.shape[0] // factor
    out_w = work.shape[1] // factor
    blocks = work.reshape(out_h, factor, out_w, factor, 4)
    return unpremultiply(np.ascontiguousarray(blocks.mean(axis=(1, 3), dtype=np.float32)))


def upscale_nearest(img: Image, factor: int, shape: tuple[int, int]) -> Image:
    """Repeat every pixel factor times, then crop to shape."""
    if factor <= 1:
        return np.ascontiguousarray(img[: shape[0], : shape[1]], dtype=np.float32)
    out = np.repeat(np.repeat(img, factor, axis=0), factor, axis=1)
    return np.ascontiguousarray(out[: shape[0], : shape[1]], dtype=np.float32)


@njit(cache=True)
def nearest_index_px(
    r: float,
    g: float,
    b: float,
    palette: np.ndarray,
    metric: int = 0,
    kl: float = 1.0,
    kc: float = 1.0,
    kh: float = 1.0,
) -> int:
    """Return the index of the palette colour closest to (r, g, b); numba kernel.

    The pixel and the palette are expected in the working space of the metric: squared
    euclidean distance for codes 0 to 2, CIEDE2000 on CIELAB for code 3. For code 3,
    ``kl``, ``kc`` and ``kh`` weight the CIEDE2000 terms and default to the standard
    1.0 triple, so the existing five-argument calls compile and run unchanged.
    """
    best = 0
    best_dist = np.inf
    if metric == 3:
        lab = np.empty(3, dtype=np.float64)
        lab[0], lab[1], lab[2] = r, g, b
        for i in range(palette.shape[0]):
            dist = _ciede2000(lab, palette[i], kl, kc, kh)
            if dist < best_dist:
                best_dist = dist
                best = i
        return best
    for i in range(palette.shape[0]):
        dr = r - palette[i, 0]
        dg = g - palette[i, 1]
        db = b - palette[i, 2]
        dist = dr * dr + dg * dg + db * db
        if dist < best_dist:
            best_dist = dist
            best = i
    return best
