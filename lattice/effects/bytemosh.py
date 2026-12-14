"""Byte-stream data moshing: swap, shift and reinterpret raster byte windows (L28)."""

from __future__ import annotations

from collections.abc import Mapping

import numpy as np

from lattice import color
from lattice.registry import register_effect
from lattice.types import Image, ParamSpec

# Colour under a (nearly) transparent pixel is dropped after the mosh.
_ALPHA_EPS = 1e-4

_OPERATIONS = ("swap", "shift", "interpret", "drift")
_MAX_WINDOWS = 8  # most windows moshed at amount = 1

# Labels reuse existing i18n catalogue keys (test_i18n): "Scale" is the suite's
# mode-selector key (channel_shift, feedback), "Thickness" a band size, "Spread" a
# displacement. LABEL_NOTES records the honest reading of each, as ntsc does.
# `stride` and `offset` are per mille of the raster byte length, not absolute bytes: an
# absolute count is a sliver on a 2000 px image and runs past the payload on a small one,
# and it would make the preview and the export two different effects.
_ON = (("amount", ">", 0.0),)
_PARAMS = (
    ParamSpec("amount", "Amount", "float", 0.0, 0.0, 1.0, 0.02),
    ParamSpec("operation", "Scale", "choice", "swap", choices=_OPERATIONS, active_when=_ON),
    ParamSpec("stride", "Thickness", "int", 20, 1, 500, 1, active_when=_ON),
    ParamSpec("offset", "Spread", "int", 0, -500, 500, 1, active_when=_ON),
    ParamSpec("seed", "Seed", "int", 0, 0, 2**31 - 1, 1, active_when=_ON),
)

LABEL_NOTES: dict[str, str] = {
    "amount": "the intensity: how many byte windows are moshed",
    "operation": "the byte rearrangement: swap, shift, interpret or drift",
    "stride": "the window length, in per mille of the raster byte length",
    "offset": "the byte displacement anchoring the windows, in per mille of the raster",
    "seed": "the seed choosing random window positions",
}

_STARTER = {"amount": 0.5, "operation": "swap", "stride": 20, "offset": 0, "seed": 0}


def _config(params: Mapping[str, object]) -> dict:
    """Return typed options, defaulting every field to its neutral value."""
    operation = str(params.get("operation", "swap"))
    if operation not in _OPERATIONS:
        raise ValueError(f"unknown bytemosh operation: {operation!r}")
    return {
        "amount": float(params.get("amount", 0.0)),
        "operation": operation,
        "stride": int(params.get("stride", 20)),
        "offset": int(params.get("offset", 0)),
        "seed": int(params.get("seed", 0)),
    }


def _generator(seed: int, rng: np.random.Generator) -> np.random.Generator:
    """Return the position source: `seed` offsets the pipeline rng, so both drive it."""
    return np.random.default_rng([seed, int(rng.integers(0, 2**32))])


def _payload(img: Image) -> tuple[np.ndarray, tuple[int, ...]]:
    """Quantise the raster to a flat uint8 byte stream, remembering its shape."""
    data = np.clip(np.asarray(img, dtype=np.float32), 0.0, 1.0)
    flat = np.round(data * np.float32(255.0)).astype(np.uint8).ravel()
    return flat, data.shape


def _bytes_of(per_mille: int, size: int) -> int:
    """Convert a per mille of the payload length to bytes."""
    return int(round(size * per_mille / 1000.0))


def _pick(gen: np.random.Generator, bound: int) -> int:
    """Draw a position in [0, bound) from a unit float, so preview and export agree."""
    return min(int(gen.random() * bound), max(bound - 1, 0))


def _window(stride: int, size: int, channels: int = 3) -> int:
    """Snap the window to a whole number of pixels, clamped to the payload length.

    ``channels`` is the pixel size in bytes (3 for RGB, 4 for RGBA), so a moshed
    window never splits a pixel and the R, G, B and A bytes travel together.
    """
    snapped = max(channels, channels * int(round(stride / channels)))
    limit = channels * (size // channels)
    if limit >= channels:
        snapped = min(snapped, limit)
    return max(1, min(snapped, size))


def _swap(data: np.ndarray, stride: int, offset: int, count: int, rng: np.random.Generator) -> None:
    """Exchange `count` pairs of stride-byte windows; the first pair is anchored."""
    size = data.size
    for index in range(count):
        if index == 0:
            a = offset % size
            b = (offset + stride) % size
        else:
            a = _pick(rng, size - stride + 1)
            b = _pick(rng, size - stride + 1)
        if a == b or a + stride > size or b + stride > size:
            continue
        tmp = data[a : a + stride].copy()
        data[a : a + stride] = data[b : b + stride]
        data[b : b + stride] = tmp


def _indel(data: np.ndarray, position: int, distance: int) -> None:
    """Rotate only the tail of the payload, so an error at P contaminates everything after.

    Rotating the whole stream is a translation: nothing happens at a particular place, and
    the image comes out clean. Real byte damage does not heal: one lost
    or inserted byte shifts every byte that follows. ``data[p:] = roll(data[p:], d)`` is that
    gesture - the end of each row spills into the next, so the seam shows in the background
    as a diagonal, not just in the shapes.
    """
    size = data.size
    if size == 0 or distance == 0:
        return
    start = int(position) % size
    data[start:] = np.roll(data[start:], distance)


def _shift(data: np.ndarray, offset: int, amount: float, stride: int,
           rng: np.random.Generator | None = None) -> np.ndarray:
    """Insert or drop bytes at seeded points: the tail slides, the damage propagates.

    ``round(amount * 0)`` is 0, so the neutral anchor made the old rotation do nothing while
    the slider moved. The scale now falls back to the window length, and the operation edits
    the stream instead of translating it.
    """
    if amount <= 0.0:
        return data
    gen = rng if rng is not None else np.random.default_rng(0)
    scale = offset if offset else stride
    points = max(1, int(round(amount * _MAX_WINDOWS)))
    for _ in range(points):
        distance = 1 + _pick(gen, max(1, abs(scale)))
        distance = -distance if gen.integers(0, 2) else distance
        _indel(data, _pick(gen, data.size), distance)
    return data


def _interpret(
    data: np.ndarray, stride: int, offset: int, count: int, rng: np.random.Generator
) -> None:
    """Paste the window read at `offset` onto `count` seeded destination windows."""
    size = data.size
    src = offset % size
    if src + stride > size:
        return
    block = data[src : src + stride].copy()
    for _ in range(count):
        dst = _pick(rng, size - stride + 1)
        data[dst : dst + stride] = block


def _drift(data: np.ndarray, width: int, stride: int, offset: int, amount: float,
           rng: np.random.Generator | None = None, channels: int = 3) -> None:
    """Relit the payload with a wrong row width, so damage spills across rows.

    The previous take rotated each row on itself: with a vertical gradient, a rotation
    inside a row is invisible, so only the shapes moved and the background stayed pristine -
    the seam that proves a misread file was missing. Here the payload is
    genuinely reshaped as (rows, width + error), so the end of one row flows into the next
    and the seam crosses the whole image. The error steps at seeded event rows, so the
    displacement accumulates downwards instead of growing smoothly like a clean shear.
    """
    size = data.size
    if width <= 0 or size < width or amount <= 0.0:
        return
    gen = rng if rng is not None else np.random.default_rng(0)
    # The width error is the scale: small values bend, large ones shred. `stride` is a
    # per mille of the row width here, so the look does not depend on the resolution.
    error = max(1, int(round(amount * stride * width / 3000.0)))
    # The events must be spread over the WHOLE payload. Stepping by a fraction of the row
    # width left every event in the first row: ten rolls stacked on top of each other read
    # as one translation, which is the exact defect this rewrite was meant to remove.
    events = max(1, int(round(amount * 2 * _MAX_WINDOWS)))
    # `offset` biases where the events land: it is the anchor the parameter promises, and a
    # knob that does nothing is a bug - two of them shipped in the first take.
    spread = max(1, size - width)
    picks = np.array([_pick(gen, spread) for _ in range(events)])
    positions = np.sort((picks + int(offset)) % spread)
    step = 0
    for position in positions:
        # multiple of the pixel size: whole pixels stay honest (RGB or RGBA)
        step += int(gen.integers(1, error + 1)) * channels
        start = int(position)
        tail = data[start:]
        if tail.size > width:
            broken = tail[: (tail.size // width) * width]
            data[start: start + broken.size] = np.roll(broken, step)


def _mosh_rgb(rgb: np.ndarray, cfg: dict, rng: np.random.Generator) -> np.ndarray:
    """Mosh a 3-channel frame as a flat byte stream, returning float32 planes.

    Only three-channel rasters travel through this path: an RGBA frame is split into
    premultiplied colour and a replicated alpha plane, moshed twice with the same
    random windows, then recombined (see ``bytemosh``). ``channels`` is fixed to 3
    here, the old 2-D grey raster included, so a moshed window never splits a pixel
    the way the 1-byte grey path used to.
    """
    data, shape = _payload(rgb)
    if data.size == 0:
        return np.array(rgb, dtype=np.float32, copy=True)
    size = data.size
    stride = _window(_bytes_of(cfg["stride"], size), size, 3)
    offset = _bytes_of(cfg["offset"], size)
    amount = cfg["amount"]
    count = max(1, int(round(amount * _MAX_WINDOWS)))
    gen = _generator(cfg["seed"], rng)
    if cfg["operation"] == "shift":
        data = _shift(data, offset, amount, stride, gen)
    elif cfg["operation"] == "drift":
        width = shape[1] * 3 if len(shape) == 3 else shape[1]
        _drift(data, width, cfg["stride"], offset, amount, gen, 3)
    elif cfg["operation"] == "swap":
        _swap(data, stride, offset, count, gen)
    else:
        _interpret(data, stride, offset, count, gen)
    return np.ascontiguousarray(
        data.reshape(shape).astype(np.float32) / np.float32(255.0), dtype=np.float32
    )


@register_effect("bytemosh", "Byte Mosh", _PARAMS, starter=_STARTER)
def bytemosh(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Mosh the raster byte stream: swap, shift or reinterpret fixed byte windows.

    On an (H, W, 4) frame the moshing runs twice over premultiplied data with the very
    same random window positions: once on the RGB planes, once on the alpha plane
    replicated across three lanes. Moshing the interleaved RGBA bytes directly would
    smear the alpha byte into the colour lanes and punch transparent holes in an
    opaque image; keeping the two planes on their own byte streams keeps R, G, B and
    A together, and the same 3-channel code path serves both.
    """
    cfg = _config(params)
    source = np.array(img, dtype=np.float32, copy=True)
    if cfg["amount"] <= 0.0:
        return source
    if not (source.ndim == 3 and source.shape[2] == 4):
        return _mosh_rgb(source, cfg, rng)
    pre = color.premultiply(source)
    state = rng.bit_generator.state
    rgb = _mosh_rgb(pre[:, :, :3], cfg, rng)
    rng.bit_generator.state = state
    alpha = _mosh_rgb(np.repeat(pre[:, :, 3:], 3, axis=2), cfg, rng).max(axis=2)
    out = color.unpremultiply(np.dstack([rgb, alpha]))
    out[:, :, :3][out[:, :, 3] <= _ALPHA_EPS] = 0.0
    return np.ascontiguousarray(out, dtype=np.float32)


bytemosh._supports_rgba = True
