"""Tone effects: gaussian blur, unsharp sharpen, glow, gaussian noise and posterize."""

from __future__ import annotations

import math

import numpy as np

from lattice import color
from lattice.registry import register_effect
from lattice.types import Image, ParamSpec

# Radius is the gaussian sigma in full-resolution pixels (it was radius / 3 before, which left
# the bottom third of each range invisible).
_BLUR_PARAMS = (ParamSpec("radius", "Radius", "float", 0.0, 0.0, 20.0, 0.25, unit="px"),)

_SHARPEN_PARAMS = (
    ParamSpec("amount", "Amount", "float", 1.0, 0.0, 3.0, 0.05),
    ParamSpec("radius", "Radius", "float", 0.5, 0.3, 6.0, 0.1, unit="px"),
)

_GLOW_PARAMS = (
    ParamSpec("threshold", "Threshold", "float", 0.7, 0.0, 1.0, 0.01),
    ParamSpec("radius", "Radius", "float", 3.3, 0.5, 20.0, 0.1, unit="px"),
    ParamSpec("intensity", "Intensity", "float", 1.0, 0.0, 3.0, 0.05),
)

_NOISE_PARAMS = (
    ParamSpec("amount", "Amount", "float", 0.1, 0.0, 1.0, 0.01),
    ParamSpec("monochrome", "Monochrome", "bool", True),
)

_POSTERIZE_PARAMS = (ParamSpec("levels", "Levels", "int", 4, 2, 32, 1),)

_NOISE_SCALE = 0.5


def _as_float(img: Image) -> np.ndarray:
    """Return the image as a fresh float32 array without touching the input."""
    return np.array(img, dtype=np.float32, copy=True)


# A pixel this faint is a hole: it carries no ink, so no effect may paint there.
_ALPHA_EPS = 1e-4


def _gaussian_kernel(sigma: float) -> np.ndarray:
    """Return a normalised 1-D gaussian kernel of radius ceil(3 * sigma)."""
    radius = max(1, int(math.ceil(3.0 * sigma)))
    offsets = np.arange(-radius, radius + 1, dtype=np.float32)
    kernel = np.exp(-(offsets * offsets) / np.float32(2.0 * sigma * sigma))
    return (kernel / kernel.sum()).astype(np.float32)


def _blur_axis(data: np.ndarray, kernel: np.ndarray, axis: int) -> np.ndarray:
    """Convolve data along one axis with kernel, replicating the edge samples."""
    radius = kernel.size // 2
    pad = [(0, 0)] * data.ndim
    pad[axis] = (radius, radius)
    padded = np.pad(data, pad, mode="edge")
    length = data.shape[axis]
    out = np.zeros(data.shape, dtype=np.float32)
    for index, weight in enumerate(kernel):
        window = [slice(None)] * data.ndim
        window[axis] = slice(index, index + length)
        out += np.float32(weight) * padded[tuple(window)]
    return out


def _gaussian_blur(img: Image, sigma: float) -> Image:
    """Blur a float32 image with a separable gaussian kernel and replicated edges."""
    data = _as_float(img)
    if not sigma > 0.0:
        return data
    kernel = _gaussian_kernel(float(sigma))
    blurred = _blur_axis(data, kernel, 0)
    blurred = _blur_axis(blurred, kernel, 1)
    return np.clip(blurred, 0.0, 1.0).astype(np.float32)


def _has_alpha(img: Image) -> bool:
    """Return True when img carries four channels, its last one being straight alpha."""
    return color.is_rgba(np.asarray(img))


def _gaussian_blur_rgba(img: Image, sigma: float) -> Image:
    """Blur an RGBA image through premultiplied alpha, so no edge darkens.

    Mixing the premultiplied planes averages colour and coverage in one pass; dividing
    back by the blurred alpha then gives a soft edge whose colour is the average of the
    covering pixels, never that average dragged down by the empty pixels around them.
    """
    data = _as_float(img)
    if not sigma > 0.0:
        return data
    return color.unpremultiply(_gaussian_blur(color.premultiply(data), sigma))


def _without_holes(rgb: np.ndarray, alpha: np.ndarray) -> np.ndarray:
    """Return a copy of rgb with the colour hidden under transparent pixels zeroed."""
    out = np.array(rgb, dtype=np.float32, copy=True)
    out[alpha <= _ALPHA_EPS] = 0.0
    return out


def _sigma(radius: object) -> float:
    """Return the gaussian sigma for a user-facing radius (they are the same number)."""
    return max(0.0, float(radius))


@register_effect("gaussian_blur", "Gaussian blur", _BLUR_PARAMS, starter={"radius": 3.0})
def gaussian_blur(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Blur the image with a gaussian kernel whose sigma is radius.

    On RGBA the blur runs on premultiplied planes, so a soft edge keeps the colour of
    the pixels that covered it instead of fading through black.
    """
    sigma = _sigma(params.get("radius", 0.0))
    if _has_alpha(img):
        return _gaussian_blur_rgba(img, sigma)
    return _gaussian_blur(img, sigma)


gaussian_blur._supports_rgba = True


@register_effect("sharpen", "Sharpen", _SHARPEN_PARAMS, starter={"amount": 1.5, "radius": 1.0})
def sharpen(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Sharpen the image with an unsharp mask of the given amount and radius.

    On RGBA only the colour is accentuated: the alpha plane comes out untouched and the
    halo is read from a premultiplied blur, so the edge gain never rings black or white
    around the silhouette.
    """
    amount = float(params.get("amount", 1.0))
    data = _as_float(img)
    if amount <= 0.0:
        return data
    radius = _sigma(params.get("radius", 0.5))
    if _has_alpha(data):
        rgb, alpha = color.split_alpha(data)
        assert alpha is not None
        blurred = color.unpremultiply(_gaussian_blur(color.premultiply(data), radius))
        sharpened = rgb + np.float32(amount) * (rgb - blurred[:, :, :3])
        return color.merge_alpha(_without_holes(np.clip(sharpened, 0.0, 1.0), alpha), alpha)
    blurred = _gaussian_blur(data, radius)
    sharpened = data + np.float32(amount) * (data - blurred)
    return np.clip(sharpened, 0.0, 1.0).astype(np.float32)


sharpen._supports_rgba = True


@register_effect(
    "glow", "Glow", _GLOW_PARAMS, starter={"threshold": 0.45, "radius": 6.0, "intensity": 1.5}
)
def glow(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Add a screen-blended bloom built from the bright pass of the image.

    On RGBA the bloom is energy the frame emits: a transparent pixel emits nothing, the
    halo spreads in premultiplied space, and the light that lands where nothing was
    painted raises the alpha. A bright subject on a transparent background therefore
    gets a real, semi-transparent halo instead of a grey or black fringe.
    """
    threshold = float(params.get("threshold", 0.7))
    intensity = float(params.get("intensity", 1.0))
    data = _as_float(img)
    if intensity <= 0.0:
        return data
    span = max(1.0 - threshold, 1e-6)
    sigma = _sigma(params.get("radius", 3.3))
    if _has_alpha(data):
        rgb, alpha = color.split_alpha(data)
        assert alpha is not None
        cover = alpha[:, :, None]
        bright = np.clip((rgb - np.float32(threshold)) / np.float32(span), 0.0, 1.0) * cover
        layer = np.clip(np.float32(intensity) * _gaussian_blur(bright, sigma), 0.0, 1.0)
        glow_alpha = np.max(layer, axis=2)
        out_alpha = np.clip(alpha + glow_alpha * (1.0 - alpha), 0.0, 1.0)
        rgb_pre_in = rgb * cover
        rgb_pre_out = rgb_pre_in + layer * (1.0 - rgb_pre_in)
        return color.unpremultiply(
            np.concatenate([rgb_pre_out, out_alpha[:, :, None]], axis=2)
        )
    bright = np.clip((data - np.float32(threshold)) / np.float32(span), 0.0, 1.0)
    halo = _gaussian_blur(bright, sigma)
    layer = np.clip(np.float32(intensity) * halo, 0.0, 1.0)
    screened = 1.0 - (1.0 - data) * (1.0 - layer)
    return np.clip(screened, 0.0, 1.0).astype(np.float32)


glow._supports_rgba = True


@register_effect(
    "noise", "Noise", _NOISE_PARAMS, starter={"amount": 0.2, "monochrome": True}
)
def noise(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Add gaussian noise of standard deviation amount / 2, shared or per channel.

    On RGBA the grain only lands on the colour: the alpha plane is preserved as is and
    a fully transparent pixel stays a hole, with no grain floating in the void.
    """
    amount = float(params.get("amount", 0.1))
    data = _as_float(img)
    if amount <= 0.0:
        return data
    if _has_alpha(data):
        rgb, alpha = color.split_alpha(data)
        assert alpha is not None
        shape = rgb.shape[:2] + ((1,) if bool(params.get("monochrome", True)) else (3,))
        delta = rng.standard_normal(shape).astype(np.float32) * np.float32(amount * _NOISE_SCALE)
        grain = np.clip(rgb + delta, 0.0, 1.0)
        return color.merge_alpha(_without_holes(grain, alpha), alpha)
    channels = data.shape[2] if data.ndim == 3 else 1
    shape = data.shape[:2] + ((1,) if bool(params.get("monochrome", True)) else (channels,))
    delta = rng.standard_normal(shape).astype(np.float32) * np.float32(amount * _NOISE_SCALE)
    return np.clip(data + delta, 0.0, 1.0).astype(np.float32)


noise._supports_rgba = True


@register_effect("posterize", "Posterize", _POSTERIZE_PARAMS, starter={"levels": 4})
def posterize(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Quantise every channel to at most `levels` evenly spaced values in [0, 1].

    On RGBA only the colour is quantised: the alpha plane keeps its continuous values,
    so a cut-out keeps its soft edge, and no tone appears under a transparent pixel.
    """
    levels = max(2, int(params.get("levels", 4)))
    data = _as_float(img)
    step = np.float32(levels - 1)
    if _has_alpha(data):
        rgb, alpha = color.split_alpha(data)
        assert alpha is not None
        quantised = np.floor(rgb * step + np.float32(0.5)) / step
        return color.merge_alpha(_without_holes(quantised, alpha), alpha)
    quantised = np.floor(data * step + np.float32(0.5)) / step
    return np.clip(quantised, 0.0, 1.0).astype(np.float32)


posterize._supports_rgba = True
