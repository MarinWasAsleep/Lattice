"""Unified studio render path and worker: one pipeline for Dither, Glyph and Raw.

The three base modes share their post-effect stack, masks and per-module seed streams. This
module renders that combination in one place so the preview, the export, Bake and the CLI
cannot disagree about what "the image" means:

* with no mask and no stream the shared pipeline owns the whole spec;
* otherwise the base mode renders first (its own algorithm, palette and renderer) and the
  post-effects are applied here, one stream per stack position, exactly as
  ``lattice.modes.glitch.document`` does.

``StudioWorker`` is the QObject that runs that function off the GUI thread: progressive
previews at 256 and 1024 px, a 120 ms debounce, one :class:`PipelineCache`, and the optional
PhotoCraft bridge calls.
"""

from __future__ import annotations

import copy
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass, field

import numpy as np
from PySide6.QtCore import QObject, QTimer, Signal, Slot

import lattice.effects  # noqa: F401  (registers every effect the stack may name)
from lattice import bridge_hosts, color
from lattice.blend import compose_effect
from lattice.bridge import DEFAULT_LAYER_NAME
from lattice.bridge.photocraft import (
    BridgeError,
    installed_photocraft_version,
    version_status,
)
from lattice.cache import PipelineCache
from lattice.i18n import tr
from lattice.modes.glitch.document import fit_mask
from lattice.pipeline import PipelineSpec, render, scale_px_params
from lattice.registry import get_effect, resolve_params
from lattice.seed import SeedController, module_seed
from lattice.types import RGB8, RGBA8, Image
from lattice.ui.bridge import ConnectionProbe
from lattice.ui.worker import (
    CONNECTION_INTERVAL_MS,
    DEBOUNCE_MS,
    MAX_SOURCE_SIDE,
    NO_CLIENT_MESSAGE,
    PREVIEW_CACHE_ENTRIES,
    PREVIEW_CACHE_MAX_BYTES,
    PREVIEW_STAGES,
    UNKNOWN,
    UNTESTED,
    PreviewResult,
    RenderResult,
    _downscale_strips,
    oversize_message,
    proxy_factor,
)

LOGGER = logging.getLogger(__name__)

NO_SOURCE = "Load an image before rendering."
SHORTCUT_NAME = "PhotoCraft (Lattice Studio)"
HOST_TITLES = {"photocraft": "PhotoCraft", "designcraft": "DesignCraft"}
DESIGNCRAFT_SHORTCUT = "DesignCraft (Lattice Studio)"
HOST_MESSAGES: dict[str, dict[str, str]] = {
    "photocraft": {
        "rendering": "Rendering for PhotoCraft…",
        "sending": "Sending the render to PhotoCraft…",
        "send_failed": "Cannot send the render to PhotoCraft: {error}",
        "fetching": "Fetching the image from PhotoCraft…",
        "get_failed": "Cannot get the image from PhotoCraft: {error}",
        "no_client": NO_CLIENT_MESSAGE,
    },
    "designcraft": {
        "rendering": "Rendering for DesignCraft…",
        "sending": "Sending the render to DesignCraft…",
        "send_failed": "Cannot send the render to DesignCraft: {error}",
        "fetching": "Fetching the image from DesignCraft…",
        "get_failed": "Cannot get the image from DesignCraft: {error}",
        "no_client": "DesignCraft is not reachable. Start it from the {shortcut} shortcut.",
    },
}


def _host_message(host: str, kind: str, **kwargs: object) -> str:
    """Return the translated bridge status or error message of host."""
    messages = HOST_MESSAGES.get(host)
    if messages is None:
        title = HOST_TITLES.get(host, host)
        templates = {
            "rendering": "Rendering for {host}…",
            "sending": "Sending the render to {host}…",
            "send_failed": "Cannot send the render to {host}: {error}",
            "fetching": "Fetching the image from {host}…",
            "get_failed": "Cannot get the image from {host}: {error}",
            "no_client": NO_CLIENT_MESSAGE,
        }
        return tr(templates[kind], host=title, **kwargs)
    return tr(messages[kind], **kwargs)


@dataclass
class StudioRenderContext:
    """The session side of one studio render: masks, mask planes, streams and their seed.

    ``mask_ids`` is one entry per post-effect position (``None`` when unmasked), ``masks``
    holds the planes keyed by mask id, and ``streams`` carries one seed per position. ``seed``
    is the spec seed the streams were derived from, so a spec whose seed moved is never
    answered from a stale snapshot.
    """

    mask_ids: tuple[str | None, ...] = ()
    masks: Mapping[str, Image] = field(default_factory=dict)
    streams: tuple[int, ...] = ()
    seed: int | None = None


def _module_rng(
    position: int, spec: PipelineSpec, context: StudioRenderContext,
    controller: SeedController,
) -> np.random.Generator:
    """Return the generator of one stack position, matching the Glitch stream rule."""
    frame_streams = tuple(getattr(spec, "streams", ()) or ())
    if frame_streams:
        return np.random.default_rng(frame_streams[position % len(frame_streams)])
    if context.seed is not None and int(spec.seed) != int(context.seed):
        return np.random.default_rng(module_seed(int(spec.seed), position))
    if position < len(context.streams):
        return np.random.default_rng(context.streams[position])
    return controller.rng(position)


def _spec_has_transparent_bg(spec: PipelineSpec) -> bool:
    """Return True when spec's renderer style asks for a transparent background.

    Both ``bg`` and ``background`` are honoured, and an eight-digit hex colour whose
    alpha byte is below ``ff`` counts as transparent too.
    """
    style = getattr(spec, "renderer_style", None) or {}
    for key in ("bg", "background"):
        value = style.get(key)
        if value is None:
            continue
        text = str(value).strip().lower()
        if text == "transparent":
            return True
        digits = text[1:] if text.startswith("#") else text
        if len(digits) == 8:
            try:
                if int(digits[6:8], 16) < 255:
                    return True
            except ValueError:
                continue
    return False


def render_studio_rgb8(
    image: Image,
    spec: PipelineSpec,
    *,
    context: StudioRenderContext | None = None,
    cache: PipelineCache | None = None,
    px_scale: float = 1.0,
    preserve_alpha: bool | None = None,
) -> RGB8 | RGBA8:
    """Render one studio pipeline, applying the shared post-effects with masks and streams."""
    want_alpha = (
        bool(preserve_alpha)
        if preserve_alpha is not None
        else (color.is_rgba(image) or _spec_has_transparent_bg(spec))
    )
    if context is None or (not any(context.mask_ids) and not context.streams):
        return render(
            image, spec, cache=cache, px_scale=px_scale, preserve_alpha=want_alpha
        )
    base_spec = copy.deepcopy(spec)
    base_spec.post_effects = []
    base = render(
        image, base_spec, cache=cache, px_scale=px_scale, preserve_alpha=want_alpha
    )
    rgba = color.is_rgba(base)
    work = np.ascontiguousarray(base.astype(np.float32) / np.float32(255.0), dtype=np.float32)
    controller = SeedController(spec.seed)
    for position, instance in enumerate(spec.post_effects):
        if not instance.enabled:
            continue
        info = get_effect(instance.effect_id)
        resolved = resolve_params(info.params, instance.params, strict=False)
        params = scale_px_params(info.params, resolved, px_scale)
        rng = _module_rng(position, spec, context, controller)
        before = work
        out = np.ascontiguousarray(
            np.clip(info.fn(work, params, rng), 0.0, 1.0), dtype=np.float32
        )
        mask_id = context.mask_ids[position] if position < len(context.mask_ids) else None
        plane = None
        if mask_id is not None:
            if mask_id not in context.masks:
                raise ValueError(f"mask {mask_id!r} is not in the context")
            plane = fit_mask(context.masks[mask_id], work.shape[:2])
        # Same composition as lattice.modes.glitch.document and pipeline._apply_effects:
        # opacity, blend mode and mask weight the effect over its input in one call.
        work = compose_effect(
            before,
            out,
            opacity=instance.opacity,
            blend_mode=instance.blend_mode,
            mask_plane=plane,
        )
    return color.to_rgba8(work) if rgba else color.to_rgb8(work)


class StudioWorker(QObject):
    """Progressive previews and full renders of the unified studio, plus the bridge calls."""

    preview_ready = Signal(object)
    image_ready = Signal(object)
    send_finished = Signal(int)
    send_finished_for = Signal(str, int)
    failed = Signal(str)
    progress = Signal(str)
    connection_state = Signal(str)
    version_status_ready = Signal(str, object)
    bake_ready = Signal(object)
    bake_failed = Signal(str)

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        bridge: bool = False,
        layer_name: str = DEFAULT_LAYER_NAME,
        shortcut_name: str = SHORTCUT_NAME,
    ) -> None:
        """Create the worker; with bridge=True it also probes and talks to PhotoCraft."""
        super().__init__(parent)
        self._bridge = bridge
        self._layer_name = layer_name
        self._shortcut_name = shortcut_name
        self._host_shortcuts = {
            "photocraft": shortcut_name,
            "designcraft": DESIGNCRAFT_SHORTCUT,
        }
        self.probe: ConnectionProbe | None = ConnectionProbe(parent=self) if bridge else None
        if self.probe is not None:
            self.probe.state_changed.connect(self.connection_state)
        self._source: Image | None = None
        self._context = StudioRenderContext()
        self._proxies: dict[int, tuple[Image, RGB8 | RGBA8]] = {}
        self._cache = PipelineCache(
            max_entries=PREVIEW_CACHE_ENTRIES,
            max_bytes=PREVIEW_CACHE_MAX_BYTES,
        )
        self._spec: PipelineSpec | None = None
        self._job = 0
        self._pending_job = 0
        self._debounce: QTimer | None = None
        self._connection: QTimer | None = None

    @Slot()
    def start(self) -> None:
        """Create the timers inside the worker thread and run the startup bridge checks."""
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(DEBOUNCE_MS)
        self._debounce.timeout.connect(self._render_preview)
        if self._bridge:
            self._connection = QTimer(self)
            self._connection.setInterval(CONNECTION_INTERVAL_MS)
            self._connection.timeout.connect(self.check_connection)
            self._connection.start()
            self.check_connection()
            self.check_version()

    def stop_probing(self) -> None:
        """Stop the connection probe; called from the GUI thread before shutdown."""
        if self.probe is not None:
            self.probe.stop()

    @Slot(object)
    def set_source(self, image: Image | None) -> None:
        """Adopt image as the pipeline source, refusing sources above MAX_SOURCE_SIDE."""
        if image is not None:
            message = oversize_message(np.shape(image))
            if message is not None:
                self.failed.emit(message)
                return
        self._proxies.clear()
        self._cache.clear()
        self._source = None if image is None else np.ascontiguousarray(image, dtype=np.float32)

    @Slot(object)
    def set_context(self, context: StudioRenderContext) -> None:
        """Adopt the mask/stream snapshot the next preview must honour."""
        self._context = context

    def source(self) -> Image | None:
        """Return the adopted source image, or None when none is loaded."""
        return self._source

    def cache(self) -> PipelineCache:
        """Return the pipeline cache owned by this worker."""
        return self._cache

    @Slot(object)
    def request_preview(self, spec: PipelineSpec) -> None:
        """Store spec and restart the debounce; only the last spec is rendered."""
        self._spec = spec
        self._job += 1
        self._pending_job = self._job
        if self._debounce is not None:
            self._debounce.start()

    @Slot(object, object)
    def request_bake(self, spec: PipelineSpec, context: StudioRenderContext) -> None:
        """Render spec at full resolution in the worker thread and emit the baked RGB8.

        The preview debounce is stopped and its pending job superseded while the bake
        runs, so the GUI thread never waits on, or races with, a full-resolution render.
        """
        if self._debounce is not None:
            self._debounce.stop()
        self._job += 1
        self._pending_job = self._job
        source = self._source
        if source is None:
            self.bake_failed.emit(tr(NO_SOURCE))
            return
        try:
            rendered = render_studio_rgb8(source, spec, context=context, px_scale=1.0)
        except Exception as exc:  # noqa: BLE001 - a failed bake must not kill the worker
            LOGGER.exception("bake failed")
            # No "Bake failed:" prefix here: the window already wraps the message in
            # "Cannot bake: ...", a doubled prefix would read "Cannot bake: Bake failed:".
            self.bake_failed.emit(str(exc))
            return
        self.bake_ready.emit(rendered)

    @Slot(object)
    def request_send(self, spec: PipelineSpec) -> None:
        """Render spec at full resolution and place it as a new PhotoCraft layer."""
        self.send_to_host("photocraft", spec)

    @Slot(object)
    def request_send_designcraft(self, spec: PipelineSpec) -> None:
        """Render spec at full resolution and place it as a new DesignCraft object."""
        self.send_to_host("designcraft", spec)

    def send_to_host(self, host: str, spec: PipelineSpec) -> None:
        """Render spec and place the image in the chosen ArtCraft host."""
        self.progress.emit(_host_message(host, "rendering"))
        result = self._render_full(spec)
        if result is None:
            return
        client = self._client(host)
        if client is None:
            return
        self.progress.emit(_host_message(host, "sending"))
        try:
            layer = client.place_as_layer(color.to_pil_auto(result.image), self._layer_name)
        except BridgeError as exc:
            self.failed.emit(_host_message(host, "send_failed", error=str(exc)))
            return
        self.send_finished.emit(int(layer))
        self.send_finished_for.emit(host, int(layer))

    @Slot()
    def request_get(self) -> None:
        """Fetch the visible PhotoCraft document and emit it as a float32 image."""
        self.get_from_host("photocraft")

    @Slot()
    def request_get_designcraft(self) -> None:
        """Fetch the DesignCraft document and emit it as a float32 image."""
        self.get_from_host("designcraft")

    def get_from_host(self, host: str) -> None:
        """Fetch the visible document of host and emit it as a float32 image."""
        client = self._client(host)
        if client is None:
            return
        self.progress.emit(_host_message(host, "fetching"))
        try:
            image = client.render_document()
        except BridgeError as exc:
            self.failed.emit(_host_message(host, "get_failed", error=str(exc)))
            return
        self.image_ready.emit(color.to_float_auto(image))

    @Slot()
    def check_connection(self) -> None:
        """Refresh the PhotoCraft connection state with one discover() call."""
        if self.probe is not None:
            self.probe.check()

    @Slot()
    def check_version(self) -> None:
        """Emit the version status, with the installed version when it is untested."""
        try:
            status = version_status()
        except Exception:  # noqa: BLE001 - a version probe must never break the worker
            LOGGER.exception("version_status failed")
            status = UNKNOWN
        installed = None
        if status == UNTESTED:
            installed = installed_photocraft_version()
        self.version_status_ready.emit(status, installed)

    def _proxy_for(self, max_side: int) -> tuple[Image, RGB8 | RGBA8]:
        """Return the cached (float32 proxy, uint8 proxy) of the source at max_side."""
        cached = self._proxies.get(max_side)
        if cached is None:
            source = self._source
            if source is None:
                raise ValueError("no source image")
            proxy = _downscale_strips(source, proxy_factor(source, max_side))
            if color.is_rgba(proxy):
                cached = (proxy, color.to_rgba8(proxy))
            else:
                cached = (proxy, color.to_rgb8(proxy))
            self._proxies[max_side] = cached
        return cached

    def _render_preview(self) -> None:
        """Render the latest spec through the preview stages, dropping superseded jobs."""
        spec, source = self._spec, self._source
        if spec is None or source is None:
            return
        job = self._pending_job
        if job != self._job:
            LOGGER.debug("dropping superseded preview job %d", job)
            return
        previous: tuple[int, int] | None = None
        for max_side in PREVIEW_STAGES:
            if job != self._job:
                LOGGER.debug("dropping superseded preview job %d", job)
                return
            started = time.perf_counter()
            try:
                proxy, original = self._proxy_for(max_side)
                scale = 1.0 / proxy_factor(source, max_side)
                rgb8 = render_studio_rgb8(
                    proxy, spec, context=self._context, cache=self._cache, px_scale=scale
                )
            except Exception as exc:  # noqa: BLE001 - report any render failure to the user
                self.failed.emit(tr("Render failed: {error}", error=str(exc)))
                return
            if rgb8.shape == previous:
                continue
            previous = rgb8.shape
            seconds = time.perf_counter() - started
            self.preview_ready.emit(PreviewResult(job, rgb8, original, seconds, max_side))

    def _render_full(self, spec: PipelineSpec) -> RenderResult | None:
        """Render spec at full resolution, emitting failed and returning None on error."""
        source = self._source
        if source is None:
            self.failed.emit(tr(NO_SOURCE))
            return None
        started = time.perf_counter()
        try:
            rgb8 = render_studio_rgb8(source, spec, context=self._context)
        except Exception as exc:  # noqa: BLE001 - report any render failure to the user
            self.failed.emit(tr("Render failed: {error}", error=str(exc)))
            return None
        return RenderResult(self._job, rgb8, time.perf_counter() - started)

    def _client(self, host: str = "photocraft"):
        """Return a connected ArtCraft client for host, or emit a failure and return None."""
        client = bridge_hosts.discover(host)
        if client is None:
            title = HOST_TITLES.get(host, host)
            shortcut = self._host_shortcuts.get(host, title)
            self.failed.emit(_host_message(host, "no_client", shortcut=shortcut))
        return client


__all__ = [
    "MAX_SOURCE_SIDE",
    "StudioRenderContext",
    "StudioWorker",
    "render_studio_rgb8",
]
