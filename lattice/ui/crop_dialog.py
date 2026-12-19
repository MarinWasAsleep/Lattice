"""Lightweight Crop & Resize dialog for the print/portrait pre-treatment (Lot P0.5).

The dialog only collects framing options and applies the pure ``lattice.crop``
helpers to a fresh copy: it never mutates the source image and never imports
anything from the application window.
"""

from __future__ import annotations

import numpy as np
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from lattice.crop import ASPECT_RATIOS, crop_aspect, resize_image
from lattice.i18n import tr as _i18n_tr
from lattice.types import Image
from lattice.ui.worker import MAX_SOURCE_SIDE

ASPECT_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Free", "free"),
    ("1:1", "1:1"),
    ("4:5", "4:5"),
    ("16:9", "16:9"),
    ("9:16", "9:16"),
    ("A4", "A4"),
    ("A4 landscape", "A4_landscape"),
)
RESAMPLE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Lanczos", "lanczos"),
    ("Nearest", "nearest"),
)
MIN_OUTPUT_SIDE = 1
# The output side is capped like the source side: a 32768 px square float32 RGBA
# frame would allocate ~17 GB, so the dialog refuses anything above MAX_SOURCE_SIDE.
MAX_OUTPUT_SIDE = MAX_SOURCE_SIDE


class CropDialog(QDialog):
    """Crop an image to a named aspect ratio and optionally resize it."""

    def __init__(
        self,
        source: Image,
        parent: QWidget | None = None,
        *,
        tr=_i18n_tr,
    ) -> None:
        """Build the dialog around the immutable source image."""
        super().__init__(parent)
        self._tr = tr
        self.source = np.ascontiguousarray(np.array(source, dtype=np.float32, copy=True))
        if self.source.ndim != 3 or self.source.shape[2] not in (3, 4):
            raise ValueError(
                f"CropDialog expects an (H, W, 3) or (H, W, 4) image, "
                f"got shape {self.source.shape}"
            )
        height, width = int(self.source.shape[0]), int(self.source.shape[1])
        self._source_size = (width, height)
        self._syncing = False
        self.setWindowTitle(self._tr("Crop / Resize"))
        self._build(width, height)

    def _build(self, width: int, height: int) -> None:
        """Create the size readout, ratio, dimension and resample controls."""
        self.current_size_label = QLabel(self)
        self.current_size_label.setObjectName("crop_current_size")
        self.result_size_label = QLabel(self)
        self.result_size_label.setObjectName("crop_result_size")
        self.aspect_combo = QComboBox(self)
        self.aspect_combo.setObjectName("crop_aspect")
        for label, value in ASPECT_OPTIONS:
            self.aspect_combo.addItem(self._tr(label), value)
        self.aspect_combo.setCurrentIndex(0)
        self.width_spin = QSpinBox(self)
        self.width_spin.setObjectName("crop_width")
        self.width_spin.setRange(MIN_OUTPUT_SIDE, MAX_OUTPUT_SIDE)
        self.width_spin.setValue(width)
        self.height_spin = QSpinBox(self)
        self.height_spin.setObjectName("crop_height")
        self.height_spin.setRange(MIN_OUTPUT_SIDE, MAX_OUTPUT_SIDE)
        self.height_spin.setValue(height)
        self.keep_aspect = QCheckBox(self._tr("Keep aspect ratio"), self)
        self.keep_aspect.setObjectName("crop_keep_aspect")
        self.keep_aspect.setChecked(True)
        self.resample_combo = QComboBox(self)
        self.resample_combo.setObjectName("crop_resample")
        for label, value in RESAMPLE_OPTIONS:
            self.resample_combo.addItem(self._tr(label), value)
        self.resample_combo.setCurrentIndex(0)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText(
            self._tr("Apply")
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setObjectName("crop_apply")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(
            self._tr("Cancel")
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setObjectName(
            "crop_cancel"
        )
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)

        form = QFormLayout()
        form.addRow(self._tr("Current size"), self.current_size_label)
        form.addRow(self._tr("Aspect ratio"), self.aspect_combo)
        form.addRow(self._tr("Width (px)"), self.width_spin)
        form.addRow(self._tr("Height (px)"), self.height_spin)
        form.addRow(self.keep_aspect)
        form.addRow(self._tr("Resample"), self.resample_combo)
        form.addRow(self._tr("New size"), self.result_size_label)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.buttons)

        self.aspect_combo.currentIndexChanged.connect(self._on_aspect_changed)
        self.width_spin.valueChanged.connect(self._on_width_changed)
        self.height_spin.valueChanged.connect(self._on_height_changed)
        self._update_size_labels()

    def _ratio_pair(self, key: str) -> tuple[int, int] | None:
        """Return the (width, height) pair of key, or None for a free crop."""
        return ASPECT_RATIOS.get(key)

    def _cropped_size(self, key: str) -> tuple[int, int]:
        """Return the size of the source after cropping to key's ratio."""
        width, height = self._source_size
        pair = self._ratio_pair(key)
        if pair is None:
            return width, height
        target = float(pair[0]) / float(pair[1])
        if width / height > target:
            crop_w = max(1, min(width, int(round(height * target))))
            crop_h = height
        else:
            crop_w = width
            crop_h = max(1, min(height, int(round(width / target))))
        return crop_w, crop_h

    def _active_ratio(self) -> tuple[int, int]:
        """Return the width:height pair the dimension fields keep in step with."""
        key = str(self.aspect_combo.currentData() or "free")
        pair = self._ratio_pair(key)
        if pair is not None:
            return int(pair[0]), int(pair[1])
        width, height = self._source_size
        return max(1, width), max(1, height)

    def _size_text(self, width: int, height: int) -> str:
        """Return the compact size label, for example '512 x 512 px'."""
        return self._tr("{width} x {height} px", width=int(width), height=int(height))

    def _update_size_labels(self) -> None:
        """Refresh the current and computed output size labels."""
        current_w, current_h = self._source_size
        self.current_size_label.setText(self._size_text(current_w, current_h))
        self.result_size_label.setText(
            self._size_text(self.width_spin.value(), self.height_spin.value())
        )

    def _on_aspect_changed(self, _index: int) -> None:
        """Reset the dimension fields to the natural crop size of the ratio."""
        if self._syncing:
            return
        key = str(self.aspect_combo.currentData() or "free")
        new_w, new_h = self._cropped_size(key)
        self._syncing = True
        try:
            self.width_spin.blockSignals(True)
            self.height_spin.blockSignals(True)
            self.width_spin.setValue(new_w)
            self.height_spin.setValue(new_h)
        finally:
            self.width_spin.blockSignals(False)
            self.height_spin.blockSignals(False)
            self._syncing = False
        self._update_size_labels()

    def _on_width_changed(self, width: int) -> None:
        """Keep the height in step with the width while aspect locking is on."""
        if self._syncing:
            return
        if self.keep_aspect.isChecked():
            ratio_w, ratio_h = self._active_ratio()
            new_h = max(1, int(round(width * ratio_h / ratio_w)))
            self._syncing = True
            try:
                self.height_spin.blockSignals(True)
                self.height_spin.setValue(new_h)
            finally:
                self.height_spin.blockSignals(False)
                self._syncing = False
        self._update_size_labels()

    def _on_height_changed(self, height: int) -> None:
        """Keep the width in step with the height while aspect locking is on."""
        if self._syncing:
            return
        if self.keep_aspect.isChecked():
            ratio_w, ratio_h = self._active_ratio()
            new_w = max(1, int(round(height * ratio_w / ratio_h)))
            self._syncing = True
            try:
                self.width_spin.blockSignals(True)
                self.width_spin.setValue(new_w)
            finally:
                self.width_spin.blockSignals(False)
                self._syncing = False
        self._update_size_labels()

    def apply_to(self, image: Image) -> Image:
        """Return a fresh image cropped to the chosen ratio and resized as asked."""
        array = np.asarray(image)
        if (
            array.ndim != 3
            or array.shape[2] not in (3, 4)
            or array.shape[0] < 1
            or array.shape[1] < 1
        ):
            raise ValueError(
                f"apply_to expects an (H, W, 3) or (H, W, 4) image, "
                f"got shape {array.shape}"
            )
        ratio = str(self.aspect_combo.currentData() or "free")
        if ratio != "free":
            out = crop_aspect(array, ratio)
        else:
            out = np.ascontiguousarray(
                np.array(array, dtype=np.float32, copy=True)
            )
        target_w = int(self.width_spin.value())
        target_h = int(self.height_spin.value())
        height, width = int(out.shape[0]), int(out.shape[1])
        if (target_w, target_h) != (width, height):
            resample = str(self.resample_combo.currentData() or "lanczos")
            out = resize_image(
                out,
                width=target_w,
                height=target_h,
                keep_aspect=False,
                resample=resample,
            )
        return np.ascontiguousarray(out, dtype=np.float32)


__all__ = ["ASPECT_OPTIONS", "CropDialog", "RESAMPLE_OPTIONS"]
