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
    QGridLayout,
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
from lattice.ui.color_wheel import ColorWheelPopover, hsv_from_rgb, hsv_to_hex, normalize_hex
from lattice.ui.export_dialog import EXPORT_FORMAT_KEY, FORMAT_LABELS, FORMATS

INSPECTOR_WIDTH = 360
MAX_SWATCHES = 16
SWATCH_SIDE = 16
CHIP_SIDE = 20
CHIPS_PER_ROW = 10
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
        """Select the previous or next entry, wrapping around, as if the user picked it.

        A cleared selection (the placeholder, currentIndex() == -1) wraps to the
        opposite end: stepping back lands on the last entry, not on count - 2.
        """
        count = self.combo.count()
        if count == 0:
            return
        index = self.combo.currentIndex()
        if index < 0:
            index = count - 1 if delta < 0 else 0
        else:
            index = (index + delta) % count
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
        # The arrows are hidden by the stylesheet (width: 0px on both sub-controls), not by
        # setButtonSymbols(NoButtons): under Fusion + QSS that native call collapsed the
        # line edit to one pixel and the value became invisible. Keeping the buttons in the
        # widget but 0 px wide leaves the whole box to the digits.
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


class SwatchChip(QPushButton):
    """One clickable colour square of an editable SwatchStrip."""

    right_clicked = Signal()

    def __init__(self, color: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("swatch_chip")
        self.setFixedSize(CHIP_SIDE, CHIP_SIDE)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setFlat(True)
        self._color = "#000000"
        self.set_color(color)

    def color(self) -> str:
        """Return the colour shown by the chip."""
        return self._color

    def set_color(self, color: str) -> None:
        """Recolour the chip without emitting anything."""
        self._color = normalize_hex(color) or str(color)
        if self._color == "transparent":
            background = "border: 1px dashed #3A3A40; background-color: #141416;"
        else:
            background = f"border: 1px solid #2A2A2E; background-color: {self._color};"
        self.setStyleSheet(
            "QPushButton#swatch_chip { border-radius: 4px; padding: 0px; "
            f"{background} }}"
            "QPushButton#swatch_chip:hover { border: 1px solid #EDEDED; }"
        )
        self.setToolTip(tr("{color}: click to edit, right-click to remove", color=self._color))
        self.setAccessibleName(tr("Colour swatch {color}", color=self._color))

    def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt signature)
        if event.button() == Qt.MouseButton.RightButton:
            self.right_clicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)


class SwatchStrip(QWidget):
    """Colour chips in a wrapping grid, optionally editable in place.

    The plain mode (default) stays a read-only palette glance: labels only, no signal is
    ever emitted. ``set_editable(True)`` turns each chip into a SwatchChip that opens a
    ColorWheelPopover and adds a compact "+" button, while ``colors``/``set_colors`` keep
    exactly the same contract for every existing caller.
    """

    color_edited = Signal(int, str)
    color_removed = Signal(int)
    color_added = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("swatch_strip")
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(3)
        self._grid.setVerticalSpacing(3)
        self._grid.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self._colors: list[str] = []
        self._editable = False
        self._chips: list[QWidget] = []
        self._add_button: QToolButton | None = None
        self._popover: ColorWheelPopover | None = None

    def colors(self) -> list[str]:
        """Return the colours shown."""
        return list(self._colors)

    def set_colors(self, colors: Sequence[str]) -> None:
        """Replace the palette, displaying at most MAX_SWATCHES chips."""
        colors = [str(c) for c in colors]
        if colors == self._colors:
            return
        self._colors = colors
        self._rebuild()

    def set_editable(self, editable: bool) -> None:
        """Turn the strip into an editing surface (or back into a read-only glance)."""
        editable = bool(editable)
        if editable == self._editable:
            return
        self._editable = editable
        self._rebuild()

    def is_editable(self) -> bool:
        """Return True when chips open the colour wheel."""
        return self._editable

    def popover(self) -> ColorWheelPopover | None:
        """Return the popover currently editing a chip, if any."""
        return self._popover

    def _clear(self) -> None:
        """Remove every chip at once: hide, reparent and delete, so none lingers."""
        while self._grid.count():
            item = self._grid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        self._chips = []
        self._add_button = None

    def _rebuild(self) -> None:
        if self._popover is not None:
            try:
                self._popover.close()
            except RuntimeError:
                pass  # already deleted by WA_DeleteOnClose
            self._popover = None
        self._clear()
        shown = self._colors[:MAX_SWATCHES]
        if self._editable:
            for index, color in enumerate(shown):
                chip = SwatchChip(color, self)
                chip.clicked.connect(
                    lambda _checked=False, i=index: self._open_editor(i))
                chip.right_clicked.connect(
                    lambda i=index: self._remove(i))
                self._grid.addWidget(chip, index // CHIPS_PER_ROW, index % CHIPS_PER_ROW)
                self._chips.append(chip)
            if len(self._colors) < MAX_SWATCHES:
                self._add_button = self._build_add_button(len(shown))
        else:
            for index, color in enumerate(shown):
                chip = QLabel(self)
                chip.setObjectName("swatch_chip")
                chip.setFixedSize(SWATCH_SIDE, SWATCH_SIDE)
                chip.setToolTip(color)
                chip.setStyleSheet(f"background-color: {color};")
                self._grid.addWidget(chip, index // CHIPS_PER_ROW, index % CHIPS_PER_ROW)
                self._chips.append(chip)
            if len(self._colors) > MAX_SWATCHES:
                more = QLabel(f"+{len(self._colors) - MAX_SWATCHES}", self)
                more.setObjectName("swatch_more")
                position = len(shown)
                self._grid.addWidget(
                    more, position // CHIPS_PER_ROW, position % CHIPS_PER_ROW)

    def _build_add_button(self, position: int) -> QToolButton:
        button = QToolButton(self)
        button.setObjectName("swatch_add")
        button.setText("+")
        button.setFixedSize(CHIP_SIDE, CHIP_SIDE)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        button.setToolTip(tr("Add a colour"))
        button.setAccessibleName(tr("Add a colour"))
        button.setStyleSheet(
            "QToolButton#swatch_add { background-color: #1C1C1F; "
            "border: 1px dashed #3A3A40; border-radius: 4px; color: #A3A3A8; "
            "font-size: 12px; padding: 0px; }"
            "QToolButton#swatch_add:hover { border-color: #EDEDED; color: #EDEDED; }"
        )
        button.clicked.connect(self._add_suggested)
        self._grid.addWidget(
            button, position // CHIPS_PER_ROW, position % CHIPS_PER_ROW)
        return button

    def _open_editor(self, index: int) -> None:
        if not 0 <= index < len(self._colors) or index >= len(self._chips):
            return
        if self._popover is not None:
            try:
                self._popover.close()
            except RuntimeError:
                pass  # already deleted by WA_DeleteOnClose
            self._popover = None
        popover = ColorWheelPopover(self)
        popover.color_changed.connect(
            lambda color, i=index: self._on_live_edit(i, color))
        # The popover deletes itself on close (WA_DeleteOnClose): forget the reference
        # when it is gone, so the next click never touches a dead wrapper.
        popover.destroyed.connect(lambda _obj=None, p=popover: self._forget_popover(p))
        popover.open_for(self._chips[index], self._colors[index])
        self._popover = popover

    def _forget_popover(self, popover: ColorWheelPopover) -> None:
        """Drop the reference to a popover that closed and deleted itself."""
        if self._popover is popover:
            self._popover = None

    def _on_live_edit(self, index: int, color: str) -> None:
        normalized = normalize_hex(color)
        if normalized is None or not 0 <= index < len(self._colors):
            return
        if self._colors[index] == normalized:
            return
        self._colors[index] = normalized
        chip = self._chips[index]
        if isinstance(chip, SwatchChip):
            chip.set_color(normalized)
        else:
            chip.setStyleSheet(f"background-color: {normalized};")
            chip.setToolTip(normalized)
        self.color_edited.emit(index, normalized)

    def _remove(self, index: int) -> None:
        if len(self._colors) <= 2 or not 0 <= index < len(self._colors):
            return
        del self._colors[index]
        self._rebuild()
        self.color_removed.emit(index)

    def _add_suggested(self) -> None:
        if len(self._colors) >= MAX_SWATCHES:
            return
        color = self._suggest_color()
        self._colors.append(color)
        self._rebuild()
        self.color_added.emit(color)

    def _suggest_color(self) -> str:
        """Pick a hue far from every existing colour, still readable on the dark theme."""
        if not self._colors:
            return "#FF0000"
        base = "#FF0000"
        for color in reversed(self._colors):
            if hsv_from_rgb(color) is not None:
                base = color
                break
        hsv = hsv_from_rgb(base)
        if hsv is None:
            return "#FF0000"
        hue, saturation, value = hsv
        known = {normalize_hex(color) for color in self._colors}
        for step in range(8):
            candidate = hsv_to_hex(
                hue + 137.508 * (step + 1),
                max(saturation, 0.69),
                max(value, 0.93),
            )
            if candidate not in known:
                return candidate
        return "#FF0000"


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

    def set_on_color(self, color: str | QColor) -> None:
        """Set the colour of the "on" track, then repaint so it shows at once."""
        self.on_color = QColor(color)
        self.update()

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
# The buttons read their own label from the action. The studio names these actions "New
# look" and "Vary"; the standalone mode windows kept "Randomize" and "Mutate", so the bar
# only supplies the missing explanation there instead of overriding the label anywhere.
EXPLORATION_TOOLTIPS: dict[str, str] = {
    "randomize": (
        "Generate a completely new combination of style, palette and effects "
        "(Ctrl+Shift+M)"
    ),
    "mutate": "Subtly tweak the current settings around this look (Ctrl+M)",
}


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
        # Minimum vertical policy: the scrolling page is never squeezed below its
        # content height, so section titles never get crushed to a few pixels.
        self.page.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum
        )
        self.column = QVBoxLayout(self.page)
        self.column.setContentsMargins(14, 14, 14, 14)
        self.column.setSpacing(18)
        self.column.addStretch(1)
        self.setWidget(self.page)
        self.setMinimumWidth(INSPECTOR_WIDTH)
        self.sections: dict[str, Section] = {}

    def _insert(self, widget: QWidget) -> None:
        self.column.insertWidget(self.column.count() - 1, widget)

    def add_widget(self, widget: QWidget) -> QWidget:
        """Append a free block to the inspector, above the trailing stretch."""
        self._insert(widget)
        return widget

    def add_header(self, open_action: QAction, export_action: QAction,
                   settings: QSettings, bake_action: QAction | None = None) -> None:
        """Add the Open, Bake and Export buttons and the export format choice."""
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
        buttons.addWidget(self.open_button, 1)
        if bake_action is not None:
            self.bake_button = QPushButton(tr("Bake"), box)
            self.bake_button.setObjectName("bake_button")
            self.bake_button.setToolTip(bake_action.toolTip())
            self.bake_button.clicked.connect(bake_action.trigger)
            buttons.addWidget(self.bake_button)
        self.export_button = QPushButton(tr("Export"), box)
        self.export_button.setObjectName("primary_button")
        self.export_button.setToolTip(export_action.toolTip())
        self.export_button.clicked.connect(export_action.trigger)
        buttons.addWidget(self.export_button, 1)
        layout.addLayout(buttons)
        self.header = box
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
        # The bar must survive a 1024 px window in French: a short status can shrink to
        # 40 px, the QSS padding and the tooltip carry the rest.
        self.status_label.setMinimumWidth(40)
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
            action = actions[key]
            # The tooltip lives on the QAction: Qt re-syncs a QToolButton from its default
            # action on every press and would otherwise erase a tooltip set on the button.
            if not action.toolTip():
                action.setToolTip(tr(EXPLORATION_TOOLTIPS[key]))
            center.addWidget(_tool(action, row, f"{key}_button"))
        if "snapshots" in actions:
            if not actions["snapshots"].toolTip():
                actions["snapshots"].setToolTip(tr("Show or hide the session snapshots"))
            center.addWidget(_tool(actions["snapshots"], row, "snapshots_button"))

        right = QHBoxLayout()
        right.setSpacing(6)
        right.addStretch(1)
        self.file_label = QLabel("", row)
        self.file_label.setObjectName("file_label")
        # A long file name must never widen the window: the label shrinks and elides its
        # text, and the full name stays in the tooltip.
        self.file_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self.file_label.setMaximumWidth(130)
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
        """Show the name of the document, elided to the label width."""
        self.file_label.setToolTip(name)
        metrics = self.file_label.fontMetrics()
        width = max(20, self.file_label.width() or self.file_label.maximumWidth())
        self.file_label.setText(
            metrics.elidedText(name, Qt.TextElideMode.ElideMiddle, width)
        )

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
    "SwatchChip",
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
