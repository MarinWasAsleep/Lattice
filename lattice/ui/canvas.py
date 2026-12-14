"""Shared preview canvas with nearest-neighbour display and before/after/split modes."""

from __future__ import annotations

from typing import Literal

import numpy as np
from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QImage,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
    QTransform,
    QWheelEvent,
)
from PySide6.QtWidgets import QGraphicsPixmapItem, QGraphicsScene, QGraphicsView, QWidget

from lattice.types import RGB8, RGBA8

Mode = Literal["after", "before", "split"]

MODES: tuple[str, ...] = ("after", "before", "split")
MIN_ZOOM = 0.01
MAX_ZOOM = 32.0
WHEEL_STEP = 1.25
FIT_MARGIN = 2.0
DEFAULT_SPLIT_RATIO = 0.5
SPLIT_HANDLE_HIT_PX = 10
SPLIT_HANDLE_HALF_W = 8.0
SPLIT_HANDLE_HALF_H = 14.0
# Neutral checkerboard shown under a transparent image: deliberately desaturated so it
# never tints the colours the user is judging.
CHECKER_LIGHT = QColor(26, 26, 29)
CHECKER_DARK = QColor(36, 36, 40)
CHECKER_CELL = 8

_checker_texture: QPixmap | None = None


def _as_image8(image: RGB8 | RGBA8) -> RGB8 | RGBA8:
    """Validate a uint8 (H, W, 3) or (H, W, 4) array and return it contiguous."""
    array = np.asarray(image)
    if array.ndim != 3 or array.shape[2] not in (3, 4):
        raise ValueError(f"expected an (H, W, 3) or (H, W, 4) array, got shape {array.shape}")
    if array.dtype != np.uint8:
        if array.dtype.kind not in "iu":
            raise ValueError(f"expected a uint8 array, got dtype {array.dtype}")
        array = np.clip(array, 0, 255).astype(np.uint8)
    return np.ascontiguousarray(array)


# Backwards-compatible alias: other modules still import the old helper name.
_as_rgb8 = _as_image8


def _checker_pixmap() -> QPixmap:
    """Return the shared 16x16 checkerboard texture, built once on first use."""
    global _checker_texture
    if _checker_texture is None:
        size = CHECKER_CELL * 2
        texture = QPixmap(size, size)
        painter = QPainter(texture)
        painter.fillRect(0, 0, CHECKER_CELL, CHECKER_CELL, CHECKER_LIGHT)
        painter.fillRect(CHECKER_CELL, 0, CHECKER_CELL, CHECKER_CELL, CHECKER_DARK)
        painter.fillRect(0, CHECKER_CELL, CHECKER_CELL, CHECKER_CELL, CHECKER_DARK)
        painter.fillRect(
            CHECKER_CELL, CHECKER_CELL, CHECKER_CELL, CHECKER_CELL, CHECKER_LIGHT
        )
        painter.end()
        _checker_texture = texture
    return _checker_texture


def _has_transparency(image: RGB8 | RGBA8) -> bool:
    """Return True when image carries a 4th channel with at least one pixel below opaque."""
    return bool(image.shape[2] == 4 and np.any(image[:, :, 3] < 255))


def _with_alpha(image: RGB8 | RGBA8) -> RGBA8:
    """Return image as RGBA, giving a 3-channel image a fully opaque alpha plane."""
    if image.shape[2] == 4:
        return image
    alpha = np.full(image.shape[:2] + (1,), 255, dtype=np.uint8)
    return np.ascontiguousarray(np.concatenate([image, alpha], axis=2))


def _pixels(image: QImage) -> np.ndarray:
    """Return a writable (height, bytesPerLine) uint8 view of the image pixels."""
    height = image.height()
    return np.frombuffer(image.bits(), dtype=np.uint8).reshape(height, image.bytesPerLine())


class PreviewCanvas(QGraphicsView):
    """Zoomable, pannable preview of the rendered image with a split view."""

    zoom_changed = Signal(float)
    split_ratio_changed = Signal(float)
    mode_changed = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self._item = QGraphicsPixmapItem()
        self._item.setTransformationMode(Qt.TransformationMode.FastTransformation)
        self._scene.addItem(self._item)
        self._after: RGB8 | RGBA8 | None = None
        self._before: RGB8 | RGBA8 | None = None
        self._buffer: QImage | None = None
        self._has_alpha = False
        self._mode: Mode = "after"
        self._last_non_split_mode: Mode = "after"
        self._split_ratio: float = DEFAULT_SPLIT_RATIO
        self._zoom = 1.0
        self._fitted = True
        self._panning = False
        self._dragging_split = False
        self._pan_origin = QPoint()
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        self.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setMouseTracking(True)
        # Strictly neutral grey: any tint in the canvas would sit behind the user's image and
        # shift their judgement of its colours.
        self.setBackgroundBrush(QColor(28, 28, 28))
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setFrameShape(QGraphicsView.Shape.NoFrame)

    def set_image(self, image: RGB8 | RGBA8) -> None:
        """Set the rendered (after) image and refresh the display."""
        previous = None if self._after is None else self._after.shape[:2]
        self._after = _as_image8(image)
        self._refresh()
        if previous is None or (self._fitted and self._after.shape[:2] != previous):
            self.zoom_fit()

    def set_original(self, image: RGB8 | RGBA8 | None) -> None:
        """Set the source (before) image, or None to clear it."""
        self._before = None if image is None else _as_image8(image)
        self._refresh()

    def set_mode(self, mode: Mode) -> None:
        """Switch the preview between the after, before and split views."""
        if mode not in MODES:
            raise ValueError(f"unknown mode {mode!r}")
        changed = mode != self._mode
        self._mode = mode
        if mode != "split":
            self._last_non_split_mode = mode
            self._dragging_split = False
            self.unsetCursor()
        self._refresh()
        self.viewport().update()
        if changed:
            self.mode_changed.emit(mode)

    def mode(self) -> Mode:
        """Return the active preview mode."""
        return self._mode

    def split_mode(self) -> bool:
        """Return True when the draggable before/after split curtain is active."""
        return self._mode == "split"

    def set_split_mode(self, enabled: bool) -> None:
        """Enable or disable split mode, restoring the previous non-split mode when disabled."""
        if enabled:
            self.set_mode("split")
        elif self._mode == "split":
            self.set_mode(self._last_non_split_mode)

    def toggle_split_mode(self) -> bool:
        """Toggle split mode and return the new active state."""
        self.set_split_mode(not self.split_mode())
        return self.split_mode()

    def split_ratio(self) -> float:
        """Return the horizontal curtain position in [0.0, 1.0]."""
        return self._split_ratio

    def set_split_ratio(self, ratio: float) -> None:
        """Set the split curtain ratio, clamped to [0.0, 1.0], and refresh the view."""
        clamped = float(min(max(float(ratio), 0.0), 1.0))
        if clamped == self._split_ratio:
            return
        self._split_ratio = clamped
        if self._mode == "split":
            self._refresh()
        self.viewport().update()
        self.split_ratio_changed.emit(clamped)

    def qimage(self) -> QImage | None:
        """Return the QImage buffer the canvas displays, or None when it is empty."""
        return self._buffer

    def after_qimage(self) -> QImage | None:
        """Return a copy of the rendered (after) image as a QImage, regardless of view mode."""
        if self._after is None:
            return None
        height, width = self._after.shape[:2]
        channels = self._after.shape[2]
        data = np.ascontiguousarray(self._after, dtype=np.uint8)
        fmt = QImage.Format.Format_RGBA8888 if channels == 4 else QImage.Format.Format_RGB888
        return QImage(data.data, width, height, width * channels, fmt).copy()

    def zoom(self) -> float:
        """Return the current zoom factor (1.0 is one image pixel per screen pixel)."""
        return self._zoom

    def set_zoom(self, f: float) -> None:
        """Set the zoom factor, clamped to the supported range."""
        factor = float(min(max(float(f), MIN_ZOOM), MAX_ZOOM))
        self._zoom = factor
        self._fitted = False
        self.setTransform(QTransform().scale(factor, factor))
        self.zoom_changed.emit(factor)

    def zoom_fit(self) -> None:
        """Scale the image so that it fits entirely inside the viewport."""
        rect = self._scene.sceneRect()
        if rect.isEmpty():
            return
        viewport = self.viewport().size()
        scale_x = (viewport.width() - FIT_MARGIN) / rect.width()
        scale_y = (viewport.height() - FIT_MARGIN) / rect.height()
        self.set_zoom(min(scale_x, scale_y))
        self._fitted = True

    def _refresh(self) -> None:
        """Rebuild the displayed pixmap from the current images and mode."""
        after = self._after
        if after is None:
            self._item.setPixmap(QPixmap())
            self._scene.setSceneRect(QRectF())
            self._has_alpha = False
            return
        self._compose(after)
        pixmap = QPixmap.fromImage(self._buffer)
        self._item.setPixmap(pixmap)
        self._scene.setSceneRect(QRectF(pixmap.rect()))
        self.viewport().update()

    def _compose(self, after: RGB8 | RGBA8) -> None:
        """Write the image matching the current mode into the display buffer."""
        before = self._before
        paired = before is not None and before.shape[:2] == after.shape[:2]
        if paired and self._mode == "before":
            self._blit(before)
            self._has_alpha = _has_transparency(before)
            return
        if paired and self._mode == "split":
            # A mixed RGB/RGBA pair cannot be copied into one buffer as is: promote the
            # 3-channel side to opaque RGBA, so the split shows both halves correctly.
            if before.shape[2] == after.shape[2]:
                left, right = before, after
            else:
                left = _with_alpha(before) if before.shape[2] == 3 else before
                right = _with_alpha(after) if after.shape[2] == 3 else after
            self._blit(right)
            self._blit_left(left)
            self._has_alpha = _has_transparency(left) or _has_transparency(right)
            return
        self._blit(after)
        self._has_alpha = _has_transparency(after)

    def _blit(self, image: RGB8 | RGBA8) -> None:
        """Copy image into the display buffer, reallocating it only when needed."""
        height, width = image.shape[:2]
        channels = image.shape[2]
        fmt = QImage.Format.Format_RGBA8888 if channels == 4 else QImage.Format.Format_RGB888
        buffer = self._buffer
        if (
            buffer is None
            or buffer.width() != width
            or buffer.height() != height
            or buffer.format() != fmt
        ):
            buffer = QImage(width, height, fmt)
            self._buffer = buffer
        row = width * channels
        view = _pixels(buffer)
        view[:, :row] = image.reshape(height, row)
        if view.shape[1] > row:
            view[:, row:] = 0

    def _split_active(self) -> bool:
        """Return True when split mode has paired before and after images of matching size."""
        after = self._after
        before = self._before
        return (
            self._mode == "split"
            and after is not None
            and before is not None
            and before.shape[:2] == after.shape[:2]
        )

    def _split_column(self, width: int) -> int:
        """Return the pixel column where the before image ends and after begins."""
        return max(0, min(width, int(width * self._split_ratio + 0.5)))

    def _split_scene_x(self) -> float:
        """Return the scene x coordinate of the split divider."""
        if self._after is None:
            return 0.0
        return float(self._split_column(self._after.shape[1]))

    def _is_near_split_line(self, viewport_pos: QPoint) -> bool:
        """Return True when viewport_pos is within the grab tolerance of the split divider."""
        if not self._split_active() or self._after is None:
            return False
        height = float(self._after.shape[0])
        line_x = self._split_scene_x()
        top_pt = self.mapFromScene(QPointF(line_x, 0.0))
        bot_pt = self.mapFromScene(QPointF(line_x, height))
        min_y = min(top_pt.y(), bot_pt.y()) - SPLIT_HANDLE_HIT_PX
        max_y = max(top_pt.y(), bot_pt.y()) + SPLIT_HANDLE_HIT_PX
        return (
            abs(viewport_pos.x() - top_pt.x()) <= SPLIT_HANDLE_HIT_PX
            and min_y <= viewport_pos.y() <= max_y
        )

    def _update_split_from_viewport(self, viewport_pos: QPoint) -> None:
        """Map viewport_pos onto the image width and update split_ratio accordingly."""
        if self._after is None or self._after.shape[1] <= 0:
            return
        scene_x = self.mapToScene(viewport_pos).x()
        self.set_split_ratio(scene_x / float(self._after.shape[1]))

    def _blit_left(self, image: RGB8 | RGBA8) -> None:
        """Copy the left portion of image up to split_ratio into the display buffer."""
        buffer = self._buffer
        if buffer is None:
            return
        height, width = image.shape[:2]
        channels = image.shape[2]
        if buffer.width() != width or buffer.height() != height:
            return
        split_bytes = self._split_column(width) * channels
        if split_bytes > 0:
            row = width * channels
            _pixels(buffer)[:, :split_bytes] = image.reshape(height, row)[:, :split_bytes]

    def drawBackground(self, painter: QPainter, rect: QRectF) -> None:
        """Paint the neutral checkerboard under the image when it carries transparency."""
        super().drawBackground(painter, rect)
        if not self._has_alpha or self._after is None:
            return
        height, width = self._after.shape[:2]
        image_rect = QRectF(0.0, 0.0, float(width), float(height))
        visible = rect.intersected(image_rect)
        if visible.isEmpty():
            return
        # The brush transform is the inverse of the zoom, so one checker cell always
        # covers eight screen pixels whatever the zoom level is.
        inverse = 1.0 / max(self._zoom, MIN_ZOOM)
        brush = QBrush(_checker_pixmap())
        brush.setTransform(QTransform().scale(inverse, inverse))
        painter.fillRect(visible, brush)

    def wheelEvent(self, event: QWheelEvent) -> None:
        """Zoom around the cursor with the mouse wheel."""
        delta = event.angleDelta().y()
        if delta == 0:
            event.ignore()
            return
        factor = WHEEL_STEP if delta > 0 else 1.0 / WHEEL_STEP
        self.zoom_around(event.position(), self._zoom * factor)
        event.accept()

    def zoom_around(self, position: QPointF, f: float) -> None:
        """Set the zoom factor while keeping the scene point under position fixed."""
        anchor = self.mapToScene(position.toPoint())
        self.set_zoom(f)
        offset = self.mapFromScene(anchor) - position.toPoint()
        horizontal = self.horizontalScrollBar()
        vertical = self.verticalScrollBar()
        horizontal.setValue(horizontal.value() + offset.x())
        vertical.setValue(vertical.value() + offset.y())

    def mousePressEvent(self, event: QMouseEvent) -> None:
        """Drag the split divider when grabbing it, or pan on a left/middle press."""
        position = event.position().toPoint()
        if event.button() == Qt.MouseButton.LeftButton and self._is_near_split_line(position):
            self._dragging_split = True
            self.setCursor(Qt.CursorShape.SizeHorCursor)
            self._update_split_from_viewport(position)
            event.accept()
            return
        if event.button() in (Qt.MouseButton.LeftButton, Qt.MouseButton.MiddleButton):
            self._panning = True
            self._pan_origin = position
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        """Move the split divider, pan the view, or update the hover cursor."""
        position = event.position().toPoint()
        if self._dragging_split:
            self._update_split_from_viewport(position)
            event.accept()
            return
        if self._panning:
            delta = position - self._pan_origin
            self._pan_origin = position
            horizontal = self.horizontalScrollBar()
            vertical = self.verticalScrollBar()
            horizontal.setValue(horizontal.value() - delta.x())
            vertical.setValue(vertical.value() - delta.y())
            event.accept()
            return
        if self._is_near_split_line(position):
            self.setCursor(Qt.CursorShape.SizeHorCursor)
        else:
            self.unsetCursor()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        """Finish dragging the split divider or panning when the button is released."""
        if self._dragging_split and event.button() == Qt.MouseButton.LeftButton:
            self._dragging_split = False
            if self._is_near_split_line(event.position().toPoint()):
                self.setCursor(Qt.CursorShape.SizeHorCursor)
            else:
                self.unsetCursor()
            event.accept()
            return
        if self._panning and event.button() in (
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.MiddleButton,
        ):
            self._panning = False
            if self._is_near_split_line(event.position().toPoint()):
                self.setCursor(Qt.CursorShape.SizeHorCursor)
            else:
                self.unsetCursor()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def drawForeground(self, painter: QPainter, rect: QRectF) -> None:
        """Draw the draggable divider line and centred grip handle in split view."""
        super().drawForeground(painter, rect)
        if not self._split_active() or self._after is None:
            return
        height = float(self._after.shape[0])
        x = self._split_scene_x()
        mid_y = height * 0.5
        inv = 1.0 / max(self._zoom, MIN_ZOOM)

        painter.save()
        # Dark halo behind a crisp white divider line so it stays visible on bright and dark images.
        halo_pen = QPen(QColor(0, 0, 0, 170), 3.0)
        halo_pen.setCosmetic(True)
        painter.setPen(halo_pen)
        painter.drawLine(QPointF(x, 0.0), QPointF(x, height))

        line_pen = QPen(QColor(255, 255, 255, 230), 1.0)
        line_pen.setCosmetic(True)
        painter.setPen(line_pen)
        painter.drawLine(QPointF(x, 0.0), QPointF(x, height))

        # Centred grip pill scaled inversely by zoom so it stays compact on screen.
        hw = SPLIT_HANDLE_HALF_W * inv
        hh = SPLIT_HANDLE_HALF_H * inv
        handle_rect = QRectF(x - hw, mid_y - hh, 2.0 * hw, 2.0 * hh)
        border_pen = QPen(QColor(255, 255, 255, 230), 1.5)
        border_pen.setCosmetic(True)
        painter.setPen(border_pen)
        painter.setBrush(QBrush(QColor(28, 28, 28, 220)))
        painter.drawRoundedRect(handle_rect, 4.0 * inv, 4.0 * inv)

        # Left and right chevrons inside the handle.
        arrow_dx = 3.5 * inv
        arrow_dy = 3.0 * inv
        arrow_off = 2.0 * inv
        painter.drawLine(
            QPointF(x - arrow_off, mid_y - arrow_dy),
            QPointF(x - arrow_off - arrow_dx, mid_y),
        )
        painter.drawLine(
            QPointF(x - arrow_off - arrow_dx, mid_y),
            QPointF(x - arrow_off, mid_y + arrow_dy),
        )
        painter.drawLine(
            QPointF(x + arrow_off, mid_y - arrow_dy),
            QPointF(x + arrow_off + arrow_dx, mid_y),
        )
        painter.drawLine(
            QPointF(x + arrow_off + arrow_dx, mid_y),
            QPointF(x + arrow_off, mid_y + arrow_dy),
        )
        painter.restore()
