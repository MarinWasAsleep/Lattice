"""Directional fade effect (CONTRACT §13, mechanics lot 6.3).

A front sweeps across the frame along ``angle`` and the frame fades toward ``colour``
behind it:

    covered(x, y) = max(0, proj(x, y))
    alpha(x, y)   = clamp((front - covered(x, y)) / feather, 0, 1)
    out           = in * (1 - alpha) + colour * alpha

``proj`` projects the pixel on the axis given by ``angle`` (0 = right, 90 = down, the
screen convention ``feedback`` uses) and is measured from ``origin``: ``covered`` is
the ground the front has already taken, so the fade starts at the origin and travels
away from it, and everything behind the origin counts as covered from the start —
otherwise moving the origin would shift the projection and the frame's span by the
same amount and change nothing at all.

``progress`` runs the front across that ground, with one feather of margin at each
end: 0 leaves the frame untouched, 1 puts the colour everywhere. ``feather`` is the
softness of the front in pixels, and 0 is the limit of the formula — a step between
two neighbouring pixels with no intermediate value. An origin on the far side of the
frame leaves no ground to sweep, so there the whole frame fades evenly instead.

HONESTY: this is a directional fade, not a reveal. A reveal would need the
unprocessed source, and an effect in a chain never receives it: it is handed the
frame as the earlier effects left it, with nothing behind. So a wipe can only paint
the frame toward ``colour``; it can never bring back what an earlier effect removed.
The reveal itself belongs to the animation of a mode switch, which still holds the
source, not to an effect.
"""

from __future__ import annotations

import numpy as np

from lattice import color
from lattice.effects.feedback import _ORIGINS, _origin_point
from lattice.registry import register_effect
from lattice.types import Image, ParamSpec

# ParamSpec has no text kind and the registry is frozen (D3), so the fade colour is a
# fixed menu of hex values: a preset can only carry a value the menu offers.
_COLOURS: tuple[str, ...] = (
    "#000000",
    "#ffffff",
    "#ff0000",
    "#00ff00",
    "#0000ff",
    "#00ffff",
    "#ff00ff",
    "#ffff00",
)
# A zero feather is the limit of the formula, not a division by zero: at this width no
# pixel can fall inside the band, so the fade is the step it converges to.
_MIN_FEATHER = 1e-3
_HEX_BASE = 16

# Labels are keys of the frozen i18n catalogue (lattice.modes.dither/i18n/en.json),
# which is outside this card's owns. The origin names are feedback's, imported so the
# two effects cannot drift apart on what "top_left" means.
_PARAMS = (
    ParamSpec("angle", "Angle", "float", 0.0, 0.0, 360.0, 5.0),
    ParamSpec("progress", "Progress", "float", 0.5, 0.0, 1.0, 0.01),
    ParamSpec("feather", "Feather", "float", 8.0, 0.0, 64.0, 0.5, unit="px"),
    ParamSpec("colour", "Colour", "choice", "#000000", choices=_COLOURS),
    ParamSpec("origin", "Origin", "choice", "center", choices=_ORIGINS),
)


def _as_rgb(img: Image) -> np.ndarray:
    """Return img as a float32 (H, W, 3 or 4) frame, rejecting any other shape by name.

    A fourth channel is carried along: the front paints colour and coverage together.
    """
    data = np.asarray(img, dtype=np.float32)
    if data.ndim != 3 or data.shape[2] not in (3, 4):
        raise ValueError(f"wipe needs an (H, W, 3) frame, got shape {data.shape}")
    return data


def _has_alpha(img: np.ndarray) -> bool:
    """Return True when img carries four channels, its last one being straight alpha."""
    return color.is_rgba(img)


def _colour(value: object) -> np.ndarray:
    """Return the fade colour named by value as a float32 RGB triple."""
    text = str(value).strip().lower()
    if text not in _COLOURS:
        raise ValueError(f"unknown wipe colour: {value!r}")
    digits = text.lstrip("#")
    return np.array(
        [int(digits[i : i + 2], _HEX_BASE) / 255.0 for i in (0, 2, 4)], dtype=np.float32
    )


def _projection(angle: float, origin: str, height: int, width: int) -> np.ndarray:
    """Return the (H, W) projection of every pixel on the fade axis, in pixels."""
    radians = np.deg2rad(np.float64(angle))
    cos, sin = float(np.cos(radians)), float(np.sin(radians))
    origin_x, origin_y = _origin_point(origin, height, width)
    xs = np.arange(width, dtype=np.float64) - origin_x
    ys = np.arange(height, dtype=np.float64) - origin_y
    return ys[:, None] * sin + xs[None, :] * cos


def _alpha(progress: float, feather: float, projection: np.ndarray) -> np.ndarray:
    """Return the (H, W) float32 fade weight of the front at progress."""
    covered = np.maximum(projection, 0.0)
    far = float(covered.max())
    width = max(feather, _MIN_FEATHER)
    # One feather of margin at each end is what makes both ends exact: the front
    # starts behind the origin at 0 and ends past the far edge at 1, so no pixel keeps a
    # fraction of the frame when the fade is meant to be complete.
    front = -width + progress * (far + 2.0 * width)
    return np.clip((front - covered) / width, 0.0, 1.0).astype(np.float32)


@register_effect(
    "wipe", "Wipe", _PARAMS,
    starter={"angle": 35.0, "progress": 0.5, "feather": 24.0, "colour": "#000000",
             "origin": "center"},
)
def wipe(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Fade the frame toward a colour along a front set by angle and progress.

    On RGBA the front paints in premultiplied alpha toward the opaque fade colour: the
    colour and the coverage advance together, so a subject fading into the wipe keeps
    its edge colour instead of darkening through the transparent part of the frame.
    """
    source = _as_rgb(img)
    height, width = source.shape[:2]
    angle = float(params.get("angle", 0.0))
    progress = float(np.clip(float(params.get("progress", 0.5)), 0.0, 1.0))
    feather = float(np.clip(float(params.get("feather", 8.0)), 0.0, 64.0))
    colour = _colour(params.get("colour", "#000000"))
    origin = str(params.get("origin", "center"))
    if origin not in _ORIGINS:
        raise ValueError(f"unknown wipe origin: {origin!r}")
    fade = _alpha(progress, feather, _projection(angle, origin, height, width))[:, :, None]
    one = np.float32(1.0)
    if _has_alpha(source):
        target = np.concatenate([colour, np.ones(1, dtype=np.float32)])
        out = color.premultiply(source) * (one - fade) + target[None, None, :] * fade
        return color.unpremultiply(np.clip(out, 0.0, 1.0))
    out = source * (one - fade) + colour[None, None, :] * fade
    return np.ascontiguousarray(np.clip(out, 0.0, 1.0), dtype=np.float32)


wipe._supports_rgba = True
