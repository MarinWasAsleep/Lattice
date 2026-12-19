"""Asynchronous thumbnail engine for the Looks drawer.

The drawer shows one small render per look, computed on the *current* source image. A
thumbnail is a real pipeline pass: the look's own preset is loaded, its spatial parameters
are scaled to the miniature with a readability floor (a 2 px dither cell, a 7 px glyph
cell), and the result is an exact ``(height, width, 3)`` uint8 array.

Rendering never touches the GUI thread. ``LookThumbnailService`` owns a private
``QThreadPool`` (two threads) and hands each request to a ``QRunnable``. The worker builds
a ``QImage``, never a ``QPixmap``: a pixmap may only be created on the GUI thread. Results
are keyed by ``(revision, look_id, mtime, dpr)`` and kept in RAM only; no thumbnail is ever
written to disk. A generation counter discards a result whose source changed while it was
rendering.
"""

from __future__ import annotations

import logging
import math
from dataclasses import replace
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image as PILImage
from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal
from PySide6.QtGui import QImage

import lattice.dither  # noqa: F401  (registers every algorithm)
import lattice.effects  # noqa: F401  (registers every effect)
import lattice.renderers  # noqa: F401  (registers every cell renderer)
from lattice import color
from lattice.pipeline import PipelineSpec, render
from lattice.renderers import get_renderer
from lattice.ui.looks_catalog import LookEntry, load_look_spec

LOGGER = logging.getLogger(__name__)

THUMB_WIDTH = 124
THUMB_HEIGHT = 93
DEFAULT_DPR = 1.0
MAX_SWATCHES = 5
DITHER_MIN_PIXEL_SIZE = 2
GLYPH_MIN_CELL = 7
BITMASK_MIN_CELL = 4
GLITCH_MIN_PX_SCALE = 0.35
BITMASK_RENDERERS = frozenset({"braille", "quadrant", "sextant", "half_block"})
SOURCE_MAX_SIDE = 512
THUMB_BACKGROUND = "#2a2a30"
POOL_SIZE = 2
JOIN_MS = 5000
DEFAULT_SOURCE = Path(__file__).resolve().parents[2] / "docs" / "00-source.jpg"


def render_look_thumbnail_rgb8(
    source: np.ndarray | None,
    look_path: Path,
    width: int = THUMB_WIDTH,
    height: int = THUMB_HEIGHT,
    dpr: float = DEFAULT_DPR,
) -> np.ndarray:
    """Render one look on a centred crop of source and return an exact RGB8 thumbnail.

    ``source`` is any (H, W, 3) array, float in [0, 1] or uint8; ``None`` uses
    ``docs/00-source.jpg`` when present, otherwise a cached synthetic gradient with enough
    structure to tell the looks apart. ``dpr`` multiplies both dimensions, so the returned
    array is exactly ``(round(height * dpr), round(width * dpr), 3)``.
    """
    logical_w, logical_h = int(width), int(height)
    if logical_w < 1 or logical_h < 1:
        raise ValueError(f"thumbnail size must be positive, got {width}x{height}")
    if not math.isfinite(float(dpr)) or dpr <= 0.0:
        raise ValueError(f"dpr must be a positive finite number, got {dpr!r}")
    physical_w = int(round(logical_w * float(dpr)))
    physical_h = int(round(logical_h * float(dpr)))

    original = _source_rgb8(source)
    source_h, source_w = original.shape[:2]
    small = _fit_rgb8(original, physical_w, physical_h)
    mode, spec, _ = load_look_spec(Path(look_path))
    ratio = physical_w / source_w
    effective_scale = max(ratio, GLITCH_MIN_PX_SCALE) if mode == "glitch" else ratio
    adapted = _adapt_spec(spec, mode, effective_scale)
    frame = render(_float_image(small), adapted, px_scale=effective_scale)
    rgb = np.ascontiguousarray(np.asarray(frame, dtype=np.uint8))
    if rgb.ndim == 3 and rgb.shape[2] == 4:
        # A transparent renderer would otherwise reach _fit_rgb8 as RGBA: flatten it on
        # the neutral drawer background, the miniature is always an opaque RGB swatch.
        rgb = color.to_rgb8(
            color.flatten_rgba(
                rgb.astype(np.float32) / np.float32(255.0),
                tuple(
                    int(THUMB_BACKGROUND[i : i + 2], 16) / 255.0 for i in (1, 3, 5)
                ),
            )
        )
    if rgb.shape != (physical_h, physical_w, 3):
        rgb = _fit_rgb8(rgb, physical_w, physical_h)
    return np.ascontiguousarray(rgb, dtype=np.uint8)


def extract_swatches_from_rgb8(rgb: np.ndarray, count: int = MAX_SWATCHES) -> tuple[str, ...]:
    """Return up to count representative #RRGGBB colours of an RGB8 thumbnail.

    Continuous Glitch looks declare no palette; their swatches are read back from the
    rendered miniature instead. The image is median-cut quantised, so the returned order is
    by decreasing area of the dominant colours.
    """
    wanted = max(0, min(int(count), 256))
    array = np.asarray(rgb)
    if wanted == 0 or array.ndim != 3 or array.shape[2] < 3 or array.size == 0:
        return ()
    pixels = np.ascontiguousarray(array[..., :3], dtype=np.uint8)
    image = PILImage.fromarray(pixels, "RGB")
    image.thumbnail((64, 64))
    quantized = image.quantize(colors=wanted, method=PILImage.Quantize.MEDIANCUT)
    palette = quantized.getpalette() or []
    colours = quantized.getcolors(maxcolors=image.width * image.height + 1) or []
    ordered = [index for _, index in sorted(colours, reverse=True)]
    result: list[str] = []
    for index in ordered:
        offset = int(index) * 3
        if offset + 3 > len(palette):
            continue
        colour = "#{:02X}{:02X}{:02X}".format(*palette[offset:offset + 3])
        if colour not in result:
            result.append(colour)
        if len(result) == wanted:
            break
    return tuple(result)


class LookThumbnailService(QObject):
    """Render look thumbnails on a private pool and deliver QImages to the GUI thread."""

    thumbnail_ready = Signal(str, int, object, object)
    thumbnail_failed = Signal(str, int, str)

    def __init__(self, parent: QObject | None = None, *, threads: int = POOL_SIZE) -> None:
        super().__init__(parent)
        self._pool = QThreadPool()
        self._pool.setMaxThreadCount(max(1, int(threads)))
        self._generation = 0
        self._revision = 0
        self._dpr = DEFAULT_DPR
        self._source: np.ndarray | None = None
        self._cache: dict[tuple, tuple[QImage, tuple[str, ...]]] = {}
        self._pending: dict[str, tuple] = {}
        self._runnables: dict[tuple, _ThumbnailRunnable] = {}
        self._entries: dict[str, LookEntry] = {}

    def set_source(
        self, image: np.ndarray | None, revision: int, dpr: float = DEFAULT_DPR,
    ) -> None:
        """Install the current source and invalidate every in-flight thumbnail."""
        if not math.isfinite(float(dpr)) or float(dpr) <= 0.0:
            raise ValueError(f"dpr must be a positive finite number, got {dpr!r}")
        self._source = None if image is None else np.array(image, copy=True)
        self._revision = int(revision)
        self._dpr = float(dpr)
        self._generation += 1
        self._pending.clear()
        # Drop the queued runnables too, not only the running ones: a source change
        # makes every thumbnail still waiting in the pool obsolete at once.
        self._pool.clear()
        stale = [key for key in self._cache if key[0] != self._revision or key[3] != self._dpr]
        for key in stale:
            del self._cache[key]

    def get_cached(self, look_id: str) -> QImage | None:
        """Return the RAM-cached QImage of look_id for the current revision, or None."""
        entry = self._entries.get(look_id)
        if entry is None:
            return None
        cached = self._cache.get(self._key(entry))
        return cached[0] if cached is not None else None

    def request(self, entry: LookEntry, priority: int = 0) -> None:
        """Queue one thumbnail; a cached or already-running request is not repeated."""
        self._entries[entry.id] = entry
        key = self._key(entry)
        cached = self._cache.get(key)
        if cached is not None:
            self.thumbnail_ready.emit(entry.id, self._generation, cached[0], cached[1])
            return
        if self._pending.get(entry.id) == key:
            return
        self._pending[entry.id] = key
        signals = _WorkerSignals()
        signals.ready.connect(self._on_ready)
        signals.failed.connect(self._on_failed)
        runnable = _ThumbnailRunnable(
            look_id=entry.id,
            generation=self._generation,
            key=key,
            source=self._source,
            look_path=entry.path,
            width=THUMB_WIDTH,
            height=THUMB_HEIGHT,
            dpr=self._dpr,
            swatches=entry.swatches,
            signals=signals,
        )
        self._runnables[key] = runnable
        self._pool.start(runnable, int(priority))

    def clear_pending(self) -> None:
        """Forget queued results by bumping the generation; running tasks finish silently."""
        self._generation += 1
        self._pending.clear()
        self._pool.clear()

    def shutdown(self) -> None:
        """Discard pending work, wait for the pool and release the cache."""
        self.clear_pending()
        finished = self._pool.waitForDone(JOIN_MS)
        self._cache.clear()
        self._pending.clear()
        if finished:
            self._runnables.clear()

    def _key(self, entry: LookEntry) -> tuple:
        """Return the RAM cache key of one entry at the current revision and dpr."""
        try:
            mtime = entry.path.stat().st_mtime_ns
        except OSError:
            mtime = 0
        return (self._revision, entry.id, int(mtime), round(self._dpr, 4))

    def _on_ready(
        self, look_id: str, generation: int, key: tuple, image: object, swatches: object,
    ) -> None:
        """Cache and forward a finished thumbnail; this slot runs on the GUI thread."""
        self._runnables.pop(key, None)
        if self._pending.get(look_id) == key:
            del self._pending[look_id]
        if generation != self._generation:
            return
        if not isinstance(image, QImage) or image.isNull():
            return
        found = tuple(str(colour) for colour in swatches) if swatches else ()
        self._cache[key] = (image, found)
        self.thumbnail_ready.emit(look_id, generation, image, found)

    def _on_failed(self, look_id: str, generation: int, key: tuple, message: str) -> None:
        """Drop a failed request; one broken look never stops the drawer."""
        self._runnables.pop(key, None)
        if self._pending.get(look_id) == key:
            del self._pending[look_id]
        if generation == self._generation:
            self.thumbnail_failed.emit(look_id, generation, message)


class _WorkerSignals(QObject):
    """Signals owned by a runnable, emitted from the pool thread."""

    ready = Signal(str, int, object, object, object)
    failed = Signal(str, int, object, str)


class _ThumbnailRunnable(QRunnable):
    """One thumbnail job: render, encode a QImage, emit; never touches a widget."""

    def __init__(
        self,
        *,
        look_id: str,
        generation: int,
        key: tuple,
        source: np.ndarray | None,
        look_path: Path,
        width: int,
        height: int,
        dpr: float,
        swatches: tuple[str, ...],
        signals: _WorkerSignals,
    ) -> None:
        super().__init__()
        self._look_id = look_id
        self._generation = generation
        self._key = key
        self._source = source
        self._look_path = look_path
        self._width = width
        self._height = height
        self._dpr = dpr
        self._swatches = swatches
        self._signals = signals

    def run(self) -> None:
        """Render the look, then emit either the QImage or the failure message."""
        try:
            rgb = render_look_thumbnail_rgb8(
                self._source, self._look_path, self._width, self._height, self._dpr,
            )
            image = _qimage(rgb)
            swatches = self._swatches or extract_swatches_from_rgb8(rgb)
        except Exception as exc:  # noqa: BLE001 - one broken look must not crash the app
            LOGGER.exception("look %s failed to render a thumbnail", self._look_id)
            self._signals.failed.emit(self._look_id, self._generation, self._key, str(exc))
            return
        self._signals.ready.emit(
            self._look_id, self._generation, self._key, image, swatches,
        )


def _qimage(rgb: np.ndarray) -> QImage:
    """Return a QImage copy of an RGB8 array; a copy owns its bytes across threads."""
    array = np.ascontiguousarray(rgb, dtype=np.uint8)
    height, width = array.shape[:2]
    buffer = array.tobytes()
    image = QImage(buffer, width, height, width * 3, QImage.Format.Format_RGB888)
    return image.copy()


def _adapt_spec(spec: PipelineSpec, mode: str, ratio: float) -> PipelineSpec:
    """Return a copy of spec scaled to the miniature, with a stable seed and legible cells.

    ``ratio`` is the width of the miniature over the source width. The pipeline itself
    multiplies ``pixel_size`` by that ratio while rendering, so the stored value is raised
    just enough that the *rendered* cell still meets the floor.
    """
    safe_ratio = max(float(ratio), 1e-6)
    adapted = replace(spec, seed=0)
    if mode == "glyph":
        aspect = _renderer_aspect(adapted.renderer)
        floor = BITMASK_MIN_CELL if adapted.renderer in BITMASK_RENDERERS else GLYPH_MIN_CELL
        needed = max(1, math.ceil(floor / max(aspect, 1e-6)))
        adapted.pixel_size = max(
            int(adapted.pixel_size), int(math.ceil(needed / safe_ratio)),
        )
    elif mode == "dither" and int(adapted.pixel_size) > 1:
        adapted.pixel_size = max(
            int(adapted.pixel_size),
            int(math.ceil(DITHER_MIN_PIXEL_SIZE / safe_ratio)),
        )
    return adapted


def _renderer_aspect(name: str) -> float:
    """Return the cell aspect of a renderer, falling back to a monospace ratio."""
    try:
        aspect = float(get_renderer(name).cell_aspect())
    except (KeyError, TypeError, ValueError):
        return 0.5
    return aspect if aspect > 0.0 else 0.5


def _fit_rgb8(rgb: np.ndarray, width: int, height: int) -> np.ndarray:
    """Centre-crop rgb to width:height, then resize bilinearly to exactly width x height."""
    array = np.ascontiguousarray(rgb[..., :3], dtype=np.uint8)
    source_h, source_w = array.shape[:2]
    if source_h < 1 or source_w < 1:
        raise ValueError("cannot crop an empty image")
    target_ratio = width / height
    if source_w / source_h > target_ratio:
        crop_w = max(1, int(round(source_h * target_ratio)))
        left = max(0, (source_w - crop_w) // 2)
        array = array[:, left:left + crop_w]
    elif source_w / source_h < target_ratio:
        crop_h = max(1, int(round(source_w / target_ratio)))
        top = max(0, (source_h - crop_h) // 2)
        array = array[top:top + crop_h]
    image = PILImage.fromarray(array, "RGB").resize(
        (width, height), PILImage.Resampling.BILINEAR,
    )
    return np.ascontiguousarray(np.asarray(image, dtype=np.uint8))


def _source_rgb8(source: np.ndarray | None) -> np.ndarray:
    """Return source as a contiguous uint8 RGB array, compositing alpha over white."""
    if source is None:
        return _default_source_rgb8().copy()
    array = np.asarray(source)
    if array.ndim == 2:
        array = np.repeat(array[..., None], 3, axis=2)
    if array.ndim != 3 or array.shape[2] not in (3, 4):
        raise ValueError(f"expected an (H, W, 3) image, got shape {array.shape}")
    if array.shape[2] == 4:
        alpha = array[..., 3:4].astype(np.float32)
        if alpha.max() > 1.0:
            alpha = alpha / 255.0
        rgb = array[..., :3].astype(np.float32)
        if rgb.max() > 1.0:
            rgb = rgb / 255.0
        array = np.clip(rgb * alpha + (1.0 - alpha), 0.0, 1.0) * 255.0
    if array.dtype != np.uint8:
        work = np.asarray(array, dtype=np.float32)
        if work.size and float(np.nanmax(work)) <= 1.0:
            work = work * 255.0
        array = np.clip(np.rint(work), 0, 255).astype(np.uint8)
    return np.ascontiguousarray(array[..., :3], dtype=np.uint8)


def _float_image(rgb8: np.ndarray) -> np.ndarray:
    """Convert an RGB8 array to the float32 [0, 1] image the pipeline expects."""
    return color.to_float(PILImage.fromarray(rgb8, "RGB"))


def _default_source_rgb8() -> np.ndarray:
    """Return the default reference photo, or a cached synthetic gradient."""
    if DEFAULT_SOURCE.is_file():
        try:
            mtime = DEFAULT_SOURCE.stat().st_mtime_ns
        except OSError:
            mtime = 0
        return _load_photo(DEFAULT_SOURCE, int(mtime))
    return _synthetic_source()


@lru_cache(maxsize=1)
def _load_photo(path: Path, mtime_ns: int) -> np.ndarray:
    """Read and cache the default photo, keyed by path and modification time."""
    with PILImage.open(path) as image:
        return np.ascontiguousarray(np.asarray(image.convert("RGB"), dtype=np.uint8))


@lru_cache(maxsize=1)
def _synthetic_source() -> np.ndarray:
    """Return a deterministic, structured RGB8 image for the headless thumbnail case."""
    width, height = 256, 192
    y, x = np.mgrid[0:height, 0:width]
    u = x / max(1, width - 1)
    v = y / max(1, height - 1)
    rgb = np.empty((height, width, 3), dtype=np.float32)
    rgb[..., 0] = 30.0 + 210.0 * u
    rgb[..., 1] = 40.0 + 170.0 * (1.0 - v)
    rgb[..., 2] = 60.0 + 150.0 * np.clip(1.0 - np.abs(u - 0.35) * 2.0, 0.0, 1.0)
    disc = (u - 0.62) ** 2 + (v - 0.45) ** 2 < 0.055
    rgb[disc] = (245.0, 232.0, 198.0)
    stripe = (u - v > 0.18) & (u - v < 0.30)
    rgb[stripe] = (196.0, 32.0, 38.0)
    rgb[height // 8: height // 3, width // 12: width // 4] = (18.0, 22.0, 48.0)
    return np.ascontiguousarray(np.clip(rgb, 0.0, 255.0).astype(np.uint8))


__all__ = [
    "DEFAULT_DPR",
    "DITHER_MIN_PIXEL_SIZE",
    "GLYPH_MIN_CELL",
    "LookThumbnailService",
    "THUMB_HEIGHT",
    "THUMB_WIDTH",
    "extract_swatches_from_rgb8",
    "render_look_thumbnail_rgb8",
]
