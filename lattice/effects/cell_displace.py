"""Cell displacement effect (CONTRACT §13, mechanics lot 6.4).

The frame is quantised into a ``cells x cells`` grid, each cell contributes the mean
of one channel, and that cell map drives a per-pixel displacement:

    out(x, y) = in(x + amount_x * (map(x, y) - 0.5), y + amount_y * (map(x, y) - 0.5))

``map`` is constant inside a cell, so each cell is displaced as one block and the
frame breaks into the blocks the quantisation drew — this is the link between two
passes the document asks for: quantise, then use the quantised field as the motion.
Sampling is bilinear with the edges clamped, and ``channel`` selects which field of
the cell supplies ``map`` (``luma`` by default, or one raw channel).

``blend`` mixes the displaced frame over the source, 0 keeping the source exactly.
A flat frame is unchanged for any amount: its map is one constant, so the
displacement is the same translation everywhere and a constant plane translated
stays that plane.
"""

from __future__ import annotations

import numpy as np

from lattice import color
from lattice.registry import register_effect
from lattice.types import Image, ParamSpec

_MAX_CELLS = 200
_MAX_AMOUNT = 64.0
_CHANNELS: tuple[str, ...] = ("luma", "r", "g", "b")
_CHANNEL_INDEX: dict[str, int] = {"r": 0, "g": 1, "b": 2}
# sRGB luma, summed in float64 so every neutral grey reads back as that exact grey.
_LUMA_WEIGHTS: tuple[float, float, float] = (0.2126, 0.7152, 0.0722)
_NEUTRAL = np.float32(0.5)

# Labels are keys of the frozen i18n catalogue (lattice.modes.dither/i18n/en.json),
# which is outside this card's owns; `cells` is a count of blocks, and the catalogue
# has no key for one, so it borrows "Matrix".
_PARAMS = (
    ParamSpec("cells", "Cells", "int", 32, 1, _MAX_CELLS, 1),
    ParamSpec("amount_x", "Amount X", "float", 12.0, -_MAX_AMOUNT, _MAX_AMOUNT, 0.5, unit="px"),
    ParamSpec("amount_y", "Amount Y", "float", 12.0, -_MAX_AMOUNT, _MAX_AMOUNT, 0.5, unit="px"),
    ParamSpec("channel", "Channel", "choice", "luma", choices=_CHANNELS),
    ParamSpec("blend", "Blend", "float", 1.0, 0.0, 1.0, 0.05),
)


def _as_rgb(img: Image) -> np.ndarray:
    """Return img as a float32 (H, W, 3) frame, rejecting any other shape by name.

    An (H, W, 4) frame contributes its colour planes only: the cell means that drive the
    displacement are read from what the frame shows, never from its coverage.
    """
    data = np.asarray(img, dtype=np.float32)
    if data.ndim != 3 or data.shape[2] not in (3, 4):
        raise ValueError(f"cell_displace needs an (H, W, 3) frame, got shape {data.shape}")
    if data.shape[2] == 4:
        return np.ascontiguousarray(data[:, :, :3], dtype=np.float32)
    return data


def _has_alpha(img: Image) -> bool:
    """Return True when img carries four channels, its last one being straight alpha."""
    return color.is_rgba(np.asarray(img))


def _field(rgb: np.ndarray, channel: str) -> np.ndarray:
    """Return the (H, W) float32 field the cell means are taken from."""
    if channel == "luma":
        total = rgb[:, :, 0].astype(np.float64) * _LUMA_WEIGHTS[0]
        total += rgb[:, :, 1].astype(np.float64) * _LUMA_WEIGHTS[1]
        total += rgb[:, :, 2].astype(np.float64) * _LUMA_WEIGHTS[2]
        return total.astype(np.float32)
    return np.ascontiguousarray(rgb[:, :, _CHANNEL_INDEX[channel]])


def _cell_map(field: np.ndarray, cells: int) -> np.ndarray:
    """Return the (H, W) float32 mean of field over each block of a cells x cells grid."""
    height, width = field.shape
    # Integer block bounds, so a grid finer than the frame (cells > width) simply puts
    # one pixel in several blocks; empty blocks are never sampled and mean 0.
    columns = np.minimum(cells - 1, np.arange(width) * cells // width)
    rows = np.minimum(cells - 1, np.arange(height) * cells // height)
    index = (rows[:, None] * cells + columns[None, :]).ravel()
    sums = np.bincount(index, weights=field.ravel().astype(np.float64), minlength=cells * cells)
    counts = np.bincount(index, minlength=cells * cells)
    means = sums / np.maximum(counts, 1)
    return means[index].reshape(height, width).astype(np.float32)


def _bilinear(channel: np.ndarray, sx: np.ndarray, sy: np.ndarray) -> np.ndarray:
    """Bilinearly sample a 2-D channel at float coordinates, clamping to the edges."""
    height, width = channel.shape
    x = np.clip(sx, 0.0, np.float32(width - 1))
    y = np.clip(sy, 0.0, np.float32(height - 1))
    x0 = np.floor(x).astype(np.intp)
    y0 = np.floor(y).astype(np.intp)
    fx = (x - x0).astype(np.float32)
    fy = (y - y0).astype(np.float32)
    x1 = np.minimum(x0 + 1, width - 1)
    y1 = np.minimum(y0 + 1, height - 1)
    one = np.float32(1.0)
    top = channel[y0, x0] * (one - fx) + channel[y0, x1] * fx
    bottom = channel[y1, x0] * (one - fx) + channel[y1, x1] * fx
    return top * (one - fy) + bottom * fy


def _displaced(source: np.ndarray, map_field: np.ndarray, amount_x: float,
               amount_y: float) -> np.ndarray:
    """Return source sampled at the coordinates the cell map drives."""
    height, width = source.shape[:2]
    xs = np.arange(width, dtype=np.float32)[None, :]
    ys = np.arange(height, dtype=np.float32)[:, None]
    driver = map_field - _NEUTRAL
    sx = xs + driver * np.float32(amount_x)
    sy = ys + driver * np.float32(amount_y)
    out = np.empty(source.shape, dtype=np.float32)
    for channel in range(source.shape[2]):
        out[:, :, channel] = _bilinear(source[:, :, channel], sx, sy)
    return out


@register_effect(
    "cell_displace", "Cell displacement", _PARAMS,
    starter={"cells": 24, "amount_x": 24.0, "amount_y": 12.0, "channel": "luma", "blend": 1.0},
)
def cell_displace(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Displace the frame by the block-mean map of one of its own channels.

    On RGBA the four channels move together and the sampling runs on premultiplied
    planes, so a block dragged over the void carries its coverage instead of smearing a
    dark halo: the result comes back in straight alpha.
    """
    source = np.asarray(img, dtype=np.float32)
    rgba = _has_alpha(source)
    rgb = _as_rgb(source)
    cells = max(1, min(int(params.get("cells", 32)), _MAX_CELLS))
    amount_x = float(np.clip(float(params.get("amount_x", 12.0)), -_MAX_AMOUNT, _MAX_AMOUNT))
    amount_y = float(np.clip(float(params.get("amount_y", 12.0)), -_MAX_AMOUNT, _MAX_AMOUNT))
    channel = str(params.get("channel", "luma"))
    if channel not in _CHANNELS:
        raise ValueError(f"unknown cell displacement channel: {channel!r}")
    blend = float(np.clip(float(params.get("blend", 1.0)), 0.0, 1.0))
    # Zero weight, or a map that moves nothing, returns the source byte for byte
    # instead of round-tripping it through the sampler.
    if blend == 0.0 or (amount_x == 0.0 and amount_y == 0.0):
        return np.ascontiguousarray(source, dtype=np.float32)
    work = color.premultiply(source) if rgba else rgb
    moved = _displaced(work, _cell_map(_field(rgb, channel), cells), amount_x, amount_y)
    weight = np.float32(blend)
    out = work * (np.float32(1.0) - weight) + moved * weight
    if rgba:
        return color.unpremultiply(np.clip(out, 0.0, 1.0))
    return np.ascontiguousarray(np.clip(out, 0.0, 1.0), dtype=np.float32)


cell_displace._supports_rgba = True
