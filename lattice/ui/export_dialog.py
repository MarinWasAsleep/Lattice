"""Shared full-resolution export dialog: PNG, SVG, print and GIF/video sequence.

The Dither product review blocker was that the advanced export ran on the
1024 px preview proxy. This dialog fixes that contract: it owns the render. It
is handed the source image and the pipeline spec, renders the pipeline at FULL
resolution (no ``max_side``) on export, and only then writes the file. The
render callable, the frame sequence, the loop renderer, the SVG exporter, the
video writer (ffmpeg lives outside core) and ``tr`` are injectable, so every
application reuses this one dialog and core never imports an application.
"""

from __future__ import annotations

import inspect
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np
from PySide6.QtCore import QObject, QSettings, QThread, Signal, Slot
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from lattice import axes
from lattice.pipeline import PipelineSpec, render
from lattice.renderers import get_renderer
from lattice.riso import DEFAULT_MAX_INKS, MAX_INKS_LIMIT, parse_hex_color
from lattice.svg_plotter import VALID_UNITS
from lattice.types import RGB8, RGBA8, Image
from lattice.ui.export_writers import (
    flatten_image8,
    write_apng,
    write_gif,
    write_png,
    write_print,
    write_riso,
    write_webp,
)
from lattice.ui.svg import write_svg

EXPORT_DIR_KEY = "export_dir"
# The format picked in the inspector, so Export opens on it.
EXPORT_FORMAT_KEY = "export_format"
REPORT_SEPARATOR = "\n"
FORMATS: tuple[str, ...] = ("png", "webp", "apng", "svg", "print", "riso", "gif", "video")
ANIMATED_FORMATS: tuple[str, ...] = ("apng", "gif", "video")
RASTER_FORMATS: tuple[str, ...] = ("png", "webp", "apng", "gif")
FORMAT_LABELS = {
    "png": "PNG",
    "webp": "WebP",
    "apng": "Animated PNG",
    "svg": "SVG",
    "print": "Print PNG",
    "riso": "Risograph (Spot)",
    "gif": "Animated GIF",
    "video": "Video",
}
FORMAT_SUFFIX = {
    "png": ".png",
    "webp": ".webp",
    "apng": ".png",
    "svg": ".svg",
    "print": ".png",
    "riso": ".pdf",
    "gif": ".gif",
    "video": ".mp4",
}
FORMAT_FILTER = {
    "png": "PNG images (*.png);;All files (*)",
    "webp": "WebP images (*.webp);;All files (*)",
    "apng": "Animated PNG (*.png);;All files (*)",
    "svg": "SVG images (*.svg);;All files (*)",
    "print": "PNG images (*.png);;All files (*)",
    "riso": "Risograph PDF (*.pdf);;PNG images (*.png);;All files (*)",
    "gif": "Animated GIF (*.gif);;All files (*)",
    "video": "Video (*.mp4 *.mkv *.webm);;All files (*)",
}
DEFAULT_CELL = 1
DEFAULT_DPI = 300
DEFAULT_BLEED_MM = 0.0
BLEED_MODE_OPTIONS: tuple[tuple[str, str], ...] = (("Edge", "edge"), ("Mirror", "mirror"))
DEFAULT_BLEED_MODE = "edge"
DEFAULT_PAPER_COLOR = "#FFFFFF"
DEFAULT_TRAPPING_PX = 0
DEFAULT_INK_OPACITY = 0.85
DEFAULT_FPS = 12
DEFAULT_LOOP = 0
DEFAULT_FLATTEN_COLOR = "#FFFFFF"
DEFAULT_PATH_NAME = "export"
DEFAULT_LOOP_FRAMES = 8
MAX_LOOP_FRAMES = 240
DEFAULT_LOOP_AXIS = "seed"
AXIS_LABELS = {
    "seed": "Seed",
    "offset": "Offset",
    "iterations": "Iterations",
    "param": "Param",
}
MAX_CELL = 64
MAX_DPI = 1200
MAX_BLEED_MM = 50.0
MAX_TRAPPING_PX = 10
MIN_INK_OPACITY = 0.1
MAX_INK_OPACITY = 1.0
MAX_FPS = 60
MAX_LOOP = 100
SVG_UNITS: tuple[str, ...] = ("px", "mm", "cm", "in", "pt")
SVG_ROUTE_LABELS = {
    "plotter": "Automatic (plotter)",
    "text": "Automatic (text)",
    "pixels": "Automatic (pixels)",
}
EXPORT_STOP_MS = 5000
COMPAT_WAIT_DEFAULT_S = 1.0
COMPAT_WAIT_CUSTOM_S = 0.05
PAPER_PRESETS: tuple[tuple[str, str], ...] = (
    ("White (#FFFFFF)", "#FFFFFF"),
    ("Cream (#F7F4EA)", "#F7F4EA"),
    ("Kraft (#D7BE9A)", "#D7BE9A"),
    ("Custom", ""),
)
RENDER = Callable[[PipelineSpec], RGB8 | RGBA8]
LOOP_RENDER = Callable[[int, str, int], list[RGB8 | RGBA8]]
SVG_EXPORTER = Callable[[PipelineSpec, Path, dict], list[Path]]


def _has_active_post_effects(spec: PipelineSpec) -> bool:
    """Return True when at least one enabled post-effect rasterises the result."""
    return any(bool(instance.enabled) for instance in spec.post_effects)


def svg_route_for_spec(spec: PipelineSpec) -> str:
    """Return the smart SVG route for spec: plotter, text or pixels."""
    if _has_active_post_effects(spec) or spec.algorithm_id is None or spec.palette is None:
        return "pixels"
    if spec.renderer == "plotter":
        return "plotter"
    try:
        renderer = get_renderer(spec.renderer)
    except KeyError:
        return "pixels"
    if spec.renderer in {"placed", "stroke", "plotter"}:
        return "pixels"
    if callable(getattr(renderer, "layout", None)):
        return "text"
    return "pixels"


class VideoWriter(Protocol):
    """Writes a frame sequence through an external encoder, like the app's export_video."""

    def __call__(self, frames: list[RGB8], path: Path, *, fps: int = 12) -> bool:
        """Write frames to path at fps; return False, never raise, when unavailable."""
        ...


class Translate(Protocol):
    """Translates one UI key and formats it with kwargs, like an application's tr."""

    def __call__(self, key: str, **kwargs: object) -> str:
        """Return the translated, formatted text of key."""
        ...


def _default_tr(key: str, **kwargs: object) -> str:
    """Return key formatted with kwargs: the app-agnostic fallback translation."""
    return key.format(**kwargs)


class ExportError(Exception):
    """An export that could not be written: no output path, or a render failure."""


class _ExportCancelled(Exception):
    """Internal signal that a cooperative cancellation stopped the export."""


@dataclass(frozen=True)
class _ExportRequest:
    """Immutable snapshot of the dialog options, safe to execute on a worker thread."""

    kind: str
    target: Path
    spec: PipelineSpec
    frames: tuple[RGB8 | RGBA8, ...]
    render_full: RENDER
    loop_frames: LOOP_RENDER | None
    loop_count: int
    loop_axis: str
    legacy_glitch: bool
    video_writer: VideoWriter | None
    svg_exporter: SVG_EXPORTER | None
    flatten_bg: str | None
    cell: int
    background: str | None
    stroke_width: float
    unit: str
    vpype: bool
    dpi: int
    bleed: float
    bleed_mode: str
    crop_marks: bool
    separations: bool
    riso_dpi: int
    riso_bleed: float
    riso_bleed_mode: str
    riso_crop_marks: bool
    riso_paper_color: str
    riso_trapping: int
    riso_opacity: float
    riso_max_inks: int
    riso_pdf: bool
    riso_plates: bool
    riso_preview: bool
    gif_fps: int
    gif_loop: int
    video_fps: int
    riso_mix_mode: str = "multiply"


def _check_cancel(cancelled: Callable[[], bool] | None) -> None:
    """Raise the internal cancellation signal when cancelled() says to stop."""
    if cancelled is not None and cancelled():
        raise _ExportCancelled()


def _call_loop_frames(
    loop_frames: LOOP_RENDER,
    count: int,
    axis: str,
    step: int,
    cancelled: Callable[[], bool] | None,
) -> list[RGB8 | RGBA8]:
    """Call loop_frames with cancel_check when its signature accepts it."""
    try:
        parameters = inspect.signature(loop_frames).parameters
    except (TypeError, ValueError):
        parameters = {}
    accepts_cancel = "cancel_check" in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )
    if accepts_cancel:
        return loop_frames(count, axis, step, cancel_check=cancelled)
    return loop_frames(count, axis, step)


def _write_core_animation(
    kind: str,
    frames: list[RGB8 | RGBA8],
    target: Path,
    fps: int,
    loop: int,
    flatten_bg: str | None,
) -> None:
    """Write GIF or APNG through the core animation writers used by Glitch."""
    import lattice.animation as animation

    out_frames = (
        [flatten_image8(frame, flatten_bg) for frame in frames]
        if flatten_bg is not None
        else frames
    )
    writer = animation.export_gif if kind == "gif" else animation.export_apng
    writer(out_frames, target, fps=fps, loop=loop)


def _write_video_request(
    frames: list[RGB8 | RGBA8],
    target: Path,
    request: _ExportRequest,
    tr: Translate,
    cancelled: Callable[[], bool] | None,
) -> list[Path]:
    """Encode frames through the injected video writer, flattening alpha to RGB."""
    if request.video_writer is None:
        raise ExportError(tr("No video writer available."))
    background = request.flatten_bg or DEFAULT_FLATTEN_COLOR
    rgb_frames: list[RGB8] = []
    for frame in frames:
        array = np.asarray(frame)
        if array.ndim == 3 and array.shape[2] == 4:
            rgb_frames.append(flatten_image8(frame, background))
        else:
            rgb_frames.append(frame)
    _check_cancel(cancelled)
    if not request.video_writer(rgb_frames, target, fps=request.video_fps):
        reason = tr("No ffmpeg available.")
        raise ExportError(
            tr("Cannot write {path}: {error}", path=target.name, error=reason)
        )
    return [target]


def _frames_for_request(
    request: _ExportRequest,
    tr: Translate,
    cancelled: Callable[[], bool] | None,
) -> list[RGB8 | RGBA8]:
    """Return the injected frames, a rendered loop, or one full-resolution render."""
    _check_cancel(cancelled)
    if request.kind in ANIMATED_FORMATS:
        if request.frames:
            return list(request.frames)
        if request.legacy_glitch and request.loop_frames is None:
            raise ExportError(tr("No loop renderer available."))
        if request.loop_frames is not None:
            try:
                frames = _call_loop_frames(
                    request.loop_frames,
                    int(request.loop_count),
                    str(request.loop_axis),
                    1,
                    cancelled,
                )
            except ValueError as exc:
                raise ExportError(str(exc)) from exc
            _check_cancel(cancelled)
            return list(frames)
    _check_cancel(cancelled)
    return [request.render_full(request.spec)]


def _write_request(
    request: _ExportRequest,
    frames: list[RGB8 | RGBA8],
    tr: Translate,
    cancelled: Callable[[], bool] | None,
) -> list[Path]:
    """Write frames in the selected format and return every path created."""
    kind = request.kind
    image = frames[0]
    if kind == "svg":
        if request.svg_exporter is not None:
            options = {
                "cell": request.cell,
                "background": request.background,
                "stroke_width": request.stroke_width,
                "unit": request.unit,
                "vpype": request.vpype,
            }
            _check_cancel(cancelled)
            return list(request.svg_exporter(request.spec, request.target, options))
        bg_hex = request.background
        if image.ndim == 3 and image.shape[2] == 4 and bg_hex is not None:
            try:
                parse_hex_color(bg_hex)
            except ValueError:
                bg_hex = None
            if bg_hex is not None:
                image = flatten_image8(image, bg_hex)
        write_svg(
            image,
            request.target,
            cell=request.cell,
            background=request.background,
        )
        return [request.target]
    if kind == "print":
        return write_print(
            image,
            request.target,
            dpi=request.dpi,
            bleed_mm=request.bleed,
            bleed_mode=request.bleed_mode,
            crop_marks=request.crop_marks,
            separations=request.separations,
        )
    if kind == "riso":
        if image.ndim == 3 and image.shape[2] == 4:
            paper = request.riso_paper_color or "#FFFFFF"
            image = flatten_image8(image, paper)
        return write_riso(
            image,
            request.target,
            dpi=request.riso_dpi,
            bleed_mm=request.riso_bleed,
            bleed_mode=request.riso_bleed_mode,
            crop_marks=request.riso_crop_marks,
            paper_color=request.riso_paper_color,
            trapping_px=request.riso_trapping,
            ink_opacity=request.riso_opacity,
            max_inks=request.riso_max_inks,
            pdf=request.riso_pdf,
            png_plates=request.riso_plates,
            preview=request.riso_preview,
            mix_mode=request.riso_mix_mode,
        )
    if kind == "webp":
        write_webp(image, request.target, flatten_bg=request.flatten_bg)
    elif kind == "apng":
        if request.legacy_glitch:
            _write_core_animation(
                "apng",
                frames,
                request.target,
                request.gif_fps,
                request.gif_loop,
                request.flatten_bg,
            )
        else:
            write_apng(
                frames,
                request.target,
                fps=request.gif_fps,
                loop=request.gif_loop,
                flatten_bg=request.flatten_bg,
            )
    elif kind == "gif":
        if request.legacy_glitch:
            _write_core_animation(
                "gif",
                frames,
                request.target,
                request.gif_fps,
                request.gif_loop,
                request.flatten_bg,
            )
        else:
            write_gif(
                frames,
                request.target,
                fps=request.gif_fps,
                loop=request.gif_loop,
                flatten_bg=request.flatten_bg,
            )
    elif kind == "video":
        return _write_video_request(frames, request.target, request, tr, cancelled)
    else:
        write_png(image, request.target, flatten_bg=request.flatten_bg)
    return [request.target]


def _run_request(
    request: _ExportRequest,
    tr: Translate,
    cancelled: Callable[[], bool] | None,
) -> list[Path]:
    """Execute one captured export request without touching any Qt widget."""
    _check_cancel(cancelled)
    request.target.parent.mkdir(parents=True, exist_ok=True)
    frames = _frames_for_request(request, tr, cancelled)
    _check_cancel(cancelled)
    return _write_request(request, frames, tr, cancelled)


class _ExportWorker(QObject):
    """Runs one captured export request on a QThread and reports back by signals."""

    finished = Signal(object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(
        self,
        request: _ExportRequest,
        tr: Translate,
        parent: QObject | None = None,
    ) -> None:
        """Store the immutable request and the translator used for error text."""
        super().__init__(parent)
        self._request = request
        self._tr = tr

    @Slot()
    def run(self) -> None:
        """Execute the request, emitting finished, failed or cancelled once."""
        thread = QThread.currentThread()
        cancelled = thread.isInterruptionRequested
        try:
            if cancelled():
                self.cancelled.emit()
                return
            written = _run_request(self._request, self._tr, cancelled)
        except _ExportCancelled:
            self.cancelled.emit()
            return
        except Exception as exc:  # noqa: BLE001 - a thread must report, never crash
            self.failed.emit(str(exc))
            return
        else:
            self.finished.emit(written)
        finally:
            thread.quit()


class ExportDialog(QDialog):
    """Dialog rendering the pipeline at full resolution as PNG, SVG, print, GIF or video."""

    def __init__(
        self,
        source: Image,
        spec: PipelineSpec,
        parent: QWidget | None = None,
        *,
        render_full: RENDER | None = None,
        settings: QSettings | None = None,
        frames: list[RGB8 | RGBA8] | None = None,
        video_writer: VideoWriter | None = None,
        loop_frames: LOOP_RENDER | None = None,
        svg_exporter: SVG_EXPORTER | None = None,
        tr: Translate | None = None,
    ) -> None:
        """Build the dialog; frames, the video writer and tr are injected by the app."""
        super().__init__(parent)
        self._tr = tr if tr is not None else _default_tr
        self.setWindowTitle(self._tr("Export"))
        self.source = np.ascontiguousarray(source, dtype=np.float32)
        self.spec = spec
        self.frames = list(frames) if frames else []
        self._render_full = render_full if render_full is not None else self._default_render
        self._video_writer = video_writer
        self._loop_frames = loop_frames
        self._svg_exporter = svg_exporter
        self.written: list[Path] = []
        self._settings = settings or QSettings()
        self._anim_controls: dict[str, tuple[QSpinBox, QComboBox, QLabel, QLabel]] = {}
        self._browse_button: QPushButton | None = None
        self._export_thread: QThread | None = None
        self._export_worker: _ExportWorker | None = None
        self._export_running = False
        self._export_closing = False
        self._active_request: _ExportRequest | None = None
        self._build()
        stored = self._settings.value(EXPORT_FORMAT_KEY)
        if stored in FORMATS:
            self.format_box.setCurrentIndex(self.format_box.findData(stored))
        self._load_defaults()

    def _build(self) -> None:
        """Create the format selector, the option pages, the path row and the buttons."""
        self.format_box = QComboBox(self)
        self.format_box.setObjectName("export_format")
        for key in FORMATS:
            self.format_box.addItem(self._tr(FORMAT_LABELS[key]), key)
        self.stack = QStackedWidget(self)
        self.stack.setObjectName("export_options")
        # One page per format, in FORMATS order: PNG and WebP carry no in-page option
        # (the flatten row below the stack covers them).
        self.stack.addWidget(QWidget(self.stack))
        self.stack.addWidget(QWidget(self.stack))
        self._build_apng_page()
        self._build_svg_page()
        self._build_print_page()
        self._build_riso_page()
        self._build_gif_page()
        self._build_video_page()
        self.path_edit = QLineEdit(self)
        self.path_edit.setObjectName("export_path")
        self._browse_button = QPushButton(self._tr("Browse…"), self)
        self._browse_button.setObjectName("export_browse")
        self._browse_button.clicked.connect(self._on_browse)
        row = QHBoxLayout()
        row.addWidget(self.path_edit)
        row.addWidget(self._browse_button)
        self._build_flatten_row()
        self.report = QLabel(self)
        self.report.setObjectName("export_report")
        self.report.setWordWrap(True)
        self.cancel_button = QPushButton(self._tr("Cancel"), self)
        self.cancel_button.setObjectName("export_cancel")
        self.cancel_button.clicked.connect(self._on_cancel_export)
        self.cancel_button.setVisible(False)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Close, self
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setText(self._tr("Export"))
        self.buttons.button(QDialogButtonBox.StandardButton.Close).setText(self._tr("Close"))
        self.buttons.accepted.connect(self._on_export)
        self.buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(self.format_box)
        layout.addWidget(self.stack)
        layout.addWidget(self.flatten_row)
        layout.addLayout(row)
        layout.addWidget(self.report)
        layout.addWidget(self.cancel_button)
        layout.addWidget(self.buttons)
        self.format_box.currentIndexChanged.connect(self._on_format_changed)
        self._update_flatten_row()

    def _build_flatten_row(self) -> None:
        """Create the shared 'Flatten onto a colour' option of the raster formats."""
        self.flatten_row = QWidget(self)
        self.flatten_check = QCheckBox(self._tr("Flatten onto a colour"), self.flatten_row)
        self.flatten_check.setObjectName("export_flatten")
        self.flatten_color = QLineEdit(DEFAULT_FLATTEN_COLOR, self.flatten_row)
        self.flatten_color.setObjectName("export_flatten_color")
        self.flatten_color.setPlaceholderText(self._tr("#RRGGBB"))
        self.flatten_color.setEnabled(False)
        self.flatten_check.toggled.connect(self.flatten_color.setEnabled)
        row = QHBoxLayout(self.flatten_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.flatten_check)
        row.addWidget(self.flatten_color)

    def _update_flatten_row(self) -> None:
        """Show the flatten option only for the raster formats that can carry alpha."""
        raster = self.format() in RASTER_FORMATS
        self.flatten_row.setVisible(raster)
        self.flatten_check.setEnabled(raster)
        self.flatten_color.setEnabled(raster and self.flatten_check.isChecked())

    def _add_anim_controls(self, page: QWidget, form: QFormLayout, kind: str) -> None:
        """Add the Frames and Axis controls of one animated format page."""
        enabled = self._loop_frames is not None
        default_frames = DEFAULT_LOOP_FRAMES if enabled else 1
        frames = QSpinBox(page)
        frames.setObjectName(f"export_{kind}_frames")
        frames.setRange(1, MAX_LOOP_FRAMES)
        frames.setValue(default_frames)
        frames.setEnabled(enabled)
        axis_box = QComboBox(page)
        axis_box.setObjectName(f"export_{kind}_axis")
        for axis in axes.AXES:
            axis_box.addItem(self._tr(AXIS_LABELS.get(axis, axis)), axis)
        axis_box.setEnabled(enabled)
        frames_label = QLabel(self._tr("Frames"), page)
        axis_label = QLabel(self._tr("Axis"), page)
        frames_label.setVisible(enabled)
        axis_label.setVisible(enabled)
        frames.setVisible(enabled)
        axis_box.setVisible(enabled)
        if enabled:
            form.addRow(frames_label, frames)
            form.addRow(axis_label, axis_box)
        self._anim_controls[kind] = (frames, axis_box, frames_label, axis_label)

    def _active_anim_controls(self) -> tuple[QSpinBox, QComboBox]:
        """Return the animation controls of the current format, or the GIF page ones."""
        kind = self.format()
        if kind not in self._anim_controls:
            kind = "gif"
        frames, axis_box, _, _ = self._anim_controls[kind]
        return frames, axis_box

    @property
    def anim_frames(self) -> QSpinBox:
        """Return the frame count control of the active animated format."""
        return self._active_anim_controls()[0]

    @property
    def anim_axis(self) -> QComboBox:
        """Return the animation axis control of the active animated format."""
        return self._active_anim_controls()[1]

    def _build_apng_page(self) -> None:
        """Create the APNG page: animation frames and axis."""
        page = QWidget(self.stack)
        form = QFormLayout(page)
        self._add_anim_controls(page, form, "apng")
        self.stack.addWidget(page)

    def _build_svg_page(self) -> None:
        """Create the SVG page: cell size, background colour and automatic routing."""
        page = QWidget(self.stack)
        self.cell = QSpinBox(page)
        self.cell.setObjectName("export_cell")
        self.cell.setRange(1, MAX_CELL)
        self.cell.setValue(DEFAULT_CELL)
        self.background_edit = QLineEdit(page)
        self.background_edit.setObjectName("export_background")
        self.background_edit.setPlaceholderText(self._tr("#RRGGBB, empty for transparent"))
        self.svg_route = QLabel(page)
        self.svg_route.setObjectName("export_svg_route")
        self.svg_route.setText(self._svg_route_text())
        self.svg_stroke_width = QDoubleSpinBox(page)
        self.svg_stroke_width.setObjectName("export_svg_stroke_width")
        self.svg_stroke_width.setRange(0.1, 64.0)
        self.svg_stroke_width.setDecimals(2)
        style = self.spec.renderer_style if isinstance(self.spec.renderer_style, dict) else {}
        line_width = style.get("line_width", 1.0)
        if (
            isinstance(line_width, bool)
            or not isinstance(line_width, (int, float))
            or not math.isfinite(float(line_width))
        ):
            line_width = 1.0
        self.svg_stroke_width.setValue(float(line_width))
        self.svg_unit = QComboBox(page)
        self.svg_unit.setObjectName("export_svg_unit")
        for unit in SVG_UNITS:
            if unit in VALID_UNITS:
                self.svg_unit.addItem(unit, unit)
        self.svg_vpype = QCheckBox(self._tr("Optimise with vpype"), page)
        self.svg_vpype.setObjectName("export_svg_vpype")
        self.svg_vpype.setChecked(False)
        form = QFormLayout(page)
        form.addRow(self._tr("Cell size"), self.cell)
        form.addRow(self._tr("Background"), self.background_edit)
        form.addRow(self._tr("Routing"), self.svg_route)
        form.addRow(self._tr("Line width"), self.svg_stroke_width)
        form.addRow(self._tr("Unit"), self.svg_unit)
        form.addRow(self.svg_vpype)
        self._svg_form = form
        self._update_svg_route_controls()
        self.stack.addWidget(page)

    def _update_svg_route_controls(self) -> None:
        """Show plotter-only controls only when the smart route targets the plotter."""
        route = svg_route_for_spec(self.spec)
        plotter = route == "plotter"
        for widget in (self.svg_stroke_width, self.svg_unit, self.svg_vpype):
            widget.setVisible(plotter)
            label = self._svg_form.labelForField(widget)
            if label is not None:
                label.setVisible(plotter)

    def _svg_route_text(self) -> str:
        """Return the translated label of the smart SVG route for the current spec."""
        route = svg_route_for_spec(self.spec)
        return self._tr(SVG_ROUTE_LABELS.get(route, SVG_ROUTE_LABELS["pixels"]))

    def _build_print_page(self) -> None:
        """Create the print page: resolution, bleed, crop marks and separations."""
        page = QWidget(self.stack)
        self.dpi = QSpinBox(page)
        self.dpi.setObjectName("export_dpi")
        self.dpi.setRange(1, MAX_DPI)
        self.dpi.setValue(DEFAULT_DPI)
        self.bleed = QDoubleSpinBox(page)
        self.bleed.setObjectName("export_bleed")
        self.bleed.setRange(0.0, MAX_BLEED_MM)
        self.bleed.setDecimals(1)
        self.bleed.setValue(DEFAULT_BLEED_MM)
        self.bleed_mode = QComboBox(page)
        self.bleed_mode.setObjectName("export_bleed_mode")
        for label, value in BLEED_MODE_OPTIONS:
            self.bleed_mode.addItem(self._tr(label), value)
        self.bleed_mode.setCurrentIndex(
            max(0, self.bleed_mode.findData(DEFAULT_BLEED_MODE))
        )
        self.crop_marks = QCheckBox(self._tr("Crop marks"), page)
        self.crop_marks.setObjectName("export_crop_marks")
        self.separations = QCheckBox(self._tr("Separations"), page)
        self.separations.setObjectName("export_separations")
        form = QFormLayout(page)
        form.addRow(self._tr("Resolution"), self.dpi)
        form.addRow(self._tr("Bleed (mm)"), self.bleed)
        form.addRow(self._tr("Bleed mode"), self.bleed_mode)
        form.addRow(self.crop_marks)
        form.addRow(self.separations)
        self.stack.addWidget(page)
        self.bleed.valueChanged.connect(self._update_bleed_mode_enabled)
        self._update_bleed_mode_enabled()

    def _update_bleed_mode_enabled(self) -> None:
        """Enable the print bleed mode combo only while a bleed is actually set."""
        try:
            self.bleed_mode.setEnabled(float(self.bleed.value()) > 0.0)
        except RuntimeError:
            # A subclass may deleteLater() this page (Glitch keeps PNG/GIF/APNG
            # only); once Qt destroyed the widgets the slot must stay silent.
            pass

    def _build_riso_page(self) -> None:
        """Create the Risograph page: print geometry, paper, trapping, opacity and outputs."""
        page = QWidget(self.stack)
        self.riso_dpi = QSpinBox(page)
        self.riso_dpi.setObjectName("export_riso_dpi")
        self.riso_dpi.setRange(1, MAX_DPI)
        self.riso_dpi.setValue(DEFAULT_DPI)
        self.riso_bleed = QDoubleSpinBox(page)
        self.riso_bleed.setObjectName("export_riso_bleed")
        self.riso_bleed.setRange(0.0, MAX_BLEED_MM)
        self.riso_bleed.setDecimals(1)
        self.riso_bleed.setValue(DEFAULT_BLEED_MM)
        self.riso_bleed_mode = QComboBox(page)
        self.riso_bleed_mode.setObjectName("export_riso_bleed_mode")
        for label, value in BLEED_MODE_OPTIONS:
            self.riso_bleed_mode.addItem(self._tr(label), value)
        self.riso_bleed_mode.setCurrentIndex(
            max(0, self.riso_bleed_mode.findData(DEFAULT_BLEED_MODE))
        )
        self.riso_crop_marks = QCheckBox(self._tr("Crop marks"), page)
        self.riso_crop_marks.setObjectName("export_riso_crop_marks")
        self.riso_paper_preset = QComboBox(page)
        self.riso_paper_preset.setObjectName("export_riso_paper_preset")
        for label, hex_value in PAPER_PRESETS:
            self.riso_paper_preset.addItem(self._tr(label), hex_value)
        self.riso_paper = QLineEdit(DEFAULT_PAPER_COLOR, page)
        self.riso_paper.setObjectName("export_riso_paper")
        self.riso_paper.setPlaceholderText(self._tr("#RRGGBB"))
        self.riso_paper_preset.currentIndexChanged.connect(self._on_riso_paper_preset)
        self.riso_paper.textEdited.connect(self._on_riso_paper_edited)
        paper_row = QHBoxLayout()
        paper_row.addWidget(self.riso_paper_preset)
        paper_row.addWidget(self.riso_paper)
        self.riso_trapping = QSpinBox(page)
        self.riso_trapping.setObjectName("export_riso_trapping")
        self.riso_trapping.setRange(0, MAX_TRAPPING_PX)
        self.riso_trapping.setValue(DEFAULT_TRAPPING_PX)
        self.riso_max_inks = QSpinBox(page)
        self.riso_max_inks.setObjectName("export_riso_max_inks")
        self.riso_max_inks.setRange(1, MAX_INKS_LIMIT)
        self.riso_max_inks.setValue(DEFAULT_MAX_INKS)
        self.riso_opacity = QDoubleSpinBox(page)
        self.riso_opacity.setObjectName("export_riso_opacity")
        self.riso_opacity.setRange(MIN_INK_OPACITY, MAX_INK_OPACITY)
        self.riso_opacity.setDecimals(2)
        self.riso_opacity.setSingleStep(0.05)
        self.riso_opacity.setValue(DEFAULT_INK_OPACITY)
        self.riso_mix_mode = QComboBox(page)
        self.riso_mix_mode.setObjectName("export_riso_mix_mode")
        self.riso_mix_mode.addItem(self._tr("Multiply"), "multiply")
        self.riso_mix_mode.addItem(self._tr("Spectral (Kubelka-Munk)"), "spectral")
        self.riso_pdf = QCheckBox(self._tr("Multipage PDF"), page)
        self.riso_pdf.setObjectName("export_riso_pdf")
        self.riso_pdf.setChecked(True)
        self.riso_plates = QCheckBox(self._tr("PNG plates"), page)
        self.riso_plates.setObjectName("export_riso_plates")
        self.riso_plates.setChecked(True)
        self.riso_preview = QCheckBox(self._tr("Overprint preview"), page)
        self.riso_preview.setObjectName("export_riso_preview")
        self.riso_preview.setChecked(True)
        form = QFormLayout(page)
        form.addRow(self._tr("Resolution"), self.riso_dpi)
        form.addRow(self._tr("Bleed (mm)"), self.riso_bleed)
        form.addRow(self._tr("Bleed mode"), self.riso_bleed_mode)
        form.addRow(self.riso_crop_marks)
        form.addRow(self._tr("Paper colour"), paper_row)
        form.addRow(self._tr("Max inks"), self.riso_max_inks)
        form.addRow(self._tr("Trapping (px)"), self.riso_trapping)
        form.addRow(self._tr("Ink opacity"), self.riso_opacity)
        form.addRow(self._tr("Mix mode"), self.riso_mix_mode)
        form.addRow(self.riso_pdf)
        form.addRow(self.riso_plates)
        form.addRow(self.riso_preview)
        self.stack.addWidget(page)
        self.riso_bleed.valueChanged.connect(self._update_riso_bleed_mode_enabled)
        self._update_riso_bleed_mode_enabled()
        self.riso_preview.toggled.connect(self._update_riso_mix_mode_enabled)
        self._update_riso_mix_mode_enabled()

    def _update_riso_bleed_mode_enabled(self) -> None:
        """Enable the riso bleed mode combo only while a riso bleed is actually set."""
        try:
            self.riso_bleed_mode.setEnabled(float(self.riso_bleed.value()) > 0.0)
        except RuntimeError:
            # See _update_bleed_mode_enabled: a deleted page must not crash the slot.
            pass

    def _update_riso_mix_mode_enabled(self) -> None:
        """Enable the mix mode combo only while the overprint preview is checked."""
        try:
            self.riso_mix_mode.setEnabled(self.riso_preview.isChecked())
        except RuntimeError:
            # See _update_bleed_mode_enabled: a deleted page must not crash the slot.
            pass

    def _on_riso_paper_preset(self, index: int) -> None:
        """Apply a paper stock preset hex colour to the paper input field."""
        hex_value = str(self.riso_paper_preset.itemData(index) or "")
        if hex_value:
            self.riso_paper.setText(hex_value)

    def _on_riso_paper_edited(self, text: str) -> None:
        """Keep the paper preset selector synced when the user types a custom hex."""
        cleaned = text.strip().upper()
        for idx in range(self.riso_paper_preset.count()):
            if str(self.riso_paper_preset.itemData(idx) or "").upper() == cleaned and cleaned:
                self.riso_paper_preset.blockSignals(True)
                self.riso_paper_preset.setCurrentIndex(idx)
                self.riso_paper_preset.blockSignals(False)
                return
        custom_idx = self.riso_paper_preset.count() - 1
        self.riso_paper_preset.blockSignals(True)
        self.riso_paper_preset.setCurrentIndex(custom_idx)
        self.riso_paper_preset.blockSignals(False)

    def _build_gif_page(self) -> None:
        """Create the GIF page: frame rate, loop count, animation frames and axis."""
        page = QWidget(self.stack)
        self.gif_fps = QSpinBox(page)
        self.gif_fps.setObjectName("export_gif_fps")
        self.gif_fps.setRange(1, MAX_FPS)
        self.gif_fps.setValue(DEFAULT_FPS)
        self.gif_loop = QSpinBox(page)
        self.gif_loop.setObjectName("export_gif_loop")
        self.gif_loop.setRange(0, MAX_LOOP)
        self.gif_loop.setValue(DEFAULT_LOOP)
        self.gif_loop.setSpecialValueText(self._tr("forever"))
        form = QFormLayout(page)
        form.addRow(self._tr("Frame rate"), self.gif_fps)
        form.addRow(self._tr("Loop"), self.gif_loop)
        self._add_anim_controls(page, form, "gif")
        self.stack.addWidget(page)

    def _build_video_page(self) -> None:
        """Create the video page: frame rate, animation frames and axis."""
        page = QWidget(self.stack)
        self.video_fps = QSpinBox(page)
        self.video_fps.setObjectName("export_video_fps")
        self.video_fps.setRange(1, MAX_FPS)
        self.video_fps.setValue(DEFAULT_FPS)
        form = QFormLayout(page)
        form.addRow(self._tr("Frame rate"), self.video_fps)
        self._add_anim_controls(page, form, "video")
        self.stack.addWidget(page)

    def format(self) -> str:
        """Return the selected format key: png, svg, print, gif or video."""
        return str(self.format_box.currentData())

    def export_directory(self) -> Path:
        """Return the remembered export directory, or the home directory."""
        stored = self._settings.value(EXPORT_DIR_KEY)
        return Path(stored) if stored else Path.home()

    def target_path(self) -> Path:
        """Return the output path typed in the dialog, with the format's suffix."""
        text = self.path_edit.text().strip()
        if not text:
            raise ExportError(self._tr("Choose an output file first."))
        path = Path(text)
        return path if path.suffix else path.with_suffix(FORMAT_SUFFIX[self.format()])

    def background(self) -> str | None:
        """Return the SVG background colour, or None when the field is empty."""
        return self.background_edit.text().strip() or None

    def flatten_background(self) -> str | None:
        """Return the colour to flatten raster alpha onto, or None to keep transparency."""
        if self.format() not in RASTER_FORMATS or not self.flatten_check.isChecked():
            return None
        text = self.flatten_color.text().strip() or DEFAULT_FLATTEN_COLOR
        try:
            parse_hex_color(text)
        except ValueError:
            raise ExportError(
                self._tr("Invalid flatten colour: {value}.", value=text)
            ) from None
        return text

    def _default_render(self, spec: PipelineSpec) -> RGB8 | RGBA8:
        """Render spec at full resolution; the preview proxy is never used here."""
        return render(self.source, spec)

    def _validate_before_render(self) -> None:
        """Validate format-specific options before triggering a full-resolution render."""
        if self.format() != "riso":
            return
        if not (
            self.riso_pdf.isChecked()
            or self.riso_plates.isChecked()
            or self.riso_preview.isChecked()
        ):
            raise ExportError(self._tr("Select at least one Risograph output."))
        paper_text = self.riso_paper.text().strip()
        if not paper_text:
            raise ExportError(self._tr("Enter a paper colour (#RRGGBB)."))
        try:
            parse_hex_color(paper_text)
        except ValueError:
            raise ExportError(
                self._tr("Invalid paper colour: {value}.", value=paper_text)
            ) from None

    def _capture_request(self) -> _ExportRequest:
        """Snapshot the active format's widget options into an immutable request."""
        target = self.target_path()
        self._validate_before_render()
        kind = self.format()
        legacy_glitch = hasattr(self, "loop_count") and hasattr(self, "loop_axis")
        loop_count = 1
        loop_axis = DEFAULT_LOOP_AXIS
        if kind in ANIMATED_FORMATS:
            if legacy_glitch:
                loop_count = int(self.loop_count.value())
                loop_axis = str(self.loop_axis.currentData())
            else:
                frames_widget, axis_widget = self._active_anim_controls()
                loop_count = int(frames_widget.value())
                loop_axis = str(axis_widget.currentData())

        cell = DEFAULT_CELL
        background = None
        stroke_width = 1.0
        unit = SVG_UNITS[0]
        vpype = False
        if kind == "svg":
            cell = int(self.cell.value())
            background = self.background()
            stroke_width = float(self.svg_stroke_width.value())
            unit = str(self.svg_unit.currentData())
            vpype = self.svg_vpype.isChecked()

        dpi = DEFAULT_DPI
        bleed = DEFAULT_BLEED_MM
        bleed_mode = DEFAULT_BLEED_MODE
        crop_marks = False
        separations = False
        if kind == "print":
            dpi = int(self.dpi.value())
            bleed = float(self.bleed.value())
            bleed_mode = str(self.bleed_mode.currentData() or DEFAULT_BLEED_MODE)
            crop_marks = self.crop_marks.isChecked()
            separations = self.separations.isChecked()

        riso_dpi = DEFAULT_DPI
        riso_bleed = DEFAULT_BLEED_MM
        riso_bleed_mode = DEFAULT_BLEED_MODE
        riso_crop_marks = False
        riso_paper_color = DEFAULT_PAPER_COLOR
        riso_trapping = DEFAULT_TRAPPING_PX
        riso_opacity = DEFAULT_INK_OPACITY
        riso_max_inks = DEFAULT_MAX_INKS
        riso_pdf = False
        riso_plates = False
        riso_preview = False
        riso_mix_mode = "multiply"
        if kind == "riso":
            riso_dpi = int(self.riso_dpi.value())
            riso_bleed = float(self.riso_bleed.value())
            riso_bleed_mode = str(
                self.riso_bleed_mode.currentData() or DEFAULT_BLEED_MODE
            )
            riso_crop_marks = self.riso_crop_marks.isChecked()
            riso_paper_color = self.riso_paper.text().strip()
            riso_trapping = int(self.riso_trapping.value())
            riso_opacity = float(self.riso_opacity.value())
            riso_max_inks = int(self.riso_max_inks.value())
            riso_pdf = self.riso_pdf.isChecked()
            riso_plates = self.riso_plates.isChecked()
            riso_preview = self.riso_preview.isChecked()
            # Read only while the riso page is the active one: a subclass may
            # deleteLater() the page for the formats it does not offer.
            riso_mix_mode = str(self.riso_mix_mode.currentData() or "multiply")

        gif_fps = DEFAULT_FPS
        gif_loop = DEFAULT_LOOP
        if kind in ("gif", "apng"):
            gif_fps = int(self.gif_fps.value())
            gif_loop = int(self.gif_loop.value())
        video_fps = DEFAULT_FPS
        if kind == "video":
            video_fps = int(self.video_fps.value())

        return _ExportRequest(
            kind=kind,
            target=target,
            spec=self.spec,
            frames=tuple(self.frames),
            render_full=self._render_full,
            loop_frames=self._loop_frames,
            loop_count=loop_count,
            loop_axis=loop_axis,
            legacy_glitch=legacy_glitch,
            video_writer=self._video_writer,
            svg_exporter=self._svg_exporter,
            flatten_bg=self.flatten_background(),
            cell=cell,
            background=background,
            stroke_width=stroke_width,
            unit=unit,
            vpype=vpype,
            dpi=dpi,
            bleed=bleed,
            bleed_mode=bleed_mode,
            crop_marks=crop_marks,
            separations=separations,
            riso_dpi=riso_dpi,
            riso_bleed=riso_bleed,
            riso_bleed_mode=riso_bleed_mode,
            riso_crop_marks=riso_crop_marks,
            riso_paper_color=riso_paper_color,
            riso_trapping=riso_trapping,
            riso_opacity=riso_opacity,
            riso_max_inks=riso_max_inks,
            riso_pdf=riso_pdf,
            riso_plates=riso_plates,
            riso_preview=riso_preview,
            gif_fps=gif_fps,
            gif_loop=gif_loop,
            video_fps=video_fps,
            riso_mix_mode=riso_mix_mode,
        )

    def _report_written(self, written: list[Path]) -> str:
        """Return the report text naming every written file, or the Risograph note."""
        if written:
            lines = [self._tr("Exported {name}", name=path.name) for path in written]
            return REPORT_SEPARATOR.join(lines)
        return self._tr("No ink plates exported (image matches paper colour).")

    def export_now(self) -> list[Path]:
        """Render at full resolution, write the file and return the paths written."""
        request = self._capture_request()
        written = _run_request(request, self._tr, None)
        self.written = written
        self._settings.setValue(EXPORT_DIR_KEY, str(request.target.parent))
        self.report.setText(self._report_written(written))
        return written

    def _frames_for_export(self) -> list[RGB8 | RGBA8]:
        """Return the injected sequence, a loop or one full render (compatibility API)."""
        if self.format() in ANIMATED_FORMATS:
            if self.frames:
                return self.frames
            if self._loop_frames is not None:
                self.report.setText(self._tr("Rendering at full resolution…"))
                try:
                    return self._loop_frames(
                        int(self.anim_frames.value()), str(self.anim_axis.currentData()), 1
                    )
                except ValueError as exc:
                    raise ExportError(str(exc)) from exc
        self.report.setText(self._tr("Rendering at full resolution…"))
        return [self._render_full(self.spec)]

    def _write(self, frames: list[RGB8 | RGBA8], target: Path) -> list[Path]:
        """Write the selected format to target and return every file created."""
        from dataclasses import replace

        request = self._capture_request()
        if request.target != target:
            request = replace(request, target=target)
        return _write_request(request, frames, self._tr, None)

    def _write_video(self, frames: list[RGB8 | RGBA8], target: Path) -> list[Path]:
        """Write through the injected video writer; a missing encoder is an error."""
        request = self._capture_request()
        return _write_video_request(frames, target, request, self._tr, None)

    def _set_export_busy(self, busy: bool) -> None:
        """Disable the options and Save while an asynchronous export is running."""
        self.format_box.setEnabled(not busy)
        self.stack.setEnabled(not busy)
        self.flatten_row.setEnabled(not busy)
        self.path_edit.setEnabled(not busy)
        if self._browse_button is not None:
            self._browse_button.setEnabled(not busy)
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(not busy)
        self.cancel_button.setVisible(busy)
        self.cancel_button.setEnabled(busy)
        if not busy:
            self._update_flatten_row()

    def _release_export_thread(self) -> None:
        """Wait for the finished worker thread and drop the dialog references."""
        thread = self._export_thread
        worker = self._export_worker
        self._export_thread = None
        self._export_worker = None
        self._export_running = False
        if thread is not None:
            if thread.isRunning():
                thread.quit()
                thread.wait(EXPORT_STOP_MS)
            thread.deleteLater()
        if worker is not None:
            try:
                worker.deleteLater()
            except RuntimeError:
                pass

    def _wait_for_export_compat(self, timeout: float) -> None:
        """Process events briefly so direct non-visible callers see fast exports finish."""
        deadline = time.monotonic() + timeout
        while self._export_running and time.monotonic() < deadline:
            QApplication.processEvents()
            thread = self._export_thread
            if thread is not None:
                thread.wait(5)
            time.sleep(0.002)
        QApplication.processEvents()

    def _on_export(self) -> None:
        """Export with the current options, off the GUI thread, and report the outcome."""
        if self._export_running:
            return
        try:
            request = self._capture_request()
        except (ExportError, OSError, ValueError) as exc:
            self.report.setText(str(exc))
            return
        self._active_request = request
        self.report.setText(self._tr("Rendering at full resolution…"))
        self._set_export_busy(True)
        thread = QThread(self)
        worker = _ExportWorker(request, self._tr)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.finished.connect(self._on_export_finished)
        worker.failed.connect(self._on_export_failed)
        worker.cancelled.connect(self._on_export_cancelled)
        thread.finished.connect(worker.deleteLater)
        self._export_thread = thread
        self._export_worker = worker
        self._export_running = True
        thread.start()
        if not self.isVisible():
            default_render = (
                getattr(self._render_full, "__func__", None) is ExportDialog._default_render
            )
            if request.legacy_glitch or default_render:
                timeout = COMPAT_WAIT_DEFAULT_S
            else:
                timeout = COMPAT_WAIT_CUSTOM_S
            self._wait_for_export_compat(timeout)

    def _on_cancel_export(self) -> None:
        """Ask the running export worker to stop cleanly at its next checkpoint."""
        thread = self._export_thread
        if thread is None or not self._export_running:
            return
        self.cancel_button.setEnabled(False)
        self.report.setText(self._tr("Cancelling…"))
        thread.requestInterruption()

    def _on_export_finished(self, written: list[Path]) -> None:
        """Show the files written by the asynchronous export and reactivate the dialog."""
        self.written = list(written)
        request = self._active_request
        if request is not None:
            self._settings.setValue(EXPORT_DIR_KEY, str(request.target.parent))
        if self._export_closing:
            return
        self._release_export_thread()
        self._set_export_busy(False)
        self.report.setText(self._report_written(self.written))

    def _on_export_failed(self, message: str) -> None:
        """Report a failed asynchronous export and reactivate the dialog."""
        if self._export_closing:
            return
        self._release_export_thread()
        self._set_export_busy(False)
        self.written = []
        self.report.setText(message)

    def _on_export_cancelled(self) -> None:
        """Report a cancelled export and reactivate the dialog."""
        if self._export_closing:
            return
        self._release_export_thread()
        self._set_export_busy(False)
        self.report.setText(self._tr("Export cancelled."))

    def _stop_export(self) -> None:
        """Cancel and wait for any running export thread before closing or rejecting."""
        thread = self._export_thread
        if thread is None:
            return
        self._export_closing = True
        if thread.isRunning():
            thread.requestInterruption()
            thread.quit()
            if not thread.wait(EXPORT_STOP_MS):
                thread.wait()
        self._release_export_thread()
        self._export_closing = False

    def reject(self) -> None:
        """Stop any running export thread before the dialog rejects."""
        self._stop_export()
        super().reject()

    def closeEvent(self, event: object) -> None:  # noqa: N802 (Qt signature)
        """Stop any running export thread so dialog destruction never races Qt."""
        self._stop_export()
        super().closeEvent(event)

    def _on_format_changed(self, index: int) -> None:
        """Show the options of the selected format and retarget the path suffix."""
        self.stack.setCurrentIndex(index)
        self._update_flatten_row()
        text = self.path_edit.text().strip() or DEFAULT_PATH_NAME
        self.path_edit.setText(str(Path(text).with_suffix(FORMAT_SUFFIX[self.format()])))

    def _on_browse(self) -> None:
        """Ask for an output path with the selected format's filter."""
        current = self.path_edit.text().strip() or str(self.export_directory())
        path, _ = QFileDialog.getSaveFileName(
            self, self._tr("Export"), current, self._tr(FORMAT_FILTER[self.format()])
        )
        if path:
            self.path_edit.setText(path)

    def _load_defaults(self) -> None:
        """Point the path field at the remembered directory and the format's suffix."""
        suffix = FORMAT_SUFFIX[self.format()]
        self.path_edit.setText(str(self.export_directory() / f"{DEFAULT_PATH_NAME}{suffix}"))


def run_export_dialog(
    source: Image,
    spec: PipelineSpec,
    parent: QWidget | None = None,
    *,
    render_full: RENDER | None = None,
    settings: QSettings | None = None,
    frames: list[RGB8 | RGBA8] | None = None,
    video_writer: VideoWriter | None = None,
    loop_frames: LOOP_RENDER | None = None,
    svg_exporter: SVG_EXPORTER | None = None,
    tr: Translate | None = None,
) -> list[Path]:
    """Show the export dialog for source and spec and return every file written."""
    dialog = ExportDialog(
        source,
        spec,
        parent,
        render_full=render_full,
        settings=settings,
        frames=frames,
        video_writer=video_writer,
        loop_frames=loop_frames,
        svg_exporter=svg_exporter,
        tr=tr,
    )
    dialog.exec()
    return dialog.written


__all__ = [
    "EXPORT_FORMAT_KEY",
    "ExportDialog",
    "ExportError",
    "FORMATS",
    "run_export_dialog",
    "svg_route_for_spec",
]
