"""Generic export writers for the shared dialog: print PNG and animated GIF.

Pillow and numpy only, no application import and no external binary: the video
writer stays injectable because ffmpeg lives outside core (CONTRACT §20, §21).
The print layout is the contract one: the trim, an edge-replicated bleed and a
transparent margin holding the crop marks; separations are CMYK plates at full
black pullout, written as single-channel PNGs where 255 means full ink.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image as PILImage

from lattice import color
from lattice.effects.halftone import plates
from lattice.riso import BLEED_MODES, DEFAULT_MAX_INKS, export_riso, pad_bleed, parse_hex_color
from lattice.types import RGB8, RGBA8

MM_PER_INCH = 25.4
MARK_MM = 3.0
MARK_THICKNESS_MM = 0.25
SEPARATION_PULLOUT = 1.0
INKS = ("C", "M", "Y", "K")


def _mm_to_px(mm: float, dpi: int) -> int:
    """Convert a length in millimetres to whole pixels at dpi."""
    return int(round(mm / MM_PER_INCH * dpi))


def _mark(canvas: np.ndarray, top: int, left: int, height: int, width: int) -> None:
    """Paint one black crop mark onto the RGBA canvas."""
    canvas[top : top + height, left : left + width] = (0, 0, 0, 255)


def _draw_marks(canvas: np.ndarray, margin: int, bleed: int, dpi: int) -> None:
    """Draw the eight crop marks in the margin, aligned with the trim edges."""
    height, width = canvas.shape[:2]
    thick = max(1, _mm_to_px(MARK_THICKNESS_MM, dpi))
    top, left = margin + bleed, margin + bleed
    bottom, right = height - margin - bleed, width - margin - bleed
    for y in (top, bottom):
        _mark(canvas, y, 0, thick, margin)
        _mark(canvas, y, width - margin, thick, margin)
    for x in (left, right):
        _mark(canvas, 0, x, margin, thick)
        _mark(canvas, height - margin, x, margin, thick)


def _canvas(
    array: np.ndarray, bleed: int, margin: int, dpi: int, bleed_mode: str = "edge"
) -> np.ndarray:
    """Return the printable canvas: trim, then bleed, then the transparent margin.

    ``bleed_mode`` selects how the bleed ring is filled: ``"edge"`` (default) replicates
    the border pixels, ``"mirror"`` reflects the image content (see lattice.riso).
    """
    work = pad_bleed(array, bleed, bleed_mode) if bleed else array
    if not margin:
        return work
    height, width = work.shape[:2]
    canvas = np.zeros((height + 2 * margin, width + 2 * margin, 4), dtype=np.uint8)
    if work.shape[2] == 4:
        canvas[margin : margin + height, margin : margin + width, :] = work
    else:
        canvas[margin : margin + height, margin : margin + width, :3] = work
        canvas[margin : margin + height, margin : margin + width, 3] = 255
    _draw_marks(canvas, margin, bleed, dpi)
    return canvas


def _save(canvas: np.ndarray, path: Path, dpi: int) -> None:
    """Write the canvas as a PNG carrying dpi in its metadata."""
    mode = "RGBA" if canvas.shape[2] == 4 else "RGB"
    PILImage.fromarray(canvas, mode=mode).save(path, format="PNG", dpi=(dpi, dpi))


def _save_plate(plate: np.ndarray, path: Path, dpi: int) -> None:
    """Write one ink plate as a single-channel PNG where 255 is full ink."""
    data = np.clip(np.asarray(plate, dtype=np.float32) * 255.0, 0.0, 255.0).astype(np.uint8)
    PILImage.fromarray(data, mode="L").save(path, format="PNG", dpi=(dpi, dpi))


def _as_uint8_image(img8: RGB8 | RGBA8) -> np.ndarray:
    """Validate a uint8 (H, W, 3) or (H, W, 4) image and return it contiguous."""
    array = np.asarray(img8)
    if array.ndim != 3 or array.shape[2] not in (3, 4):
        raise ValueError(f"expected an (H, W, 3) or (H, W, 4) image, got shape {array.shape}")
    if array.dtype != np.uint8:
        if array.dtype.kind not in "iu":
            raise ValueError(f"expected a uint8 image, got dtype {array.dtype}")
        array = np.clip(array, 0, 255).astype(np.uint8)
    return np.ascontiguousarray(array)


def flatten_image8(img8: RGB8 | RGBA8, bg_hex: str) -> RGB8:
    """Composite a uint8 RGBA image over the solid colour bg_hex and return RGB8."""
    array = _as_uint8_image(img8)
    if array.shape[2] == 3:
        return array
    red, green, blue = parse_hex_color(bg_hex)
    background = (red / 255.0, green / 255.0, blue / 255.0)
    flat = color.flatten_rgba(array.astype(np.float32) / np.float32(255.0), background)
    return color.to_rgb8(flat)


def _export_image(img8: RGB8 | RGBA8, flatten_bg: str | None) -> np.ndarray:
    """Return the image to hand to Pillow, flattened when a background was requested."""
    array = _as_uint8_image(img8)
    if flatten_bg is not None:
        return flatten_image8(array, flatten_bg)
    return array


def _promote_rgba(img8: RGB8 | RGBA8) -> RGBA8:
    """Return img8 as RGBA, adding a fully opaque alpha plane to a 3-channel image."""
    array = _as_uint8_image(img8)
    if array.shape[2] == 4:
        return array
    alpha = np.full(array.shape[:2] + (1,), 255, dtype=np.uint8)
    return np.ascontiguousarray(np.concatenate([array, alpha], axis=2))


def write_png(img8: RGB8 | RGBA8, path: Path, *, flatten_bg: str | None = None) -> None:
    """Write a PNG: RGBA when the image has alpha, RGB when it does not."""
    color.to_pil_auto(_export_image(img8, flatten_bg)).save(Path(path), format="PNG")


def write_webp(
    img8: RGB8 | RGBA8,
    path: Path,
    *,
    lossless: bool = True,
    quality: int = 90,
    flatten_bg: str | None = None,
) -> None:
    """Write a WebP that keeps the alpha channel, or an opaque one when flattened."""
    color.to_pil_auto(_export_image(img8, flatten_bg)).save(
        Path(path),
        format="WEBP",
        lossless=bool(lossless),
        quality=int(quality),
    )


def write_apng(
    frames: list[RGB8 | RGBA8],
    path: Path,
    *,
    fps: int = 12,
    loop: int = 0,
    flatten_bg: str | None = None,
) -> None:
    """Write frames as an animated PNG (APNG), keeping alpha unless flattened.

    Disposal is NONE (0), like ``animation.export_apng``: in APNG, disposal 2 means
    PREVIOUS (restore the frame before the last one), not "clear to background" as in
    GIF, so it corrupts any animation with a moving hole or an alternating frame.
    Pillow delta-encodes the changed region of each frame with blend SOURCE, so every
    re-read frame is byte-identical to its input.
    """
    duration = _check_sequence(frames, fps)
    images = [
        color.to_pil_auto(_export_image(frame, flatten_bg)) for frame in frames
    ]
    images[0].save(
        Path(path),
        format="PNG",
        save_all=True,
        append_images=images[1:],
        duration=duration,
        loop=int(loop),
        disposal=0,
    )


def write_print(
    rgb8: RGB8 | RGBA8,
    path: Path,
    *,
    dpi: int = 300,
    bleed_mm: float = 0.0,
    bleed_mode: str = "edge",
    crop_marks: bool = False,
    separations: bool = False,
) -> list[Path]:
    """Write rgb8 as a print-ready PNG and return every file created, in write order.

    ``bleed_mode`` selects how the bleed ring is filled: ``"edge"`` (default) replicates
    the border pixels, ``"mirror"`` reflects the image content.
    """
    array = np.asarray(rgb8)
    if array.ndim != 3 or array.shape[2] not in (3, 4):
        raise ValueError(
            f"expected an (H, W, 3) or (H, W, 4) image, got shape {array.shape}"
        )
    if int(dpi) < 1:
        raise ValueError(f"dpi must be >= 1, got {dpi}")
    if float(bleed_mm) < 0.0:
        raise ValueError(f"bleed_mm must be >= 0, got {bleed_mm}")
    if bleed_mode not in BLEED_MODES:
        raise ValueError(f"bleed_mode must be one of {BLEED_MODES}, got {bleed_mode!r}")
    if array.shape[0] == 0 or array.shape[1] == 0:
        raise ValueError("cannot export an empty image")
    target = Path(path)
    bleed = _mm_to_px(float(bleed_mm), int(dpi))
    margin = _mm_to_px(MARK_MM, int(dpi)) if crop_marks else 0
    canvas = _canvas(array, bleed, margin, int(dpi), bleed_mode=bleed_mode)
    _save(canvas, target, int(dpi))
    written = [target]
    if separations:
        # CMYK separations are ink coverage: alpha is composited on white paper first.
        flat = flatten_image8(array, "#FFFFFF") if array.shape[2] == 4 else array
        work = np.ascontiguousarray(flat, dtype=np.float32) / 255.0
        for ink, plate in zip(INKS, plates(work, SEPARATION_PULLOUT), strict=True):
            plate_path = target.with_name(f"{target.stem}_{ink}.png")
            _save_plate(plate, plate_path, int(dpi))
            written.append(plate_path)
    return written


def _check_sequence(frames: list[RGB8 | RGBA8], fps: int) -> int:
    """Validate the sequence and return the frame duration in milliseconds."""
    if not frames:
        raise ValueError("cannot export an empty sequence")
    if int(fps) < 1:
        raise ValueError(f"fps must be >= 1, got {fps}")
    return int(round(1000.0 / int(fps)))


def _gif_rgba_frame(rgba8: np.ndarray) -> PILImage.Image:
    """Quantise one RGBA frame to a 255-colour palette plus transparent index 255."""
    array = _as_uint8_image(rgba8)
    alpha = array[:, :, 3]
    opaque = alpha >= 128
    rgb = np.array(array[:, :, :3], copy=True)
    if opaque.any():
        # Transparent pixels do not deserve a palette entry: give them an opaque pixel's
        # colour so median cut spends all 255 slots on colours that are actually visible.
        rgb[~opaque] = rgb[opaque][0]
    else:
        rgb[:, :] = 0
    base = PILImage.fromarray(np.ascontiguousarray(rgb), "RGB")
    quantised = base.quantize(
        colors=255, method=PILImage.Quantize.MEDIANCUT, dither=PILImage.Dither.NONE
    )
    indices = np.array(quantised, dtype=np.uint8, copy=True)
    indices[~opaque] = 255
    palette = list(quantised.getpalette() or [])
    palette = (palette + [0, 0, 0] * 256)[: 256 * 3]
    palette[255 * 3 : 255 * 3 + 3] = [0, 0, 0]
    frame = PILImage.fromarray(indices, "P")
    frame.putpalette(palette)
    return frame


def write_gif(
    frames: list[RGB8 | RGBA8],
    path: Path,
    *,
    fps: int = 12,
    loop: int = 0,
    flatten_bg: str | None = None,
) -> None:
    """Write frames to path as an animated GIF, transparent when the frames carry alpha."""
    duration = _check_sequence(frames, fps)
    if flatten_bg is not None:
        images = [
            color.to_pil_auto(flatten_image8(frame, flatten_bg)) for frame in frames
        ]
        images[0].save(
            Path(path),
            format="GIF",
            save_all=True,
            append_images=images[1:],
            duration=duration,
            loop=int(loop),
            optimize=False,
        )
        return
    if any(np.asarray(frame).ndim == 3 and np.asarray(frame).shape[2] == 4 for frame in frames):
        images = [_gif_rgba_frame(_promote_rgba(frame)) for frame in frames]
        images[0].save(
            Path(path),
            format="GIF",
            save_all=True,
            append_images=images[1:],
            duration=duration,
            loop=int(loop),
            optimize=False,
            disposal=2,
            transparency=255,
        )
        return
    images = [
        PILImage.fromarray(_as_uint8_image(frame), mode="RGB") for frame in frames
    ]
    images[0].save(
        Path(path),
        format="GIF",
        save_all=True,
        append_images=images[1:],
        duration=duration,
        loop=int(loop),
        optimize=False,
    )


def write_riso(
    rgb8: RGB8,
    path: Path,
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
) -> list[Path]:
    """Write rgb8 as Risograph spot-colour separations and return every file created.

    ``mix_mode`` selects how the overprint preview mixes stacked inks: ``"multiply"``
    (default, classic transmittance) or ``"spectral"`` (Kubelka-Munk, see lattice.riso).
    """
    return export_riso(
        rgb8,
        path,
        dpi=dpi,
        bleed_mm=bleed_mm,
        bleed_mode=bleed_mode,
        crop_marks=crop_marks,
        paper_color=paper_color,
        trapping_px=trapping_px,
        ink_opacity=ink_opacity,
        max_inks=max_inks,
        include_paper=include_paper,
        pdf=pdf,
        png_plates=png_plates,
        preview=preview,
        invert_stencil=invert_stencil,
        mix_mode=mix_mode,
    ).written


__all__ = [
    "flatten_image8",
    "write_apng",
    "write_gif",
    "write_png",
    "write_print",
    "write_riso",
    "write_webp",
]
