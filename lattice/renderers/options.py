"""Renderer option metadata shared by every mode: what a panel shows and what it writes.

The tables below mirror the option names and defaults documented in §9 and §10 for the
renderers the core registers. They are the *view* side only: ``clean()`` writes a style
dict the renderers accept, and the panel drops every option still at its default so a
preset stays minimal. ``defaults_for()`` must render exactly like ``{}`` — a test pins it.

This module is deliberately Qt-free and free of any ``lattice.modes`` or ``lattice.renderers``
import: Glyph, Dither and Glitch all read it (D5), so it must import without a toolkit and
without dragging in the package that holds it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Kind = Literal["text", "colour", "float", "int", "bool", "choice"]

TRANSPARENT = "transparent"
RAMP_HINT = "darkest character first"
COLOUR_HINT = "#rrggbb or transparent"
_HEX6 = re.compile(r"#[0-9a-fA-F]{6}\Z")
_HEX8 = re.compile(r"#[0-9a-fA-F]{8}\Z")
# Every renderer that accepts a colour option also accepts #rrggbbaa and 'transparent'
# (Lot R4): the validator mirrors the renderers' own parsers.
_ALPHA_COLOURS = frozenset({
    "glyph_ramp", "glyph_shape", "braille", "quadrant", "sextant", "half_block",
    "text", "placed", "stroke", "plotter",
})
# Pairs that accept only a plain opaque #rrggbb, whatever their renderer allows elsewhere:
# stroke's base_colour shades a band and a shaded band carries no alpha (stroke.py).
_OPAQUE_ONLY_KEYS = frozenset({("stroke", "base_colour")})


def _allows_alpha(renderer: str, key: str) -> bool:
    """Return True when one colour option of renderer accepts 'transparent' or #rrggbbaa."""
    return renderer in _ALPHA_COLOURS and (renderer, key) not in _OPAQUE_ONLY_KEYS


@dataclass(frozen=True)
class OptionSpec:
    """One renderer option: its style key, its widget kind, its default and its bounds."""

    key: str
    label: str
    kind: Kind
    default: object = ""
    choices: tuple[str, ...] = ()
    minimum: float | None = None
    maximum: float | None = None
    step: float = 1.0
    nullable: bool = False
    hint: str = ""


_RAMP = (
    OptionSpec("ramp", "Ramp", "text", "@%#*+=-:. ", hint=RAMP_HINT),
    OptionSpec("font", "Font file", "text", "", nullable=True, hint="empty = bundled font"),
    OptionSpec("fg", "Foreground", "colour", "#000000", hint=COLOUR_HINT),
    OptionSpec("bg", "Background", "colour", "#ffffff", hint=COLOUR_HINT),
    OptionSpec(
        "mode", "Mode", "choice", "mono",
        choices=("mono", "fg_colour", "bg_colour", "palette"),
        hint="palette = each glyph takes its cell colour",
    ),
    OptionSpec("offset", "Offset", "float", 0.0, minimum=-1.0, maximum=1.0, step=0.05),
    OptionSpec("invert", "Invert", "bool", False),
    OptionSpec(
        "inject", "Inject", "text", "", nullable=True,
        hint="characters to draw instead of the ramp, ordered by their measured ink",
    ),
    OptionSpec(
        "brightness_matched", "Brightness matched", "bool", False,
        hint="pick the glyph whose rendered brightness matches the cell",
    ),
    OptionSpec(
        "edges", "Edges", "bool", False,
        hint="draw the Sobel contours of the image with directional glyphs",
    ),
    OptionSpec(
        "edge_threshold", "Edge threshold", "float", 0.25, minimum=0.05, maximum=0.95, step=0.05,
        hint="gradient magnitude above which a cell counts as a contour",
    ),
    OptionSpec(
        "character_offset", "Character offset", "int", 0, minimum=-32, maximum=32,
        hint="cyclic ramp shift, in characters",
    ),
    OptionSpec(
        "size_by_luma", "Size by luma (halftone)", "bool", False,
        hint="scale each glyph from 0.35x to 1.0x of the cell by local ink density",
    ),
)

_SHAPE = (
    OptionSpec("alphabet", "Alphabet", "text", "", nullable=True,
               hint="empty = every printable ASCII character"),
    OptionSpec("font", "Font file", "text", "", nullable=True, hint="empty = bundled font"),
    OptionSpec("fg", "Foreground", "colour", "#000000", hint=COLOUR_HINT),
    OptionSpec("bg", "Background", "colour", "#ffffff", hint=COLOUR_HINT),
    OptionSpec("normalise", "Normalise by the alphabet maximum", "bool", True),
    OptionSpec(
        "mode", "Mode", "choice", "mono", choices=("mono", "fg_colour"),
        hint="fg_colour = each glyph takes its cell colour",
    ),
    OptionSpec("invert", "Invert", "bool", False,
               hint="on = bright subjects draw ink on a dark canvas"),
)

_BITMASK = (
    OptionSpec("threshold", "Threshold", "float", 0.5, minimum=0.0, maximum=1.0, step=0.05),
    OptionSpec("fg", "Foreground", "colour", "#000000", hint=COLOUR_HINT),
    OptionSpec("bg", "Background", "colour", "#ffffff", hint=COLOUR_HINT),
    OptionSpec(
        "mode", "Mode", "choice", "mono", choices=("mono", "fg_colour"),
        hint="fg_colour = each cell's dots take its cell colour",
    ),
    OptionSpec("invert", "Invert", "bool", False,
               hint="on = bright sub-points light up dots on a dark background"),
)

_TEXT = (
    OptionSpec(
        "text", "Paragraph", "text",
        "Lattice renders a paragraph in a real font, one glyph at a time.",
    ),
    OptionSpec("font", "Font file", "text", "", nullable=True, hint="empty = bundled font"),
    OptionSpec("size", "Point size", "int", 0, minimum=0, maximum=512, nullable=True,
               hint="0 = fitted to the cells"),
    OptionSpec("line_distance", "Line distance", "float", 1.2, minimum=0.5, maximum=3.0,
               step=0.05),
    OptionSpec("kerning", "Kerning", "float", 1.0, minimum=0.0, maximum=2.0, step=0.05),
    OptionSpec("size_mode", "Size", "choice", "variable", choices=("fixed", "variable")),
    OptionSpec("weight_mode", "Weight", "choice", "variable", choices=("fixed", "variable")),
    OptionSpec("fg", "Foreground", "colour", "#000000", hint=COLOUR_HINT),
    OptionSpec("bg", "Background", "colour", "#ffffff", hint=COLOUR_HINT),
    OptionSpec("seed", "Seed", "int", 0, minimum=0, maximum=9999),
)

_PLACED = (
    OptionSpec(
        "placement", "Placement", "choice", "spiral",
        choices=("spiral", "brick", "weave", "phyllotaxis", "path"),
        hint="the geometry that spaces the instances",
    ),
    OptionSpec(
        "shape", "Shape", "choice", "square", choices=("square", "circle", "glyph"),
        hint="glyph = one character per instance",
    ),
    OptionSpec("glyph", "Glyph", "text", "●", hint="only read by shape=glyph"),
    OptionSpec("spacing", "Spacing", "float", 0.0, minimum=0.0, maximum=20.0, step=0.5),
    OptionSpec("ring_offset", "Ring offset", "float", 0.0, minimum=-50.0, maximum=100.0,
               step=1.0, hint="spiral only, in degrees of winding"),
    OptionSpec("pattern_offset", "Pattern offset", "float", 1.0, minimum=0.3, maximum=1.5,
               step=0.05, hint="spiral only, widens the angular step"),
    OptionSpec("instance_scale", "Instance scale", "float", 1.0, minimum=0.25, maximum=3.0,
               step=0.05, hint="instance box, in cells"),
    OptionSpec("jitter", "Jitter", "float", 0.0, minimum=0.0, maximum=0.5, step=0.01,
               hint="fraction of the instance box"),
    OptionSpec("keep_upright", "Keep upright", "bool", False),
    OptionSpec("bg", "Background", "colour", "#000000", hint=COLOUR_HINT),
    OptionSpec("seed", "Seed", "int", 0, minimum=0, maximum=2**31 - 1),
)

_STROKE = (
    OptionSpec("bands", "Bands", "int", 40, minimum=2, maximum=100,
               hint="concentric bands across the ribbon, 2 to 100"),
    OptionSpec("light_direction", "Light direction", "float", 135.0, minimum=0.0, maximum=360.0,
               step=5.0, hint="degrees; 135 lights a 45-degree segment square on"),
    OptionSpec(
        "colour_type", "Colour type", "choice", "lit", choices=("lit", "cylinder"),
        hint="lit = §A.8 type 0 with its specular, cylinder = type 3",
    ),
    OptionSpec("light_effect", "Light effect", "bool", True,
               hint="off = the plain ramp, no highlight"),
    OptionSpec("base_colour", "Base colour", "colour", "#c0c0c0", hint="#rrggbb"),
    OptionSpec("bg", "Background", "colour", "#000000", hint=COLOUR_HINT),
    OptionSpec("width", "Width", "float", 8.0, minimum=1.0, maximum=64.0, step=1.0,
               hint="the ribbon's half-width, in pixels"),
    OptionSpec("profile", "Width profile", "choice", "constant",
               choices=("constant", "linear", "inverse"),
               hint="§A.7's three profiles along the line"),
    OptionSpec("line_type", "Dash type", "int", 0, minimum=0, maximum=6,
               hint="0 = solid, 1 = zigzag, 2 = wave; §A.7 prints those three"),
    OptionSpec("dot_type", "Dot profile", "int", 0, minimum=0, maximum=6,
               hint="0 = none; §A.7's six dot profiles otherwise"),
)

_PLOTTER = (
    OptionSpec(
        "mode", "Mode", "choice", "stipple",
        choices=("stipple", "flow_field", "hatching", "wavy_intaglio", "contour_lines"),
        hint="stipple = Voronoi dots, flow_field = streamlines, hatching = cross-hatch, "
             "wavy_intaglio = engraving waves, contour_lines = Marching Squares isolines",
    ),
    OptionSpec("density", "Density", "float", 1.0, minimum=0.1, maximum=4.0, step=0.1,
               hint="relative ink density of stipples, streamlines or hatch lines"),
    OptionSpec("iterations", "Iterations", "int", 8, minimum=0, maximum=50,
               hint="stipple only, weighted Lloyd relaxation passes"),
    OptionSpec("line_width", "Line width", "float", 1.0, minimum=0.5, maximum=8.0, step=0.5,
               hint="stroke width or stipple diameter, in pixels"),
    OptionSpec("spacing", "Spacing", "float", 6.0, minimum=1.0, maximum=32.0, step=0.5,
               hint="flow_field and hatching spacing, in pixels"),
    OptionSpec("angle", "Angle", "float", 45.0, minimum=0.0, maximum=180.0, step=5.0,
               hint="hatching base angle or flat-region flow angle, in degrees"),
    OptionSpec("tsp", "TSP art", "bool", False,
               hint="stipple only, connect dots into one continuous path per colour"),
    OptionSpec("seed", "Seed", "int", 0, minimum=0, maximum=2**31 - 1),
    OptionSpec("background", "Background", "colour", "#ffffff", hint=COLOUR_HINT),
    OptionSpec("frequency", "Wave frequency", "float", 0.25, minimum=0.01, maximum=2.0,
               step=0.05, hint="wavy_intaglio only, oscillation cycles per pixel"),
    OptionSpec("amplitude", "Wave amplitude", "float", 2.5, minimum=0.0, maximum=20.0,
               step=0.5, hint="wavy_intaglio only, maximum wobble in pixels"),
    OptionSpec("threshold", "Ink threshold", "float", 0.08, minimum=0.0, maximum=1.0,
               step=0.01, hint="wavy_intaglio only, lightest ink still engraved"),
    OptionSpec("levels", "Contour levels", "int", 8, minimum=1, maximum=32,
               hint="contour_lines only, number of isolines"),
    OptionSpec("smooth", "Smooth passes", "int", 1, minimum=0, maximum=8,
               hint="contour_lines only, 3x3 Gaussian passes on luma"),
)

OPTIONS: dict[str, tuple[OptionSpec, ...]] = {
    "pixel": (),
    "glyph_ramp": _RAMP,
    "glyph_shape": _SHAPE,
    "braille": _BITMASK,
    "sextant": _BITMASK,
    "quadrant": _BITMASK,
    "half_block": _BITMASK,
    "text": _TEXT,
    "placed": _PLACED,
    "stroke": _STROKE,
    "plotter": _PLOTTER,
}


def specs_for(renderer: str) -> tuple[OptionSpec, ...]:
    """Return the options of renderer, or no option for a renderer this table does not name."""
    return OPTIONS.get(renderer, ())


def defaults_for(renderer: str) -> dict:
    """Return every option of renderer at its declared default, as a probe of the table."""
    resolved: dict = {}
    for spec in specs_for(renderer):
        value = _coerce(spec, spec.default)
        if value is not None:
            resolved[spec.key] = value
    return resolved


def clean(renderer: str, values: Mapping) -> dict:
    """Return the style dict of renderer: known keys only, coerced, defaults dropped."""
    cleaned: dict = {}
    for spec in specs_for(renderer):
        if spec.key not in values:
            continue
        value = _coerce(spec, values[spec.key])
        if value is None or value == spec.default:
            continue
        cleaned[spec.key] = value
    return cleaned


def _coerce(spec: OptionSpec, value: object) -> object | None:
    """Coerce one option to its declared type, or return None when it is unset.

    A text option is kept verbatim: a ramp's trailing space is a real glyph, and stripping
    it would silently change what the renderer draws.
    """
    if spec.kind == "bool":
        return bool(value)
    if spec.kind == "choice":
        if value not in spec.choices:
            raise ValueError(f"{spec.key} must be one of {spec.choices}, got {value!r}")
        return str(value)
    if spec.kind == "float":
        return float(value)  # type: ignore[arg-type]
    if spec.kind == "int":
        number = int(value)  # type: ignore[arg-type]
        return None if spec.nullable and number <= 0 else number
    text = "" if value is None else str(value)
    return None if spec.nullable and not text.strip() else text


def valid(renderer: str, spec: OptionSpec, text: str) -> bool:
    """Return True when text is a usable value of one option of renderer.

    The rules mirror what the renderers themselves accept (§9, §10): a colour must
    parse (plus 'transparent' and #rrggbbaa for the colour options that allow them),
    a ramp must not be empty, and a font path must name an existing file. Every
    other option is accepted verbatim.
    """
    if spec.kind == "colour":
        cleaned = text.strip().lower()
        if _HEX6.fullmatch(cleaned) is not None:
            return True
        return _allows_alpha(renderer, spec.key) and (
            cleaned == TRANSPARENT or _HEX8.fullmatch(cleaned) is not None
        )
    if spec.key == "ramp":
        return bool(text)
    if spec.key == "font":
        return not text or Path(text).is_file()
    return True


def invalid_hint(renderer: str, spec: OptionSpec) -> str:
    """Return the one-line hint to show while one option value is not usable."""
    if spec.kind == "colour":
        allowed = "#rrggbbaa or transparent" if _allows_alpha(renderer, spec.key) else "#rrggbb"
        return f"{spec.key} must be {allowed}"
    if spec.key == "ramp":
        return "the ramp must not be empty"
    if spec.key == "font":
        return "the font path must name an existing file"
    return ""


__all__ = ["OptionSpec", "OPTIONS", "clean", "defaults_for", "invalid_hint", "specs_for",
           "valid"]
