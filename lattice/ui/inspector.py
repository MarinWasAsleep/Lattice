"""The right-hand inspector and the bottom bar every mode shares.

One grammar for the three tabs: a column of titled sections (Open and Export on top, the few
controls that change the image the most, then a folded ADVANCED section holding every panel the
mode had before), and one bar under the canvas for status, zoom, before/after, Randomize,
Mutate and history. The pieces drive the existing panels and actions; they own no state of
their own, so the spec, the undo stack and the presets keep working exactly as they did.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence

from PySide6.QtCore import QRectF, QSettings, QSize, Qt, Signal
from PySide6.QtGui import QAction, QColor, QPainter
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractSpinBox,
    QComboBox,
    QDockWidget,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QStatusBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from lattice.i18n import tr
from lattice.palettes.builtin import get_builtin
from lattice.palettes.io import hex_list
from lattice.ui.export_dialog import EXPORT_FORMAT_KEY, FORMAT_LABELS, FORMATS

INSPECTOR_WIDTH = 360
MAX_SWATCHES = 16
SWATCH_SIDE = 16
ZOOM_STEP = 1.25



class Section(QWidget):
    """A titled block of the inspector, optionally folded behind its title."""

    def __init__(self, title: str, parent: QWidget | None = None, *,
                 collapsible: bool = False, collapsed: bool = False) -> None:
        super().__init__(parent)
        self.setObjectName("inspector_section")
        self._title = title.upper()
        self.header = QPushButton(self._title, self)
        self.header.setObjectName("section_title")
        self.header.setFlat(True)
        self.header.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.trailing = QHBoxLayout()
        self.trailing.setContentsMargins(0, 0, 0, 0)
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.addWidget(self.header, 1)
        head.addLayout(self.trailing)
        self.body = QWidget(self)
        self.body.setObjectName("section_body")
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(0, 4, 0, 0)
        self.body_layout.setSpacing(10)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addLayout(head)
        layout.addWidget(self.body)
        self._collapsible = collapsible
        if collapsible:
            self.header.setCheckable(True)
            self.header.toggled.connect(self.set_expanded)
            self.header.setChecked(not collapsed)
            self.set_expanded(not collapsed)
        else:
            self.header.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self.header.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def add(self, widget: QWidget) -> QWidget:
        """Append widget to the section body and return it."""
        self.body_layout.addWidget(widget)
        return widget

    def add_trailing(self, widget: QWidget) -> QWidget:
        """Put widget at the right of the title, for a Reset or a count."""
        self.trailing.addWidget(widget)
        return widget

    def set_expanded(self, expanded: bool) -> None:
        """Show or fold the body; the arrow follows."""
        self.body.setVisible(expanded)
        if self._collapsible:
            self.header.setText(("▾  " if expanded else "▸  ") + self._title)
            if self.header.isChecked() != expanded:
                self.header.setChecked(expanded)

    def is_expanded(self) -> bool:
        """Return True when the body is shown."""
        return not self.body.isHidden()


class StepCombo(QWidget):
    """A combo between a previous and a next button: walk the choices without opening it."""

    activated = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.prev = QToolButton(self)
        self.prev.setObjectName("step_prev")
        self.prev.setText("‹")
        self.next = QToolButton(self)
        self.next.setObjectName("step_next")
        self.next.setText("›")
        self.combo = QComboBox(self)
        self.combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.combo.setMinimumContentsLength(8)
        self.combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        row.addWidget(self.prev)
        row.addWidget(self.combo, 1)
        row.addWidget(self.next)
        self.prev.clicked.connect(lambda: self.step(-1))
        self.next.clicked.connect(lambda: self.step(1))
        self.combo.activated.connect(self.activated.emit)

    def step(self, delta: int) -> None:
        """Select the previous or next entry, wrapping around, as if the user picked it."""
        count = self.combo.count()
        if count == 0:
            return
        index = (self.combo.currentIndex() + delta) % count
        self.combo.setCurrentIndex(index)
        self.activated.emit(index)

    def set_items(self, items: Iterable[tuple[str, object]]) -> None:
        """Replace the entries without announcing anything."""
        self.combo.blockSignals(True)
        try:
            self.combo.clear()
            for text, data in items:
                self.combo.addItem(text, data)
        finally:
            self.combo.blockSignals(False)

    def select_data(self, data: object) -> bool:
        """Select the entry holding data without announcing it.

        A data absent from the list clears the selection and returns False: the Glitch look
        picker relies on it to show its placeholder before a look is chosen.
        """
        index = self.combo.findData(data)
        self.combo.blockSignals(True)
        try:
            self.combo.setCurrentIndex(index)
        finally:
            self.combo.blockSignals(False)
        return index >= 0

    def current_data(self) -> object:
        """Return the data of the selected entry, or None."""
        return self.combo.currentData()


class IntSlider(QWidget):
    """A labelled slider with its whole-number value in a box on the right."""

    changed = Signal(int)

    def __init__(self, label: str, low: int, high: int, value: int = 0,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("int_slider")
        self.label = QLabel(label, self)
        self.label.setObjectName("slider_label")
        self.slider = QSlider(Qt.Orientation.Horizontal, self)
        self.slider.setRange(low, high)
        self.box = QSpinBox(self)
        self.box.setObjectName("slider_value")
        self.box.setRange(low, high)
        self.box.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.box.setKeyboardTracking(False)
        self.box.setFixedWidth(60)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        row.addWidget(self.slider, 1)
        row.addWidget(self.box)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        layout.addWidget(self.label)
        layout.addLayout(row)
        self.set_value(value)
        self.slider.valueChanged.connect(self._on_slider)
        self.box.valueChanged.connect(self._on_box)

    def value(self) -> int:
        """Return the current value."""
        return int(self.slider.value())

    def set_value(self, value: int) -> None:
        """Show value without announcing it."""
        for widget in (self.slider, self.box):
            widget.blockSignals(True)
            widget.setValue(int(value))
            widget.blockSignals(False)

    def _on_slider(self, value: int) -> None:
        self.box.blockSignals(True)
        self.box.setValue(value)
        self.box.blockSignals(False)
        self.changed.emit(value)

    def _on_box(self, value: int) -> None:
        self.slider.blockSignals(True)
        self.slider.setValue(value)
        self.slider.blockSignals(False)
        self.changed.emit(value)


def linear(low: float, high: float, int_low: int = -100, int_high: int = 100
           ) -> tuple[Callable[[float], int], Callable[[int], float]]:
    """Return (to_int, from_int) mapping [low, high] linearly onto [int_low, int_high]."""
    span, ispan = high - low, int_high - int_low

    def to_int(value: float) -> int:
        return int(round(int_low + (float(value) - low) / span * ispan))

    def from_int(value: int) -> float:
        return low + (int(value) - int_low) / ispan * span

    return to_int, from_int


def midtones() -> tuple[Callable[[float], int], Callable[[int], float]]:
    """Map gamma onto -100..100: 0 is 1.0, -100 is 0.4 and 100 is 2.2 (the gamma table grid)."""
    def to_int(gamma: float) -> int:
        g = float(gamma)
        value = (g - 1.0) / 0.6 * 100 if g <= 1.0 else (g - 1.0) / 1.2 * 100
        return int(round(max(-100.0, min(100.0, value))))

    def from_int(value: int) -> float:
        v = int(value) / 100.0
        return round(1.0 + v * (0.6 if v <= 0 else 1.2), 3)

    return to_int, from_int


def mirror(slider: IntSlider, spin: QAbstractSpinBox,
           mapping: tuple[Callable[[float], int], Callable[[int], float]]) -> None:
    """Keep slider and an existing spin box of a panel in step, both ways.

    The panel's own widget stays the source of truth: moving the slider sets the spin box,
    which runs the panel's usual change path (undo, preview); loading a spec into the panel
    moves the slider back.
    """
    to_int, from_int = mapping
    slider.changed.connect(lambda value: spin.setValue(from_int(value)))
    spin.valueChanged.connect(lambda value: slider.set_value(to_int(value)))
    slider.set_value(to_int(spin.value()))


class SwatchStrip(QWidget):
    """A row of small colour chips, the palette at a glance."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("swatch_strip")
        self._row = QHBoxLayout(self)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(3)
        self._colors: list[str] = []

    def colors(self) -> list[str]:
        """Return the colours shown."""
        return list(self._colors)

    def set_colors(self, colors: Sequence[str]) -> None:
        """Show up to MAX_SWATCHES chips and a count of the rest."""
        colors = [str(c) for c in colors]
        if colors == self._colors:
            return
        self._colors = colors
        while self._row.count():
            item = self._row.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        for color in colors[:MAX_SWATCHES]:
            chip = QLabel(self)
            chip.setObjectName("swatch_chip")
            chip.setFixedSize(SWATCH_SIDE, SWATCH_SIDE)
            chip.setToolTip(color)
            chip.setStyleSheet(f"background-color: {color};")
            self._row.addWidget(chip)
        if len(colors) > MAX_SWATCHES:
            more = QLabel(f"+{len(colors) - MAX_SWATCHES}", self)
            more.setObjectName("swatch_more")
            self._row.addWidget(more)
        self._row.addStretch(1)


class Switch(QAbstractButton):
    """An on/off switch: a rounded track and a knob, coloured by the mode when on."""

    TRACK = QSize(30, 16)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("switch")
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(self.TRACK)
        self.on_color = QColor("#FFB000")

    def sizeHint(self) -> QSize:  # noqa: N802 (Qt signature)
        return self.TRACK

    def paintEvent(self, _event: object) -> None:  # noqa: N802 (Qt signature)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        on = self.isChecked()
        track = self.on_color if on and self.isEnabled() else QColor("#3A3A40")
        painter.setBrush(track)
        rect = QRectF(0, 0, self.width(), self.height())
        painter.drawRoundedRect(rect, rect.height() / 2, rect.height() / 2)
        knob = rect.height() - 4
        x = rect.width() - knob - 2 if on else 2
        painter.setBrush(QColor("#0B0B0C") if on else QColor("#A3A3A8"))
        painter.drawEllipse(QRectF(x, 2, knob, knob))


MODE_COLORS = {"dither": "#2EC4B6", "glyph": "#9BE15D", "glitch": "#E36BFF"}


def switch_for(action: QAction, parent: QWidget, mode: str | None = None) -> QWidget:
    """Return a row with a switch bound to a checkable action and its text on the left."""
    row = QWidget(parent)
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    label = QLabel(action.text(), row)
    switch = Switch(row)
    switch.setObjectName(f"switch_{action.objectName()}")
    if mode in MODE_COLORS:
        switch.on_color = QColor(MODE_COLORS[mode])
    switch.setChecked(action.isChecked())
    switch.toggled.connect(lambda on: action.isChecked() != on and action.trigger())
    action.toggled.connect(switch.setChecked)
    layout.addWidget(label, 1)
    layout.addWidget(switch)
    row.switch = switch  # type: ignore[attr-defined]
    return row


class Inspector(QScrollArea):
    """The scrolling right column: a header with Open and Export, then sections."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("inspector")
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.page = QWidget(self)
        self.page.setObjectName("inspector_page")
        self.column = QVBoxLayout(self.page)
        self.column.setContentsMargins(14, 14, 14, 14)
        self.column.setSpacing(18)
        self.column.addStretch(1)
        self.setWidget(self.page)
        self.setMinimumWidth(INSPECTOR_WIDTH)
        self.sections: dict[str, Section] = {}

    def _insert(self, widget: QWidget) -> None:
        self.column.insertWidget(self.column.count() - 1, widget)

    def add_header(self, open_action: QAction, export_action: QAction,
                   settings: QSettings) -> None:
        """Add the Open and Export buttons and the export format choice."""
        box = QWidget(self.page)
        layout = QVBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.open_button = QPushButton(tr("Open"), box)
        self.open_button.setObjectName("open_button")
        self.open_button.setToolTip(open_action.toolTip())
        self.open_button.clicked.connect(open_action.trigger)
        self.export_button = QPushButton(tr("Export"), box)
        self.export_button.setObjectName("primary_button")
        self.export_button.setToolTip(export_action.toolTip())
        self.export_button.clicked.connect(export_action.trigger)
        buttons.addWidget(self.open_button, 1)
        buttons.addWidget(self.export_button, 1)
        layout.addLayout(buttons)
        self.format_combo = QComboBox(box)
        self.format_combo.setObjectName("export_format_choice")
        for key in FORMATS:
            self.format_combo.addItem(tr(FORMAT_LABELS[key]), key)
        stored = settings.value(EXPORT_FORMAT_KEY)
        self.format_combo.setCurrentIndex(max(0, self.format_combo.findData(stored)))
        self.format_combo.currentIndexChanged.connect(
            lambda _i: settings.setValue(EXPORT_FORMAT_KEY, self.format_combo.currentData()))
        fmt_row = QHBoxLayout()
        fmt_label = QLabel(tr("Format"), box)
        fmt_label.setObjectName("slider_label")
        fmt_row.addWidget(fmt_label)
        fmt_row.addWidget(self.format_combo, 1)
        layout.addLayout(fmt_row)
        self._insert(box)

    def add_section(self, key: str, title: str, *, collapsible: bool = False,
                    collapsed: bool = False) -> Section:
        """Append a section called title, remembered under key."""
        section = Section(title, self.page, collapsible=collapsible, collapsed=collapsed)
        self.sections[key] = section
        self._insert(section)
        return section


def labelled(text: str, widget: QWidget, parent: QWidget) -> QWidget:
    """Return widget under a small label, the way every inspector control is captioned."""
    box = QWidget(parent)
    layout = QVBoxLayout(box)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(2)
    label = QLabel(text, box)
    label.setObjectName("slider_label")
    layout.addWidget(label)
    layout.addWidget(widget)
    return box


def palette_colors(palette) -> list[str]:
    """Return the colours a PaletteSpec shows before any render: built-in or custom ones."""
    if palette is None:
        return []
    if palette.source == "custom":
        return [str(c) for c in palette.colors]
    if palette.source == "builtin":
        try:
            return hex_list(get_builtin(palette.name))
        except KeyError:
            return []
    return []


def dock_inspector(window: QMainWindow, inspector: Inspector) -> QDockWidget:
    """Pin the inspector to the right of window: no title, no float, no close."""
    dock = QDockWidget(tr("Inspector"), window)
    dock.setObjectName("panel_dock")
    dock.setFeatures(QDockWidget.DockWidgetFeature.NoDockWidgetFeatures)
    dock.setTitleBarWidget(QWidget(dock))
    dock.setAllowedAreas(Qt.DockWidgetArea.RightDockWidgetArea)
    dock.setWidget(inspector)
    dock.setMinimumWidth(INSPECTOR_WIDTH)
    window.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
    return dock


def _tool(action: QAction, parent: QWidget, name: str | None = None) -> QToolButton:
    button = QToolButton(parent)
    button.setDefaultAction(action)
    button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
    if name:
        button.setObjectName(name)
    return button


class BottomBar(QStatusBar):
    """The bar under the canvas: status and timing, zoom, view, Randomize and Mutate, history.

    It is the window's status bar, so ``statusBar().showMessage`` keeps working everywhere;
    the message is mirrored into the left label instead of being painted over the controls.
    """

    def __init__(self, canvas, actions: dict[str, QAction], parent: QWidget | None = None,
                 ) -> None:
        super().__init__(parent)
        self.setObjectName("bottom_bar")
        self.setSizeGripEnabled(False)
        self.canvas = canvas
        row = QWidget(self)
        row.setObjectName("bottom_row")
        layout = QHBoxLayout(row)
        layout.setContentsMargins(8, 0, 8, 0)
        layout.setSpacing(6)

        left = QHBoxLayout()
        left.setSpacing(6)
        self.status_label = QLabel(tr("Ready"), row)
        self.status_label.setObjectName("status_text")
        self.status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status_label.setMinimumWidth(60)
        left.addWidget(self.status_label, 1)
        self.left_info = QHBoxLayout()
        self.left_info.setSpacing(4)
        left.addLayout(self.left_info)
        zoom_out = QToolButton(row)
        zoom_out.setObjectName("zoom_out")
        zoom_out.setText("−")
        zoom_out.setToolTip(tr("Zoom out"))
        zoom_out.clicked.connect(lambda: canvas.set_zoom(canvas.zoom() / ZOOM_STEP))
        self.zoom_label = QLabel("100 %", row)
        self.zoom_label.setObjectName("zoom_label")
        zoom_in = QToolButton(row)
        zoom_in.setObjectName("zoom_in")
        zoom_in.setText("+")
        zoom_in.setToolTip(tr("Zoom in"))
        zoom_in.clicked.connect(lambda: canvas.set_zoom(canvas.zoom() * ZOOM_STEP))
        fit = _tool(actions["zoom_fit"], row, "zoom_fit_button")
        fit.setText(tr("Fit"))
        for widget in (zoom_out, self.zoom_label, zoom_in, fit):
            left.addWidget(widget)
        left.addSpacing(8)
        for key in ("mode_before", "mode_after", "mode_split"):
            left.addWidget(_tool(actions[key], row, "segment"))

        center = QHBoxLayout()
        center.setSpacing(6)
        for key in ("randomize", "mutate"):
            center.addWidget(_tool(actions[key], row, f"{key}_button"))

        right = QHBoxLayout()
        right.setSpacing(6)
        right.addStretch(1)
        self.file_label = QLabel("", row)
        self.file_label.setObjectName("file_label")
        right.addWidget(self.file_label)
        self.right_info = QHBoxLayout()
        self.right_info.setSpacing(4)
        right.addLayout(self.right_info)
        for key in ("undo", "redo"):
            right.addWidget(_tool(actions[key], row, f"{key}_button"))

        layout.addLayout(left, 1)
        layout.addLayout(center, 0)
        layout.addLayout(right, 1)
        self.addPermanentWidget(row, 1)
        self.messageChanged.connect(self._on_message)
        canvas.zoom_changed.connect(self._on_zoom)
        self._on_zoom(canvas.zoom())

    def add_left(self, widget: QWidget) -> None:
        """Show widget after the status text: render time and the like."""
        self.left_info.addWidget(widget)

    def add_right(self, widget: QWidget) -> None:
        """Show widget before Undo and Redo: connection, preset, warnings."""
        self.right_info.addWidget(widget)

    def set_file(self, name: str) -> None:
        """Show the name of the document."""
        self.file_label.setText(name)

    def _on_message(self, text: str) -> None:
        self.status_label.setText(text or tr("Ready"))
        self.status_label.setToolTip(text)

    def _on_zoom(self, factor: float) -> None:
        self.zoom_label.setText(f"{round(float(factor) * 100)} %")


__all__ = [
    "INSPECTOR_WIDTH",
    "BottomBar",
    "Inspector",
    "IntSlider",
    "Section",
    "StepCombo",
    "SwatchStrip",
    "Switch",
    "dock_inspector",
    "labelled",
    "linear",
    "midtones",
    "palette_colors",
    "mirror",
    "switch_for",
]
