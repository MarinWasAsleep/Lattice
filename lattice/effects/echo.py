"""Echo effect (CONTRACT §13, mechanics lot 6.1).

Ghosts of the frame, each one attenuated and pushed further out:

    alpha_i    = (1 - decay) ** i
    position_i = position + i * (offset_x, offset_y)
    colour_i   = the ghost's colour faded toward the background by i / count

``i`` runs from 1 to ``count - 1``: ``i = 0`` is the frame itself, so ``count = 1``
lays no ghost at all and is the identity. ``alpha_i`` falls as ``i`` grows and the
ghosts are laid down back to front, so the nearest one wins where they overlap.

An effect only ever receives the flattened frame, never a layer beneath it, so "the
background" is the black of the float32 canvas: a ghost faded by ``i / count``
darkens toward black, it does not reveal what an earlier effect painted there.
With both offsets at 0 and ``colour_fade`` at 0 every ghost reproduces the source
exactly, so that combination returns the source unchanged whatever ``count`` and
``decay`` say; with ``colour_fade`` above 0 the ghosts pile up over the frame itself
and darken it, which is the echo's overlap and not a defect.

Nothing here is seeded: the ghosts are a function of the frame and the parameters,
so the same frame, parameters and rng state give the same bytes.
"""

from __future__ import annotations

import numpy as np

from lattice import color
from lattice.registry import register_effect
from lattice.types import Image, ParamSpec

_MAX_COUNT = 16
_MAX_DECAY = 0.99
_MAX_OFFSET = 64
# The ghost fades toward the frame's own background, which for a float32 frame with
# nothing behind it is black.
_BACKGROUND = np.float32(0.0)

# Labels are keys of the frozen i18n catalogue (lattice.modes.dither/i18n/en.json),
# which is outside this card's owns; the catalogue has no "Offset X"/"Offset Y" pair,
# so the two axes borrow the generic spacing keys, in declared order x then y.
_PARAMS = (
    ParamSpec("count", "Count", "int", 6, 1, _MAX_COUNT, 1),
    ParamSpec("decay", "Decay", "float", 0.75, 0.0, _MAX_DECAY, 0.01),
    ParamSpec("offset_x", "Offset X", "int", 3, -_MAX_OFFSET, _MAX_OFFSET, 1, unit="px"),
    ParamSpec("offset_y", "Offset Y", "int", 0, -_MAX_OFFSET, _MAX_OFFSET, 1, unit="px"),
    ParamSpec("colour_fade", "Fade", "float", 0.5, 0.0, 1.0, 0.01),
)


def _as_rgb(img: Image) -> np.ndarray:
    """Return img as a float32 (H, W, 3) frame, rejecting any other shape by name."""
    data = np.asarray(img, dtype=np.float32)
    if data.ndim != 3 or data.shape[2] != 3:
        raise ValueError(f"echo needs an (H, W, 3) frame, got shape {data.shape}")
    return data


def _has_alpha(img: Image) -> bool:
    """Return True when img carries four channels, its last one being straight alpha."""
    return color.is_rgba(np.asarray(img))


def _options(params: dict) -> tuple[int, float, int, int, float]:
    """Return the clipped count, decay, both offsets and the colour fade."""
    count = max(1, min(int(params.get("count", 6)), _MAX_COUNT))
    decay = float(np.clip(float(params.get("decay", 0.75)), 0.0, _MAX_DECAY))
    offset_x = max(-_MAX_OFFSET, min(int(params.get("offset_x", 3)), _MAX_OFFSET))
    offset_y = max(-_MAX_OFFSET, min(int(params.get("offset_y", 0)), _MAX_OFFSET))
    fade = float(np.clip(float(params.get("colour_fade", 0.5)), 0.0, 1.0))
    return count, decay, offset_x, offset_y, fade


def _moved(source: np.ndarray, dx: int, dy: int) -> np.ndarray:
    """Return source shifted right by dx and down by dy pixels, replicating the edge."""
    height, width = source.shape[:2]
    # Sampling the neighbour of an edge replicates that edge instead of wrapping it,
    # which would smuggle a ghost of the opposite border into the frame.
    sx = np.clip(np.arange(width) - dx, 0, width - 1)
    sy = np.clip(np.arange(height) - dy, 0, height - 1)
    return source[np.ix_(sy, sx)]


def _faded(ghost: np.ndarray, weight: float) -> np.ndarray:
    """Return ghost blended toward the background by weight, 0 keeping it untouched."""
    level = np.float32(weight)
    return ghost * (np.float32(1.0) - level) + _BACKGROUND * level


_STARTER = {"count": 6, "decay": 0.75, "offset_x": 10, "offset_y": 4, "colour_fade": 0.5}


@register_effect("echo", "Echo", _PARAMS, starter=_STARTER)
def echo(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Lay count-1 fading, shifted ghosts of the frame behind it.

    On RGBA the ghosts are laid in premultiplied alpha: every ghost carries its own
    coverage, the colour fade dims the ghost's colour while its coverage travels
    untouched, and the last ghost wins where two overlap. Compositing is a proper
    premultiplied ``over``, so on an opaque frame it reduces to the RGB expression
    exactly. A subject on a transparent background therefore trails semi-transparent
    copies of itself into the void, with no dark belt between the trail and the holes,
    and the original subject never loses opacity.
    """
    source = np.asarray(img, dtype=np.float32)
    rgba = _has_alpha(source)
    frame = color.premultiply(source) if rgba else _as_rgb(source)
    count, decay, offset_x, offset_y, fade = _options(params)
    # i = 0 is the frame itself: no ghost left to lay, or every ghost identical to the
    # frame and faded by nothing, and the effect is the identity.
    if count <= 1 or (offset_x == 0 and offset_y == 0 and fade == 0.0):
        return np.ascontiguousarray(source, dtype=np.float32)
    out = np.array(frame, dtype=np.float32, copy=True)
    one = np.float32(1.0)
    for step in range(count - 1, 0, -1):
        weight = np.float32((1.0 - decay) ** step)
        level = fade * step / count
        if rgba:
            ghost = _moved(frame, step * offset_x, step * offset_y)
            if level > 0.0:
                # The fade darkens the ghost's colour only: its alpha is the coverage of
                # the pixels it copies and must not be attenuated, or an opaque subject
                # would turn translucent.
                ghost = ghost.copy()
                ghost[:, :, :3] *= np.float32(1.0 - level)
            # Premultiplied over: the ghost's own coverage is the source term, so the
            # opaque subject (alpha == 1) keeps alpha == 1 and the blend matches RGB.
            out = out * (one - weight * ghost[:, :, 3:]) + ghost * weight
        else:
            ghost = _faded(_moved(frame, step * offset_x, step * offset_y), level)
            out = out * (one - weight) + ghost * weight
    if rgba:
        return color.unpremultiply(np.clip(out, 0.0, 1.0))
    return np.ascontiguousarray(np.clip(out, 0.0, 1.0), dtype=np.float32)


echo._supports_rgba = True
