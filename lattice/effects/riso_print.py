"""Real-time Risograph print effect: spot separation, plate misregistration, ink and paper.

The image is separated into at most ``max_inks`` spot plates (lattice.riso), each plate
is shifted by a growing misregistration offset, softened by dot gain and modulated by
low-frequency roller noise, then the plates are overprinted on the chosen paper stock
with lattice.riso.preview_overprint in the requested mix mode (spectral Kubelka-Munk by
default). A paper fibre grain is finally multiplied over the result.

Pure NumPy engine: no Qt import. Registered as ``riso_print`` when this module is imported.
"""

from __future__ import annotations

import math

import numpy as np

from lattice import color, riso
from lattice.registry import register_effect
from lattice.types import Image, ParamSpec

# Paper stocks offered by the "paper" choice, as #RRGGBB hex.
_PAPERS: dict[str, str] = {
    "cream": "#F7F4EA",
    "white": "#FFFFFF",
    "kraft": "#D7BE9A",
    "newsprint": "#DEDACF",
}

_MIX_MODES = ("spectral", "multiply")

_MAX_INKS = ParamSpec("max_inks", "Max inks", "int", 3, 2, 6, 1)
_INK_SHIFT_X = ParamSpec("ink_shift_x", "Ink shift X", "float", 0.0, -20.0, 20.0, 0.5, unit="px")
_INK_SHIFT_Y = ParamSpec("ink_shift_y", "Ink shift Y", "float", 0.0, -20.0, 20.0, 0.5, unit="px")
_UNEVEN_INK = ParamSpec("uneven_ink", "Uneven ink", "float", 0.0, 0.0, 1.0, 0.05)
_DOT_GAIN = ParamSpec("dot_gain", "Dot gain", "float", 0.0, 0.0, 1.0, 0.05)
_PAPER_GRAIN = ParamSpec("paper_grain", "Paper grain", "float", 0.0, 0.0, 1.0, 0.05)
_INK_OPACITY = ParamSpec("ink_opacity", "Ink opacity", "float", 0.85, 0.2, 1.0, 0.05)
_MIX_MODE = ParamSpec("mix_mode", "Mix mode", "choice", "spectral", choices=_MIX_MODES)
_PAPER = ParamSpec("paper", "Paper", "choice", "cream", choices=tuple(_PAPERS))

_PARAMS = (
    _MAX_INKS,
    _INK_SHIFT_X,
    _INK_SHIFT_Y,
    _UNEVEN_INK,
    _DOT_GAIN,
    _PAPER_GRAIN,
    _INK_OPACITY,
    _MIX_MODE,
    _PAPER,
)

_STARTER = {
    "max_inks": 3,
    "ink_shift_x": 1.5,
    "ink_shift_y": -1.0,
    "uneven_ink": 0.25,
    "dot_gain": 0.2,
    "paper_grain": 0.25,
    "ink_opacity": 0.85,
    "mix_mode": "spectral",
    "paper": "cream",
}


def _sample_bilinear_zero(channel: np.ndarray, sx: np.ndarray, sy: np.ndarray) -> np.ndarray:
    """Bilinearly sample a 2-D float32 map at float coordinates; zero outside the frame."""
    height, width = channel.shape
    x0 = np.floor(sx).astype(np.intp)
    y0 = np.floor(sy).astype(np.intp)
    fx = (sx - x0).astype(np.float32)
    fy = (sy - y0).astype(np.float32)

    def corner(yy: np.ndarray, xx: np.ndarray) -> np.ndarray:
        valid = (yy >= 0) & (yy < height) & (xx >= 0) & (xx < width)
        yyc = np.clip(yy, 0, height - 1)
        xxc = np.clip(xx, 0, width - 1)
        return np.where(valid, channel[yyc, xxc], np.float32(0.0))

    top = corner(y0, x0) * (1.0 - fx) + corner(y0, x0 + 1) * fx
    bottom = corner(y0 + 1, x0) * (1.0 - fx) + corner(y0 + 1, x0 + 1) * fx
    return (top * (1.0 - fy) + bottom * fy).astype(np.float32)


def _shift_mask(mask: np.ndarray, dx: float, dy: float) -> np.ndarray:
    """Translate a float mask by (dx, dy) pixels, bilinear, with no ink outside the frame."""
    if dx == 0.0 and dy == 0.0:
        return mask
    height, width = mask.shape
    xs = np.arange(width, dtype=np.float32)[None, :] - np.float32(dx)
    ys = np.arange(height, dtype=np.float32)[:, None] - np.float32(dy)
    return _sample_bilinear_zero(mask, xs, ys)


def _normalised_field(noise: np.ndarray) -> np.ndarray:
    """Stretch a noise map to [0, 1]; a constant map becomes 0.5."""
    low = float(noise.min())
    high = float(noise.max())
    if high - low < 1e-6:
        return np.full(noise.shape, 0.5, dtype=np.float32)
    return ((noise - low) / (high - low)).astype(np.float32)


def _lowfreq_field(rng: np.random.Generator, height: int, width: int, sigma: float) -> np.ndarray:
    """Return a smooth random field in [0, 1] (gaussian-blurred white noise)."""
    noise = rng.standard_normal((height, width)).astype(np.float32)
    blurred = color.gaussian_blur(noise[:, :, None], sigma)[:, :, 0]
    return _normalised_field(blurred)


def _apply_dot_gain(mask: np.ndarray, dot_gain: float) -> np.ndarray:
    """Softly dilate the plate: slight blur then a midtone-expanding gamma."""
    if dot_gain <= 0.0:
        return mask
    soft = color.gaussian_blur(mask[:, :, None], 0.8)[:, :, 0]
    gamma = 1.0 / (1.0 + 3.0 * dot_gain)
    return np.clip(soft, 0.0, 1.0) ** np.float32(gamma)


def _apply_uneven_ink(mask: np.ndarray, uneven_ink: float, field: np.ndarray) -> np.ndarray:
    """Scale the plate by a low-frequency roller field: 1 where field=1, 1-uneven where 0."""
    if uneven_ink <= 0.0:
        return mask
    return (mask * (1.0 - np.float32(uneven_ink) * (1.0 - field))).astype(np.float32)


def _sanitize_float(value: object, default: float, low: float, high: float) -> float:
    """Coerce a float parameter to a finite value clamped to ``[low, high]``.

    NaN, +Inf, -Inf and non-numeric values fall back to ``default``, so downstream
    arithmetic never emits a RuntimeWarning.
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(number):
        return float(default)
    return float(min(max(number, low), high))


@register_effect("riso_print", "Riso Print", _PARAMS, starter=_STARTER)
def riso_print(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Render the image as a Risograph overprint on the chosen paper stock.

    On an (H, W, 4) frame the source alpha scales every plate (no ink in the transparent
    void) and is reattached untouched to the result, so cut-outs keep their exact alpha
    with no halo. The output is float32 strictly in [0, 1], same shape as the input.
    """
    source = np.asarray(img, dtype=np.float32)
    # Clean the entry once (RGB and alpha alike): NaN -> 0, +Inf -> 1, -Inf -> 0, then
    # clip to [0, 1], without emitting any RuntimeWarning.
    source = np.clip(np.nan_to_num(source, nan=0.0, posinf=1.0, neginf=0.0), 0.0, 1.0)
    if source.ndim != 3 or source.shape[2] not in (3, 4):
        raise ValueError(
            f"riso_print expects an (H, W, 3) or (H, W, 4) image, got shape {source.shape}"
        )
    rgba = source.shape[2] == 4
    rgb = source[:, :, :3] if rgba else source
    alpha = source[:, :, 3] if rgba else None
    height, width = rgb.shape[:2]

    max_inks = int(_sanitize_float(params.get("max_inks", 3), 3, 1, riso.MAX_INKS_LIMIT))
    max_inks = max(1, min(riso.MAX_INKS_LIMIT, max_inks))
    shift_x = _sanitize_float(params.get("ink_shift_x", 0.0), 0.0, -20.0, 20.0)
    shift_y = _sanitize_float(params.get("ink_shift_y", 0.0), 0.0, -20.0, 20.0)
    uneven_ink = _sanitize_float(params.get("uneven_ink", 0.0), 0.0, 0.0, 1.0)
    dot_gain = _sanitize_float(params.get("dot_gain", 0.0), 0.0, 0.0, 1.0)
    paper_grain = _sanitize_float(params.get("paper_grain", 0.0), 0.0, 0.0, 1.0)
    ink_opacity = _sanitize_float(params.get("ink_opacity", 0.85), 0.85, 0.0, 1.0)
    mix_mode = params.get("mix_mode", "spectral")
    if not isinstance(mix_mode, str) or mix_mode not in riso.MIX_MODES:
        raise ValueError(f"mix_mode must be one of {riso.MIX_MODES}, got {mix_mode!r}")
    paper = params.get("paper", "cream")
    if not isinstance(paper, str) or paper not in _PAPERS:
        raise ValueError(f"paper must be one of {tuple(_PAPERS)}, got {paper!r}")
    paper_hex = _PAPERS[paper]

    rgb8 = color.to_rgb8(np.clip(rgb, 0.0, 1.0))
    plates = riso.separate_spot_plates(rgb8, paper_color=paper_hex, max_inks=max_inks)

    roller = None
    if uneven_ink > 0.0:
        roller = _lowfreq_field(rng, height, width, max(1.0, min(height, width) / 8.0))

    processed: list[riso.SpotPlate] = []
    for index, plate in enumerate(plates):
        mask = plate.mask.astype(np.float32) / 255.0
        # Plate k drifts by k times the misregistration offset (plate 0 stays put).
        mask = _shift_mask(mask, shift_x * index, shift_y * index)
        mask = _apply_dot_gain(mask, dot_gain)
        if roller is not None:
            mask = _apply_uneven_ink(mask, uneven_ink, roller)
        if alpha is not None:
            mask = mask * alpha
        quantised = np.floor(np.clip(mask, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8)
        processed.append(
            riso.SpotPlate(
                index=plate.index,
                name=plate.name,
                hex_color=plate.hex_color,
                rgb=plate.rgb,
                coverage=plate.coverage,
                mask=np.ascontiguousarray(quantised),
            )
        )

    # Float32 overprint directly: no uint8 round-trip, so the paper grain below is
    # multiplied over unquantised values (no 8-bit banding in a float32 effect).
    canvas = riso.preview_overprint_float(
        processed,
        paper_color=paper_hex,
        ink_opacity=ink_opacity,
        shape=(height, width),
        mix_mode=mix_mode,
    )

    if paper_grain > 0.0:
        fibre = _lowfreq_field(rng, height, width, max(0.6, min(height, width) / 32.0))
        speckle = _normalised_field(rng.standard_normal((height, width)).astype(np.float32))
        grain_field = 0.5 * fibre + 0.5 * speckle
        canvas = canvas * (1.0 - np.float32(paper_grain) * (1.0 - grain_field) * 0.5)[:, :, None]

    result = np.clip(canvas, 0.0, 1.0).astype(np.float32)
    if rgba:
        return color.merge_alpha(result, alpha)
    return np.ascontiguousarray(result)


riso_print._supports_rgba = True
