"""Feedback buffer effect (CONTRACT §12).

Iterates ``f(n) = decay * T(f(n-1)) + input`` on a float32 RGB image,
normalising every frame so the recurrence cannot diverge.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from itertools import permutations

import numpy as np

from lattice import color
from lattice.registry import register_effect
from lattice.types import Image, ParamSpec

_TRANSFORMS: tuple[str, ...] = ("identity", "translate", "rotate", "scale", "displace")
_BLENDS: tuple[str, ...] = ("add", "max", "screen")
_ORIGINS: tuple[str, ...] = (
    "center",
    "top_left",
    "top_right",
    "bottom_left",
    "bottom_right",
    "left",
    "right",
    "top",
    "bottom",
)
_MAX_DECAY = 0.99
# Matches lattice.animation.MAX_ITERATIONS: past ~8 the echoes (decay ** k) add nothing.
_MAX_ITERATIONS = 8
# A pixel this faint is a hole: it carries no ink, so the source fills it back.
_ALPHA_EPS = 1e-4

# Labels are drawn from the frozen i18n catalogue (lattice.modes.dither/i18n/en.json),
# which is outside this card's owns; no catalogue entry may be added here.
_DECAY = ParamSpec("decay", "Strength", "float", 0.5, 0.0, _MAX_DECAY, 0.01)
_TRANSFORM = ParamSpec("transform", "Scale", "choice", "identity", choices=_TRANSFORMS,
                       composable=True)
# `amount` may go negative: `scale` reads it as "1 + amount/10", so a positive value zooms
# OUT and a negative one zooms IN. Clamped at 0 (the old bound) a negative amount became a
# factor of exactly 1.0, and `scale` silently collapsed into `identity` — the render
# scored 3/10 was not a bad setting, it was an effect doing nothing.
# No unit="px": translate and displace read it as a percentage of the image width, rotate as
# degrees and scale as a ratio, so one ParamSpec covers four units. A percentage is what makes
# the preview match the export: in absolute pixels, a shift of 10 px is visible on a 480 px
# proxy and invisible on a 3000 px export. Marking it "px" would have shrunk a rotation in the
# preview (glitch_03_sort_echo drifted by 0.016).
_AMOUNT = ParamSpec("amount", "Amount", "float", 2.0, -6.0, 32.0, 0.5,
                    active_when=(("transform", "!=", "identity"),))
_ITERATIONS = ParamSpec("iterations", "Iterations", "int", 1, 1, _MAX_ITERATIONS, 1,
                        active_when=(("transform", "!=", "identity"),))
_BLEND = ParamSpec("blend", "Ratio", "choice", "add", choices=_BLENDS)
# Where the transform pivots (rotate, scale) or is anchored (translate, displace: off centre,
# the shift ramps from 0 at the origin to full at the farthest point; "center" is the rigid,
# unanchored shift). Acts in every transform but identity, so the condition stays exact for
# composed names.
_ORIGIN = ParamSpec("origin", "Source", "choice", "center", choices=_ORIGINS,
                    active_when=(("transform", "!=", "identity"),))
# The heading, in degrees: 0 = right, 90 = down. Positive rotates clockwise on screen.
# Only translate and displace read it. `in` over the permutations without repeats keeps the
# condition right for composed names; shortcut: a name repeating a transform
# ("translate+translate") is not listed and hides the control.
_WITH_HEADING = tuple(
    "+".join(names)
    for size in range(1, len(_TRANSFORMS) + 1)
    for names in permutations(_TRANSFORMS, size)
    if {"translate", "displace"} & set(names)
)
_DIRECTION = ParamSpec("direction", "Angle", "float", 0.0, -180.0, 180.0, 5.0,
                       active_when=(("transform", "in", _WITH_HEADING),))
# Wet/dry: how much of the echoed buffer is mixed back over the untouched source. The
# recurrence adds every echo to the input, so `iterations` lifts the mean from 0.43 to 0.73
# and the result reads pastel: every image with feedback becomes washed out.
# At 0 you get the source back, at 1 the full loop — the control the effect was missing.
_MIX = ParamSpec("mix", "Intensity", "float", 1.0, 0.0, 1.0, 0.05)
_PARAMS = (_DECAY, _TRANSFORM, _AMOUNT, _ITERATIONS, _BLEND, _ORIGIN, _DIRECTION, _MIX)


def _transform_names(value: object) -> tuple[str, ...]:
    """Return the ordered, validated transform names from a choice or a sequence."""
    if isinstance(value, str):
        names = tuple(part for part in value.replace(",", "+").split("+") if part)
    elif isinstance(value, Sequence):
        names = tuple(str(part) for part in value)
    else:
        names = (str(value),)
    if not names:
        names = ("identity",)
    for name in names:
        if name not in _TRANSFORMS:
            raise ValueError(f"unknown feedback transform: {name!r}")
    return names


def validate_params(params: Mapping[str, object]) -> dict:
    """Validate feedback options, rejecting decay >= 1 and naming the offending value."""
    decay = float(params.get("decay", 0.5))
    if not np.isfinite(decay):
        raise ValueError(f"decay must be finite, got {decay!r}")
    if decay >= 1.0:
        raise ValueError(f"decay must be below 1, got {decay!r}")
    blend = str(params.get("blend", "add"))
    if blend not in _BLENDS:
        raise ValueError(f"unknown feedback blend: {blend!r}")
    return {
        "decay": float(np.clip(decay, 0.0, _MAX_DECAY)),
        "transform": _transform_names(params.get("transform", "identity")),
        "amount": float(np.clip(float(str(params.get("amount", 2.0))), -6.0, 32.0)),
        "iterations": max(1, int(params.get("iterations", 1))),
        "blend": blend,
        "origin": _origin_name(params.get("origin", "center")),
        "direction": float(np.clip(float(str(params.get("direction", 0.0))), -180.0, 180.0)),
        "mix": float(np.clip(float(str(params.get("mix", 1.0))), 0.0, 1.0)),
    }


def _origin_name(value: object) -> str:
    """Return the validated origin name, naming the offending value."""
    name = str(value)
    if name not in _ORIGINS:
        raise ValueError(f"unknown feedback origin: {name!r}")
    return name


def _origin_point(name: str, height: int, width: int) -> tuple[float, float]:
    """Return the pivot for `name` in pixel coordinates (x, y)."""
    cx, cy = (width - 1) / 2.0, (height - 1) / 2.0
    points = {
        "center": (cx, cy),
        "top_left": (0.0, 0.0),
        "top_right": (float(width - 1), 0.0),
        "bottom_left": (0.0, float(height - 1)),
        "bottom_right": (float(width - 1), float(height - 1)),
        "left": (0.0, cy),
        "right": (float(width - 1), cy),
        "top": (cx, 0.0),
        "bottom": (cx, float(height - 1)),
    }
    return points[name]


def _anchor_weight(
    name: str, xs: np.ndarray, ys: np.ndarray, height: int, width: int
) -> np.float32 | np.ndarray:
    """Return the per-pixel share of a shift: 1 for "center", else a ramp from the origin."""
    if name == "center":
        return np.float32(1.0)
    px, py = _origin_point(name, height, width)
    reach = max(np.hypot(max(px, width - 1 - px), max(py, height - 1 - py)), 1.0)
    return (np.hypot(xs - np.float32(px), ys - np.float32(py)) / np.float32(reach)).astype(
        np.float32
    )


def _grid(height: int, width: int) -> tuple[np.ndarray, np.ndarray]:
    """Return float32 (H, W) y and x coordinate maps."""
    ys = np.arange(height, dtype=np.float32)[:, None]
    xs = np.arange(width, dtype=np.float32)[None, :]
    return np.broadcast_to(ys, (height, width)), np.broadcast_to(xs, (height, width))


def _displacement_field(
    rng: np.random.Generator, height: int, width: int, amount: float
) -> tuple[np.ndarray, np.ndarray]:
    """Return seeded float32 sample coordinates for the displace transform."""
    ys, xs = _grid(height, width)
    scale = np.float32(amount) * np.float32(width) / np.float32(100.0)
    dx = (rng.random((height, width), dtype=np.float32) - np.float32(0.5)) * scale
    dy = (rng.random((height, width), dtype=np.float32) - np.float32(0.5)) * scale
    return xs - dx, ys - dy


def _sample(channel: np.ndarray, sx: np.ndarray, sy: np.ndarray) -> np.ndarray:
    """Bilinearly sample a 2-D channel at float coordinates, clamping to the edges."""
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


def _apply_transform(
    frame: np.ndarray,
    name: str,
    amount: float,
    grid: tuple[np.ndarray, np.ndarray],
    field: tuple[np.ndarray, np.ndarray] | None,
    origin: str = "center",
    direction: float = 0.0,
) -> np.ndarray:
    """Apply one spatial transform by bilinear sampling with replicated edges.

    `origin` moves the pivot of `rotate`/`scale`; for `translate` and `displace` it anchors
    the shift (0 at the origin, full at the farthest point, rigid when "center").
    `direction` gives `translate` a heading instead of the fixed "slide right" and biases
    `displace` so the echo can drift instead of jittering around zero.
    """
    if name == "identity":
        return frame
    ys, xs = grid
    height, width = frame.shape[:2]
    pivot_x, pivot_y = _origin_point(origin, height, width)
    if name in ("translate", "displace"):
        weight = _anchor_weight(origin, xs, ys, height, width)
    if name == "translate":
        angle = np.float32(np.deg2rad(np.float32(direction)))
        # amount is a percentage of the width, so the echo moves by the same fraction at any
        # resolution. Screen convention, not maths: heading 0 sends the echo right, 90 sends
        # it DOWN. The sampling grid moves the opposite way to the visible image, hence the
        # minus on both axes: with a plus on Y the echo climbed when the user asked for "down".
        shift = np.float32(amount) * np.float32(width) / np.float32(100.0)
        sx = xs - weight * shift * np.float32(np.cos(angle))
        sy = ys - weight * shift * np.float32(np.sin(angle))
    elif name == "rotate":
        angle = np.float32(np.deg2rad(np.float32(amount)))
        cos_a, sin_a = np.float32(np.cos(angle)), np.float32(np.sin(angle))
        ox, oy = xs - np.float32(pivot_x), ys - np.float32(pivot_y)
        sx = np.float32(pivot_x) + cos_a * ox - sin_a * oy
        sy = np.float32(pivot_y) + sin_a * ox + cos_a * oy
    elif name == "scale":
        # amount = -10 would make the factor exactly 0 and divide by zero. The bound is
        # -6 (factor 0.4): below that the second echo is 1% of the size and the
        # recursion collapses into a single dot, which reads as a defect.
        factor = np.float32(1.0 + amount / 10.0)
        sx = np.float32(pivot_x) + (xs - np.float32(pivot_x)) / factor
        sy = np.float32(pivot_y) + (ys - np.float32(pivot_y)) / factor
    else:
        assert field is not None
        sx, sy = field
        angle = np.float32(np.deg2rad(np.float32(direction)))
        reach = np.float32(amount) * np.float32(width) / np.float32(400.0)
        drift_x = reach * np.float32(np.cos(angle))
        drift_y = -reach * np.float32(np.sin(angle))
        # The field already holds xs - jitter: the anchor scales the whole shift.
        sx, sy = xs + (sx + drift_x - xs) * weight, ys + (sy + drift_y - ys) * weight
    out = np.empty_like(frame)
    for channel in range(frame.shape[2]):
        out[:, :, channel] = _sample(frame[:, :, channel], sx, sy)
    return np.clip(out, 0.0, 1.0, out=out)


def _compose(
    frame: np.ndarray,
    names: tuple[str, ...],
    amount: float,
    grid: tuple[np.ndarray, np.ndarray],
    field: tuple[np.ndarray, np.ndarray] | None,
    origin: str = "center",
    direction: float = 0.0,
) -> np.ndarray:
    """Apply the transforms in order, so T is composable."""
    for name in names:
        frame = _apply_transform(frame, name, amount, grid, field, origin, direction)
    return frame


def _mix(damped: np.ndarray, source: np.ndarray, blend: str) -> np.ndarray:
    """Combine the damped previous frame with the fixed input under `blend`."""
    if blend == "add":
        return damped + source
    if blend == "max":
        return np.maximum(damped, source)
    one = np.float32(1.0)
    return one - (one - damped) * (one - source)


def _normalise(frame: np.ndarray) -> np.ndarray:
    """Scale a frame into [0, 1] by its colour peak when needed, then clip.

    The peak is read on the RGB planes only. On a premultiplied RGBA frame the alpha
    plane always holds a full 1.0 wherever the subject is opaque, so including it in
    the peak would divide the colours by the coverage instead of by the colour energy:
    the ``add`` blend would stop accumulating and the opaque render would drift away
    from the RGB path.
    """
    peak = float(frame[..., :3].max())
    if peak > 1.0:
        frame = frame / np.float32(peak)
    return np.clip(frame, 0.0, 1.0).astype(np.float32, copy=False)


def iterate(
    img: Image,
    params: Mapping[str, object],
    rng: np.random.Generator,
    iterations: int | None = None,
    buffer: Image | None = None,
) -> Image:
    """Run the feedback recurrence for `iterations` steps and return the final buffer.

    On an RGBA frame the whole recurrence runs in premultiplied alpha: the transforms
    interpolate coverages with their colours, every blend combines them as light, and a
    trail that drifts over the void carries its alpha with it. The straight result then
    regains at least the coverage and the colour of the source, so the opaque part of the
    frame does not turn translucent just because the loop renormalised itself.
    """
    cfg = validate_params(params)
    source = np.asarray(img, dtype=np.float32)
    rgba = color.is_rgba(source)
    height, width = source.shape[:2]
    start = source if buffer is None else np.asarray(buffer, dtype=np.float32)
    work = source
    if rgba:
        work = color.premultiply(source)
        buf = color.premultiply(start) if color.is_rgba(start) else color.premultiply(
            np.concatenate([start[:, :, :3], np.ones_like(start[:, :, :1])], axis=2)
        )
    else:
        buf = np.asarray(start, dtype=np.float32)
    buf = np.array(buf, dtype=np.float32, copy=True)
    if cfg["decay"] == 0.0:
        return color.unpremultiply(buf) if rgba else np.ascontiguousarray(buf, dtype=np.float32)
    steps = cfg["iterations"] if iterations is None else max(1, int(iterations))
    grid = _grid(height, width)
    field = (
        _displacement_field(rng, height, width, cfg["amount"])
        if "displace" in cfg["transform"]
        else None
    )
    decay = np.float32(cfg["decay"])
    for _ in range(steps):
        transformed = _compose(buf, cfg["transform"], cfg["amount"], grid, field,
                              cfg["origin"], cfg["direction"])
        buf = _normalise(_mix(decay * transformed, work, cfg["blend"]))
    # The loop always sums its echoes onto the input, so a long run lifts the mean well above
    # the source (0.43 -> 0.73 measured) and everything reads pastel. `mix` blends the looped
    # buffer back over the untouched source, which is the only way to keep blacks and
    # saturation while still having echoes.
    weight = np.float32(cfg["mix"])
    if weight < 1.0:
        buf = _normalise(work * (np.float32(1.0) - weight) + buf * weight)
    if rgba:
        return _restore_coverage(color.unpremultiply(buf), source)
    return np.ascontiguousarray(buf, dtype=np.float32)


def _restore_coverage(straight: np.ndarray, source: np.ndarray) -> np.ndarray:
    """Give the looped RGBA frame back at least the coverage and the colour of the source.

    Renormalising the recurrence divides colour and alpha by the same peak, so the loop
    keeps the straight colours but can lower the coverage: the colour is right, the
    subject has turned faintly transparent. Raising the alpha to the source's restores
    the opacity without touching the colour, and where the loop holds nothing but a hole
    the source pixel itself fills it.
    """
    out = np.array(straight, dtype=np.float32, copy=True)
    # Only a hole where the source itself carries ink: a pixel that is transparent in
    # the source holds no legitimate colour, so its hidden RGB must never be reinjected.
    hole = (out[:, :, 3] <= _ALPHA_EPS) & (source[:, :, 3] > _ALPHA_EPS)
    out[:, :, :3][hole] = source[:, :, :3][hole]
    out[:, :, 3] = np.maximum(out[:, :, 3], source[:, :, 3])
    return np.ascontiguousarray(np.clip(out, 0.0, 1.0), dtype=np.float32)


# Starter: a rightward smear of 12 px over 4 echoes, clearly visible at once.
_STARTER = {"transform": "translate", "amount": 4.0, "iterations": 4, "decay": 0.8, "mix": 0.8}


@register_effect("feedback", "Feedback Buffer", _PARAMS, starter=_STARTER)
def feedback(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Iterate a normalised feedback buffer under the selected transform and blend."""
    return iterate(img, params, rng)


feedback._supports_rgba = True
