"""Text-as-Source dialog: turn a string into an image source for the pipeline (Lot P1.6A).

The dialog wraps :func:`lattice.text_source.render_text_source`: the user types text,
picks canvas size, font size, alignment and colours, sees a live miniature, and the
accepted dialog hands the rendered float32 image (RGB or RGBA) to the caller. The
render itself lives in the Qt-free core module, so the CLI and the tests can produce
the same image; this file only owns the widgets.
"""

from __future__ import annotations

import numpy as np
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QImage, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from lattice import color
from lattice.i18n import tr as _i18n_tr
from lattice.text_source import ALIGNMENTS, render_text_source
from lattice.types import Image

DEFAULT_TEXT = "LATTICE"
DEFAULT_WIDTH, DEFAULT_HEIGHT = 800, 600
MIN_CANVAS, MAX_CANVAS = 16, 4096
MIN_FONT, MAX_FONT = 8, 512
DEFAULT_FONT_SIZE = 96
DEFAULT_FG, DEFAULT_BG = "#FFFFFF", "#000000"
PREVIEW_MAX_W, PREVIEW_MAX_H = 280, 180
PREVIEW_DEBOUNCE_MS = 120
EDIT_MAX_HEIGHT = 84
# Neutral grey checkerboard (26/36) shown behind a transparent RGBA preview.
CHECKER_DARK, CHECKER_LIGHT, CHECKER_CELL = 26, 36, 8


def _canvas_padding(width: int, height: int) -> int:
    """Return the render padding proportional to the canvas, capped at 32 px.

    Scaling the padding with min(width, height) keeps even a 16..64 px canvas
    renderable: 2 * padding always stays well below the smallest side.
    """
    return min(32, max(0, min(width, height) // 8))


def _qimage(image: Image) -> QImage:
    """Return a QImage copy of a float32 (H, W, 3) or (H, W, 4) image."""
    array = np.asarray(image)
    if array.ndim == 3 and array.shape[2] == 4:
        data = color.to_rgba8(np.ascontiguousarray(array, dtype=np.float32))
        format_ = QImage.Format.Format_RGBA8888
        channels = 4
    else:
        data = color.to_rgb8(np.ascontiguousarray(array, dtype=np.float32))
        format_ = QImage.Format.Format_RGB888
        channels = 3
    buffer = np.ascontiguousarray(data, dtype=np.uint8).tobytes()
    height, width = data.shape[:2]
    # Explicit stride: Qt would align RGB888 scanlines to 4 bytes and shear odd widths.
    return QImage(buffer, width, height, width * channels, format_).copy()


def _flatten_rgba_preview(image: Image) -> Image:
    """Compose an RGBA image over a neutral 26/36 grey checkerboard for display."""
    array = np.asarray(image, dtype=np.float32)
    height, width = array.shape[:2]
    ys, xs = np.mgrid[0:height, 0:width]
    light = (xs // CHECKER_CELL + ys // CHECKER_CELL) % 2 == 0
    checker = np.where(light, CHECKER_LIGHT / 255.0, CHECKER_DARK / 255.0)
    alpha = array[..., 3:4]
    rgb = array[..., :3] * alpha + checker[..., None] * (1.0 - alpha)
    return np.ascontiguousarray(rgb, dtype=np.float32)


def _hex_to_qcolor(text: str) -> QColor:
    """Parse #RRGGBB or #RRGGBBAA into a QColor; the 8-digit alpha is AA (RGBA, not ARGB)."""
    digits = text.strip().lstrip("#")
    try:
        if len(digits) == 6:
            return QColor.fromRgb(
                int(digits[0:2], 16), int(digits[2:4], 16), int(digits[4:6], 16)
            )
        if len(digits) == 8:
            return QColor.fromRgb(
                int(digits[0:2], 16),
                int(digits[2:4], 16),
                int(digits[4:6], 16),
                int(digits[6:8], 16),
            )
    except ValueError:
        pass
    return QColor()


def _qcolor_to_hex(color: QColor) -> str:
    """Return color as #RRGGBB, or #RRGGBBAA when its alpha is below 255."""
    if color.alpha() >= 255:
        return color.name().upper()
    return f"#{color.red():02X}{color.green():02X}{color.blue():02X}{color.alpha():02X}"


class TextSourceDialog(QDialog):
    """Modal dialog rendering text into a float image through render_text_source."""

    def __init__(self, parent: QWidget | None = None, *, tr=_i18n_tr) -> None:
        """Build the dialog with the default text LATTICE and a 800x600 canvas."""
        super().__init__(parent)
        self._tr = tr
        self._result: np.ndarray | None = None
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.timeout.connect(self.update_preview)
        self.setWindowTitle(self._tr("Text as source"))
        self._build()
        self.update_preview()

    def _build(self) -> None:
        """Create every control, the preview, the error line and the OK/Cancel buttons."""
        self.text_edit = QPlainTextEdit(self)
        self.text_edit.setObjectName("text_source_edit")
        self.text_edit.setPlainText(DEFAULT_TEXT)
        self.text_edit.setMaximumHeight(EDIT_MAX_HEIGHT)

        self.width_spin = QSpinBox(self)
        self.width_spin.setObjectName("text_source_width")
        self.width_spin.setRange(MIN_CANVAS, MAX_CANVAS)
        self.width_spin.setValue(DEFAULT_WIDTH)
        self.height_spin = QSpinBox(self)
        self.height_spin.setObjectName("text_source_height")
        self.height_spin.setRange(MIN_CANVAS, MAX_CANVAS)
        self.height_spin.setValue(DEFAULT_HEIGHT)

        self.font_size_spin = QSpinBox(self)
        self.font_size_spin.setObjectName("text_source_font_size")
        self.font_size_spin.setRange(MIN_FONT, MAX_FONT)
        self.font_size_spin.setValue(DEFAULT_FONT_SIZE)
        self.auto_fit_check = QCheckBox(self._tr("Auto-fit to canvas"), self)
        self.auto_fit_check.setObjectName("text_source_auto_fit")
        self.auto_fit_check.setChecked(True)

        self.align_combo = QComboBox(self)
        self.align_combo.setObjectName("text_source_align")
        for align in ALIGNMENTS:
            self.align_combo.addItem(self._tr(align.capitalize()), align)
        self.align_combo.setCurrentIndex(max(0, self.align_combo.findData("center")))

        self.fg_edit = QLineEdit(DEFAULT_FG, self)
        self.fg_edit.setObjectName("text_source_fg")
        self.fg_button = QPushButton(self._tr("Pick…"), self)
        self.fg_button.setObjectName("text_source_fg_button")
        self.fg_button.clicked.connect(lambda: self._pick_color(self.fg_edit))
        fg_row = QHBoxLayout()
        fg_row.setContentsMargins(0, 0, 0, 0)
        fg_row.addWidget(self.fg_edit)
        fg_row.addWidget(self.fg_button)

        self.bg_edit = QLineEdit(DEFAULT_BG, self)
        self.bg_edit.setObjectName("text_source_bg")
        self.bg_button = QPushButton(self._tr("Pick…"), self)
        self.bg_button.setObjectName("text_source_bg_button")
        self.bg_button.clicked.connect(lambda: self._pick_color(self.bg_edit))
        bg_row = QHBoxLayout()
        bg_row.setContentsMargins(0, 0, 0, 0)
        bg_row.addWidget(self.bg_edit)
        bg_row.addWidget(self.bg_button)
        self.transparent_check = QCheckBox(self._tr("Transparent background"), self)
        self.transparent_check.setObjectName("text_source_transparent")
        self.transparent_check.setChecked(False)
        self.transparent_check.toggled.connect(self._on_transparent_toggled)
        self._on_transparent_toggled(False)

        self.preview_label = QLabel(self)
        self.preview_label.setObjectName("text_source_preview")
        self.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_label.setMinimumSize(PREVIEW_MAX_W, PREVIEW_MAX_H)
        self.preview_label.setFrameShape(QLabel.Shape.StyledPanel)
        self.error_label = QLabel(self)
        self.error_label.setObjectName("text_source_error")
        self.error_label.setWordWrap(True)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, self
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText(self._tr("Create"))
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(self._tr("Cancel"))
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)

        form = QFormLayout()
        form.addRow(self._tr("Text"), self.text_edit)
        size_row = QHBoxLayout()
        size_row.addWidget(self.width_spin)
        size_row.addWidget(self.height_spin)
        form.addRow(self._tr("Canvas (px)"), size_row)
        font_row = QHBoxLayout()
        font_row.addWidget(self.font_size_spin)
        font_row.addWidget(self.auto_fit_check)
        form.addRow(self._tr("Font size"), font_row)
        form.addRow(self._tr("Align"), self.align_combo)
        form.addRow(self._tr("Foreground"), fg_row)
        form.addRow(self._tr("Background"), bg_row)
        form.addRow(self.transparent_check)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.preview_label)
        layout.addWidget(self.error_label)
        layout.addWidget(self.buttons)

        self.text_edit.textChanged.connect(self._schedule_preview)
        self.width_spin.valueChanged.connect(self._schedule_preview)
        self.height_spin.valueChanged.connect(self._schedule_preview)
        self.font_size_spin.valueChanged.connect(self._schedule_preview)
        self.auto_fit_check.toggled.connect(self._schedule_preview)
        self.align_combo.currentIndexChanged.connect(self._schedule_preview)
        self.fg_edit.textEdited.connect(self._schedule_preview)
        self.bg_edit.textEdited.connect(self._schedule_preview)
        self.transparent_check.toggled.connect(self._schedule_preview)

    def _schedule_preview(self) -> None:
        """Debounce the preview refresh by 120 ms while the user is typing."""
        self._preview_timer.start(PREVIEW_DEBOUNCE_MS)

    def _on_transparent_toggled(self, checked: bool) -> None:
        """Disable the background colour fields while the canvas is transparent."""
        self.bg_edit.setEnabled(not checked)
        self.bg_button.setEnabled(not checked)

    def _pick_color(self, edit: QLineEdit) -> None:
        """Open a colour dialog and write the chosen hex (#RRGGBB or #RRGGBBAA) into edit."""
        current = _hex_to_qcolor(edit.text())
        if not current.isValid():
            current = QColor(DEFAULT_FG)
        chosen = QColorDialog.getColor(
            current,
            self,
            self._tr("Colour"),
            QColorDialog.ColorDialogOption.ShowAlphaChannel,
        )
        if chosen.isValid():
            edit.setText(_qcolor_to_hex(chosen))
            self.update_preview()

    def _show_error(self, message: str) -> None:
        """Show message in the error label, or clear it when empty."""
        self.error_label.setText(message)

    def _options(
        self,
        width: int,
        height: int,
        *,
        font_size: int | None = None,
        padding: int | None = None,
    ) -> dict[str, object]:
        """Return the render_text_source kwargs for the current widget state."""
        if padding is None:
            padding = _canvas_padding(int(width), int(height))
        if font_size is None:
            font_size = int(self.font_size_spin.value())
        return {
            "width": int(width),
            "height": int(height),
            "font_size": int(font_size),
            "padding": int(padding),
            "fg": self.fg_edit.text().strip(),
            "bg": None if self.transparent_check.isChecked() else self.bg_edit.text().strip(),
            "align": str(self.align_combo.currentData() or "center"),
            "auto_fit": self.auto_fit_check.isChecked(),
        }

    def render_image(self) -> np.ndarray | None:
        """Render the current text at the full canvas size; None on invalid input.

        A ValueError (empty text, bad hex, impossible size) or an OSError (unreadable
        font) is reported in the error label and returns None instead of raising.
        """
        try:
            image = render_text_source(
                self.text_edit.toPlainText(),
                **self._options(
                    int(self.width_spin.value()), int(self.height_spin.value())
                ),
            )
        except (ValueError, OSError) as exc:
            self._show_error(str(exc))
            return None
        self._show_error("")
        return np.ascontiguousarray(image, dtype=np.float32)

    def result_image(self) -> np.ndarray | None:
        """Return the rendered image after the dialog was accepted, else None."""
        return self._result

    def accept(self) -> None:
        """Render once more and accept only when the render succeeded."""
        image = self.render_image()
        if image is None:
            return
        self._result = image
        super().accept()

    def update_preview(self) -> None:
        """Refresh the miniature now, shrinking the canvas so keystrokes stay responsive.

        The padding and the font size scale with the preview factor, so a wide flat
        canvas (1024x200, 1920x300) never hits "padding leaves no room" and the
        miniature stays faithful to the final render even without auto-fit.
        """
        width = int(self.width_spin.value())
        height = int(self.height_spin.value())
        scale = min(1.0, PREVIEW_MAX_W / width, PREVIEW_MAX_H / height)
        preview_w = max(MIN_CANVAS, int(width * scale))
        preview_h = max(MIN_CANVAS, int(height * scale))
        padding = max(0, round(_canvas_padding(width, height) * scale))
        font_size = max(6, round(int(self.font_size_spin.value()) * scale))
        try:
            image = render_text_source(
                self.text_edit.toPlainText(),
                **self._options(preview_w, preview_h, font_size=font_size, padding=padding),
            )
        except (ValueError, OSError) as exc:
            self.preview_label.setPixmap(QPixmap())
            self.preview_label.setText(self._tr("Nothing to preview"))
            self._show_error(str(exc))
            return
        self._show_error("")
        if image.ndim == 3 and image.shape[2] == 4:
            # Transparent canvas: show it over the checkerboard so dark ink stays readable.
            image = _flatten_rgba_preview(image)
        pixmap = QPixmap.fromImage(_qimage(image))
        self.preview_label.setText("")
        self.preview_label.setPixmap(pixmap)


def ask_text_source(parent: QWidget | None = None, *, tr=_i18n_tr) -> np.ndarray | None:
    """Open the dialog modally and return the accepted image, or None when cancelled."""
    dialog = TextSourceDialog(parent, tr=tr)
    if dialog.exec() == QDialog.DialogCode.Accepted:
        return dialog.result_image()
    return None


__all__ = ["TextSourceDialog", "ask_text_source"]
