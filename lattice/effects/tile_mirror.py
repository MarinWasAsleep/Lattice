"""Seamless tile effect (CONTRACT §13, mechanics lot 6.2).

    out(x, y) = in(mirror((x + phase_x) mod W), mirror((y + phase_y) mod H))

The tile is the top-left ``tile_w x tile_h`` block of the frame: the effect folds and
repeats that block over the whole frame instead of showing the frame once. Nothing
outside the block is read, so a frame that is already one tile is reproduced as is.

``mirror`` reflects every other tile, which gives the pattern a period of
``2 * tile_w`` horizontally: ``tile_w`` columns forward, then ``tile_w`` columns
back. Column ``tile_w`` therefore repeats column ``tile_w - 1`` — the seam is
continuous — while column 0 never meets the block's last column, which is what makes
the tiling seamless. Without the mirror the period is ``tile_w`` and the seam shows.

``phase_x``/``phase_y`` slide the pattern by that many pixels before it is folded, so
an integer phase animates the tiling. Sampling uses integer indices, so nothing is
interpolated and the identity case is exact. A tile larger than the frame is clipped
to the frame, which is why a tile equal to the frame, with a zero phase, is the
identity.
"""

from __future__ import annotations

import numpy as np

from lattice.registry import register_effect
from lattice.types import Image, ParamSpec

_MAX_TILE = 1024
_MAX_PHASE = 4096

# Labels are keys of the frozen i18n catalogue (lattice.modes.dither/i18n/en.json),
# which is outside this card's owns. The tile is a size in pixels, hence "Cell size";
# the fold reverses direction every other tile, which is exactly what the catalogue's
# "Serpentine" names.
_PARAMS = (
    ParamSpec("tile_w", "Tile width", "int", 64, 1, _MAX_TILE, 1, unit="px"),
    ParamSpec("tile_h", "Tile height", "int", 64, 1, _MAX_TILE, 1, unit="px"),
    ParamSpec("mirror", "Mirror", "bool", True),
    ParamSpec("phase_x", "Phase X", "int", 0, -_MAX_PHASE, _MAX_PHASE, 1, unit="px"),
    ParamSpec("phase_y", "Phase Y", "int", 0, -_MAX_PHASE, _MAX_PHASE, 1, unit="px"),
)


def _as_rgb(img: Image) -> np.ndarray:
    """Return img as a float32 (H, W, 3 or 4) frame, rejecting any other shape by name.

    The tiling only indexes pixels, so a fourth channel rides along untouched.
    """
    data = np.asarray(img, dtype=np.float32)
    if data.ndim != 3 or data.shape[2] not in (3, 4):
        raise ValueError(f"tile_mirror needs an (H, W, 3) frame, got shape {data.shape}")
    return data


def _tile(value: object, size: int) -> int:
    """Return the effective tile size on one axis: clipped to [1, size]."""
    return max(1, min(int(value), _MAX_TILE, size))


def _axis(size: int, tile: int, phase: int, mirror: bool) -> np.ndarray:
    """Return the source index of every output pixel along one axis."""
    # Python's modulo is non-negative, so a negative phase wraps onto the far side
    # instead of reading out of bounds.
    wrapped = (np.arange(size, dtype=np.int64) + phase) % size
    if not mirror:
        return (wrapped % tile).astype(np.intp)
    period = 2 * tile
    folded = wrapped % period
    # First half of the period reads forward, second half reads back: the fold.
    return np.where(folded < tile, folded, period - 1 - folded).astype(np.intp)


@register_effect(
    "tile_mirror", "Tile (mirror)", _PARAMS,
    starter={"tile_w": 96, "tile_h": 96, "mirror": True, "phase_x": 0, "phase_y": 0},
)
def tile_mirror(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Fold the frame's first tile and repeat it over the whole frame.

    The tiling is an integer permutation of whole pixels, so an RGBA frame keeps its
    own coverage: a hole in the tile stays a hole wherever the tile is repeated, and no
    opaque fill is ever invented at a seam.
    """
    source = _as_rgb(img)
    height, width = source.shape[:2]
    tile_w = _tile(params.get("tile_w", 64), width)
    tile_h = _tile(params.get("tile_h", 64), height)
    mirror = bool(params.get("mirror", True))
    phase_x = int(np.clip(int(params.get("phase_x", 0)), -_MAX_PHASE, _MAX_PHASE))
    phase_y = int(np.clip(int(params.get("phase_y", 0)), -_MAX_PHASE, _MAX_PHASE))
    if tile_w == width and tile_h == height and phase_x == 0 and phase_y == 0:
        return np.ascontiguousarray(source, dtype=np.float32)
    sx = _axis(width, tile_w, phase_x, mirror)
    sy = _axis(height, tile_h, phase_y, mirror)
    out = source[np.ix_(sy, sx)]
    return np.ascontiguousarray(np.clip(out, 0.0, 1.0), dtype=np.float32)


tile_mirror._supports_rgba = True
