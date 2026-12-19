"""Channel shift effect: per-channel translate, scale and radial offset (CONTRACT §15)."""

from __future__ import annotations

from collections.abc import Mapping

import numpy as np

from lattice.color import premultiply
from lattice.registry import register_effect
from lattice.types import Image, ParamSpec

# Unpremultiply threshold: below it a shifted pixel is fully clear (rgb zeroed).
_SHIFT_EPS = 1e-6

_MODES = ("translate", "scale", "radial")
# R and B move opposite ways; G drifts half as far as B, so every bit of the mask is audible.
_DIRECTIONS = np.array([-1.0, 0.5, 1.0], dtype=np.float32)
DEFAULT_CHANNELS = 0b101  # R and B: the chromatic-aberration pair.
_MIN_RADIUS = 0.5
_MIN_SCALE_FACTOR = 0.1

_AMOUNT = ParamSpec("amount", "Amount (px)", "float", 4.0, 0.0, 50.0, 0.5, unit="px")
_MODE = ParamSpec("mode", "Mode", "choice", "translate", choices=_MODES)
_CHANNELS = ParamSpec("channels", "Per channel", "int", DEFAULT_CHANNELS, 0, 7, 1)
_PARAMS = (_AMOUNT, _MODE, _CHANNELS)


def validate_params(params: Mapping[str, object]) -> dict:
    """Validate amount, mode and the 3-bit channel mask, naming offending values."""
    amount = float(params.get("amount", 4.0))
    if not np.isfinite(amount) or amount < 0.0:
        raise ValueError(f"amount must be finite and non-negative, got {amount!r}")
    mode = str(params.get("mode", "translate"))
    if mode not in _MODES:
        raise ValueError(f"unknown channel shift mode: {mode!r}")
    channels = int(params.get("channels", DEFAULT_CHANNELS))
    if not 0 <= channels <= 0b111:
        raise ValueError(f"channels must be a 3-bit mask, got {channels!r}")
    return {"amount": amount, "mode": mode, "channels": channels}


def _grid(height: int, width: int) -> tuple[np.ndarray, ...]:
    """Return float32 coordinate and centre-from-centre maps for an (H, W) image."""
    xs = np.arange(width, dtype=np.float32)[None, :]
    ys = np.arange(height, dtype=np.float32)[:, None]
    cx = np.float32((width - 1) / 2.0)
    cy = np.float32((height - 1) / 2.0)
    return xs, ys, xs - cx, ys - cy, cx, cy


def _sample(channel: np.ndarray, sx: np.ndarray, sy: np.ndarray) -> np.ndarray:
    """Bilinearly sample a 2-D channel at float coordinates, replicating edges."""
    height, width = channel.shape
    x0 = np.floor(sx).astype(np.intp)
    y0 = np.floor(sy).astype(np.intp)
    fx = (sx - x0).astype(np.float32)
    fy = (sy - y0).astype(np.float32)
    np.clip(x0, 0, width - 1, out=x0)
    np.clip(y0, 0, height - 1, out=y0)
    x1 = np.clip(x0 + 1, 0, width - 1)
    y1 = np.clip(y0 + 1, 0, height - 1)
    one = np.float32(1.0)
    top = channel[y0, x0] * (one - fx) + channel[y0, x1] * fx
    bottom = channel[y1, x0] * (one - fx) + channel[y1, x1] * fx
    return top * (one - fy) + bottom * fy


def _coordinates(
    mode: str, direction: float, amount: float, grid: tuple[np.ndarray, ...]
) -> tuple[np.ndarray, np.ndarray]:
    """Return float sample coordinates for one channel under the selected mode."""
    xs, ys, dx, dy, cx, cy = grid
    if mode == "translate":
        return xs - np.float32(direction * amount), ys
    radius = max(float(np.hypot(float(cx), float(cy))), _MIN_RADIUS)
    strength = np.float32(direction * amount / radius)
    if mode == "radial":
        return xs - strength * dx, ys - strength * dy
    factor = np.float32(max(_MIN_SCALE_FACTOR, 1.0 + float(strength)))
    return cx + dx / factor, cy + dy / factor


_BLACK_SMOOTH_CEIL = np.float32(0.05)


def _channel_weights(colour_pre: np.ndarray, alpha: np.ndarray) -> np.ndarray:
    """Return each channel's share of its pixel's brightest channel, in [0, 1].

    A channel only legitimately claims coverage in proportion to the light it carries:
    the red plane of a pure red pixel is the whole pixel, its green and blue planes are
    nothing. Near pure black (straight peak below 0.05) the share blends smoothly toward
    1.0 via cubic smoothstep so noisy black pixels never jump into salt-and-pepper fringes.
    """
    peak_pre = colour_pre.max(axis=2)
    safe_pre = np.where(peak_pre > _SHIFT_EPS, peak_pre, np.float32(1.0))
    raw = np.where(
        peak_pre[:, :, None] > _SHIFT_EPS, colour_pre / safe_pre[:, :, None], np.float32(1.0)
    )
    safe_a = np.where(alpha > _SHIFT_EPS, alpha, np.float32(1.0))
    straight_peak = np.where(alpha > _SHIFT_EPS, peak_pre / safe_a, np.float32(0.0))
    t = np.clip(straight_peak / _BLACK_SMOOTH_CEIL, np.float32(0.0), np.float32(1.0))
    smooth = (t * t * (np.float32(3.0) - np.float32(2.0) * t))[:, :, None]
    return (smooth * raw + (np.float32(1.0) - smooth)).astype(np.float32)


def shift_channels_rgba(
    source: np.ndarray,
    coords: tuple[tuple[np.ndarray, np.ndarray] | None, ...],
) -> Image:
    """Shift the RGB channels of a straight (H, W, 4) frame in premultiplied space.

    ``coords`` holds, per RGB channel, the float sample coordinates of its shift, or
    None when the channel stays put. Each channel samples its premultiplied colour and
    the alpha at its shifted coordinates, and claims the coverage ``a * k`` where ``k``
    is the channel's share of the brightest colour it samples (see ``_channel_weights``).
    The share is read on the sampled colour, not on a separately interpolated weight:
    at a silhouette edge a bilinear sample mixes red ink and void, and a separately
    interpolated blue weight would invent coverage where the blue light is zero, which
    is exactly the opaque black fringe this formula exists to remove.

    The output alpha is the largest claim, floored by the smallest sampled alpha (so a
    fully transparent region stays transparent), and the colour is unpremultiplied by
    that same alpha. A channel that carries no light claims no coverage, so a pure red
    sprite cannot grow a black fringe when its blue plane is shifted in from the void.
    Channels that stay put keep their own claim, so an opaque source stays opaque. The
    result is clipped to [0, 1], and a pixel whose alpha lands at or below ``_SHIFT_EPS``
    becomes fully clear.
    """
    pre = premultiply(source)
    alpha = pre[:, :, 3]
    out_pre = pre.copy()
    claims: list[np.ndarray] = []
    alphas: list[np.ndarray] = []
    for channel in range(3):
        shifted = coords[channel]
        if shifted is None:
            colour_pre = pre[:, :, :3]
            sampled_alpha = alpha
        else:
            sx, sy = shifted
            colour_pre = np.stack(
                [_sample(pre[:, :, plane], sx, sy) for plane in range(3)], axis=2
            )
            sampled_alpha = _sample(alpha, sx, sy)
        out_pre[:, :, channel] = colour_pre[:, :, channel]
        share = _channel_weights(colour_pre, sampled_alpha)[:, :, channel]
        claims.append(np.clip(sampled_alpha * share, 0.0, 1.0))
        alphas.append(sampled_alpha)
    a_out = np.maximum(
        np.maximum(np.maximum(claims[0], claims[1]), claims[2]),
        np.minimum(np.minimum(alphas[0], alphas[1]), alphas[2]),
    )
    a_out = np.clip(a_out, 0.0, 1.0).astype(np.float32)
    visible = a_out > _SHIFT_EPS
    colour = np.zeros(out_pre.shape[:2] + (3,), dtype=np.float32)
    colour[visible] = np.clip(out_pre[:, :, :3][visible] / a_out[visible, None], 0.0, 1.0)
    out = np.concatenate([colour, np.where(visible, a_out, np.float32(0.0))[:, :, None]], axis=2)
    return np.ascontiguousarray(np.clip(out, 0.0, 1.0), dtype=np.float32)


def _shift_rgba(source: np.ndarray, cfg: dict) -> Image:
    """Shift the RGB channels of a straight (H, W, 4) frame under the channel mask."""
    grid = _grid(source.shape[0], source.shape[1])
    coords: list[tuple[np.ndarray, np.ndarray] | None] = [None, None, None]
    for channel in range(3):
        if not cfg["channels"] & (1 << channel):
            continue
        coords[channel] = _coordinates(
            cfg["mode"], float(_DIRECTIONS[channel]), cfg["amount"], grid
        )
    return shift_channels_rgba(source, (coords[0], coords[1], coords[2]))


def shift(img: Image, params: Mapping[str, object] | None = None) -> Image:
    """Return the channel-shifted image, leaving the input untouched."""
    cfg = validate_params(params or {})
    source = np.asarray(img, dtype=np.float32)
    out = np.array(source, dtype=np.float32, copy=True, order="C")
    if cfg["amount"] == 0.0 or cfg["channels"] == 0:
        return out
    if source.ndim != 3 or source.shape[2] < 3:
        return out
    if source.shape[2] == 4:
        return _shift_rgba(source, cfg)
    grid = _grid(source.shape[0], source.shape[1])
    for channel in range(3):
        if not cfg["channels"] & (1 << channel):
            continue
        sx, sy = _coordinates(
            cfg["mode"], float(_DIRECTIONS[channel]), cfg["amount"], grid
        )
        out[:, :, channel] = _sample(source[:, :, channel], sx, sy)
    return np.clip(out, 0.0, 1.0, out=out)


@register_effect(
    "channel_shift", "Channel Shift", _PARAMS,
    starter={"amount": 8.0, "mode": "translate", "channels": DEFAULT_CHANNELS},
)
def channel_shift(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Apply the per-channel shift; deterministic, so rng is accepted but unused."""
    return shift(img, params)


channel_shift._supports_rgba = True
