"""Native MCP stdio server for Lattice: ``lattice mcp``.

The server speaks the Model Context Protocol over stdio: one JSON-RPC 2.0 object per
line on stdin, one response per line on stdout, and every log line on stderr, so
stdout stays strictly machine-readable. It exposes nine headless tools over the
Lattice core (the looks catalogue, algorithms, effects, renderers, preset
validation, rendering, contact sheets and print exports).

This module is pure Python plus the Lattice core: no PySide6 and no ``lattice.ui``
import, so it runs on a machine without the ``[ui]`` extra. The looks catalogue is
therefore read straight from ``presets/looks/index.json`` and the preset files it
points at, in plain Python, instead of going through the UI package (whose
``__init__`` pulls Qt on import).

Testing hooks: ``handle_message`` answers one decoded JSON-RPC message,
``call_tool`` runs one tool directly, and ``run_stdio`` drives the line protocol.
"""

from __future__ import annotations

import inspect
import json
import logging
import math
import os
import re
import sys
import unicodedata
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image as PILImage
from PIL import ImageDraw as PILImageDraw
from PIL import ImageFont as PILImageFont

import lattice
import lattice.dither  # noqa: F401  (importing the package registers every algorithm)
import lattice.effects  # noqa: F401  (importing the package registers every effect)
import lattice.renderers  # noqa: F401  (importing the package registers every renderer)
from lattice import color, pipeline
from lattice.cell import RenderStyle, get_renderer, list_renderers
from lattice.palettes.builtin import builtin_names, get_builtin
from lattice.palettes.extract import MAX_K, MIN_K
from lattice.pipeline import (
    ALPHA_MODES,
    MAX_PALETTE_SIZE,
    MAX_PIXEL_SIZE,
    MIN_PALETTE_SIZE,
    MIN_PIXEL_SIZE,
    RESERVED_ALPHA,
    PaletteSpec,
    PipelineSpec,
    resolve_palette,
)
from lattice.plotter import MODES as PLOTTER_MODES
from lattice.preset import from_json as preset_from_json
from lattice.preset import to_pipeline_spec
from lattice.presets import PALETTE_SOURCES, load_preset
from lattice.registry import (
    get_algorithm,
    get_effect,
    list_algorithms,
    list_effects,
    resolve_params,
)
from lattice.renderers import options as renderer_options
from lattice.renderers.plotter import (
    AMPLITUDE_BOUNDS,
    ANGLE_BOUNDS,
    CONTOUR_LEVELS_BOUNDS,
    CONTOUR_SMOOTH_BOUNDS,
    DENSITY_BOUNDS,
    FREQUENCY_BOUNDS,
    ITERATIONS_BOUNDS,
    LINE_WIDTH_BOUNDS,
    SEED_BOUNDS,
    SPACING_BOUNDS,
    WAVY_THRESHOLD_BOUNDS,
    PlotterRenderer,
)
from lattice.riso import BLEED_MODES, MAX_INKS_LIMIT, MIX_MODES, export_riso
from lattice.svg import render_svg
from lattice.svg_plotter import VALID_UNITS, export_plotter_svg
from lattice.textout import render_text
from lattice.types import RGB8, RGBA8, Image, ParamSpec

LOGGER = logging.getLogger("lattice.mcp")

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "lattice"

# JSON-RPC 2.0 error codes.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

REPO_ROOT = Path(__file__).resolve().parents[1]
LOOKS_INDEX_PATH = REPO_ROOT / "presets" / "looks" / "index.json"
LOOK_MODES = ("dither", "glyph", "glitch")
# Renderers that belong to the Glyph application; the same explicit set the UI
# catalogue uses, duplicated here so this module never imports ``lattice.ui``.
GLYPH_RENDERERS = frozenset({"glyph_ramp", "glyph_shape", "text", "braille", "quadrant"})
MAX_SWATCHES = 5

INPUT_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp"})
RASTER_FORMATS = frozenset({"png", "webp"})
TEXT_FORMATS = frozenset({"txt", "ansi", "ansi16", "ansi256", "html"})
OUTPUT_FORMATS = frozenset({"png", "webp", "svg", "txt", "ansi", "ansi16", "ansi256", "html"})
OUTPUT_SUFFIXES = {
    "png": ".png",
    "webp": ".webp",
    "svg": ".svg",
    "txt": ".txt",
    "ansi": ".ansi",
    "ansi16": ".ansi",
    "ansi256": ".ansi",
    "html": ".html",
}

RENDER_OVERRIDE_KEYS = frozenset({
    "pixel_size", "algorithm_id", "palette", "seed", "brightness", "contrast", "gamma",
    "saturation", "renderer", "renderer_style", "alpha_mode",
})
PALETTE_OVERRIDE_KEYS = frozenset({
    "source", "name", "colors", "extract_k", "extract_method", "locked", "order",
})
RISO_OPTION_KEYS = frozenset({
    "dpi", "bleed_mm", "bleed_mode", "crop_marks", "paper_color", "trapping_px",
    "ink_opacity", "max_inks", "include_paper", "pdf", "png_plates", "preview",
    "invert_stencil", "mix_mode",
})
RISO_BOOL_KEYS = frozenset({
    "crop_marks", "include_paper", "pdf", "png_plates", "preview", "invert_stencil",
})
PLOTTER_STYLE_KEYS = frozenset({
    "mode", "density", "iterations", "line_width", "spacing", "angle", "tsp", "seed",
    "background", "frequency", "amplitude", "threshold", "levels", "smooth",
})
PLOTTER_EXPORT_KEYS = frozenset({
    "optimize", "simplify_tol", "merge_tol", "unit", "vpype_optimize",
})
PLOTTER_FLOAT_BOUNDS = (
    ("density", DENSITY_BOUNDS),
    ("spacing", SPACING_BOUNDS),
    ("angle", ANGLE_BOUNDS),
    ("line_width", LINE_WIDTH_BOUNDS),
    ("frequency", FREQUENCY_BOUNDS),
    ("amplitude", AMPLITUDE_BOUNDS),
    ("threshold", WAVY_THRESHOLD_BOUNDS),
)
PLOTTER_INT_BOUNDS = (
    ("iterations", ITERATIONS_BOUNDS),
    ("seed", SEED_BOUNDS),
    ("levels", CONTOUR_LEVELS_BOUNDS),
    ("smooth", CONTOUR_SMOOTH_BOUNDS),
)

_HEX6_RE = re.compile(r"#[0-9a-fA-F]{6}\Z")
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")

# Bounds for the riso export options, mirroring lattice.riso's own validation.
RISO_DPI_BOUNDS = (1, 10000)
RISO_BLEED_BOUNDS = (0.0, 1000.0)
RISO_TRAPPING_BOUNDS = (0, 1024)
RISO_INK_OPACITY_BOUNDS = (0.0, 1.0)
RISO_MAX_INKS_BOUNDS = (1, MAX_INKS_LIMIT)
# Tone overrides are gains around the neutral 0.0, bounded to [-1, 1].
TONE_BOUNDS = (-1.0, 1.0)


class ToolError(Exception):
    """A tool call the server cannot honour: bad arguments, missing files, failed render.

    ``tools/call`` turns this into a result with ``isError: true``; the server itself
    keeps running.
    """


# ---------------------------------------------------------------------------
# JSON helpers


def _json_default(value: Any) -> Any:
    """Make numpy and Path values JSON-serialisable in tool payloads."""
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, np.floating):
        return float(value)
    if isinstance(value, np.ndarray):
        return value.tolist()
    raise TypeError(f"not JSON-serialisable: {type(value).__name__}")


def _fold(text: object) -> str:
    """Fold case and accents with NFKD, keeping the base letters."""
    decomposed = unicodedata.normalize("NFKD", str(text))
    return "".join(char for char in decomposed if not unicodedata.combining(char)).casefold()


def _read_json_object(path: Path) -> dict:
    """Read a JSON object from path, naming the file in every error."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return data


# ---------------------------------------------------------------------------
# Looks catalogue (pure Python: presets/looks/index.json plus the preset files)


def _user_looks_dir() -> Path:
    """Return the user look directory, XDG aware, without creating it."""
    config = os.environ.get("XDG_CONFIG_HOME")
    root = Path(config) if config else Path.home() / ".config"
    return root / "lattice" / "looks"


def _mode_from_data(data: dict, spec: PipelineSpec) -> str:
    """Classify a preset as dither, glyph or glitch from its app field or its shape."""
    app = data.get("app")
    if app in LOOK_MODES:
        return str(app)
    raw_renderer = data.get("renderer")
    if isinstance(raw_renderer, dict):
        raw_renderer = raw_renderer.get("name")
    renderer = raw_renderer if isinstance(raw_renderer, str) else spec.renderer
    if renderer in GLYPH_RENDERERS:
        return "glyph"
    if spec.algorithm_id is None and spec.palette is None:
        return "glitch"
    return "dither"


def _row_hex(row: Any) -> str:
    """Format one float palette row as #RRGGBB."""
    channels = [max(0, min(255, int(round(float(value) * 255.0)))) for value in row[:3]]
    return "#{:02X}{:02X}{:02X}".format(*channels)


def _swatches_from_spec(spec: PipelineSpec) -> list[str]:
    """Return up to five palette swatches: declared colours first, builtin palette second."""
    palette = spec.palette
    if palette is None:
        return []
    declared = [colour for colour in palette.colors if _HEX6_RE.fullmatch(str(colour))]
    if declared:
        seen: dict[str, None] = {}
        for colour in declared:
            seen.setdefault(colour.upper(), None)
        return list(seen)[:MAX_SWATCHES]
    if palette.source == "builtin" and palette.name in builtin_names():
        return [_row_hex(row) for row in get_builtin(palette.name)[:MAX_SWATCHES]]
    return []


def _look_entry(
    path: Path,
    *,
    look_id: str,
    name: str | None,
    family: str,
    aliases: list[str],
    readonly: bool,
) -> dict:
    """Build one catalogue entry from a preset file, reading the JSON directly."""
    data = _read_json_object(path)
    spec = load_preset(path)
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    display = name or str(meta.get("name") or path.stem)
    return {
        "id": look_id,
        "name": display,
        "family": family,
        "mode": _mode_from_data(data, spec),
        "path": str(path),
        "aliases": list(aliases),
        "swatches": _swatches_from_spec(spec),
        "readonly": readonly,
    }


def _string_list(value: object) -> list[str]:
    """Return the string items of a list-like value, ignoring anything else."""
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value if isinstance(item, str)]


def _catalogue() -> list[dict]:
    """Return the looks catalogue: the curated tier first, then the user tier, ids unique.

    Curated entries come from ``presets/looks/index.json`` with paths resolved strictly
    under the repository root; user entries are the ``*.json`` files of the XDG user
    directory. An unreadable entry is skipped, never fatal.
    """
    entries: list[dict] = []
    seen: set[str] = set()

    def _add(entry: dict) -> None:
        unique = entry["id"]
        suffix = 2
        while unique in seen:
            unique = f"{entry['id']}_{suffix}"
            suffix += 1
        entry["id"] = unique
        seen.add(unique)
        entries.append(entry)

    if LOOKS_INDEX_PATH.is_file():
        index = _read_json_object(LOOKS_INDEX_PATH)
        raw_looks = index.get("looks")
        if isinstance(raw_looks, list):
            for item in raw_looks:
                if not isinstance(item, dict):
                    continue
                relative = item.get("path")
                if not isinstance(relative, str) or not relative:
                    continue
                path = (REPO_ROOT / relative).resolve()
                if not path.is_relative_to(REPO_ROOT) or not path.is_file():
                    continue
                try:
                    _add(_look_entry(
                        path,
                        look_id=str(item.get("id") or path.stem),
                        name=item.get("name") if isinstance(item.get("name"), str) else None,
                        family=str(item.get("family") or ""),
                        aliases=_string_list(item.get("aliases")),
                        readonly=True,
                    ))
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    LOGGER.warning("skipping unreadable curated look %s: %s", path, exc)
    user_dir = _user_looks_dir()
    try:
        user_files = sorted(p for p in user_dir.glob("*.json")
                             if p.is_file() and p.name != LOOKS_INDEX_PATH.name)
    except OSError:
        user_files = []
    for path in user_files:
        try:
            data = _read_json_object(path)
            meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
            _add(_look_entry(
                path.resolve(),
                look_id=path.stem,
                name=str(meta.get("name")) if meta.get("name") else None,
                family="mine",
                aliases=_string_list(meta.get("aliases")),
                readonly=False,
            ))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            LOGGER.warning("skipping unreadable user look %s: %s", path, exc)
    return entries


def _matches_query(entry: dict, query: str) -> bool:
    """Return True when every token of query appears in name, family, mode or aliases."""
    tokens = [token for token in _fold(query).split() if token]
    if not tokens:
        return True
    fields = (entry["name"], entry["family"], entry["mode"], *entry["aliases"])
    haystack = " ".join(_fold(field) for field in fields)
    return all(token in haystack for token in tokens)


def _find_look(look_id: str) -> dict | None:
    """Return the catalogue entry whose id or alias is look_id, or None."""
    for entry in _catalogue():
        if entry["id"] == look_id or look_id in entry["aliases"]:
            return entry
    return None


# ---------------------------------------------------------------------------
# Argument validation helpers


def _opt_str(value: Any, name: str) -> str | None:
    """Return value as a string when given, None when None, else raise ToolError."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ToolError(f"{name} must be a string, got {value!r}")
    return value


def _require_str(value: Any, name: str) -> str:
    """Return value as a non-empty string or raise ToolError."""
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"{name} must be a non-empty string, got {value!r}")
    return value


def _finite_in_bounds(name: str, value: Any, bounds: tuple[float, float]) -> float:
    """Validate a finite number inside [low, high] and return it as float."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolError(f"{name} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ToolError(f"{name} must be finite, got {value!r}")
    low, high = bounds
    if not low <= number <= high:
        raise ToolError(f"{name} must be in [{low}, {high}], got {number}")
    return number


def _int_in_bounds(name: str, value: Any, bounds: tuple[int, int]) -> int:
    """Validate an integer inside [low, high] and return it."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f"{name} must be an integer, got {value!r}")
    low, high = bounds
    if not low <= value <= high:
        raise ToolError(f"{name} must be in [{low}, {high}], got {value}")
    return int(value)


def _parse_flatten(value: Any) -> tuple[float, float, float]:
    """Parse a flatten colour (#RRGGBB) into an RGB tuple of floats in [0, 1]."""
    if not isinstance(value, str):
        raise ToolError(f"flatten must be a #rrggbb string, got {value!r}")
    digits = value.strip().lstrip("#").lower()
    if len(digits) != 6 or not _HEX_DIGITS.issuperset(digits):
        raise ToolError(f"flatten must be #rrggbb, got {value!r}")
    return (
        int(digits[0:2], 16) / 255.0,
        int(digits[2:4], 16) / 255.0,
        int(digits[4:6], 16) / 255.0,
    )


def _input_path(input_path: Any) -> Path:
    """Validate input_path and return it as a Path; the file must exist with a known suffix."""
    path_str = _require_str(input_path, "input_path")
    path = Path(path_str).expanduser()
    if not path.is_file():
        raise ToolError(f"input not found: {path}")
    if path.suffix.lower() not in INPUT_SUFFIXES:
        raise ToolError(
            f"unsupported input suffix {path.suffix!r}; expected one of {sorted(INPUT_SUFFIXES)}"
        )
    return path


def _load_pil_image(input_path: Any) -> PILImage.Image:
    """Open input_path as a Pillow image (fully loaded), strictly validated."""
    path = _input_path(input_path)
    try:
        with PILImage.open(path) as handle:
            return handle.copy()
    except (OSError, ValueError) as exc:
        raise ToolError(f"cannot read image {path}: {exc}") from None


def _load_input_image(input_path: Any) -> Image:
    """Load input_path as float32 RGB (or RGBA when it carries alpha), strictly validated."""
    path = _input_path(input_path)
    try:
        with PILImage.open(path) as handle:
            return color.to_float_auto(handle)
    except (OSError, ValueError) as exc:
        raise ToolError(f"cannot read image {path}: {exc}") from None


def _require_distinct_output(input_path: Path, output_path: Path) -> None:
    """Refuse an output_path that resolves to the input file: never overwrite the original."""
    try:
        same = output_path.resolve() == input_path.resolve()
    except (OSError, ValueError):
        same = False
    if same:
        raise ToolError(
            f"output_path must differ from input_path ({input_path}); "
            "refusing to overwrite the original"
        )


def _ensure_parent(path: Path) -> None:
    """Create the parent directory of path, once every parameter is already validated."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ToolError(f"cannot create {path.parent}: {exc}") from None


def _prepare_output(
    output_path: Any, fmt: Any, *, input_path: Path | None = None
) -> tuple[Path, str]:
    """Validate output_path and the format, return both; the parent dir is made later.

    The format comes from the explicit ``fmt`` argument when given, else from the
    output suffix, else png. A suffix that is not a known output format is an error,
    and an explicit format must agree with the suffix.
    """
    path_str = _require_str(output_path, "output_path")
    path = Path(path_str).expanduser()
    suffix = path.suffix.lower()
    valid_suffixes = sorted(set(OUTPUT_SUFFIXES.values()))
    suffix_fmt = suffix.lstrip(".") if suffix else None
    if suffix and suffix not in valid_suffixes:
        raise ToolError(
            f"unsupported output suffix {suffix!r}; expected one of {valid_suffixes}"
        )
    if fmt is None:
        format_name = suffix_fmt or "png"
    else:
        if not isinstance(fmt, str) or fmt.lower() not in OUTPUT_FORMATS:
            raise ToolError(f"unknown format {fmt!r}; expected one of {sorted(OUTPUT_FORMATS)}")
        format_name = fmt.lower()
        # The .ansi suffix covers the truecolor ansi and the two quantised variants.
        suffix_matches = suffix_fmt == format_name or (
            suffix_fmt == "ansi" and format_name in ("ansi", "ansi16", "ansi256")
        )
        if suffix_fmt is not None and not suffix_matches:
            raise ToolError(f"format {format_name!r} does not match the output suffix {suffix!r}")
    if suffix_fmt is None:
        path = path.with_suffix(OUTPUT_SUFFIXES[format_name])
    if input_path is not None:
        _require_distinct_output(input_path, path)
    return path, format_name


def _prepare_output_path(
    output_path: Any,
    default_suffix: str,
    *,
    input_path: Path | None = None,
    expected_suffix: str | None = None,
) -> Path:
    """Validate output_path, enforce expected_suffix, append default_suffix when bare.

    No directory is created here: ``_ensure_parent`` runs once every parameter of the
    tool call has been validated, so a rejected call never leaves an empty folder.
    """
    path_str = _require_str(output_path, "output_path")
    path = Path(path_str).expanduser()
    if input_path is not None:
        _require_distinct_output(input_path, path)
    if path.suffix:
        if expected_suffix is not None and path.suffix.lower() != expected_suffix:
            raise ToolError(
                f"output_path must end with {expected_suffix!r} here, got {path.suffix!r}"
            )
    else:
        path = path.with_suffix(default_suffix)
    return path


# ---------------------------------------------------------------------------
# Preset resolution and overrides


def _spec_from_json_text(text: str) -> PipelineSpec:
    """Parse preset JSON text (v1, v2 or v3) into a PipelineSpec."""
    try:
        return to_pipeline_spec(preset_from_json(text, available=list_renderers()))
    except (ValueError, KeyError, TypeError) as exc:
        raise ToolError(f"invalid preset JSON: {exc}") from None


def _resolve_spec(
    look_id: Any = None,
    preset_path: Any = None,
    preset_json: Any = None,
) -> PipelineSpec:
    """Resolve the preset to render with; exactly one source must be given."""
    given = [value is not None for value in (look_id, preset_path, preset_json)]
    if sum(given) == 0:
        raise ToolError("one of look_id, preset_path or preset_json is required")
    if sum(given) > 1:
        raise ToolError("look_id, preset_path and preset_json are mutually exclusive")
    if preset_json is not None:
        if isinstance(preset_json, dict):
            try:
                text = json.dumps(preset_json)
            except (TypeError, ValueError) as exc:
                raise ToolError(f"preset_json is not JSON-serialisable: {exc}") from None
        elif isinstance(preset_json, str):
            text = preset_json
        else:
            raise ToolError("preset_json must be a JSON string or object")
        return _spec_from_json_text(text)
    if preset_path is not None:
        path_str = _require_str(preset_path, "preset_path")
        path = Path(path_str).expanduser()
        if not path.is_file():
            raise ToolError(f"preset not found: {path}")
        try:
            return load_preset(path)
        except (OSError, ValueError, KeyError) as exc:
            raise ToolError(f"cannot read preset {path}: {exc}") from None
    look = _opt_str(look_id, "look_id")
    if not look:
        raise ToolError("look_id must be a non-empty string")
    entry = _find_look(look)
    if entry is None:
        raise ToolError(f"unknown look_id {look!r}")
    try:
        return load_preset(Path(entry["path"]))
    except (OSError, ValueError, KeyError) as exc:
        raise ToolError(f"cannot read look {look!r} at {entry['path']}: {exc}") from None


def _palette_override(value: Any) -> PaletteSpec:
    """Build a PaletteSpec from a palette override: a list of colours or an object."""
    if isinstance(value, list):
        colors = value
        if not (MIN_PALETTE_SIZE <= len(colors) <= MAX_PALETTE_SIZE):
            raise ToolError(
                f"a palette list must hold {MIN_PALETTE_SIZE} to {MAX_PALETTE_SIZE} colours, "
                f"got {len(colors)}"
            )
        bad = [c for c in colors if not isinstance(c, str) or not _HEX6_RE.fullmatch(c)]
        if bad:
            raise ToolError(f"palette colours must be #rrggbb strings, got {bad!r}")
        return PaletteSpec(source="custom", colors=[str(c) for c in colors])
    if isinstance(value, dict):
        unknown = sorted(set(value) - PALETTE_OVERRIDE_KEYS)
        if unknown:
            raise ToolError(
                f"unknown palette keys {unknown}; expected a subset of "
                f"{sorted(PALETTE_OVERRIDE_KEYS)}"
            )
        spec = PaletteSpec()
        if "source" in value:
            if value["source"] not in PALETTE_SOURCES:
                raise ToolError(f"palette source must be one of {PALETTE_SOURCES}, "
                                f"got {value['source']!r}")
            spec.source = value["source"]
        if "name" in value:
            if not isinstance(value["name"], str):
                raise ToolError("palette name must be a string")
            spec.name = value["name"]
        if "colors" in value:
            colors = value["colors"]
            if not isinstance(colors, list):
                raise ToolError("palette colors must be a list")
            bad = [c for c in colors if not isinstance(c, str) or not _HEX6_RE.fullmatch(c)]
            if bad:
                raise ToolError(f"palette colours must be #rrggbb strings, got {bad!r}")
            if not (MIN_PALETTE_SIZE <= len(colors) <= MAX_PALETTE_SIZE):
                raise ToolError(
                    f"palette colors must hold {MIN_PALETTE_SIZE} to {MAX_PALETTE_SIZE} "
                    f"colours, got {len(colors)}"
                )
            spec.colors = [str(c) for c in colors]
        if "extract_k" in value:
            spec.extract_k = _int_in_bounds("extract_k", value["extract_k"], (MIN_K, MAX_K))
        if "extract_method" in value:
            if not isinstance(value["extract_method"], str):
                raise ToolError("palette extract_method must be a string")
            spec.extract_method = value["extract_method"]
        if "locked" in value:
            locked = value["locked"]
            if not isinstance(locked, list):
                raise ToolError(f"palette locked must be a list of #rrggbb strings, "
                                f"got {locked!r}")
            bad = [c for c in locked if not isinstance(c, str) or not _HEX6_RE.fullmatch(c)]
            if bad:
                raise ToolError(f"palette locked colours must be #rrggbb strings, got {bad!r}")
            if len(locked) > MAX_K:
                raise ToolError(f"palette locked must hold at most {MAX_K} colours, "
                                f"got {len(locked)}")
            spec.locked = [str(c) for c in locked]
        if "order" in value:
            order = value["order"]
            if not isinstance(order, list):
                raise ToolError(f"palette order must be a list of integers, got {order!r}")
            bad = [i for i in order if isinstance(i, bool) or not isinstance(i, int) or i < 0]
            if bad:
                raise ToolError(f"palette order must hold non-negative integers, got {bad!r}")
            if len(set(order)) != len(order):
                raise ToolError(f"palette order must not repeat an index, got {order!r}")
            spec.order = [int(i) for i in order]
        return spec
    raise ToolError("a palette override must be a list of #rrggbb colours or an object")


def _apply_overrides(spec: PipelineSpec, overrides: Any) -> PipelineSpec:
    """Return a copy of spec with the given overrides applied and validated."""
    if overrides is None:
        return spec
    if not isinstance(overrides, dict):
        raise ToolError("overrides must be a JSON object")
    unknown = sorted(set(overrides) - RENDER_OVERRIDE_KEYS)
    if unknown:
        raise ToolError(
            f"unknown override keys {unknown}; expected a subset of "
            f"{sorted(RENDER_OVERRIDE_KEYS)}"
        )
    spec = replace(spec)
    for key, value in overrides.items():
        if key == "pixel_size":
            spec.pixel_size = _int_in_bounds(
                "pixel_size", value, (MIN_PIXEL_SIZE, MAX_PIXEL_SIZE)
            )
        elif key == "seed":
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ToolError(f"seed must be an integer >= 0, got {value!r}")
            spec.seed = value
        elif key in ("brightness", "contrast", "saturation"):
            setattr(spec, key, _finite_in_bounds(key, value, TONE_BOUNDS))
        elif key == "gamma":
            number = _finite_in_bounds(key, value, (-math.inf, math.inf))
            if number <= 0.0:
                raise ToolError(f"gamma must be > 0, got {number}")
            spec.gamma = number
        elif key == "algorithm_id":
            if value is None:
                spec.algorithm_id = None
            else:
                if not isinstance(value, str):
                    raise ToolError(f"algorithm_id must be a string or null, got {value!r}")
                try:
                    get_algorithm(value)
                except KeyError as exc:
                    raise ToolError(f"unknown algorithm id: {value!r}") from exc
                spec.algorithm_id = value
        elif key == "renderer":
            if not isinstance(value, str) or value not in list_renderers():
                raise ToolError(f"unknown renderer: {value!r}")
            spec.renderer = value
        elif key == "renderer_style":
            if not isinstance(value, dict):
                raise ToolError(f"renderer_style must be an object, got {value!r}")
            RenderStyle(options=dict(value))  # validates JSON round-trip
            spec.renderer_style = dict(value)
        elif key == "palette":
            spec.palette = _palette_override(value)
        elif key == "alpha_mode":
            if not isinstance(value, str) or value not in ALPHA_MODES:
                raise ToolError(f"alpha_mode must be one of {ALPHA_MODES}, got {value!r}")
            spec.alpha_mode = value
    return spec


# ---------------------------------------------------------------------------
# Rendering helpers


def _style_wants_alpha(style: dict) -> bool:
    """Return True when a renderer style asks for a transparent or translucent background."""
    for key in ("bg", "background"):
        value = style.get(key)
        if not isinstance(value, str):
            continue
        text = value.strip().lower()
        if text == "transparent":
            return True
        digits = text.lstrip("#")
        if len(digits) == 8 and _HEX_DIGITS.issuperset(digits) and int(digits[6:8], 16) < 255:
            return True
    return False


def _render_raster(image: Image, spec: PipelineSpec) -> RGB8 | RGBA8:
    """Render image through the pipeline, keeping alpha for RGBA sources and alpha styles."""
    preserve = bool(color.is_rgba(image)) or _style_wants_alpha(spec.renderer_style)
    try:
        return pipeline.render(image, spec, preserve_alpha=preserve)
    except Exception as exc:  # noqa: BLE001 - any pipeline failure becomes a tool error
        raise ToolError(f"render failed: {exc}") from None


def _flatten_rgba8(img8: RGBA8, bg: tuple[float, float, float]) -> RGB8:
    """Alpha-composite a uint8 RGBA frame over the uniform bg colour, as uint8 RGB."""
    return color.to_rgb8(color.flatten_rgba(img8.astype(np.float32) / 255.0, bg))


def _write_raster(img8: RGB8 | RGBA8, path: Path, fmt: str) -> None:
    """Write a render as PNG, or as lossless WebP when fmt is webp."""
    try:
        pil = color.to_pil_auto(img8)
        if fmt == "webp":
            pil.save(path, format="WEBP", lossless=True)
        else:
            pil.save(path, format="PNG")
    except (OSError, ValueError) as exc:
        raise ToolError(f"cannot write {path}: {exc}") from None


def _grid_bundle(image: Image, spec: PipelineSpec) -> tuple:
    """Return (grid, palette, renderer, style): the cell grid of spec, built as the pipeline."""
    if spec.algorithm_id is None or spec.palette is None:
        raise ToolError("continuous mode has no cell grid: use format png or webp")
    renderer = get_renderer(spec.renderer)
    style = RenderStyle(options=dict(spec.renderer_style))
    work, _ = pipeline._prepare(image, spec, None)
    cell_w, cell_h = pipeline._cell_geometry(renderer, spec.pixel_size)
    padded = pipeline._pad_to_cells(work, cell_w, cell_h)
    cells = pipeline._to_cells(padded, cell_w, cell_h)
    palette = resolve_palette(spec.palette, cells)
    if spec.fit_palette and palette is not None:
        padded = pipeline._fit_to_palette(padded, palette)
        cells = pipeline._to_cells(padded, cell_w, cell_h)
    info = get_algorithm(spec.algorithm_id)
    params = resolve_params(info.params, spec.algorithm_params)
    params.update(pipeline.reserved_params(spec))
    cells_rgb, cells_alpha = color.split_alpha(cells)
    out_alpha = None
    if cells_alpha is not None:
        dither_alpha, out_alpha = pipeline._resolve_alpha(cells_alpha, spec)
        params[RESERVED_ALPHA] = dither_alpha
    subgrid = renderer.subgrid()
    subindex = None
    if subgrid != (1, 1):
        subindex = pipeline._subindex(
            padded, palette, info.fn, params, (cell_w, cell_h), subgrid, spec
        )
    grid = pipeline._make_grid(
        cells_rgb,
        pipeline._run(info.fn, params, cells_rgb, palette),
        cell_w,
        cell_h,
        palette,
        samples=pipeline._derive_samples(renderer, padded, cells_rgb, (cell_w, cell_h), subgrid),
        subindex=subindex,
        alpha=out_alpha,
    )
    return grid, palette, renderer, style


def _plotter_grid(image: Image, spec: PipelineSpec, style_options: dict) -> tuple:
    """Build the dithered CellGrid the plotter paths read, with the plotter geometry."""
    if spec.algorithm_id is None or spec.palette is None:
        raise ToolError("plotter_svg export needs a quantised preset (algorithm and palette)")
    renderer = PlotterRenderer()
    cells = pipeline.prepare_image(image, spec, renderer=renderer.name)
    palette = resolve_palette(spec.palette, cells)
    if spec.fit_palette:
        cells = pipeline._fit_to_palette(cells, palette)
    info = get_algorithm(spec.algorithm_id)
    params = resolve_params(info.params, spec.algorithm_params)
    params.update(pipeline.reserved_params(spec))
    cells_rgb, cells_alpha = color.split_alpha(cells)
    out_alpha = None
    if cells_alpha is not None:
        dither_alpha, out_alpha = pipeline._resolve_alpha(cells_alpha, spec)
        params[RESERVED_ALPHA] = dither_alpha
    indices = pipeline._run(info.fn, params, cells_rgb, palette)
    cell_w, cell_h = pipeline._cell_geometry(renderer, spec.pixel_size)
    grid = pipeline._make_grid(cells_rgb, indices, cell_w, cell_h, palette, alpha=out_alpha)
    style = RenderStyle(options=dict(style_options))
    return grid, palette, renderer, style


def _downscale(pil: PILImage.Image, max_side: int) -> Image:
    """Return pil shrunk so its longest side is at most max_side, as a float image."""
    width, height = pil.size
    scale = min(1.0, max_side / max(width, height))
    if scale < 1.0:
        new_size = (max(1, int(round(width * scale))), max(1, int(round(height * scale))))
        pil = pil.resize(new_size, PILImage.LANCZOS)
    return color.to_float_auto(pil)


def _contact_sheet(tiles: list[tuple[str, PILImage.Image]], columns: int) -> PILImage.Image:
    """Assemble labelled tiles into one clean RGB contact sheet PNG image."""
    margin, label_height = 8, 20
    tile_w = max(tile.width for _, tile in tiles)
    tile_h = max(tile.height for _, tile in tiles)
    cols = min(columns, len(tiles))
    rows = math.ceil(len(tiles) / cols)
    width = margin + cols * (tile_w + margin)
    height = margin + rows * (tile_h + label_height + margin)
    sheet = PILImage.new("RGBA", (width, height), (24, 24, 24, 255))
    draw = PILImageDraw.Draw(sheet)
    font = PILImageFont.load_default()
    for index, (name, tile) in enumerate(tiles):
        col, row = index % cols, index // cols
        x = margin + col * (tile_w + margin)
        y = margin + row * (tile_h + label_height + margin)
        if tile.mode != "RGBA":
            tile = tile.convert("RGBA")
        sheet.paste(tile, (x + (tile_w - tile.width) // 2, y + (tile_h - tile.height) // 2), tile)
        label = name if len(name) <= 48 else name[:47] + "..."
        draw.text((x + 2, y + tile_h + 4), label, fill=(240, 240, 240, 255), font=font)
    return sheet.convert("RGB")


# ---------------------------------------------------------------------------
# The nine tools


def tool_list_looks(family: str | None = None, query: str | None = None) -> dict:
    """List the looks catalogue, optionally filtered by family and a folded text query."""
    family = _opt_str(family, "family")
    query = _opt_str(query, "query")
    entries = _catalogue()
    if family and family != "all":
        entries = [entry for entry in entries if entry["family"] == family]
    if query:
        entries = [entry for entry in entries if _matches_query(entry, query)]
    return {
        "count": len(entries),
        "families": sorted({entry["family"] for entry in entries}),
        "looks": entries,
    }


def tool_list_algorithms(family: str | None = None) -> dict:
    """List every registered dithering algorithm, optionally filtered by family."""
    family = _opt_str(family, "family")
    algorithms = []
    for info in list_algorithms():
        if family and info.family != family:
            continue
        algorithms.append({
            "id": info.id,
            "label": info.name,
            "family": info.family,
            "param_ids": [param.id for param in info.params],
        })
    return {"count": len(algorithms), "algorithms": algorithms}


def tool_list_effects() -> dict:
    """List every registered image effect."""
    effects = [{
        "id": info.id,
        "label": info.name,
        "param_ids": [param.id for param in info.params],
    } for info in list_effects()]
    return {"count": len(effects), "effects": effects}


def tool_list_renderers() -> dict:
    """List every registered cell renderer with its default options."""
    renderers = [{
        "name": name,
        "options": renderer_options.defaults_for(name),
    } for name in list_renderers()]
    return {"count": len(renderers), "renderers": renderers}


def _param_dict(spec: ParamSpec) -> dict:
    """Return one ParamSpec as a plain JSON-ready dict."""
    return {
        "id": spec.id,
        "label": spec.label,
        "kind": spec.kind,
        "default": spec.default,
        "min": spec.min,
        "max": spec.max,
        "step": spec.step,
        "choices": list(spec.choices),
        "unit": spec.unit,
    }


def tool_describe_params(kind: str, id: str) -> dict:
    """Return the complete parameter list of one algorithm or effect."""
    if kind == "algorithm":
        getter = get_algorithm
    elif kind == "effect":
        getter = get_effect
    else:
        raise ToolError(f"kind must be 'algorithm' or 'effect', got {kind!r}")
    if not isinstance(id, str) or not id:
        raise ToolError(f"id must be a non-empty string, got {id!r}")
    try:
        info = getter(id)
    except KeyError as exc:
        raise ToolError(f"unknown {kind} id: {id!r}") from exc
    return {
        "kind": kind,
        "id": info.id,
        "label": info.name,
        "params": [_param_dict(param) for param in info.params],
    }


def tool_validate_preset(preset_json: Any) -> dict:
    """Parse a preset (JSON string or object) and verify algorithm, effects, renderer, palette."""
    if isinstance(preset_json, dict):
        try:
            text = json.dumps(preset_json)
        except (TypeError, ValueError) as exc:
            raise ToolError(f"preset_json is not JSON-serialisable: {exc}") from None
    elif isinstance(preset_json, str):
        text = preset_json
    else:
        raise ToolError("preset_json must be a JSON string or object")
    errors: list[str] = []
    warnings: list[str] = []
    try:
        raw = json.loads(text)
        preset = preset_from_json(text, available=list_renderers())
        spec = to_pipeline_spec(preset)
    except (ValueError, KeyError, TypeError) as exc:
        return {"ok": False, "errors": [f"cannot parse preset: {exc}"],
                "warnings": [], "summary": None}
    warnings.extend(preset.warnings)
    # The parser substitutes an unavailable renderer with a warning; validation must
    # still flag the declared one as an error, so read it from the raw document.
    declared_renderer = raw.get("renderer") if isinstance(raw, dict) else None
    if isinstance(declared_renderer, dict):
        declared_renderer = declared_renderer.get("name")
    if (isinstance(declared_renderer, str)
            and declared_renderer not in list_renderers()):
        errors.append(f"unknown renderer: {declared_renderer!r}")
    if spec.algorithm_id is None:
        warnings.append("continuous mode: algorithm_id is null, the render is not dithered")
    else:
        try:
            get_algorithm(spec.algorithm_id)
        except KeyError:
            errors.append(f"unknown algorithm id: {spec.algorithm_id!r}")
    effect_summary = []
    for stage, instances in (("pre", spec.pre_effects), ("post", spec.post_effects)):
        for instance in instances:
            try:
                get_effect(instance.effect_id)
            except KeyError:
                errors.append(f"unknown effect id in {stage} effects: {instance.effect_id!r}")
            effect_summary.append({
                "id": instance.effect_id,
                "stage": stage,
                "enabled": instance.enabled,
            })
    if str(spec.renderer) not in list_renderers():
        errors.append(f"unknown renderer: {spec.renderer!r}")
    palette = spec.palette
    palette_summary = None
    if palette is None:
        warnings.append("no palette: continuous mode")
    else:
        palette_summary = {
            "source": palette.source,
            "name": palette.name,
            "colors": len(palette.colors),
            "extract_k": palette.extract_k,
        }
        if palette.source not in PALETTE_SOURCES:
            errors.append(f"unknown palette source: {palette.source!r}")
        if palette.source == "builtin" and palette.name not in builtin_names():
            errors.append(f"unknown builtin palette: {palette.name!r}")
        if palette.source == "custom":
            if not MIN_PALETTE_SIZE <= len(palette.colors) <= MAX_PALETTE_SIZE:
                errors.append(
                    f"custom palette must hold {MIN_PALETTE_SIZE} to {MAX_PALETTE_SIZE} "
                    f"colours, got {len(palette.colors)}"
                )
            bad = [c for c in palette.colors
                   if not isinstance(c, str) or not _HEX6_RE.fullmatch(c)]
            if bad:
                errors.append(f"invalid custom colours (expected #rrggbb): {bad!r}")
        if palette.source == "extracted" and not MIN_K <= palette.extract_k <= MAX_K:
            errors.append(f"extract_k must be in [{MIN_K}, {MAX_K}], got {palette.extract_k}")
    summary = {
        "app": preset.app,
        "version": preset.version,
        "name": spec.meta.name,
        "algorithm": spec.algorithm_id,
        "renderer": spec.renderer,
        "pixel_size": spec.pixel_size,
        "seed": spec.seed,
        "color_metric": spec.color_metric,
        "palette": palette_summary,
        "effects": effect_summary,
    }
    return {"ok": not errors, "errors": errors, "warnings": warnings, "summary": summary}


def tool_render(
    input_path: str,
    output_path: str,
    look_id: str | None = None,
    preset_path: str | None = None,
    preset_json: str | None = None,
    overrides: dict | None = None,
    format: str | None = None,
    flatten: str | None = None,
) -> dict:
    """Render one image with one look or preset and write it in the requested format."""
    spec = _apply_overrides(_resolve_spec(look_id, preset_path, preset_json), overrides)
    in_path = _input_path(input_path)
    image = _load_input_image(input_path)
    out_path, fmt = _prepare_output(output_path, format, input_path=in_path)
    flat = _parse_flatten(flatten) if flatten is not None else None
    if flat is not None and fmt not in RASTER_FORMATS:
        raise ToolError("flatten only applies to the raster formats png and webp")
    if fmt in RASTER_FORMATS:
        img8 = _render_raster(image, spec)
        if flat is not None and color.is_rgba(img8):
            img8 = _flatten_rgba8(img8, flat)
        _ensure_parent(out_path)
        _write_raster(img8, out_path, fmt)
        height, width, channels = (int(v) for v in img8.shape)
    else:
        grid, palette, renderer, style = _grid_bundle(image, spec)
        try:
            if fmt == "svg":
                document, _warnings = render_svg(grid, palette, renderer, style)
                text = document
            else:
                text = render_text(grid, palette, renderer, style, fmt=fmt)
            _ensure_parent(out_path)
            out_path.write_text(text, encoding="utf-8")
        except (OSError, ValueError, KeyError) as exc:
            raise ToolError(f"cannot write {out_path}: {exc}") from None
        width, height = grid.cols * grid.cell_w, grid.rows * grid.cell_h
        channels = 4 if grid.alpha is not None else 3
    size = out_path.stat().st_size
    return {
        "output_path": str(out_path),
        "width": int(width),
        "height": int(height),
        "channels": int(channels),
        "format": fmt,
        "bytes": int(size),
    }


def tool_compare_looks(
    input_path: str,
    look_ids: list[str],
    output_path: str,
    max_tile_side: int = 320,
    columns: int = 3,
) -> dict:
    """Render 2 to 9 looks on one input and assemble a labelled contact sheet PNG."""
    if (not isinstance(look_ids, list)
            or not all(isinstance(item, str) and item for item in look_ids)):
        raise ToolError("look_ids must be a list of non-empty strings")
    if not 2 <= len(look_ids) <= 9:
        raise ToolError(f"look_ids must hold 2 to 9 looks, got {len(look_ids)}")
    max_tile_side = _int_in_bounds("max_tile_side", max_tile_side, (16, 4096))
    columns = _int_in_bounds("columns", columns, (1, 9))
    in_path = _input_path(input_path)
    source = _load_pil_image(input_path)
    out_path, _ = _prepare_output(output_path, "png", input_path=in_path)
    tiles: list[tuple[str, PILImage.Image]] = []
    for look_id in look_ids:
        entry = _find_look(look_id)
        if entry is None:
            raise ToolError(f"unknown look_id {look_id!r}")
        try:
            spec = load_preset(Path(entry["path"]))
        except (OSError, ValueError, KeyError) as exc:
            raise ToolError(f"cannot read look {look_id!r} at {entry['path']}: {exc}") from None
        tile_image = _downscale(source, max_tile_side)
        tiles.append((entry["name"], color.to_pil_auto(_render_raster(tile_image, spec))))
    sheet = _contact_sheet(tiles, columns)
    _ensure_parent(out_path)
    try:
        sheet.save(out_path, format="PNG")
    except (OSError, ValueError) as exc:
        raise ToolError(f"cannot write {out_path}: {exc}") from None
    return {
        "output_path": str(out_path),
        "width": sheet.width,
        "height": sheet.height,
        "looks": list(look_ids),
    }


def _export_riso(
    image: Image,
    spec: PipelineSpec,
    output_path: Any,
    options: dict,
    *,
    input_path: Path,
) -> dict:
    """Render and separate into Riso spot plates; return the written files and metrics."""
    unknown = sorted(set(options) - RISO_OPTION_KEYS)
    if unknown:
        raise ToolError(f"unknown riso options {unknown}; expected a subset of "
                        f"{sorted(RISO_OPTION_KEYS)}")
    for key in RISO_BOOL_KEYS:
        if key in options and not isinstance(options[key], bool):
            raise ToolError(f"riso option {key!r} must be a boolean, got {options[key]!r}")
    if "dpi" in options:
        options["dpi"] = _int_in_bounds("dpi", options["dpi"], RISO_DPI_BOUNDS)
    if "bleed_mm" in options:
        options["bleed_mm"] = _finite_in_bounds("bleed_mm", options["bleed_mm"], RISO_BLEED_BOUNDS)
    if "trapping_px" in options:
        options["trapping_px"] = _int_in_bounds(
            "trapping_px", options["trapping_px"], RISO_TRAPPING_BOUNDS
        )
    if "ink_opacity" in options:
        options["ink_opacity"] = _finite_in_bounds(
            "ink_opacity", options["ink_opacity"], RISO_INK_OPACITY_BOUNDS
        )
    if "max_inks" in options and options["max_inks"] is not None:
        options["max_inks"] = _int_in_bounds("max_inks", options["max_inks"], RISO_MAX_INKS_BOUNDS)
    if "paper_color" in options:
        paper = options["paper_color"]
        if not isinstance(paper, str) or not _HEX6_RE.fullmatch(paper):
            raise ToolError(f"paper_color must be a #rrggbb string, got {paper!r}")
        options["paper_color"] = paper
    if "mix_mode" in options:
        mode = options["mix_mode"]
        if not isinstance(mode, str) or mode not in MIX_MODES:
            raise ToolError(f"mix_mode must be one of {list(MIX_MODES)}, got {mode!r}")
        options["mix_mode"] = mode
    if "bleed_mode" in options:
        mode = options["bleed_mode"]
        if not isinstance(mode, str) or mode not in BLEED_MODES:
            raise ToolError(f"bleed_mode must be one of {list(BLEED_MODES)}, got {mode!r}")
        options["bleed_mode"] = mode
    img8 = _render_raster(image, spec)
    if color.is_rgba(img8):
        img8 = _flatten_rgba8(img8, (1.0, 1.0, 1.0))
    out_path = _prepare_output_path(
        output_path, ".pdf", input_path=input_path, expected_suffix=".pdf"
    )
    _ensure_parent(out_path)
    try:
        result = export_riso(img8, out_path, **options)
    except (ValueError, OSError) as exc:
        raise ToolError(f"riso export failed: {exc}") from None
    plates = [{
        "index": plate.index,
        "name": plate.name,
        "hex_color": plate.hex_color,
        "coverage": round(float(plate.coverage), 6),
    } for plate in result.plates]
    return {
        "kind": "riso",
        "output_path": str(result.pdf_path) if result.pdf_path is not None else str(out_path),
        "files": [str(path) for path in result.written],
        "plate_count": len(result.plates),
        "plates": plates,
        "coverage": round(sum(float(plate.coverage) for plate in result.plates), 6),
        "dpi": result.dpi,
        "paper_color": result.paper_color,
    }


def _export_plotter_svg(
    image: Image,
    spec: PipelineSpec,
    output_path: Any,
    options: dict,
    *,
    input_path: Path,
) -> dict:
    """Render the plotter paths of one preset and write the multi-layer SVG."""
    unknown = sorted(set(options) - PLOTTER_STYLE_KEYS - PLOTTER_EXPORT_KEYS)
    if unknown:
        raise ToolError(f"unknown plotter options {unknown}; expected a subset of "
                        f"{sorted(PLOTTER_STYLE_KEYS | PLOTTER_EXPORT_KEYS)}")
    # Merge the preset renderer_style with the provided options, as the dither CLI does:
    # the preset style is the base, the options override it key by key.
    style_options = dict(spec.renderer_style)
    for key, value in options.items():
        if key in PLOTTER_STYLE_KEYS:
            style_options[key] = value
    if "mode" in style_options and (
        not isinstance(style_options["mode"], str) or style_options["mode"] not in PLOTTER_MODES
    ):
        raise ToolError(f"plotter mode must be one of {list(PLOTTER_MODES)}, "
                        f"got {style_options['mode']!r}")
    for key, bounds in PLOTTER_FLOAT_BOUNDS:
        if key in style_options:
            style_options[key] = _finite_in_bounds(key, style_options[key], bounds)
    for key, bounds in PLOTTER_INT_BOUNDS:
        if key in style_options:
            style_options[key] = _int_in_bounds(key, style_options[key], bounds)
    if "tsp" in style_options and not isinstance(style_options["tsp"], bool):
        raise ToolError(f"plotter tsp must be a boolean, got {style_options['tsp']!r}")
    if "background" in style_options and not isinstance(style_options["background"], str):
        raise ToolError("plotter background must be a string")
    optimize = options.get("optimize", True)
    if not isinstance(optimize, bool):
        raise ToolError(f"optimize must be a boolean, got {optimize!r}")
    simplify_tol = _finite_in_bounds(
        "simplify_tol", options.get("simplify_tol", 0.5), (0.0, math.inf)
    )
    merge_tol = _finite_in_bounds("merge_tol", options.get("merge_tol", 1.5), (0.0, math.inf))
    unit = options.get("unit", "px")
    if not isinstance(unit, str) or unit not in VALID_UNITS:
        raise ToolError(f"unit must be one of {sorted(VALID_UNITS)}, got {unit!r}")
    vpype_optimize = options.get("vpype_optimize", False)
    if not isinstance(vpype_optimize, bool):
        raise ToolError(f"vpype_optimize must be a boolean, got {vpype_optimize!r}")
    out_path = _prepare_output_path(
        output_path, ".svg", input_path=input_path, expected_suffix=".svg"
    )
    grid, palette, renderer, style = _plotter_grid(image, spec, style_options)
    paths = renderer.paths_for(grid, palette, style)
    _ensure_parent(out_path)
    try:
        result = export_plotter_svg(
            paths,
            palette,
            float(grid.cols * grid.cell_w),
            float(grid.rows * grid.cell_h),
            out_path,
            stroke_width=float(style_options.get("line_width", 1.0)),
            background=style_options.get("background"),
            alpha=grid.alpha,
            optimize=optimize,
            simplify_tol=simplify_tol,
            merge_tol=merge_tol,
            unit=unit,
            vpype_optimize=vpype_optimize,
        )
    except (ValueError, OSError) as exc:
        raise ToolError(f"plotter svg export failed: {exc}") from None
    return {
        "kind": "plotter_svg",
        "output_path": str(result.output),
        "files": [str(result.output)],
        "path_count": result.path_count,
        "layer_count": result.layer_count,
        "point_count": result.point_count,
        "travel_distance": result.travel_distance,
        "vpype_applied": result.vpype_applied,
        "bytes": result.size,
    }


def tool_export_print(
    input_path: str,
    output_path: str,
    kind: str,
    look_id: str | None = None,
    preset_path: str | None = None,
    options: dict | None = None,
) -> dict:
    """Render one image and export it for print: riso separations or a plotter SVG."""
    if kind not in ("riso", "plotter_svg"):
        raise ToolError(f"kind must be 'riso' or 'plotter_svg', got {kind!r}")
    if options is None:
        options = {}
    if not isinstance(options, dict):
        raise ToolError("options must be a JSON object")
    spec = _resolve_spec(look_id=look_id, preset_path=preset_path)
    in_path = _input_path(input_path)
    image = _load_input_image(input_path)
    if kind == "riso":
        return _export_riso(image, spec, output_path, options, input_path=in_path)
    return _export_plotter_svg(image, spec, output_path, options, input_path=in_path)


# ---------------------------------------------------------------------------
# Tool registry and JSON Schemas


def _schema(properties: dict, required: tuple[str, ...] = ()) -> dict:
    """Return one JSON Schema object for a tool's arguments."""
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


_STR_OR_NULL = {"type": ["string", "null"]}

TOOL_DEFS: list[dict] = [
    {
        "name": "list_looks",
        "description": "List the Lattice looks catalogue (curated presets plus user looks), "
                       "optionally filtered by family and a case/accent-folded text query.",
        "inputSchema": _schema({
            "family": {**_STR_OR_NULL, "description": "Only looks of this family (arcade, "
                                                     "print, terminal, tape, broken, mine); "
                                                     "'all' or null lists everything."},
            "query": {**_STR_OR_NULL, "description": "Every token must appear in the look's "
                                                    "name, family, mode or aliases."},
        }),
        "fn": tool_list_looks,
    },
    {
        "name": "list_algorithms",
        "description": "List every registered dithering algorithm with its family and "
                       "parameter ids, optionally filtered by family.",
        "inputSchema": _schema({
            "family": {**_STR_OR_NULL, "description": "error_diffusion, ordered, halftone "
                                                     "or other."},
        }),
        "fn": tool_list_algorithms,
    },
    {
        "name": "list_effects",
        "description": "List every registered image effect with its parameter ids.",
        "inputSchema": _schema({}),
        "fn": tool_list_effects,
    },
    {
        "name": "list_renderers",
        "description": "List every registered cell renderer with its default options.",
        "inputSchema": _schema({}),
        "fn": tool_list_renderers,
    },
    {
        "name": "describe_params",
        "description": "Return the complete parameter list (id, label, kind, default, min, "
                       "max, step, choices, unit) of one algorithm or effect.",
        "inputSchema": _schema({
            "kind": {"type": "string", "enum": ["algorithm", "effect"]},
            "id": {"type": "string", "description": "The algorithm or effect id."},
        }, required=("kind", "id")),
        "fn": tool_describe_params,
    },
    {
        "name": "validate_preset",
        "description": "Parse a preset (JSON string or object) and verify its algorithm, "
                       "effects, renderer and palette; returns ok, errors, warnings, summary.",
        "inputSchema": _schema({
            "preset_json": {"type": ["string", "object"], "description": "The preset JSON."},
        }, required=("preset_json",)),
        "fn": tool_validate_preset,
    },
    {
        "name": "render",
        "description": "Render one image with a look, a preset file or inline preset JSON, "
                       "apply optional overrides, and write png, webp, svg, txt, ansi, "
                       "ansi16, ansi256 or html.",
        "inputSchema": _schema({
            "input_path": {"type": "string", "description": "PNG/JPG/WebP/TIFF/BMP input image."},
            "output_path": {"type": "string", "description": "Output file; its suffix picks "
                                                            "the format when format is null."},
            "look_id": {**_STR_OR_NULL, "description": "A catalogue look id or alias."},
            "preset_path": {**_STR_OR_NULL, "description": "Path of a preset JSON file."},
            "preset_json": {"type": ["string", "object"], "description": "Inline preset JSON."},
            "overrides": {"type": ["object", "null"], "description": "Optional overrides: "
                        "pixel_size, algorithm_id, palette, seed, brightness, contrast, gamma, "
                        "saturation, renderer, renderer_style, alpha_mode."},
            "format": {"type": ["string", "null"], "enum": [None, *sorted(OUTPUT_FORMATS)],
                       "description": "Output format; defaults to the output suffix, else png."},
            "flatten": {**_STR_OR_NULL, "description": "Optional #rrggbb colour to flatten an "
                                                      "RGBA render over (png/webp only)."},
        }, required=("input_path", "output_path")),
        "fn": tool_render,
    },
    {
        "name": "compare_looks",
        "description": "Render 2 to 9 looks on one input (shrunk to max_tile_side) and "
                       "assemble a labelled contact sheet PNG.",
        "inputSchema": _schema({
            "input_path": {"type": "string"},
            "look_ids": {"type": "array", "items": {"type": "string"},
                         "minItems": 2, "maxItems": 9},
            "output_path": {"type": "string", "description": "Contact sheet PNG path."},
            "max_tile_side": {"type": "integer", "default": 320, "minimum": 16, "maximum": 4096},
            "columns": {"type": "integer", "default": 3, "minimum": 1, "maximum": 9},
        }, required=("input_path", "look_ids", "output_path")),
        "fn": tool_compare_looks,
    },
    {
        "name": "export_print",
        "description": "Render one image with a look or preset and export it for print: "
                       "'riso' spot-colour separations (PDF, plate PNGs, overprint preview) "
                       "or 'plotter_svg' (multi-layer pen-plotter SVG).",
        "inputSchema": _schema({
            "input_path": {"type": "string"},
            "output_path": {"type": "string"},
            "kind": {"type": "string", "enum": ["riso", "plotter_svg"]},
            "look_id": _STR_OR_NULL,
            "preset_path": _STR_OR_NULL,
            "options": {"type": ["object", "null"], "description": "Export options; riso: dpi, "
                        "bleed_mm, bleed_mode, crop_marks, paper_color, trapping_px, ink_opacity, "
                        "max_inks, include_paper, pdf, png_plates, preview, invert_stencil, "
                        "mix_mode; plotter_svg: mode, density, iterations, line_width, spacing, "
                        "angle, tsp, seed, background, frequency, amplitude, threshold, levels, "
                        "smooth, optimize, simplify_tol, merge_tol, unit, vpype_optimize."},
        }, required=("input_path", "output_path", "kind")),
        "fn": tool_export_print,
    },
]

_TOOLS: dict[str, dict] = {tool["name"]: tool for tool in TOOL_DEFS}


# ---------------------------------------------------------------------------
# JSON-RPC 2.0 / MCP protocol


def call_tool(name: str, arguments: dict) -> dict:
    """Run one tool directly and return its payload dict; raise ToolError on failure."""
    tool = _TOOLS.get(name)
    if tool is None:
        raise ToolError(f"unknown tool {name!r}; expected one of {sorted(_TOOLS)}")
    if not isinstance(arguments, dict):
        raise ToolError(f"arguments of {name!r} must be a JSON object")
    fn = tool["fn"]
    try:
        inspect.signature(fn).bind(**arguments)
    except TypeError as exc:
        raise ToolError(f"invalid arguments for tool {name!r}: {exc}") from None
    try:
        return fn(**arguments)
    except ToolError:
        raise
    except Exception as exc:  # noqa: BLE001 - a tool failure is a ToolError, never a crash
        raise ToolError(f"tool {name!r} failed: {exc}") from None


def _result_response(msg_id: Any, result: dict) -> dict:
    """Return one JSON-RPC 2.0 success response."""
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error_response(msg_id: Any, code: int, message: str) -> dict:
    """Return one JSON-RPC 2.0 error response."""
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _tool_content(payload: dict, is_error: bool) -> dict:
    """Wrap a tool payload in the MCP content envelope."""
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=_json_default)
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _handle_message(msg: dict) -> dict | None:
    """Answer one decoded JSON-RPC message; None for notifications."""
    if not isinstance(msg, dict):
        return _error_response(None, INVALID_REQUEST, "invalid request: a JSON object is required")
    if msg.get("jsonrpc") != "2.0":
        return _error_response(msg.get("id"), INVALID_REQUEST,
                               "invalid request: jsonrpc must be \"2.0\"")
    method = msg.get("method")
    if not isinstance(method, str) or not method:
        return _error_response(msg.get("id"), INVALID_REQUEST,
                               "invalid request: method must be a non-empty string")
    if "id" not in msg:
        # A notification is never answered, including notifications/initialized.
        return None
    msg_id = msg["id"]
    if method == "initialize":
        return _result_response(msg_id, {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": lattice.__version__},
        })
    if method == "ping":
        return _result_response(msg_id, {})
    if method == "tools/list":
        return _result_response(msg_id, {
            "tools": [{"name": t["name"], "description": t["description"],
                       "inputSchema": t["inputSchema"]} for t in TOOL_DEFS],
        })
    if method == "tools/call":
        params = msg.get("params")
        if not isinstance(params, dict) or not isinstance(params.get("name"), str):
            return _error_response(msg_id, INVALID_PARAMS,
                                   "invalid params: tools/call needs a string params.name")
        name = params["name"]
        if name not in _TOOLS:
            return _error_response(msg_id, INVALID_PARAMS, f"invalid params: unknown tool {name!r}")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _error_response(msg_id, INVALID_PARAMS,
                                   "invalid params: params.arguments must be an object")
        try:
            payload = call_tool(name, arguments)
        except ToolError as exc:
            return _result_response(msg_id, _tool_content({"error": str(exc)}, True))
        except Exception as exc:  # noqa: BLE001 - a tool error never kills the server
            LOGGER.exception("tool %s crashed", name)
            return _result_response(msg_id,
                                    _tool_content({"error": f"internal error: {exc}"}, True))
        return _result_response(msg_id, _tool_content(payload, False))
    return _error_response(msg_id, METHOD_NOT_FOUND, f"method not found: {method!r}")


def handle_message(msg: dict) -> dict | None:
    """Answer one JSON-RPC message; return None for notifications. Never raises."""
    try:
        return _handle_message(msg)
    except Exception as exc:  # noqa: BLE001 - one bad message must not crash the server
        LOGGER.exception("unhandled error while handling a message")
        msg_id = msg.get("id") if isinstance(msg, dict) else None
        return _error_response(msg_id, INTERNAL_ERROR, f"internal error: {exc}")


def _write_message(stdout: Any, message: dict) -> None:
    """Write one JSON-RPC message as a single line and flush, never dying on encoding.

    A lone surrogate (or an ASCII/cp1252 stream) cannot carry the raw UTF-8 text, so
    the write falls back to pure-ASCII JSON escapes with ``errors='replace'``: the
    server must never crash because one response was not encodable.
    """
    text = json.dumps(message, ensure_ascii=False, default=_json_default)
    try:
        stdout.write(text + "\n")
    except UnicodeEncodeError:
        safe = json.dumps(message, ensure_ascii=True, default=_json_default)
        stdout.write(safe.encode("ascii", errors="replace").decode("ascii") + "\n")
    stdout.flush()


def run_stdio(stdin: Any, stdout: Any) -> None:
    """Drive the line protocol: read JSON-RPC objects from stdin until EOF, answer on stdout."""
    for line in stdin:
        text = line.strip()
        if not text:
            continue
        try:
            msg = json.loads(text)
        except (json.JSONDecodeError, RecursionError) as exc:
            # A hostile line (invalid JSON, absurdly deep nesting) is a parse error,
            # never a crash: the server answers -32700 and keeps reading.
            _write_message(stdout, _error_response(None, PARSE_ERROR, f"parse error: {exc}"))
            continue
        response = handle_message(msg)
        if response is not None:
            _write_message(stdout, response)


def _print_usage(stream: Any) -> None:
    """Print the usage of the mcp subcommand."""
    print("usage: lattice mcp [--help]", file=stream)
    print(file=stream)
    print("Native MCP server: JSON-RPC 2.0 over stdio, one object per line.", file=stream)
    print("stdin carries the requests, stdout carries only the JSON-RPC responses,", file=stream)
    print("and logs go to stderr.", file=stream)
    print(file=stream)
    print("tools: list_looks, list_algorithms, list_effects, list_renderers,", file=stream)
    print("       describe_params, validate_preset, render, compare_looks,", file=stream)
    print("       export_print", file=stream)


def main(argv: list[str] | None = None) -> int:
    """Run the MCP stdio server; ``--help`` prints the usage instead."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in {"-h", "--help", "help"}:
        _print_usage(sys.stdout)
        return 0
    if args:
        print(f"lattice mcp: unexpected argument {args[0]!r}", file=sys.stderr)
        _print_usage(sys.stderr)
        return 1
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(name)s: %(message)s")
    # Force UTF-8 on the protocol streams whatever the host locale is, and never die
    # on an undecodable input byte.
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    LOGGER.info("lattice mcp %s listening on stdio", lattice.__version__)
    # Keep the real stdout for the protocol, then point sys.stdout at stderr while the
    # tools run, so no third-party library can pollute the JSON-RPC stream with prints.
    protocol_stdout = sys.stdout
    sys.stdout = sys.stderr
    try:
        run_stdio(sys.stdin, protocol_stdout)
    finally:
        sys.stdout = protocol_stdout
    LOGGER.info("stdin closed, exiting")
    return 0


__all__ = [
    "PROTOCOL_VERSION",
    "TOOL_DEFS",
    "ToolError",
    "call_tool",
    "handle_message",
    "main",
    "run_stdio",
]


if __name__ == "__main__":
    raise SystemExit(main())
