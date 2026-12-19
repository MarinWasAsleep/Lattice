"""Render pipeline: spec dataclasses, palette resolution and the normative render order."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Literal

import numpy as np
from numba import njit

from lattice import color
from lattice.blend import compose_effect
from lattice.cache import PipelineCache, prepare_key, quantise_key
from lattice.cell import CellGrid, CellRenderer, RenderStyle
from lattice.registry import get_algorithm, get_effect, resolve_params
from lattice.renderers import get_renderer
from lattice.types import RGB8, RGBA8, Image, Palette, ParamSpec

MIN_PALETTE_SIZE = 2
MAX_PALETTE_SIZE = 256
MIN_PIXEL_SIZE = 1
MAX_PIXEL_SIZE = 32
POST_EFFECT_SEED_OFFSET = 1000
DEFAULT_RENDERER = "pixel"
COLOR_METRICS = ("srgb", "linear", "oklab", "lab2000")
PRESET_VERSION = 2
RESERVED_METRIC = "_color_metric"
# Key the pipeline reserves in algorithm params to carry the (kL, kC, kH) CIEDE2000
# weights of a "lab2000" render. It is injected only when the weights differ from the
# default (1.0, 1.0, 1.0), so the default path keeps zero overhead and stays
# bit-identical; lab2000-aware kernels read it, the others never see it.
RESERVED_LAB_WEIGHTS = "_lab2000_weights"
# Key the pipeline reserves in algorithm params to carry the per-cell alpha plane: the
# dithering kernels read it to keep transparency out of the error diffusion, and its
# absence (RGB work) means zero overhead on the opaque path.
RESERVED_ALPHA = "_alpha_mask"
ALPHA_MODES = ("preserve", "threshold", "dither")
# Below this coverage a pixel counts as fully transparent: no ink, no error, no palette vote.
_ALPHA_EPS = 1e-4
# Algorithms that spread their error even though the registry files them under "other".
_ALPHA_DIFFUSION_IDS = frozenset({"dot_diffusion", "dbs", "direct_binary_search", "riemersma"})
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


@dataclass
class PresetMeta:
    """Human-readable description of a preset, carried through the JSON format."""

    name: str = ""
    author: str = ""
    description: str = ""
    tags: list[str] = field(default_factory=list)
    thumbnail: str = ""


@dataclass
class EffectInstance:
    """One configured effect in a pipeline, with its parameters and enabled flag."""

    effect_id: str
    params: dict = field(default_factory=dict)
    enabled: bool = True
    opacity: float = 1.0
    blend_mode: str = "normal"


@dataclass
class PaletteSpec:
    """Description of the palette a pipeline renders with."""

    source: Literal["builtin", "extracted", "custom"] = "builtin"
    name: str = "bw"
    colors: list[str] = field(default_factory=list)
    extract_k: int = 8
    extract_method: str = "kmeans"
    locked: list[str] = field(default_factory=list)
    order: list[int] = field(default_factory=list)


@dataclass
class PipelineSpec:
    """Complete, serialisable description of one render."""

    version: int = PRESET_VERSION
    pre_effects: list[EffectInstance] = field(default_factory=list)
    brightness: float = 0.0
    contrast: float = 0.0
    gamma: float = 1.0
    saturation: float = 0.0
    pre_blur: float = 0.0
    auto_levels: bool = False
    # Map the source's own tonal range onto the palette's, so a palette that does not reach
    # 0 or 1 (Game Boy tops out at 0.661) can still use all of its colours. Without it,
    # 40.8% of a normal image clipped onto the brightest colour and that colour was lost.
    fit_palette: bool = False
    color_metric: str = "srgb"
    pixel_size: int = 1
    algorithm_id: str | None = "floyd_steinberg"
    algorithm_params: dict = field(default_factory=dict)
    palette: PaletteSpec | None = field(default_factory=PaletteSpec)
    post_effects: list[EffectInstance] = field(default_factory=list)
    seed: int = 0
    meta: PresetMeta = field(default_factory=PresetMeta)
    renderer: str = DEFAULT_RENDERER
    renderer_style: dict = field(default_factory=dict)
    # How the alpha channel of an RGBA render reaches the dithering stage: "preserve" keeps
    # the continuous coverage, "threshold" binarises it at alpha_threshold and "dither"
    # stipples it with the algorithm's own family (error diffusion or Bayer 8x8).
    alpha_mode: Literal["preserve", "threshold", "dither"] = "preserve"
    alpha_threshold: float = 0.5
    # Print/portrait pre-treatment (Lot P0.4). Every default is a strict no-op: a spec
    # that never sets these fields renders bit-identically to the pre-P0.4 pipeline.
    # black_point/white_point stretch that tonal window onto [0, 1] (levels), bw_mixer
    # is a raw (R, G, B) channel mix into grey (None disables it), and lab2000_weights
    # is the (kL, kC, kH) triple weighting the CIEDE2000 metric.
    black_point: float = 0.0
    white_point: float = 1.0
    bw_mixer: tuple[float, float, float] | None = None
    lab2000_weights: tuple[float, float, float] = (1.0, 1.0, 1.0)


def resolve_palette(spec: PaletteSpec, img: Image) -> Palette:
    """Return the float32 palette described by spec, extracting from img when needed."""
    palette = _palette_for(spec, img)
    _validate_order(spec.order, palette.shape[0])
    return palette


def _palette_for(spec: PaletteSpec, img: Image) -> Palette:
    """Build the palette of spec without validating its display order."""
    if spec.source == "custom":
        return _rows_to_palette([_hex_row(entry) for entry in spec.colors])
    if spec.source == "builtin":
        from lattice.palettes.builtin import get_builtin

        return np.ascontiguousarray(get_builtin(spec.name), np.float32)
    if spec.source != "extracted":
        raise ValueError(f"unknown palette source: {spec.source!r}")
    from lattice.palettes.extract import MAX_K, MIN_K, extract_palette
    k = int(spec.extract_k)
    locked = list(dict.fromkeys(tuple(_hex_row(entry)) for entry in spec.locked))
    if not MIN_K <= k <= MAX_K:
        raise ValueError(f"extract_k must be in [{MIN_K}, {MAX_K}], got {k}")
    if len(locked) > k:
        raise ValueError(f"{len(locked)} locked colours exceed extract_k={k}")
    if len(locked) == k:
        return _rows_to_palette(locked)
    found = np.asarray(extract_palette(_extraction_source(img),
                                       max(MIN_K, k - len(locked)), spec.extract_method),
                       np.float32)
    return _rows_to_palette(locked + found[: k - len(locked)].tolist())


def _extraction_source(img: Image) -> Image:
    """Return the pixels palette extraction should see: the visible ones of an RGBA image.

    A transparent background is a hole, not a colour: letting it vote would spend a palette
    entry on the black stored under alpha zero. When no pixel is visible the RGB planes are
    used as they are, so extraction still returns k colours instead of raising.
    """
    if not color.is_rgba(img):
        return img
    opaque = np.asarray(img)[_active_alpha(img)]
    if opaque.shape[0] < 1:
        return np.ascontiguousarray(np.asarray(img)[:, :, :3], dtype=np.float32)
    return np.ascontiguousarray(opaque[:, :3].reshape(1, -1, 3), dtype=np.float32)


def _validate_order(order: list[int], size: int) -> None:
    """Raise ValueError naming the offending index when order is not a permutation."""
    if not order:
        return
    for index in order:
        if not 0 <= index < size:
            raise ValueError(f"palette order index {index} is outside [0, {size})")
    if len(set(order)) != len(order):
        raise ValueError(f"palette order index {next(i for i in order if order.count(i) > 1)}"
                         " is repeated")
    if len(order) != size:
        missing = sorted(set(range(size)) - set(order))[0]
        raise ValueError(f"palette order is missing index {missing}")


def render(
    src: Image,
    spec: PipelineSpec,
    *,
    max_side: int | None = None,
    renderer: str | None = None,
    style: RenderStyle | None = None,
    cache: PipelineCache | None = None,
    px_scale: float = 1.0,
    preserve_alpha: bool = False,
) -> RGB8 | RGBA8:
    """Render src through the twelve normative pipeline steps and return uint8 RGB or RGBA.

    The output keeps an alpha channel when src is (H, W, 4) or when preserve_alpha is set.
    Every other case stays a strict (H, W, 3) RGB8, bit-identical to the pre-RGBA pipeline:
    a renderer that still returns a 4-channel frame (e.g. glyph_ramp with
    bg="transparent") is flattened over white before the uint8 conversion.

    px_scale is the size of src relative to the full-resolution image (1/4 for a source
    the caller already shrank by 4). Effect params with unit "px" and pre_blur are
    multiplied by it, so a preview shows the look of the full export.
    """
    return _render_pipeline(src, spec, None, max_side, renderer, style, cache, px_scale,
                            preserve_alpha)


def render_rgba(
    src: Image,
    spec: PipelineSpec,
    *,
    max_side: int | None = None,
    renderer: str | None = None,
    style: RenderStyle | None = None,
    cache: PipelineCache | None = None,
    px_scale: float = 1.0,
) -> RGBA8:
    """Render src and always return a (H, W, 4) uint8 RGBA image."""
    # render(..., preserve_alpha=True) already returns a clean uint8 RGBA8 frame; running
    # it through to_rgba8 again would treat the 0..255 bytes as 0..1 floats and crush
    # every value >= 1 to 255.
    return render(src, spec, max_side=max_side, renderer=renderer, style=style, cache=cache,
                  px_scale=px_scale, preserve_alpha=True)


def prepare_image(src: Image, spec: PipelineSpec, *, max_side: int | None = None,
                  renderer: str | None = None, px_scale: float = 1.0) -> Image:
    """Return src after steps 1 to 5, the image palette resolution reads."""
    work, _ = _prepare(src, spec, max_side, px_scale)
    if spec.algorithm_id is None:
        return np.ascontiguousarray(work, np.float32)
    name = spec.renderer if renderer is None else renderer
    size = _preview_pixel_size(spec.pixel_size, px_scale)
    return _to_cells(work, *_cell_geometry(get_renderer(name), size))


def render_with_palette(
    src: Image,
    spec: PipelineSpec,
    palette: Palette,
    *,
    max_side: int | None = None,
    renderer: str | None = None,
    style: RenderStyle | None = None,
    cache: PipelineCache | None = None,
    px_scale: float = 1.0,
    preserve_alpha: bool = False,
) -> RGB8 | RGBA8:
    """Render src with an already resolved palette through the twelve pipeline steps.

    The RGB versus RGBA rule is the one of render().
    """
    return _render_pipeline(src, spec, palette, max_side, renderer, style, cache, px_scale,
                            preserve_alpha)


def render_with_palette_rgba(
    src: Image,
    spec: PipelineSpec,
    palette: Palette,
    *,
    max_side: int | None = None,
    renderer: str | None = None,
    style: RenderStyle | None = None,
    cache: PipelineCache | None = None,
    px_scale: float = 1.0,
) -> RGBA8:
    """Render src with an explicit palette and always return (H, W, 4) uint8 RGBA."""
    # See render_rgba: the preserve_alpha render is already uint8 RGBA8.
    return render_with_palette(src, spec, palette, max_side=max_side, renderer=renderer,
                               style=style, cache=cache, px_scale=px_scale,
                               preserve_alpha=True)


def _rgba_output(src: Image, preserve_alpha: bool) -> bool:
    """Return True when this render must carry an alpha channel.

    Only an RGBA source or an explicit preserve_alpha does: a 3-channel source never
    switches to 4 channels by itself, not even when the renderer style asks for a
    transparent background - that frame is flattened on white instead, so the RGB
    output stays bit-identical to the pre-RGBA pipeline until the canvas learns RGBA.
    """
    return bool(color.is_rgba(src) or preserve_alpha)


def _render_pipeline(
    src: Image,
    spec: PipelineSpec,
    palette: Palette | None,
    max_side: int | None,
    renderer: str | None,
    style: RenderStyle | None,
    cache: PipelineCache | None,
    px_scale: float,
    preserve_alpha: bool = False,
) -> RGB8 | RGBA8:
    """Execute the twelve pipeline steps, optionally using a two-stage PipelineCache."""
    _check_continuous(spec)
    _validate_alpha_spec(spec)
    _validate_preprocess_spec(spec)
    image = _as_image(src)
    effective_renderer = spec.renderer if renderer is None else renderer
    effective_style = RenderStyle(options=spec.renderer_style) if style is None else style
    rgba = _rgba_output(image, preserve_alpha)
    # Post effects run uncached on every call, so they take the scale directly.
    scale = _effective_scale(image, max_side, px_scale)
    if cache is None:
        work, target = _prepare(image, spec, max_side, px_scale)
        return _finish(work, target, spec, palette, effective_renderer, effective_style, scale,
                       force_rgba=rgba)
    prep_key = prepare_key(image, spec, max_side, px_scale)
    if spec.algorithm_id is None:
        cached_prep = cache.get_prepare(prep_key)
        if cached_prep is None:
            work, target = _prepare(image, spec, max_side, px_scale)
            cache.put_prepare(prep_key, work, target)
        else:
            work, target = cached_prep
        frame = _resolve_frame_alpha(work, spec)
    else:
        renderer_obj = get_renderer(effective_renderer)
        quant_key = quantise_key(
            prep_key,
            spec,
            palette=palette,
            renderer_name=renderer_obj.name,
            style=effective_style,
            preserve_alpha=rgba,
        )
        cached_quant = cache.get_quantise(quant_key, renderer=renderer_obj)
        if cached_quant is not None:
            cache.touch_prepare(prep_key)
            frame, target = cached_quant
        else:
            cached_prep = cache.get_prepare(prep_key)
            if cached_prep is None:
                work, target = _prepare(image, spec, max_side, px_scale)
                cache.put_prepare(prep_key, work, target)
            else:
                work, target = cached_prep
            frame = _quantise(work, spec, palette, effective_renderer, effective_style, scale,
                              force_rgba=rgba)
            cache.put_quantise(quant_key, frame, target, renderer=renderer_obj)
    return _finish_frame(frame, target, spec, scale, force_rgba=rgba)


def _check_continuous(spec: PipelineSpec) -> None:
    """Reject a half-null spec: continuous mode needs algorithm_id and palette both None."""
    if (spec.algorithm_id is None) != (spec.palette is None):
        raise ValueError("continuous mode needs algorithm_id and palette both None")


def _prepare(src: Image, spec: PipelineSpec, max_side: int | None,
             px_scale: float = 1.0) -> tuple[Image, tuple[int, int]]:
    """Run steps 1 to 5 and return the working image with the target shape of step 1."""
    _check_continuous(spec)
    _validate_alpha_spec(spec)
    _validate_preprocess_spec(spec)
    image = _as_image(src)
    scale = _effective_scale(image, max_side, px_scale)
    work = _proxy(image, max_side)
    target = work.shape[:2]
    work = _apply_effects(work, spec.pre_effects, spec.seed, 0, scale)
    if spec.auto_levels:
        work = _auto_levels(work)
    work = _adjust(work, spec.brightness, spec.contrast, spec.gamma, spec.saturation,
                   spec.black_point, spec.white_point, spec.bw_mixer)
    if spec.pre_blur > 0.0:
        work = color.gaussian_blur(work, spec.pre_blur * scale)
    return work, target


def _as_image(src: Image) -> Image:
    """Validate the source shape and return it as a contiguous float32 image.

    Both (H, W, 3) RGB and (H, W, 4) straight-alpha RGBA sources are accepted. On an
    RGBA source the alpha plane is sanitised (NaN becomes 0, infinities clamp to 0/1,
    the plane is clipped to [0, 1]) and the colour hidden under a coverage of at most
    _ALPHA_EPS is zeroed, so no NaN and no hidden colour can propagate into the
    diffusion or the pre-effects.
    """
    array = np.asarray(src)
    if array.ndim != 3 or array.shape[2] not in (3, 4):
        raise ValueError(f"expected an (H, W, 3) or (H, W, 4) image, got shape {array.shape}")
    image = np.ascontiguousarray(array, np.float32)
    if image.shape[2] == 4:
        image = np.array(image, dtype=np.float32, copy=True)
        alpha = np.clip(np.nan_to_num(image[:, :, 3], nan=0.0, posinf=1.0, neginf=0.0),
                        0.0, 1.0)
        image[:, :, 3] = alpha
        image[:, :, :3][alpha <= _ALPHA_EPS] = 0.0
    return image


def _proxy_factor(img: Image, max_side: int | None) -> int:
    """Return the integer factor _proxy divides img by (1 when no downscale is needed)."""
    if max_side is None:
        return 1
    if max_side < 1:
        raise ValueError(f"max_side must be >= 1, got {max_side}")
    return max(1, -(-max(img.shape[:2]) // max_side))


def _proxy(img: Image, max_side: int | None) -> Image:
    """Area-downscale img by an integer factor so its longest side is at most max_side."""
    factor = _proxy_factor(img, max_side)
    return img if factor == 1 else color.downscale(img, factor)


def _preview_pixel_size(pixel_size: int, scale: float) -> int:
    """Return the cell size to use on the proxy so the preview matches the export.

    pixel_size is a count of image pixels, like a unit "px" parameter: a block of P pixels
    of the full image is P * scale pixels once the proxy shrank it. One pixel is the floor,
    so a proxy too small to show the pattern still draws the coarsest one.
    """
    return max(1, round(int(pixel_size) * float(scale)))


def _effective_scale(img: Image, max_side: int | None, px_scale: float) -> float:
    """Return the size of the working image relative to full resolution, for px params."""
    scale = float(px_scale)
    if not math.isfinite(scale) or scale <= 0.0:
        raise ValueError(f"px_scale must be a positive finite number, got {px_scale!r}")
    return scale / _proxy_factor(img, max_side)


def _finish_frame(frame: Image, target: tuple[int, int], spec: PipelineSpec,
                  scale: float = 1.0, *, force_rgba: bool = False) -> RGB8 | RGBA8:
    """Run step 12: crop to target, apply post_effects and convert to uint8 RGB or RGBA."""
    cropped = _apply_effects(
        frame[: target[0], : target[1]],
        spec.post_effects,
        spec.seed,
        POST_EFFECT_SEED_OFFSET,
        scale,
    )
    if color.is_rgba(cropped):
        if force_rgba:
            return color.to_rgba8(cropped)
        # A renderer may hand back a 4-channel frame (glyph_ramp bg="transparent") on a
        # render that does not keep alpha: composite it over white, exactly like the
        # pre-RGBA pipeline did, so the output stays a strict (H, W, 3) RGB8.
        return color.to_rgb8(color.flatten_rgba(cropped, (1.0, 1.0, 1.0)))
    if force_rgba:
        return color.to_rgba8(cropped)
    return color.to_rgb8(cropped)


def _finish(work: Image, target: tuple[int, int], spec: PipelineSpec, palette: Palette | None,
            renderer_name: str | None = None, style: RenderStyle | None = None,
            scale: float = 1.0, *, force_rgba: bool = False) -> RGB8 | RGBA8:
    """Run steps 6 to 12; in continuous mode (algorithm and palette null) skip 6 to 11."""
    _check_continuous(spec)
    if spec.algorithm_id is None:
        # Continuous mode still honours alpha_mode on an RGBA source, and still
        # validates it: a bad alpha_mode raises here, not only in the dithering path.
        frame = _resolve_frame_alpha(work, spec)
    else:
        frame = _quantise(work, spec, palette, renderer_name, style, scale,
                          force_rgba=force_rgba)
    return _finish_frame(frame, target, spec, scale, force_rgba=force_rgba)


def reserved_params(spec: PipelineSpec) -> dict[str, object]:
    """Return the reserved param keys the pipeline injects for spec's colour metric.

    RESERVED_METRIC always carries the metric code of spec. RESERVED_LAB_WEIGHTS is
    set only when color_metric is "lab2000" and the (kL, kC, kH) weights differ from
    (1.0, 1.0, 1.0), so the default path keeps zero overhead and stays bit-identical;
    lab2000-aware kernels read it, the others never see it.
    """
    params: dict[str, object] = {RESERVED_METRIC: color.metric_code(spec.color_metric)}
    if spec.color_metric == "lab2000" and tuple(spec.lab2000_weights) != (1.0, 1.0, 1.0):
        params[RESERVED_LAB_WEIGHTS] = color.validate_lab2000_weights(spec.lab2000_weights)
    return params


def _quantise(work: Image, spec: PipelineSpec, palette: Palette | None,
              renderer_name: str | None, style: RenderStyle | None,
              scale: float = 1.0, *, force_rgba: bool = False) -> Image:
    """Run steps 6 to 11: build the grid, dither it and rasterise the renderer frame.

    An RGBA working image keeps its alpha channel end to end: the dithering algorithms
    receive it under RESERVED_ALPHA, the grid carries the output coverage, and the RGB path
    is left exactly as it was. force_rgba tells _render_frame whether the caller keeps the
    alpha channel; otherwise a 4-channel renderer frame is flattened on white.
    """
    renderer = get_renderer(spec.renderer if renderer_name is None else renderer_name)
    style = RenderStyle(options=spec.renderer_style) if style is None else style
    cell_w, cell_h = _cell_geometry(renderer, _preview_pixel_size(spec.pixel_size, scale))
    work = _pad_to_cells(work, cell_w, cell_h)
    cells = _to_cells(work, cell_w, cell_h)
    if palette is None:
        palette = resolve_palette(spec.palette, cells)
    if spec.fit_palette and palette is not None:
        # Before dithering, so the quantiser sees tones the palette can actually reach.
        work = _fit_to_palette(work, palette)
        cells = _to_cells(work, cell_w, cell_h)
    info = get_algorithm(spec.algorithm_id)
    params = resolve_params(info.params, spec.algorithm_params)
    params.update(reserved_params(spec))
    cells_rgb, cells_alpha = color.split_alpha(cells)
    out_alpha: np.ndarray | None = None
    if cells_alpha is not None:
        dither_alpha, out_alpha = _resolve_alpha(cells_alpha, spec)
        params[RESERVED_ALPHA] = dither_alpha
    sx, sy = (int(value) for value in renderer.subgrid())
    if sx < 1 or sy < 1:
        raise ValueError(f"renderer {renderer.name!r} returned an invalid subgrid {(sx, sy)!r}")
    size, subgrid = (cell_w, cell_h), (sx, sy)
    sub = None if subgrid == (1, 1) else _subindex(
        work, palette, info.fn, params, size, subgrid, spec)
    grid = _make_grid(cells_rgb, _run(info.fn, params, cells_rgb, palette), cell_w, cell_h,
                      palette, samples=_derive_samples(renderer, work, cells_rgb, size, subgrid),
                      subindex=sub, alpha=out_alpha)
    return _render_frame(renderer, grid, palette, style, force_rgba=force_rgba)


def _run(fn, params: dict, img: Image, palette: Palette) -> np.ndarray:
    """Run one algorithm function over img in the working space of the colour metric."""
    code = params[RESERVED_METRIC]
    out = fn(color.to_working_space(img, code), color.to_working_space(palette, code), params)
    return np.ascontiguousarray(out, np.int32)


def _subindex(work: Image, palette: Palette, fn, params: dict, size: tuple[int, int],
              subgrid: tuple[int, int], spec: PipelineSpec | None = None) -> np.ndarray:
    """Dither the step-5 image at (rows*sy, cols*sx) sub-point resolution (§3, S3)."""
    sx, sy = subgrid
    rows, cols = work.shape[0] // size[1], work.shape[1] // size[0]
    sub_points = _to_subpoints(work, size, subgrid)
    sub_rgb, sub_alpha = color.split_alpha(sub_points)
    sub_params = params
    if sub_alpha is not None and spec is not None:
        sub_dither, _ = _resolve_alpha(sub_alpha, spec)
        sub_params = dict(params)
        sub_params[RESERVED_ALPHA] = sub_dither
    sub = _run(fn, sub_params, sub_rgb, palette)
    if sub_alpha is not None:
        # A transparent sub-point must not draw ink: give it the lightest palette entry,
        # so bitmask-style renderers (which light a dot for every dark entry) leave it
        # empty instead of stamping a parasite dot of index 0 in the transparent void.
        palette_rows = np.asarray(palette, dtype=np.float32).reshape(1, -1, 3)
        lightest = int(np.argmax(color.luminance(palette_rows)[0]))
        sub = np.where(sub_alpha <= _ALPHA_EPS, np.int32(lightest), sub)
    packed = sub.reshape(rows, sy, cols, sx).transpose(0, 2, 1, 3)
    return np.ascontiguousarray(packed.reshape(rows, cols, sx * sy), dtype=np.int32)


def _to_subpoints(work: Image, size: tuple[int, int], subgrid: tuple[int, int]) -> Image:
    """Area-average the padded step-5 image onto the (rows*sy, cols*sx) sub-point grid."""
    (cell_w, cell_h), (sx, sy) = size, subgrid
    rgba = color.is_rgba(work)
    source = color.premultiply(work) if rgba else work
    channels = 4 if rgba else 3
    rows, cols = work.shape[0] // cell_h, work.shape[1] // cell_w
    blocks = source.reshape(rows, cell_h, cols, cell_w, channels)
    out = np.empty((rows * sy, cols * sx, channels), dtype=np.float32)
    for i, (y0, y1) in enumerate(_spans(cell_h, sy)):
        for j, (x0, x1) in enumerate(_spans(cell_w, sx)):
            out[i::sy, j::sx] = blocks[:, y0:y1, :, x0:x1].mean(axis=(1, 3), dtype=np.float32)
    out = np.ascontiguousarray(out, dtype=np.float32)
    return color.unpremultiply(out) if rgba else out


def _spans(length: int, count: int) -> list[tuple[int, int]]:
    """Split length pixels into count contiguous [start, end) spans of at least one pixel."""
    edges = [index * length // count for index in range(count + 1)]
    return [(start, min(length, max(start + 1, end))) for start, end in zip(edges, edges[1:],
                                                                           strict=False)]


def _derive_samples(renderer: CellRenderer, work: Image, cells: Image, size: tuple[int, int],
                    subgrid: tuple[int, int]) -> Image:
    """Return the (rows, cols, k) sub-cell luminance of the SOURCE cell (§3 step 10)."""
    (cell_w, cell_h) = size
    points = _stencil_points(renderer, subgrid)
    if points is None:
        return np.ascontiguousarray(_linear_luma(cells)[:, :, None], dtype=np.float32)
    lum = _linear_luma(work)
    col, row = np.arange(cells.shape[1])[None, :, None], np.arange(cells.shape[0])[:, None, None]
    x = np.clip(np.floor((col + points[None, :, 0]) * cell_w).astype(np.int64), col * cell_w,
                (col + 1) * cell_w - 1)
    y = np.clip(np.floor((row + points[None, :, 1]) * cell_h).astype(np.int64), row * cell_h,
                (row + 1) * cell_h - 1)
    return np.ascontiguousarray(lum[y, x], dtype=np.float32)


def _stencil_points(renderer: CellRenderer, subgrid: tuple[int, int]) -> np.ndarray | None:
    """Return the renderer's (k, 2) stencil, or None for the default cell-mean stencil."""
    stencil = getattr(renderer, "sample_points", None)
    if callable(stencil):
        points = np.asarray(stencil(), dtype=np.float32)
        if points.ndim != 2 or points.shape[1] != 2 or points.shape[0] == 0:
            raise ValueError(f"renderer {renderer.name!r} sample_points() must be a (k, 2) array")
        return points
    if subgrid == (1, 1):
        return None
    xs, ys = ((np.arange(n, dtype=np.float32) + 0.5) / n for n in subgrid)
    return np.ascontiguousarray(
        np.stack(np.meshgrid(xs, ys, indexing="xy"), axis=-1).reshape(-1, 2), dtype=np.float32
    )


def _linear_luma(img: Image) -> np.ndarray:
    """Return the linear-light luminance of img as a float32 (H, W) array."""
    rgb = img[:, :, :3] if color.is_rgba(img) else img
    linear = color.srgb_to_linear(rgb)
    return np.ascontiguousarray(np.float32(0.2126) * linear[:, :, 0]
                                + np.float32(0.7152) * linear[:, :, 1]
                                + np.float32(0.0722) * linear[:, :, 2], dtype=np.float32)


def _pad_to_cells(work: Image, cell_w: int, cell_h: int) -> Image:
    """Replicate the bottom and right edges so the image holds a whole number of cells."""
    pad_y, pad_x = (-work.shape[0]) % cell_h, (-work.shape[1]) % cell_w
    if not (pad_y or pad_x):
        return work
    return np.pad(work, ((0, pad_y), (0, pad_x), (0, 0)), mode="edge")


def _cell_geometry(renderer: CellRenderer, pixel_size: int) -> tuple[int, int]:
    """Return the (cell_w, cell_h) that the §5 step-6 geometry rule gives this renderer."""
    size = max(MIN_PIXEL_SIZE, min(MAX_PIXEL_SIZE, int(pixel_size)))
    aspect = float(renderer.cell_aspect())
    if not aspect > 0.0:
        raise ValueError(f"renderer {renderer.name!r} returned cell_aspect {aspect!r}")
    if aspect >= 1.0:
        return size, max(1, math.floor(size / aspect + 0.5))
    return max(1, math.floor(size * aspect + 0.5)), size


def _to_cells(work: Image, cell_w: int, cell_h: int) -> Image:
    """Average every cell_w x cell_h block of work into one cell colour."""
    if cell_w == cell_h:
        return color.downscale(work, cell_w)
    work = _pad_to_cells(work, cell_w, cell_h)
    if color.is_rgba(work):
        blocks = color.premultiply(work).reshape(
            work.shape[0] // cell_h, cell_h, work.shape[1] // cell_w, cell_w, 4)
        return color.unpremultiply(
            np.ascontiguousarray(blocks.mean(axis=(1, 3), dtype=np.float32)))
    blocks = work.reshape(work.shape[0] // cell_h, cell_h, work.shape[1] // cell_w, cell_w, 3)
    return np.ascontiguousarray(blocks.mean(axis=(1, 3), dtype=np.float32))


def _render_frame(renderer: CellRenderer, grid: CellGrid, palette: Palette,
                  style: RenderStyle, *, force_rgba: bool = True) -> Image:
    """Return the renderer's frame, using render_frame when the renderer implements it.

    A 4-channel frame on a render that does not keep alpha (force_rgba=False) is
    flattened over white, so an RGB source stays a strict (H, W, 3) render. A 4-channel
    frame that does keep alpha is composited with the grid's per-cell coverage unless the
    renderer consumes the alpha itself (or is the pixel renderer, which applies it in its
    own render_frame).
    """
    expected_height = grid.rows * grid.cell_h
    expected_width = grid.cols * grid.cell_w
    exact = getattr(renderer, "render_frame", None)
    if callable(exact):
        frame = np.ascontiguousarray(np.asarray(exact(grid, palette, style), dtype=np.float32))
    else:
        drawn = renderer.render(grid, palette, style)
        converted = color.to_float_rgba(drawn) if drawn.mode == "RGBA" else color.to_float(drawn)
        frame = np.ascontiguousarray(np.asarray(converted, dtype=np.float32))
    allowed = {(expected_height, expected_width, 3), (expected_height, expected_width, 4)}
    if frame.shape not in allowed:
        raise ValueError(
            f"render_frame returned shape {frame.shape}, expected "
            f"{(expected_height, expected_width, 3)} or {(expected_height, expected_width, 4)}"
        )
    if frame.shape[2] == 4 and not force_rgba:
        return np.ascontiguousarray(color.flatten_rgba(frame, (1.0, 1.0, 1.0)), np.float32)
    if frame.shape[2] == 3 and grid.alpha is not None:
        frame = _attach_cell_alpha(frame, grid)
    elif (frame.shape[2] == 4 and grid.alpha is not None
          and "alpha" not in renderer.consumes() and renderer.name != "pixel"
          and not getattr(renderer, "_handles_grid_alpha", False)):
        # The renderer returned straight alpha (e.g. glyph_ramp bg="transparent") without
        # applying the grid's coverage: multiply it in, and hide the ink of hole cells.
        # A renderer flagged _handles_grid_alpha (Lot R4: glyph_ramp, glyph_shape, the
        # bitmask family) already composited grid.alpha natively: never multiply twice.
        frame = _composite_cell_alpha(frame, grid)
    return frame


def _composite_cell_alpha(frame: Image, grid: CellGrid) -> Image:
    """Multiply a 4-channel frame's alpha by the upscaled per-cell coverage of the grid."""
    plane = np.asarray(grid.alpha, dtype=np.float32)
    up = np.repeat(np.repeat(plane, grid.cell_h, axis=0), grid.cell_w, axis=1)
    up = np.ascontiguousarray(up[: frame.shape[0], : frame.shape[1]], dtype=np.float32)
    out = np.array(frame, dtype=np.float32, copy=True)
    out[:, :, 3] = out[:, :, 3] * up
    out[:, :, :3][out[:, :, 3] <= _ALPHA_EPS] = 0.0
    return np.ascontiguousarray(out, dtype=np.float32)


def _attach_cell_alpha(frame: Image, grid: CellGrid) -> Image:
    """Attach the grid's per-cell coverage to a three-channel frame, zeroing hidden ink."""
    plane = np.asarray(grid.alpha, dtype=np.float32)
    upscaled = np.repeat(np.repeat(plane, grid.cell_h, axis=0), grid.cell_w, axis=1)
    return _attach_alpha(frame, upscaled[: frame.shape[0], : frame.shape[1]])


def _make_grid(work: Image, indices: np.ndarray, cell_w: int, cell_h: int, palette: Palette,
               *, samples: Image | None = None, subindex: np.ndarray | None = None,
               alpha: np.ndarray | None = None) -> CellGrid:
    """Assemble the CellGrid handed to the renderer from the dithered cell image."""
    luma = _linear_luma(work)
    if samples is None:
        samples = luma[:, :, None]
    return CellGrid(
        cols=indices.shape[1], rows=indices.shape[0], cell_w=cell_w, cell_h=cell_h,
        index=np.ascontiguousarray(indices, dtype=np.int32),
        coverage=np.ascontiguousarray(_coverage_table(palette)[indices], dtype=np.float32),
        luma=np.ascontiguousarray(luma, dtype=np.float32),
        samples=np.ascontiguousarray(samples, np.float32),
        subindex=np.ascontiguousarray(subindex, dtype=np.int32) if subindex is not None else None,
        alpha=np.ascontiguousarray(alpha, dtype=np.float32) if alpha is not None else None,
    )


def _coverage_table(palette: Palette) -> np.ndarray:
    """Return the ink coverage of every palette entry, from linear-light luminance."""
    linear = color.srgb_to_linear(palette)
    lum = (np.float32(0.2126) * linear[:, 0] + np.float32(0.7152) * linear[:, 1]
           + np.float32(0.0722) * linear[:, 2])
    lum_min, lum_max = float(lum.min()), float(lum.max())
    if lum_max == lum_min:
        return np.zeros(palette.shape[0], dtype=np.float32)
    return np.ascontiguousarray(((lum - lum_min) / (lum_max - lum_min)).astype(np.float32))


def _apply_effects(img: Image, instances: list[EffectInstance], seed: int, offset: int,
                   px_scale: float = 1.0) -> Image:
    """Run the enabled effects in order, seeding the i-th enabled one with seed + offset + i.

    Params with unit "px" are sizes in full-resolution pixels; they are multiplied by px_scale.

    On RGBA work an effect runs on the four channels only when it declares
    ``_supports_rgba`` on its function (Lot R3 migrates them one by one). Until then the
    effect sees the RGB planes and the original alpha is reattached, so no effect can
    silently drop or corrupt a transparency it was never taught to carry.
    """
    out, index = img, 0
    for instance in instances:
        if not instance.enabled:
            continue
        info = get_effect(instance.effect_id)
        resolved = resolve_params(info.params, instance.params, strict=False)
        params = scale_px_params(info.params, resolved, px_scale)
        rng = np.random.default_rng(seed + offset + index)
        before = out
        out = _apply_effect(info, out, params, rng)
        if instance.opacity != 1.0 or instance.blend_mode != "normal":
            out = compose_effect(
                before,
                out,
                opacity=instance.opacity,
                blend_mode=instance.blend_mode,
            )
        index += 1
    return out


def _apply_effect(info, img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Run one effect on img, keeping the alpha plane when the effect predates RGBA."""
    if color.is_rgba(img) and not getattr(info.fn, "_supports_rgba", False):
        result = np.clip(info.fn(np.ascontiguousarray(img[:, :, :3]), params, rng), 0.0, 1.0)
        return _attach_alpha(np.asarray(result, dtype=np.float32), img[:, :, 3])
    return np.ascontiguousarray(np.clip(info.fn(img, params, rng), 0.0, 1.0), dtype=np.float32)


def _attach_alpha(rgb: np.ndarray, alpha: np.ndarray) -> Image:
    """Join RGB with an alpha plane and zero the colour hidden under transparent pixels."""
    merged = color.merge_alpha(np.ascontiguousarray(rgb, dtype=np.float32), alpha)
    if color.is_rgba(merged):
        merged[:, :, :3][merged[:, :, 3] <= _ALPHA_EPS] = 0.0
    return np.ascontiguousarray(merged, dtype=np.float32)


def _active_alpha(img: Image) -> np.ndarray:
    """Return the boolean plane of pixels an RGBA image actually shows."""
    return np.asarray(img[:, :, 3]) > _ALPHA_EPS


def _auto_levels(img: Image) -> Image:
    """Stretch each channel between its percentiles, measuring only the visible pixels.

    A transparent background would otherwise dominate the percentiles and flatten the
    subject. Pixels below _ALPHA_EPS keep a zero colour: they have no ink to stretch.
    """
    if not color.is_rgba(img):
        return color.auto_levels(img)
    active = _active_alpha(img)
    out = np.array(img, dtype=np.float32, copy=True)
    if not bool(np.any(active)):
        return np.ascontiguousarray(out, dtype=np.float32)
    rgb = out[:, :, :3]
    for channel in range(3):
        plane = rgb[:, :, channel]
        bottom, top = np.percentile(plane[active], [0.5, 99.5])
        if top > bottom:
            plane[active] = (plane[active] - bottom) / (top - bottom)
    np.clip(rgb, 0.0, 1.0, out=rgb)
    rgb[~active] = 0.0
    return np.ascontiguousarray(out, dtype=np.float32)


def _validate_preprocess_spec(spec: PipelineSpec) -> None:
    """Validate the Lot P0.4 pre-treatment fields, in every render mode.

    black_point and white_point must be finite numbers inside [0.0, 1.0] (the tonal
    window is a slice of the unit range), bw_mixer must be None or a triple of finite
    numbers, and every lab2000_weights entry must be finite and strictly positive (a
    zero weight would divide by zero in the CIEDE2000 terms).
    """
    for name in ("black_point", "white_point"):
        value = getattr(spec, name)
        if isinstance(value, bool) or not isinstance(value, (int, float, np.integer, np.floating)):
            raise ValueError(f"{name} must be a finite number, got {value!r}")
        if not math.isfinite(float(value)):
            raise ValueError(f"{name} must be a finite number, got {value!r}")
        if not 0.0 <= float(value) <= 1.0:
            raise ValueError(f"{name} must be in [0.0, 1.0], got {value!r}")
    if spec.bw_mixer is not None:
        try:
            weights = tuple(float(weight) for weight in spec.bw_mixer)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"bw_mixer must be None or three finite numbers, got {spec.bw_mixer!r}"
            ) from exc
        if len(weights) != 3 or not all(math.isfinite(weight) for weight in weights):
            raise ValueError(
                f"bw_mixer must be None or three finite numbers, got {spec.bw_mixer!r}"
            )
    color.validate_lab2000_weights(spec.lab2000_weights)


def _adjust(img: Image, brightness: float, contrast: float, gamma: float, saturation: float,
            black_point: float = 0.0, white_point: float = 1.0,
            bw_mixer: tuple[float, float, float] | None = None) -> Image:
    """Apply the colour adjustments to the RGB planes and keep the alpha untouched.

    Order (Lot P0.4): the N&B channel mix runs FIRST, so it sculpts the grey that the
    tonal controls then remap; then the black/white point levels stretch that window
    onto [0, 1]; then the classic gamma, contrast, brightness and saturation. With the
    default points (0.0, 1.0) and no mixer every extra step is a strict no-op and the
    result is bit-identical to the pre-P0.4 pipeline. On RGBA the alpha plane is
    preserved and the ink hidden under _ALPHA_EPS is zeroed.
    """
    if not color.is_rgba(img):
        work = color.mix_bw(img, bw_mixer) if bw_mixer is not None else img
        work = color.levels(work, black_point, white_point)
        return color.adjust(work, brightness, contrast, gamma, saturation)
    rgb = np.ascontiguousarray(img[:, :, :3])
    if bw_mixer is not None:
        rgb = color.mix_bw(rgb, bw_mixer)
    rgb = color.levels(rgb, black_point, white_point)
    adjusted = color.adjust(rgb, brightness, contrast, gamma, saturation)
    return _attach_alpha(adjusted, img[:, :, 3])


def _fit_to_palette(img: Image, palette: Palette) -> Image:
    """Map the visible tonal range onto the palette's, leaving the alpha plane intact."""
    if not color.is_rgba(img):
        return color.fit_to_palette(img, palette)
    out = np.array(img, dtype=np.float32, copy=True)
    active = _active_alpha(out)
    if not bool(np.any(active)):
        return np.ascontiguousarray(out, dtype=np.float32)
    rgb = out[:, :, :3]
    source = np.clip(rgb[active], 0.0, 1.0)
    bottom, top = float(source.min()), float(source.max())
    target = np.clip(np.asarray(palette, dtype=np.float32), 0.0, 1.0)
    low, high = float(target.min()), float(target.max())
    if top <= bottom or high <= low:
        return np.ascontiguousarray(out, dtype=np.float32)
    rgb[active] = np.clip(
        (source - bottom) / (top - bottom) * (high - low) + low, 0.0, 1.0)
    rgb[~active] = 0.0
    return np.ascontiguousarray(out, dtype=np.float32)


def _validate_alpha_spec(spec: PipelineSpec) -> None:
    """Validate alpha_mode and alpha_threshold, in every render mode (continuous included)."""
    mode = str(spec.alpha_mode)
    if mode not in ALPHA_MODES:
        raise ValueError(f"alpha_mode must be one of {ALPHA_MODES}, got {mode!r}")
    threshold = spec.alpha_threshold
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float, np.integer,
                                                                 np.floating)):
        raise ValueError(f"alpha_threshold must be a finite number, got {threshold!r}")
    if not math.isfinite(float(threshold)):
        raise ValueError(f"alpha_threshold must be a finite number, got {threshold!r}")


def _resolve_alpha(alpha: np.ndarray, spec: PipelineSpec) -> tuple[np.ndarray, np.ndarray]:
    """Return (dither mask, output coverage) for one alpha plane under spec.alpha_mode.

    The dither mask is what the dithering kernels read under RESERVED_ALPHA: a continuous
    weight in "preserve", a hard binary plane in the two other modes. The output coverage
    is what the rendered frame and the CellGrid carry. A coverage below _ALPHA_EPS is
    normalised to exactly zero, so a hidden pixel is a hole and never a faint ghost,
    even in "threshold" mode with a threshold of 0, where alpha <= _ALPHA_EPS stays
    transparent instead of becoming opaque.
    """
    _validate_alpha_spec(spec)
    mode = str(spec.alpha_mode)
    plane = np.ascontiguousarray(np.clip(np.asarray(alpha, dtype=np.float32), 0.0, 1.0))
    if mode == "preserve":
        output = np.where(plane > _ALPHA_EPS, plane, np.float32(0.0))
        return plane, np.ascontiguousarray(output, dtype=np.float32)
    if mode == "threshold":
        threshold = float(np.clip(float(spec.alpha_threshold), 0.0, 1.0))
        active = ((plane >= threshold) & (plane > _ALPHA_EPS)).astype(np.float32)
        return active, active
    binary = _dither_alpha(plane, spec)
    return binary, binary


def _resolve_frame_alpha(frame: Image, spec: PipelineSpec) -> Image:
    """Apply spec.alpha_mode to a continuous-mode frame; a 3-channel frame passes through.

    Continuous mode (algorithm_id None) skips the dithering steps, but an RGBA source
    still gets its alpha plane resolved - and validated - exactly like a dithered one.
    """
    if not color.is_rgba(frame):
        return frame
    _, coverage = _resolve_alpha(frame[:, :, 3], spec)
    return _attach_alpha(frame[:, :, :3], coverage)


def _dither_alpha(plane: np.ndarray, spec: PipelineSpec) -> np.ndarray:
    """Stipple an alpha plane into {0.0, 1.0}, using the algorithm's own family.

    Error-diffusion algorithms get a Floyd-Steinberg pass so the stipple density follows
    the coverage smoothly; every other family gets an 8x8 Bayer threshold, which keeps the
    pattern aligned with the ordered dither of the RGB planes. Continuous mode
    (algorithm_id None) has no family to borrow, so it gets the same 8x8 Bayer threshold.
    """
    if spec.algorithm_id is None:
        return _bayer_alpha(plane)
    info = get_algorithm(spec.algorithm_id)
    if info.family == "error_diffusion" or info.id in _ALPHA_DIFFUSION_IDS:
        return _floyd_steinberg_alpha(plane)
    return _bayer_alpha(plane)


def _bayer_matrix(order: int) -> np.ndarray:
    """Return the 2**order Bayer matrix, built by doubling the 2x2 seed."""
    matrix = np.zeros((1, 1), dtype=np.float64)
    for _ in range(order):
        matrix = np.block([
            [4.0 * matrix, 4.0 * matrix + 2.0],
            [4.0 * matrix + 3.0, 4.0 * matrix + 1.0],
        ])
    return matrix


_BAYER_8 = _bayer_matrix(3)


def _bayer_alpha(plane: np.ndarray) -> np.ndarray:
    """Threshold an alpha plane against a tiled 8x8 Bayer matrix."""
    height, width = plane.shape
    rows = (np.arange(height) % 8)[:, None]
    cols = (np.arange(width) % 8)[None, :]
    threshold = (_BAYER_8[rows, cols] + 0.5) / 64.0
    return np.ascontiguousarray((plane >= threshold).astype(np.float32))


def _floyd_steinberg_alpha(plane: np.ndarray) -> np.ndarray:
    """Stipple an alpha plane with Floyd-Steinberg error diffusion, left to right."""
    dithered = _floyd_steinberg_alpha_kernel(np.array(plane, np.float32))
    return np.ascontiguousarray(dithered, np.float32)


@njit(cache=True)
def _floyd_steinberg_alpha_kernel(plane: np.ndarray) -> np.ndarray:
    """Diffuse the binary alpha error onto the right, bottom-left, bottom and bottom-right."""
    height, width = plane.shape
    out = np.empty((height, width), dtype=np.float32)
    for y in range(height):
        for x in range(width):
            value = plane[y, x]
            chosen = np.float32(1.0) if value >= 0.5 else np.float32(0.0)
            out[y, x] = chosen
            error = value - chosen
            if x + 1 < width:
                plane[y, x + 1] += error * np.float32(7.0 / 16.0)
            if y + 1 < height:
                if x > 0:
                    plane[y + 1, x - 1] += error * np.float32(3.0 / 16.0)
                plane[y + 1, x] += error * np.float32(5.0 / 16.0)
                if x + 1 < width:
                    plane[y + 1, x + 1] += error * np.float32(1.0 / 16.0)
    return out


def scale_px_params(specs: tuple[ParamSpec, ...], params: dict, px_scale: float) -> dict:
    """Return params with every unit "px" value scaled; an int stays >= 1 when it was >= 1."""
    if px_scale == 1.0:
        return params
    scaled = dict(params)
    for spec in specs:
        if spec.unit != "px":
            continue
        value = params[spec.id]
        if spec.kind == "int":
            scaled[spec.id] = max(1, round(value * px_scale)) if value >= 1 else value
        else:
            scaled[spec.id] = float(value) * px_scale
    return scaled


def _hex_row(entry: object) -> list[float]:
    """Parse one "#RRGGBB" colour into a float32 RGB row, or raise ValueError."""
    text = str(entry).strip().lstrip("#")
    if len(text) != 6 or not _HEX_DIGITS.issuperset(text):
        raise ValueError(f"invalid palette colour: {entry!r}")
    return [int(text[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]


def _rows_to_palette(rows: list) -> Palette:
    """Build a float32 (K, 3) palette from parsed RGB rows, validating the count."""
    if not MIN_PALETTE_SIZE <= len(rows) <= MAX_PALETTE_SIZE:
        raise ValueError(f"a palette needs {MIN_PALETTE_SIZE}-{MAX_PALETTE_SIZE} colours, "
                         f"got {len(rows)}")
    return np.ascontiguousarray(np.array(rows, dtype=np.float32))
