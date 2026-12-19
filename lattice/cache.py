"""Two-stage LRU cache for the render pipeline (prepare and quantise stages)."""

from __future__ import annotations

import hashlib
import json
import math
import threading
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

from lattice.cell import RenderStyle
from lattice.types import Image

if TYPE_CHECKING:
    from lattice.pipeline import PaletteSpec, PipelineSpec

DEFAULT_MAX_ENTRIES = 8
DEFAULT_MAX_BYTES = 256 * 1024 * 1024


@dataclass(slots=True)
class _PrepareEntry:
    """Stored Level 1 (prepare) payload with its LRU sequence number."""

    image: Image
    target: tuple[int, int]
    seq: int = 0

    @property
    def nbytes(self) -> int:
        """Byte size of the stored float32 working image."""
        return int(self.image.nbytes)


@dataclass(slots=True)
class _QuantiseEntry:
    """Stored Level 2 (quantise) payload with renderer identity and LRU sequence number."""

    frame: Image
    target: tuple[int, int]
    renderer: object | None
    seq: int = 0

    @property
    def nbytes(self) -> int:
        """Byte size of the stored float32 rendered frame."""
        return int(self.frame.nbytes)


def array_fingerprint(array: np.ndarray) -> tuple[tuple[int, ...], str, bytes]:
    """Return a content-based (shape, dtype, sha256 digest) fingerprint for array."""
    contiguous = np.ascontiguousarray(array)
    if contiguous.size == 0:
        digest = hashlib.sha256(b"").digest()
    else:
        digest = hashlib.sha256(memoryview(contiguous).cast("B")).digest()
    return (contiguous.shape, contiguous.dtype.str, digest)


def _freeze_float(value: float) -> tuple[str, float | None]:
    """Normalise a float for deterministic key hashing, handling NaN and -0.0."""
    number = float(value)
    if math.isnan(number):
        return ("nan", None)
    return ("float", 0.0 if number == 0.0 else number)


def _freeze(value: object) -> object:
    """Convert a nested parameter value into a deterministic, hashable key fragment."""
    if value is None:
        return ("none", None)
    if isinstance(value, bool | np.bool_):
        return ("bool", bool(value))
    if isinstance(value, int | np.integer):
        return ("int", int(value))
    if isinstance(value, float | np.floating):
        return _freeze_float(float(value))
    if isinstance(value, str):
        return ("str", value)
    if isinstance(value, bytes | bytearray):
        return ("bytes", bytes(value))
    if isinstance(value, np.ndarray):
        return ("ndarray", array_fingerprint(value))
    if isinstance(value, Mapping):
        items = sorted(
            ((_freeze(key), _freeze(val)) for key, val in value.items()),
            key=lambda pair: repr(pair[0]),
        )
        return ("dict", tuple(items))
    if isinstance(value, list):
        return ("list", tuple(_freeze(item) for item in value))
    if isinstance(value, tuple):
        return ("tuple", tuple(_freeze(item) for item in value))
    if isinstance(value, set | frozenset):
        items = sorted((_freeze(item) for item in value), key=repr)
        return ("set", tuple(items))
    return ("other", type(value).__qualname__, repr(value))


def _palette_spec_key(spec: PaletteSpec | None) -> tuple:
    """Build a hashable key for a PaletteSpec using only fields relevant to its source."""
    if spec is None:
        return ("none", None)
    order = tuple(spec.order)
    if spec.source == "builtin":
        return ("spec", "builtin", spec.name, order)
    if spec.source == "custom":
        return ("spec", "custom", tuple(spec.colors), order)
    if spec.source == "extracted":
        return (
            "spec",
            "extracted",
            int(spec.extract_k),
            spec.extract_method,
            tuple(spec.locked),
            order,
        )
    return ("spec", spec.source, order)


def prepare_key(src: np.ndarray, spec: PipelineSpec, max_side: int | None,
                px_scale: float = 1.0, *, has_alpha: bool | None = None) -> tuple:
    """Build the Level 1 cache key covering source pixels, max_side, px_scale and steps 1 to 5.

    ``px_scale`` rescales the "px" effect params and pre_blur, so two previews of the same
    pixels at different scales must never share an entry.

    ``spec.seed`` is included only when at least one ``pre_effect`` is enabled, so
    re-rolling the seed for post-effects alone keeps both Level 1 and Level 2 hot.

    ``has_alpha`` is an explicit alpha-mode signal, inferred from ``src`` when None.
    ``array_fingerprint`` already covers the shape and the bytes, so an RGB and an RGBA
    source always get distinct keys; the flag keeps the mode explicit for callers that
    hold pixel data without a stable shape of their own.
    """
    pre_effects = tuple(
        (
            instance.effect_id,
            _freeze(instance.params),
            _freeze_float(instance.opacity),
            str(instance.blend_mode),
        )
        for instance in spec.pre_effects
        if instance.enabled
    )
    effective_seed = int(spec.seed) if pre_effects else None
    alpha_flag = bool(src.ndim == 3 and src.shape[2] == 4) if has_alpha is None else bool(has_alpha)
    return (
        array_fingerprint(src),
        alpha_flag,
        None if max_side is None else int(max_side),
        _freeze_float(px_scale),
        pre_effects,
        effective_seed,
        bool(spec.auto_levels),
        _freeze_float(spec.brightness),
        _freeze_float(spec.contrast),
        _freeze_float(spec.gamma),
        _freeze_float(spec.saturation),
        _freeze_float(spec.pre_blur),
        # Lot P0.4 pre-treatment fields: steps 1 to 5 apply them in _adjust, so they
        # belong to this key. bw_mixer is normalised to a tuple of three floats, so a
        # list-valued spec and a tuple-valued one never miss each other.
        _freeze_float(spec.black_point),
        _freeze_float(spec.white_point),
        _freeze(tuple(float(w) for w in spec.bw_mixer))
        if spec.bw_mixer is not None
        else ("none", None),
    )


def quantise_key(
    prep_key: tuple,
    spec: PipelineSpec,
    *,
    palette: np.ndarray | None = None,
    renderer_name: str | None = None,
    style: RenderStyle | None = None,
    preserve_alpha: bool = False,
) -> tuple:
    """Build the Level 2 cache key covering steps 6 to 11 before post_effects.

    ``preserve_alpha`` records whether the quantise stage keeps the alpha channel, so
    a transparent and an opaque render of the same prepared pixels never share an entry.
    ``alpha_mode`` and ``alpha_threshold`` reshape the alpha plane before the dithering
    kernels see it, so changing either one must invalidate this level - but only when
    the render actually carries alpha (preserve_alpha, or a prepare key whose source was
    RGBA): in pure RGB mode they cannot change the output, so the key stays constant and
    avoids useless recalculations.
    """
    if palette is not None:
        pal_key: tuple = ("explicit", array_fingerprint(palette))
    else:
        pal_key = _palette_spec_key(spec.palette)
    effective_renderer = spec.renderer if renderer_name is None else renderer_name
    effective_style = RenderStyle(options=spec.renderer_style) if style is None else style
    style_key = json.dumps(effective_style.options, sort_keys=True, separators=(",", ":"))
    has_alpha = bool(preserve_alpha) or (len(prep_key) > 1 and bool(prep_key[1]))
    alpha_key: tuple | None = (
        (str(spec.alpha_mode), _freeze_float(spec.alpha_threshold)) if has_alpha else None
    )
    # Lot P0.4: the (kL, kC, kH) CIEDE2000 weights reach the quantise stage only on the
    # lab2000 metric, as a frozen tuple so the key is deterministic whatever container
    # the spec carries; on every other metric they cannot change the output, so the
    # key fragment is None.
    if spec.color_metric == "lab2000":
        lab_weights_key = _freeze(tuple(float(w) for w in spec.lab2000_weights))
    else:
        lab_weights_key = None
    return (
        prep_key,
        pal_key,
        bool(spec.fit_palette),
        str(spec.color_metric),
        int(spec.pixel_size),
        spec.algorithm_id,
        _freeze(spec.algorithm_params),
        effective_renderer,
        style_key,
        bool(preserve_alpha),
        alpha_key,
        lab_weights_key,
    )


class PipelineCache:
    """Thread-safe LRU cache for intermediate render pipeline outputs.

    Memoises two stages:
    - Level 1 (prepare): output of steps 1 to 5 and target shape.
    - Level 2 (quantise): output of steps 6 to 11 before post_effects, target shape
      and a strong reference to the renderer object so re-registered renderers under
      the same name never produce a false hit.

    Bounds:
    - ``max_entries`` caps the number of stored entries per stage (each stage holds
      at most ``max_entries`` items).
    - ``max_bytes`` (when not ``None``) caps the combined ``nbytes`` of all stored
      float32 buffers across both stages. When inserting an entry would exceed
      ``max_bytes``, the globally least recently used entries across both stages are
      evicted until the budget is respected. An individual buffer larger than
      ``max_bytes`` is skipped cleanly without error.

    Stored arrays are private read-only float32 copies; getters return fresh writeable
    copies so downstream effects or algorithms can never corrupt cached buffers.
    """

    def __init__(
        self,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        max_bytes: int | None = DEFAULT_MAX_BYTES,
    ) -> None:
        if max_entries < 1:
            raise ValueError(f"max_entries must be >= 1, got {max_entries}")
        if max_bytes is not None and max_bytes < 1:
            raise ValueError(f"max_bytes must be >= 1, got {max_bytes}")
        self._max_entries = int(max_entries)
        self._max_bytes = None if max_bytes is None else int(max_bytes)
        self._lock = threading.RLock()
        self._prepare: OrderedDict[tuple, _PrepareEntry] = OrderedDict()
        self._quantise: OrderedDict[tuple, _QuantiseEntry] = OrderedDict()
        self._bytes_used = 0
        self._seq = 0
        self._prepare_hits = 0
        self._prepare_misses = 0
        self._quantise_hits = 0
        self._quantise_misses = 0

    @property
    def max_entries(self) -> int:
        """Maximum number of cached entries retained per stage."""
        return self._max_entries

    @property
    def max_bytes(self) -> int | None:
        """Maximum combined byte size of stored buffers across both stages, or None."""
        return self._max_bytes

    @property
    def bytes_used(self) -> int:
        """Current combined byte size of all stored buffers across both stages."""
        with self._lock:
            return self._bytes_used

    @property
    def prepare_hits(self) -> int:
        """Number of Level 1 (prepare) cache hits."""
        with self._lock:
            return self._prepare_hits

    @property
    def prepare_misses(self) -> int:
        """Number of Level 1 (prepare) cache misses."""
        with self._lock:
            return self._prepare_misses

    @property
    def quantise_hits(self) -> int:
        """Number of Level 2 (quantise) cache hits."""
        with self._lock:
            return self._quantise_hits

    @property
    def quantise_misses(self) -> int:
        """Number of Level 2 (quantise) cache misses."""
        with self._lock:
            return self._quantise_misses

    @property
    def hits(self) -> int:
        """Total cache hits across both pipeline stages."""
        with self._lock:
            return self._prepare_hits + self._quantise_hits

    @property
    def misses(self) -> int:
        """Total cache misses across both pipeline stages."""
        with self._lock:
            return self._prepare_misses + self._quantise_misses

    @property
    def prepare_size(self) -> int:
        """Current number of entries stored in the Level 1 (prepare) cache."""
        with self._lock:
            return len(self._prepare)

    @property
    def quantise_size(self) -> int:
        """Current number of entries stored in the Level 2 (quantise) cache."""
        with self._lock:
            return len(self._quantise)

    def __len__(self) -> int:
        """Return total cached entries across both stages."""
        with self._lock:
            return len(self._prepare) + len(self._quantise)

    def clear(self) -> None:
        """Drop all cached entries and reset byte usage and hit/miss counters."""
        with self._lock:
            self._prepare.clear()
            self._quantise.clear()
            self._bytes_used = 0
            self._seq = 0
            self._prepare_hits = 0
            self._prepare_misses = 0
            self._quantise_hits = 0
            self._quantise_misses = 0

    def get_prepare(self, key: tuple) -> tuple[Image, tuple[int, int]] | None:
        """Return a writeable copy of the cached Level 1 result, or None on miss."""
        with self._lock:
            entry = self._prepare.get(key)
            if entry is None:
                self._prepare_misses += 1
                return None
            self._seq += 1
            entry.seq = self._seq
            self._prepare.move_to_end(key)
            self._prepare_hits += 1
            image, target = entry.image, entry.target
        return image.copy(), target

    def put_prepare(self, key: tuple, image: Image, target: tuple[int, int]) -> None:
        """Store a private read-only copy of a Level 1 result with LRU eviction."""
        stored = np.array(image, dtype=np.float32, copy=True, order="C")
        stored.flags.writeable = False
        shape = (int(target[0]), int(target[1]))
        self._store_entry(self._prepare, key, _PrepareEntry(stored, shape))

    def touch_prepare(self, key: tuple) -> None:
        """Refresh LRU recency of a Level 1 key without changing hit/miss counters."""
        with self._lock:
            entry = self._prepare.get(key)
            if entry is not None:
                self._seq += 1
                entry.seq = self._seq
                self._prepare.move_to_end(key)

    def get_quantise(
        self, key: tuple, *, renderer: object | None = None
    ) -> tuple[Image, tuple[int, int]] | None:
        """Return a writeable copy of the cached Level 2 result, or None on miss.

        When ``renderer`` is supplied, the cached entry must match it by object
        identity (``entry.renderer is renderer``); otherwise the stale entry is
        evicted and treated as a miss.
        """
        with self._lock:
            entry = self._quantise.get(key)
            if entry is None:
                self._quantise_misses += 1
                return None
            if renderer is not None and entry.renderer is not renderer:
                removed = self._quantise.pop(key)
                self._bytes_used -= removed.nbytes
                self._quantise_misses += 1
                return None
            self._seq += 1
            entry.seq = self._seq
            self._quantise.move_to_end(key)
            self._quantise_hits += 1
            frame, target = entry.frame, entry.target
        return frame.copy(), target

    def put_quantise(
        self,
        key: tuple,
        frame: Image,
        target: tuple[int, int],
        *,
        renderer: object | None = None,
    ) -> None:
        """Store a private read-only copy of a Level 2 result with LRU eviction."""
        stored = np.array(frame, dtype=np.float32, copy=True, order="C")
        stored.flags.writeable = False
        shape = (int(target[0]), int(target[1]))
        self._store_entry(self._quantise, key, _QuantiseEntry(stored, shape, renderer))

    def _store_entry(
        self,
        store: OrderedDict[tuple, _PrepareEntry] | OrderedDict[tuple, _QuantiseEntry],
        key: tuple,
        entry: _PrepareEntry | _QuantiseEntry,
    ) -> None:
        """Insert entry into store while enforcing max_entries and max_bytes."""
        needed = entry.nbytes
        with self._lock:
            existing = store.pop(key, None)
            if existing is not None:
                self._bytes_used -= existing.nbytes
            if self._max_bytes is not None and needed > self._max_bytes:
                return
            self._seq += 1
            entry.seq = self._seq
            store[key] = entry  # type: ignore[assignment]
            self._bytes_used += needed
            while len(store) > self._max_entries:
                _, evicted = store.popitem(last=False)
                self._bytes_used -= evicted.nbytes
            while self._max_bytes is not None and self._bytes_used > self._max_bytes:
                if not self._evict_oldest_lru():
                    break

    def _evict_oldest_lru(self) -> bool:
        """Evict the globally least recently used entry across both stages."""
        prep_head = next(iter(self._prepare.items()), None)
        quant_head = next(iter(self._quantise.items()), None)
        if prep_head is None and quant_head is None:
            return False
        if quant_head is None or (prep_head is not None and prep_head[1].seq <= quant_head[1].seq):
            _, evicted = self._prepare.popitem(last=False)
        else:
            _, evicted = self._quantise.popitem(last=False)
        self._bytes_used -= evicted.nbytes
        return True
