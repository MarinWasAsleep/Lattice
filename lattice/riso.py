"""Risograph spot-colour separation, trapping, overprint preview and export.

Pure raster engine (NumPy, Pillow and standard library only, zero Qt import).

Conventions:
- In memory, ``SpotPlate.mask`` is a ``uint8`` array of shape ``(H, W)`` where
  ``0`` means no ink and ``255`` means full ink coverage.
- On real Risograph duplicators, master stencils are greyscale images where
  **black (0) represents full ink** and **white (255) represents unprinted paper**.
  Exported plate files (multipage PDF pages and individual plate PNGs) therefore
  apply ``invert_stencil=True`` by default, writing ``255 - mask`` so that black
  regions correspond to ink on the drum. Pass ``invert_stencil=False`` to write
  non-inverted masks directly.
- When ``include_paper=False`` (the default), pixels matching ``paper_color`` OR
  pure white (``#FFFFFF``) within ``paper_tolerance`` are excluded so that white
  backgrounds on tinted paper stocks (Cream, Kraft, etc.) do not produce a
  spurious white-ink plate. Pass ``include_paper=True`` to retain paper/white
  plates explicitly (for example when using a white Riso drum).
- Multipage PDF pages are encoded losslessly (1-bit CCITT Group 4 via libtiff
  when available, or 2-colour indexed mode ``P`` otherwise), never with lossy
  JPEG (``DCTDecode``).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image as PILImage
from PIL import features as PILFeatures

from lattice import color, spectral
from lattice.types import RGB8

MM_PER_INCH = 25.4
MARK_MM = 3.0
MARK_THICKNESS_MM = 0.25
DEFAULT_PAPER_TOLERANCE = 4.0 / 255.0
DEFAULT_MAX_INKS = 8
MAX_INKS_LIMIT = 16
# How the bleed ring around the trim is filled: "edge" replicates the border pixels,
# "mirror" reflects the image content (np.pad "reflect").
BLEED_MODES = ("edge", "mirror")
# How stacked translucent inks are mixed in the overprint preview: "multiply" is the
# classic per-channel transmittance model, "spectral" accumulates Kubelka-Munk K/S in
# lattice.spectral (physically correct overprints, e.g. blue + yellow gives a real green).
MIX_MODES = ("multiply", "spectral")
_QUANT_SHIFT = 3  # 5 bits per channel -> at most 32^3 = 32768 histogram bins
_MAX_CLUSTER_SAMPLES = 16384
_ASSIGN_CHUNK_SIZE = 4096
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")

# Classic Risograph soy-ink catalogue (reference sRGB triples).
RISO_INKS: dict[str, tuple[int, int, int]] = {
    "black": (0, 0, 0),
    "bright_red": (241, 80, 96),
    "fluorescent_pink": (255, 72, 176),
    "blue": (0, 120, 191),
    "medium_blue": (50, 85, 164),
    "yellow": (255, 232, 0),
    "sunflower": (255, 181, 17),
    "teal": (0, 131, 138),
    "green": (0, 169, 92),
    "kelly_green": (103, 179, 70),
    "purple": (118, 91, 167),
    "violet": (157, 122, 210),
    "orange": (255, 108, 47),
    "fluorescent_orange": (255, 116, 119),
    "burgundy": (145, 78, 114),
    "brown": (146, 95, 82),
    "gold": (172, 147, 110),
    "mint": (130, 216, 213),
    "cornflower": (98, 168, 229),
    "crimson": (228, 93, 80),
}

_INK_NAMES: tuple[str, ...] = tuple(RISO_INKS.keys())
_INK_OKLAB: np.ndarray = color.srgb_to_oklab(
    np.asarray(list(RISO_INKS.values()), dtype=np.float32) / 255.0
)


@dataclass(frozen=True, eq=False)
class SpotPlate:
    """One separated spot-colour ink plate.

    ``mask`` is ``uint8 (H, W)`` where ``0`` is no ink and ``255`` is full ink.
    """

    index: int
    name: str
    hex_color: str
    rgb: tuple[int, int, int]
    coverage: float
    mask: np.ndarray


@dataclass(frozen=True)
class RisoExportResult:
    """Summary of a completed Risograph export."""

    plates: list[SpotPlate]
    pdf_path: Path | None
    plate_paths: list[Path]
    preview_path: Path | None
    written: list[Path]
    paper_color: str
    dpi: int


def parse_hex_color(value: str) -> tuple[int, int, int]:
    """Parse ``#RRGGBB`` (or ``RRGGBB``) into an ``(R, G, B)`` uint8 triple."""
    text = str(value).strip().lstrip("#")
    if len(text) != 6 or not _HEX_DIGITS.issuperset(text):
        raise ValueError(f"invalid hex colour: {value!r}")
    return (int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16))


def format_hex_color(rgb: tuple[int, int, int]) -> str:
    """Format an ``(R, G, B)`` triple as uppercase ``#RRGGBB``."""
    return f"#{int(rgb[0]):02X}{int(rgb[1]):02X}{int(rgb[2]):02X}"


def validate_riso_options(
    *,
    dpi: int = 300,
    bleed_mm: float = 0.0,
    bleed_mode: str = "edge",
    paper_color: str = "#FFFFFF",
    trapping_px: int = 0,
    ink_opacity: float = 0.85,
    max_inks: int | None = DEFAULT_MAX_INKS,
    pdf: bool = True,
    png_plates: bool = True,
    preview: bool = True,
    mix_mode: str = "multiply",
) -> str:
    """Validate Risograph export options and return the normalised ``#RRGGBB`` paper colour."""
    if isinstance(dpi, bool) or int(dpi) < 1:
        raise ValueError(f"dpi must be >= 1, got {dpi}")
    if not np.isfinite(float(bleed_mm)) or float(bleed_mm) < 0.0:
        raise ValueError(f"bleed_mm must be >= 0, got {bleed_mm}")
    if bleed_mode not in BLEED_MODES:
        raise ValueError(f"bleed_mode must be one of {BLEED_MODES}, got {bleed_mode!r}")
    if isinstance(trapping_px, bool) or int(trapping_px) < 0:
        raise ValueError(f"trapping_px must be >= 0, got {trapping_px}")
    normalized_paper = format_hex_color(parse_hex_color(paper_color))
    if not np.isfinite(float(ink_opacity)) or not (0.0 <= float(ink_opacity) <= 1.0):
        raise ValueError(f"ink_opacity must be in [0, 1], got {ink_opacity}")
    if max_inks is not None:
        if isinstance(max_inks, bool) or not (1 <= int(max_inks) <= MAX_INKS_LIMIT):
            raise ValueError(f"max_inks must be between 1 and {MAX_INKS_LIMIT}, got {max_inks}")
    if not (pdf or png_plates or preview):
        raise ValueError("at least one output (pdf, png_plates, or preview) must be enabled")
    if not isinstance(mix_mode, str) or mix_mode not in MIX_MODES:
        raise ValueError(f"mix_mode must be one of {MIX_MODES}, got {mix_mode!r}")
    return normalized_paper


def nearest_riso_ink_name(rgb8: tuple[int, int, int] | Sequence[int] | np.ndarray) -> str:
    """Return the name of the closest classic Riso ink in ``RISO_INKS``."""
    arr = np.asarray(rgb8, dtype=np.float32).reshape(-1)
    if arr.size != 3:
        raise ValueError(f"expected an RGB triple, got shape {np.asarray(rgb8).shape}")
    clipped = np.clip(arr, 0.0, 255.0) / 255.0
    target = color.srgb_to_oklab(clipped.reshape(1, 3))[0]
    diff = _INK_OKLAB - target[None, :]
    dist_sq = np.einsum("ij,ij->i", diff, diff)
    return _INK_NAMES[int(np.argmin(dist_sq))]


def _validate_rgb8(rgb8: RGB8) -> np.ndarray:
    """Validate an ``(H, W, 3)`` RGB image and return a contiguous ``uint8`` array."""
    array = np.asarray(rgb8)
    if array.ndim != 3 or array.shape[2] != 3:
        raise ValueError(f"expected an (H, W, 3) image, got shape {array.shape}")
    if array.shape[0] == 0 or array.shape[1] == 0:
        raise ValueError("cannot export an empty image")
    if array.dtype == np.uint8:
        return np.ascontiguousarray(array)
    return np.ascontiguousarray(np.clip(np.rint(array), 0, 255).astype(np.uint8))


def _relative_luminance(rgb: tuple[int, int, int]) -> float:
    """Return sRGB relative luminance in [0, 255] for print-order sorting."""
    return 0.2126 * float(rgb[0]) + 0.7152 * float(rgb[1]) + 0.0722 * float(rgb[2])


def _dilate_2d(mask: np.ndarray, radius: int) -> np.ndarray:
    """Dilate a 2D ``uint8`` mask by ``radius`` pixels using a separable 1D max filter."""
    if radius <= 0:
        return mask.copy()
    kernel = 2 * radius + 1
    pad_v = np.pad(mask, ((radius, radius), (0, 0)), mode="constant", constant_values=0)
    vert = np.lib.stride_tricks.sliding_window_view(pad_v, kernel, axis=0).max(axis=-1)
    pad_h = np.pad(vert, ((0, 0), (radius, radius)), mode="constant", constant_values=0)
    horiz = np.lib.stride_tricks.sliding_window_view(pad_h, kernel, axis=1).max(axis=-1)
    return np.ascontiguousarray(horiz, dtype=np.uint8)


def _bin_5bit_histogram(
    colors_rgb: np.ndarray,
    counts: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Pre-quantise ``colors_rgb`` to 5-bit bins and return weighted bin means and weights.

    Caps the number of sample bins to ``_MAX_CLUSTER_SAMPLES`` deterministically
    (highest pixel weights first, ties broken by bin code) so clustering memory is
    strictly bounded even for continuous-tone images with millions of unique colours.
    """
    q_r = colors_rgb[:, 0].astype(np.int32) >> _QUANT_SHIFT
    q_g = colors_rgb[:, 1].astype(np.int32) >> _QUANT_SHIFT
    q_b = colors_rgb[:, 2].astype(np.int32) >> _QUANT_SHIFT
    bin_codes = (q_r << 10) | (q_g << 5) | q_b
    unique_bins, inverse = np.unique(bin_codes, return_inverse=True)
    n_bins = unique_bins.shape[0]
    w_float = counts.astype(np.float64)
    bin_weights = np.bincount(inverse, weights=w_float, minlength=n_bins)
    bin_means = np.empty((n_bins, 3), dtype=np.float64)
    for ch in range(3):
        ch_weighted = colors_rgb[:, ch].astype(np.float64) * w_float
        bin_means[:, ch] = np.bincount(inverse, weights=ch_weighted, minlength=n_bins) / bin_weights
    if n_bins > _MAX_CLUSTER_SAMPLES:
        # Keep the top _MAX_CLUSTER_SAMPLES bins by weight (ties broken by unique_bins order).
        order = np.lexsort((unique_bins, -bin_weights))[:_MAX_CLUSTER_SAMPLES]
        bin_means = bin_means[order]
        bin_weights = bin_weights[order]
    return bin_means, bin_weights


def _assign_in_chunks(colors_rgb: np.ndarray, centroids: np.ndarray) -> np.ndarray:
    """Assign each row of ``colors_rgb`` to its nearest centroid using bounded memory."""
    n_colors = colors_rgb.shape[0]
    out = np.empty(n_colors, dtype=np.int32)
    c64 = centroids.astype(np.float64)
    for start in range(0, n_colors, _ASSIGN_CHUNK_SIZE):
        chunk = colors_rgb[start : start + _ASSIGN_CHUNK_SIZE].astype(np.float64)
        diff = chunk[:, None, :] - c64[None, :, :]
        dist_sq = np.einsum("ijk,ijk->ij", diff, diff)
        out[start : start + _ASSIGN_CHUNK_SIZE] = np.argmin(dist_sq, axis=1)
    return out


def _quantize_colors(
    colors_rgb: np.ndarray,
    counts: np.ndarray,
    max_inks: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Cluster unique colours into at most ``max_inks`` non-empty weighted centroids.

    Uses 5-bit pre-binning capped at ``_MAX_CLUSTER_SAMPLES`` bins for bounded memory,
    deterministic weighted farthest-point initialisation, weighted Lloyd iterations,
    chunked assignment of all original colours, and filtering of empty clusters.
    """
    n_colors = colors_rgb.shape[0]
    if n_colors <= max_inks:
        return colors_rgb.copy(), np.arange(n_colors, dtype=np.int32)

    pts, weights = _bin_5bit_histogram(colors_rgb, counts)
    n_bins = pts.shape[0]
    k_target = min(max_inks, n_bins)

    # Deterministic initialisation: dominant bin first, then weighted farthest point.
    chosen = [int(np.argmax(weights))]
    min_dist_sq = np.full(n_bins, np.inf, dtype=np.float64)
    for _ in range(1, k_target):
        last = pts[chosen[-1]]
        diff = pts - last[None, :]
        dist_sq = np.einsum("ij,ij->i", diff, diff)
        min_dist_sq = np.minimum(min_dist_sq, dist_sq)
        score = min_dist_sq * weights
        score[chosen] = -1.0
        chosen.append(int(np.argmax(score)))

    centroids = pts[chosen].copy()
    bin_labels = np.full(n_bins, -1, dtype=np.int32)

    for _ in range(20):
        diff = pts[:, None, :] - centroids[None, :, :]
        dist_sq = np.einsum("ijk,ijk->ij", diff, diff)
        new_labels = np.argmin(dist_sq, axis=1).astype(np.int32)
        if np.array_equal(new_labels, bin_labels):
            break
        bin_labels = new_labels
        for k in range(k_target):
            members = bin_labels == k
            if not np.any(members):
                continue
            w = weights[members]
            centroids[k] = (pts[members] * w[:, None]).sum(axis=0) / w.sum()

    # Assign all original non-paper colours in bounded-memory chunks.
    raw_labels = _assign_in_chunks(colors_rgb, centroids)

    # Filter out any empty clusters and recompute exact weighted RGB centroids.
    counts_f = counts.astype(np.float64)
    non_empty_rgbs: list[np.ndarray] = []
    remap_non_empty = np.full(k_target, -1, dtype=np.int32)
    for k in range(k_target):
        members = raw_labels == k
        if not np.any(members):
            continue
        w = counts_f[members]
        total_w = float(w.sum())
        if total_w <= 0.0:
            continue
        mean_rgb = (colors_rgb[members].astype(np.float64) * w[:, None]).sum(axis=0) / total_w
        remap_non_empty[k] = len(non_empty_rgbs)
        non_empty_rgbs.append(np.clip(np.rint(mean_rgb), 0, 255).astype(np.uint8))

    rounded = np.stack(non_empty_rgbs, axis=0)
    compact_labels = remap_non_empty[raw_labels]

    # Deduplicate if two rounded centroids collapsed to the exact same uint8 triple.
    packed = (
        (rounded[:, 0].astype(np.int32) << 16)
        | (rounded[:, 1].astype(np.int32) << 8)
        | rounded[:, 2].astype(np.int32)
    )
    _, unique_idx, dedup_remap = np.unique(packed, return_index=True, return_inverse=True)
    order = np.argsort(unique_idx)
    inv_order = np.empty_like(order)
    inv_order[order] = np.arange(len(order))
    final_centroids = rounded[unique_idx[order]]
    final_labels = inv_order[dedup_remap[compact_labels]].astype(np.int32)
    return final_centroids, final_labels


def separate_spot_plates(
    rgb8: RGB8,
    *,
    paper_color: str = "#FFFFFF",
    max_inks: int | None = DEFAULT_MAX_INKS,
    trapping_px: int = 0,
    paper_tolerance: float = DEFAULT_PAPER_TOLERANCE,
    include_paper: bool = False,
) -> list[SpotPlate]:
    """Separate ``rgb8`` into spot-colour plates ordered from lightest to darkest ink.

    Parameters
    ----------
    rgb8:
        Input ``(H, W, 3)`` RGB image.
    paper_color:
        Paper stock hex colour (``#RRGGBB``). When ``include_paper=False``, colours
        within ``paper_tolerance`` of ``paper_color`` OR pure white (``#FFFFFF``)
        are excluded so white backgrounds on tinted papers do not create a spurious
        white-ink plate.
    max_inks:
        Upper bound on the number of ink plates (default ``DEFAULT_MAX_INKS = 8``,
        maximum ``MAX_INKS_LIMIT = 16``). Passing ``None`` uses ``DEFAULT_MAX_INKS``
        to prevent unbounded memory allocation on continuous-tone images.
    trapping_px:
        Morphological spread radius in pixels (>= 0). Lighter ink plates expand by
        ``trapping_px`` pixels strictly into adjacent darker-ink areas to prevent
        white gaps under drum misregistration. At ``0``, plates are exact partitions.
    paper_tolerance:
        Euclidean RGB distance in ``[0, 1]`` within which pixels count as paper.
    include_paper:
        When ``True``, keep colours matching ``paper_color`` and white as ink plates.
    """
    array = _validate_rgb8(rgb8)
    paper_rgb = parse_hex_color(paper_color)
    if isinstance(trapping_px, bool) or int(trapping_px) < 0:
        raise ValueError(f"trapping_px must be >= 0, got {trapping_px}")
    trapping = int(trapping_px)
    effective_max_inks = DEFAULT_MAX_INKS if max_inks is None else max_inks
    if isinstance(effective_max_inks, bool) or not (1 <= int(effective_max_inks) <= MAX_INKS_LIMIT):
        raise ValueError(
            f"max_inks must be between 1 and {MAX_INKS_LIMIT}, got {max_inks}"
        )
    effective_max_inks = int(effective_max_inks)
    if float(paper_tolerance) < 0.0:
        raise ValueError(f"paper_tolerance must be >= 0, got {paper_tolerance}")

    height, width = array.shape[:2]
    total_pixels = float(height * width)

    packed = (
        (array[:, :, 0].astype(np.int32) << 16)
        | (array[:, :, 1].astype(np.int32) << 8)
        | array[:, :, 2].astype(np.int32)
    )
    codes, inverse, counts = np.unique(packed, return_inverse=True, return_counts=True)
    index_map = inverse.reshape(height, width)

    colors_rgb = np.stack(
        [(codes >> 16) & 0xFF, (codes >> 8) & 0xFF, codes & 0xFF], axis=1
    ).astype(np.uint8)

    if include_paper:
        is_paper = np.zeros(len(codes), dtype=bool)
    else:
        colors_norm = colors_rgb.astype(np.float32) / 255.0
        paper_norm = np.asarray(paper_rgb, dtype=np.float32) / 255.0
        white_norm = np.ones(3, dtype=np.float32)
        diff_paper = colors_norm - paper_norm
        diff_white = colors_norm - white_norm
        dist_paper = np.sqrt(np.einsum("ij,ij->i", diff_paper, diff_paper))
        dist_white = np.sqrt(np.einsum("ij,ij->i", diff_white, diff_white))
        tol = float(paper_tolerance) + 1e-7
        is_paper = (dist_paper <= tol) | (dist_white <= tol)

    ink_color_indices = np.flatnonzero(~is_paper)
    if ink_color_indices.size == 0:
        return []

    ink_colors = colors_rgb[ink_color_indices]
    ink_counts = counts[ink_color_indices]

    # Map each unique colour id in `codes` to its final ink plate id (-1 = paper).
    code_to_plate = np.full(len(codes), -1, dtype=np.int32)
    if ink_colors.shape[0] > effective_max_inks:
        rep_colors, cluster_ids = _quantize_colors(ink_colors, ink_counts, effective_max_inks)
        code_to_plate[ink_color_indices] = cluster_ids
        plate_rgbs = [tuple(int(v) for v in row) for row in rep_colors]
    else:
        code_to_plate[ink_color_indices] = np.arange(ink_colors.shape[0], dtype=np.int32)
        plate_rgbs = [tuple(int(v) for v in row) for row in ink_colors]

    plate_map = code_to_plate[index_map]

    # Sort plates from lightest to darkest (real Risograph drum printing order).
    order = sorted(
        range(len(plate_rgbs)),
        key=lambda idx: (-_relative_luminance(plate_rgbs[idx]), plate_rgbs[idx]),
    )

    raw_masks: list[np.ndarray] = []
    sorted_rgbs: list[tuple[int, int, int]] = []
    for orig_idx in order:
        mask = np.where(plate_map == orig_idx, np.uint8(255), np.uint8(0))
        if np.count_nonzero(mask) == 0:
            continue
        raw_masks.append(mask)
        sorted_rgbs.append(plate_rgbs[orig_idx])

    if not raw_masks:
        return []

    # O(n) morphological trapping via suffix union of darker plates.
    if trapping > 0 and len(raw_masks) > 1:
        n_plates = len(raw_masks)
        trapped_masks: list[np.ndarray] = [raw_masks[-1]] * n_plates
        darker_union = raw_masks[-1] > 0
        for i in range(n_plates - 2, -1, -1):
            orig = raw_masks[i]
            dilated = _dilate_2d(orig, trapping)
            trapped_masks[i] = np.where(
                (orig > 0) | ((dilated > 0) & darker_union), np.uint8(255), np.uint8(0)
            )
            darker_union = darker_union | (orig > 0)
        final_masks = trapped_masks
    else:
        final_masks = raw_masks

    # Build SpotPlate list with unique human-readable Riso ink names.
    name_counts: dict[str, int] = {}
    plates: list[SpotPlate] = []
    for idx, (rgb, mask) in enumerate(zip(sorted_rgbs, final_masks, strict=True), start=1):
        base_name = nearest_riso_ink_name(rgb)
        seen = name_counts.get(base_name, 0) + 1
        name_counts[base_name] = seen
        name = base_name if seen == 1 else f"{base_name}_{seen}"
        coverage = float(np.count_nonzero(mask)) / total_pixels
        plates.append(
            SpotPlate(
                index=idx,
                name=name,
                hex_color=format_hex_color(rgb),
                rgb=rgb,
                coverage=coverage,
                mask=np.ascontiguousarray(mask, dtype=np.uint8),
            )
        )
    return plates


def preview_overprint_float(
    plates: Sequence[SpotPlate],
    *,
    paper_color: str = "#F7F4EA",
    ink_opacity: float = 0.85,
    shape: tuple[int, int] | None = None,
    mix_mode: str = "multiply",
) -> np.ndarray:
    """Float32 ``[0, 1]`` variant of :func:`preview_overprint` (no uint8 quantisation).

    Same parameters and same semantics, but the canvas is returned as float32 in [0, 1]
    so float pipelines (e.g. ``riso_print``) avoid the 8-bit banding of a uint8
    round-trip. With ``mix_mode="spectral"`` all plates are accumulated band by band
    through :func:`lattice.spectral.spectral_overprint_layers`, which bounds the peak
    memory of the spectral temporaries on large images.
    """
    paper_rgb = parse_hex_color(paper_color)
    opacity = float(ink_opacity)
    if not np.isfinite(opacity) or not (0.0 <= opacity <= 1.0):
        raise ValueError(f"ink_opacity must be in [0, 1], got {ink_opacity}")
    if not isinstance(mix_mode, str) or mix_mode not in MIX_MODES:
        raise ValueError(f"mix_mode must be one of {MIX_MODES}, got {mix_mode!r}")

    if plates:
        height, width = plates[0].mask.shape[:2]
        if shape is not None and (int(shape[0]), int(shape[1])) != (height, width):
            raise ValueError(f"shape {shape} does not match plate mask shape {(height, width)}")
    else:
        if shape is None:
            raise ValueError("shape is required when plates is empty")
        height, width = int(shape[0]), int(shape[1])
        if height <= 0 or width <= 0:
            raise ValueError("shape dimensions must be > 0")

    paper_float = np.asarray(paper_rgb, dtype=np.float32) / 255.0
    canvas = np.broadcast_to(paper_float[None, None, :], (height, width, 3)).copy()

    if mix_mode == "spectral":
        layers: list[tuple[np.ndarray, np.ndarray]] = []
        for plate in plates:
            if plate.mask.shape != (height, width):
                raise ValueError(
                    f"plate {plate.name!r} has shape {plate.mask.shape}, "
                    f"expected {(height, width)}"
                )
            alpha = (plate.mask.astype(np.float32) / 255.0) * np.float32(opacity)
            ink = np.asarray(plate.rgb, dtype=np.float32) / 255.0
            layers.append((ink, alpha))
        return spectral.spectral_overprint_layers(canvas, layers)

    for plate in plates:
        if plate.mask.shape != (height, width):
            raise ValueError(
                f"plate {plate.name!r} has shape {plate.mask.shape}, expected {(height, width)}"
            )
        alpha = (plate.mask.astype(np.float32) / 255.0) * np.float32(opacity)
        ink = np.asarray(plate.rgb, dtype=np.float32) / 255.0
        factor = 1.0 - alpha[:, :, None] + alpha[:, :, None] * ink[None, None, :]
        canvas *= factor

    return canvas


def preview_overprint(
    plates: Sequence[SpotPlate],
    *,
    paper_color: str = "#F7F4EA",
    ink_opacity: float = 0.85,
    shape: tuple[int, int] | None = None,
    mix_mode: str = "multiply",
) -> RGB8:
    """Simulate translucent Risograph inks overprinted onto a coloured paper stock.

    With the default ``mix_mode="multiply"`` a multiplicative transmittance model weighted
    by ``ink_opacity`` in ``[0, 1]`` is used:
    ``canvas = canvas * (1 - alpha + alpha * ink)`` where ``alpha = (mask / 255) * ink_opacity``.
    With ``mix_mode="spectral"`` the inks are instead accumulated in Kubelka-Munk K/S space
    (see :mod:`lattice.spectral`) on the ``paper_color`` stock, which reproduces physical
    overprints such as blue + yellow giving a luminous green. The result is quantised to
    RGB8; use :func:`preview_overprint_float` for the unquantised float32 canvas.
    """
    return color.to_rgb8(
        preview_overprint_float(
            plates,
            paper_color=paper_color,
            ink_opacity=ink_opacity,
            shape=shape,
            mix_mode=mix_mode,
        )
    )


def _mm_to_px(mm: float, dpi: int) -> int:
    """Convert a length in millimetres to whole pixels at dpi."""
    return int(round(mm / MM_PER_INCH * dpi))


def pad_bleed(work: np.ndarray, bleed: int, mode: str = "edge") -> np.ndarray:
    """Pad the two spatial axes of work by ``bleed`` pixels, edge-replicated or mirrored.

    ``"edge"`` replicates the border pixels outward. ``"mirror"`` reflects the image
    content (``np.pad`` mode ``"reflect"``), one axis at a time, falling back to
    ``"symmetric"`` on an axis of size 1 where a pure reflection is degenerate, so
    1x1 images and images narrower than the bleed still pad cleanly. A bleed larger
    than an axis simply tiles the reflection. The channel axis, when present, is
    never padded.
    """
    if bleed <= 0:
        return work
    if mode == "edge":
        pad = ((bleed, bleed), (bleed, bleed)) + ((0, 0),) * (work.ndim - 2)
        return np.pad(work, pad, mode="edge")
    if mode != "mirror":
        raise ValueError(f"bleed_mode must be one of {BLEED_MODES}, got {mode!r}")
    out = work
    for axis in (0, 1):
        pad = [(0, 0)] * work.ndim
        pad[axis] = (bleed, bleed)
        axis_mode = "symmetric" if work.shape[axis] == 1 else "reflect"
        out = np.pad(out, pad, mode=axis_mode)
    return out


# Backward-compatible alias: internal callers and tests still use the private name.
_pad_bleed = pad_bleed


def _draw_marks_rgba(canvas: np.ndarray, margin: int, bleed: int, dpi: int) -> None:
    """Draw the eight black crop marks in the RGBA margin, aligned with trim edges."""
    height, width = canvas.shape[:2]
    thick = max(1, _mm_to_px(MARK_THICKNESS_MM, dpi))
    top, left = margin + bleed, margin + bleed
    bottom, right = height - margin - bleed, width - margin - bleed
    for y in (top, bottom):
        canvas[y : y + thick, 0:margin] = (0, 0, 0, 255)
        canvas[y : y + thick, width - margin : width] = (0, 0, 0, 255)
    for x in (left, right):
        canvas[0:margin, x : x + thick] = (0, 0, 0, 255)
        canvas[height - margin : height, x : x + thick] = (0, 0, 0, 255)


def _draw_marks_plate(canvas: np.ndarray, margin: int, bleed: int, dpi: int) -> None:
    """Draw the eight full-ink (255) crop marks in the plate margin, aligned with trim."""
    height, width = canvas.shape[:2]
    thick = max(1, _mm_to_px(MARK_THICKNESS_MM, dpi))
    top, left = margin + bleed, margin + bleed
    bottom, right = height - margin - bleed, width - margin - bleed
    for y in (top, bottom):
        canvas[y : y + thick, 0:margin] = 255
        canvas[y : y + thick, width - margin : width] = 255
    for x in (left, right):
        canvas[0:margin, x : x + thick] = 255
        canvas[height - margin : height, x : x + thick] = 255


def _build_preview_canvas(
    preview_rgb: np.ndarray, bleed: int, margin: int, dpi: int, bleed_mode: str = "edge"
) -> np.ndarray:
    """Apply the bleed (edge-replicated or mirrored) and optional crop-mark margin."""
    work = _pad_bleed(preview_rgb, bleed, bleed_mode) if bleed else preview_rgb
    if not margin:
        return work
    height, width = work.shape[:2]
    canvas = np.zeros((height + 2 * margin, width + 2 * margin, 4), dtype=np.uint8)
    canvas[margin : margin + height, margin : margin + width, :3] = work
    canvas[margin : margin + height, margin : margin + width, 3] = 255
    _draw_marks_rgba(canvas, margin, bleed, dpi)
    return canvas


def _build_plate_canvas(
    mask: np.ndarray,
    bleed: int,
    margin: int,
    dpi: int,
    *,
    invert_stencil: bool,
    bleed_mode: str = "edge",
) -> np.ndarray:
    """Apply bleed, crop marks (in ink) and optional Riso stencil inversion to one plate."""
    work = _pad_bleed(mask, bleed, bleed_mode) if bleed else mask
    if margin:
        height, width = work.shape[:2]
        canvas = np.zeros((height + 2 * margin, width + 2 * margin), dtype=np.uint8)
        canvas[margin : margin + height, margin : margin + width] = work
        _draw_marks_plate(canvas, margin, bleed, dpi)
        work = canvas
    if invert_stencil:
        return np.ascontiguousarray(255 - work, dtype=np.uint8)
    return np.ascontiguousarray(work, dtype=np.uint8)


def _plate_canvas_to_pdf_page(canvas: np.ndarray) -> PILImage.Image:
    """Convert a binary (0/255) plate canvas to a lossless Pillow image for PDF output.

    Pillow compresses mode ``L`` images with lossy JPEG (``DCTDecode``) when saving
    PDFs. Using 1-bit mode ``1`` when ``libtiff`` is available (lossless CCITT Group 4)
    or 2-colour indexed mode ``P`` otherwise avoids any JPEG degradation on stencils
    and crop marks.
    """
    if PILFeatures.check("libtiff"):
        return PILImage.fromarray(canvas, mode="L").convert("1", dither=PILImage.Dither.NONE)
    indexed = PILImage.fromarray((canvas >= 128).astype(np.uint8), mode="P")
    indexed.putpalette([0, 0, 0, 255, 255, 255])
    return indexed


def export_riso(
    rgb8: RGB8,
    path: Path | str,
    *,
    dpi: int = 300,
    bleed_mm: float = 0.0,
    bleed_mode: str = "edge",
    crop_marks: bool = False,
    paper_color: str = "#FFFFFF",
    trapping_px: int = 0,
    ink_opacity: float = 0.85,
    max_inks: int | None = DEFAULT_MAX_INKS,
    include_paper: bool = False,
    pdf: bool = True,
    png_plates: bool = True,
    preview: bool = True,
    invert_stencil: bool = True,
    mix_mode: str = "multiply",
) -> RisoExportResult:
    """Separate ``rgb8`` into Riso spot plates and write PDF, plate PNGs and overprint preview.

    ``bleed_mode`` selects how the bleed ring is filled: ``"edge"`` (default) replicates
    the border pixels, ``"mirror"`` reflects the image content. ``mix_mode`` selects how
    the preview mixes stacked inks: ``"multiply"`` (default, classic transmittance) or
    ``"spectral"`` (Kubelka-Munk accumulation, see :mod:`lattice.spectral`). When ``rgb8``
    matches ``paper_color`` (or pure white when ``include_paper=False``) everywhere, zero
    ink plates are generated: no PDF or plate PNG is written, and the overprint preview
    (if enabled) renders the solid paper stock cleanly.
    """
    array = _validate_rgb8(rgb8)
    normalized_paper = validate_riso_options(
        dpi=dpi,
        bleed_mm=bleed_mm,
        bleed_mode=bleed_mode,
        paper_color=paper_color,
        trapping_px=trapping_px,
        ink_opacity=ink_opacity,
        max_inks=max_inks,
        pdf=pdf,
        png_plates=png_plates,
        preview=preview,
        mix_mode=mix_mode,
    )

    dpi_int = int(dpi)
    bleed = _mm_to_px(float(bleed_mm), dpi_int)
    margin = _mm_to_px(MARK_MM, dpi_int) if crop_marks else 0

    plates = separate_spot_plates(
        array,
        paper_color=normalized_paper,
        max_inks=max_inks,
        trapping_px=int(trapping_px),
        include_paper=include_paper,
    )

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    stem = target.stem

    written: list[Path] = []
    pdf_path: Path | None = None
    plate_paths: list[Path] = []
    preview_path: Path | None = None

    plate_canvases: list[np.ndarray] = []
    if plates and (pdf or png_plates):
        for plate in plates:
            plate_canvases.append(
                _build_plate_canvas(
                    plate.mask, bleed, margin, dpi_int, invert_stencil=invert_stencil,
                    bleed_mode=bleed_mode,
                )
            )

    if pdf and plate_canvases:
        pdf_pages = [_plate_canvas_to_pdf_page(canvas) for canvas in plate_canvases]
        pdf_target = (
            target if target.suffix.lower() == ".pdf" else target.with_name(f"{stem}_riso.pdf")
        )
        pdf_pages[0].save(
            pdf_target,
            format="PDF",
            save_all=True,
            append_images=pdf_pages[1:],
            resolution=float(dpi_int),
        )
        pdf_path = pdf_target
        written.append(pdf_target)

    if png_plates and plate_canvases:
        for plate, canvas in zip(plates, plate_canvases, strict=True):
            plate_target = target.with_name(f"{stem}_plate_{plate.index:02d}_{plate.name}.png")
            PILImage.fromarray(canvas, mode="L").save(
                plate_target, format="PNG", dpi=(dpi_int, dpi_int)
            )
            plate_paths.append(plate_target)
            written.append(plate_target)

    if preview:
        overprint = preview_overprint(
            plates,
            paper_color=normalized_paper,
            ink_opacity=float(ink_opacity),
            shape=(array.shape[0], array.shape[1]),
            mix_mode=mix_mode,
        )
        preview_canvas = _build_preview_canvas(overprint, bleed, margin, dpi_int, bleed_mode)
        preview_mode = "RGBA" if preview_canvas.shape[2] == 4 else "RGB"
        preview_target = target.with_name(f"{stem}_overprint.png")
        PILImage.fromarray(preview_canvas, mode=preview_mode).save(
            preview_target, format="PNG", dpi=(dpi_int, dpi_int)
        )
        preview_path = preview_target
        written.append(preview_target)

    return RisoExportResult(
        plates=plates,
        pdf_path=pdf_path,
        plate_paths=plate_paths,
        preview_path=preview_path,
        written=written,
        paper_color=normalized_paper,
        dpi=dpi_int,
    )


__all__ = [
    "BLEED_MODES",
    "DEFAULT_MAX_INKS",
    "DEFAULT_PAPER_TOLERANCE",
    "MARK_MM",
    "MARK_THICKNESS_MM",
    "MAX_INKS_LIMIT",
    "MIX_MODES",
    "MM_PER_INCH",
    "RISO_INKS",
    "RisoExportResult",
    "SpotPlate",
    "export_riso",
    "format_hex_color",
    "nearest_riso_ink_name",
    "pad_bleed",
    "parse_hex_color",
    "preview_overprint",
    "preview_overprint_float",
    "separate_spot_plates",
    "validate_riso_options",
]
