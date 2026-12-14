"""Glitch effects: chromatic aberration, RGB shift, JPEG glitch and scanlines."""

from __future__ import annotations

import io
import warnings

import numpy as np
from PIL import Image as PILImage
from PIL import ImageFile

from lattice.color import (
    gaussian_blur,
    merge_alpha,
    premultiply,
    to_float,
    to_pil,
    to_rgb8,
    unpremultiply,
)
from lattice.effects.channel_shift import shift_channels_rgba
from lattice.registry import register_effect
from lattice.types import Image, ParamSpec

_SOS_MARKER = b"\xff\xda"
_MAX_DECODE_ATTEMPTS = 8
# Colour under a (nearly) transparent pixel is dropped so no hidden rgb shows through.
_ALPHA_EPS = 1e-4

_CHROMATIC_PARAMS = (
    ParamSpec("amount", "Amount (px)", "float", 4.0, 0.0, 50.0, 0.5, unit="px"),
)

_RGB_SHIFT_PARAMS = (
    ParamSpec("r_x", "Red X", "int", 0, -100, 100, 1, unit="px"),
    ParamSpec("r_y", "Red Y", "int", 0, -100, 100, 1, unit="px"),
    ParamSpec("b_x", "Blue X", "int", 0, -100, 100, 1, unit="px"),
    ParamSpec("b_y", "Blue Y", "int", 0, -100, 100, 1, unit="px"),
)

_JPEG_PARAMS = (
    ParamSpec("quality", "Quality", "int", 20, 1, 95, 1),
    ParamSpec("corruptions", "Corruptions", "int", 5, 0, 50, 1),
)

_SCANLINE_PARAMS = (
    ParamSpec("spacing", "Spacing", "int", 3, 2, 16, 1, unit="px"),
    # At most spacing - 1 is used (a full-height band would just darken the whole frame).
    ParamSpec("thickness", "Thickness", "int", 1, 1, 7, 1, unit="px"),
    ParamSpec("darkness", "Darkness", "float", 0.5, 0.0, 1.0, 0.05),
)


def _copy(img: Image) -> Image:
    """Return a contiguous float32 copy of img, clipped to [0, 1]."""
    out = np.array(img, dtype=np.float32, copy=True)
    return np.clip(out, 0.0, 1.0, out=out)


def _radial_offsets(height: int, width: int) -> tuple[np.ndarray, np.ndarray]:
    """Return float32 (1, W) x and (H, 1) y offsets from the image centre."""
    centre_x = np.float32((width - 1) / 2.0)
    centre_y = np.float32((height - 1) / 2.0)
    xs = np.arange(width, dtype=np.float32)[None, :] - centre_x
    ys = np.arange(height, dtype=np.float32)[:, None] - centre_y
    return xs, ys


def _sample_channel(channel: np.ndarray, xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
    """Bilinearly sample a 2D channel at broadcastable float coordinates, clamping to the edges."""
    height, width = channel.shape
    x0 = np.floor(xs).astype(np.intp)
    y0 = np.floor(ys).astype(np.intp)
    fx = (xs - x0).astype(np.float32)
    fy = (ys - y0).astype(np.float32)
    np.clip(x0, 0, width - 1, out=x0)
    np.clip(y0, 0, height - 1, out=y0)
    x1 = np.clip(x0 + 1, 0, width - 1)
    y1 = np.clip(y0 + 1, 0, height - 1)
    top = channel[y0, x0] * (1.0 - fx)
    top += channel[y0, x1] * fx
    bottom = channel[y1, x0] * (1.0 - fx)
    bottom += channel[y1, x1] * fx
    bottom *= fy
    top *= 1.0 - fy
    top += bottom
    return top


def _shift_premultiplied(
    source: np.ndarray,
    coords: tuple[tuple[np.ndarray, np.ndarray] | None, ...],
) -> np.ndarray:
    """Shift the RGB channels of a straight (H, W, 4) frame; see the shared helper.

    The alpha is the max of the per-channel coverage claims, so colour fringes keep a
    clean alpha outside the silhouette without painting an opaque black pixel where a
    channel with no light is shifted in from the transparent void.
    """
    return shift_channels_rgba(source, coords)


@register_effect(
    "chromatic_aberration", "Chromatic Aberration", _CHROMATIC_PARAMS, starter={"amount": 8.0}
)
def chromatic_aberration(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Scale the red channel outward and the blue channel inward from the centre."""
    amount = float(params["amount"])
    if amount == 0.0:
        return _copy(img)
    source = np.asarray(img, dtype=np.float32)
    height, width = source.shape[:2]
    centre_y = (height - 1) / 2.0
    centre_x = (width - 1) / 2.0
    dx, dy = _radial_offsets(height, width)
    radius = float(np.hypot(max(centre_x, 0.5), max(centre_y, 0.5)))
    scale = amount / radius
    if source.ndim == 3 and source.shape[2] == 4:
        coords = (
            (
                np.float32(centre_x) + dx * np.float32(1.0 + scale),
                np.float32(centre_y) + dy * np.float32(1.0 + scale),
            ),
            None,
            (
                np.float32(centre_x) + dx * np.float32(1.0 - scale),
                np.float32(centre_y) + dy * np.float32(1.0 - scale),
            ),
        )
        return _shift_premultiplied(source, coords)
    out = np.empty((height, width, 3), dtype=np.float32)
    out[:, :, 0] = _sample_channel(
        source[:, :, 0],
        np.float32(centre_x) + dx * np.float32(1.0 + scale),
        np.float32(centre_y) + dy * np.float32(1.0 + scale),
    )
    out[:, :, 1] = source[:, :, 1]
    out[:, :, 2] = _sample_channel(
        source[:, :, 2],
        np.float32(centre_x) + dx * np.float32(1.0 - scale),
        np.float32(centre_y) + dy * np.float32(1.0 - scale),
    )
    return np.clip(out, 0.0, 1.0, out=out)


@register_effect(
    "rgb_shift", "RGB Shift", _RGB_SHIFT_PARAMS,
    starter={"r_x": 5, "r_y": 0, "b_x": -5, "b_y": 0},
)
def rgb_shift(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Shift the red and blue channels by whole pixels, replicating the edges."""
    red_x, red_y, blue_x, blue_y = (round(float(params[k])) for k in ("r_x", "r_y", "b_x", "b_y"))
    if not (red_x or red_y or blue_x or blue_y):
        return _copy(img)
    source = np.asarray(img, dtype=np.float32)
    height, width = source.shape[:2]
    if source.ndim == 3 and source.shape[2] == 4:
        rows = np.arange(height, dtype=np.float32)[:, None]
        cols = np.arange(width, dtype=np.float32)[None, :]
        coords = (
            (cols - np.float32(red_x), rows - np.float32(red_y)),
            None,
            (cols - np.float32(blue_x), rows - np.float32(blue_y)),
        )
        return _shift_premultiplied(source, coords)
    rows = np.arange(height)[:, None]
    cols = np.arange(width)[None, :]
    out = np.empty((height, width, 3), dtype=np.float32)
    out[:, :, 1] = source[:, :, 1]
    for channel, (shift_x, shift_y) in ((0, (red_x, red_y)), (2, (blue_x, blue_y))):
        src_rows = np.clip(rows - shift_y, 0, height - 1)
        src_cols = np.clip(cols - shift_x, 0, width - 1)
        out[:, :, channel] = source[src_rows, src_cols, channel]
    return np.clip(out, 0.0, 1.0, out=out)


def _encode_jpeg(rgb8: np.ndarray, quality: int) -> bytes:
    """Encode a uint8 RGB array as JPEG bytes with the given quality."""
    buffer = io.BytesIO()
    to_pil(rgb8).save(buffer, format="JPEG", quality=quality)
    return buffer.getvalue()


def _payload_start(data: bytes) -> int:
    """Return the offset of the entropy-coded data after the SOS marker, or -1."""
    index = data.find(_SOS_MARKER)
    if index < 0 or index + 4 > len(data):
        return -1
    length = int.from_bytes(data[index + 2 : index + 4], "big")
    start = index + 2 + length
    return start if start < len(data) else -1


def _corrupt(data: bytes, count: int, rng: np.random.Generator) -> bytes:
    """Overwrite count random bytes after the SOS marker with random values."""
    start = _payload_start(data)
    if count <= 0 or start < 0:
        return data
    buffer = bytearray(data)
    positions = rng.integers(start, len(buffer), size=count)
    values = rng.integers(0, 256, size=count)
    for position, value in zip(positions.tolist(), values.tolist(), strict=True):
        buffer[position] = value
    return bytes(buffer)


def _decode_jpeg(data: bytes) -> Image | None:
    """Decode JPEG bytes to a float32 image, returning None when decoding fails.

    Decoding is tolerant: a corrupted stream keeps the rows decoded before the damage (Pillow
    fills the rest with grey) instead of raising, so the corruption stays visible.
    """
    previous = ImageFile.LOAD_TRUNCATED_IMAGES
    ImageFile.LOAD_TRUNCATED_IMAGES = True
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with PILImage.open(io.BytesIO(data)) as pil:
                pil.load()
                return to_float(pil)
    except Exception:
        return None
    finally:
        ImageFile.LOAD_TRUNCATED_IMAGES = previous


def _jpeg_glitch_rgb(source: np.ndarray, quality: int, count: int,
                     rng: np.random.Generator) -> Image:
    """Round-trip an (H, W, 3) frame through JPEG with random byte corruption."""
    try:
        data = _encode_jpeg(to_rgb8(source), quality)
    except Exception:
        return _copy(source)
    for _ in range(_MAX_DECODE_ATTEMPTS):
        decoded = _decode_jpeg(_corrupt(data, count, rng) if count > 0 else data)
        if decoded is not None:
            return np.ascontiguousarray(np.clip(decoded, 0.0, 1.0), dtype=np.float32)
        if count == 0:
            break
        count //= 2
    return _copy(source)


def _extend_colour(source: np.ndarray, sigma: float = 6.0) -> np.ndarray:
    """Return an (H, W, 3) colour frame whose transparent pixels carry plausible colour.

    JPEG works on 8x8 blocks: the zero colour stored under a transparent pixel bleeds
    into its neighbours and darkens the edge of a sprite, even with no corruption at
    all. Before the round-trip the premultiplied colour is blurred with a gaussian of
    ``sigma`` pixels and unpremultiplied, which spreads each edge colour smoothly into
    the void; the pixels the blur still leaves empty get the mean colour of the active
    pixels. The original alpha is reattached untouched afterwards.
    """
    pre = premultiply(source)
    blurred = gaussian_blur(pre[:, :, :3], sigma)
    blurred_alpha = gaussian_blur(pre[:, :, 3], sigma)
    colour = unpremultiply(np.dstack([blurred, blurred_alpha]))[:, :, :3]
    active = source[:, :, 3] > _ALPHA_EPS
    if np.any(active):
        still_empty = (~active) & (blurred_alpha <= _ALPHA_EPS)
        if np.any(still_empty):
            colour[still_empty] = np.clip(source[:, :, :3][active].mean(axis=0), 0.0, 1.0)
        colour[active] = np.clip(source[:, :, :3][active], 0.0, 1.0)
    return np.ascontiguousarray(colour, dtype=np.float32)


@register_effect(
    "jpeg_glitch", "JPEG Glitch", _JPEG_PARAMS, starter={"quality": 15, "corruptions": 8}
)
def jpeg_glitch(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Round-trip the image through JPEG with random byte corruption after the SOS marker.

    On an (H, W, 4) frame the JPEG round-trip runs on a colour frame whose transparent
    pixels are smoothly filled first (see ``_extend_colour``), so no black bleeds into
    the sprite edges; the original alpha is then reattached untouched, with rgb zeroed
    where alpha <= _ALPHA_EPS.
    """
    quality = int(params["quality"])
    count = max(0, int(params["corruptions"]))
    source = np.asarray(img, dtype=np.float32)
    if source.ndim == 3 and source.shape[2] == 4:
        active = source[:, :, 3] > _ALPHA_EPS
        # A fully opaque frame has nothing to extend: skip the fill and keep the exact
        # RGB result, bit for bit identical to the three-channel path.
        colour = source[:, :, :3] if bool(active.all()) else _extend_colour(source)
        rgb = _jpeg_glitch_rgb(colour, quality, count, rng)
        out = merge_alpha(np.ascontiguousarray(rgb, dtype=np.float32), source[:, :, 3])
        out[:, :, :3][out[:, :, 3] <= _ALPHA_EPS] = 0.0
        return np.ascontiguousarray(out, dtype=np.float32)
    return _jpeg_glitch_rgb(source, quality, count, rng)


@register_effect(
    "scanlines", "Scanlines", _SCANLINE_PARAMS,
    starter={"spacing": 8, "thickness": 3, "darkness": 0.5},
)
def scanlines(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Darken horizontal bands of thickness rows every spacing rows."""
    spacing = max(2, round(float(params["spacing"])))
    thickness = min(max(1, round(float(params["thickness"]))), spacing - 1)
    darkness = float(params["darkness"])
    if darkness <= 0.0:
        return _copy(img)
    source = np.asarray(img, dtype=np.float32)
    height = source.shape[0]
    out = np.array(source, dtype=np.float32, copy=True)
    band = (np.arange(height) % spacing) < thickness
    if source.ndim == 3 and source.shape[2] == 4:
        # Darken the RGB planes only: the alpha plane stays intact and the fully
        # transparent pixels keep a zero colour instead of opaque scanline bars.
        rgb = out[:, :, :3]
        rgb[band] *= np.float32(1.0 - darkness)
        rgb[out[:, :, 3] <= _ALPHA_EPS] = 0.0
    else:
        out[band] *= np.float32(1.0 - darkness)
    return np.clip(out, 0.0, 1.0, out=out)


chromatic_aberration._supports_rgba = True
rgb_shift._supports_rgba = True
jpeg_glitch._supports_rgba = True
scanlines._supports_rgba = True
