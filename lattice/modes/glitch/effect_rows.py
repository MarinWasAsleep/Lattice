"""The Glitch inspector's effect stack: one card per effect, in render order.

A card shows at a glance what changes the picture the most: the switch, the effect name and
its one or two key settings. Everything else folds behind its expand toggle: every
remaining parameter of the effect, the pixel_sort angle presets, the six NTSC presets and the
mask the slot wears. Reordering happens on the card itself, with the ▲/▼ arrows or by dragging
the grip onto another card.

A value change never rebuilds the cards: ``load`` only updates the editors in place, so the
expanded state of a card and the focus of a slider survive a preview, an undo or a switch
flip. Cards are rebuilt only when the set of effects itself changes.

Reordering is a direct mouse drag, not a ``QDrag``: pressing anywhere on the card header
(the grip, the title or the free space) and moving past the drag distance lifts the card,
shows a 2 px insertion line where it would land, and emits ``move_requested`` on release.
``QDrag.exec()`` is never used, so the gesture works the same on X11 and Wayland.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

from PySide6.QtCore import QEvent, QMimeData, QObject, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import (
    QCursor,
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QKeyEvent,
    QMouseEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from lattice.blend import BLEND_MODES
from lattice.effects.ntsc import PRESET_NAMES
from lattice.effects.ntsc import preset as ntsc_preset
from lattice.i18n import tr
from lattice.modes.glitch.stack import EffectStack
from lattice.pipeline import EffectInstance
from lattice.registry import get_effect, param_active
from lattice.types import ParamSpec
from lattice.ui.inspector import MODE_COLORS, IntSlider, Switch, linear

# Mime type and constants of the card drag, plus the small vocabulary the cards share.
SLOT_MIME = "application/x-lattice-effect-slot"
NO_MASK = "No mask"
NTSC = "ntsc"
PIXEL_SORT = "pixel_sort"
QUICK_ANGLES: tuple[float, ...] = (0.0, 45.0, 90.0, 180.0, 270.0)
MAX_INT_SPAN = 1000
CARD_TOOL_STYLE = (
    "QToolButton { border: none; background: transparent; color: #A3A3A8; padding: 0 3px; }"
    "QToolButton:hover { color: #EDEDED; }"
    "QToolButton:checked { color: #EDEDED; }"
    "QToolButton:disabled { color: #4A4A50; }"
)

# The two settings that matter most per effect; any other effect shows its first two numbers.
KEY_PARAMS: dict[str, tuple[str, ...]] = {
    "ntsc": ("tracking_noise", "snow"),
    "crt": ("scanline_intensity", "curvature"),
    "scanlines": ("darkness", "thickness"),
    "channel_shift": ("amount", "channels"),
    "pixel_sort": ("brightness", "white"),
    "feedback": ("amount", "decay"),
    "noise": ("amount",),
}
# Catalogue labels that read wrong out of their effect (the NTSC ones are borrowed keys).
LABELS: dict[tuple[str, str], str] = {
    ("ntsc", "tracking_noise"): "Tracking noise",
    ("ntsc", "snow"): "Snow",
    ("crt", "scanline_intensity"): "Scanlines",
    ("crt", "curvature"): "Curvature",
    ("pixel_sort", "black"): "Dark threshold",
    ("pixel_sort", "white"): "Light threshold",
}
BLEND_MODE_LABELS: dict[str, str] = {
    "normal": "Normal",
    "multiply": "Multiply",
    "screen": "Screen",
    "overlay": "Overlay",
    "difference": "Difference",
    "lighten": "Lighten",
    "darken": "Darken",
}


def key_params(effect_id: str, values: dict | None = None) -> list[ParamSpec]:
    """Return the settings a card shows at a glance, at most two numbers.

    ``values`` lets an effect swap a key setting for the one that matters in its current
    configuration: pixel_sort sorts along the angle only once its direction says so.
    """
    specs = [s for s in get_effect(effect_id).params
             if s.kind in ("int", "float") and s.id != "seed"]
    wanted = KEY_PARAMS.get(effect_id)
    if wanted is None:
        return specs[:2]
    if effect_id == PIXEL_SORT and values is not None and values.get("direction") == "angle":
        wanted = tuple("angle" if name == "white" else name for name in wanted)
    by_id = {s.id: s for s in specs}
    return [by_id[name] for name in wanted if name in by_id]


def _active(spec: ParamSpec, values: dict) -> bool:
    """Return param_active, treating a dependency on an absent key as active."""
    try:
        return param_active(spec, values)
    except KeyError:
        return True


def _mapping(spec: ParamSpec):
    """Return (low, high, to_int, from_int) for one parameter shown as a whole number."""
    low, high = float(spec.min), float(spec.max)
    if spec.kind == "int" and high - low <= MAX_INT_SPAN:
        return int(low), int(high), lambda v: int(round(float(v))), int
    if (
        spec.kind == "float"
        and spec.step is not None
        and float(spec.step) >= 1.0
        and low.is_integer()
        and high.is_integer()
        and high - low <= 360
    ):
        return int(low), int(high), lambda v: int(round(float(v))), float
    to_int, from_int = linear(low, high, 0, 100)
    if spec.kind == "int":
        return 0, 100, to_int, lambda v: int(round(from_int(v)))
    return 0, 100, to_int, lambda v: round(from_int(v), 4)


class ValueEditor(QWidget):
    """Editor of one ParamSpec: a slider, a combo, a checkbox or a text field.

    The registry has no dedicated colour or string kind (a colour is a choice whose
    choices are hex codes), so a choice always gets a combo of its own values, and only
    a spec that declares no choice at all falls back to a free text field.
    """

    value_changed = Signal(object)

    def __init__(self, spec: ParamSpec, label: str, parent: QWidget | None = None) -> None:
        """Build the editor that matches the kind of spec."""
        super().__init__(parent)
        self.spec = spec
        self.slider: IntSlider | None = None
        self.combo: QComboBox | None = None
        self.check: QCheckBox | None = None
        self.line: QLineEdit | None = None
        self.to_int = None
        self.from_int = None
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(2)
        if spec.kind in ("int", "float"):
            low, high, to_int, from_int = _mapping(spec)
            self.to_int, self.from_int = to_int, from_int
            self.slider = IntSlider(tr(label), low, high, to_int(spec.default), self)
            self.slider.changed.connect(self._on_slider)
            column.addWidget(self.slider)
        elif spec.kind == "bool":
            self.check = QCheckBox(tr(label), self)
            self.check.toggled.connect(lambda on: self.value_changed.emit(bool(on)))
            column.addWidget(self.check)
        elif spec.choices:
            column.addWidget(self._caption(label))
            self.combo = QComboBox(self)
            self.combo.addItems([str(choice) for choice in spec.choices])
            self.combo.currentIndexChanged.connect(self._on_combo)
            column.addWidget(self.combo)
        else:
            column.addWidget(self._caption(label))
            self.line = QLineEdit(self)
            self.line.setText(str(spec.default))
            self.line.editingFinished.connect(self._on_line)
            column.addWidget(self.line)

    def _caption(self, label: str) -> QLabel:
        """Return the small label shown above a combo or a text field."""
        caption = QLabel(tr(label), self)
        caption.setObjectName("effect_param_label")
        return caption

    def value(self) -> object:
        """Return the value the user currently sees."""
        if self.slider is not None and self.from_int is not None:
            return self.from_int(self.slider.value())
        if self.check is not None:
            return bool(self.check.isChecked())
        if self.combo is not None:
            return str(self.combo.currentText())
        return str(self.line.text()) if self.line is not None else None

    def set_value(self, value: object) -> None:
        """Show value without announcing it."""
        if self.slider is not None and self.to_int is not None:
            self.slider.set_value(self.to_int(float(value)))
        elif self.check is not None:
            self.check.blockSignals(True)
            self.check.setChecked(bool(value))
            self.check.blockSignals(False)
        elif self.combo is not None:
            index = self.combo.findText(str(value))
            if index >= 0:
                self.combo.blockSignals(True)
                self.combo.setCurrentIndex(index)
                self.combo.blockSignals(False)
        elif self.line is not None:
            self.line.blockSignals(True)
            self.line.setText(str(value))
            self.line.blockSignals(False)

    def set_editable(self, editable: bool) -> None:
        """Enable or disable the control itself, keeping its label and its place."""
        for control in (self.slider, self.combo, self.check, self.line):
            if control is not None:
                control.setEnabled(editable)

    def _on_slider(self, position: int) -> None:
        """Relay a slider move as the value of the parameter."""
        if self.from_int is not None:
            self.value_changed.emit(self.from_int(position))

    def _on_combo(self, _index: int) -> None:
        """Relay a choice change as the value of the parameter."""
        self.value_changed.emit(self.value())

    def _on_line(self) -> None:
        """Relay a finished text edit as the value of the parameter."""
        self.value_changed.emit(self.value())


class DragHandle(QLabel):
    """The "⋮⋮" grip: it starts a card drag once the pointer really moves."""

    drag_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        """Build the grip with an open hand, the cursor a draggable thing is expected to show."""
        super().__init__("⋮⋮", parent)
        self.setObjectName("effect_card_handle")
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setToolTip(tr("Drag to reorder"))
        self._press: QPoint | None = None

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 (Qt signature)
        """Remember where the press started, so a click stays a click."""
        if event.button() == Qt.MouseButton.LeftButton:
            self._press = event.position().toPoint()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802 (Qt signature)
        """Announce a drag once the pointer left the press point by a drag distance."""
        if self._press is None:
            super().mouseMoveEvent(event)
            return
        moved = event.position().toPoint() - self._press
        if moved.manhattanLength() >= QApplication.startDragDistance():
            self._press = None
            self.drag_requested.emit()
        event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 (Qt signature)
        """Forget the press point at the end of a click."""
        self._press = None
        super().mouseReleaseEvent(event)


class EffectCard(QFrame):
    """One slot of the stack: header controls, compact settings and the full parameter list."""

    params_edited = Signal(dict)
    enabled_toggled = Signal(bool)
    remove_clicked = Signal()
    move_up_clicked = Signal()
    move_down_clicked = Signal()
    dropped = Signal(int)
    reorder_requested = Signal(int, int)
    mask_selected = Signal(object)
    expand_toggled = Signal(bool)
    opacity_changed = Signal(float)
    blend_mode_changed = Signal(str)

    def __init__(self, index: int, effect_id: str, enabled: bool,
                 parent: QWidget | None = None) -> None:
        """Build the card of one slot, with its header, its key settings and its details."""
        super().__init__(parent)
        self.index = index
        self.effect_id = effect_id
        self.specs: tuple[ParamSpec, ...] = get_effect(effect_id).params
        self.mask_id: str | None = None
        self._opacity = 1.0
        self._blend_mode = "normal"
        self.ntsc_presets: QComboBox | None = None
        self.angle_row: QWidget | None = None
        self._compact_ids: tuple[str, ...] = ()
        self._compact: dict[str, ValueEditor] = {}
        self._detail_editors: dict[str, ValueEditor] = {}
        self._mask_ids: list[str] = []
        self._press_global: QPoint | None = None
        self._drag_active = False
        self.setObjectName("effect_card")
        self.setAcceptDrops(True)

        self.handle = DragHandle(self)
        self.handle.drag_requested.connect(self._drag_from_handle)
        self.switch = Switch(self)
        self.switch.setObjectName("effect_switch")
        self.switch.setChecked(enabled)
        self.switch.toggled.connect(lambda on: self.enabled_toggled.emit(bool(on)))
        self.name = QLabel(tr(get_effect(effect_id).name), self)
        self.name.setObjectName("effect_card_name")
        self.name.setCursor(Qt.CursorShape.OpenHandCursor)
        self.name.installEventFilter(self)
        self.up = self._tool("▲", "effect_card_up", tr("Move up"))
        self.up.clicked.connect(lambda _checked=False: self.move_up_clicked.emit())
        self.down = self._tool("▼", "effect_card_down", tr("Move down"))
        self.down.clicked.connect(lambda _checked=False: self.move_down_clicked.emit())
        self.expand = self._tool("▸", "effect_card_expand", tr("Show all settings"))
        self.expand.setCheckable(True)
        self.expand.toggled.connect(self._on_expand)
        self.remove = QToolButton(self)
        self.remove.setObjectName("effect_card_remove")
        self.remove.setText("×")
        self.remove.setToolTip(tr("Remove"))
        self.remove.setAccessibleName(tr("Remove"))
        self.remove.clicked.connect(lambda _checked=False: self.remove_clicked.emit())

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(4)
        head.addWidget(self.handle)
        head.addWidget(self.switch)
        head.addWidget(self.name, 1)
        for button in (self.up, self.down, self.expand, self.remove):
            head.addWidget(button)

        self.compact_box = QWidget(self)
        self.compact_column = QVBoxLayout(self.compact_box)
        self.compact_column.setContentsMargins(0, 0, 0, 0)
        self.compact_column.setSpacing(4)
        self.details = QWidget(self)
        self.details.setObjectName("effect_card_details")
        self.details_column = QVBoxLayout(self.details)
        self.details_column.setContentsMargins(0, 2, 0, 0)
        self.details_column.setSpacing(4)
        self.details.setVisible(False)

        column = QVBoxLayout(self)
        column.setContentsMargins(10, 8, 10, 10)
        column.setSpacing(6)
        column.addLayout(head)
        column.addWidget(self.compact_box)
        column.addWidget(self.details)
        self._build_details()

    def _tool(self, text: str, name: str, tip: str) -> QToolButton:
        """Return one of the small header buttons, styled to disappear until hovered."""
        button = QToolButton(self)
        button.setObjectName(name)
        button.setText(text)
        button.setToolTip(tip)
        button.setAccessibleName(tip)
        button.setStyleSheet(CARD_TOOL_STYLE)
        return button

    # --- values, state and masks ---------------------------------------------------

    def editors(self) -> dict[str, ValueEditor]:
        """Return every parameter editor of the card, the key ones first."""
        merged = dict(self._compact)
        merged.update(self._detail_editors)
        return merged

    def compact_specs(self) -> tuple[str, ...]:
        """Return the parameter ids the card shows at a glance."""
        return self._compact_ids

    def set_compact_specs(self, specs: Sequence[ParamSpec]) -> None:
        """Show these key settings at a glance, rebuilding only when the set changes."""
        ids = tuple(spec.id for spec in specs)
        if ids == self._compact_ids:
            return
        self._compact_ids = ids
        for editor in self._compact.values():
            editor.setParent(None)
            editor.deleteLater()
        self._compact = {}
        while self.compact_column.count():
            item = self.compact_column.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        for spec in specs:
            editor = ValueEditor(spec, self._label(spec), self.compact_box)
            editor.value_changed.connect(
                lambda value, key=spec.id: self.params_edited.emit({key: value})
            )
            self._compact[spec.id] = editor
            self.compact_column.addWidget(editor)
        self.angle_row = self._build_angle_row() if "angle" in self._compact else None
        if self.angle_row is not None:
            self.compact_column.addWidget(self.angle_row)
        self._build_details()

    def set_values(self, values: dict, enabled: bool) -> None:
        """Show the current values and switch state without announcing or rebuilding anything."""
        self.switch.blockSignals(True)
        self.switch.setChecked(bool(enabled))
        self.switch.blockSignals(False)
        for spec_id, editor in self.editors().items():
            if spec_id in values:
                editor.set_value(values[spec_id])
            # A setting that does nothing in the current configuration is hidden, not greyed.
            editor.setVisible(_active(editor.spec, values))
            editor.set_editable(enabled)

    def set_mask_ids(self, mask_ids: Sequence[str]) -> None:
        """Offer these masks in the selector, keeping the current choice."""
        self._mask_ids = [str(mask_id) for mask_id in mask_ids]
        self._fill_masks()

    def set_mask(self, mask_id: str | None) -> None:
        """Select mask_id without announcing it; an unknown id is added, never silently lost."""
        self.mask_id = mask_id
        if mask_id is not None and self.mask_box.findData(mask_id) < 0:
            self.mask_box.blockSignals(True)
            self.mask_box.addItem(str(mask_id), mask_id)
            self.mask_box.blockSignals(False)
        index = 0 if mask_id is None else self.mask_box.findData(mask_id)
        self.mask_box.blockSignals(True)
        self.mask_box.setCurrentIndex(max(0, index))
        self.mask_box.blockSignals(False)

    def set_compositing(self, opacity: float, blend_mode: str) -> None:
        """Show opacity and blend mode without announcing them, respecting enabled."""
        value = float(opacity)
        if not math.isfinite(value):
            value = 1.0
        self._opacity = min(max(value, 0.0), 1.0)
        mode = str(blend_mode) if str(blend_mode) in BLEND_MODES else "normal"
        self._blend_mode = mode
        index = self.blend_box.findData(mode)
        if index < 0:
            index = 0
        self.blend_box.blockSignals(True)
        self.blend_box.setCurrentIndex(index)
        self.blend_box.blockSignals(False)
        self.opacity_slider.set_value(int(round(self._opacity * 100.0)))
        editable = bool(self.switch.isChecked())
        self.opacity_slider.setEnabled(editable)
        self.blend_box.setEnabled(editable)

    def set_position(self, position: int, count: int) -> None:
        """Disable the arrows that would step outside the stack."""
        self.up.setEnabled(position > 0)
        self.down.setEnabled(position < count - 1)

    def set_mode_color(self, color: str | None) -> None:
        """Paint the switch with the accent of the active mode."""
        if color is not None:
            self.switch.set_on_color(color)

    def is_expanded(self) -> bool:
        """Return True when the full parameter list is open."""
        return bool(self.expand.isChecked())

    def set_expanded(self, expanded: bool) -> None:
        """Open or fold the full parameter list, as a click on the toggle would."""
        self.expand.setChecked(bool(expanded))
        self._on_expand(bool(expanded))

    # --- building ------------------------------------------------------------------

    def _label(self, spec: ParamSpec) -> str:
        """Return the label a parameter wears in this effect's card."""
        return LABELS.get((self.effect_id, spec.id), spec.label)

    def _build_details(self) -> None:
        """Show every parameter the key settings do not carry, plus the presets and the mask."""
        while self.details_column.count():
            item = self.details_column.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self._detail_editors = {}
        self.ntsc_presets = None
        if self.effect_id == NTSC:
            self.details_column.addWidget(self._build_ntsc_row())
        for spec in self.specs:
            if spec.id in self._compact_ids:
                continue
            editor = ValueEditor(spec, self._label(spec), self.details)
            editor.value_changed.connect(
                lambda value, key=spec.id: self.params_edited.emit({key: value})
            )
            self._detail_editors[spec.id] = editor
            self.details_column.addWidget(editor)
        self.opacity_slider = IntSlider(tr("Opacity"), 0, 100, 100, self.details)
        self.opacity_slider.setObjectName("effect_card_opacity")
        self.opacity_slider.changed.connect(self._on_opacity)
        self.details_column.addWidget(self.opacity_slider)
        self.details_column.addWidget(self._build_blend_row())
        self.details_column.addWidget(self._build_mask_row())
        self.set_compositing(self._opacity, self._blend_mode)

    def _build_angle_row(self) -> QWidget:
        """Return the pixel_sort quick angles, shown right under the angle slider."""
        row = QWidget(self.compact_box)
        row.setObjectName("effect_card_angles")
        line = QHBoxLayout(row)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(4)
        for angle in QUICK_ANGLES:
            button = QToolButton(row)
            button.setObjectName(f"effect_card_angle_{int(angle)}")
            button.setText(f"{angle:g}°")
            button.setToolTip(tr("Sort along {angle} degrees", angle=f"{angle:g}"))
            button.setStyleSheet(CARD_TOOL_STYLE)
            button.clicked.connect(
                lambda _checked=False, value=angle: self.params_edited.emit({"angle": value})
            )
            line.addWidget(button)
        line.addStretch(1)
        return row

    def _build_ntsc_row(self) -> QWidget:
        """Return the six named NTSC presets, applied in one click from the card."""
        row = QWidget(self.details)
        row.setObjectName("effect_card_ntsc_row")
        line = QHBoxLayout(row)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(6)
        caption = QLabel(tr("Preset"), row)
        caption.setObjectName("effect_param_label")
        self.ntsc_presets = QComboBox(row)
        self.ntsc_presets.setObjectName("effect_card_ntsc_preset")
        self.ntsc_presets.addItem(tr("Choose a preset..."), "")
        for name in PRESET_NAMES:
            self.ntsc_presets.addItem(tr(name), name)
        self.ntsc_presets.currentIndexChanged.connect(self._on_ntsc_preset)
        line.addWidget(caption)
        line.addWidget(self.ntsc_presets, 1)
        return row

    def _build_blend_row(self) -> QWidget:
        """Return the selector that composes this slot with the named blend mode."""
        row = QWidget(self.details)
        row.setObjectName("effect_card_blend_row")
        line = QHBoxLayout(row)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(6)
        caption = QLabel(tr("Blend"), row)
        caption.setObjectName("effect_param_label")
        self.blend_box = QComboBox(row)
        self.blend_box.setObjectName("effect_card_blend")
        for mode in BLEND_MODES:
            self.blend_box.addItem(tr(BLEND_MODE_LABELS.get(mode, mode)), mode)
        self.blend_box.currentIndexChanged.connect(self._on_blend)
        line.addWidget(caption)
        line.addWidget(self.blend_box, 1)
        return row

    def _build_mask_row(self) -> QWidget:
        """Return the selector that assigns one of the document's masks to this slot."""
        row = QWidget(self.details)
        row.setObjectName("effect_card_mask_row")
        line = QHBoxLayout(row)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(6)
        caption = QLabel(tr("Mask"), row)
        caption.setObjectName("effect_param_label")
        self.mask_box = QComboBox(row)
        self.mask_box.setObjectName("effect_card_mask")
        self.mask_box.currentIndexChanged.connect(self._on_mask)
        line.addWidget(caption)
        line.addWidget(self.mask_box, 1)
        self._fill_masks()
        self.set_mask(self.mask_id)
        return row

    def _fill_masks(self) -> None:
        """Refill the mask selector from the known ids, keeping the current choice."""
        current = self.mask_id
        self.mask_box.blockSignals(True)
        self.mask_box.clear()
        self.mask_box.addItem(tr(NO_MASK), None)
        for mask_id in self._mask_ids:
            self.mask_box.addItem(mask_id, mask_id)
        self.mask_box.blockSignals(False)
        self.set_mask(current)

    # --- user edits ----------------------------------------------------------------

    def _on_expand(self, expanded: bool) -> None:
        """Show or fold the details and mirror the state on the toggle."""
        self.expand.setText("▾" if expanded else "▸")
        self.details.setVisible(bool(expanded))
        self.expand_toggled.emit(bool(expanded))

    def _on_ntsc_preset(self, index: int) -> None:
        """Apply a named NTSC preset, then fall back to the placeholder."""
        name = str(self.ntsc_presets.itemData(index) or "") if self.ntsc_presets else ""
        if not name:
            return
        self.params_edited.emit(ntsc_preset(name))
        self.ntsc_presets.blockSignals(True)
        self.ntsc_presets.setCurrentIndex(0)
        self.ntsc_presets.blockSignals(False)

    def _on_opacity(self, value: int) -> None:
        """Announce a user opacity change as a [0.0, 1.0] value."""
        self._opacity = round(float(value) / 100.0, 2)
        self.opacity_changed.emit(self._opacity)

    def _on_blend(self, index: int) -> None:
        """Announce a user blend mode change."""
        mode = self.blend_box.itemData(index)
        if not isinstance(mode, str) or mode not in BLEND_MODES:
            return
        self._blend_mode = mode
        self.blend_mode_changed.emit(mode)

    def _on_mask(self, _index: int) -> None:
        """Announce the mask the user just picked, None for no mask."""
        self.mask_id = self.mask_box.currentData()
        self.mask_selected.emit(self.mask_id)

    # --- drag and drop -------------------------------------------------------------
    # Two mechanisms coexist: the historical QMimeData drop (payload_index and the
    # drag/drop events below, kept for programmatic drops), and the direct mouse drag
    # the header runs on Wayland, where QDrag.exec() gives no feedback.

    @staticmethod
    def payload_index(data: QMimeData) -> int | None:
        """Return the slot index a drag payload carries, or None when it is not ours."""
        if not data.hasFormat(SLOT_MIME):
            return None
        raw = bytes(data.data(SLOT_MIME)).decode("utf-8", "ignore").strip()
        try:
            return int(raw)
        except ValueError:
            return None

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802 (Qt signature)
        """Accept a drag that carries another slot of this stack."""
        if self.payload_index(event.mimeData()) is None:
            event.ignore()
            return
        event.acceptProposedAction()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:  # noqa: N802 (Qt signature)
        """Keep accepting the drag while the pointer travels over the card."""
        self.dragEnterEvent(event)  # type: ignore[arg-type]

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802 (Qt signature)
        """Announce the source slot of a drop on this card.

        The emission is deferred to the next event-loop turn: the drag source card
        may still be inside a drag when this runs, and reacting synchronously
        could destroy it while the drag is still active.
        """
        source = self.payload_index(event.mimeData())
        if source is None or source == self.index:
            event.ignore()
            return
        event.acceptProposedAction()
        QTimer.singleShot(0, lambda: self.dropped.emit(source))

    # --- direct mouse drag (the header: grip, title, free space) -------------------

    def _rows(self) -> EffectRows | None:
        """Return the EffectRows this card lives in, or None when standalone."""
        parent = self.parent()
        return parent if isinstance(parent, EffectRows) else None

    def _header_bottom(self) -> int:
        """Return the y coordinate, in card coordinates, of the bottom of the header row."""
        return self.handle.mapTo(self, QPoint(0, self.handle.height())).y()

    def _in_header(self, local: QPoint) -> bool:
        """Return True when a card-local point lies in the header row."""
        return local.y() <= self._header_bottom() + 2

    def _polish(self) -> None:
        """Re-apply the stylesheet so the dragging property takes effect."""
        style = self.style()
        style.unpolish(self)
        style.polish(self)

    def _header_press(self, global_pos: QPoint) -> None:
        """Remember where a header press started, in global coordinates."""
        self._press_global = global_pos

    def _header_move(self, global_pos: QPoint) -> None:
        """Start the drag past the drag distance, then track the insertion line."""
        if self._press_global is None:
            return
        if not self._drag_active:
            moved = global_pos - self._press_global
            if moved.manhattanLength() < QApplication.startDragDistance():
                return
            self._activate_drag()
        rows = self._rows()
        if rows is not None:
            rows.update_drop_indicator(global_pos)

    def _header_release(self, global_pos: QPoint) -> None:
        """Drop the card at global_pos, or just forget a click that never dragged."""
        if self._press_global is None:
            return
        if self._drag_active:
            self._drop_at(global_pos)
        self._press_global = None

    def _drag_from_handle(self) -> None:
        """Start the direct drag the grip armed: the pointer already moved enough."""
        self._press_global = QCursor.pos()
        self._activate_drag()
        rows = self._rows()
        if rows is not None:
            rows.update_drop_indicator(QCursor.pos())

    def _activate_drag(self) -> None:
        """Lift the card visually and grab the mouse so the drag tracks across cards."""
        if self._drag_active:
            return
        self._drag_active = True
        self.grabMouse()
        self.setProperty("dragging", True)
        self._polish()
        self.handle.setCursor(Qt.CursorShape.ClosedHandCursor)
        self.name.setCursor(Qt.CursorShape.ClosedHandCursor)
        self.setCursor(Qt.CursorShape.ClosedHandCursor)
        rows = self._rows()
        if rows is not None:
            rows.begin_card_drag(self)

    def _end_drag(self) -> None:
        """Undo the visual and grab state of a drag, whether it drops or cancels."""
        if not self._drag_active:
            return
        self._drag_active = False
        self.releaseMouse()
        self.setProperty("dragging", False)
        self._polish()
        self.handle.setCursor(Qt.CursorShape.OpenHandCursor)
        self.name.setCursor(Qt.CursorShape.OpenHandCursor)
        self.unsetCursor()
        rows = self._rows()
        if rows is not None:
            rows.end_card_drag()

    def _drop_at(self, global_pos: QPoint) -> None:
        """Finish the drag at global_pos, emitting the move when the target differs."""
        rows = self._rows()
        insertion = rows.insertion_index(global_pos) if rows is not None else self.index
        self._end_drag()
        # An insertion below the source counts one card less once the source is removed:
        # moving slot 0 under card 1 is target 1, moving slot 2 above card 0 is target 0.
        target = insertion - 1 if insertion > self.index else insertion
        if target != self.index:
            self.reorder_requested.emit(self.index, target)

    def cancel_drag(self) -> None:
        """Cancel a running drag (Escape, rebuild) without moving anything.

        The card may already be in destruction when this runs, so a deleted C++
        object (RuntimeError) is ignored: nothing is grabbed or shown anymore then.
        """
        try:
            if self._drag_active:
                self._end_drag()
            self._press_global = None
        except RuntimeError:
            pass

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 (Qt signature)
        """Start a header drag from the free space of the card header."""
        if (event.button() == Qt.MouseButton.LeftButton
                and self._in_header(event.position().toPoint())):
            self._header_press(event.globalPosition().toPoint())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802 (Qt signature)
        """Run the drag while the card holds the press, grabbed or not."""
        if self._press_global is not None:
            self._header_move(event.globalPosition().toPoint())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 (Qt signature)
        """Drop or forget the header press at the release point."""
        if self._press_global is not None:
            self._header_release(event.globalPosition().toPoint())
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 (Qt signature)
        """Cancel the running drag on Escape."""
        if event.key() == Qt.Key.Key_Escape and self._drag_active:
            self.cancel_drag()
            event.accept()
            return
        super().keyPressEvent(event)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        """Let the card title behave like the grip: press, move and release drag it."""
        if obj is self.name and isinstance(event, QMouseEvent):
            if (event.type() == QMouseEvent.Type.MouseButtonPress
                    and event.button() == Qt.MouseButton.LeftButton):
                self._header_press(event.globalPosition().toPoint())
                return True
            if event.type() == QMouseEvent.Type.MouseMove and self._press_global is not None:
                self._header_move(event.globalPosition().toPoint())
                return True
            if (
                event.type() == QMouseEvent.Type.MouseButtonRelease
                and self._press_global is not None
            ):
                self._header_release(event.globalPosition().toPoint())
                return True
        return super().eventFilter(obj, event)


class EffectRows(QWidget):
    """One card per slot of the stack: switch, name, key settings and the full editor."""

    params_changed = Signal(int, dict)
    enabled_changed = Signal(int, bool)
    remove_requested = Signal(int)
    move_requested = Signal(int, int)
    mask_changed = Signal(int, object)
    opacity_changed = Signal(int, float)
    blend_mode_changed = Signal(int, str)

    def __init__(self, parent: QWidget | None = None) -> None:
        """Build the empty stack of cards."""
        super().__init__(parent)
        self.setObjectName("effect_rows")
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(8)
        self._signature: list[str] | None = None
        self._mode_color: str | None = None
        # Expanded state follows the slot's instance by object identity, not its
        # position and not its value: _expanded holds id(slot.instance) and the
        # instances themselves are kept alive in _expanded_refs (so an id is never
        # recycled), which is what keeps two identical effects independent.
        self._expanded: set[int] = set()
        self._expanded_refs: list[EffectInstance] = []
        self._last_stack: EffectStack | None = None
        self._slots: list = []
        self._mask_ids: list[str] = []
        self.cards: list[EffectCard] = []
        self._sliders: list[dict[str, tuple[IntSlider, object]]] = []
        self._switches: list[Switch] = []
        self._drag_card: EffectCard | None = None
        self._empty = QLabel(tr("No effect yet: add one below or pick a look."), self)
        self._empty.setObjectName("effect_rows_empty")
        self._empty.setWordWrap(True)
        self._layout.addWidget(self._empty)
        # The 2 px insertion line of a direct drag: it sits in the layout, between the
        # cards, exactly where the dragged card would land.
        self._indicator = QFrame(self)
        self._indicator.setObjectName("effect_drop_indicator")
        self._indicator.setFixedHeight(2)
        self._indicator.hide()
        self._paint_indicator()

    def set_mode_color(self, mode: str) -> None:
        """Use the active mode accent for every effect switch, now and after a rebuild."""
        self._mode_color = MODE_COLORS.get(mode)
        if self._mode_color is not None:
            for card in self.cards:
                card.set_mode_color(self._mode_color)
        self._paint_indicator()

    def _paint_indicator(self) -> None:
        """Give the insertion line the accent colour of the active mode."""
        color = self._mode_color if self._mode_color is not None else "#EDEDED"
        self._indicator.setStyleSheet(
            f"QFrame#effect_drop_indicator {{ background-color: {color}; border: none; }}"
        )

    # --- direct drag coordination ---------------------------------------------------

    def begin_card_drag(self, card: EffectCard) -> None:
        """Remember the dragged card and watch the whole app for Escape while it runs."""
        self._drag_card = card
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)

    def insertion_index(self, global_pos: QPoint) -> int:
        """Return the insertion index (0..len(cards)) the global position points at.

        The upper half of a card means "above it", the lower half "below it"; anything
        above the first card maps to 0 and below the last one to len(cards).
        """
        for index, card in enumerate(self.cards):
            top = card.mapToGlobal(QPoint(0, 0)).y()
            if global_pos.y() < top + card.height() / 2:
                return index
        return len(self.cards)

    def update_drop_indicator(self, global_pos: QPoint) -> None:
        """Show the insertion line exactly where the dragged card would land."""
        insertion = self.insertion_index(global_pos)
        # The empty-state label occupies layout slot 0, so card i starts at slot i + 1.
        self._layout.removeWidget(self._indicator)
        self._layout.insertWidget(insertion + 1, self._indicator)
        self._indicator.setVisible(True)

    def hide_drop_indicator(self) -> None:
        """Hide the insertion line and take it out of the layout."""
        self._indicator.hide()
        self._layout.removeWidget(self._indicator)

    def end_card_drag(self) -> None:
        """End a card drag: stop watching for Escape and hide the insertion line."""
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        self._drag_card = None
        self.hide_drop_indicator()

    def cancel_drag(self) -> None:
        """Cancel a running drag from the outside (a rebuild, Escape): nothing moves.

        The dragged card may be in destruction already, so a dead C++ object is
        tolerated: the application filter is removed and the insertion line hidden
        whatever happens to the card itself.
        """
        card = self._drag_card
        self._drag_card = None
        if card is not None:
            try:
                card.cancel_drag()
            except RuntimeError:
                pass
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        self.hide_drop_indicator()

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        """Cancel the running card drag when Escape is pressed anywhere."""
        if (
            self._drag_card is not None
            and event.type() == QEvent.Type.KeyPress
            and isinstance(event, QKeyEvent)
            and event.key() == Qt.Key.Key_Escape
        ):
            self._drag_card.cancel_drag()
            return True
        return super().eventFilter(obj, event)

    def set_mask_ids(self, mask_ids: Sequence[str]) -> None:
        """Offer these masks in every card's selector; the current choice is kept."""
        self._mask_ids = [str(mask_id) for mask_id in mask_ids]
        for card in self.cards:
            card.set_mask_ids(self._mask_ids)

    def load(self, stack: EffectStack, mask_ids: Sequence[str] | None = None) -> None:
        """Show stack; the cards are rebuilt only when the effects themselves changed.

        A value, a switch or a mask update writes into the existing editors, which is what
        keeps a folded card folded and a dragged slider focused while the picture catches up.
        """
        if mask_ids is not None:
            self.set_mask_ids(mask_ids)
        # Live slots, not copies: in-place stack edits (move, set_params, ...) keep the
        # slot objects, so an expanded card can be followed by identity across loads.
        slots = stack.live_slots()
        self._carry_expanded(stack, slots)
        self._slots = slots
        self._sync_expanded_ids()
        signature = [slot.instance.effect_id for slot in slots]
        if signature != self._signature:
            self._rebuild(slots)
        for index, slot in enumerate(slots):
            specs = get_effect(slot.instance.effect_id).params
            current = {spec.id: spec.default for spec in specs} | dict(slot.instance.params)
            card = self.cards[index]
            card.set_compact_specs(key_params(slot.instance.effect_id, current))
            card.set_values(current, slot.instance.enabled)
            card.set_mask(slot.mask_id)
            card.set_compositing(slot.instance.opacity, slot.instance.blend_mode)
            # Every numeric slider of the card, key settings and unfolded extras alike.
            self._sliders[index] = {
                spec_id: (editor.slider, editor.to_int)
                for spec_id, editor in card.editors().items()
                if editor.slider is not None
            }

    def _rebuild(self, slots: list) -> None:
        """Build one card per slot, guessing nothing: the slots carry the truth."""
        # A rebuild destroys the cards: a drag still running on one of them is
        # cancelled first, so no grab, filter or insertion line survives it.
        self.cancel_drag()
        for card in self.cards:
            self._layout.removeWidget(card)
            card.deleteLater()
        self.cards, self._sliders, self._switches = [], [], []
        self._signature = [slot.instance.effect_id for slot in slots]
        self._slots = slots
        # The expanded state was already carried onto these slots by load().
        self._sync_expanded_ids()
        self._empty.setVisible(not slots)
        for index, slot in enumerate(slots):
            card = EffectCard(index, slot.instance.effect_id, slot.instance.enabled, self)
            card.set_position(index, len(slots))
            card.set_mode_color(self._mode_color)
            card.set_mask_ids(self._mask_ids)
            card.params_edited.connect(
                lambda values, i=index: self.params_changed.emit(i, values)
            )
            card.enabled_toggled.connect(
                lambda on, i=index: self.enabled_changed.emit(i, bool(on))
            )
            card.remove_clicked.connect(lambda i=index: self.remove_requested.emit(i))
            card.move_up_clicked.connect(lambda i=index: self.move_requested.emit(i, i - 1))
            card.move_down_clicked.connect(lambda i=index: self.move_requested.emit(i, i + 1))
            card.dropped.connect(lambda source, i=index: self.move_requested.emit(source, i))
            card.reorder_requested.connect(
                lambda source, target: self.move_requested.emit(source, target)
            )
            card.mask_selected.connect(
                lambda mask, i=index: self.mask_changed.emit(i, mask)
            )
            card.opacity_changed.connect(
                lambda value, card_ref=card: self.opacity_changed.emit(
                    self._card_index(card_ref), float(value)
                )
            )
            card.blend_mode_changed.connect(
                lambda mode, card_ref=card: self.blend_mode_changed.emit(
                    self._card_index(card_ref), str(mode)
                )
            )
            card.expand_toggled.connect(lambda on, i=index: self._remember(i, on))
            self.cards.append(card)
            self._switches.append(card.switch)
            self._sliders.append({})
            self._layout.addWidget(card)
        for index, card in enumerate(self.cards):
            # Blocked: this restores the remembered state, it is not a user toggle.
            card.blockSignals(True)
            try:
                card.set_expanded(id(slots[index].instance) in self._expanded)
            finally:
                card.blockSignals(False)

    def _card_index(self, card: EffectCard) -> int:
        """Return the current position of card in the rows."""
        try:
            return self.cards.index(card)
        except ValueError:
            return card.index

    def _carry_expanded(self, stack: EffectStack, slots: list) -> None:
        """Map the remembered expanded instances onto the new slots, then clean up.

        When the stack object is the same as the previous load (the window mutates it
        in place: move, set_params, set_mask, ...), the carry-over is by identity, so a
        slot that was expanded stays expanded wherever it moved and two identical
        effects never share a state. When the stack was replaced wholesale (preset
        load, undo, expert panel), the slots are new objects and the carry-over falls
        back to value equality, in stack order. Either way, instances that no longer
        exist are dropped: the remembered state is cleaned at every load.
        """
        kept = self._expanded_refs
        if stack is self._last_stack:
            kept_ids = {id(ref) for ref in kept}
            self._expanded_refs = [
                slot.instance for slot in slots if id(slot.instance) in kept_ids
            ]
        else:
            remaining = list(kept)
            carried: list[EffectInstance] = []
            for slot in slots:
                for position, ref in enumerate(remaining):
                    if slot.instance == ref:
                        carried.append(slot.instance)
                        del remaining[position]
                        break
            self._expanded_refs = carried
        self._last_stack = stack

    def _sync_expanded_ids(self) -> None:
        """Mirror the expanded instances as id(slot.instance) keys."""
        self._expanded = {id(ref) for ref in self._expanded_refs}

    def _remember(self, index: int, expanded: bool) -> None:
        """Keep the expanded state of a card across the value updates that rebuild nothing."""
        if not 0 <= index < len(self._slots):
            return
        instance = self._slots[index].instance
        if expanded:
            if not any(ref is instance for ref in self._expanded_refs):
                self._expanded_refs.append(instance)
        else:
            self._expanded_refs = [ref for ref in self._expanded_refs if ref is not instance]
        self._sync_expanded_ids()


__all__ = [
    "BLEND_MODE_LABELS",
    "DragHandle",
    "EffectCard",
    "EffectRows",
    "KEY_PARAMS",
    "ValueEditor",
    "key_params",
]
