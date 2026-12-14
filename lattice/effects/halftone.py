"""CMYK halftone post-effect (CONTRACT §15.2)."""

from __future__ import annotations

import numpy as np

from lattice.color import merge_alpha
from lattice.dither.halftone import coverage, spot_function
from lattice.registry import register_effect
from lattice.types import Image, ParamSpec

# Colour under a (nearly) transparent pixel is dropped: no CMYK dots in the void.
_ALPHA_EPS = 1e-4

_CMYK_SHAPES = ("round", "square", "diamond", "ellipse")
_REFERENCE_DPI = 300.0
_ANGLES = (15.0, 75.0, 0.0, 45.0)

_LPI = ParamSpec("lpi", "Lines per inch", "int", 60, 20, 200, 1)
_DOT_SHAPE = ParamSpec("dot_shape", "Dot shape", "choice", "round", choices=_CMYK_SHAPES)
_BLACK_PULLOUT = ParamSpec("black_pullout", "Black pullout", "float", 0.5, 0.0, 1.0, 0.05)
_OVERSAMPLE = ParamSpec("oversample", "Oversample", "int", 2, 1, 4, 1)
_INK_COLORS = ParamSpec("ink_colors", "Ink colours", "bool", False)
_ANGLE_C = ParamSpec("angle_c", "Cyan angle", "float", _ANGLES[0], 0.0, 180.0, 1.0)
_ANGLE_M = ParamSpec("angle_m", "Magenta angle", "float", _ANGLES[1], 0.0, 180.0, 1.0)
_ANGLE_Y = ParamSpec("angle_y", "Yellow angle", "float", _ANGLES[2], 0.0, 180.0, 1.0)
_ANGLE_K = ParamSpec("angle_k", "Black angle", "float", _ANGLES[3], 0.0, 180.0, 1.0)

_PARAMS = (
    _LPI,
    _DOT_SHAPE,
    _BLACK_PULLOUT,
    _OVERSAMPLE,
    _INK_COLORS,
    _ANGLE_C,
    _ANGLE_M,
    _ANGLE_Y,
    _ANGLE_K,
)

_INKS = np.array(
    [[0.0, 1.0, 1.0], [1.0, 0.0, 1.0], [1.0, 1.0, 0.0], [0.0, 0.0, 0.0]],
    dtype=np.float32,
)


def plates(img: Image, black_pullout: float) -> tuple[np.ndarray, ...]:
    """Return the C, M, Y and K ink amounts of every pixel.

    ``black_pullout`` moves the grey component out of C, M and Y and into K: at 0
    the black plate is empty and the three chromatic plates carry everything, at 1
    the grey component is entirely on K.
    """
    work = np.asarray(img, dtype=np.float32)
    cyan = np.float32(1.0) - work[:, :, 0]
    magenta = np.float32(1.0) - work[:, :, 1]
    yellow = np.float32(1.0) - work[:, :, 2]
    black = np.minimum(np.minimum(cyan, magenta), yellow)
    pull = np.float32(black_pullout)
    return (
        cyan - black * pull,
        magenta - black * pull,
        yellow - black * pull,
        black * pull,
    )


def _screen(
    plate: np.ndarray,
    spot,
    cell_size: float,
    angle: float,
    oversample: int,
    alpha: np.ndarray | None = None,
) -> np.ndarray:
    """Return the ink coverage of one plate, screened at angle.

    When ``alpha`` is given, the cell mean is alpha-weighted so the transparent
    background (hidden black) never drags the CMYK plates of a border cell.
    """
    return coverage(np.float32(1.0) - plate, spot, cell_size, angle, oversample, alpha=alpha)


@register_effect(
    "halftone_cmyk", "CMYK Halftone", _PARAMS,
    starter={"lpi": 45, "dot_shape": "round", "black_pullout": 0.5, "oversample": 2,
             "ink_colors": True},
)
def halftone_cmyk(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Screen the four CMYK plates at the print angles and recombine them.

    On an (H, W, 4) frame the plates are screened from the RGB planes with an
    alpha-weighted cell mean (the transparent background does not pollute the CMYK),
    and the original alpha is reattached untouched, with rgb zeroed where
    alpha <= _ALPHA_EPS so no ink dots appear in the transparent void.
    """
    source = np.asarray(img, dtype=np.float32)
    rgba = source.ndim == 3 and source.shape[2] == 4
    rgb = source[:, :, :3] if rgba else source
    alpha = source[:, :, 3] if rgba else None
    spot = spot_function(str(params["dot_shape"]))
    cell_size = max(1.0, _REFERENCE_DPI / float(params["lpi"]))
    oversample = int(params["oversample"])
    angles = (
        float(params.get("angle_c", _ANGLES[0])),
        float(params.get("angle_m", _ANGLES[1])),
        float(params.get("angle_y", _ANGLES[2])),
        float(params.get("angle_k", _ANGLES[3])),
    )
    coverages = [
        _screen(plate, spot, cell_size, angle, oversample, alpha)
        for plate, angle in zip(plates(rgb, float(params["black_pullout"])), angles, strict=True)
    ]
    if bool(params["ink_colors"]):
        out = np.ones(rgb.shape, dtype=np.float32)
        for ink, amount in zip(_INKS, coverages, strict=True):
            out *= np.float32(1.0) - amount[:, :, None] * (np.float32(1.0) - ink)
        result = np.ascontiguousarray(np.clip(out, 0.0, 1.0), dtype=np.float32)
    else:
        total = np.clip(sum(coverages), 0.0, 1.0)
        grey = np.float32(1.0) - total
        result = np.ascontiguousarray(np.repeat(grey[:, :, None], 3, axis=2), dtype=np.float32)
    if rgba:
        assert alpha is not None
        merged = merge_alpha(result, alpha)
        merged[:, :, :3][merged[:, :, 3] <= _ALPHA_EPS] = 0.0
        return np.ascontiguousarray(merged, dtype=np.float32)
    return result


halftone_cmyk._supports_rgba = True
