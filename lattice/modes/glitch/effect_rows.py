"""The Glitch inspector's effect stack: one card per effect, a switch and its two key settings.

The full editor (order, masks, every parameter, NTSC presets) stays in the Effects tab of
Advanced. These cards only show what changes the picture the most, and they edit the same
``EffectStack`` through the window, so undo and the Advanced tab follow.
"""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QToolButton, QVBoxLayout, QWidget

from lattice.i18n import tr
from lattice.modes.glitch.stack import EffectStack
from lattice.registry import get_effect, param_active
from lattice.types import ParamSpec
from lattice.ui.inspector import IntSlider, Switch, linear

# The two settings that matter most per effect; any other effect shows its first two numbers.
KEY_PARAMS: dict[str, tuple[str, ...]] = {
    "ntsc": ("tracking_noise", "snow"),
    "crt": ("scanline_intensity", "curvature"),
    "scanlines": ("darkness", "thickness"),
    "channel_shift": ("amount", "channels"),
    "pixel_sort": ("black", "white"),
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
MAX_INT_SPAN = 1000


def key_params(effect_id: str) -> list[ParamSpec]:
    """Return the settings a card shows for effect_id, at most two numbers."""
    specs = [s for s in get_effect(effect_id).params
             if s.kind in ("int", "float") and s.id != "seed"]
    wanted = KEY_PARAMS.get(effect_id)
    if wanted:
        by_id = {s.id: s for s in specs}
        return [by_id[k] for k in wanted if k in by_id]
    return specs[:2]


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
    to_int, from_int = linear(low, high, 0, 100)
    if spec.kind == "int":
        return 0, 100, to_int, lambda v: int(round(from_int(v)))
    return 0, 100, to_int, lambda v: round(from_int(v), 4)


class EffectRows(QWidget):
    """One card per slot of the stack: switch, name, remove, and the key sliders."""

    params_changed = Signal(int, dict)
    enabled_changed = Signal(int, bool)
    remove_requested = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("effect_rows")
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(8)
        self._signature: list[tuple[str, bool]] | None = None
        self.cards: list[QFrame] = []
        self._sliders: list[dict[str, tuple[IntSlider, object]]] = []
        self._empty = QLabel(tr("No effect yet: add one below or pick a look."), self)
        self._empty.setObjectName("effect_rows_empty")
        self._empty.setWordWrap(True)
        self._layout.addWidget(self._empty)

    def load(self, stack: EffectStack) -> None:
        """Show stack; cards are rebuilt only when the effects or their switches changed."""
        slots = stack.slots()
        signature = [(s.instance.effect_id, s.instance.enabled) for s in slots]
        if signature != self._signature:
            self._rebuild(signature)
        for index, slot in enumerate(slots):
            specs = {s.id: s for s in get_effect(slot.instance.effect_id).params}
            current = {k: s.default for k, s in specs.items()} | dict(slot.instance.params)
            for key, (slider, to_int) in self._sliders[index].items():
                slider.set_value(to_int(current[key]))
                # A setting that does nothing in the current configuration is hidden, not greyed.
                slider.setVisible(_active(specs[key], current))

    def _rebuild(self, signature: list[tuple[str, bool]]) -> None:
        for card in self.cards:
            self._layout.removeWidget(card)
            card.deleteLater()
        self.cards, self._sliders = [], []
        self._signature = signature
        self._empty.setVisible(not signature)
        for index, (effect_id, enabled) in enumerate(signature):
            card = QFrame(self)
            card.setObjectName("effect_card")
            column = QVBoxLayout(card)
            column.setContentsMargins(10, 8, 10, 10)
            column.setSpacing(6)
            head = QHBoxLayout()
            switch = Switch(card)
            switch.setObjectName("effect_switch")
            switch.setChecked(enabled)
            switch.toggled.connect(lambda on, i=index: self.enabled_changed.emit(i, on))
            name = QLabel(tr(get_effect(effect_id).name), card)
            name.setObjectName("effect_card_name")
            remove = QToolButton(card)
            remove.setObjectName("effect_card_remove")
            remove.setText("×")
            remove.setToolTip(tr("Remove"))
            remove.clicked.connect(lambda _c=False, i=index: self.remove_requested.emit(i))
            head.addWidget(switch)
            head.addWidget(name, 1)
            head.addWidget(remove)
            column.addLayout(head)
            sliders: dict[str, tuple[IntSlider, object]] = {}
            for spec in key_params(effect_id):
                low, high, to_int, from_int = _mapping(spec)
                label = LABELS.get((effect_id, spec.id), spec.label)
                slider = IntSlider(tr(label), low, high, to_int(spec.default), card)
                slider.setEnabled(enabled)
                slider.changed.connect(lambda v, i=index, k=spec.id, f=from_int:
                                       self.params_changed.emit(i, {k: f(v)}))
                sliders[spec.id] = (slider, to_int)
                column.addWidget(slider)
            self._sliders.append(sliders)
            self.cards.append(card)
            self._layout.addWidget(card)


__all__ = ["EffectRows", "KEY_PARAMS", "key_params"]
