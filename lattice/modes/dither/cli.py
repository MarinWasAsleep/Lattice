"""Command-line interface and batch rendering (CONTRACT §17)."""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Mapping
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
from PIL import Image as PILImage

import lattice.dither  # noqa: F401  (importing the package registers every algorithm)
import lattice.effects  # noqa: F401  (importing the package registers every effect)
from lattice import color
from lattice.cell import RenderStyle
from lattice.modes.dither import __version__
from lattice.modes.dither.core.animation import render_sequence
from lattice.modes.dither.export.print import export_print
from lattice.modes.dither.export.svg import export_svg
from lattice.modes.dither.export.video import export_gif, export_video
from lattice.pipeline import (
    RESERVED_ALPHA,
    PipelineSpec,
    _cell_geometry,
    _fit_to_palette,
    _make_grid,
    _resolve_alpha,
    _run,
    prepare_image,
    render,
    reserved_params,
    resolve_palette,
)
from lattice.plotter import DEFAULT_MODE, MODES
from lattice.presets import load_preset
from lattice.registry import get_algorithm, resolve_params
from lattice.renderers.plotter import (
    ANGLE_BOUNDS,
    DEFAULT_LINE_WIDTH,
    DENSITY_BOUNDS,
    ITERATIONS_BOUNDS,
    LINE_WIDTH_BOUNDS,
    SEED_BOUNDS,
    SPACING_BOUNDS,
    PlotterRenderer,
)
from lattice.riso import (
    BLEED_MODES,
    DEFAULT_MAX_INKS,
    MIX_MODES,
    export_riso,
    validate_riso_options,
)
from lattice.svg_plotter import VALID_UNITS, PlotterExportResult, export_plotter_svg
from lattice.types import RGB8, RGBA8

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_INPUT = 2
EXIT_RENDER = 3

DEFAULT_EXTENSIONS = "png,jpg,jpeg"
OUTPUT_SUFFIX = ".png"
GIF_SUFFIX = ".gif"
PRINT_OPTIONS = ("dpi", "bleed_mm", "crop_marks", "separations")
PLOTTER_FLOAT_OPTIONS = (
    ("--density", "density", DENSITY_BOUNDS),
    ("--spacing", "spacing", SPACING_BOUNDS),
    ("--angle", "angle", ANGLE_BOUNDS),
    ("--line-width", "line_width", LINE_WIDTH_BOUNDS),
)
PLOTTER_INT_OPTIONS = (
    ("--iterations", "iterations", ITERATIONS_BOUNDS),
    ("--seed", "seed", SEED_BOUNDS),
)
_HEX_DIGITS = frozenset("0123456789abcdef")


class InputError(Exception):
    """A missing or unreadable input: preset, image or directory."""


class RenderError(Exception):
    """A failure inside the render pipeline."""


class _Parser(argparse.ArgumentParser):
    """Argument parser that reports usage errors with exit code 1, not argparse's 2."""

    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(EXIT_USAGE, f"{self.prog}: error: {message}\n")


def _load_spec(path: str | Path) -> PipelineSpec:
    """Load a preset, raising InputError when it is missing or malformed."""
    target = Path(path)
    if not target.is_file():
        raise InputError(f"preset not found: {target}")
    try:
        return load_preset(target)
    except (OSError, ValueError, KeyError) as exc:
        raise InputError(f"cannot read preset {target}: {exc}") from None


def _load_image(path: str | Path) -> color.Image:
    """Load an image as float32 RGB, or RGBA when it carries transparency.

    A PNG/WebP/TIFF with a real alpha channel keeps it as (H, W, 4); an opaque image
    stays (H, W, 3). Raises InputError when the file is missing or unreadable.
    """
    target = Path(path)
    if not target.is_file():
        raise InputError(f"input not found: {target}")
    try:
        with PILImage.open(target) as handle:
            return color.to_float_auto(handle)
    except (OSError, ValueError) as exc:
        raise InputError(f"cannot read image {target}: {exc}") from None


def _style_wants_alpha(style: Mapping) -> bool:
    """Return True when a renderer style asks for a transparent or translucent background.

    A ``bg``/``background`` equal to ``transparent`` or to a ``#rrggbbaa`` whose alpha
    byte is below 255 means the render must keep its alpha channel.
    """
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


def _flatten_arg(value: str) -> tuple[float, float, float]:
    """Parse a --flatten #RRGGBB colour into an RGB tuple of floats in [0, 1]."""
    digits = value.strip().lstrip("#").lower()
    if len(digits) != 6 or not _HEX_DIGITS.issuperset(digits):
        raise argparse.ArgumentTypeError(f"--flatten must be #RRGGBB, got {value!r}")
    return (
        int(digits[0:2], 16) / 255.0,
        int(digits[2:4], 16) / 255.0,
        int(digits[4:6], 16) / 255.0,
    )


def _flatten_rgba8(img8: RGBA8, bg: tuple[float, float, float]) -> RGB8:
    """Alpha-composite a uint8 RGBA frame over the uniform bg colour, as uint8 RGB."""
    return color.to_rgb8(color.flatten_rgba(img8.astype(np.float32) / 255.0, bg))


def _as_rgb8(img8: RGB8 | RGBA8) -> RGB8:
    """Flatten an RGBA render over white, the historical look of the non-raster exports."""
    if color.is_rgba(img8):
        return _flatten_rgba8(img8, (1.0, 1.0, 1.0))
    return img8


def _save_image(img8: RGB8 | RGBA8, target: Path) -> None:
    """Write a render as PNG, or as lossless WebP when the target ends in .webp."""
    target.parent.mkdir(parents=True, exist_ok=True)
    pil = color.to_pil_auto(img8)
    if target.suffix.lower() == ".webp":
        pil.save(target, format="WEBP", lossless=True)
    else:
        pil.save(target, format="PNG")


def _render_rgb8(
    spec: PipelineSpec, source: Path, max_side: int | None = None
) -> RGB8 | RGBA8:
    """Render one image through the pipeline, raising RenderError on failure.

    The alpha channel survives when the source is RGBA or when the preset's renderer
    style asks for a transparent/translucent background (preserve_alpha=True); an
    opaque source with an opaque background stays a strict (H, W, 3) RGB8.
    """
    image = _load_image(source)
    preserve = bool(color.is_rgba(image)) or _style_wants_alpha(spec.renderer_style)
    try:
        return render(image, spec, max_side=max_side, preserve_alpha=preserve)
    except Exception as exc:  # noqa: BLE001 - any pipeline failure is a render error
        raise RenderError(f"render failed for {source}: {exc}") from None


def _render_file(
    spec: PipelineSpec,
    source: Path,
    target: Path,
    max_side: int | None = None,
    flatten: tuple[float, float, float] | None = None,
) -> None:
    """Render one image through the pipeline and write it as PNG (or WebP)."""
    img8 = _render_rgb8(spec, source, max_side)
    if flatten is not None and color.is_rgba(img8):
        img8 = _flatten_rgba8(img8, flatten)
    try:
        _save_image(img8, target)
    except OSError as exc:
        raise RenderError(f"cannot write {target}: {exc}") from None


def _render_job(
    payload: tuple[PipelineSpec, str, str, int | None, tuple[float, float, float] | None],
) -> tuple[str, str | None]:
    """Render one batch item in a worker process, returning (output, error or None)."""
    spec, source, target, max_side, flatten = payload
    try:
        _render_file(spec, Path(source), Path(target), max_side, flatten)
    except (InputError, RenderError) as exc:
        return target, str(exc)
    return target, None


def _emit(args: argparse.Namespace, ok: bool, files: list[str], errors: list[str]) -> None:
    """Print the machine-readable summary when --json is set."""
    if getattr(args, "json", False):
        print(json.dumps({"ok": ok, "files": files, "errors": errors}))


def _note(message: str) -> None:
    """Print one human-readable progress line on stderr."""
    print(message, file=sys.stderr)


def _describe(spec: PipelineSpec, path: Path) -> dict:
    """Return a JSON-serialisable description of a preset, without rendering it."""
    return {
        "preset": str(path),
        "algorithm": spec.algorithm_id,
        "algorithm_params": dict(spec.algorithm_params),
        "palette": {
            "source": spec.palette.source,
            "name": spec.palette.name,
            "colors": list(spec.palette.colors),
            "extract_k": spec.palette.extract_k,
            "extract_method": spec.palette.extract_method,
            "locked": list(spec.palette.locked),
            "order": list(spec.palette.order),
        },
        "pre_effects": [
            {"id": e.effect_id, "enabled": e.enabled, "params": dict(e.params)}
            for e in spec.pre_effects
        ],
        "post_effects": [
            {"id": e.effect_id, "enabled": e.enabled, "params": dict(e.params)}
            for e in spec.post_effects
        ],
        "color_metric": spec.color_metric,
        "pixel_size": spec.pixel_size,
        "seed": spec.seed,
    }


def _format_description(description: dict) -> str:
    """Render a preset description as aligned text."""
    palette = description["palette"]
    if palette["source"] == "builtin":
        palette_text = f"builtin/{palette['name']}"
    elif palette["source"] == "custom":
        palette_text = f"custom ({len(palette['colors'])} colours)"
    else:
        palette_text = f"extracted ({palette['extract_method']}, k={palette['extract_k']})"
    lines = [
        f"preset:     {description['preset']}",
        f"algorithm:  {description['algorithm']}",
        f"palette:    {palette_text}",
        f"metric:     {description['color_metric']}",
        f"pixel size: {description['pixel_size']}",
    ]
    for label, key in (("pre", "pre_effects"), ("post", "post_effects")):
        chain = description[key]
        if not chain:
            lines.append(f"{label} effects: none")
            continue
        rendered = ", ".join(
            f"{entry['id']}{'' if entry['enabled'] else ' (off)'}" for entry in chain
        )
        lines.append(f"{label} effects: {rendered}")
    return "\n".join(lines)


def _cmd_render(args: argparse.Namespace) -> int:
    """Render one image with one preset."""
    try:
        spec = _load_spec(args.preset)
        _render_file(spec, Path(args.input), Path(args.output), args.max_side, args.flatten)
    except InputError as exc:
        _note(str(exc))
        _emit(args, False, [], [str(exc)])
        return EXIT_INPUT
    except RenderError as exc:
        _note(str(exc))
        _emit(args, False, [], [str(exc)])
        return EXIT_RENDER
    _note(f"wrote {args.output}")
    _emit(args, True, [str(args.output)], [])
    return EXIT_OK


def _extensions(text: str) -> set[str]:
    """Return the lower-case extensions listed in a comma-separated string."""
    return {part.strip().lower().lstrip(".") for part in text.split(",") if part}


def _batch_inputs(source: Path, extensions: set[str]) -> list[Path]:
    """Return the input files of a directory, sorted, filtered by extension."""
    if not source.is_dir():
        raise InputError(f"input directory not found: {source}")
    return sorted(
        path
        for path in source.iterdir()
        if path.is_file() and path.suffix.lower().lstrip(".") in extensions
    )


def _cmd_batch(args: argparse.Namespace) -> int:
    """Render every image of a directory with one preset."""
    try:
        spec = _load_spec(args.preset)
        extensions = _extensions(args.ext)
        inputs = _batch_inputs(Path(args.input_dir), extensions)
    except InputError as exc:
        _note(str(exc))
        _emit(args, False, [], [str(exc)])
        return EXIT_INPUT
    target_dir = Path(args.output_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    payloads: list[
        tuple[PipelineSpec, str, str, int | None, tuple[float, float, float] | None]
    ] = []
    files: list[str] = []
    errors: list[str] = []
    for source in inputs:
        target = target_dir / (source.stem + OUTPUT_SUFFIX)
        if not args.force and target.exists() and target.stat().st_mtime >= source.stat().st_mtime:
            _note(f"skip {source.name} (up to date)")
            files.append(str(target))
            continue
        payloads.append((spec, str(source), str(target), args.max_side, args.flatten))
    if args.jobs > 1 and len(payloads) > 1:
        with ProcessPoolExecutor(max_workers=args.jobs) as pool:
            results = list(pool.map(_render_job, payloads))
    else:
        results = [_render_job(payload) for payload in payloads]
    for target, error in results:
        if error is None:
            _note(f"wrote {target}")
            files.append(target)
        else:
            _note(error)
            errors.append(error)
    _emit(args, not errors, files, errors)
    if any("input not found" in error or "cannot read image" in error for error in errors):
        return EXIT_INPUT
    return EXIT_RENDER if errors else EXIT_OK


def _cmd_info(args: argparse.Namespace) -> int:
    """Print what a preset renders with, without rendering it."""
    try:
        spec = _load_spec(args.preset)
    except InputError as exc:
        _note(str(exc))
        _emit(args, False, [], [str(exc)])
        return EXIT_INPUT
    description = _describe(spec, Path(args.preset))
    if args.json:
        print(json.dumps(description, indent=2))
    else:
        print(_format_description(description))
    return EXIT_OK


def _load_frames(source: Path) -> list[color.Image]:
    """Load a directory of frames in sorted order, or a single image as one frame."""
    if not source.is_dir():
        return [_load_image(source)]
    paths = _batch_inputs(source, _extensions(DEFAULT_EXTENSIONS))
    if not paths:
        raise InputError(f"no frames in {source}")
    return [_load_image(path) for path in paths]


def _render_frames(spec: PipelineSpec, source: Path) -> list[RGB8 | RGBA8]:
    """Render a frame sequence through the pipeline, raising RenderError on failure."""
    frames = _load_frames(source)
    try:
        return render_sequence(frames, spec)
    except Exception as exc:  # noqa: BLE001 - any pipeline failure is a render error
        raise RenderError(f"render failed for {source}: {exc}") from None


def _run_export(args: argparse.Namespace) -> list[Path]:
    """Render the input and write it in the format the subcommand names."""
    spec = _load_spec(args.preset)
    target = Path(args.output)
    target.parent.mkdir(parents=True, exist_ok=True)
    if args.command == "export-anim":
        frames = _render_frames(spec, Path(args.input))
        if target.suffix.lower() == GIF_SUFFIX:
            if any(color.is_rgba(frame) for frame in frames):
                # animation.export_gif keeps RGBA alpha as a transparency index; the
                # video module's writer is RGB-only, so the RGB path stays on it.
                from lattice import animation

                animation.export_gif(frames, target, fps=args.fps, loop=args.loop)
            else:
                export_gif(frames, target, fps=args.fps, loop=args.loop)
        else:
            # The video writer takes RGB frames only: flatten over white for it.
            rgb_frames = [_as_rgb8(frame) for frame in frames]
            if not export_video(rgb_frames, target, fps=args.fps):
                raise RenderError(f"no ffmpeg available to write {target}")
        return [target]
    img8 = _render_rgb8(spec, Path(args.input), args.max_side)
    if args.command == "export-svg":
        # The SVG writer is RGB-only: flatten over white, the pre-RGBA behaviour.
        export_svg(_as_rgb8(img8), target, cell=args.cell, background=args.background)
        return [target]
    # export-print keeps an RGBA render's alpha channel (export_print supports RGBA).
    return export_print(img8, target, **{name: getattr(args, name) for name in PRINT_OPTIONS})


def _cmd_export(args: argparse.Namespace) -> int:
    """Run one export subcommand, mapping every failure to a §17 exit code."""
    try:
        files = _run_export(args)
    except (InputError, RenderError, OSError, ValueError) as exc:
        message = f"cannot write {args.output}: {exc}" if isinstance(exc, OSError) else str(exc)
        _note(message)
        _emit(args, False, [], [message])
        if isinstance(exc, InputError):
            return EXIT_INPUT
        return EXIT_USAGE if isinstance(exc, ValueError) else EXIT_RENDER
    for path in files:
        _note(f"wrote {path}")
    _emit(args, True, [str(path) for path in files], [])
    return EXIT_OK


def _cmd_export_riso(args: argparse.Namespace) -> int:
    """Run export-riso, writing spot plates, multipage PDF and overprint preview."""
    try:
        validate_riso_options(
            dpi=args.dpi,
            bleed_mm=args.bleed_mm,
            bleed_mode=args.bleed_mode,
            paper_color=args.paper_color,
            trapping_px=args.trapping_px,
            ink_opacity=args.ink_opacity,
            max_inks=args.max_inks,
            pdf=not args.no_pdf,
            png_plates=not args.no_plates,
            preview=not args.no_preview,
            mix_mode=args.mix_mode,
        )
        spec = _load_spec(args.preset)
        rgb8 = _as_rgb8(_render_rgb8(spec, Path(args.input), args.max_side))
        result = export_riso(
            rgb8,
            Path(args.output),
            dpi=args.dpi,
            bleed_mm=args.bleed_mm,
            bleed_mode=args.bleed_mode,
            crop_marks=args.crop_marks,
            paper_color=args.paper_color,
            trapping_px=args.trapping_px,
            ink_opacity=args.ink_opacity,
            max_inks=args.max_inks,
            include_paper=args.include_paper,
            pdf=not args.no_pdf,
            png_plates=not args.no_plates,
            preview=not args.no_preview,
            mix_mode=args.mix_mode,
        )
    except (InputError, RenderError, OSError, ValueError) as exc:
        message = f"cannot write {args.output}: {exc}" if isinstance(exc, OSError) else str(exc)
        _note(message)
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "files": [], "inks": [], "errors": [message]}))
        if isinstance(exc, InputError):
            return EXIT_INPUT
        return EXIT_USAGE if isinstance(exc, ValueError) else EXIT_RENDER
    for path in result.written:
        _note(f"wrote {path}")
    if not result.plates:
        _note("no ink plates (image matches paper colour)")
    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "ok": True,
                    "files": [str(path) for path in result.written],
                    "pdf": str(result.pdf_path) if result.pdf_path is not None else None,
                    "plates": [str(path) for path in result.plate_paths],
                    "preview": str(result.preview_path)
                    if result.preview_path is not None
                    else None,
                    "paper_color": result.paper_color,
                    "dpi": result.dpi,
                    "inks": [
                        {
                            "index": plate.index,
                            "name": plate.name,
                            "hex": plate.hex_color,
                            "rgb": list(plate.rgb),
                            "coverage": round(plate.coverage, 6),
                        }
                        for plate in result.plates
                    ],
                    "errors": [],
                }
            )
        )
    return EXIT_OK


def _finite_in_bounds(name: str, value: object, bounds: tuple[float, float]) -> float:
    """Return value as a finite float inside bounds, or raise ValueError naming it."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite, got {value!r}")
    low, high = bounds
    if not low <= number <= high:
        raise ValueError(f"{name} must be in [{low}, {high}], got {value!r}")
    return number


def _non_negative_finite(name: str, value: object) -> float:
    """Return value as a finite non-negative float, or raise ValueError naming it."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number) or number < 0.0:
        raise ValueError(f"{name} must be finite and >= 0, got {value!r}")
    return number


def _integer_in_bounds(name: str, value: object, bounds: tuple[int, int]) -> int:
    """Return value as an int inside bounds, or raise ValueError naming it."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer, got {value!r}")
    low, high = bounds
    if not low <= value <= high:
        raise ValueError(f"{name} must be in [{low}, {high}], got {value!r}")
    return value


def _plotter_background(value: str) -> str:
    """Validate a #RRGGBB, #RRGGBBAA or 'transparent' background and normalise it.

    ``transparent`` comes back lowercase; a hex colour is uppercased, its optional alpha
    preserved, so the SVG exporter can emit the right fill and fill-opacity.
    """
    text = value.strip().lower()
    if text == "transparent":
        return text
    digits = text.lstrip("#")
    if len(digits) not in (6, 8) or not _HEX_DIGITS.issuperset(digits):
        raise ValueError(f"--background must be #RRGGBB, #RRGGBBAA or 'transparent', "
                         f"got {value!r}")
    return f"#{digits.upper()}"


def _validate_plotter_args(args: argparse.Namespace) -> str | None:
    """Validate every option that does not depend on the preset, before any rendering."""
    if args.unit not in VALID_UNITS:
        raise ValueError(f"--unit must be one of {sorted(VALID_UNITS)}, got {args.unit!r}")
    background = None if args.background is None else _plotter_background(args.background)
    _non_negative_finite("--simplify-tol", args.simplify_tol)
    _non_negative_finite("--merge-tol", args.merge_tol)
    if args.max_side is not None and args.max_side < 1:
        raise ValueError(f"--max-side must be >= 1, got {args.max_side}")
    if args.mode is not None and args.mode not in MODES:
        raise ValueError(f"--mode must be one of {MODES}, got {args.mode!r}")
    for flag, key, bounds in PLOTTER_FLOAT_OPTIONS:
        value = getattr(args, key)
        if value is not None:
            _finite_in_bounds(flag, value, bounds)
    for flag, key, bounds in PLOTTER_INT_OPTIONS:
        value = getattr(args, key)
        if value is not None:
            _integer_in_bounds(flag, value, bounds)
    return background


def _plotter_style(
    spec: PipelineSpec, args: argparse.Namespace, background: str | None
) -> RenderStyle:
    """Merge the preset renderer_style with the CLI overrides into a validated style."""
    options = dict(spec.renderer_style)
    mode = options.get("mode", DEFAULT_MODE) if args.mode is None else args.mode
    if mode not in MODES:
        raise ValueError(f"plotter mode must be one of {MODES}, got {mode!r}")
    options["mode"] = mode
    line_width = options.get("line_width", DEFAULT_LINE_WIDTH)
    if args.line_width is not None:
        line_width = args.line_width
    options["line_width"] = _finite_in_bounds("line_width", line_width, LINE_WIDTH_BOUNDS)
    for name, key, bounds in PLOTTER_FLOAT_OPTIONS:
        value = getattr(args, key)
        if value is not None:
            options[key] = _finite_in_bounds(name, value, bounds)
    for name, key, bounds in PLOTTER_INT_OPTIONS:
        value = getattr(args, key)
        if value is not None:
            options[key] = _integer_in_bounds(name, value, bounds)
    for key, bounds in (("density", DENSITY_BOUNDS), ("spacing", SPACING_BOUNDS),
                        ("angle", ANGLE_BOUNDS)):
        if key in options:
            options[key] = _finite_in_bounds(key, options[key], bounds)
    if "iterations" in options:
        options["iterations"] = _integer_in_bounds(
            "iterations", options["iterations"], ITERATIONS_BOUNDS
        )
    if "seed" in options:
        options["seed"] = _integer_in_bounds("seed", options["seed"], SEED_BOUNDS)
    if "tsp" in options and not isinstance(options["tsp"], bool):
        raise ValueError(f"plotter tsp must be a boolean, got {options['tsp']!r}")
    if "background" in options:
        options["background"] = _plotter_background(str(options["background"]))
    if args.tsp:
        options["tsp"] = True
    if background is not None:
        options["background"] = background
    return RenderStyle(options=options)


def _plotter_grid(image: color.Image, spec: PipelineSpec, max_side: int | None):
    """Build the dithered CellGrid and the palette the plotter paths read.

    An RGBA source keeps its alpha: the cells are split, the alpha plane is resolved
    under the spec's alpha_mode like the pipeline does, and the resulting coverage rides
    on ``grid.alpha`` so export_plotter_svg hides the paths of transparent cells.
    """
    if spec.algorithm_id is None or spec.palette is None:
        raise ValueError("export-plotter needs a quantised preset with an algorithm and palette")
    renderer = PlotterRenderer()
    cells = prepare_image(image, spec, max_side=max_side, renderer=renderer.name)
    palette = resolve_palette(spec.palette, cells)
    if spec.fit_palette:
        # The plotter reads cell luminance only, so fitting at cell resolution matches step 6.
        cells = _fit_to_palette(cells, palette)
    info = get_algorithm(spec.algorithm_id)
    params = resolve_params(info.params, spec.algorithm_params)
    params.update(reserved_params(spec))
    cells_rgb, cells_alpha = color.split_alpha(cells)
    out_alpha = None
    if cells_alpha is not None:
        dither_alpha, out_alpha = _resolve_alpha(cells_alpha, spec)
        params[RESERVED_ALPHA] = dither_alpha
    indices = _run(info.fn, params, cells_rgb, palette)
    cell_w, cell_h = _cell_geometry(renderer, spec.pixel_size)
    return _make_grid(cells_rgb, indices, cell_w, cell_h, palette, alpha=out_alpha), palette


def _emit_plotter(
    args: argparse.Namespace,
    ok: bool,
    files: list[str],
    result: PlotterExportResult | None,
    errors: list[str],
) -> None:
    """Print the plotter JSON summary when --json is set, including failure payloads."""
    if not getattr(args, "json", False):
        return
    print(
        json.dumps(
            {
                "ok": ok,
                "files": files,
                "path_count": 0 if result is None else result.path_count,
                "layer_count": 0 if result is None else result.layer_count,
                "point_count": 0 if result is None else result.point_count,
                "travel_distance": 0.0 if result is None else result.travel_distance,
                "vpype_applied": False if result is None else result.vpype_applied,
                "size": 0 if result is None else result.size,
                "errors": errors,
            }
        )
    )


def _cmd_export_plotter(args: argparse.Namespace) -> int:
    """Export plotter paths as a multi-layer open-path SVG, never importing Qt."""
    try:
        background = _validate_plotter_args(args)
        spec = _load_spec(args.preset)
        style = _plotter_style(spec, args, background)
    except InputError as exc:
        _note(str(exc))
        _emit_plotter(args, False, [], None, [str(exc)])
        return EXIT_INPUT
    except ValueError as exc:
        _note(str(exc))
        _emit_plotter(args, False, [], None, [str(exc)])
        return EXIT_USAGE
    try:
        image = _load_image(args.input)
        grid, palette = _plotter_grid(image, spec, args.max_side)
        paths = PlotterRenderer().paths_for(grid, palette, style)
        result = export_plotter_svg(
            paths,
            palette,
            float(grid.cols * grid.cell_w),
            float(grid.rows * grid.cell_h),
            Path(args.output),
            stroke_width=float(style.options["line_width"]),
            background=background,
            alpha=grid.alpha,
            optimize=not args.no_optimize,
            simplify_tol=args.simplify_tol,
            merge_tol=args.merge_tol,
            unit=args.unit,
            vpype_optimize=args.vpype,
        )
    except InputError as exc:
        _note(str(exc))
        _emit_plotter(args, False, [], None, [str(exc)])
        return EXIT_INPUT
    except (OSError, RenderError) as exc:
        message = f"cannot write {args.output}: {exc}" if isinstance(exc, OSError) else str(exc)
        _note(message)
        _emit_plotter(args, False, [], None, [message])
        return EXIT_RENDER
    except ValueError as exc:
        _note(str(exc))
        _emit_plotter(args, False, [], None, [str(exc)])
        return EXIT_USAGE
    _note(f"wrote {result.output}")
    _emit_plotter(args, True, [str(result.output)], result, [])
    return EXIT_OK


def _cmd_video(args: argparse.Namespace) -> int:
    """Process a video frame by frame through ffmpeg with one preset."""
    from lattice.video import VideoError, VideoInputError, process_video

    if args.fps is not None and (not math.isfinite(args.fps) or args.fps <= 0):
        msg = f"--fps must be finite and > 0, got {args.fps}"
        _note(msg)
        _emit(args, False, [], [msg])
        return EXIT_USAGE
    if args.max_frames is not None and args.max_frames < 1:
        msg = f"--max-frames must be >= 1, got {args.max_frames}"
        _note(msg)
        _emit(args, False, [], [msg])
        return EXIT_USAGE
    if args.reseed < 0:
        msg = f"--reseed must be >= 0, got {args.reseed}"
        _note(msg)
        _emit(args, False, [], [msg])
        return EXIT_USAGE

    try:
        spec = _load_spec(args.preset)
        result = process_video(
            Path(args.input),
            Path(args.output),
            spec,
            fps=args.fps,
            max_frames=args.max_frames,
            reseed=args.reseed,
            stable=not args.unstable,
            copy_audio=not args.no_audio,
        )
    except (InputError, VideoInputError) as exc:
        _note(str(exc))
        _emit(args, False, [], [str(exc)])
        return EXIT_INPUT
    except (VideoError, RenderError, OSError, ValueError, KeyError) as exc:
        _note(str(exc))
        _emit(args, False, [], [str(exc)])
        return EXIT_RENDER
    _note(
        f"wrote {result.output} ({result.frames} frames, "
        f"{result.width}x{result.height} @ {result.fps:g} fps, {result.size} bytes)"
    )
    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "ok": True,
                    "file": str(result.output),
                    "files": [str(result.output)],
                    "frames": result.frames,
                    "width": result.width,
                    "height": result.height,
                    "fps": result.fps,
                    "audio": result.audio_copied,
                    "stable_palette": result.stable_palette,
                    "bytes": result.size,
                    "errors": [],
                }
            )
        )
    return EXIT_OK


def _add_export_common(parser: argparse.ArgumentParser) -> None:
    """Add the options shared by the three export subcommands."""
    parser.add_argument("--preset", required=True, help="preset JSON file")
    parser.add_argument("--in", dest="input", required=True, help="input image or frame directory")
    parser.add_argument("--out", dest="output", required=True, help="output file")
    parser.add_argument("--max-side", type=int, default=None, help="downscale proxy size")
    parser.add_argument("--json", action="store_true", help="print a JSON summary")
    parser.set_defaults(handler=_cmd_export)


def _build_parser() -> argparse.ArgumentParser:
    """Return the argument parser with the six subcommands of §17 and §19 to §21."""
    parser = _Parser(prog="lattice-dither", description="Lattice Dither command line.")
    # Read from the package, never written twice: a CLI that reports a number the rest of the
    # project disagrees with is the exact failure --version exists to rule out.
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)

    render_parser = subparsers.add_parser("render", help="render one image with one preset")
    render_parser.add_argument("--preset", required=True, help="preset JSON file")
    render_parser.add_argument("--in", dest="input", required=True, help="input image")
    render_parser.add_argument("--out", dest="output", required=True, help="output PNG")
    render_parser.add_argument("--max-side", type=int, default=None, help="downscale proxy size")
    render_parser.add_argument(
        "--flatten", type=_flatten_arg, default=None, metavar="#RRGGBB",
        help="flatten an RGBA render over this colour before saving",
    )
    render_parser.add_argument("--json", action="store_true", help="print a JSON summary")
    render_parser.set_defaults(handler=_cmd_render)

    batch_parser = subparsers.add_parser("batch", help="render a directory with one preset")
    batch_parser.add_argument("--preset", required=True, help="preset JSON file")
    batch_parser.add_argument("--in-dir", dest="input_dir", required=True, help="input directory")
    batch_parser.add_argument(
        "--out-dir", dest="output_dir", required=True, help="output directory"
    )
    batch_parser.add_argument("--jobs", type=int, default=1, help="worker processes")
    batch_parser.add_argument("--ext", default=DEFAULT_EXTENSIONS, help="input extensions")
    batch_parser.add_argument("--force", action="store_true", help="rewrite up-to-date outputs")
    batch_parser.add_argument("--max-side", type=int, default=None, help="downscale proxy size")
    batch_parser.add_argument(
        "--flatten", type=_flatten_arg, default=None, metavar="#RRGGBB",
        help="flatten an RGBA render over this colour before saving",
    )
    batch_parser.add_argument("--json", action="store_true", help="print a JSON summary")
    batch_parser.set_defaults(handler=_cmd_batch)

    info_parser = subparsers.add_parser("info", help="describe a preset without rendering")
    info_parser.add_argument("--preset", required=True, help="preset JSON file")
    info_parser.add_argument("--json", action="store_true", help="print a JSON description")
    info_parser.set_defaults(handler=_cmd_info)

    svg_parser = subparsers.add_parser("export-svg", help="export one render as SVG")
    _add_export_common(svg_parser)
    svg_parser.add_argument("--cell", type=int, default=1, help="SVG cell size")
    svg_parser.add_argument(
        "--background", default=None, help="background colour, #RRGGBB",
    )

    print_parser = subparsers.add_parser("export-print", help="export one render for print")
    _add_export_common(print_parser)
    print_parser.add_argument("--dpi", type=int, default=300, help="print resolution")
    print_parser.add_argument("--bleed-mm", dest="bleed_mm", type=float, default=0.0, help="bleed")
    print_parser.add_argument("--crop-marks", dest="crop_marks", action="store_true", help="marks")
    print_parser.add_argument("--separations", action="store_true", help="write CMYK plates")

    riso_parser = subparsers.add_parser(
        "export-riso", help="export one render as Risograph spot-colour plates"
    )
    _add_export_common(riso_parser)
    riso_parser.add_argument("--dpi", type=int, default=300, help="print resolution")
    riso_parser.add_argument(
        "--bleed",
        "--bleed-mm",
        dest="bleed_mm",
        type=float,
        default=0.0,
        help="bleed in millimetres",
    )
    riso_parser.add_argument(
        "--crop-marks", dest="crop_marks", action="store_true", help="add crop marks"
    )
    riso_parser.add_argument(
        "--paper", dest="paper_color", default="#FFFFFF", help="paper colour, #RRGGBB"
    )
    riso_parser.add_argument(
        "--trapping",
        dest="trapping_px",
        type=int,
        default=0,
        help="morphological trapping radius in pixels",
    )
    riso_parser.add_argument(
        "--opacity",
        dest="ink_opacity",
        type=float,
        default=0.85,
        help="overprint ink opacity in [0, 1]",
    )
    riso_parser.add_argument(
        "--max-inks",
        dest="max_inks",
        type=int,
        default=DEFAULT_MAX_INKS,
        help=f"maximum number of spot inks (1..16, default {DEFAULT_MAX_INKS})",
    )
    riso_parser.add_argument(
        "--include-paper",
        dest="include_paper",
        action="store_true",
        help="keep paper and white colours as ink plates",
    )
    riso_parser.add_argument(
        "--no-pdf", dest="no_pdf", action="store_true", help="skip multipage PDF export"
    )
    riso_parser.add_argument(
        "--no-plates", dest="no_plates", action="store_true", help="skip individual PNG plates"
    )
    riso_parser.add_argument(
        "--no-preview", dest="no_preview", action="store_true", help="skip overprint preview PNG"
    )
    riso_parser.add_argument(
        "--bleed-mode",
        dest="bleed_mode",
        choices=BLEED_MODES,
        default="edge",
        help="how bleed extends the canvas edge (edge or mirror)",
    )
    riso_parser.add_argument(
        "--mix-mode",
        dest="mix_mode",
        choices=MIX_MODES,
        default="multiply",
        help="how the overprint preview mixes stacked inks",
    )
    riso_parser.set_defaults(handler=_cmd_export_riso)

    plotter_parser = subparsers.add_parser(
        "export-plotter", help="export one render as a multi-layer plotter SVG"
    )
    _add_export_common(plotter_parser)
    plotter_parser.add_argument(
        "--mode", default=None, help="stipple, flow_field or hatching"
    )
    plotter_parser.add_argument("--density", type=float, default=None, help="ink density")
    plotter_parser.add_argument(
        "--iterations", type=int, default=None, help="stipple relaxation passes"
    )
    plotter_parser.add_argument("--spacing", type=float, default=None, help="line spacing")
    plotter_parser.add_argument("--angle", type=float, default=None, help="base angle in degrees")
    plotter_parser.add_argument(
        "--line-width", dest="line_width", type=float, default=None, help="stroke width"
    )
    plotter_parser.add_argument(
        "--tsp", action="store_true", help="connect stipples into one path per colour"
    )
    plotter_parser.add_argument("--seed", type=int, default=None, help="random seed")
    plotter_parser.add_argument(
        "--background", default=None,
        help="background colour, #RRGGBB, #RRGGBBAA or transparent",
    )
    plotter_parser.add_argument(
        "--unit", default="px", help="SVG unit: px, mm, cm, in or pt"
    )
    plotter_parser.add_argument(
        "--no-optimize",
        dest="no_optimize",
        action="store_true",
        help="keep the generated path order",
    )
    plotter_parser.add_argument(
        "--simplify-tol",
        dest="simplify_tol",
        type=float,
        default=0.5,
        help="Ramer-Douglas-Peucker tolerance in pixels",
    )
    plotter_parser.add_argument(
        "--merge-tol",
        dest="merge_tol",
        type=float,
        default=1.5,
        help="endpoint merge tolerance in pixels",
    )
    plotter_parser.add_argument(
        "--vpype", action="store_true", help="run vpype optimisation when it is installed"
    )
    plotter_parser.set_defaults(handler=_cmd_export_plotter)

    anim_parser = subparsers.add_parser("export-anim", help="export a frame sequence")
    _add_export_common(anim_parser)
    anim_parser.add_argument("--fps", type=int, default=12, help="frames per second")
    anim_parser.add_argument("--loop", type=int, default=0, help="GIF loop count")

    video_parser = subparsers.add_parser(
        "video", help="render a video frame by frame through ffmpeg"
    )
    video_parser.add_argument("--preset", required=True, help="preset JSON file")
    video_parser.add_argument("--in", dest="input", required=True, help="input video file")
    video_parser.add_argument("--out", dest="output", required=True, help="output video file")
    video_parser.add_argument("--fps", type=float, default=None, help="override output frame rate")
    video_parser.add_argument(
        "--max-frames",
        dest="max_frames",
        type=int,
        default=None,
        help="stop after this many frames",
    )
    video_parser.add_argument(
        "--reseed",
        type=int,
        default=0,
        help="advance spec.seed by STEP * frame_index on each frame (0 = off)",
    )
    video_parser.add_argument(
        "--no-audio",
        dest="no_audio",
        action="store_true",
        help="omit the audio track from the output",
    )
    video_parser.add_argument(
        "--unstable",
        action="store_true",
        help="recompute the palette on every frame instead of locking to frame 0",
    )
    video_parser.add_argument("--json", action="store_true", help="print a JSON summary")
    video_parser.set_defaults(handler=_cmd_video)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the command line and return its exit code, never letting a traceback escape."""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or EXIT_OK)
    try:
        return int(args.handler(args))
    except InputError as exc:
        _note(str(exc))
        return EXIT_INPUT
    except RenderError as exc:
        _note(str(exc))
        return EXIT_RENDER
    except Exception as exc:  # noqa: BLE001 - §17 forbids a traceback on stderr
        _note(f"{args.command} failed: {exc}")
        return EXIT_RENDER


if __name__ == "__main__":
    sys.exit(main())
