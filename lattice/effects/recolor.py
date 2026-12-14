"""Luminance-based colour remapping effect (duotone, tritone, quadtone and palettes)."""

from __future__ import annotations

import math
import string

import numpy as np

from lattice.color import linear_to_srgb, merge_alpha, srgb_to_linear
from lattice.palettes.builtin import BUILTIN, builtin_names, get_builtin
from lattice.palettes.library import get_library, library_names
from lattice.registry import register_effect
from lattice.types import Image, Palette, ParamSpec

_HEX_DIGITS = frozenset(string.hexdigits)
# Colour under a (nearly) transparent pixel is dropped: the void stays uncolored.
_ALPHA_EPS = 1e-4
_SOURCES: tuple[str, ...] = ("custom", "palette")
_MODES: tuple[str, ...] = ("gradient", "discrete")
_PALETTES: tuple[str, ...] = tuple(sorted(set(builtin_names()) | set(library_names())))
_DEFAULT_PALETTE = "gameboy"
_DEFAULT_COLORS: tuple[str, str, str, str] = ("#140C1C", "#D04648", "#DAD45E", "#DEEED6")

# ParamSpec only supports float, int, bool and choice (D3), so custom stop colours are
# exposed as a curated menu of #RRGGBB choices in the UI and registry while the runtime
# parser still accepts any valid #RRGGBB string passed directly to recolor().
_CUSTOM_COLORS: tuple[str, ...] = (
    "#000000",
    "#140C1C",
    "#1B1F3B",
    "#1D2B53",
    "#222034",
    "#2E3440",
    "#0F380F",
    "#3B1E08",
    "#7E2553",
    "#8B0000",
    "#306230",
    "#008751",
    "#5E81AC",
    "#0000FF",
    "#9B5DE5",
    "#D04648",
    "#E63946",
    "#FF004D",
    "#FF5555",
    "#FF6B35",
    "#FFA300",
    "#D4A373",
    "#8BAC0F",
    "#2EC4B6",
    "#29ADFF",
    "#FF77A8",
    "#FF00FF",
    "#00E436",
    "#00FFFF",
    "#DAD45E",
    "#F4D35E",
    "#FFEC27",
    "#C2C3C7",
    "#DEEED6",
    "#F4EDE8",
    "#FFF1E8",
    "#FFFFFF",
)

_CUSTOM = ("source", "==", "custom")

_PARAMS: tuple[ParamSpec, ...] = (
    ParamSpec("source", "Source", "choice", "custom", choices=_SOURCES),
    ParamSpec("palette", "Palette", "choice", _DEFAULT_PALETTE, choices=_PALETTES,
              active_when=(("source", "==", "palette"),)),
    ParamSpec("stops", "Stops", "int", 2, 2, 4, 1, active_when=(_CUSTOM,)),
    ParamSpec("color_1", "Colour 1", "choice", _DEFAULT_COLORS[0], choices=_CUSTOM_COLORS,
              active_when=(_CUSTOM,)),
    ParamSpec("color_2", "Colour 2", "choice", _DEFAULT_COLORS[1], choices=_CUSTOM_COLORS,
              active_when=(_CUSTOM,)),
    ParamSpec("color_3", "Colour 3", "choice", _DEFAULT_COLORS[2], choices=_CUSTOM_COLORS,
              active_when=(_CUSTOM, ("stops", ">=", 3))),
    ParamSpec("color_4", "Colour 4", "choice", _DEFAULT_COLORS[3], choices=_CUSTOM_COLORS,
              active_when=(_CUSTOM, ("stops", ">=", 4))),
    ParamSpec("mode", "Mode", "choice", "gradient", choices=_MODES),
    ParamSpec("invert", "Invert", "bool", False),
    ParamSpec("strength", "Strength", "float", 1.0, 0.0, 1.0, 0.05),
)


def _as_rgb(img: Image) -> np.ndarray:
    """Return img as a float32 (H, W, 3) frame, rejecting any other shape."""
    data = np.asarray(img, dtype=np.float32)
    if data.ndim != 3 or data.shape[2] != 3:
        raise ValueError(f"recolor needs an (H, W, 3) frame, got shape {data.shape}")
    return data


def _parse_hex_color(value: object, name: str) -> list[float]:
    """Parse one #RRGGBB (or RRGGBB) colour string into an sRGB float triple."""
    if not isinstance(value, str):
        raise ValueError(f"invalid hex colour for {name!r}: {value!r}")
    text = value.strip()
    if text.startswith("#"):
        text = text[1:]
    if len(text) != 6 or not set(text) <= _HEX_DIGITS:
        raise ValueError(f"invalid hex colour for {name!r}: {value!r}")
    return [int(text[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]


def _linear_luminance(rgb: np.ndarray) -> np.ndarray:
    """Return the linear-light Rec.709 luminance of an sRGB (..., 3) array in [0, 1]."""
    linear = srgb_to_linear(rgb)
    lum = (
        np.float32(0.2126) * linear[..., 0]
        + np.float32(0.7152) * linear[..., 1]
        + np.float32(0.0722) * linear[..., 2]
    )
    return np.clip(lum, 0.0, 1.0).astype(np.float32)


def _perceptual_luminance(rgb: np.ndarray) -> np.ndarray:
    """Return sRGB-encoded perceptual luminance in [0, 1] from linear Rec.709 luminance."""
    return np.clip(linear_to_srgb(_linear_luminance(rgb)), 0.0, 1.0).astype(np.float32)


def _load_palette(name: str) -> Palette:
    """Load a built-in or library palette by name, raising ValueError when unknown."""
    if name in BUILTIN:
        return get_builtin(name)
    try:
        return get_library(name)
    except KeyError:
        raise ValueError(f"unknown recolor palette: {name!r}") from None


def _build_ramp(params: dict) -> np.ndarray:
    """Build the target (N, 3) float32 colour ramp from the effect parameters."""
    source = str(params.get("source", "custom"))
    if source == "custom":
        stops = int(params.get("stops", 2))
        if not 2 <= stops <= 4:
            raise ValueError(f"stops must be between 2 and 4, got {stops}")
        colors = [
            _parse_hex_color(
                params.get(f"color_{index}", _DEFAULT_COLORS[index - 1]),
                f"color_{index}",
            )
            for index in range(1, stops + 1)
        ]
        ramp = np.array(colors, dtype=np.float32)
    elif source == "palette":
        palette_name = str(params.get("palette", _DEFAULT_PALETTE))
        palette = _load_palette(palette_name)
        order = np.argsort(_linear_luminance(palette), kind="mergesort")
        ramp = np.ascontiguousarray(palette[order], dtype=np.float32)
    else:
        raise ValueError(f"unknown recolor source: {source!r}")
    if ramp.shape[0] < 2:
        raise ValueError(f"recolor ramp needs at least 2 colours, got {ramp.shape[0]}")
    if bool(params.get("invert", False)):
        ramp = np.ascontiguousarray(ramp[::-1], dtype=np.float32)
    return ramp


def _remap_gradient(lum: np.ndarray, ramp: np.ndarray) -> np.ndarray:
    """Map luminance in [0, 1] continuously across the stops of ramp."""
    count = ramp.shape[0]
    position = lum * np.float32(count - 1)
    low = np.clip(np.floor(position).astype(np.int32), 0, count - 2)
    high = low + 1
    frac = (position - low).astype(np.float32)[:, :, None]
    one = np.float32(1.0)
    return ramp[low] * (one - frac) + ramp[high] * frac


def _remap_discrete(lum: np.ndarray, ramp: np.ndarray) -> np.ndarray:
    """Map luminance in [0, 1] to sharp bands, one per colour in ramp."""
    count = ramp.shape[0]
    indices = np.clip(np.floor(lum * np.float32(count)).astype(np.int32), 0, count - 1)
    return ramp[indices]


def _recolor_rgb(source: np.ndarray, params: dict) -> np.ndarray:
    """Remap an (H, W, 3) frame by perceptual luminance onto a colour ramp."""
    finite = np.nan_to_num(source, nan=0.0, posinf=1.0, neginf=0.0)
    work = np.clip(finite, 0.0, 1.0).astype(np.float32)
    ramp = _build_ramp(params)
    mode = str(params.get("mode", "gradient"))
    if mode not in _MODES:
        raise ValueError(f"unknown recolor mode: {mode!r}")
    raw_strength = float(params.get("strength", 1.0))
    if not math.isfinite(raw_strength):
        raw_strength = 0.0 if math.isnan(raw_strength) or raw_strength < 0.0 else 1.0
    strength = float(np.clip(raw_strength, 0.0, 1.0))
    if strength <= 0.0:
        return np.ascontiguousarray(work, dtype=np.float32)
    lum = _perceptual_luminance(work)
    mapped = _remap_gradient(lum, ramp) if mode == "gradient" else _remap_discrete(lum, ramp)
    if strength >= 1.0:
        return np.ascontiguousarray(np.clip(mapped, 0.0, 1.0), dtype=np.float32)
    alpha = np.float32(strength)
    out = work * (np.float32(1.0) - alpha) + mapped * alpha
    return np.ascontiguousarray(np.clip(out, 0.0, 1.0), dtype=np.float32)


@register_effect(
    "recolor", "Recolor", _PARAMS,
    starter={"source": "custom", "stops": 3, "color_1": "#140C1C", "color_2": "#D04648",
             "color_3": "#DAD45E", "mode": "gradient", "strength": 1.0},
)
def recolor(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Remap the image by perceptual luminance onto a custom or palette colour ramp.

    On an (H, W, 4) frame the remap runs on the RGB planes and the original alpha is
    reattached untouched, with rgb zeroed where alpha <= _ALPHA_EPS so the transparent
    void is never colored.
    """
    data = np.asarray(img, dtype=np.float32)
    if data.ndim == 3 and data.shape[2] == 4:
        rgb = _recolor_rgb(data[:, :, :3], params)
        alpha = np.clip(np.nan_to_num(data[:, :, 3], nan=0.0), 0.0, 1.0)
        out = merge_alpha(np.ascontiguousarray(rgb, dtype=np.float32), alpha)
        out[:, :, :3][out[:, :, 3] <= _ALPHA_EPS] = 0.0
        return np.ascontiguousarray(out, dtype=np.float32)
    return _recolor_rgb(_as_rgb(img), params)


recolor._supports_rgba = True
