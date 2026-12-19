"""HSV colour wheel, brightness bar and the popover that edits a swatch colour.

The widget set is deliberately small and self-contained: a ``ColorWheel`` paints the
hue/saturation disk, a ``ValueSlider`` paints the black-to-colour brightness bar, and
``ColorWheelPopover`` assembles both with a hex field, a preview chip and two helper
buttons. Every widget emits a plain normalised ``#RRGGBB`` string (or the
``transparent`` keyword), so the inspector can keep its own colour list without knowing
about HSV.

While the user drags the wheel or the brightness bar, the widgets' own hue, saturation
and value are the source of truth: the colour is never re-derived from the hex string,
so sliding the brightness down to black does not lose the hue and saturation, and a wheel
click on a black swatch lifts the brightness back to full so a colour can be picked at
once. An optional eyedropper hook lets a canvas supply screen colours without the popover
reading the screen itself (which fails under Wayland).

The wheel image is rendered once per resize as a supersampled numpy array, then cached as
a pixmap: dragging only repaints the reticle, never the 168x168 gradient.
"""

from __future__ import annotations

import math
import re

import numpy as np
from PySide6.QtCore import QPoint, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QGuiApplication,
    QImage,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from lattice.i18n import tr

HEX_RE = re.compile(r"#?([0-9a-fA-F]{6})")
MAX_HUE = 360.0
# Below this brightness a wheel click cannot produce a visible colour, so it is lifted
# to full brightness instead: picking from a black swatch works on the first click.
BLACK_LIFT_THRESHOLD = 0.01


def clamp01(value: float) -> float:
    """Clamp a float into the closed unit interval."""
    return max(0.0, min(1.0, float(value)))


def normalize_hex(value: object) -> str | None:
    """Return ``#RRGGBB`` in uppercase, ``transparent``, or None when the text is invalid."""
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() == "transparent":
        return "transparent"
    match = HEX_RE.fullmatch(text)
    if match is None:
        return None
    return "#" + match.group(1).upper()


def hsv_to_hex(hue: float, saturation: float, value: float) -> str:
    """Convert HSV (hue in degrees) into an uppercase ``#RRGGBB`` string."""
    h = (float(hue) % MAX_HUE) / MAX_HUE
    color = QColor.fromHsvF(h, clamp01(saturation), clamp01(value))
    if not color.isValid():
        color = QColor.fromHsvF(0.0, 0.0, clamp01(value))
    return color.name(QColor.NameFormat.HexRgb).upper()


def hsv_from_rgb(value: object) -> tuple[float, float, float] | None:
    """Return (hue, saturation, value) for a hex colour, or None when invalid."""
    normalized = normalize_hex(value)
    if normalized is None or normalized == "transparent":
        return None
    color = QColor(normalized)
    if not color.isValid():
        return None
    hue, saturation, brightness, _alpha = color.getHsvF()
    if hue < 0.0:
        hue = 0.0
    return (hue * MAX_HUE % MAX_HUE, saturation, brightness)


def _hsv_array(hue: np.ndarray, sat: np.ndarray, val: np.ndarray) -> np.ndarray:
    """Vectorised HSV to RGB, every input and output in [0, 1]."""
    h6 = hue * 6.0
    index = np.floor(h6).astype(np.int64) % 6
    frac = h6 - np.floor(h6)
    p = val * (1.0 - sat)
    q = val * (1.0 - frac * sat)
    t = val * (1.0 - (1.0 - frac) * sat)
    red = np.select(
        [index == 0, index == 1, index == 2, index == 3, index == 4, index == 5],
        [val, q, p, p, t, val],
    )
    green = np.select(
        [index == 0, index == 1, index == 2, index == 3, index == 4, index == 5],
        [t, val, val, q, p, p],
    )
    blue = np.select(
        [index == 0, index == 1, index == 2, index == 3, index == 4, index == 5],
        [p, p, t, val, val, q],
    )
    return np.stack([red, green, blue], axis=-1)


class ColorWheel(QWidget):
    """A circular HSV disk: angle is hue, radius is saturation.

    Clicking or dragging anywhere in the disk emits ``hs_changed`` in real time; the
    widget never owns the selected colour beyond its hue and saturation.
    """

    hs_changed = Signal(float, float)
    released = Signal()

    MARGIN = 6

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("color_wheel")
        self.setMinimumSize(80, 80)
        self._hue = 0.0
        self._saturation = 1.0
        self._dragging = False
        self._pixmap: QPixmap | None = None
        self._cache_size = QSize(-1, -1)

    def sizeHint(self) -> QSize:  # noqa: N802 (Qt signature)
        return QSize(168, 168)

    def hue(self) -> float:
        """Return the selected hue in degrees, in [0, 360)."""
        return self._hue

    def saturation(self) -> float:
        """Return the selected saturation in [0, 1]."""
        return self._saturation

    def set_hs(self, hue: float, saturation: float) -> None:
        """Move the reticle without announcing anything."""
        self._hue = float(hue) % MAX_HUE
        self._saturation = clamp01(saturation)
        self.update()

    def _radius(self) -> float:
        return max(1.0, min(self.width(), self.height()) / 2.0 - self.MARGIN)

    def _hs_at(self, position: QPointF) -> tuple[float, float]:
        centre_x = self.width() / 2.0
        centre_y = self.height() / 2.0
        dx = position.x() - centre_x
        dy = position.y() - centre_y
        distance = math.hypot(dx, dy)
        saturation = clamp01(distance / self._radius())
        hue = math.degrees(math.atan2(dy, dx)) % MAX_HUE
        return hue, saturation

    def _build_cache(self) -> None:
        width = max(1, self.width())
        height = max(1, self.height())
        scale = 2
        render_w = width * scale
        render_h = height * scale
        radius = max(1.0, min(render_w, render_h) / 2.0 - self.MARGIN * scale)
        yy, xx = np.mgrid[0:render_h, 0:render_w]
        dx = (xx + 0.5) - render_w / 2.0
        dy = (yy + 0.5) - render_h / 2.0
        distance = np.hypot(dx, dy)
        ratio = distance / radius
        inside = ratio <= 1.0
        hue = (np.degrees(np.arctan2(dy, dx)) % MAX_HUE) / MAX_HUE
        saturation = np.clip(ratio, 0.0, 1.0)
        value = np.ones_like(saturation)
        rgb = np.where(inside[..., None], _hsv_array(hue, saturation, value), 0.0)
        coverage = np.clip((1.0 - ratio) * radius + 0.5, 0.0, 1.0)
        alpha = np.where(inside, coverage, 0.0)
        rgba = np.empty((render_h, render_w, 4), dtype=np.uint8)
        rgba[..., :3] = np.round(np.clip(rgb, 0.0, 1.0) * 255.0).astype(np.uint8)
        rgba[..., 3] = np.round(np.clip(alpha, 0.0, 1.0) * 255.0).astype(np.uint8)
        rgba = np.ascontiguousarray(rgba)
        image = QImage(rgba.data, render_w, render_h, render_w * 4,
                       QImage.Format.Format_RGBA8888).copy()
        image = image.scaled(width, height, Qt.AspectRatioMode.IgnoreAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
        self._pixmap = QPixmap.fromImage(image)
        self._cache_size = QSize(width, height)

    def paintEvent(self, _event: object) -> None:  # noqa: N802 (Qt signature)
        if self._pixmap is None or self._cache_size != self.size():
            self._build_cache()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self._pixmap is not None:
            painter.drawPixmap(0, 0, self._pixmap)
        centre_x = self.width() / 2.0
        centre_y = self.height() / 2.0
        angle = math.radians(self._hue)
        radius = self._radius() * self._saturation
        point = QPointF(centre_x + math.cos(angle) * radius,
                        centre_y + math.sin(angle) * radius)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        outer = QPen(QColor("#0B0B0C"))
        outer.setWidth(3)
        painter.setPen(outer)
        painter.drawEllipse(point, 7.0, 7.0)
        inner = QPen(QColor("#FFFFFF"))
        inner.setWidth(2)
        painter.setPen(inner)
        painter.drawEllipse(point, 5.0, 5.0)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 (Qt signature)
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        self._dragging = True
        self._emit_at(event.position())
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802 (Qt signature)
        if not self._dragging:
            super().mouseMoveEvent(event)
            return
        self._emit_at(event.position())
        event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 (Qt signature)
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            self.released.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _emit_at(self, position: QPointF) -> None:
        hue, saturation = self._hs_at(position)
        self._hue = hue
        self._saturation = saturation
        self.update()
        self.hs_changed.emit(hue, saturation)


class ValueSlider(QWidget):
    """A horizontal black-to-colour bar: the brightness/value axis of HSV."""

    value_changed = Signal(float)
    released = Signal()

    HEIGHT = 18

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("value_slider")
        self.setFixedHeight(self.HEIGHT)
        self.setMinimumWidth(80)
        self._value = 1.0
        self._hue = 0.0
        self._saturation = 1.0
        self._dragging = False

    def sizeHint(self) -> QSize:  # noqa: N802 (Qt signature)
        return QSize(168, self.HEIGHT)

    def value(self) -> float:
        """Return the current value in [0, 1]."""
        return self._value

    def set_hs(self, hue: float, saturation: float) -> None:
        """Set the full-brightness colour that closes the gradient."""
        self._hue = float(hue) % MAX_HUE
        self._saturation = clamp01(saturation)
        self.update()

    def set_value(self, value: float) -> None:
        """Move the handle without announcing anything."""
        self._value = clamp01(value)
        self.update()

    def _inset(self) -> float:
        return self.height() / 2.0

    def _value_at(self, x: float) -> float:
        inset = self._inset()
        usable = max(1.0, self.width() - 2.0 * inset)
        return clamp01((float(x) - inset) / usable)

    def _handle_x(self) -> float:
        inset = self._inset()
        usable = max(1.0, self.width() - 2.0 * inset)
        return inset + self._value * usable

    def paintEvent(self, _event: object) -> None:  # noqa: N802 (Qt signature)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        inset = self._inset()
        bar = QRectF(inset, 1.0, max(1.0, self.width() - 2.0 * inset), self.height() - 2.0)
        gradient = QLinearGradient(bar.left(), 0.0, bar.right(), 0.0)
        gradient.setColorAt(0.0, QColor("#000000"))
        gradient.setColorAt(1.0, QColor.fromHsvF(
            (self._hue % MAX_HUE) / MAX_HUE,
            clamp01(self._saturation),
            1.0,
        ))
        painter.setPen(QPen(QColor("#3A3A40"), 1))
        painter.setBrush(gradient)
        painter.drawRoundedRect(bar, bar.height() / 2.0, bar.height() / 2.0)
        centre = QPointF(self._handle_x(), self.height() / 2.0)
        painter.setPen(QPen(QColor("#0B0B0C"), 2))
        painter.setBrush(QColor("#FFFFFF"))
        painter.drawEllipse(centre, 6.0, 6.0)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 (Qt signature)
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        self._dragging = True
        self._emit_at(event.position())
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802 (Qt signature)
        if not self._dragging:
            super().mouseMoveEvent(event)
            return
        self._emit_at(event.position())
        event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 (Qt signature)
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            self.released.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _emit_at(self, position: QPointF) -> None:
        value = self._value_at(position.x())
        self._value = value
        self.update()
        self.value_changed.emit(value)


class ColorPreview(QWidget):
    """A small colour chip; transparent shows a checkerboard instead of a flat colour."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("color_preview")
        self.setFixedSize(24, 24)
        self._color = "#000000"

    def color(self) -> str:
        """Return the displayed colour."""
        return self._color

    def set_color(self, color: str) -> None:
        """Show a colour; ``transparent`` paints the checkerboard."""
        self._color = normalize_hex(color) or "#000000"
        self.setToolTip(self._color)
        self.update()

    def paintEvent(self, _event: object) -> None:  # noqa: N802 (Qt signature)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        # The fill is clipped to the rounded rect, so the colour never bleeds past the
        # 5 px corners outside the 1 px #3A3A40 border.
        path = QPainterPath()
        path.addRoundedRect(rect, 5.0, 5.0)
        painter.setClipPath(path)
        if self._color == "transparent":
            size = 6
            for row in range(0, self.height(), size):
                for column in range(0, self.width(), size):
                    tone = "#3A3A40" if (row // size + column // size) % 2 == 0 else "#2A2A2E"
                    painter.fillRect(column, row, size, size, QColor(tone))
        else:
            painter.fillRect(rect, QColor(self._color))
        painter.setClipping(False)
        painter.setPen(QPen(QColor("#3A3A40"), 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect, 5.0, 5.0)


POPOVER_QSS = """
QFrame#color_wheel_popover {
    background-color: #141416;
    border: 1px solid #3A3A40;
    border-radius: 10px;
}
QFrame#color_wheel_popover QLabel { color: #A3A3A8; }
QLineEdit#color_hex {
    background-color: #0F0F11;
    border: 1px solid #2A2A2E;
    border-radius: 6px;
    color: #EDEDED;
    padding: 3px 6px;
    selection-background-color: #FFB000;
    selection-color: #0B0B0C;
}
QPushButton#popover_button {
    background-color: #1C1C1F;
    border: 1px solid #2A2A2E;
    border-radius: 6px;
    color: #EDEDED;
    padding: 4px 10px;
}
QPushButton#popover_button:hover { border-color: #EDEDED; }
QPushButton#done_button {
    background-color: #FFB000;
    border: 1px solid #FFB000;
    border-radius: 6px;
    color: #0B0B0C;
    font-weight: 600;
    padding: 4px 12px;
}
QPushButton#done_button:hover { background-color: #FFC640; border-color: #FFC640; }
"""


class ColorWheelPopover(QFrame):
    """The popup that edits one colour: wheel, brightness, hex and helper buttons.

    The popover deletes itself on close (``WA_DeleteOnClose``), so a caller that opens
    one per edit never leaks popups. An optional eyedropper hook
    (:meth:`set_eyedropper`) lets a canvas supply the picked colour through
    :meth:`apply_eyedropper`; the popover never reads the screen itself, which fails
    under Wayland.
    """

    color_changed = Signal(str)
    color_committed = Signal(str)

    WHEEL_SIDE = 168

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("color_wheel_popover")
        self.setWindowFlags(Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setStyleSheet(POPOVER_QSS)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self._allow_transparent = False
        self._current = "#000000"
        self._eyedropper = None

        self._wheel = ColorWheel(self)
        self._wheel.setFixedSize(self.WHEEL_SIDE, self.WHEEL_SIDE)
        self._value = ValueSlider(self)
        self._preview = ColorPreview(self)
        self._hex_edit = QLineEdit(self)
        self._hex_edit.setObjectName("color_hex")
        self._hex_edit.setMaxLength(11)
        self._hex_edit.setFixedWidth(92)
        self._hex_edit.setPlaceholderText("#RRGGBB")
        monospace = QFont("monospace")
        monospace.setStyleHint(QFont.StyleHint.Monospace)
        self._hex_edit.setFont(monospace)

        self._transparent_button = QPushButton(tr("Transparent"), self)
        self._transparent_button.setObjectName("popover_button")
        self._transparent_button.setToolTip(tr("Use no colour at all"))
        self._invert_button = QPushButton(tr("Invert"), self)
        self._invert_button.setObjectName("popover_button")
        self._done_button = QPushButton(tr("Done"), self)
        self._done_button.setObjectName("done_button")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)
        layout.addWidget(self._wheel, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(self._value)
        hex_row = QHBoxLayout()
        hex_row.setContentsMargins(0, 0, 0, 0)
        hex_row.setSpacing(8)
        hex_row.addWidget(self._preview)
        hex_row.addWidget(self._hex_edit, 1)
        layout.addLayout(hex_row)
        helper_row = QHBoxLayout()
        helper_row.setContentsMargins(0, 0, 0, 0)
        helper_row.setSpacing(8)
        helper_row.addWidget(self._transparent_button)
        helper_row.addStretch(1)
        helper_row.addWidget(self._invert_button)
        helper_row.addStretch(1)
        helper_row.addWidget(self._done_button)
        layout.addLayout(helper_row)

        self._wheel.hs_changed.connect(self._on_hs_changed)
        self._value.value_changed.connect(self._on_value_changed)
        self._wheel.released.connect(self._on_release)
        self._value.released.connect(self._on_release)
        self._hex_edit.textChanged.connect(self._on_hex_text)
        self._transparent_button.clicked.connect(self._use_transparent)
        self._invert_button.clicked.connect(self._invert)
        self._done_button.clicked.connect(self.close)
        self._transparent_button.setVisible(False)

    def current_color(self) -> str:
        """Return the colour currently displayed, normalised."""
        return self._current

    def set_eyedropper(self, callback) -> None:
        """Register the hook apply_eyedropper() calls to obtain a picked colour."""
        self._eyedropper = callback

    def apply_eyedropper(self) -> bool:
        """Run the registered eyedropper hook and adopt its colour; False without one."""
        if self._eyedropper is None:
            return False
        try:
            result = self._eyedropper()
        except Exception:  # noqa: BLE001 - a broken hook must not break the popover
            return False
        if normalize_hex(result) is None:
            return False
        self._load(str(result), emit=True)
        return True

    def open_for(self, anchor: QWidget, initial_hex: str,
                 *, allow_transparent: bool = False) -> None:
        """Show the popover beside ``anchor`` and load ``initial_hex`` silently."""
        self._allow_transparent = bool(allow_transparent)
        self._transparent_button.setVisible(self._allow_transparent)
        self._load(initial_hex, emit=False)
        self.adjustSize()
        self._place_beside(anchor)
        self.show()
        self.raise_()
        self._wheel.setFocus()

    def _place_beside(self, anchor: QWidget) -> None:
        size = self.size()
        anchor_top_left = anchor.mapToGlobal(QPoint(0, 0))
        below = QPoint(anchor_top_left.x(), anchor_top_left.y() + anchor.height())
        right = QPoint(anchor_top_left.x() + anchor.width() + 6, anchor_top_left.y())
        screen = anchor.screen() or QGuiApplication.screenAt(anchor_top_left)
        if screen is None:
            screen = QGuiApplication.primaryScreen()
        if screen is None:
            self.move(right)
            return
        area = screen.availableGeometry()
        x, y = right.x(), right.y()
        if x + size.width() > area.right():
            x = below.x()
            y = below.y()
        if y + size.height() > area.bottom():
            y = anchor_top_left.y() - size.height() - 6
        x = max(area.left(), min(x, area.right() - size.width()))
        y = max(area.top(), min(y, area.bottom() - size.height()))
        self.move(x, y)

    def _load(self, color: str, *, emit: bool) -> None:
        normalized = normalize_hex(color)
        if normalized == "transparent":
            if not self._allow_transparent:
                normalized = "#000000"
            else:
                self._current = "transparent"
                self._preview.set_color("transparent")
                self._write_hex("transparent")
                if emit:
                    self.color_changed.emit(self._current)
                return
        if normalized is None:
            normalized = "#000000"
        hsv = hsv_from_rgb(normalized)
        if hsv is None:
            return
        hue, saturation, value = hsv
        self._wheel.set_hs(hue, saturation)
        self._value.set_hs(hue, saturation)
        self._value.set_value(value)
        self._current = normalized
        self._preview.set_color(normalized)
        self._write_hex(normalized)
        if emit:
            self.color_changed.emit(self._current)

    def _write_hex(self, text: str) -> None:
        self._hex_edit.blockSignals(True)
        try:
            if self._hex_edit.text() != text:
                self._hex_edit.setText(text)
        finally:
            self._hex_edit.blockSignals(False)

    def _on_hs_changed(self, hue: float, saturation: float) -> None:
        # The wheel and the slider own the HSV during a gesture: the colour is computed
        # from them directly, never re-derived from the hex string, so dragging the value
        # to black does not lose the hue and saturation.
        self._value.set_hs(hue, saturation)
        value = self._value.value()
        if value <= BLACK_LIFT_THRESHOLD:
            # Clicking the wheel on a black swatch lifts the brightness to full, so the
            # first click already produces a visible colour.
            value = 1.0
            self._value.set_value(1.0)
        self._commit_hsv(hue, saturation, value)

    def _on_value_changed(self, value: float) -> None:
        self._commit_hsv(self._wheel.hue(), self._wheel.saturation(), value)

    def _commit_hsv(self, hue: float, saturation: float, value: float) -> None:
        """Emit the colour of the given HSV, updating hex field and preview to match."""
        color = hsv_to_hex(hue, saturation, value)
        self._current = color
        self._preview.set_color(color)
        self._write_hex(color)
        self.color_changed.emit(color)

    def _on_hex_text(self, text: str) -> None:
        stripped = text.strip()
        if stripped.lower() == "transparent":
            if self._allow_transparent:
                self._load("transparent", emit=True)
            return
        if normalize_hex(stripped) is None:
            return
        self._load(stripped, emit=True)

    def _on_release(self) -> None:
        self.color_committed.emit(self._current)

    def _use_transparent(self) -> None:
        if not self._allow_transparent:
            return
        self._load("transparent", emit=True)

    def _invert(self) -> None:
        """Invert the RGB channels: black becomes white, every colour its true inverse."""
        if self._current == "transparent":
            hue = self._wheel.hue()
            saturation = self._wheel.saturation()
            self._load(hsv_to_hex(hue + 180.0, saturation, 1.0), emit=True)
            return
        color = QColor(self._current)
        if not color.isValid():
            return
        inverted = QColor(255 - color.red(), 255 - color.green(), 255 - color.blue())
        self._load(inverted.name(QColor.NameFormat.HexRgb).upper(), emit=True)

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt signature)
        self.color_committed.emit(self._current)
        super().closeEvent(event)


__all__ = [
    "ColorPreview",
    "ColorWheel",
    "ColorWheelPopover",
    "ValueSlider",
    "clamp01",
    "hsv_from_rgb",
    "hsv_to_hex",
    "normalize_hex",
]
