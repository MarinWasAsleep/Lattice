"""Shared full-resolution export dialog: PNG, SVG, print and GIF/video sequence.

The Dither product review blocker was that the advanced export ran on the
1024 px preview proxy. This dialog fixes that contract: it owns the render. It
is handed the source image and the pipeline spec, renders the pipeline at FULL
resolution (no ``max_side``) on export, and only then writes the file. The
render callable, the frame sequence, the video writer (ffmpeg lives outside
core) and ``tr`` are injectable, so every application reuses this one dialog
and core never imports an application.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Protocol

import numpy as np
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import (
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

from lattice.pipeline import PipelineSpec, render
from lattice.riso import DEFAULT_MAX_INKS, MAX_INKS_LIMIT, parse_hex_color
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
DEFAULT_PAPER_COLOR = "#FFFFFF"
DEFAULT_TRAPPING_PX = 0
DEFAULT_INK_OPACITY = 0.85
DEFAULT_FPS = 12
DEFAULT_LOOP = 0
DEFAULT_FLATTEN_COLOR = "#FFFFFF"
DEFAULT_PATH_NAME = "export"
MAX_CELL = 64
MAX_DPI = 1200
MAX_BLEED_MM = 50.0
MAX_TRAPPING_PX = 10
MIN_INK_OPACITY = 0.1
MAX_INK_OPACITY = 1.0
MAX_FPS = 60
MAX_LOOP = 100
PAPER_PRESETS: tuple[tuple[str, str], ...] = (
    ("White (#FFFFFF)", "#FFFFFF"),
    ("Cream (#F7F4EA)", "#F7F4EA"),
    ("Kraft (#D7BE9A)", "#D7BE9A"),
    ("Custom", ""),
)
RENDER = Callable[[PipelineSpec], RGB8 | RGBA8]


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
        self.written: list[Path] = []
        self._settings = settings or QSettings()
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
        # One page per format, in FORMATS order: PNG, WebP and APNG carry no in-page
        # option (the flatten row below the stack covers them).
        self.stack.addWidget(QWidget(self.stack))
        self.stack.addWidget(QWidget(self.stack))
        self.stack.addWidget(QWidget(self.stack))
        self._build_svg_page()
        self._build_print_page()
        self._build_riso_page()
        self._build_gif_page()
        self._build_video_page()
        self.path_edit = QLineEdit(self)
        self.path_edit.setObjectName("export_path")
        browse = QPushButton(self._tr("Browse…"), self)
        browse.setObjectName("export_browse")
        browse.clicked.connect(self._on_browse)
        row = QHBoxLayout()
        row.addWidget(self.path_edit)
        row.addWidget(browse)
        self._build_flatten_row()
        self.report = QLabel(self)
        self.report.setObjectName("export_report")
        self.report.setWordWrap(True)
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

    def _build_svg_page(self) -> None:
        """Create the SVG page: cell size and background colour."""
        page = QWidget(self.stack)
        self.cell = QSpinBox(page)
        self.cell.setObjectName("export_cell")
        self.cell.setRange(1, MAX_CELL)
        self.cell.setValue(DEFAULT_CELL)
        self.background_edit = QLineEdit(page)
        self.background_edit.setObjectName("export_background")
        self.background_edit.setPlaceholderText(self._tr("#RRGGBB, empty for transparent"))
        form = QFormLayout(page)
        form.addRow(self._tr("Cell size"), self.cell)
        form.addRow(self._tr("Background"), self.background_edit)
        self.stack.addWidget(page)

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
        self.crop_marks = QCheckBox(self._tr("Crop marks"), page)
        self.crop_marks.setObjectName("export_crop_marks")
        self.separations = QCheckBox(self._tr("Separations"), page)
        self.separations.setObjectName("export_separations")
        form = QFormLayout(page)
        form.addRow(self._tr("Resolution"), self.dpi)
        form.addRow(self._tr("Bleed (mm)"), self.bleed)
        form.addRow(self.crop_marks)
        form.addRow(self.separations)
        self.stack.addWidget(page)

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
        form.addRow(self.riso_crop_marks)
        form.addRow(self._tr("Paper colour"), paper_row)
        form.addRow(self._tr("Max inks"), self.riso_max_inks)
        form.addRow(self._tr("Trapping (px)"), self.riso_trapping)
        form.addRow(self._tr("Ink opacity"), self.riso_opacity)
        form.addRow(self.riso_pdf)
        form.addRow(self.riso_plates)
        form.addRow(self.riso_preview)
        self.stack.addWidget(page)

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
        """Create the GIF page: frame rate and loop count."""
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
        self.stack.addWidget(page)

    def _build_video_page(self) -> None:
        """Create the video page: frame rate."""
        page = QWidget(self.stack)
        self.video_fps = QSpinBox(page)
        self.video_fps.setObjectName("export_video_fps")
        self.video_fps.setRange(1, MAX_FPS)
        self.video_fps.setValue(DEFAULT_FPS)
        form = QFormLayout(page)
        form.addRow(self._tr("Frame rate"), self.video_fps)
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

    def export_now(self) -> list[Path]:
        """Render at full resolution, write the file and return the paths written."""
        target = self.target_path()
        self._validate_before_render()
        target.parent.mkdir(parents=True, exist_ok=True)
        frames = self._frames_for_export()
        written = self._write(frames, target)
        self.written = written
        self._settings.setValue(EXPORT_DIR_KEY, str(target.parent))
        if written:
            lines = [self._tr("Exported {name}", name=path.name) for path in written]
            self.report.setText(REPORT_SEPARATOR.join(lines))
        else:
            self.report.setText(self._tr("No ink plates exported (image matches paper colour)."))
        return written

    def _frames_for_export(self) -> list[RGB8 | RGBA8]:
        """Return the injected sequence for animated formats, else one full render."""
        if self.frames and self.format() in ANIMATED_FORMATS:
            return self.frames
        self.report.setText(self._tr("Rendering at full resolution…"))
        return [self._render_full(self.spec)]

    def _write(self, frames: list[RGB8 | RGBA8], target: Path) -> list[Path]:
        """Write the selected format to target and return every file created."""
        kind = self.format()
        image = frames[0]
        flatten = self.flatten_background()
        if kind == "svg":
            # write_svg now supports both RGB and RGBA (skipping transparent pixels);
            # only flatten when an explicit opaque background colour was requested.
            bg_hex = self.background()
            if image.ndim == 3 and image.shape[2] == 4 and bg_hex is not None:
                try:
                    parse_hex_color(bg_hex)
                except ValueError:
                    bg_hex = None
                if bg_hex is not None:
                    image = flatten_image8(image, bg_hex)
            write_svg(image, target, cell=self.cell.value(), background=self.background())
        elif kind == "print":
            return write_print(
                image,
                target,
                dpi=self.dpi.value(),
                bleed_mm=self.bleed.value(),
                crop_marks=self.crop_marks.isChecked(),
                separations=self.separations.isChecked(),
            )
        elif kind == "riso":
            # write_riso expects (H, W, 3): an RGBA render is composited over the paper.
            if image.ndim == 3 and image.shape[2] == 4:
                paper = self.riso_paper.text().strip() or "#FFFFFF"
                image = flatten_image8(image, paper)
            return write_riso(
                image,
                target,
                dpi=self.riso_dpi.value(),
                bleed_mm=self.riso_bleed.value(),
                crop_marks=self.riso_crop_marks.isChecked(),
                paper_color=self.riso_paper.text().strip(),
                trapping_px=self.riso_trapping.value(),
                ink_opacity=self.riso_opacity.value(),
                max_inks=self.riso_max_inks.value(),
                pdf=self.riso_pdf.isChecked(),
                png_plates=self.riso_plates.isChecked(),
                preview=self.riso_preview.isChecked(),
            )
        elif kind == "webp":
            write_webp(image, target, flatten_bg=flatten)
        elif kind == "apng":
            write_apng(
                frames,
                target,
                fps=self.gif_fps.value(),
                loop=self.gif_loop.value(),
                flatten_bg=flatten,
            )
        elif kind == "gif":
            write_gif(
                frames,
                target,
                fps=self.gif_fps.value(),
                loop=self.gif_loop.value(),
                flatten_bg=flatten,
            )
        elif kind == "video":
            return self._write_video(frames, target)
        else:
            write_png(image, target, flatten_bg=flatten)
        return [target]

    def _write_video(self, frames: list[RGB8 | RGBA8], target: Path) -> list[Path]:
        """Write through the injected video writer; a missing encoder is an error."""
        if self._video_writer is None:
            raise ExportError(self._tr("No video writer available."))
        if not self._video_writer(frames, target, fps=self.video_fps.value()):
            reason = self._tr("No ffmpeg available.")
            raise ExportError(
                self._tr("Cannot write {path}: {error}", path=target.name, error=reason)
            )
        return [target]

    def _on_export(self) -> None:
        """Export with the current options and report the outcome in the dialog."""
        try:
            self.export_now()
        except (ExportError, OSError, ValueError) as exc:
            self.report.setText(str(exc))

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
        tr=tr,
    )
    dialog.exec()
    return dialog.written


__all__ = ["EXPORT_FORMAT_KEY", "ExportDialog", "ExportError", "FORMATS", "run_export_dialog"]
