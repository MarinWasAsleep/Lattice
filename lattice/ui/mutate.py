"""Deterministic smart mutation and randomisation helpers for PipelineSpecs.

Two families of actions are exposed, for Dither, Glyph and Glitch:

- ``randomize_*`` draws a whole new combination: algorithm, effects, palette and tones;
- ``mutate_*`` keeps the current pipeline and varies it gently around what it already is.

Every helper is deterministic for a given ``rng``, never mutates its input and always
returns a spec that ``lattice.pipeline.render`` accepts.
"""

from __future__ import annotations

import copy
from collections.abc import Sequence

import numpy as np

import lattice.dither  # noqa: F401  (registers every dithering algorithm)
import lattice.effects  # noqa: F401  (registers every effect)
import lattice.renderers  # noqa: F401  (registers every cell renderer)
from lattice.cell import list_renderers
from lattice.palettes.builtin import builtin_names
from lattice.palettes.io import hex_list
from lattice.palettes.library import get_library, library_names
from lattice.pipeline import (
    MAX_PIXEL_SIZE,
    MIN_PIXEL_SIZE,
    EffectInstance,
    PaletteSpec,
    PipelineSpec,
)
from lattice.registry import (
    EffectInfo,
    get_algorithm,
    get_effect,
    list_algorithms,
    list_effects,
    resolve_params,
)
from lattice.renderers.options import OptionSpec, clean, specs_for
from lattice.types import ParamSpec

DITHER_PIXEL_SIZES: tuple[int, ...] = (1, 2, 3, 4, 6, 8)
GLYPH_PIXEL_SIZES: tuple[int, ...] = (4, 6, 8, 10, 12, 16)
GLYPH_RENDERERS: tuple[str, ...] = (
    "braille",
    "quadrant",
    "sextant",
    "half_block",
    "glyph_ramp",
    "glyph_shape",
    "text",
)
BITMASK_RENDERERS: frozenset[str] = frozenset({"braille", "quadrant", "sextant", "half_block"})
GLYPH_RAMP_MODES: tuple[str, ...] = ("mono", "fg_colour", "bg_colour", "palette")

# Glyph colour pairs: a contrast is what makes a cell readable, so random styles only use
# pairs that separate foreground from background on purpose.
GLYPH_COLOUR_PAIRS: tuple[tuple[str, str], ...] = (
    ("#000000", "#ffffff"),
    ("#ffffff", "#000000"),
    ("#33ff66", "#000000"),
    ("#ffb000", "#1a1a1a"),
    ("#1e3fff", "#f5f0e1"),
    ("#e63b2e", "#f7f1e3"),
    ("#00e5ff", "#0a1a3f"),
    ("#c9a0ff", "#e8dcc0"),
    ("#00ff9c", "#101820"),
    ("#ff2255", "#fff4e6"),
    ("#f2e9dc", "#3a2f25"),
    ("#7fd1ff", "#001a33"),
)
GLYPH_RAMPS: tuple[str, ...] = (
    "@%#*+=-:. ",
    " .:-=+*#%@",
    " .:-~=+*#%@@",
    " ░▒▓█",
    "█▓▒░ ",
    " .'`^\",:;Il!i~+_-?][}{1)(|\\/tfjrxnuvczXYUJCLQ0OZmwqpdbkhao*#MW&8%B@$",
    "MWNXK0Okxdolc:;,'... ",
    "0123456789ABCDEF",
    "@#$%&*+=~-:,. ",
)

# Conservative bounds for tonal mutations so results stay legible and coherent.
BRIGHTNESS_RANGE: tuple[float, float] = (-0.25, 0.25)
CONTRAST_RANGE: tuple[float, float] = (-0.25, 0.35)
GAMMA_RANGE: tuple[float, float] = (0.75, 1.35)
SATURATION_RANGE: tuple[float, float] = (-0.35, 0.45)

SEED_MIN = 1
SEED_MAX = 2**31 - 1
PARAM_PERTURB_FRACTION = 0.30
# One structural change per mutation at most, and only sometimes: a mutation should read
# as a nudge, not as a fresh random stack.
GLITCH_STRUCTURE_CHANCE = 0.45
MAX_GLITCH_EFFECTS = 4
# The bearings a randomised pixel_sort may take: a 5 degree grid in [0, 360), without 0.
FREE_ANGLES: tuple[float, ...] = tuple(float(angle) for angle in range(5, 360, 5))


# --- shared plumbing -------------------------------------------------------------


def _make_rng(rng: np.random.Generator | int | None) -> np.random.Generator:
    """Normalise an optional Generator or integer seed into a numpy Generator."""
    if isinstance(rng, bool):
        raise TypeError("rng must be a numpy Generator, an integer seed, or None, not bool")
    if isinstance(rng, np.random.Generator):
        return rng
    if rng is None:
        return np.random.default_rng()
    return np.random.default_rng(int(rng))


def _pick_other(gen: np.random.Generator, choices: Sequence, current: object) -> object:
    """Pick an element from choices, preferring one different from current when possible."""
    pool = [item for item in choices if item != current]
    if not pool:
        pool = list(choices)
    index = int(gen.integers(0, len(pool)))
    return pool[index]


def _pick_any(gen: np.random.Generator, choices: Sequence) -> object:
    """Pick any element of choices, without preferring a change."""
    return choices[int(gen.integers(0, len(choices)))]


def _sample_distinct(gen: np.random.Generator, pool: Sequence, count: int) -> list:
    """Draw up to count distinct elements of pool, preserving a random order."""
    items = list(pool)
    if not items or count <= 0:
        return []
    count = min(int(count), len(items))
    indices = gen.choice(len(items), size=count, replace=False)
    return [items[int(index)] for index in indices]


def _reroll_seed(gen: np.random.Generator, current: int) -> int:
    """Draw a new seed, never returning the current one."""
    seed = int(gen.integers(SEED_MIN, SEED_MAX))
    if seed == current:
        seed = (seed % (SEED_MAX - 1)) + 1
    return seed


def _pick_palette(gen: np.random.Generator, current: PaletteSpec | None) -> PaletteSpec:
    """Pick a valid built-in or shipped library palette, preferring a change."""
    builtins = builtin_names()
    libraries = library_names()
    use_library = bool(libraries) and float(gen.random()) < 0.35
    if use_library:
        current_name = current.name if current is not None and current.source == "custom" else ""
        chosen = str(_pick_other(gen, libraries, current_name))
        return PaletteSpec(source="custom", name=chosen, colors=hex_list(get_library(chosen)))
    current_name = current.name if current is not None and current.source == "builtin" else ""
    chosen = str(_pick_other(gen, builtins, current_name))
    return PaletteSpec(source="builtin", name=chosen)


def _clamp_pixel_size(size: int) -> int:
    """Clamp pixel_size to the pipeline's supported range."""
    return max(MIN_PIXEL_SIZE, min(MAX_PIXEL_SIZE, int(size)))


def _float_in(gen: np.random.Generator, low: float, high: float) -> float:
    """Draw a rounded float inside [low, high], tolerating an inverted or empty span."""
    if high < low:
        low, high = high, low
    if high == low:
        return round(float(low), 4)
    return round(float(gen.uniform(low, high)), 4)


def _int_in(gen: np.random.Generator, low: int, high: int) -> int:
    """Draw an integer inside [low, high], tolerating an inverted or empty span."""
    if high < low:
        low, high = high, low
    if high <= low:
        return int(low)
    return int(gen.integers(int(low), int(high) + 1))


def _random_bool(gen: np.random.Generator) -> bool:
    """Draw a fair coin as a Python bool."""
    return bool(int(gen.integers(0, 2)))


def _free_angle(gen: np.random.Generator) -> float:
    """Return a pixel_sort bearing off the cardinal axes, on a 5 degree grid.

    Zero is left out on purpose: 0 degrees is the registry default and reads as the plain
    rows scan, so drawing it would randomise the angle control and change nothing on screen.
    """
    return float(_pick_any(gen, FREE_ANGLES))


def _random_seed(gen: np.random.Generator) -> int:
    """Draw a seed for an effect parameter."""
    return int(gen.integers(0, 2**31 - 1))


def _param_choices(info: EffectInfo, key: str) -> tuple[str, ...]:
    """Return the choices of one effect parameter, or an empty tuple."""
    for param in info.params:
        if param.id == key:
            return param.choices
    return ()


def _param_default(info: EffectInfo, key: str) -> object:
    """Return the default of one effect parameter, or None."""
    for param in info.params:
        if param.id == key:
            return param.default
    return None


def _random_value(param: ParamSpec, gen: np.random.Generator) -> object:
    """Draw a valid value of one ParamSpec across its whole declared range."""
    if param.kind == "bool":
        return _random_bool(gen)
    if param.kind == "choice":
        if not param.choices:
            return param.default
        return str(_pick_any(gen, param.choices))
    if param.kind == "int":
        low = int(param.min) if param.min is not None else int(param.default)
        high = int(param.max) if param.max is not None else max(low + 10, int(param.default) + 10)
        return _int_in(gen, low, high)
    if param.kind == "float":
        low = float(param.min) if param.min is not None else 0.0
        high = float(param.max) if param.max is not None else 1.0
        return _float_in(gen, low, high)
    return param.default


def _random_option_value(spec: OptionSpec, gen: np.random.Generator) -> object:
    """Draw a valid value of one renderer OptionSpec across its declared bounds.

    Renderer options are not ParamSpecs: they carry ``minimum``/``maximum`` rather than
    ``min``/``max``, so they need their own draw instead of ``_random_value``.
    """
    if spec.kind == "bool":
        return _random_bool(gen)
    if spec.kind == "choice":
        if not spec.choices:
            return spec.default
        return str(_pick_any(gen, spec.choices))
    if spec.kind == "int":
        low = int(spec.minimum) if spec.minimum is not None else int(spec.default or 0)
        high = int(spec.maximum) if spec.maximum is not None else low + 10
        return _int_in(gen, low, high)
    if spec.kind == "float":
        low = float(spec.minimum) if spec.minimum is not None else 0.0
        high = float(spec.maximum) if spec.maximum is not None else 1.0
        return _float_in(gen, low, high)
    if spec.kind == "colour":
        return str(_pick_any(gen, _pick_colour_pair(gen)))
    return spec.default


def _randomize_tonal(spec: PipelineSpec, gen: np.random.Generator) -> None:
    """Draw brightness, contrast, gamma and saturation across their cooperative ranges."""
    spec.brightness = _float_in(gen, *BRIGHTNESS_RANGE)
    spec.contrast = _float_in(gen, *CONTRAST_RANGE)
    spec.gamma = _float_in(gen, *GAMMA_RANGE)
    spec.saturation = _float_in(gen, *SATURATION_RANGE)


def _mutate_tonal(spec: PipelineSpec, gen: np.random.Generator) -> None:
    """Apply subtle, non-destructive brightness/contrast/gamma/saturation perturbations."""
    fields = ("brightness", "contrast", "gamma", "saturation")
    count = int(gen.integers(1, 3))
    indices = gen.choice(len(fields), size=count, replace=False)
    for idx in indices:
        name = fields[int(idx)]
        if name == "brightness":
            lo, hi = BRIGHTNESS_RANGE
            delta = float(gen.uniform(-0.12, 0.12))
            spec.brightness = round(float(np.clip(spec.brightness + delta, lo, hi)), 2)
        elif name == "contrast":
            lo, hi = CONTRAST_RANGE
            delta = float(gen.uniform(-0.15, 0.18))
            spec.contrast = round(float(np.clip(spec.contrast + delta, lo, hi)), 2)
        elif name == "gamma":
            lo, hi = GAMMA_RANGE
            delta = float(gen.uniform(-0.18, 0.18))
            spec.gamma = round(float(np.clip(spec.gamma + delta, lo, hi)), 2)
        elif name == "saturation":
            lo, hi = SATURATION_RANGE
            delta = float(gen.uniform(-0.20, 0.25))
            spec.saturation = round(float(np.clip(spec.saturation + delta, lo, hi)), 2)


# --- effect parameters -----------------------------------------------------------


def _randomize_effect_params(effect_id: str, gen: np.random.Generator) -> dict:
    """Draw useful, valid parameters for one effect, with per-effect guardrails.

    Every branch keeps the value inside the effect's own ParamSpec bounds; the result is
    always passed through ``resolve_params`` so a future plugin still validates cleanly.
    """
    info = get_effect(effect_id)
    values: dict = {}

    if effect_id == "crt":
        # output_width stays 0: any positive value resamples the frame, up to 16384 px,
        # which is both destructive and slow in a preview.
        values = {
            "scanline_intensity": _float_in(gen, 0.2, 0.85),
            "mask": _pick_any(gen, _param_choices(info, "mask")),
            "mask_scale": _int_in(gen, 2, 12),
            "bloom": _float_in(gen, 0.05, 0.6),
            "curvature": _float_in(gen, 0.0, 0.35),
            "vignette": _float_in(gen, 0.0, 0.65),
            "output_width": 0,
            "roll": _float_in(gen, 0.0, 1.0),
        }
    elif effect_id == "bytemosh":
        values = {
            "amount": _float_in(gen, 0.15, 0.85),
            "operation": _pick_any(gen, _param_choices(info, "operation")),
            "stride": _int_in(gen, 8, 500),
            "offset": _int_in(gen, -500, 500),
            "seed": _random_seed(gen),
        }
    elif effect_id == "ntsc":
        sliders = (
            "chroma_lowpass",
            "chroma_phase_noise",
            "luma_smear",
            "luma_noise",
            "composite_noise",
            "tracking_noise",
            "snow",
            "head_switching",
            "sharpening",
        )
        values = {
            "seed": _random_seed(gen),
            "bandwidth": _float_in(gen, 0.25, 1.0),
            "band_height": _float_in(gen, 0.01, 0.15),
            "ringing": _pick_any(gen, _param_choices(info, "ringing")),
            "tape_speed": _pick_any(gen, _param_choices(info, "tape_speed")),
        }
        active = _sample_distinct(gen, sliders, _int_in(gen, 2, 3))
        for name in sliders:
            values[name] = _float_in(gen, 0.1, 0.75) if name in active else 0.0
    elif effect_id == "gaussian_blur":
        values = {"radius": _float_in(gen, 0.5, 6.0)}
    elif effect_id == "rgb_shift":
        axes = {
            "r_x": _int_in(gen, -28, 28),
            "r_y": _int_in(gen, -28, 28),
            "b_x": _int_in(gen, -28, 28),
            "b_y": _int_in(gen, -28, 28),
        }
        if all(abs(value) < 3 for value in axes.values()):
            key = str(_pick_any(gen, tuple(axes)))
            axes[key] = _int_in(gen, 3, 28) * (1 if _random_bool(gen) else -1)
        values = axes
    elif effect_id == "pixel_sort":
        black = _float_in(gen, 0.0, 0.45)
        white = _float_in(gen, 0.55, 1.0)
        direction = str(_pick_any(gen, _param_choices(info, "direction")))
        values = {
            "black": black,
            "white": max(white, black + 0.05),
            "brightness": _float_in(gen, 0.2, 0.8),
            "direction": direction,
            "key": _pick_any(gen, _param_choices(info, "key")),
        }
        if direction == "angle":
            # The whole point of the angle direction is its bearing: leaving the default 0
            # would give the angle scan the look of the plain rows scan.
            values["angle"] = _free_angle(gen)
    elif effect_id == "tile_mirror":
        values = {
            "tile_w": _int_in(gen, 24, 256),
            "tile_h": _int_in(gen, 24, 256),
            "phase_x": _int_in(gen, -128, 128),
            "phase_y": _int_in(gen, -128, 128),
            "mirror": _random_bool(gen),
        }
    elif effect_id == "wipe":
        values = {
            "progress": _float_in(gen, 0.15, 0.75),
            "feather": _float_in(gen, 0.0, 32.0),
            "angle": _float_in(gen, 0.0, 360.0),
            "colour": _pick_any(gen, _param_choices(info, "colour")),
            "origin": _pick_any(gen, _param_choices(info, "origin")),
        }
    elif effect_id == "scanlines":
        spacing = _int_in(gen, 2, 10)
        values = {
            "spacing": spacing,
            "thickness": _int_in(gen, 1, min(4, spacing)),
            "darkness": _float_in(gen, 0.2, 0.85),
        }
    elif effect_id == "feedback":
        transforms = _param_choices(info, "transform")
        non_identity = tuple(item for item in transforms if item != "identity")
        transform = (
            _pick_any(gen, non_identity)
            if non_identity and float(gen.random()) < 0.8
            else _pick_any(gen, transforms)
        )
        values = {
            "iterations": _int_in(gen, 2, 8),
            "decay": _float_in(gen, 0.3, 0.9),
            "amount": _float_in(gen, -4.0, 14.0),
            "mix": _float_in(gen, 0.35, 1.0),
            "transform": transform,
            "blend": _pick_any(gen, _param_choices(info, "blend")),
            "origin": _pick_any(gen, _param_choices(info, "origin")),
            "direction": _float_in(gen, -180.0, 180.0),
        }
    elif effect_id == "halftone_cmyk":
        values = {
            "lpi": _int_in(gen, 30, 140),
            "oversample": _int_in(gen, 1, 2),
            "angle_c": _float_in(gen, 0.0, 180.0),
            "angle_m": _float_in(gen, 0.0, 180.0),
            "angle_y": _float_in(gen, 0.0, 180.0),
            "angle_k": _float_in(gen, 0.0, 180.0),
            "dot_shape": _pick_any(gen, _param_choices(info, "dot_shape")),
            "ink_colors": _random_bool(gen),
            "black_pullout": _float_in(gen, 0.0, 1.0),
        }
    elif effect_id == "displace":
        # "sequence" and "feedback" need a map image that the ordinary pipeline does not
        # supply; only the two self-contained sources can always render.
        sources = tuple(
            name for name in _param_choices(info, "map_source") if name in ("image", "noise")
        )
        values = {
            "amount": _float_in(gen, 4.0, 36.0),
            "iterations": _int_in(gen, 1, 4),
            "decay": _float_in(gen, 0.25, 0.85),
            "mode": _pick_any(gen, _param_choices(info, "mode")),
            "map_source": _pick_any(gen, sources) if sources else "image",
        }
    elif effect_id == "echo":
        offset_x = _int_in(gen, -24, 24)
        offset_y = _int_in(gen, -24, 24)
        if offset_x == 0 and offset_y == 0:
            offset_x = _int_in(gen, 1, 24) * (1 if _random_bool(gen) else -1)
        values = {
            "count": _int_in(gen, 2, 10),
            "offset_x": offset_x,
            "offset_y": offset_y,
            "decay": _float_in(gen, 0.35, 0.9),
            "colour_fade": _float_in(gen, 0.1, 0.9),
        }
    elif effect_id == "cell_displace":
        values = {
            "cells": _int_in(gen, 6, 80),
            "amount_x": _float_in(gen, -32.0, 32.0),
            "amount_y": _float_in(gen, -32.0, 32.0),
            "blend": _float_in(gen, 0.4, 1.0),
            "channel": _pick_any(gen, _param_choices(info, "channel")),
        }
    elif effect_id == "channel_shift":
        values = {
            "amount": _float_in(gen, 3.0, 28.0),
            "channels": _int_in(gen, 1, 7),
            "mode": _pick_any(gen, _param_choices(info, "mode")),
        }
    elif effect_id == "chromatic_aberration":
        values = {"amount": _float_in(gen, 3.0, 28.0)}
    elif effect_id == "glow":
        values = {
            "threshold": _float_in(gen, 0.35, 0.85),
            "radius": _float_in(gen, 3.0, 20.0),
            "intensity": _float_in(gen, 0.4, 2.2),
        }
    elif effect_id == "jpeg_glitch":
        values = {
            "quality": _int_in(gen, 1, 45),
            "corruptions": _int_in(gen, 2, 30),
        }
    elif effect_id == "noise":
        values = {
            "amount": _float_in(gen, 0.06, 0.45),
            "monochrome": _random_bool(gen),
        }
    elif effect_id == "posterize":
        values = {"levels": _int_in(gen, 2, 12)}
    elif effect_id == "recolor":
        palette_choices = _param_choices(info, "palette")
        colour_choices = _param_choices(info, "color_1")
        picked = _sample_distinct(gen, colour_choices, 4)
        while len(picked) < 4:
            picked.append(picked[-1] if picked else _param_default(info, "color_1"))
        values = {
            "source": _pick_any(gen, _param_choices(info, "source")),
            "palette": _pick_any(gen, palette_choices) if palette_choices
            else _param_default(info, "palette"),
            "stops": _int_in(gen, 2, 4),
            "color_1": picked[0],
            "color_2": picked[1],
            "color_3": picked[2],
            "color_4": picked[3],
            "mode": _pick_any(gen, _param_choices(info, "mode")),
            "invert": _random_bool(gen),
            "strength": _float_in(gen, 0.5, 1.0),
        }
    elif effect_id == "sharpen":
        values = {
            "amount": _float_in(gen, 0.4, 2.5),
            "radius": _float_in(gen, 0.5, 4.0),
        }
    else:
        # A plugin effect (or any future one): draw across every declared bound, then let
        # resolve_params drop defaults and validate the choices.
        for param in info.params:
            values[param.id] = _random_value(param, gen)

    return resolve_params(info.params, values)


def _perturb_param(param: ParamSpec, value: object, gen: np.random.Generator) -> object:
    """Perturb one parameter by up to +-30% while staying strictly inside its ParamSpec bounds."""
    if param.kind == "float":
        cur = float(value)
        lo = float(param.min) if param.min is not None else min(0.0, cur)
        hi = float(param.max) if param.max is not None else max(1.0, cur * 2.0 + 1.0)
        span = max(hi - lo, 1e-6)
        if abs(cur) < 1e-6:
            delta = float(gen.uniform(-0.15, 0.15)) * span
            candidate = cur + delta
        else:
            factor = float(gen.uniform(1.0 - PARAM_PERTURB_FRACTION, 1.0 + PARAM_PERTURB_FRACTION))
            candidate = cur * factor
        clamped = float(np.clip(candidate, lo, hi))
        return round(clamped, 4)

    if param.kind == "int":
        cur_int = int(round(float(value)))
        lo_i = int(param.min) if param.min is not None else min(0, cur_int)
        hi_i = int(param.max) if param.max is not None else max(10, cur_int * 2 + 1)
        span_i = max(hi_i - lo_i, 1)
        if cur_int == 0:
            step = max(1, int(round(0.15 * span_i)))
            candidate_i = cur_int + int(gen.integers(-step, step + 1))
        else:
            factor = float(gen.uniform(1.0 - PARAM_PERTURB_FRACTION, 1.0 + PARAM_PERTURB_FRACTION))
            candidate_i = int(round(cur_int * factor))
            if candidate_i == cur_int and hi_i > lo_i:
                candidate_i = cur_int + (1 if float(gen.random()) >= 0.5 else -1)
        return max(lo_i, min(hi_i, candidate_i))

    if param.kind == "choice" and len(param.choices) > 1 and float(gen.random()) < 0.25:
        return str(_pick_other(gen, param.choices, value))

    return value


def _mutate_effect_params(
    effect_id: str,
    given: dict,
    gen: np.random.Generator,
) -> dict:
    """Vary numeric parameters of effect_id within +-30% and validate through resolve_params."""
    info = get_effect(effect_id)
    resolved = resolve_params(info.params, given, strict=False)
    mutated = dict(resolved)
    for param in info.params:
        if effect_id == "crt" and param.id == "output_width" and int(resolved[param.id]) == 0:
            # A positive output_width resamples the whole frame: never wake it up by accident.
            mutated[param.id] = 0
            continue
        mutated[param.id] = _perturb_param(param, resolved[param.id], gen)
    if effect_id == "displace" and mutated.get("map_source") not in ("image", "noise"):
        # A perturbation may land on a source that needs an external map image; keep the
        # spec renderable instead of failing at preview time.
        mutated["map_source"] = "image"
    if effect_id == "pixel_sort" and float(mutated["black"]) >= float(mutated["white"]):
        # The band must stay non-empty: pull black down and push white back up around it.
        black = round(min(float(mutated["black"]), 0.90), 4)
        white = round(max(float(mutated["white"]), min(1.0, black + 0.05)), 4)
        mutated["black"] = black
        mutated["white"] = white
    if (effect_id == "pixel_sort" and mutated.get("direction") == "angle"
            and not float(mutated.get("angle") or 0.0)):
        # A fresh angle sort sits at 0 degrees, which is the rows scan: nothing to perturb,
        # so draw a real bearing instead of leaving the control stuck at its default.
        mutated["angle"] = _free_angle(gen)
    if effect_id == "scanlines" and int(mutated["thickness"]) > int(mutated["spacing"]):
        # Thicker bands than their spacing would paint every row: clamp to one band.
        mutated["thickness"] = int(mutated["spacing"])
    return resolve_params(info.params, mutated)


# --- dither algorithm parameters -------------------------------------------------


def _randomize_algorithm_params(algorithm_id: str, gen: np.random.Generator) -> dict:
    """Draw useful, valid parameters for one dithering algorithm.

    ``strength`` stays in [0.65, 1.0] so the dithering remains visible, and the slow
    algorithms are kept to the cheap end of their bounds so the preview stays responsive.
    """
    info = get_algorithm(algorithm_id)
    ids = {param.id for param in info.params}
    values: dict = {param.id: _random_value(param, gen) for param in info.params}

    if "strength" in ids:
        values["strength"] = _float_in(gen, 0.65, 1.0)
    if algorithm_id == "direct_binary_search":
        if "iterations" in ids:
            values["iterations"] = _int_in(gen, 1, 2)
        if "radius" in ids:
            values["radius"] = _int_in(gen, 1, 2)
    if algorithm_id in ("halftone_dots", "halftone_lines", "halftone_squares"):
        if "cell_size" in ids:
            values["cell_size"] = _int_in(gen, 4, 20)
        if "oversample" in ids:
            values["oversample"] = _int_in(gen, 1, 2)
        if "angle" in ids:
            values["angle"] = _float_in(gen, 0.0, 180.0)
        if "per_channel" in ids:
            values["per_channel"] = _random_bool(gen)
    if algorithm_id == "yliluoma1" and "levels" in ids:
        values["levels"] = _int_in(gen, 8, 64)
    if algorithm_id == "yliluoma2" and "slots" in ids:
        values["slots"] = _int_in(gen, 8, 64)
    if "spread" in ids:
        values["spread"] = _float_in(gen, 0.4, 1.6)
    if "matrix_scale" in ids:
        values["matrix_scale"] = _int_in(gen, 1, 4)
    if "serpentine" in ids:
        values["serpentine"] = _random_bool(gen)
    if "matrix" in ids:
        choices = next(param.choices for param in info.params if param.id == "matrix")
        if choices:
            values["matrix"] = str(_pick_any(gen, choices))
    if "level" in ids:
        values["level"] = _float_in(gen, 0.25, 0.75)
    if "seed" in ids:
        values["seed"] = _random_seed(gen)
    return resolve_params(info.params, values)


def _mutate_algorithm_params(
    algorithm_id: str,
    given: dict,
    gen: np.random.Generator,
) -> dict:
    """Gently perturb the parameters of the algorithm already in place."""
    info = get_algorithm(algorithm_id)
    resolved = resolve_params(info.params, given)
    mutated = {
        param.id: _perturb_param(param, resolved[param.id], gen) for param in info.params
    }
    return resolve_params(info.params, mutated)


# --- glyph renderer style --------------------------------------------------------


def _pick_colour_pair(gen: np.random.Generator) -> tuple[str, str]:
    """Pick a contrasting (foreground, background) pair."""
    index = int(gen.integers(0, len(GLYPH_COLOUR_PAIRS)))
    return GLYPH_COLOUR_PAIRS[index]


def _randomize_glyph_style(renderer: str, gen: np.random.Generator) -> dict:
    """Return a rich, clean, valid ``renderer_style`` dict for one glyph renderer."""
    fg, bg = _pick_colour_pair(gen)

    if renderer in BITMASK_RENDERERS:
        return clean(renderer, {
            "threshold": _float_in(gen, 0.25, 0.75),
            "fg": fg,
            "bg": bg,
        })
    if renderer == "glyph_ramp":
        return clean(renderer, {
            "ramp": str(_pick_any(gen, GLYPH_RAMPS)),
            "mode": str(_pick_any(gen, GLYPH_RAMP_MODES)),
            "offset": _float_in(gen, -0.3, 0.3),
            "invert": _random_bool(gen),
            "fg": fg,
            "bg": bg,
        })
    if renderer == "glyph_shape":
        return clean(renderer, {
            "fg": fg,
            "bg": bg,
            "normalise": _random_bool(gen),
        })
    if renderer == "text":
        return clean(renderer, {
            "line_distance": _float_in(gen, 0.9, 1.8),
            "kerning": _float_in(gen, 0.7, 1.5),
            "size_mode": str(_pick_any(gen, ("fixed", "variable"))),
            "weight_mode": str(_pick_any(gen, ("fixed", "variable"))),
            "fg": fg,
            "bg": bg,
            "seed": _int_in(gen, 0, 9999),
        })
    # A renderer this table does not describe: draw every declared option generically.
    specs = specs_for(renderer)
    return clean(renderer, {spec.key: _random_option_value(spec, gen) for spec in specs})


def _perturb_glyph_style(renderer: str, style: dict, gen: np.random.Generator) -> dict:
    """Vary the current renderer style gently: threshold, offset, invert, colours and modes."""
    values = dict(style)
    specs = {spec.key: spec for spec in specs_for(renderer)}

    if "threshold" in specs:
        current = float(values.get("threshold", specs["threshold"].default))
        values["threshold"] = round(
            float(np.clip(current + float(gen.uniform(-0.12, 0.12)), 0.05, 0.95)), 3
        )
    if "offset" in specs:
        current = float(values.get("offset", specs["offset"].default))
        values["offset"] = round(
            float(np.clip(current + float(gen.uniform(-0.15, 0.15)), -0.9, 0.9)), 3
        )
    if "invert" in specs and float(gen.random()) < 0.3:
        values["invert"] = not bool(values.get("invert", specs["invert"].default))
    if "normalise" in specs and float(gen.random()) < 0.3:
        values["normalise"] = not bool(values.get("normalise", specs["normalise"].default))
    if "line_distance" in specs:
        current = float(values.get("line_distance", specs["line_distance"].default))
        values["line_distance"] = round(
            float(np.clip(current + float(gen.uniform(-0.2, 0.2)), 0.6, 2.8)), 3
        )
    if "kerning" in specs:
        current = float(values.get("kerning", specs["kerning"].default))
        values["kerning"] = round(
            float(np.clip(current + float(gen.uniform(-0.15, 0.15)), 0.1, 1.9)), 3
        )
    for key in ("mode", "size_mode", "weight_mode"):
        if key in specs and float(gen.random()) < 0.4:
            choices = specs[key].choices
            if choices:
                values[key] = str(
                    _pick_other(gen, choices, values.get(key, specs[key].default))
                )
    if "seed" in specs and float(gen.random()) < 0.5:
        values["seed"] = _int_in(gen, 0, 9999)
    if ("fg" in specs or "bg" in specs) and float(gen.random()) < 0.5:
        fg, bg = _pick_colour_pair(gen)
        if "fg" in specs:
            values["fg"] = fg
        if "bg" in specs:
            values["bg"] = bg
    return clean(renderer, values)


# --- randomize actions -----------------------------------------------------------


def _random_effect_stack(gen: np.random.Generator, low: int, high: int) -> list[EffectInstance]:
    """Draw low to high distinct real effects, with randomised parameters."""
    effects = [info.id for info in list_effects()]
    if not effects:
        return []
    count = _int_in(gen, low, high)
    chosen = _sample_distinct(gen, effects, count)
    return [
        EffectInstance(
            effect_id=effect_id,
            params=_randomize_effect_params(effect_id, gen),
            enabled=True,
        )
        for effect_id in chosen
    ]


def randomize_dither(
    spec: PipelineSpec,
    rng: np.random.Generator | int | None = None,
) -> PipelineSpec:
    """Return a wholly new, renderable Dither combination drawn at random."""
    gen = _make_rng(rng)
    out = copy.deepcopy(spec)
    algos = [info.id for info in list_algorithms()]

    if algos:
        out.algorithm_id = str(_pick_other(gen, algos, out.algorithm_id))
        out.algorithm_params = _randomize_algorithm_params(out.algorithm_id, gen)
    out.palette = _pick_palette(gen, None)
    out.pixel_size = _clamp_pixel_size(int(_pick_any(gen, DITHER_PIXEL_SIZES)))
    _randomize_tonal(out, gen)
    out.post_effects = _random_effect_stack(gen, 0, 2)
    out.seed = _reroll_seed(gen, out.seed)
    return out


def randomize_glyph(
    spec: PipelineSpec,
    rng: np.random.Generator | int | None = None,
) -> PipelineSpec:
    """Return a wholly new, renderable Glyph combination drawn at random."""
    gen = _make_rng(rng)
    out = copy.deepcopy(spec)
    registered = set(list_renderers())
    renderers = [name for name in GLYPH_RENDERERS if name in registered]
    if not renderers:
        renderers = sorted(registered)
    algos = [info.id for info in list_algorithms()]

    if renderers:
        out.renderer = str(_pick_other(gen, renderers, out.renderer))
    out.renderer_style = _randomize_glyph_style(out.renderer, gen)
    out.pixel_size = _clamp_pixel_size(int(_pick_any(gen, GLYPH_PIXEL_SIZES)))

    # Roughly two thirds of random draws keep the quantised mode, one third goes continuous;
    # both are always represented, so repeated presses do not freeze on one look.
    quantise = algos and float(gen.random()) < 0.65
    if quantise:
        out.algorithm_id = str(_pick_other(gen, algos, out.algorithm_id))
        out.algorithm_params = _randomize_algorithm_params(out.algorithm_id, gen)
        out.palette = _pick_palette(gen, None)
    else:
        out.algorithm_id = None
        out.algorithm_params = {}
        out.palette = None

    _randomize_tonal(out, gen)
    out.post_effects = _random_effect_stack(gen, 0, 2)
    out.seed = _reroll_seed(gen, out.seed)
    return out


def randomize_glitch(
    spec: PipelineSpec,
    rng: np.random.Generator | int | None = None,
) -> PipelineSpec:
    """Return a wholly new Glitch stack while keeping the current renderer and style."""
    gen = _make_rng(rng)
    out = copy.deepcopy(spec)
    out.seed = _reroll_seed(gen, out.seed)
    # renderer and renderer_style are deliberately left untouched: in Glitch they belong to
    # how the frame is drawn, not to what the effect stack does.
    out.post_effects = _random_effect_stack(gen, 1, MAX_GLITCH_EFFECTS)
    _randomize_tonal(out, gen)
    return out


# --- mutate actions --------------------------------------------------------------


def mutate_dither(
    spec: PipelineSpec,
    rng: np.random.Generator | int | None = None,
) -> PipelineSpec:
    """Return a coherently mutated copy of a Dither PipelineSpec."""
    gen = _make_rng(rng)
    out = copy.deepcopy(spec)
    algos = [info.id for info in list_algorithms()]
    if not algos:
        return out

    # Ensure Dither always operates in quantised mode (both algorithm and palette present).
    if out.algorithm_id is None or out.palette is None:
        out.algorithm_id = str(_pick_other(gen, algos, None))
        out.algorithm_params = _randomize_algorithm_params(out.algorithm_id, gen)
        out.palette = _pick_palette(gen, None)

    # Choose 2 or 3 facets to mutate so each press gives a distinct, usable variation.
    facets = ["algorithm", "pixel_size", "palette", "tonal"]
    registered = {info.id for info in list_effects()}
    if out.algorithm_id is not None and out.algorithm_params:
        facets.append("algorithm_params")
    if out.post_effects:
        facets.append("effects")
    count = int(gen.integers(2, min(len(facets), 3) + 1))
    chosen = [facets[int(i)] for i in gen.choice(len(facets), size=count, replace=False)]

    for facet in chosen:
        if facet == "algorithm":
            out.algorithm_id = str(_pick_other(gen, algos, out.algorithm_id))
            out.algorithm_params = _randomize_algorithm_params(out.algorithm_id, gen)
        elif facet == "pixel_size":
            picked_size = int(_pick_other(gen, DITHER_PIXEL_SIZES, out.pixel_size))
            out.pixel_size = _clamp_pixel_size(picked_size)
        elif facet == "palette":
            out.palette = _pick_palette(gen, out.palette)
        elif facet == "algorithm_params" and out.algorithm_id is not None:
            out.algorithm_params = _mutate_algorithm_params(
                out.algorithm_id, out.algorithm_params, gen
            )
        elif facet == "tonal":
            _mutate_tonal(out, gen)
        elif facet == "effects":
            inst = out.post_effects[int(gen.integers(0, len(out.post_effects)))]
            if inst.effect_id in registered:
                inst.params = _mutate_effect_params(inst.effect_id, inst.params, gen)

    if out == spec:
        out.algorithm_id = str(_pick_other(gen, algos, out.algorithm_id))
        out.algorithm_params = _randomize_algorithm_params(out.algorithm_id, gen)
    return out


def mutate_glyph(
    spec: PipelineSpec,
    rng: np.random.Generator | int | None = None,
) -> PipelineSpec:
    """Return a coherently mutated copy of a Glyph PipelineSpec."""
    gen = _make_rng(rng)
    out = copy.deepcopy(spec)
    registered = set(list_renderers())
    renderers = [name for name in GLYPH_RENDERERS if name in registered]
    if not renderers:
        renderers = sorted(registered)
    algos = [info.id for info in list_algorithms()]

    facets = ["renderer", "style", "pixel_size", "tonal"]
    if out.algorithm_id is not None and out.palette is not None and algos:
        facets.extend(["algorithm", "palette"])
    registered_effects = {info.id for info in list_effects()}
    if out.post_effects:
        facets.append("effects")

    count = int(gen.integers(2, min(len(facets), 4) + 1))
    chosen = [facets[int(i)] for i in gen.choice(len(facets), size=count, replace=False)]

    for facet in chosen:
        if facet == "renderer" and renderers:
            new_renderer = str(_pick_other(gen, renderers, out.renderer))
            out.renderer = new_renderer
            out.renderer_style = _randomize_glyph_style(new_renderer, gen)
        elif facet == "style":
            out.renderer_style = _perturb_glyph_style(
                out.renderer, out.renderer_style, gen
            )
        elif facet == "pixel_size":
            out.pixel_size = _clamp_pixel_size(
                int(_pick_other(gen, GLYPH_PIXEL_SIZES, out.pixel_size))
            )
        elif facet == "algorithm" and algos:
            out.algorithm_id = str(_pick_other(gen, algos, out.algorithm_id))
            out.algorithm_params = _randomize_algorithm_params(out.algorithm_id, gen)
        elif facet == "palette":
            out.palette = _pick_palette(gen, out.palette)
        elif facet == "tonal":
            _mutate_tonal(out, gen)
        elif facet == "effects":
            inst = out.post_effects[int(gen.integers(0, len(out.post_effects)))]
            if inst.effect_id in registered_effects:
                inst.params = _mutate_effect_params(inst.effect_id, inst.params, gen)

    if out == spec:
        out.renderer_style = _perturb_glyph_style(out.renderer, out.renderer_style, gen)
        if out == spec and renderers:
            out.renderer = str(_pick_other(gen, renderers, out.renderer))
            out.renderer_style = _randomize_glyph_style(out.renderer, gen)
    return out


def _structural_glitch_step(
    out: PipelineSpec,
    gen: np.random.Generator,
    registered: set[str],
    all_effects: list[str],
) -> None:
    """Apply at most one gentle structural change: add, replace or remove one effect."""
    slots = out.post_effects
    operations: list[str] = []
    if slots:
        operations.append("replace")
    if len(slots) < MAX_GLITCH_EFFECTS:
        operations.append("add")
    if len(slots) >= 2:
        operations.append("remove")
    operation = str(_pick_any(gen, operations))

    if operation == "add":
        present = {inst.effect_id for inst in slots}
        pool = [effect_id for effect_id in all_effects if effect_id not in present]
        if not pool:
            return
        effect_id = str(_pick_any(gen, pool))
        slots.append(
            EffectInstance(
                effect_id=effect_id,
                params=_randomize_effect_params(effect_id, gen),
                enabled=True,
            )
        )
    elif operation == "replace" and slots:
        index = int(gen.integers(0, len(slots)))
        present = {inst.effect_id for inst in slots}
        pool = [effect_id for effect_id in all_effects if effect_id not in present]
        if not pool:
            return
        effect_id = str(_pick_any(gen, pool))
        slots[index] = EffectInstance(
            effect_id=effect_id,
            params=_randomize_effect_params(effect_id, gen),
            enabled=True,
        )
    elif operation == "remove" and len(slots) >= 2:
        del slots[int(gen.integers(0, len(slots)))]


def mutate_glitch(
    spec: PipelineSpec,
    rng: np.random.Generator | int | None = None,
) -> PipelineSpec:
    """Return a gently mutated Glitch spec: reroll seed and vary the current effect stack."""
    gen = _make_rng(rng)
    out = copy.deepcopy(spec)
    out.seed = _reroll_seed(gen, out.seed)

    all_effects = [info.id for info in list_effects()]
    registered = set(all_effects)
    if not all_effects:
        return out

    if not out.post_effects:
        effect_id = str(_pick_any(gen, all_effects))
        out.post_effects.append(
            EffectInstance(
                effect_id=effect_id,
                params=_randomize_effect_params(effect_id, gen),
                enabled=True,
            )
        )
        return out

    if not any(inst.enabled for inst in out.post_effects):
        # A stack with every effect switched off would mutate into nothing: wake one up so
        # the press is visible, before the parameters of the enabled effects are varied.
        target = out.post_effects[int(gen.integers(0, len(out.post_effects)))]
        target.enabled = True

    for inst in out.post_effects:
        if inst.enabled and inst.effect_id in registered:
            inst.params = _mutate_effect_params(inst.effect_id, inst.params, gen)

    # An unknown effect id is never dropped or replaced: a newer preset opened in this
    # build must survive a mutation untouched, which is why the structural step only runs
    # when every current effect is known.
    every_known = all(inst.effect_id in registered for inst in out.post_effects)
    if every_known and float(gen.random()) < GLITCH_STRUCTURE_CHANCE:
        _structural_glitch_step(out, gen, registered, all_effects)
    return out


__all__ = [
    "BRIGHTNESS_RANGE",
    "CONTRAST_RANGE",
    "DITHER_PIXEL_SIZES",
    "FREE_ANGLES",
    "GAMMA_RANGE",
    "GLYPH_PIXEL_SIZES",
    "GLYPH_RENDERERS",
    "SATURATION_RANGE",
    "mutate_dither",
    "mutate_glitch",
    "mutate_glyph",
    "randomize_dither",
    "randomize_glitch",
    "randomize_glyph",
]
